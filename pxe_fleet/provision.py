import base64
import hashlib
import re
import shlex
import shutil
import tarfile
import tempfile
from pathlib import Path, PurePosixPath


CHUNK_SIZE = 1024 * 1024


def write(path, contents):
    path.write_text(contents, encoding="utf-8")
    path.chmod(0o644)


def installer_files(source, arch, target):
    """Copy the files used by iPXE and by KIWI's disk install and kexec."""
    with source.archive.open("rb") as stream:
        digest = hashlib.sha256()
        for chunk in iter(lambda: stream.read(CHUNK_SIZE), b""):
            digest.update(chunk)
        if digest.hexdigest() != source.sha256:
            raise ValueError(f"Archive SHA-256 mismatch: {source.archive}")
        stream.seek(0)
        with tarfile.open(fileobj=stream, mode="r:") as archive:
            members = {}
            for member in archive:
                name = member.name.removeprefix("./")
                if name in members:
                    raise ValueError(f"Duplicate archive member: {name}")
                members[name] = member

            pattern = rf"(openSUSE-MicroOS\.{arch}-[0-9][a-zA-Z0-9_.-]*)\.xz"
            images = [match[1] for name in members if (match := re.fullmatch(pattern, name))]
            if len(images) != 1:
                raise ValueError(f"Expected one {arch} MicroOS disk image in the KIWI archive")
            name = images[0]
            boot_kernel = f"pxeboot.{name}.kernel"
            files = [f"{name}.{suffix}" for suffix in ("xz", "sha256", "initrd", "config.bootoptions")]
            files += [boot_kernel, f"pxeboot.{name}.initrd"]
            for filename in files:
                member = members.get(filename)
                if member is None or not member.isfile() or member.size == 0:
                    raise ValueError(f"Missing or invalid KIWI file: {filename}")
                with archive.extractfile(member) as data, (target / filename).open("wb") as output:
                    shutil.copyfileobj(data, output, CHUNK_SIZE)
                (target / filename).chmod(0o644)

            # KIWI normally archives this relative alias for its kexec download.
            kernel = members.get(f"{name}.kernel")
            if kernel is None or not kernel.issym() or kernel.linkname != boot_kernel:
                raise ValueError(f"Missing or invalid KIWI kernel alias: {name}.kernel")
            (target / f"{name}.kernel").symlink_to(boot_kernel)
    return name


def ipxe(client, base, image):
    installer = f"{base}/{client.arch}"
    combustion = f"{base}/clients/{client.mac}.sh"
    kernel = " ".join((
        f"kernel {installer}/pxeboot.{image}.kernel",
        "rd.neednet=1 ip=dhcp BOOTIF=01-${netX/mac:hexhyp}",
        "rd.kiwi.install.pxe",
        f"rd.kiwi.install.image={installer}/{image}.xz",
        "rd.kiwi.install.pass.bootparam",
        f"combustion.url={combustion}",
    ))
    return f"""#!ipxe
menu {client.hostname} - openSUSE MicroOS
item leave Continue firmware boot
item install Install MicroOS (erases the selected disk)
choose --default leave --timeout 10000 action || exit
goto ${{action}}

:leave
exit

:install
{kernel} || exit
initrd {installer}/pxeboot.{image}.initrd || exit
boot || exit
"""


def payload(path, contents):
    encoded = base64.encodebytes(contents).decode("ascii")
    return f"base64 -d > {shlex.quote(str(path))} <<'PXE_FLEET_PAYLOAD'\n{encoded}PXE_FLEET_PAYLOAD\n"


def rpm_setup(client):
    statements = []
    if client.rpm_repositories:
        zypp_dir = PurePosixPath("/etc/zypp")
        repo_dir = zypp_dir / "repos.d"
        key_dir = zypp_dir / "pxe-fleet-keys"
        statements.append(f"install -d -m 0755 {repo_dir} {key_dir}\n")
        aliases = []
        for name, repo in client.rpm_repositories.items():
            alias = f"pxe-fleet-{name}"
            aliases.append(alias)
            key = key_dir / f"{alias}.asc"
            statements.append(payload(key, repo.public_key))
            statements.append(f"rpmkeys --import {shlex.quote(str(key))}\n")
            statements.append(payload(repo_dir / f"{alias}.repo", f"""[{alias}]
name={alias}
baseurl={repo.url}
type=rpm-md
enabled=1
autorefresh=1
gpgcheck=1
repo_gpgcheck=1
pkg_gpgcheck=1
gpgkey=file://{key}
""".encode()))
        statements.append(shlex.join(["zypper", "--non-interactive", "refresh", "--", *aliases]) + "\n")
    if client.rpm_packages:
        statements.append(shlex.join(["zypper", "--non-interactive", "install", "--no-recommends",
                                      "--", *client.rpm_packages]) + "\n")
    return statements


def combustion(client, keys):
    quadlet_dir = PurePosixPath("/etc/containers/systemd")
    statements = [
        "#!/bin/bash\n# combustion: network\nset -euo pipefail\numask 022\n",
        *rpm_setup(client),
        f"printf '%s\\n' {shlex.quote(client.hostname)} > /etc/hostname\n",
        "install -d -m 0700 /root/.ssh\n",
        payload("/root/.ssh/authorized_keys", ("\n".join(keys) + "\n").encode()),
        "chmod 0600 /root/.ssh/authorized_keys\n",
        "install -d -m 0755 /etc/ssh/sshd_config.d /etc/containers/systemd\n",
        payload("/etc/ssh/sshd_config.d/00-pxe-fleet.conf",
                b"PermitRootLogin prohibit-password\nPasswordAuthentication no\nKbdInteractiveAuthentication no\n"),
    ]
    statements.extend(payload(quadlet_dir / name, data) for name, data in client.quadlets.items())
    statements.append("""if command -v firewall-offline-cmd >/dev/null; then
    firewall-offline-cmd --add-service=ssh
fi
systemctl enable sshd.service podman-auto-update.timer
""")
    return "".join(statements)


def build(fleet, destination):
    if destination.exists() or destination.is_symlink():
        raise ValueError(f"Output already exists: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".pxe-fleet-") as temporary:
        stage = Path(temporary) / "bundle"
        stage.mkdir()
        stage.chmod(0o755)
        images = {}
        for arch in sorted({client.arch for client in fleet.clients}):
            folder = stage / arch
            folder.mkdir()
            folder.chmod(0o755)
            images[arch] = installer_files(fleet.installers[arch], arch, folder)
        clients = stage / "clients"
        clients.mkdir()
        clients.chmod(0o755)
        for client in fleet.clients:
            write(clients / f"{client.mac}.ipxe", ipxe(client, fleet.base_url, images[client.arch]))
            write(clients / f"{client.mac}.sh", combustion(client, fleet.ssh_keys))
        write(stage / "boot.ipxe", f"#!ipxe\nchain {fleet.base_url}/clients/${{netX/mac:hexhyp}}.ipxe || exit\n")
        stage.rename(destination)
