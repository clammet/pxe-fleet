"""Exercise file edits and client health with no running controller."""

from http.client import HTTPConnection
import json
from pathlib import Path
import tempfile
from threading import Thread
import time
import unittest

import yaml

from ..progress import Controller
from .__main__ import DashboardSocket, Handler, make_server
from .config import Config, Conflict
from .snapshot import Fleet, read_state

CONFIG = """\
server_ip: 192.0.2.10
clients:
  - serial: "000000001234abcd"
    hostname: kitchen
    model: pi4
    ip: 192.0.2.21
    containers:
      - name: app
        image: example.org/app:latest
        environment:
          KEY: "container-secret"
"""


def paused():
    controller = Controller()
    controller.status = ("paused", None, None)
    return controller


class DashboardTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "fleet.yaml"
        self.path.write_text(CONFIG)
        self.path.chmod(0o600)
        self.state = Path(tmp.name) / "state.json"
        self.state.write_text('{"clients": {}}')
        self.fleet = Fleet(Config(self.path), lambda _: read_state(self.state))
        self.version = self.fleet.snapshot()["version"]

    def save(self, fields, action="edit", serial="1234abcd", profile="pi"):
        return self.fleet.snapshot(dict(version=self.version, action=action, serial=serial,
                                        profile=profile, fields=fields))

    def test_yaml_edit_preserves_unmanaged_settings_and_full_serial(self):
        registered = yaml.safe_load(CONFIG)["clients"][0]
        self.state.write_text(json.dumps({"clients": {"1234abcd": {"client": registered}}}))
        self.assertFalse(self.fleet.snapshot()["clients"][0]["needs_reload"])
        saved = self.save({"hostname": "new-host", "boot_options": ["dtparam=i2c_arm=on"]})
        self.assertTrue(saved["clients"][0]["needs_reload"])
        expected = yaml.safe_load(CONFIG)
        expected["clients"][0].update(hostname="new-host", boot_options=["dtparam=i2c_arm=on"])
        self.assertEqual(yaml.safe_load(self.path.read_text()), expected)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_thermostat_profile_and_removal_keep_home_stack_json(self):
        config = yaml.safe_load(CONFIG)
        self.path.write_text(json.dumps(config))
        self.version = self.fleet.snapshot()["version"]
        added = self.save({"ip": "192.0.2.22", "hostname": "valve"}, "add", "23456789", "thermostat")
        self.assertEqual(added["clients"][1]["status"], "waiting")
        client = json.loads(self.path.read_text())["clients"][1]
        self.assertEqual((client["model"], client["os_storage"]), ("pi2", "ram"))
        self.assertEqual(client["alpine"]["appdata"]["seed"], ["config.toml"])
        self.assertIn("dtoverlay=i2c-sensor,sht4x", client["boot_options"])
        self.version = added["version"]
        self.save({}, "remove", "23456789")
        self.assertEqual(json.loads(self.path.read_text()), config)

    def test_add_pi_preserves_existing_yaml_and_string_identifiers(self):
        original = "# Fleet settings\n" + CONFIG
        self.path.write_text(original)
        self.version = self.fleet.snapshot()["version"]
        added = self.save({"hostname": "off", "ip": "192.0.2.22", "model": "pi5"},
                          "add", "0xABCDEF1200000123")
        client = added["clients"][1]
        self.assertEqual((client["serial"], client["hostname"], client["status"]),
                         ("00000123", "off", "waiting"))
        written = self.path.read_text()
        self.assertIn("# Fleet settings", written)
        expected = yaml.safe_load(original)
        expected["clients"].append(dict(serial="00000123", hostname="off", ip="192.0.2.22", model="pi5"))
        self.assertEqual(yaml.safe_load(written), expected)
        self.assertEqual(self.fleet.snapshot()["clients"], added["clients"])

    def test_paused_dashboard_can_add_first_client_with_no_journal(self):
        self.state.unlink()
        self.fleet.controller = paused()
        for empty in ("", "clients: []\n"):
            with self.subTest(empty=empty):
                self.path.write_text("server_ip: 192.0.2.10\n" + empty)
                snapshot = self.fleet.snapshot()
                self.assertEqual(snapshot["clients"], [])
                self.assertTrue(snapshot["can_add"])
                self.assertFalse(snapshot["writable"])
                self.version = snapshot["version"]
                fields = {"hostname": "first-pi", "ip": "192.0.2.22", "model": "pi4"}
                saved = self.save(fields, "add", "23456789")
                self.assertEqual(saved["clients"][0]["hostname"], "first-pi")
                self.assertEqual(yaml.safe_load(self.path.read_text())["clients"], [
                    {"serial": "23456789", **fields},
                ])

    def test_paused_dashboard_rejects_serial_already_in_journal(self):
        self.fleet.controller = paused()
        self.state.write_text('{"clients": {"23456789": {}}}')
        with self.assertRaisesRegex(ValueError, "serial suffix already exists"):
            self.save({"hostname": "other", "ip": "192.0.2.22", "model": "pi4"},
                      "add", "abcdef0023456789")
        self.assertEqual(self.path.read_text(), CONFIG)

    def test_config_conflict_preserves_external_edit(self):
        new = CONFIG.replace("kitchen", "study")
        self.path.write_text(new)
        with self.assertRaises(Conflict):
            self.save({"hostname": "lounge"})
        self.assertEqual(self.path.read_text(), new)

    def test_private_socket_is_removed_when_the_dashboard_stops(self):
        path = self.path.with_name("dashboard.sock")
        with DashboardSocket(str(path), Handler):
            self.assertTrue(path.is_socket())
            self.assertEqual(path.stat().st_mode & 0o777, 0o660)
        self.assertFalse(path.exists())
        with self.assertRaises(ValueError):
            make_server(self.fleet, "0.0.0.0", 0, "https://fleet.example.org")

    def test_forwarded_dashboard_checks_origin_before_writing(self):
        origin = "https://fleet.example.org"
        with make_server(self.fleet, "127.0.0.1", 0, origin) as server:
            thread = Thread(target=server.serve_forever)
            thread.start()
            try:
                connection = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
                self.addCleanup(connection.close)
                request = dict(version=self.version, action="edit", serial="1234abcd",
                               fields={"hostname": "new-host"})
                headers = {"Host": "fleet.example.org", "Content-Type": "application/json",
                           "X-PXE-Dashboard": "1"}
                for wrong_origin in ("https://other.example.org", None):
                    extra = {"Origin": wrong_origin} if wrong_origin else {}
                    connection.request("POST", "/api/fleet", json.dumps(request), {**headers, **extra})
                    response = connection.getresponse()
                    self.assertEqual(response.status, 403)
                    response.read()
                self.assertEqual(self.path.read_text(), CONFIG)
                connection.request("POST", "/api/fleet", json.dumps(request), {**headers, "Origin": origin})
                response = connection.getresponse()
                self.assertEqual(response.status, 200, response.read() if response.status != 200 else "")
                self.assertEqual(json.loads(response.read())["clients"][0]["hostname"], "new-host")
            finally:
                server.shutdown()
                thread.join()

    def test_last_removal_and_fresh_registration(self):
        for data in (CONFIG, json.dumps(yaml.safe_load(CONFIG))):
            with self.subTest(data=data):
                self.path.write_text(data)
                self.version = self.fleet.snapshot()["version"]
                empty = self.save({}, "remove")
                self.assertEqual(empty["clients"], [])
                self.assertEqual(yaml.safe_load(self.path.read_bytes())["clients"], [])
                self.version = empty["version"]
                added = self.save({"hostname": "replacement", "ip": "192.0.2.21", "model": "pi5"}, "add")
                self.assertEqual(added["clients"][0]["serial"], "1234abcd")
                self.assertNotIn("containers", yaml.safe_load(self.path.read_bytes())["clients"][0])

    def test_integrated_progress_roots_and_update_projection(self):
        controller = Controller()
        controller.status = ("running", "192.0.2.10", None)
        controller.version = self.version
        self.fleet.controller = controller
        self.fleet.storage = self.state.parent
        old, new = "a" * 24, "b" * 24
        root = self.state.parent / "generations" / "1234abcd"
        (root / old / "root").mkdir(parents=True)
        (root / new).mkdir()
        (root / new / "root.squashfs").touch()
        entry = dict(last_seen=100, active=old, pending=dict(generation=new, started=90),
                     reported=dict(generation=old, updating=True, update_age=15, next_update=300,
                                   update_phase="packages", update_error="sensitive detail"))
        self.state.write_text(json.dumps({"clients": {"1234abcd": entry}}))
        snapshot = self.fleet.snapshot({"action": "check"})
        self.assertTrue(controller.check.is_set())
        self.assertFalse(snapshot["applying"])
        self.assertNotIn("sensitive detail", json.dumps(snapshot))
        client, = snapshot["clients"]
        self.assertEqual((client["last_update"], client["next_update"]), (85, 400))
        self.assertEqual(client["pending_since"], 90)
        active, pending = client["locations"]["roots"]
        self.assertEqual(active["roles"], ["Active", "Reported"])
        self.assertEqual(active["path"], str(root / old / "root"))
        self.assertIsNone(pending["export"])
        self.assertTrue(pending["available"])
        self.assertTrue(self.save({"hostname": "changed"})["applying"])

    def test_rejected_edits_do_not_change_configuration(self):
        for fields in ({"ip": "192.0.2.10"}, {"os_storage": "ram"}, {"boot_options": ["kernel=override"]},
                       {"boot_options": ["gpu_mem=64"]}, {"containers": []}, {"sd_updates": "true"}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.save(fields)
        with self.assertRaises(ValueError):
            self.save({"hostname": "other", "ip": "192.0.2.22", "model": "pi4"}, "add", "deadbeef1234ABCD")
        with self.assertRaises(ValueError):
            self.save({"hostname": "other", "ip": "192.0.2.22", "ram_data_size": "64M"},
                      "add", "abcdabcd", "thermostat")
        self.assertEqual(self.path.read_text(), CONFIG)

    def test_paused_dashboard_diagnoses_config_without_reading_controller_state(self):
        config = yaml.safe_load(CONFIG)
        config["server_ip"] = "private-invalid-value"
        config["clients"][0].update(serial=None, ip=None)
        self.path.write_text(json.dumps(config))
        fleet = Fleet(Config(self.path), lambda _: self.fail("Read state while paused"),
                      paused())
        snapshot = fleet.snapshot()
        self.assertEqual(snapshot["controller_status"], "paused")
        self.assertFalse(snapshot["writable"])
        self.assertFalse(snapshot["can_add"])
        issues = "\n".join(snapshot["config_errors"])
        for field in ("server_ip", "clients[0].serial", "clients[0].ip"):
            self.assertIn(field, issues)
        for private in ("private-invalid-value", "container-secret"):
            self.assertNotIn(private, json.dumps(snapshot))

        self.path.write_text('secret: "private-value\n')
        issue, = fleet.snapshot()["config_errors"]
        self.assertIn("Invalid YAML at line", issue)
        self.assertNotIn("private-value", issue)

        self.path.write_text(CONFIG)
        self.assertEqual(fleet.snapshot()["config_errors"], [])
        self.assertFalse(fleet.snapshot()["monitoring"])

    def test_state_projection_health_transitions_and_secrets(self):
        report = dict(generation="a" * 24, healthy=True, nonce="private-nonce")
        entry = dict(token="private-token", reported=report, pending=dict(generation="b" * 24),
                     client=dict(key="private-setting"), last_seen=time.time())

        def refresh():
            state = json.dumps({"clients": {"1234abcd": entry}})
            self.state.write_text(state)
            result = self.fleet.snapshot()
            self.assertEqual(self.state.read_text(), state)
            for secret in ("private-token", "private-nonce", "private-setting", "container-secret", "error-details"):
                self.assertNotIn(secret, json.dumps(result))
            return result["clients"][0]

        client = refresh()
        self.assertEqual(client["status"], "online")
        self.assertEqual(client["reported"], "a" * 24)
        self.assertEqual(client["pending"], "b" * 24)
        report["update_error"] = "error-details"
        self.assertEqual(refresh()["status"], "attention")
        del report["update_error"]
        report["healthy"] = False
        self.assertEqual(refresh()["status"], "attention")
        entry["last_seen"] -= 121
        self.assertEqual(refresh()["status"], "offline")
        self.assertTrue(self.fleet.snapshot()["activity"])
        self.assertEqual(Fleet(Config(self.path)).snapshot()["clients"][0]["status"], "unknown")


if __name__ == "__main__":
    unittest.main()
