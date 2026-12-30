"""Exercise file edits and client health with no running controller."""

from http.client import HTTPConnection
import json
from pathlib import Path
import tempfile
from threading import Thread
import time
import unittest

import yaml

from ..config import client_spec, validate
from ..progress import Controller
from ..ram import state_reply
from .__main__ import DashboardSocket, Handler, make_server
from .config import Config, Conflict
from .snapshot import Fleet, read_state
from .rollout import rollout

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

    def test_ssh_inheritance_override_disable_and_restore(self):
        public = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGM9EafSiWjW1PQNmRh7Bqp0dumISkOv+0fbOGNceyUi"
        for original in (CONFIG, json.dumps(yaml.safe_load(CONFIG))):
            self.path.write_text(original)
            self.version = self.fleet.snapshot()["version"]
            saved = self.fleet.snapshot(dict(action="ssh", version=self.version, ssh_authorized_keys=[public]))
            self.assertEqual(saved["ssh_authorized_keys"], [public])
            for override in ([public + " alternate"], [], None):
                self.version = saved["version"]
                saved = self.save({"ssh_authorized_keys": override})
                self.assertEqual(saved["clients"][0]["ssh_authorized_keys"], override)
                cfg = validate(yaml.safe_load(self.path.read_bytes()))
                client = cfg["clients"][0]
                self.assertEqual("ssh_authorized_keys" in client, override is not None)
                self.assertEqual(client_spec(cfg, client)["ssh_authorized_keys"],
                                 [public] if override is None else override)
            self.version = saved["version"]
            with self.assertRaises(ValueError):
                self.save({"ssh_authorized_keys": ["ssh-ed25519 malformed"]})
            self.assertEqual(self.fleet.snapshot()["version"], self.version)

    def test_private_thermostat_seed_and_concurrent_replacement(self):
        self.fleet.storage = self.state.parent
        added = self.save({"ip": "192.0.2.22", "hostname": "valve"}, "add", "23456789", "thermostat")
        self.assertEqual(added["clients"][1]["status"], "attention")
        contents = ('device_id="valve"\nname="Valve"\ntimezone="UTC"\nserial_device="ttyACM0"\n'
                    '[mqtt]\nhost="broker"\nusername="valve"\npassword="private-test-value"\n')
        request = dict(action="thermostat", serial="23456789", version=added["version"],
                       revision="missing", toml=contents)
        for bad in (dict(serial="1234abcd"), dict(toml=contents + "["), dict(toml=contents + "#" * 4096),
                    dict(toml=contents.replace('host="broker"', 'port=0'))):
            with self.assertRaises(ValueError) as error:
                self.fleet.snapshot({**request, **bad})
            self.assertNotIn("private-test-value", str(error.exception))
        saved = self.fleet.snapshot(request)
        self.assertEqual(saved["version"], added["version"])
        self.assertEqual(saved["clients"][1]["status"], "waiting")
        self.assertNotIn("private-test-value", json.dumps(saved))
        self.assertNotIn("private-test-value", self.path.read_text())
        directory = self.state.parent / "private/23456789/pxe-mqtt-thermostat"
        self.assertEqual(directory.stat().st_mode & 0o777, 0o700)
        self.assertEqual((directory / "config.toml").stat().st_mode & 0o777, 0o600)
        app = yaml.safe_load(self.path.read_bytes())["clients"][1]["alpine"]["appdata"]
        self.assertEqual(state_reply(directory, app)["seeds"]["config.toml"], contents)
        with self.assertRaises(Conflict):
            self.fleet.snapshot(request)
        self.fleet.snapshot({**request, "revision": saved["clients"][1]["thermostat_revision"],
                             "toml": contents.replace("broker", "new-broker")})
        self.assertIn("new-broker", state_reply(directory, app)["seeds"]["config.toml"])
        (directory / "config.toml").unlink()
        (directory / "config.toml").symlink_to(self.path)
        with self.assertRaises(ValueError):
            self.fleet.snapshot(request)
        self.assertEqual(self.fleet.snapshot()["version"], added["version"])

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

    def sd_package(self, generation, revision):
        root = self.state.parent / "generations" / "1234abcd" / generation / "root"
        index = root / "usr/lib/pxe-fleet/sd-updates/index.json"
        index.parent.mkdir(parents=True)
        index.write_text(json.dumps({"pi4": {"revision": revision, "private": "hidden-index"}}))
        return root.parent

    def test_sd_rollout_observed_without_browser_requests(self):
        generation, current, target = "a" * 24, "b" * 64, "c" * 64
        self.sd_package(generation, target)
        fleet = Fleet(Config(self.path), storage=self.state.parent, state_path=self.state)
        entry = dict(pending=dict(generation=generation, started=None))
        sd = dict(model="pi4", revision=current, partition=2, card_id="hidden-card")
        report = dict(boot_id="first", generation=generation, sd=sd, healthy=False)
        with DashboardSocket(str(self.path.with_name("dashboard.sock")), Handler) as server:
            server.fleet = fleet

            def sample():
                update = self.state.with_suffix(".tmp")
                update.write_text(json.dumps({"clients": {"1234abcd": entry}}))
                update.replace(self.state)
                server.next_check = 0
                server.service_actions()
                return fleet.previous["1234abcd"]["rollout"]["stage"]

            self.assertEqual(sample(), "waiting")
            entry.update(last_seen=time.time(), reported=report)
            entry["pending"]["started"] = entry["last_seen"]
            self.assertEqual(sample(), "sd_needed")
            count = len(fleet.events)
            self.assertEqual(sample(), "sd_needed")
            self.assertEqual(len(fleet.events), count)
            report["healthy"] = True
            self.assertEqual(sample(), "sd_update")
            pending = dict(generation=generation, boot_id="first", revision=target, slot=3)
            entry["sd_journal"] = dict(card_id="hidden-card", state=dict(pending=pending, secret="hidden-state"))
            self.assertEqual(sample(), "staged")
            report.update(boot_id="second", healthy=False)
            sd.update(partition=3, trial=True, revision=target)
            self.assertEqual(sample(), "trial")
            self.assertEqual(fleet.previous["1234abcd"]["status"], "waiting")
            sd.update(trial=False, tryboot=True)
            entry.update(active=generation, pending=None)
            report["healthy"] = True
            self.assertEqual(sample(), "confirmed")

        snapshot = fleet.snapshot()
        client, = snapshot["clients"]
        self.assertEqual(client["rollout"]["slot"], 3)
        self.assertEqual(client["status"], "online")
        self.assertGreater(len(snapshot["activity"]), count)
        self.assertNotIn("hidden-", json.dumps(snapshot))

    def test_sd_update_requires_matching_card_boot_and_package(self):
        generation, target = "a" * 24, "b" * 64
        self.sd_package(generation, target)
        client = self.fleet.snapshot()["clients"][0]
        sd = dict(model="pi4", revision="c" * 64, partition=2, card_id="card")
        report = dict(boot_id="boot", generation=generation, sd=sd, healthy=True)
        pending = dict(generation=generation, revision=target, slot=3, boot_id="boot")
        journal = dict(card_id="card", state=dict(pending=pending))
        entry = dict(active=generation, reported=report, sd_journal=journal)

        def stage():
            return rollout(client, entry, self.state.parent)["stage"]

        self.assertEqual(stage(), "staged")
        for field, value in (("slot", 2), ("boot_id", "older"), ("generation", "e" * 24), ("revision", "f" * 64)):
            journal["state"]["pending"] = {**pending, field: value}
            self.assertEqual(stage(), "sd_update")
        journal["state"]["pending"] = pending
        journal["card_id"] = "other"
        self.assertEqual(stage(), "sd_update")
        sd["failed_generation"] = generation
        self.assertEqual(stage(), "sd_failed")
        entry["sd_retry"] = 1
        self.assertEqual(stage(), "retry")
        del sd["failed_generation"]
        client["sd_updates"] = False
        self.assertEqual(stage(), "confirmed")
        client["sd_updates"] = True
        sd["revision"] = target
        self.assertEqual(stage(), "confirmed")
        del report["sd"]
        self.assertEqual(stage(), "confirmed")

    def test_reboot_deferral_and_storage_transition(self):
        old, new = "a" * 24, "b" * 24
        client = self.fleet.snapshot()["clients"][0]
        report = dict(generation=old, healthy=True, updating=True)
        entry = dict(active=old, pending=dict(generation=new, started=None), reported=report)

        def stage():
            return rollout(client, entry, self.state.parent)["stage"]

        self.assertEqual(stage(), "busy")
        report["updating"] = False
        self.assertEqual(stage(), "contact")
        entry["pending"]["started"] = time.time()
        self.assertEqual(stage(), "reboot")
        for generation, mode in ((old, "nfs"), (new, "ram")):
            directory = self.sd_package(generation, "d" * 64)
            (directory / "manifest.json").write_text(json.dumps({"client": {"os_storage": mode}}))
        report["sd"] = dict(model="pi4", revision="c" * 64)
        self.assertEqual(stage(), "storage")
        report.update(generation=new, healthy=False)
        self.assertEqual(stage(), "sd_needed")
        entry["pending"] = None
        del report["sd"]
        self.assertEqual(stage(), "return")

    def test_state_projection_health_transitions_and_secrets(self):
        report = dict(generation="a" * 24, healthy=True, nonce="private-nonce")
        entry = dict(token="private-token", ssh_host_fingerprint="SHA256:" + "x" * 43,
                     reported=report, pending=dict(generation="b" * 24),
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
        self.assertEqual(client["ssh_host_fingerprint"], entry["ssh_host_fingerprint"])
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
