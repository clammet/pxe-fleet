"""Build an Alpine ARMv7 root alongside the matching Raspberry Pi boot files."""
from contextlib import contextmanager
import gzip
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import tarfile
import tempfile

from . import images
from .build import chroot_mounts, install_authorized_keys, put
from .config import https
from .util import capture, digest, run

HERE = Path(__file__).resolve().parent
MIRROR = "https://dl-cdn.alpinelinux.org/alpine/v3.24"
MINIROOT = MIRROR + "/releases/armv7/alpine-minirootfs-3.24.4-armv7.tar.gz"
PACKAGES = ("openrc", "busybox-openrc", "eudev", "eudev-openrc", "python3", "mount",
            "findmnt", "kmod", "tzdata", "ifupdown-ng", "chrony", "chrony-openrc")
MAX_BUNDLE = 16 * 1024**2


def miniroot(cache):
    with images.open_url(MINIROOT + ".sha256") as stream:
        value = stream.read(512).decode().split()
    if len(value) != 2 or not re.fullmatch(r"[a-f0-9]{64}", value[0]) or value[1] != MINIROOT.rsplit("/", 1)[-1]:
        raise ValueError("Invalid Alpine minirootfs checksum")
    return images.fetch_verified(MINIROOT, cache / "alpine" / (value[0] + ".tar.gz"), value[0])


def resolve_bundle(source):
    """Resolve GitHub's latest stable release to a specific asset and digest."""
    with images.open_url(source["release_url"]) as stream:
        limit = 1024**2
        body = stream.read(limit + 1)
    if len(body) > limit:
        raise ValueError("Alpine release metadata exceeds its size limit")
    release = json.loads(body)
    if (not isinstance(release, dict) or release.get("draft") or release.get("prerelease")
            or not isinstance(release.get("assets"), list)):
        raise ValueError("Expected a published, stable Alpine bundle release")
    assets = [asset for asset in release["assets"]
              if isinstance(asset, dict) and asset.get("name") == source["asset"]]
    if len(assets) != 1:
        raise ValueError(f"Expected exactly one Alpine release asset named {source['asset']}")
    asset = assets[0]
    checksum = re.fullmatch(r"sha256:([a-f0-9]{64})", str(asset.get("digest")))
    size = asset.get("size")
    if asset.get("state") != "uploaded" or not checksum or type(size) is not int or not 0 < size <= MAX_BUNDLE:
        raise ValueError("Alpine release asset must be uploaded with a SHA-256 and a valid size")
    return {"url": https(asset.get("browser_download_url")), "sha256": checksum[1]}


def install_bundle(root, spec, cache):
    archive = images.fetch_verified(spec["url"], cache / "bundles" / (spec["sha256"] + ".tar.gz"), spec["sha256"])
    if archive.stat().st_size > MAX_BUNDLE:
        raise ValueError("Alpine application bundle exceeds its size limit")
    with gzip.open(archive, "rb") as stream, tarfile.open(fileobj=stream, mode="r|") as bundle:
        total = 0
        seen = set()
        for member in bundle:
            path = PurePosixPath(member.name)
            total += member.size
            if (total > MAX_BUNDLE or len(seen) >= 2048 or path in seen or not member.isfile()
                    or path.is_absolute() or ".." in path.parts
                    or not (path.is_relative_to("usr/local") or path.parent == PurePosixPath("etc/init.d"))
                    or member.mode & ~0o777):
                raise ValueError("Invalid file in Alpine application bundle")
            seen.add(path)
            target = root / path
            # Validate resolved locations before writing through existing package symlinks.
            if target.exists() or not target.resolve().is_relative_to(root.resolve()):
                raise ValueError(f"Alpine bundle path is already in use: {path}")
            put(root, str(path), bundle.extractfile(member).read(), member.mode & 0o755)


@contextmanager
def userspace(cache, packages):
    archive = miniroot(cache)
    with tempfile.TemporaryDirectory(prefix="userspace-", dir=archive.parent) as tmp:
        root = Path(tmp)
        run(["tar", "-xzf", archive, "-C", root])
        put(root, "etc/resolv.conf", Path("/etc/resolv.conf").read_bytes())
        put(root, "etc/apk/repositories", f"{MIRROR}/main\n{MIRROR}/community\n")
        with chroot_mounts(root):
            apk = ["chroot", root, "apk"]
            run([*apk, "upgrade", "--no-cache"])
            run([*apk, "add", "--no-cache", *PACKAGES, *packages])
            installed = sorted(capture([*apk, "info", "-v"]).splitlines())
        yield root, digest([archive.stem, installed])


