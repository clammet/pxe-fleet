"""Edit only the supported PXE Fleet client fields, preserving other settings."""

from copy import deepcopy
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

import yaml
from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError
from ruamel.yaml.scalarstring import DoubleQuotedScalarString

from ..config import parse_config, read_config, ssh_keys, validate

TEMPLATE = Path(__file__).with_name("thermostat.yaml")
FIELDS = {"hostname", "ip", "model", "sd_updates", "boot_options", "os_storage",
          "ram_root_size", "ram_data_size", "ssh_authorized_keys"}


class Conflict(ValueError):
    """An operator is editing a stale copy of the configuration."""


def suffix(serial):
    if not isinstance(serial, str) or not re.fullmatch(r"(?:0x)?[a-fA-F0-9]{8,16}", serial):
        raise ValueError("Enter the Pi serial as 8–16 hexadecimal digits.")
    return serial.lower()[-8:]


def client_view(client):
    alpine = "alpine" in client
    return {
        "serial": suffix(client["serial"]),
        "hostname": client["hostname"],
        "ip": client["ip"],
        "model": client["model"],
        "alpine": alpine,
        "os_storage": client.get("os_storage", "nfs"),
        "sd_updates": client.get("sd_updates", True),
        "boot_options": client.get("boot_options", []),
        "ssh_authorized_keys": client.get("ssh_authorized_keys"),
        "ram_root_size": client.get("ram_root_size", "256M" if alpine else "50%"),
        "ram_data_size": client.get("ram_data_size", "8M" if alpine else "10%"),
    }


def thermostat_profile():
    return yaml.safe_load(TEMPLATE.read_text())["clients"][0]


def yaml_hostname(hostname):
    # PyYAML treats these valid hostnames as booleans when left unquoted.
    if hostname in ("yes", "no", "on", "off"):
        return DoubleQuotedScalarString(hostname)
    return hostname


def validate_public_keys(value):
    for key in ssh_keys(value):
        result = subprocess.run(["ssh-keygen", "-lf", "-"], input=(key + "\n").encode(),
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if result.returncode:
            raise ValueError("Enter a valid OpenSSH public key on each line.")


def change(config, request, registered):
    action = request["action"]
    if action == "ssh":
        keys = request["ssh_authorized_keys"]
        validate_public_keys(keys)
        config["ssh_authorized_keys"] = keys
        validate(config, require_client=False)
        return
    serial = suffix(request["serial"])
    clients = config.setdefault("clients", [])
    index = next((i for i, c in enumerate(clients) if suffix(c["serial"]) == serial), None)
    if action == "add":
        if index is not None or serial in registered:
            raise ValueError("This serial suffix already exists in the configuration or controller state.")
        if request["profile"] == "thermostat":
            client = thermostat_profile()
        elif request["profile"] == "pi":
            client = {}
        else:
            raise ValueError("Unknown client profile.")
        client["serial"] = serial
        clients.append(client)
    elif action in ("edit", "remove") and index is not None:
        client = clients[index]
        if action == "remove":
            clients.pop(index)
            validate(config, require_client=False)
            return
    else:
        raise ValueError("Unknown client or action.")
    fields = request["fields"]
    if not isinstance(fields, dict) or fields.keys() - FIELDS:
        raise ValueError("Unsupported client setting.")
    if action == "add" and not {"ip", "hostname"} <= fields.keys():
        raise ValueError("Enter a hostname and a reserved IPv4 address.")
    if action == "edit":
        current = client_view(client)
        if fields.get("os_storage", current["os_storage"]) != current["os_storage"]:
            raise ValueError("Storage is chosen when adding a client.")
        fields = {k: v for k, v in fields.items() if v != current[k] or type(v) is not type(current[k])}
    if "ssh_authorized_keys" in fields:
        if fields["ssh_authorized_keys"] is None:
            client.pop("ssh_authorized_keys", None)
            fields = {k: v for k, v in fields.items() if k != "ssh_authorized_keys"}
        else:
            validate_public_keys(fields["ssh_authorized_keys"])
    client.update(fields)
    validate(config)


def encode(original, before, after):
    if original.lstrip().startswith(b"{"):
        try:
            json.loads(original)
        except ValueError:
            pass
        else:
            return (json.dumps(after, indent=2) + "\n").encode()
    # Fleet reads with PyYAML. Verify the round-trip editor hasn't changed
    # unrelated values (e.g. YAML 1.1 booleans, aliases or numeric strings).
    editor = YAML(typ="rt")
    editor.preserve_quotes = True
    editor.indent(mapping=2, sequence=4, offset=2)
    try:
        doc = editor.load(original)
        if before.get("ssh_authorized_keys") != after.get("ssh_authorized_keys"):
            doc["ssh_authorized_keys"] = after["ssh_authorized_keys"]
        clients = doc.setdefault("clients", []) if "clients" in after else []
        retained = {suffix(c["serial"]) for c in after.get("clients", [])}
        for i, old in enumerate(before.get("clients", [])):
            if suffix(old["serial"]) not in retained:
                del clients[i]
                break
            if "ssh_authorized_keys" not in after["clients"][i]:
                clients[i].pop("ssh_authorized_keys", None)
            for key, value in after["clients"][i].items():
                if old.get(key) != value:
                    clients[i][key] = yaml_hostname(value) if key == "hostname" else value
        if len(after.get("clients", [])) > len(clients):
            new = after["clients"][-1].copy()
            new["serial"] = DoubleQuotedScalarString(new["serial"])
            new["hostname"] = yaml_hostname(new["hostname"])
            clients.append(new)
        stream = StringIO()
        editor.dump(doc, stream)
        data = stream.getvalue().encode()
        if json.dumps(yaml.safe_load(data), sort_keys=True) == json.dumps(after, sort_keys=True):
            return data
    except (YAMLError, yaml.YAMLError, TypeError, ValueError, KeyError):
        pass
    raise ValueError("Cannot safely round-trip this YAML. Edit the configuration directly.")


class Config:
    def __init__(self, path=None, demo=None):
        self.path = path.resolve() if path else None
        self.demo = demo

    def read(self):
        data = read_config(self.path) if self.path else self.demo
        config = parse_config(data)
        validate(config, require_client=False)
        return data, config, sha256(data).hexdigest()

    def writable(self):
        return self.path is None or (
            os.access(self.path.parent, os.W_OK)
            and not os.statvfs(self.path).f_flag & os.ST_RDONLY
        )

    def save(self, request, registered):
        if not self.writable():
            raise ValueError("The Fleet configuration is mounted read-only.")
        data, config, version = self.read()
        if request["version"] != version:
            raise Conflict("Configuration changed. Close this form and refresh before editing again.")
        updated = deepcopy(config)
        change(updated, request, registered)
        if updated == config:
            return
        result = encode(data, config, updated)
        if not self.path:
            self.demo = result
            return
        with tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False) as out:
            pending = Path(out.name)
            try:
                meta = self.path.stat()
                out.write(result)
                out.flush()
                current = os.fstat(out.fileno())
                if (current.st_uid, current.st_gid) != (meta.st_uid, meta.st_gid):
                    os.fchown(out.fileno(), meta.st_uid, meta.st_gid)
                os.fchmod(out.fileno(), meta.st_mode & 0o777)
                os.fsync(out.fileno())
                if self.path.read_bytes() != data:
                    raise Conflict("Configuration changed while saving. Refresh and try again.")
                pending.replace(self.path)
            finally:
                pending.unlink(missing_ok=True)
