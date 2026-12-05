import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit


ARCHITECTURES = {"aarch64", "x86_64"}
QUADLET_SUFFIXES = {".container", ".network", ".volume"}


@dataclass(frozen=True)
class Installer:
    archive: Path
    sha256: str


@dataclass(frozen=True)
class RpmRepository:
    url: str
    public_key: bytes


@dataclass(frozen=True)
class Client:
    mac: str
    hostname: str
    arch: str
    quadlets: dict[str, bytes]
    rpm_packages: list[str] = field(default_factory=list)
    rpm_repositories: dict[str, RpmRepository] = field(default_factory=dict)


@dataclass(frozen=True)
class Fleet:
    base_url: str
    installers: dict[str, Installer]
    ssh_keys: list[str]
    clients: list[Client]


def fields(value, required, optional, label):
    if not isinstance(value, dict) or not required <= value.keys() <= required | optional:
        raise ValueError(f"Invalid {label} fields. Required: {', '.join(sorted(required))}")


def matches(value, pattern, label):
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise ValueError(f"Invalid {label}: {value!r}")
    return value


def local_path(root, value):
    if not isinstance(value, str) or not value or Path(value).is_absolute():
        raise ValueError("Input paths must be relative to the configuration file")
    return root / value


def quadlets(root, paths):
    if not isinstance(paths, list):
        raise ValueError("quadlets must be an array of file paths")
    files = {}
    for source in paths:
        path = local_path(root, source)
        name = matches(path.name, r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", "Quadlet filename")
        if path.suffix not in QUADLET_SUFFIXES or name in files or not path.is_file():
            raise ValueError(f"Invalid or repeated Quadlet file: {source}")
        files[name] = path.read_bytes()
    return files


def rpm_repositories(root, sources):
    if not isinstance(sources, dict):
        raise ValueError("rpm_repositories must be a mapping of repository names to URL and key_file")
    repos = {}
    for name, source in sources.items():
        matches(name, r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", "RPM repository name")
        fields(source, {"url", "key_file"}, set(), f"RPM repository {name}")
        url = matches(source["url"], r"https://[^\x00-\x20\x7f?#]+", f"RPM repository {name} URL")
        parsed = urlsplit(url)
        if not parsed.hostname or parsed.username is not None or parsed.port == 0:
            raise ValueError(f"RPM repository {name} requires an HTTPS URL without credentials")
        path = local_path(root, source["key_file"])
        if not path.is_file():
            raise ValueError(f"Missing RPM repository public key: {path}")
        key = path.read_bytes().strip()
        lines = key.splitlines()
        if (lines[:1] != [b"-----BEGIN PGP PUBLIC KEY BLOCK-----"]
                or lines[-1:] != [b"-----END PGP PUBLIC KEY BLOCK-----"]
                or len(lines) < 3 or any(line.startswith(b"-----") for line in lines[1:-1])):
            raise ValueError(f"Expected one ASCII-armored OpenPGP public key block: {path}")
        repos[name] = RpmRepository(url, key + b"\n")
    return repos


def client_rpm(spec, repos, hostname):
    fields(spec, set(), {"packages", "repositories"}, f"client {hostname} RPM config")
    packages = spec.get("packages", [])
    if not isinstance(packages, list):
        raise ValueError(f"{hostname}: rpm.packages must be an array of package names")
    for name in packages:
        matches(name, r"[a-zA-Z0-9_][a-zA-Z0-9_.+-]*", f"{hostname} RPM package name")

    names = spec.get("repositories", [])
    if not isinstance(names, list):
        raise ValueError(f"{hostname}: rpm.repositories must be an array of repository names")
    selected = {}
    for name in names:
        if not isinstance(name, str) or name not in repos or name in selected:
            raise ValueError(f"{hostname}: unknown or repeated RPM repository: {name!r}")
        selected[name] = repos[name]
    return packages, selected


def load(path):
    raw = json.loads(path.read_text())
    fields(raw, {"base_url", "installers", "ssh_authorized_keys", "clients"}, {"rpm_repositories"}, "fleet")
    url = matches(raw["base_url"], r"https?://[a-zA-Z0-9.-]+(?::[0-9]+)?(?:/[a-zA-Z0-9_.-]+)*/?",
                  "base_url")
    parsed = urlsplit(url)
    if parsed.port == 0 or any(part in {".", ".."} for part in parsed.path.split("/")):
        raise ValueError("Invalid base_url port or path")

    sources = raw["installers"]
    if not isinstance(sources, dict) or not sources or sources.keys() - ARCHITECTURES:
        raise ValueError("installers must map aarch64 or x86_64 to an archive and sha256")
    installers = {}
    for arch, source in sources.items():
        fields(source, {"archive", "sha256"}, set(), f"{arch} installer")
        installers[arch] = Installer(local_path(path.parent, source["archive"]),
                                     matches(source["sha256"], r"[a-fA-F0-9]{64}", "SHA-256").lower())

    keys = raw["ssh_authorized_keys"]
    if not isinstance(keys, list) or not keys:
        raise ValueError("ssh_authorized_keys must contain at least one OpenSSH public key")
    for key in keys:
        matches(key, r"(?:ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(?:256|384|521)|"
                     r"sk-ssh-ed25519@openssh\.com|sk-ecdsa-sha2-nistp256@openssh\.com) "
                     r"[A-Za-z0-9+/]+={0,2}(?: [^\x00-\x1f\x7f]*)?", "SSH public key")

    if not isinstance(raw["clients"], list) or not raw["clients"]:
        raise ValueError("clients must contain at least one client")
    repos = rpm_repositories(path.parent, raw.get("rpm_repositories", {}))
    clients, macs, hostnames = [], set(), set()
    for spec in raw["clients"]:
        fields(spec, {"mac", "hostname", "arch"}, {"quadlets", "rpm"}, "client")
        mac = matches(spec["mac"], r"(?:[a-fA-F0-9]{2}:){5}[a-fA-F0-9]{2}", "MAC address")
        mac = mac.lower().replace(":", "-")
        hostname = matches(spec["hostname"], r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", "hostname")
        arch = spec["arch"]
        if not isinstance(arch, str) or arch not in installers:
            raise ValueError(f"{hostname} needs a configured installer for its architecture")
        if mac in macs or hostname in hostnames:
            raise ValueError(f"Repeated MAC address or hostname: {mac} / {hostname}")
        macs.add(mac)
        hostnames.add(hostname)
        packages, client_repos = client_rpm(spec.get("rpm", {}), repos, hostname)
        clients.append(Client(mac, hostname, arch, quadlets(path.parent, spec.get("quadlets", [])),
                              packages, client_repos))
    return Fleet(url.rstrip("/"), installers, keys, clients)