def configure_ssh(root, keys):
    if not keys:
        return
    install_authorized_keys(root, keys)
    # OpenRC generates a fresh host identity in the RAM overlay at boot.
    put(root, "etc/ssh/sshd_config",
        "HostKey /etc/ssh/ssh_host_ed25519_key\nAllowUsers root\n"
        "PermitRootLogin prohibit-password\nAuthenticationMethods publickey\n"
        "PasswordAuthentication no\nKbdInteractiveAuthentication no\nSubsystem sftp internal-sftp\n")
    put(root, "etc/conf.d/sshd",
        "key_types_to_generate=ed25519\nrc_before=fleet-alpine\n"
        "start_post() { ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub; }\n")
    link = root / "etc/runlevels/default/sshd"
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to("../../init.d/sshd")


def build_root(root, base, alpine_base, spec, generation, token, cache):
    run(["cp", "-a", "--reflink=auto", alpine_base, root])
    configure_ssh(root, spec["ssh_authorized_keys"])
    account = spec["alpine"]["appdata"]
    if account:
        name = account["name"]
        run(["chroot", root, "addgroup", "-S", "-g", account["gid"], name])
        run(["chroot", root, "adduser", "-S", "-D", "-H", "-u", account["uid"], "-G", name, name])
        for group in account["groups"]:
            run(["chroot", root, "addgroup", name, group])
    bundle = spec["alpine"]["bundle"]
    if bundle:
        install_bundle(root, bundle, cache)
    for name in spec["alpine"]["services"]:
        service = root / "etc/init.d" / name
        if not service.is_file() or not service.stat().st_mode & 0o111:
            raise ValueError(f"Alpine service {name} is missing or non-executable")
    for source, target in (("alpine_client.py", "alpine_client.py"), ("client.py", "client.py"),
                           ("sdclient.py", "fleet_sd.py"), ("sd_layout.py", "fleet_sd_layout.py")):
        put(root, "usr/local/lib/pxe-fleet/" + target, (HERE / source).read_bytes())
    for asset in ("fleet-alpine", "fleet-ram-log"):
        put(root, "etc/init.d/" + asset, (HERE.parent / "assets" / asset).read_bytes(), 0o755)
    for level, name in (("sysinit", "devfs"), ("sysinit", "udev"), ("sysinit", "udev-trigger"),
                        ("boot", "fleet-ram-log"), ("boot", "hostname"), ("boot", "networking"),
                        ("default", "chronyd"), ("default", "fleet-alpine")):
        link = root / "etc/runlevels" / level / name
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to("../../init.d/" + name)
    put(root, "etc/inittab", "::sysinit:/sbin/openrc sysinit\n::sysinit:/sbin/openrc boot\n"
        "::wait:/sbin/openrc default\n::shutdown:/sbin/openrc shutdown\n")
    put(root, "etc/hostname", spec["hostname"] + "\n")
    put(root, "etc/network/interfaces", "auto lo\niface lo inet loopback\nauto eth0\niface eth0 inet dhcp\n")
    put(root, "etc/chrony/chrony.conf", "pool pool.ntp.org iburst\nmakestep 1.0 3\n")

    put(root, "etc/resolv.conf", "".join(f"nameserver {ip}\n" for ip in spec["dns"]))
    put(root, "etc/fstab", "# Root, application state and temporary files are mounted by Fleet.\n")
    put(root, "etc/pxe-fleet.json", json.dumps({**spec, "generation": generation, "token": token}), 0o600)
    boot = root / "boot/firmware"
    boot.parent.mkdir(exist_ok=True)
    shutil.copytree(base / "boot/firmware", boot)
    kernel_hash = images.file_hash(boot / "fleet-kernel-v7")
    versions = sorted((base / "lib/modules").glob("*-rpi-v7"))
    selected = next((path for path in versions
                     if images.file_hash(base / "boot" / ("vmlinuz-" + path.name)) == kernel_hash), None)
    if selected is None:
        raise RuntimeError("Matching Raspberry Pi v7 kernel modules are missing")
    shutil.copytree(selected, root / "lib/modules" / selected.name, symlinks=True)
    return boot
