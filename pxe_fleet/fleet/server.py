"""Standalone PXE fleet controller and signed client control endpoint."""
import argparse
from contextlib import ExitStack
import errno
import fcntl
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import threading
import time

from . import alpine, ram
from .build import Builder
from .config import ConfigError, architecture, parse_config, read_config, validate
from .images import discover
from .state import Store
from .util import atomic_write, canonical, digest, run, write_json

LOG = logging.getLogger(__name__)


def handler(store, cfg):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            match = re.fullmatch(r"/v1/clients/([a-f0-9]{8})/sd/([a-f0-9]{24})/(pi1|pi2|pi3|pi3plus|pi4)", self.path)
            if not match or match[1] not in store.state["clients"]:
                self.send_error(404)
                return
            serial, generation, model = match.groups()
            entry = store.state["clients"][serial]
            signature = hmac.new(entry["token"].encode(), ("GET " + self.path).encode(), hashlib.sha256).hexdigest()
            if self.client_address[0] != entry["client"]["ip"] or not hmac.compare_digest(signature, self.headers.get("X-Fleet-Signature", "")):
                self.send_error(403)
                return
            path = store.root(serial, generation) / "usr/lib/pxe-fleet/sd-updates" / (model + ".img.gz")
            try:
                stream = path.open("rb")
            except FileNotFoundError:
                self.send_error(404)
                return
            with stream:
                self.send_response(200)
                self.send_header("Content-Type", "application/gzip")
                self.send_header("Content-Length", str(path.stat().st_size))
                self.end_headers()
                shutil.copyfileobj(stream, self.wfile, 1024 * 1024)

        def do_POST(self):
            if "/sd-state/" in self.path:
                self.sd_state()
                return
            match = re.fullmatch(r"/v1/clients/([a-f0-9]{8})", self.path)
            if not match or match[1] not in store.state["clients"]:
                self.send_error(404)
                return
            serial = match[1]
            entry = store.state["clients"][serial]
            if self.client_address[0] != entry["client"]["ip"]:
                self.send_error(403)
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 16384:
                    raise ValueError("Invalid request length")
                body = self.rfile.read(size)
                token = entry["token"].encode()
                signature = hmac.new(token, body, hashlib.sha256).hexdigest()
                if not hmac.compare_digest(signature, self.headers.get("X-Fleet-Signature", "")):
                    self.send_error(403)
                    return
                status = json.loads(body)
                if (not isinstance(status, dict) or type(status.get("healthy")) is not bool
                    or not re.fullmatch(r"[a-f0-9]{24}", str(status.get("generation", "")))
                    or not re.fullmatch(r"[a-f0-9]{48}", str(status.get("nonce", "")))
                    or not re.fullmatch(r"[a-f0-9-]{36}", str(status.get("boot_id", "")))):
                    raise ValueError("Invalid report")
                if not store.root(serial, status["generation"]).exists():
                    raise ValueError("Unknown generation")
                sd = status.get("sd")
                if sd is not None:
                    if (not isinstance(sd, dict) or sd.get("format") != 2
                        or sd.get("model") not in ("pi1", "pi2", "pi3", "pi3plus", "pi4")
                        or ("pi3" if sd["model"] == "pi3plus" else sd["model"]) != entry["client"]["model"]
                        or sd.get("serial") != serial
                        or not re.fullmatch(r"[a-f0-9]{32}", str(sd.get("card_id", "")))
                        or not re.fullmatch(r"[a-f0-9]{64}", str(sd.get("revision", "")))
                        or type(sd.get("trial")) is not bool
                        or type(sd.get("retry")) is not int or sd["retry"] < 0
                        or sd.get("failed_generation") is not None and not re.fullmatch(r"[a-f0-9]{24}", str(sd["failed_generation"]))):
                        raise ValueError("Invalid SD boot report")
                # Ignore replayed reports. Nonces are not persisted because they
                # cannot authorize an arbitrary boot target, only report health.
                with store.lock:
                    seen = getattr(self.server, "seen", {})
                    key = (serial, status["nonce"])
                    if key in seen:
                        raise ValueError("Replayed report")
                    seen[key] = time.monotonic()
                    self.server.seen = {k: v for k, v in seen.items() if time.monotonic() - v < 3600}
                reply = canonical(store.report(serial, status, cfg["boot_timeout_seconds"]))
            except (ValueError, KeyError, TypeError):
                self.send_error(400)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(reply)))
            self.send_header("X-Fleet-Signature", hmac.new(token, reply, hashlib.sha256).hexdigest())
            self.end_headers()
            self.wfile.write(reply)

        def sd_state(self):
            # RAM clients have no persistent client filesystem. Keep only their
            # tiny SD transaction journal on the controller, accessed via HTTP.
            match = re.fullmatch(r"/v1/clients/([a-f0-9]{8})/sd-state/([a-f0-9]{32})", self.path)
            if not match or match[1] not in store.state["clients"]:
                self.send_error(404)
                return
            serial, card_id = match.groups()
            entry = store.state["clients"][serial]
            if self.client_address[0] != entry["client"]["ip"] or not store.has_ram_client(serial):
                self.send_error(403)
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 16384:
                    raise ValueError("Invalid request length")
                body = self.rfile.read(size)
                token = entry["token"].encode()
                signed = ("POST " + self.path + "\n").encode() + body
                signature = hmac.new(token, signed, hashlib.sha256).hexdigest()
                if not hmac.compare_digest(signature, self.headers.get("X-Fleet-Signature", "")):
                    self.send_error(403)
                    return
                request = json.loads(body)
                if not isinstance(request, dict) or not re.fullmatch(r"[a-f0-9]{48}", str(request.get("nonce", ""))):
                    raise ValueError("Invalid SD journal request")
                with store.lock:
                    journal = entry.get("sd_journal", {"version": 0, "card_id": None, "state": None})
                    if "state" in request:
                        if not isinstance(request["state"], dict) or type(request.get("version")) is not int:
                            raise ValueError("Invalid SD journal state")
                        # Persisted compare-and-swap prevents replayed writes,
                        # including replays after a controller restart.
                        if request["version"] != journal["version"]:
                            self.send_error(409)
                            return
                        updated = {"card_id": card_id, "version": journal["version"] + 1, "state": request["state"]}
                        entry["sd_journal"] = updated
                        try:
                            store.save()
                        except BaseException:
                            entry["sd_journal"] = journal
                            raise
                        journal = updated
                    reply = canonical({"nonce": request["nonce"], "version": journal["version"],
                                       "state": journal["state"] if journal["card_id"] == card_id else None})
            except (ValueError, KeyError, TypeError):
                self.send_error(400)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(reply)))
            self.send_header("X-Fleet-Signature", hmac.new(token, reply, hashlib.sha256).hexdigest())
            self.end_headers()
            self.wfile.write(reply)

        def setup(self):
            super().setup()
            self.connection.settimeout(30)

        def log_message(self, fmt, *args):
            LOG.debug(fmt, *args)
    return Handler


