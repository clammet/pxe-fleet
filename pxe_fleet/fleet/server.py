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
from .config import ConfigError, architecture, client_spec, needs_https, parse_config, read_config, validate
from .images import discover
from .progress import Controller, Superseded, phase
from .state import Store
from .util import atomic_write, canonical, digest, run, write_json

LOG = logging.getLogger(__name__)


def handler(store, cfg):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            match = re.fullmatch(r"/v1/clients/([a-f0-9]{8})/sd/([a-f0-9]{24})/(pi1|pi2|pi3|pi3plus|pi4)", self.path)
            entry = store.state["clients"].get(match[1]) if match else None
            if entry is None:
                self.send_error(404)
                return
            serial, generation, model = match.groups()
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
            entry = store.state["clients"].get(match[1]) if match else None
            if entry is None:
                self.send_error(404)
                return
            serial = match[1]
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
                    if store.state["clients"].get(serial) is not entry:
                        raise ValueError("Registration changed")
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
            entry = store.state["clients"].get(match[1]) if match else None
            if entry is None:
                self.send_error(404)
                return
            serial, card_id = match.groups()
            with store.lock:
                allowed = (store.state["clients"].get(serial) is entry and
                           self.client_address[0] == entry["client"]["ip"] and store.has_ram_client(serial))
            if not allowed:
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
                    if store.state["clients"].get(serial) is not entry:
                        raise ValueError("Registration changed")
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
        if not clients and not self.nfs_started and not (self.store.path / "nfs-owner.json").exists():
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

    def unmount_client(self, serial):
        path = self.store.path / "nfs" / serial
        if not path.exists():
            return
        roots = path / "roots"
        for target in roots.glob("*"):
            self.unmount_generation(serial, target.name)
        if roots.exists():
            roots.rmdir()
        data = path / "appdata"
        if data.exists():
            if subprocess.run(["mountpoint", "-q", str(data)]).returncode == 0:
                run(["umount", data])
            data.rmdir()
        path.rmdir()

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


def reconcile(store, cfg, services, builder, controller, current):
    progress = controller.progress
    token = progress.begin(cfg["clients"], current)
    interrupted = True
    try:
        prune(store, services)
        for arch in sorted({architecture(c["model"]) for c in cfg["clients"]}):
            if not current():
                raise Superseded
            clients = [c for c in cfg["clients"] if architecture(c["model"]) == arch]
            progress.base(arch)
            try:
                release = discover(cfg["image" if arch == "arm64" else "image_armhf"], arch)
                check_space(store, cfg)
                with builder.base(release, arch) as (base, fingerprint), ExitStack() as builds:
                    phase("Base ready", base=str(base))
                    userspaces = {}
                    for client in clients:
                        try:
                            progress.start(client)
                            generation = stage_client(store, cfg, client, base, fingerprint, builds, userspaces)
                            serial = client["serial"]
                            if not generation:
                                job = progress.jobs[serial]
                                progress.result(client, job["outcome"], job["phase"])
                                continue
                            phase("Exporting roots")
                            services.exports()
                            with controller.publication:
                                phase("Publishing boot target")
                                store.activate(serial, generation)
                            progress.result(client, "published", "Boot target published")
                        except Superseded:
                            raise
                        except Exception:
                            progress.result(client, "failed", "Failed · " + progress.build["phase"])
                            LOG.exception("Failed to stage client %s", client["serial"])
            except Superseded:
                raise
            except Exception:
                for client in clients:
                    progress.result(client, "failed", "Failed · " + progress.build["phase"])
                LOG.exception("Failed to build %s OS; existing generations retained", arch)
        interrupted = False
    except Superseded:
        LOG.info("Build superseded before publication")
    finally:
        progress.finish(token, interrupted)


def stage_client(store, cfg, client, base, fingerprint, builds, userspaces):
    check_space(store, cfg)
    if "alpine" not in client:
        return store.stage(cfg, client, base, fingerprint)
    phase("Preparing Alpine packages")
    requested = set(client["alpine"]["packages"])
    if client_spec(cfg, client)["ssh_authorized_keys"]:
        requested.update(("openssh-server", "openssh-keygen", "openssh-server-common-openrc"))
    packages = tuple(sorted(requested))
    if packages not in userspaces:
        userspaces[packages] = builds.enter_context(alpine.userspace(store.path / "cache", packages))
    tree, revision = userspaces[packages]
    return store.stage(cfg, client, base, digest([fingerprint, revision]), alpine_base=tree)


def check_space(store, cfg):
    if shutil.disk_usage(store.path).free < cfg["min_free_gib"] * 1024 ** 3:
        phase("Insufficient free space")
        raise RuntimeError("Insufficient free space to stage an OS")


def prune(store, services):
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


def requests(store):
    check = False
    for path in sorted((store.path / "requests").glob("*.json")):
        try:
            request = json.loads(path.read_text())
            with store.lock:
                command = request["command"]
                if command == "check":
                    check = True
                elif command == "rotate-ssh-key":
                    store.rotate_host_key(request["serial"])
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


