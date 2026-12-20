from contextlib import ExitStack, nullcontext
import http.client
import io
import json
from pathlib import Path
import ssl
import tempfile
import threading
import unittest
from unittest.mock import patch

from fleet import alpine, ram
from fleet.alpine_client import AppData
from fleet.config import ConfigError, client_spec, validate
from fleet.server import stage_client
from fleet.state import Store
from fleet.util import digest, write_json


def config():
    return validate({"server_ip": "192.0.2.1", "clients": [{
        "model": "pi2", "hostname": "pi-test", "ip": "192.0.2.2", "serial": "1234abcd",
        "os_storage": "ram",
        "alpine": {"appdata": {"name": "example", "uid": 2235, "gid": 2235,
                              "seed": ["config.toml"], "sync": ["settings.json"]}},
    }]})


class AlpineTests(unittest.TestCase):
    def test_alpine_ssh_isolated_by_effective_keys(self):
        cfg = config()
        cfg["ssh_authorized_keys"] = ["fleet-key"]
        client = cfg["clients"][0]
        userspaces = {}
        with tempfile.TemporaryDirectory() as directory, ExitStack() as builds:
            store = Store(directory)
            builds.enter_context(patch("fleet.server.check_space"))
            builds.enter_context(patch.object(store, "stage"))
            packages = builds.enter_context(patch.object(alpine, "userspace",
                                            side_effect=lambda cache, names: nullcontext((cache, "revision"))))
            for i, override in enumerate((None, [], ["client-key"])):
                if override is not None:
                    client["ssh_authorized_keys"] = override
                stage_client(store, cfg, client, None, "base", builds, userspaces)
                root = store.path / str(i)
                alpine.configure_ssh(root, client_spec(cfg, client)["ssh_authorized_keys"])
                auth = root / "root/.ssh/authorized_keys"
                self.assertEqual((root / "etc/runlevels/default/sshd").is_symlink(), override != [])
                if override == []:
                    self.assertFalse(auth.exists())
                else:
                    self.assertEqual(auth.read_text().splitlines(), override or ["fleet-key"])
                    self.assertEqual(auth.stat().st_mode & 0o777, 0o600)
            self.assertEqual(packages.call_count, 2)
            self.assertIn("openssh-server", packages.call_args_list[0].args[1])
            self.assertNotIn("openssh-server", packages.call_args_list[1].args[1])

    def test_explicit_alpine_preserves_nfs_for_rollback_but_does_not_export_its_root(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(directory)
            cfg = config()
            client = cfg["clients"][0]
            old = {k: v for k, v in client.items() if k != "alpine"}
            old["os_storage"] = "nfs"
            store.register({**cfg, "clients": [old]})
            for generation, definition in (("a" * 24, old), ("b" * 24, client)):
                write_json(store.root("1234abcd", generation).parent / "manifest.json", {"client": definition})
            store.register(cfg)
            self.assertEqual(client["os_storage"], "ram")
            self.assertIn("a" * 24, store.exports())
            self.assertNotIn("b" * 24, store.exports())
            self.assertEqual(store.exports((("1234abcd", "a" * 24),)), "")

    def test_alpine_rejects_tmpfs_sizes_that_could_crowd_out_the_pi(self):
        for size in ("4G", "500M", "95%"):
            cfg = config()
            cfg["clients"][0]["ram_root_size"] = size
            with self.subTest(size=size), self.assertRaises(ConfigError):
                validate(cfg)

    def test_latest_uses_the_uploaded_asset_digest_and_preserves_an_unchanged_generation(self):
        source = {"release_url": "https://api.github.com/repos/test/app/releases/latest",
                  "asset": "app-alpine.tar.gz"}
        asset = {"name": source["asset"], "state": "uploaded", "size": 100,
                 "browser_download_url": "https://github.com/test/app/releases/download/v1.2.0/app-alpine.tar.gz",
                 "digest": "sha256:" + "a" * 64}

        def metadata(url):
            self.assertEqual(url, source["release_url"])
            return io.BytesIO(json.dumps({"draft": False, "prerelease": False, "assets": [asset]}).encode())

        with tempfile.TemporaryDirectory() as directory, patch("fleet.images.open_url", side_effect=metadata):
            config_value = config()
            config_value["clients"][0]["alpine"]["bundle"] = source
            config_value = validate(config_value)
            client = config_value["clients"][0]
            config_value["ram_tls"] = {"certificate": "cert", "public_key": "key"}
            store = Store(directory)
            store.register(config_value)

            def generation_for(checksum):
                spec = client_spec(config_value, client)
                spec.update(ram_tls=config_value["ram_tls"], ram_https_port=config_value["ram_https_port"])
                spec["alpine"] = {**spec["alpine"], "bundle": {"url": asset["browser_download_url"], "sha256": checksum}}
                return digest({"base": "base-id", "spec": spec})[:24]

            active = generation_for("a" * 64)
            store.state["clients"][client["serial"]]["active"] = active
            self.assertIsNone(store.stage(config_value, client, None, "base-id"))
            asset["digest"] = None
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                store.stage(config_value, client, None, "base-id")
            self.assertEqual(store.desired(client["serial"]), active)
            asset["digest"] = "sha256:" + "b" * 64
            updated = generation_for("b" * 64)
            store.root(client["serial"], updated).parent.mkdir(parents=True)
            with patch.object(store, "prepare_boot"):
                self.assertEqual(store.stage(config_value, client, None, "base-id"), updated)

    def test_snapshot_import_survives_retry_and_rejects_stale_writes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            client = config()["clients"][0]
            data = root / "private" / client["serial"] / "example"
            data.mkdir(parents=True)
            (data / "config.toml").write_text("broker configuration")
            legacy = root / "appdata" / client["serial"] / "example"
            legacy.mkdir(parents=True)
            (legacy / "settings.json").write_text('{"mode":"heat"}')
            args = (data, client["alpine"]["appdata"])
            initial = ram.state_reply(*args, legacy=(root, client["serial"], "example"))
            self.assertEqual(initial["files"], {"settings.json": '{"mode":"heat"}'})
            update = {"version": initial["version"], "files": {"settings.json": '{"mode":"auto"}'}}
            saved = ram.state_reply(*args, update)
            self.assertEqual(saved["version"], 1)
            self.assertEqual(ram.state_reply(*args, update), saved)
            self.assertIsNone(ram.state_reply(*args, {**update, "files": {}}))
            self.assertEqual(ram.state_reply(*args)["files"], saved["files"])

    def test_https_transport_authenticates_the_server_and_private_state(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(directory)
            cfg = config()
            client = cfg["clients"][0]
            client["ip"] = "127.0.0.1"
            serial, generation = client["serial"], "a" * 24
            store.register(cfg)
            root = store.root(serial, generation).parent
            write_json(root / "manifest.json", {"client": client})
            (root / "root.squashfs").write_bytes(b"test root")
            data = store.path / "private" / serial / "example"
            data.mkdir(parents=True)
            (data / "config.toml").write_text("broker configuration")
            context, pins = ram.identity(store.path)
            with ram.Server(("127.0.0.1", 0), store, context) as server:
                worker = threading.Thread(target=server.serve_forever)
                worker.start()
                try:
                    spec = {**client, "generation": generation, "server_ip": "127.0.0.1",
                            "ram_https_port": server.server_port, "ram_tls": pins,
                            "token": store.state["clients"][serial]["token"]}
                    wrong_token = AppData({**spec, "token": "invalid"})
                    with self.assertRaisesRegex(OSError, "403"):
                        wrong_token.request()
                    wrong_pin = AppData({**spec, "ram_tls": {"certificate": "0" * 64}})
                    with self.assertRaisesRegex(ValueError, "pin mismatch"):
                        wrong_pin.request()
                    self.assertEqual(AppData(spec).request()["seeds"], {"config.toml": "broker configuration"})
                    conn = http.client.HTTPSConnection("127.0.0.1", server.server_port,
                                                      context=ssl._create_unverified_context())
                    try:
                        conn.request("GET", f"/v1/clients/{serial}/ram/{generation}/root")
                        reply = conn.getresponse()
                        self.assertEqual(reply.status, 200)
                        self.assertEqual(reply.read(), b"test root")
                    finally:
                        conn.close()
                finally:
                    server.shutdown()
                    worker.join()
