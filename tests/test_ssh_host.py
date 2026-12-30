"""SSH identities belong to a registration, independently of the boot image."""
import json
from pathlib import Path
import shutil
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from fleet import ctl, ram
from fleet.client import install_host_key
from fleet.config import ConfigError, needs_https, validate
from fleet.server import requests
from fleet.state import Store
from fleet.util import capture
from test_fleet import config


class SSHHostTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(tmp.name)
        self.cfg = config()
        self.cfg["ssh_authorized_keys"] = ["fleet-key"]
        self.client = self.cfg["clients"][0]
        self.client.update(model="pi5", ip="127.0.0.1")
        self.serial = self.client["serial"]
        self.store.register(self.cfg)
        self.entry = self.store.state["clients"][self.serial]
        self.fingerprint = self.entry["ssh_host_fingerprint"]
        self.key = self.store.host_key(self.serial)

    def test_identity_survives_restart_and_login_key_changes_but_not_removal(self):
        self.assertEqual(self.key.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.fingerprint, capture(["ssh-keygen", "-E", "sha256", "-lf", self.key]).split()[1])
        self.assertNotIn("PRIVATE KEY", (self.store.path / "state.json").read_text())
        other = {**self.client, "serial": "00000002", "ip": "192.0.2.3", "hostname": "second"}
        self.cfg["clients"].append(other)
        restarted = Store(self.store.path)
        for keys in ([], ["replacement"]):
            self.client["ssh_authorized_keys"] = keys
            restarted.register(self.cfg)
            entries = restarted.state["clients"]
            self.assertEqual(entries[self.serial]["ssh_host_fingerprint"], self.fingerprint)
            self.assertNotEqual(entries[other["serial"]]["ssh_host_fingerprint"], self.fingerprint)
        restarted.unregister({"clients": [other]}, Mock())
        self.assertFalse(self.key.exists())
        restarted.register(self.cfg)
        self.assertNotEqual(entries[self.serial]["ssh_host_fingerprint"], self.fingerprint)

    def test_missing_registered_key_is_never_silently_replaced(self):
        self.key.unlink()
        with self.assertRaises(RuntimeError):
            Store(self.store.path).register(self.cfg)
        self.assertFalse(self.key.exists())

    def test_enabling_alpine_ssh_preserves_registration_and_private_appdata(self):
        client = {**self.client, "model": "pi2", "os_storage": "ram", "alpine": {},
                  "serial": "00000002", "ssh_authorized_keys": []}
        self.cfg["clients"] = [client]
        self.store.register(self.cfg)
        entry = self.store.state["clients"][client["serial"]]
        token = entry["token"]
        self.assertNotIn("ssh_host_fingerprint", entry)
        seed = self.store.path / "private" / client["serial"] / "example/config.toml"
        seed.parent.mkdir(parents=True)
        seed.write_bytes(b"settings")
        del client["ssh_authorized_keys"]
        restarted = Store(self.store.path)
        restarted.register(self.cfg)
        self.assertEqual(restarted.state["clients"][client["serial"]]["token"], token)
        self.assertTrue(restarted.host_key(client["serial"]).is_file())
        self.assertEqual(seed.read_bytes(), b"settings")

    def test_interrupted_rotation_keeps_the_committed_key(self):
        with patch.object(self.store, "save", side_effect=OSError("disk full")), self.assertRaises(OSError):
            self.store.rotate_host_key(self.serial)
        self.assertEqual(self.store.host_key(self.serial), self.key)
        self.assertEqual(Store(self.store.path).host_key(self.serial), self.key)

    def test_https_depends_on_effective_keys_for_raspberry_pi_os(self):
        self.assertTrue(needs_https(self.cfg))
        self.client["ssh_authorized_keys"] = []
        self.assertFalse(needs_https(self.cfg))
        self.client["ip"] = "192.0.2.2"
        self.client["ssh_authorized_keys"] = ["client-key"]
        del self.cfg["ram_https_port"]
        self.cfg["control_port"] = 8100
        with self.assertRaisesRegex(ConfigError, "ram_https_port"):
            validate(self.cfg)

    def stage(self, version):
        # Supply a minimal Pi 5 base. Only the Linux reflink and sync commands
        # are replaced, so production staging writes the spec and manifest.
        base = self.store.path / "base"
        boot = base / "boot/firmware"
        boot.mkdir(parents=True, exist_ok=True)
        for name in ("fleet-kernel-2712", "fleet-initrd-2712"):
            (boot / name).touch()

        def run(command):
            if command[0] == "cp":
                shutil.copytree(*command[-2:])
            else:
                self.assertEqual(command[0], "sync")

        with patch("fleet.state.run", side_effect=run):
            generation = self.store.stage(self.cfg, self.client, base, version)
        self.store.activate(self.serial, generation)
        root = self.store.root(self.serial, generation)
        return json.loads((root / "etc/pxe-fleet.json").read_text())

    def test_pinned_download_for_update_and_rollback_refuses_untrusted_keys(self):
        context, pins = ram.identity(self.store.path)
        server = ram.Server(("127.0.0.1", 0), self.store, context)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.cfg.update(server_ip="127.0.0.1", ram_https_port=server.server_port, ram_tls=pins)
        first = self.stage("first")
        target = self.store.path / "run/host-key"
        install_host_key(first, target)
        self.assertEqual(target.stat().st_mode & 0o777, 0o600)
        self.assertEqual(target.read_bytes(), self.key.read_bytes())
        self.store.report(self.serial, dict(generation=first["generation"], healthy=True, nonce="a"), 60)
        second = self.stage("second")
        target.unlink()
        install_host_key(second, target)
        self.assertEqual(target.read_bytes(), self.key.read_bytes())
        self.store._rollback(self.serial)
        target.unlink()
        for changes, error in ((dict(token="invalid"), RuntimeError),
                               (dict(generation=second["generation"]), RuntimeError),
                               (dict(ram_tls={"certificate": "0" * 64}), ValueError)):
            with self.subTest(changes=changes), self.assertRaises(error):
                install_host_key({**first, **changes}, target)
            self.assertFalse(target.exists())
            self.assertEqual(list(target.parent.iterdir()), [])
        with patch.dict(self.entry["client"], ip="192.0.2.10"), self.assertRaises(RuntimeError):
            install_host_key(first, target)
        with patch("fleet.client.host_fingerprint", return_value="wrong"), self.assertRaises(ValueError):
            install_host_key(first, target)
        self.assertFalse(target.exists())
        with patch("sys.argv", ["fleet.ctl", "rotate-ssh-key", self.serial, "--storage", str(self.store.path)]):
            ctl.main()
        requests(self.store)
        self.assertFalse(self.key.exists())
        self.assertNotEqual(self.entry["ssh_host_fingerprint"], self.fingerprint)
        install_host_key(first, target)
        self.assertEqual(target.read_bytes(), Store(self.store.path).host_key(self.serial).read_bytes())
        self.client["ssh_authorized_keys"] = []
        disabled = self.stage("disabled")
        with self.assertRaises(RuntimeError):
            install_host_key({**first, "generation": disabled["generation"]}, target)