class Services:
    def __init__(self, store, cfg):
        self.store, self.cfg, self.processes = store, cfg, []
        self.nfs_started = False

    def exports(self, excluded=()):
        clients = list(self.store.nfs_clients(excluded))
        if not clients and not self.nfs_started:
            return
        starting = self.open_nfs() if not self.nfs_started else None
        pseudo = self.store.path / "nfs"
        pseudo.mkdir(exist_ok=True)
        for serial, _, roots in clients:
            mappings = [(self.store.path / "appdata" / serial, pseudo / serial / "appdata")]
            for generation, _ in roots:
                mappings.append((self.store.root(serial, generation), pseudo / serial / "roots" / generation))
            for source, target in mappings:
                target.mkdir(parents=True, exist_ok=True)
                if subprocess.run(["mountpoint", "-q", str(target)]).returncode:
                    run(["mount", "--bind", source, target])
        atomic_write(Path("/etc/exports"), self.store.exports(excluded))
        run(["exportfs", "-ra"])
        if starting:
            ownership, identity = starting
            run(["rpc.nfsd", "--host", self.cfg["server_ip"], "--port", "2049", "--no-udp", "--no-nfs-version", "3", "8"])
            write_json(ownership, identity)
        self.nfs_started = True

    def unmount_generation(self, serial, generation):
        target = self.store.path / "nfs" / serial / "roots" / generation
        if target.exists() and subprocess.run(["mountpoint", "-q", str(target)]).returncode == 0:
            run(["umount", target])
        if target.exists():
            target.rmdir()

    def spawn(self, args):
        self.processes.append(subprocess.Popen([str(a) for a in args]))

    def open_nfs(self):
        path = Path("/proc/fs/nfsd")
        path.mkdir(exist_ok=True)
        if subprocess.run(["mountpoint", "-q", str(path)]).returncode:
            run(["mount", "-t", "nfsd", "nfsd", path])
        threads = int((path / "threads").read_text().strip())
        ownership = self.store.path / "nfs-owner.json"
        identity = {"boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(), "server_ip": self.cfg["server_ip"]}
        if threads and (not ownership.exists() or json.loads(ownership.read_text()) != identity):
            raise RuntimeError("Another NFS server is running; refusing to change its exports")
        # NFSv4 uses TCP 2049, with integrated locking. rpc.mountd serves the
        # kernel export cache; it exposes no legacy v2/v3 MOUNT listener.
        recovery = self.store.path / "nfs-recovery"
        recovery.mkdir(exist_ok=True)
        atomic_write(Path("/etc/nfs.conf"), "[nfsd]\nvers3=n\nvers4=y\nvers4.1=y\nvers4.2=y\nudp=n\n"
                     f"[nfsdcltrack]\nstoragedir={recovery}\n")
        self.spawn(["rpc.mountd", "--foreground", "--no-udp", "--no-tcp", "--no-nfs-version", "2", "--no-nfs-version", "3"])
        return (ownership, identity) if not threads else None

    def start(self):
        self.exports()
        tftp = self.store.path / "tftp"
        tftp.mkdir(exist_ok=True)
        self.spawn(["dnsmasq", "--keep-in-foreground", "--conf-file=/dev/null", "--port=0", "--enable-tftp", "--listen-address=" + self.cfg["server_ip"], "--bind-interfaces", "--tftp-root=" + str(tftp), "--log-facility=-", "--user=root"])

    def check(self):
        for process in self.processes:
            if process.poll() is not None:
                raise RuntimeError(f"Network service exited: {process.args}")

    def close(self):
        # Do not unexport running roots on a routine controller restart. Kernel
        # NFS can continue to serve them while the controller starts back up.
        for process in reversed(self.processes):
            process.terminate()
        for process in self.processes:
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()


def reconcile(store, cfg, services, builder):
    # A stale/offline client's last reported root stays protected. Only roots
    # unreferenced for a full week can be unexported and removed.
    with store.lock:
        candidates = store.prune_candidates()
        if candidates:
            services.exports(candidates)
            for serial, generation in candidates:
                services.unmount_generation(serial, generation)
                shutil.rmtree(store.root(serial, generation).parent)
                shutil.rmtree(store.path / "tftp" / serial / "payloads" / generation, ignore_errors=True)
                store.state["clients"][serial]["retired"].pop(generation, None)
            store.save()
    for arch in sorted({architecture(c["model"]) for c in cfg["clients"]}):
        try:
            release = discover(cfg["image" if arch == "arm64" else "image_armhf"], arch)
            if shutil.disk_usage(store.path).free < cfg["min_free_gib"] * 1024 ** 3:
                raise RuntimeError("Insufficient free space to stage an OS; current generations retained")
            with builder.base(release, arch) as (base, fingerprint), ExitStack() as builds:
                userspaces = {}
                for client in cfg["clients"]:
                    if architecture(client["model"]) != arch:
                        continue
                    try:
                        if shutil.disk_usage(store.path).free < cfg["min_free_gib"] * 1024 ** 3:
                            raise RuntimeError("Insufficient free space for another client generation")
                        if "alpine" in client:
                            packages = tuple(sorted(set(client["alpine"]["packages"])))
                            if packages not in userspaces:
                                userspaces[packages] = builds.enter_context(alpine.userspace(store.path / "cache", packages))
                            tree, revision = userspaces[packages]
                            generation = store.stage(cfg, client, base, digest([fingerprint, revision]), alpine_base=tree)
                        else:
                            generation = store.stage(cfg, client, base, fingerprint)
                        if generation:
                            # Export before publishing a boot target or requesting reboot.
                            services.exports()
                            store.activate(client["serial"], generation)
                    except Exception:
                        LOG.exception("Failed to stage client %s; existing generation retained", client["serial"])
        except Exception:
            LOG.exception("Failed to build %s OS; existing generations retained", arch)


def requests(store):
    check = False
    for path in sorted((store.path / "requests").glob("*.json")):
        try:
            request = json.loads(path.read_text())
            with store.lock:
                command = request["command"]
                if command == "check":
                    check = True
                elif command == "retry":
                    entry = store.state["clients"][request["serial"]]
                    entry["failed"] = []
                    entry["sd_retry"] = entry.get("sd_retry", 0) + 1
                    store.save()
                    check = True
                elif command == "rollback":
                    serial = request["serial"]
                    entry = store.state["clients"][serial]
                    if entry["pending"] or not entry["previous"]:
                        raise ValueError("Rollback requires a confirmed previous generation and no pending rollout")
                    entry["failed"].append(entry["active"])
                    store.activate(serial, entry["previous"])
                else:
                    raise ValueError("Unknown control command")
            LOG.info("Completed local request %s", request)
        except Exception:
            LOG.exception("Local request failed: %s", path.name)
        finally:
            path.unlink(missing_ok=True)
    return check


def resolve_server_ip(cfg):
    if cfg["server_ip"] is not None:
        return cfg["server_ip"]
    sources = set()
    for index, client in enumerate(cfg["clients"]):
        try:
            # A UDP connect selects a local address without sending any data.
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
                route.connect((client["ip"], cfg["control_port"]))
                sources.add(route.getsockname()[0])
        except OSError:
            raise ConfigError(f"No IPv4 route to clients[{index}].ip. Check the host network and client address.") from None
    if len(sources) != 1:
        raise ConfigError("Client routes use different host IPv4 addresses. Set server_ip to an address all clients can reach.")
    server_ip = sources.pop()
    if any(client["ip"] == server_ip for client in cfg["clients"]):
        raise ConfigError("A client IP matches the selected host address. Give the client a separate address.")
    return server_ip


def listen(factory, cfg, port, *args):
    try:
        return factory((cfg["server_ip"], cfg[port]), *args)
    except OSError as error:
        if error.errno == errno.EADDRNOTAVAIL:
            raise ConfigError(f"server_ip {cfg['server_ip']} is not assigned to this host.") from None
        if error.errno == errno.EADDRINUSE:
            raise ConfigError(f"{port} {cfg[port]} is already in use on {cfg['server_ip']}.") from None
        raise


def serve(listener, stack):
    threading.Thread(target=listener.serve_forever, daemon=True).start()
    stack.callback(listener.shutdown)


def run_controller(cfg, storage, stop, ready):
    with ExitStack() as listeners:
        store = Store(storage)
        lock = listeners.enter_context((store.path / "controller.lock").open("a"))
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        services = Services(store, cfg)
        listeners.callback(services.close)
        control = listeners.enter_context(listen(ThreadingHTTPServer, cfg, "control_port", handler(store, cfg)))
        clients = {serial: entry.get("client", {}) for serial, entry in store.state["clients"].items()}
        clients.update((client["serial"], client) for client in cfg["clients"])
        https_server = None
        if any("alpine" in client for client in clients.values()) or (store.path / "ram-https.pem").exists():
            context, cfg["ram_tls"] = ram.identity(store.path)
            https_server = listeners.enter_context(listen(ram.Server, cfg, "ram_https_port", store, context))
        Builder(store.path).clean_stale()
        store.register(cfg)
        store.recover()
        for listener in (control, https_server):
            if listener is not None:
                serve(listener, listeners)
        build_thread = None
        services.start()
        ready()
        next_check = 0
        while not stop.wait(2):
            services.check()
            store.expire(cfg["boot_timeout_seconds"])
            if requests(store):
                next_check = 0
            if time.monotonic() >= next_check and (build_thread is None or not build_thread.is_alive()):
                def build():
                    try:
                        reconcile(store, cfg, services, Builder(store.path))
                    except Exception:
                        LOG.exception("OS update failed; existing roots remain available")
                build_thread = threading.Thread(target=build, daemon=True)
                build_thread.start()
                next_check = time.monotonic() + cfg["os_check_hours"] * 3600


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True, help="Fleet configuration YAML")
    parser.add_argument("--storage", type=Path, default=Path("/data/fleet"))
    checks = parser.add_mutually_exclusive_group()
    checks.add_argument("--validate", action="store_true", help="Validate configuration without using the host network")
    checks.add_argument("--resolve-server-ip", action="store_true", help="Print the configured or routed Fleet IPv4 address")
    parser.add_argument("--dashboard", action="store_true", help="Start the container dashboard")
    args = parser.parse_args()

    def load_config():
        return validate(parse_config(read_config(args.config)))

    if args.validate or args.resolve_server_ip:
        try:
            cfg = load_config()
            print(resolve_server_ip(cfg) if args.resolve_server_ip else "Configuration is valid")
        except ConfigError as error:
            parser.exit(os.EX_CONFIG, f"{args.config}: {error}\n")
        return
    if not args.storage.is_absolute() or re.search(r"[^a-zA-Z0-9_./-]", str(args.storage)):
        raise ValueError("Storage must be an absolute path without whitespace or special characters")
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())

    status = ("starting", None, None)

    def ready():
        nonlocal status
        status = ("running", cfg["server_ip"], None)

    with ExitStack() as listeners:
        dashboard = None
        if args.dashboard:
            from .dashboard.__main__ import container_server
            try:
                dashboard = container_server(args.config, args.storage, lambda: status)
            except (ValueError, OSError) as error:
                parser.error(f"Cannot start dashboard: {error}")
            if dashboard is not None:
                serve(listeners.enter_context(dashboard), listeners)
        cfg = None
        try:
            cfg = load_config()
            cfg["server_ip"] = resolve_server_ip(cfg)
            cfg.setdefault("dns", [cfg["server_ip"]])
            run_controller(cfg, args.storage, stop, ready)
        except ConfigError as error:
            if dashboard is None:
                parser.exit(os.EX_CONFIG, f"{args.config}: {error}\n")
            status = ("paused", cfg["server_ip"] if cfg else None, str(error) if cfg else None)
            LOG.error("Fleet paused: %s", error)
            stop.wait()


if __name__ == "__main__":
    main()
