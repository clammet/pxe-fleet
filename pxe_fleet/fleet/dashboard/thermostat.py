"""Write-only thermostat configuration, kept out of Fleet configuration and reports."""
import re
import stat
import tomllib
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..ram import MAX_FILE
from ..util import atomic_write
from .config import Conflict, suffix

APP = "pxe-mqtt-thermostat"


def seed_path(storage, client, *, create=False):
    layout = client.get("alpine", {}).get("appdata") or {}
    if not storage or layout.get("name") != APP or "config.toml" not in layout.get("seed", []):
        return None
    directory = storage
    for name in ("private", suffix(client["serial"]), APP):
        directory = directory / name
        if directory.is_symlink():
            raise ValueError("Unsafe thermostat configuration directory.")
        if create:
            directory.mkdir(mode=0o700, exist_ok=True)
    return directory / "config.toml"


def revision(path):
    # Detect concurrent replacements without reading or hashing credentials.
    try:
        info = path.lstat()
    except FileNotFoundError:
        return "missing"
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Expected a regular thermostat configuration file.")
    return f"{info.st_ino}-{info.st_mtime_ns}"


def validate_toml(text):
    if not isinstance(text, str) or not text.strip() or len(text.encode()) > MAX_FILE:
        raise ValueError("Paste a complete config.toml of at most 4 KiB.")
    try:
        config = tomllib.loads(text)
    except (ValueError, RecursionError, OverflowError):
        # Parser errors can include the input, including the MQTT password.
        raise ValueError("Invalid TOML. Check quoting and section names.") from None
    for key in ("device_id", "name", "timezone", "serial_device"):
        if not isinstance(config.get(key), str) or not config[key].strip():
            raise ValueError(f"Set {key} in config.toml.")
    if not re.fullmatch("[a-z0-9][a-z0-9_-]{0,39}", config["device_id"]):
        raise ValueError("Invalid thermostat device_id.")
    try:
        ZoneInfo(config["timezone"])
    except (ValueError, ZoneInfoNotFoundError):
        raise ValueError("Enter a valid IANA timezone.") from None
    mqtt = config.get("mqtt")
    if not isinstance(mqtt, dict) or not isinstance(mqtt.get("host"), str) or not mqtt["host"].strip():
        raise ValueError("Set host in the [mqtt] section.")
    port = mqtt.get("port", 1883)
    if type(port) is not int or not 1 <= port <= 65535 or type(mqtt.get("tls", False)) is not bool:
        raise ValueError("Check the MQTT port and TLS setting.")
    username, password = mqtt.get("username", ""), mqtt.get("password", "")
    if not isinstance(username, str) or not isinstance(password, str) or bool(username) != bool(password):
        raise ValueError("Provide both MQTT username and password or omit both.")


def save_seed(storage, config, request):
    serial = suffix(request["serial"])
    client = next((c for c in config.get("clients", []) if suffix(c["serial"]) == serial), None)
    path = seed_path(storage, client or {})
    if not path:
        raise ValueError("This client does not support thermostat configuration.")
    text = request["toml"]
    validate_toml(text)
    if request["revision"] != revision(path):
        raise Conflict("config.toml changed. Reopen the form before replacing it.")
    seed_path(storage, client, create=True)
    atomic_write(path, text, 0o600)
