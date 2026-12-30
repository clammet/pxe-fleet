"""Durable rollout state, per-client NFS roots, and atomic boot publication."""
import json
import logging
from pathlib import Path
import secrets
import shutil
import tempfile
import threading
import time

from . import alpine, images
from .build import prepare_client, stage_applications
from .boot import sd_payload
from .client import host_fingerprint
from .sdmedia import prepare_updates
from .storage import container_disk
from .config import architecture, client_spec, kernel_flavor
from .progress import phase
from .util import atomic_write, digest, run, write_json

LOG = logging.getLogger(__name__)


def boot_config(client, generation):
    prefix = f"payloads/{generation}/"
    lines = ["[all]", "arm_64bit=" + ("1" if architecture(client["model"]) == "arm64" else "0"), "enable_uart=1", "auto_initramfs=0",
             "os_prefix=" + prefix, "kernel=fleet-kernel", "initramfs fleet-initrd followkernel"]
    if client["model"] != "pi5":
        suffix = "4" if client["model"] == "pi4" else ""
        lines.extend([f"start_file={prefix}start{suffix}.elf", f"fixup_file={prefix}fixup{suffix}.dat"])
    lines.extend(client["boot_options"])
    return "\n".join(lines) + "\n"


class Store:
    def __init__(self, path):
        self.path = Path(path)
        self.path.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        state = self.path / "state.json"
        self.state = json.loads(state.read_text()) if state.exists() else {"clients": {}}

    def save(self):
        write_json(self.path / "state.json", self.state)

    def host_key_directory(self, serial, *, create=False):
        # A dot-prefixed directory cannot collide with an Alpine appdata name.
        directory = self.path
        for name in ("private", serial, ".ssh"):
            directory /= name
            if directory.is_symlink():
                raise ValueError("Unsafe SSH host key directory")
            if create:
                directory.mkdir(mode=0o700, exist_ok=True)
        return directory

    def host_key(self, serial):
        fingerprint = self.state["clients"][serial]["ssh_host_fingerprint"]
        key = self.host_key_directory(serial) / digest(fingerprint)
        if key.is_symlink() or not key.is_file():
            raise RuntimeError(f"{serial}: registered SSH host key missing or unsafe. Restore it from backup.")
        return key

    def create_host_key(self, serial):
        directory = self.host_key_directory(serial, create=True)
        with tempfile.TemporaryDirectory(dir=directory) as tmp:
            key = Path(tmp) / "key"
            run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", serial, "-f", key])
            fingerprint = host_fingerprint(key)
            atomic_write(directory / digest(fingerprint), key.read_bytes(), 0o600)
        return fingerprint

    def rotate_host_key(self, serial):
        with self.lock:
            entry = self.state["clients"][serial]
            if entry["pending"] or not entry.get("ssh_host_fingerprint"):
                raise ValueError("SSH rotation requires a registered key and no pending rollout")
            previous = self.host_key(serial)
            # The journal switches fingerprints only after the new file is durable.
            old = entry["ssh_host_fingerprint"]
            entry["ssh_host_fingerprint"] = self.create_host_key(serial)
            try:
                self.save()
            except BaseException:
                entry["ssh_host_fingerprint"] = old
                raise
            previous.unlink()

    def register(self, cfg):
        with self.lock:
            for client in cfg["clients"]:
                serial = client["serial"]
                entry = self.state["clients"].setdefault(serial, {"token": secrets.token_hex(32), "active": None, "previous": None, "pending": None, "failed": [], "last_seen": None})
                mode = entry.setdefault("os_storage", entry.get("client", client).get("os_storage", "nfs"))
                # Explicit Alpine generations boot in RAM. Keep the old storage
                # registration so a previous Raspberry Pi OS generation can roll back.
                if "alpine" not in client and client["os_storage"] != mode:
                    LOG.warning("%s: ignoring os_storage=%s; this client was created with os_storage=%s", serial, client["os_storage"], mode)
                    client["os_storage"] = mode
                if client.get("ssh_authorized_keys", cfg["ssh_authorized_keys"]):
                    if "ssh_host_fingerprint" not in entry:
                        entry["ssh_host_fingerprint"] = self.create_host_key(serial)
                    elif host_fingerprint(self.host_key(serial)) != entry["ssh_host_fingerprint"]:
                        raise RuntimeError(f"{serial}: registered SSH host key changed unexpectedly")
                entry["client"] = client
                (self.path / "appdata" / serial).mkdir(parents=True, exist_ok=True)
            self.save()
            # Persist identity before publishing any disk derived from it. A
            # crash between formatting and save must not orphan a valid disk.
            for client in cfg["clients"]:
                serial = client["serial"]
                container_disk(self.path / "appdata" / serial, client, self.state["clients"][serial]["token"])

    def unregister(self, cfg, services):
        """Withdraw access before moving data. Finish interrupted removals before reuse."""
        with self.lock:
            clients = self.state["clients"]
            removals = self.state.setdefault("removals", {})
            for serial in clients.keys() - {c["serial"] for c in cfg["clients"]}:
                removals[serial] = f"{serial}-{time.time_ns()}"
                del clients[serial]
            if not removals:
                return {}
            self.save()
            for serial, name in removals.items():
                archive = self.path / "removed" / name
                archive.mkdir(mode=0o700, parents=True, exist_ok=True)
                boot = self.path / "tftp" / serial
                if boot.exists():
                    boot.rename(archive / "tftp")
            services.exports()
            for serial, name in removals.items():
                services.unmount_client(serial)
                for directory in ("generations", "appdata", "private"):
                    source = self.path / directory / serial
                    if source.exists():
                        source.rename(self.path / "removed" / name / directory)
                LOG.info("Unregistered %s, archived files under removed/%s", serial, name)
            self.state["removals"] = {}
            self.save()
            return {serial: self.path / "removed" / name for serial, name in removals.items()}

    def root(self, serial, generation):
        return self.path / "generations" / serial / generation / "root"

    def nfs_root(self, serial, generation):
        return f"/{serial}/roots/{generation}"

    def desired(self, serial):
        entry = self.state["clients"][serial]
        return entry["pending"]["generation"] if entry["pending"] else entry["active"]

    def sd_description(self, serial, generation, model):
        if not generation or not self.state["clients"][serial]["client"].get("sd_updates", True):
            return None
        index = self.root(serial, generation) / "usr/lib/pxe-fleet/sd-updates/index.json"
        if not index.exists():
            return None
        description = json.loads(index.read_text()).get(model)
        return {**description, "generation": generation} if description else None

    def publish(self, serial, generation):
        manifest = json.loads((self.root(serial, generation).parent / "manifest.json").read_text())
        atomic_write(self.path / "tftp" / serial / "config.txt", boot_config(manifest["client"], generation))
        # Each route publishes one atomic pointer to a complete, immutable set.
        # A reboot between these writes may select either complete generation.
        sd = self.root(serial, generation) / "boot/firmware/sd-boot.env"
        target = self.path / "tftp" / serial / "boot.env"
        if sd.exists():
            atomic_write(target, sd.read_bytes())
        else:
            target.unlink(missing_ok=True)
        LOG.info("Boot target %s -> %s", serial, generation)

    def recover(self):
        # The state file is the journal. Reapply it after any interrupted publication.
        with self.lock:
            for serial in self.state["clients"]:
                desired = self.desired(serial)
                if desired:
                    self.publish(serial, desired)

    def stage(self, cfg, client, base, fingerprint, *, alpine_base=None):
        serial = client["serial"]
        bundle = client.get("alpine", {}).get("bundle")
        if bundle and "release_url" in bundle:
            phase("Resolving Alpine bundle")
            resolved = alpine.resolve_bundle(bundle)
            client = {**client, "alpine": {**client["alpine"], "bundle": resolved}}
        spec = client_spec(cfg, client)
        if "alpine" in client or spec["ssh_authorized_keys"]:
            spec.update(ram_tls=cfg["ram_tls"], ram_https_port=cfg["ram_https_port"])
        generation = digest({"base": fingerprint, "spec": spec})[:24]
        phase("Checking target", generation=generation)
        with self.lock:
            entry = self.state["clients"][serial]
            if generation in entry["failed"]:
                phase("Generation quarantined", outcome="failed")
                return None
            if generation == self.desired(serial):
                phase("Already published", outcome="current")
                return None
            if entry["pending"]:
                phase("Waiting for existing rollout", outcome="blocked")
                return None
            token = entry["token"]
        final = self.root(serial, generation).parent
        if final.exists():
            self.prepare_boot(serial, generation)
            return generation
        stage = final.with_name(".stage-" + generation)
        if stage.exists():
            mounts = [line.split()[4] for line in Path("/proc/self/mountinfo").read_text().splitlines()] if Path("/proc/self/mountinfo").exists() else []
            if any(p == str(stage) or p.startswith(str(stage) + "/") for p in mounts):
                raise RuntimeError("Previous staging directory still has mounted filesystems")
            shutil.rmtree(stage)
        stage.mkdir(parents=True)
        try:
            root = stage / "root"
            phase("Preparing client root", staging=str(root))
            if "alpine" in spec:
                phase("Building Alpine root")
                boot = alpine.build_root(root, base, alpine_base, spec, generation, token, self.path / "cache")
            else:
                phase("Copying root filesystem")
                run(["cp", "-a", "--reflink=auto", base, root])
                prepare_client(root, spec, generation, token, f"/{serial}/appdata")
                phase("Installing applications")
                stage_applications(root, spec)
                boot = root / "boot/firmware"
            write_json(stage / "manifest.json", {"client": client, "generation": generation, "base": fingerprint,
                                                  "ssh_enabled": bool(spec["ssh_authorized_keys"]),
                                                  "created": time.time()}, 0o644)
            flavor = kernel_flavor(client["model"])
            shutil.copy2(boot / ("fleet-kernel-" + flavor), boot / "fleet-kernel")
            shutil.copy2(boot / ("fleet-initrd-" + flavor), boot / "fleet-initrd")
            phase("Preparing boot files")
            cmdline = self.root_command_line(stage, spec, generation)
            atomic_write(boot / "cmdline.txt", cmdline)
            sd_payload(boot, client, generation)
            phase("Preparing SD updates")
            prepare_updates(root, spec)
            # A complete generation must be on disk before either NFS or TFTP sees it.
            phase("Syncing generation to disk")
            run(["sync", "-f", stage])
            stage.rename(final)
            self.prepare_boot(serial, generation)
        except BaseException:
            mounts = [line.split()[4] for line in Path("/proc/self/mountinfo").read_text().splitlines()] if Path("/proc/self/mountinfo").exists() else []
            mounted = any(p == str(stage) or p.startswith(str(stage) + "/") for p in mounts)
            if stage.exists() and not mounted:
                shutil.rmtree(stage)
            raise
        return generation

    def root_command_line(self, stage, spec, generation):
        args = "console=serial0,115200 console=tty1 boot=fleet ip=dhcp rw rootwait panic=30 "
        args += f"fleet.os_storage={spec['os_storage']} fleet.ram_root_size={spec['ram_root_size']} "
        if "alpine" in spec:
            image = stage / "root.squashfs"
            run(["mksquashfs", stage / "root", image, "-noappend", "-no-progress", "-comp", "gzip",
                 "-e", "boot"])
            if image.stat().st_size > int(spec["ram_root_size"][:-1]) * 1024**2:
                raise ValueError("Alpine RAM image exceeds ram_root_size")
            url = f"https://{spec['server_ip']}:{spec['ram_https_port']}/v1/clients/{spec['serial']}/ram/{generation}/root"
            return (f"{args}root=/dev/ram0 net.ifnames=0 log_buf_len=256K fleet.image={url} fleet.image_sha={images.file_hash(image)} "
                    f"fleet.image_key={spec['ram_tls']['public_key']} fleet.ram_data_size={spec['ram_data_size']}\n")
        access = "ro" if spec["os_storage"] == "ram" else "rw"
        return (f"{args}root=/dev/nfs nfsroot={spec['server_ip']}:{self.nfs_root(spec['serial'], generation)},"
                f"vers=4.1,proto=tcp,{access},hard\n")

    def prepare_boot(self, serial, generation):
        boot = self.root(serial, generation) / "boot/firmware"
        target = self.path / "tftp" / serial / "payloads" / generation
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            temp = target.with_name(".stage-" + generation)
            if temp.exists():
                shutil.rmtree(temp)
            shutil.copytree(boot, temp, symlinks=False)
            for path in temp.rglob("*"):
                path.chmod(0o755 if path.is_dir() else 0o644)
            temp.rename(target)
        # Pi 3 ROM fetches bootcode.bin before it knows its serial prefix.
        bootcode = boot / "bootcode.bin"
        shared = self.path / "tftp/bootcode.bin"
        if bootcode.exists() and not shared.exists():
            atomic_write(shared, bootcode.read_bytes())

    def activate(self, serial, generation):
        with self.lock:
            entry = self.state["clients"][serial]
            if entry["pending"]:
                raise RuntimeError("A rollout is already pending")
            self.prepare_boot(serial, generation)
            entry["pending"] = {"generation": generation, "started": None}
            self.save()
            self.publish(serial, generation)

    def report(self, serial, status, timeout, now=None):
        now = time.time() if now is None else now
        with self.lock:
            entry = self.state["clients"][serial]
            entry["last_seen"] = now
            entry["reported"] = status
            pending = entry["pending"]
            if pending:
                if pending["started"] is None and (not status.get("updating") or status["generation"] == pending["generation"]):
                    pending["started"] = now
                sd = status.get("sd") or {}
                sd_target = self.sd_description(serial, pending["generation"], sd["model"]) if sd else None
                sd_ready = not sd_target or sd.get("revision") == sd_target["revision"]
                # An old failure report may arrive before the client receives
                # an operator's retry request. Do not cancel that fresh attempt.
                if sd.get("failed_generation") == pending["generation"] and sd.get("retry", 0) == entry.get("sd_retry", 0):
                    self._rollback(serial)
                elif status["generation"] == pending["generation"] and status["healthy"] and not sd.get("trial") and sd_ready:
                    entry["previous"] = entry["active"]
                    entry["active"] = pending["generation"]
                    entry["pending"] = None
                    LOG.info("Client %s confirmed generation %s", serial, entry["active"])
                elif pending["started"] is not None and now - pending["started"] >= timeout:
                    self._rollback(serial)
            self.save()
            desired = self.desired(serial)
            sd_update = None
            if status.get("sd") and desired:
                # NFS and RAM clients keep the SD trial journal in different
                # places. Boot with the current slot before changing it across
                # a storage transition so both sides of tryboot use one journal.
                if desired == status["generation"] or self.storage_mode(serial, desired) == self.storage_mode(serial, status["generation"]):
                    sd_update = self.sd_description(serial, desired, status["sd"]["model"])
            return {"desired": desired, "reboot": bool(desired and desired != status["generation"] and not status.get("updating")),
                    "nonce": status["nonce"], "sd_retry": entry.get("sd_retry", 0), "sd_update": sd_update}

    def expire(self, timeout, now=None):
        now = time.time() if now is None else now
        with self.lock:
            for serial, entry in self.state["clients"].items():
                pending = entry["pending"]
                if pending and pending["started"] is not None and now - pending["started"] >= timeout:
                    self._rollback(serial)

    def _rollback(self, serial):
        entry = self.state["clients"][serial]
        pending = entry["pending"]
        if not entry["active"]:
            # No known-good system exists on first deployment. Keep serving it so
            # a transient package outage can recover; never enter a reboot loop.
            LOG.error("First deployment for %s has not become healthy", serial)
            pending["started"] = None
            return
        entry["failed"].append(pending["generation"])
        entry["pending"] = None
        self.save()
        self.publish(serial, entry["active"])
        LOG.error("Rolled %s back to %s; app data was retained", serial, entry["active"])

    def prune_candidates(self, now=None):
        now = time.time() if now is None else now
        candidates = []
        with self.lock:
            for serial, entry in self.state["clients"].items():
                if not entry["active"]:
                    continue
                keep = {entry["active"], entry["previous"], self.desired(serial), entry.get("reported", {}).get("generation")}
                retired = entry.setdefault("retired", {})
                for manifest in (self.path / "generations" / serial).glob("*/manifest.json"):
                    generation = manifest.parent.name
                    if generation.startswith("."):
                        continue
                    if generation in keep:
                        retired.pop(generation, None)
                    elif now - retired.setdefault(generation, now) >= 7 * 86400:
                        candidates.append((serial, generation))
            self.save()
        return candidates

    def storage_mode(self, serial, generation):
        directory = self.root(serial, generation).parent
        try:
            client = json.loads((directory / "manifest.json").read_text())["client"]
        except FileNotFoundError:
            return self.state["clients"][serial].get("os_storage", "nfs")
        return client.get("os_storage", "nfs")

    def has_ram_client(self, serial):
        entry = self.state["clients"][serial]
        return (entry["client"].get("os_storage") == "ram" or
                any(self.storage_mode(serial, generation) == "ram"
                    for generation in (entry.get("active"), entry.get("previous"), self.desired(serial))
                    if generation))

    def nfs_clients(self, excluded=()):
        for serial, entry in sorted(self.state["clients"].items()):
            roots = []
            for manifest in sorted((self.path / "generations" / serial).glob("*/manifest.json")):
                generation = manifest.parent.name
                if generation.startswith(".") or (serial, generation) in excluded:
                    continue
                client = json.loads(manifest.read_text())["client"]
                if "alpine" not in client:
                    roots.append((generation, client.get("os_storage", "nfs")))
            if roots or "alpine" not in entry["client"]:
                yield serial, entry["client"]["ip"], roots

    def exports(self, excluded=()):
        pseudo = self.path / "nfs"
        clients = list(self.nfs_clients(excluded))
        if not clients:
            return ""
        ips = sorted({ip for _, ip, _ in clients})
        lines = [str(pseudo) + " " + " ".join(f"{ip}(ro,fsid=0,sync,root_squash,no_subtree_check,insecure)" for ip in ips)]
        for serial, ip, roots in clients:
            for generation, mode in roots:
                fsid = int(digest([serial, generation])[:15], 16) + 1
                # Earlier NFS generations remain usable for rollback.
                access = "ro" if mode == "ram" else "rw"
                lines.append(f"{pseudo / serial / 'roots' / generation} {ip}({access},fsid={fsid},sync,no_subtree_check,no_root_squash,insecure)")
            fsid = int(digest([serial, 'appdata'])[:15], 16) + 1
            lines.append(f"{pseudo / serial / 'appdata'} {ip}(rw,fsid={fsid},sync,no_subtree_check,no_root_squash,insecure)")
        return "\n".join(lines) + "\n"