def load_settings(data, running=None):
    cfg = validate(parse_config(data), require_client=False)
    if running and running["clients"] and "clients" not in cfg:
        raise ConfigError("Set clients to an explicit empty list to remove all clients.")
    if not cfg.setdefault("clients", []) and running is None:
        return cfg
    if not cfg["clients"] and cfg["server_ip"] is None:
        cfg["server_ip"] = running["server_ip"]
    cfg["server_ip"] = resolve_server_ip(cfg)
    cfg.setdefault("dns", [cfg["server_ip"]])
    if running and any(cfg[k] != running[k] for k in ("server_ip", "control_port", "ram_https_port")):
        raise ConfigError("Changing the controller address or listening ports requires a controller restart.")
    return cfg


def run_controller(cfg, storage, stop, controller, path, data):
    with ExitStack() as listeners:
        store = Store(storage)
        lock = listeners.enter_context((store.path / "controller.lock").open("a"))
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        services = Services(store, cfg)
        listeners.callback(services.close)
        control = listeners.enter_context(listen(ThreadingHTTPServer, cfg, "control_port", handler(store, cfg)))

        def apply(settings):
            clients = settings["clients"]
            if "ram_tls" in cfg:
                settings["ram_tls"] = cfg["ram_tls"]
            elif needs_https(settings) or (store.path / "ram-https.pem").exists():
                context, identity = ram.identity(store.path)
                https = listeners.enter_context(listen(ram.Server, settings, "ram_https_port", store, context))
                serve(https, listeners)
                cfg["ram_tls"] = settings["ram_tls"] = identity
            store.state["server_ip"] = settings["server_ip"]
            archives = store.unregister(settings, services)
            store.register(settings)
            if settings is not cfg:
                services.exports()
                # The HTTP handler and services retain the original mapping.
                cfg.update(settings)
            controller.progress.applied(clients, archives)

        Builder(store.path).clean_stale()
        apply(cfg)
        store.recover()
        serve(control, listeners)
        services.start()
        controller.status = ("running", cfg["server_ip"], None)
        controller.version = hashlib.sha256(data).hexdigest()
        build_thread = None
        next_check = 0
        controller.next_check = time.time()

        def current():
            return not stop.is_set() and read_config(path) == data

        def build():
            try:
                reconcile(store, cfg, services, Builder(store.path), controller, current)
            except Exception:
                LOG.exception("OS update failed; existing roots remain available")

        while not stop.wait(2):
            services.check()
            store.expire(cfg["boot_timeout_seconds"])
            if requests(store):
                controller.check.set()
            if build_thread and build_thread.is_alive():
                continue
            # Never mutate registrations or reconfigure exports underneath a build.
            try:
                updated = read_config(path)
                if updated != data or controller.reload_error:
                    settings = load_settings(updated, cfg)
                    apply(settings)
                    data = updated
                    controller.version = hashlib.sha256(data).hexdigest()
                    controller.check.set()
                    LOG.info("Applied configuration for %d clients", len(cfg["clients"]))
                controller.reload_error = None
            except Exception as error:
                message = str(error) if isinstance(error, ConfigError) else "Could not apply client settings. Check the controller log."
                if controller.reload_error != message:
                    LOG.exception("Configuration reload failed")
                controller.reload_error = message
                continue
            if not cfg["clients"]:
                controller.next_check = None
                controller.check.clear()
                continue
            # If an edit arrived during a rollout, retry it as soon as that
            # rollout settles, without repeatedly rebuilding for an offline Pi.
            unblocked = any(job["status"] == "blocked" and not store.state["clients"][serial]["pending"]
                            for serial, job in controller.progress.jobs.items())
            if controller.check.is_set() or unblocked or time.monotonic() >= next_check:
                controller.check.clear()
                build_thread = threading.Thread(target=build, daemon=True)
                build_thread.start()
                interval = cfg["os_check_hours"] * 3600
                next_check = time.monotonic() + interval
                controller.next_check = time.time() + interval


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
        return validate(parse_config(read_config(args.config)), require_client=args.resolve_server_ip)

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

    controller = Controller()
    with ExitStack() as listeners:
        dashboard = None
        if args.dashboard:
            from .dashboard.__main__ import container_server
            try:
                dashboard = container_server(args.config, args.storage, controller)
            except (ValueError, OSError) as error:
                parser.error(f"Cannot start dashboard: {error}")
            if dashboard is not None:
                serve(listeners.enter_context(dashboard), listeners)
        while not stop.is_set():
            cfg = None
            try:
                data = read_config(args.config)
                cfg = load_settings(data)
                if not cfg["clients"] and (args.storage / "state.json").is_file():
                    # An offline config edit may have removed the final registration.
                    state = json.loads((args.storage / "state.json").read_bytes())
                    if state["clients"] and "clients" not in parse_config(data):
                        raise ConfigError("Set clients to an explicit empty list to remove all clients.")
                    if state["clients"] or state.get("removals"):
                        cfg["server_ip"] = cfg["server_ip"] or state["server_ip"]
                        cfg.setdefault("dns", [cfg["server_ip"]])
                if cfg["server_ip"] is not None:
                    controller.status = ("starting", cfg["server_ip"], None)
                    run_controller(cfg, args.storage, stop, controller, args.config, data)
                    return
                controller.status = ("paused", cfg["server_ip"], None)
            except ConfigError as error:
                if dashboard is None:
                    parser.exit(os.EX_CONFIG, f"{args.config}: {error}\n")
                paused = ("paused", cfg["server_ip"] if cfg else None, str(error))
                if controller.status != paused:
                    LOG.error("Fleet paused: %s", error)
                controller.status = paused
            stop.wait(2)


if __name__ == "__main__":
    main()
