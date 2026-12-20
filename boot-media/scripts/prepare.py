#!/usr/bin/env python3
"""Prepare a Fleet v2 SD card with recovery and two updateable firmware slots."""
import argparse
import hashlib
import ipaddress
import json
from pathlib import Path
import re
import secrets
import shutil
import sys
import tempfile
import urllib.request

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE.parent / "pxe_fleet"))
from fleet.sd_layout import FORMAT, IMAGE_BYTES, SECTOR, SLOT_BYTES, STARTS, Fat, mbr, selector
from fleet.sdmedia import (DTBS, boot_options, boot_script, firmware_names, make_fat, mark_slot,
                          normalized_serial, script_image, slot_files)

UBOOT_VERSION = "2026.07"
FIRMWARE_REVISION = "12eeaa12865869b07db760f4bbb7507ec6f1976c"
# Raspberry Pi OS Lite armhf's raspi-firmware 1.20260915.
PI2_FIRMWARE_REVISION = "6f0881cba8bea8ec24956a5718714730e9936ec5"


def sha(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def fetch(url):
    request = urllib.request.Request(url, headers={"User-Agent": "pxe-fleet-sd-builder"})
    with urllib.request.urlopen(request, timeout=120) as response:
        if not response.url.startswith("https://"):
            raise ValueError("Firmware download redirected away from HTTPS")
        data = response.read()
    if not data:
        raise ValueError(f"Empty firmware download: {url}")
    return data


def firmware(model, revision, overlays=()):
    if not re.fullmatch(r"[a-f0-9]{40}", revision):
        raise ValueError("Firmware revision must be a full commit SHA")
    directory = BASE / ".cache/firmware" / revision
    names = (*firmware_names(model), *overlays)
    manifest = directory / "SHA256SUMS.json"
    previous = json.loads(manifest.read_text()) if manifest.exists() else {}
    for name in names:
        path = directory / name
        if not path.is_file() or previous.get(name) != sha(path):
            data = fetch(f"https://raw.githubusercontent.com/raspberrypi/firmware/{revision}/boot/{name}")
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(path.suffix + ".partial")
            temporary.write_bytes(data)
            temporary.replace(path)
        previous[name] = sha(path)
    manifest.write_text(json.dumps(previous, indent=2) + "\n")
    return directory, names


def recovery_files(files, identity, *, compact_selector=False):
    recovery = files.copy()
    if identity["model"] == "pi2" and b"uart_2ndstage=1" in files["config.txt"].splitlines():
        # The ROM loads partition 1's bootcode before config.txt or slot selection.
        # Switch on its embedded UART setting only in this local recovery copy.
        code = files["bootcode.bin"]
        if code.count(b"BOOT_UART=0") + code.count(b"BOOT_UART=1") != 1:
            raise ValueError("Expected a single BOOT_UART setting in Pi 2 bootcode.bin")
        recovery["bootcode.bin"] = code.replace(b"BOOT_UART=0", b"BOOT_UART=1")
        mark_slot(recovery, identity["model"], identity["serial"])
    # Pi 2 bootcode can stall after reading the padded 512-byte file. A short
    # file still has a dedicated data sector for the updater's A/B commit.
    recovery["autoboot.txt"] = selector(2, compact=identity["model"] == "pi2" or compact_selector)
    recovery["fleet.id"] = (json.dumps(identity, sort_keys=True) + "\n").encode()
    recovery["card.env"] = f"fleet_card_id={identity['card_id']}\n".encode()
    return recovery


def make_image(files, identity, image, *, compact_selector=False):
    with tempfile.TemporaryDirectory(dir=image.parent) as tmp:
        work = Path(tmp)
        recovery = recovery_files(files, identity, compact_selector=compact_selector)
        make_fat(recovery, work / "recovery.fat")
        make_fat(files, work / "slot.fat")
        with image.open("w+b") as stream:
            stream.write(mbr(identity["card_id"]))
            stream.truncate(IMAGE_BYTES)
            for part in (1, 2, 3):
                stream.seek(STARTS[part] * SECTOR)
                with (work / ("recovery.fat" if part == 1 else "slot.fat")).open("rb") as source:
                    shutil.copyfileobj(source, stream, 1024 * 1024)
        with image.open("rb") as stream:
            fat = Fat(stream, STARTS[1] * SECTOR)
            _, selector_size = fat.selector_region()
            if fat.file("AUTOBOOTTXT") != recovery["autoboot.txt"]:
                raise ValueError("SD selector failed read-back verification")
            assert fat.metadata("FLEET   ID ") == identity
    image.with_suffix(".img.sha256").write_text(f"{sha(image)}  {image.name}\n")
    return selector_size


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", choices=DTBS, required=True)
    parser.add_argument("--serial", required=True, help="Pi serial, matching fleet.yaml")
    parser.add_argument("--server", required=True, help="PXE Fleet server's fixed LAN IPv4 address")
    parser.add_argument("--firmware-revision")
    parser.add_argument("--compact-selector", action="store_true",
                        help="Use a 64-byte autoboot.txt (default on Pi 2, requires an updated Fleet agent)")
    parser.add_argument("--boot-option", action="append", default=[])
    args = parser.parse_args()
    if args.firmware_revision is None:
        args.firmware_revision = PI2_FIRMWARE_REVISION if args.model == "pi2" else FIRMWARE_REVISION
    serial = normalized_serial(args.serial)
    server = str(ipaddress.IPv4Address(args.server))
    overlays = boot_options(args.boot_option)
    binaries = BASE / "out/bin" / args.model
    import subprocess
    subprocess.run(["sha256sum", "--check", "SHA256SUMS"], cwd=binaries, check=True)
    destination = BASE / "out" / f"{serial}-{args.model}"
    if destination.exists():
        raise ValueError(f"{destination.name} exists; move it aside before preparing another image")
    source, _ = firmware(args.model, args.firmware_revision, overlays)
    files, metadata = slot_files(source, binaries / "u-boot.bin", args.model, serial, server, args.boot_option)
    identity = {"format": FORMAT, "card_id": secrets.token_hex(16), "model": args.model, "serial": serial}
    with tempfile.TemporaryDirectory(dir=BASE / "out", prefix="prepare-") as tmp:
        work = Path(tmp)
        card = work / "sd"
        card.mkdir()
        for name, data in files.items():
            path = card / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        for name in ("COPYING", "UBOOT-LICENSING", "uboot.config"):
            shutil.copy2(binaries / name, work / name)
        (work / "boot.cmd").write_text(boot_script(args.model, serial, server))
        selector_size = make_image(files, identity, work / "boot.img", compact_selector=args.compact_selector)
        (work / "metadata.json").write_text(json.dumps({**metadata, **identity,
            "server": server, "firmware_revision": args.firmware_revision, "uboot_version": UBOOT_VERSION,
            "uboot_source": ("https://git.u-boot-project.org/u-boot/u-boot/-/releases/"
                             f"v{UBOOT_VERSION}/downloads/u-boot-{UBOOT_VERSION}.tar.bz2"),
            "boot_options": args.boot_option, "compact_selector": selector_size < SECTOR}, indent=2) + "\n")
        work.rename(destination)
    print(f"Prepared out/{destination.name}/boot.img (recovery + A/B slots). Flash with Raspberry Pi Imager (Use custom).")


if __name__ == "__main__":
    main()
