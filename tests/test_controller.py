"""Exercise controller reconciliation without a live NFS server or image build."""
from contextlib import nullcontext
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from fleet.config import ConfigError
from fleet.progress import Controller, phase
from fleet.server import load_settings, reconcile
from fleet.state import Store
from test_fleet import config


class ControllerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name))
        self.cfg = config()
        self.store.register(self.cfg)
        self.serial = self.cfg["clients"][0]["serial"]
        self.controller = Controller()
        self.services = Mock()

    def test_unregistration_with_interrupted_unmount_and_serial_reuse(self):
        original = self.store.state["clients"][self.serial]["token"]
        for name in ("appdata", "generations", "tftp", "private"):
            path = self.store.path / name / self.serial
            path.mkdir(parents=True, exist_ok=True)
            (path / "test").write_text(name)
        empty = load_settings(b"clients: []", self.cfg)
        self.assertEqual(empty["server_ip"], self.cfg["server_ip"])
        self.services.unmount_client.side_effect = OSError("busy")
        with self.assertRaises(OSError):
            self.store.unregister(empty, self.services)
        self.services.exports.assert_called_once_with()
        self.assertEqual(self.store.exports(), "")
        self.assertFalse((self.store.path / "tftp" / self.serial).exists())
        restarted = Store(self.store.path)
        self.services.unmount_client.side_effect = None
        restarted.unregister(empty, self.services)
        restarted.recover()
        self.assertNotIn(self.serial, restarted.state["clients"])
        restarted.register(self.cfg)
        self.assertNotEqual(original, restarted.state["clients"][self.serial]["token"])
        archive, = (self.store.path / "removed").iterdir()
        for name in ("appdata", "generations", "tftp", "private"):
            self.assertEqual((archive / name / "test").read_text(), name)
            self.assertFalse((self.store.path / name / self.serial / "test").exists())

    def test_listener_changes_rejected_before_registration(self):
        with self.assertRaises(ConfigError):
            load_settings(b"control_port: 9999\nclients: []", self.cfg)

    def build(self, current=lambda: True):
        builder = Mock()
        builder.base.return_value = nullcontext((self.store.path, "base"))
        with patch("fleet.server.discover"), patch("fleet.server.check_space"):
            reconcile(self.store, self.cfg, self.services, builder, self.controller, current)
        return self.controller.snapshot()

    def test_obsolete_build_cannot_publish(self):
        def stage(*args):
            phase("Copying root filesystem")
            self.assertEqual(self.controller.snapshot()["jobs"][self.serial]["status"], "running")
            return "a" * 24

        self.store.stage = stage
        self.store.activate = Mock()
        status = self.build(lambda: not self.services.exports.called)
        self.services.exports.assert_called_once_with()
        self.store.activate.assert_not_called()
        self.assertEqual(status["build"]["status"], "interrupted")

    def test_pending_rollout_and_quarantine_are_distinct_from_success(self):
        entry = self.store.state["clients"][self.serial]
        entry["pending"] = dict(generation="b" * 24, started=None)
        job = self.build()["jobs"][self.serial]
        self.assertEqual(job["status"], "blocked")
        entry["pending"] = None
        entry["failed"].append(job["generation"])
        self.assertEqual(self.build()["build"]["failures"], 1)
        entry["failed"].clear()
        entry["active"] = job["generation"]
        status = self.build()
        self.assertEqual(status["jobs"][self.serial]["status"], "current")
        self.assertEqual(status["build"]["completed"], 1)

    def test_stage_failure_is_reported_without_command_details(self):
        self.store.stage = Mock(side_effect=ValueError("secret URL"))
        with self.assertLogs("fleet.server", "ERROR"):
            status = self.build()
        self.assertEqual(status["build"]["status"], "failed")
        self.assertEqual(status["jobs"][self.serial]["status"], "failed")
        self.assertNotIn("secret URL", json.dumps(status))
