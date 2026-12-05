import base64
import configparser
import hashlib
import io
import json
import shlex
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

from pxe_fleet.config import load
from pxe_fleet.provision import build


class BundleTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.destination = self.root / "release"
        self.config = self.root / "fleet.json"
        self.unit = b"[Container]\nImage=docker.io/library/nginx:stable-alpine\nAutoUpdate=registry\n"
        (self.root / "web.container").write_bytes(self.unit)
        self.raw = {
            "base_url": "http://192.0.2.10:8088/fleet/release/",
            "installers": {arch: self.archive(arch) for arch in ("aarch64", "x86_64")},
            "ssh_authorized_keys": ["ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBa64 test key"],
            "clients": [
                {"arch": "aarch64", "mac": "02:AA:00:00:00:01", "hostname": "arm-worker",
                 "quadlets": ["web.container"]},
                {"arch": "x86_64", "mac": "02:AA:00:00:00:02", "hostname": "x86-worker"},
            ],
        }

    def archive(self, arch, kernel_link=None):
        path = self.root / f"{arch}.install.tar"
        image = f"openSUSE-MicroOS.{arch}-16.0.0"
        kernel = f"pxeboot.{image}.kernel"
        with tarfile.open(path, "w") as archive:
            for filename in (f"{image}.xz", f"{image}.sha256", f"{image}.initrd",
                             f"{image}.config.bootoptions", kernel, f"pxeboot.{image}.initrd"):
                contents = filename.encode()
                member = tarfile.TarInfo(f"./{filename}")
                member.size = len(contents)
                archive.addfile(member, io.BytesIO(contents))
            alias = tarfile.TarInfo(f"./{image}.kernel")
            alias.type = tarfile.SYMTYPE
            alias.linkname = kernel_link or kernel
            archive.addfile(alias)
        return {"archive": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}

    def publish(self):
        self.config.write_text(json.dumps(self.raw))
        build(load(self.config), self.destination)

    def client_script(self, index):
        mac = self.raw["clients"][index]["mac"].lower().replace(":", "-")
        return (self.destination / "clients" / f"{mac}.sh").read_text()

    def test_clients_boot_from_their_own_architecture_and_get_their_own_quadlets(self):
        self.publish()
        for client in self.raw["clients"]:
            mac = client["mac"].lower().replace(":", "-")
            arch = client["arch"]
            image = f"openSUSE-MicroOS.{arch}-16.0.0"
            boot = (self.destination / "clients" / f"{mac}.ipxe").read_text()
            self.assertIn(f"rd.kiwi.install.image=http://192.0.2.10:8088/fleet/release/{arch}/{image}.xz", boot)
            self.assertIn(f"combustion.url=http://192.0.2.10:8088/fleet/release/clients/{mac}.sh", boot)
            self.assertIn("rd.kiwi.install.pass.bootparam", boot)
            self.assertEqual((self.destination / arch / f"{image}.kernel").read_bytes(),
                             f"pxeboot.{image}.kernel".encode())
            script = self.destination / "clients" / f"{mac}.sh"
            subprocess.run(["bash", "-n", str(script)], check=True)
            contents = script.read_text()
            if client.get("quadlets"):
                data = contents.split("/web.container <<'PXE_FLEET_PAYLOAD'\n")[1].split("PXE_FLEET_PAYLOAD\n")[0]
                self.assertEqual(base64.b64decode(data), self.unit)
            else:
                self.assertNotIn("/web.container", contents)
            self.assertNotIn("zypper", contents)

    def test_rpm_repositories_and_package_names_are_passed_to_the_selected_clients(self):
        key = b"-----BEGIN PGP PUBLIC KEY BLOCK-----\n\nZml4dHVyZQo=\n-----END PGP PUBLIC KEY BLOCK-----\n"
        (self.root / "fleet-tools.asc").write_bytes(key)
        url = "https://packages.example.net/microos/$basearch/"
        self.raw["rpm_repositories"] = {"fleet-tools": {"url": url, "key_file": "fleet-tools.asc"}}
        self.raw["clients"][0]["rpm"] = {"repositories": ["fleet-tools"], "packages": ["fleet-tools", "jq"]}
        self.raw["clients"][1]["rpm"] = {"packages": ["vim-small"]}
        self.publish()

        script = self.client_script(0)
        subprocess.run(["bash", "-n"], input=script, text=True, check=True)
        alias = "pxe-fleet-fleet-tools"
        key_path = f"/etc/zypp/pxe-fleet-keys/{alias}.asc"
        payloads = {}
        for section in script.split("base64 -d > ")[1:]:
            path, data = section.split(" <<'PXE_FLEET_PAYLOAD'\n", 1)
            payloads[path] = base64.b64decode(data.split("PXE_FLEET_PAYLOAD\n", 1)[0])
        self.assertEqual(payloads[key_path], key)
        repository = configparser.ConfigParser(interpolation=None)
        repository.read_string(payloads[f"/etc/zypp/repos.d/{alias}.repo"].decode())
        self.assertEqual(repository[alias]["baseurl"], url)
        self.assertEqual(repository[alias]["gpgkey"], f"file://{key_path}")
        for option in ("enabled", "autorefresh", "gpgcheck", "repo_gpgcheck", "pkg_gpgcheck"):
            self.assertTrue(repository[alias].getboolean(option))

        commands = [shlex.split(line) for line in script.splitlines() if line.startswith(("rpmkeys ", "zypper "))]
        self.assertEqual(commands, [
            ["rpmkeys", "--import", key_path],
            ["zypper", "--non-interactive", "refresh", "--", alias],
            ["zypper", "--non-interactive", "install", "--no-recommends", "--", "fleet-tools", "jq"],
        ])
        script = self.client_script(1)
        self.assertNotIn(alias, script)
        self.assertNotIn("rpmkeys", script)
        self.assertIn("zypper --non-interactive install --no-recommends -- vim-small\n", script)

    def test_unknown_rpm_repository_stops_bundle_preparation(self):
        self.raw["clients"][0]["rpm"] = {"repositories": ["unknown"]}
        with self.assertRaisesRegex(ValueError, "unknown or repeated RPM repository"):
            self.publish()
        self.assertFalse(self.destination.exists())

    def test_private_repository_key_is_rejected_before_publishing(self):
        (self.root / "private.asc").write_bytes(
            b"-----BEGIN PGP PRIVATE KEY BLOCK-----\nfixture\n-----END PGP PRIVATE KEY BLOCK-----\n"
        )
        self.raw["rpm_repositories"] = {
            "tools": {"url": "https://packages.example.net/", "key_file": "private.asc"}
        }
        with self.assertRaisesRegex(ValueError, "ASCII-armored OpenPGP public key"):
            self.publish()
        self.assertFalse(self.destination.exists())

    def test_rpm_package_entries_cannot_supply_zypper_options_or_urls(self):
        for entry in ("--allow-unsigned-rpm", "https://packages.example.net/tools.rpm", "+other"):
            with self.subTest(entry=entry):
                self.raw["clients"][0]["rpm"] = {"packages": [entry]}
                with self.assertRaisesRegex(ValueError, "RPM package name"):
                    self.publish()
        self.assertFalse(self.destination.exists())

    def test_checksum_error_discards_entire_bundle(self):
        self.raw["installers"]["x86_64"]["sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "Archive SHA-256 mismatch"):
            self.publish()
        self.assertFalse(self.destination.exists())

    def test_reject_kernel_alias_that_points_outside_the_bundle(self):
        self.raw["installers"]["aarch64"] = self.archive("aarch64", "../../outside")
        with self.assertRaisesRegex(ValueError, "invalid KIWI kernel alias"):
            self.publish()
        self.assertFalse(self.destination.exists())

    def test_duplicate_mac_cannot_replace_another_client_profile(self):
        self.raw["clients"][1]["mac"] = "02:aa:00:00:00:01"
        with self.assertRaisesRegex(ValueError, "Repeated MAC address"):
            self.publish()
        self.assertFalse(self.destination.exists())

    def test_existing_release_survives_a_second_publish(self):
        self.publish()
        boot = (self.destination / "boot.ipxe").read_bytes()
        self.raw["base_url"] = "http://192.0.2.11:8088/fleet/release"
        with self.assertRaisesRegex(ValueError, "Output already exists"):
            self.publish()
        self.assertEqual((self.destination / "boot.ipxe").read_bytes(), boot)
