"""HTTPS transport for RAM roots, private app snapshots and SSH host keys."""
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import shutil
import ssl
import stat
import tempfile
import time

from .util import atomic_write, canonical, run, write_json

MAX_STATE = 16 * 1024
MAX_FILE = 4096


class Server(ThreadingHTTPServer):
    def __init__(self, address, store, context):
        self.context = context
        super().__init__(address, handler(store))

    def get_request(self):
        connection, address = super().get_request()
        try:
            return self.context.wrap_socket(connection, server_side=True, do_handshake_on_connect=False), address
        except BaseException:
            connection.close()
            raise


def identity(directory):
    pem = directory / "ram-https.pem"
    if not pem.exists():
        with tempfile.TemporaryDirectory(dir=directory) as tmp:
            key, cert = Path(tmp) / "key", Path(tmp) / "cert"
            run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
                 "-nodes", "-days", "3650", "-subj", "/CN=PXE Fleet", "-keyout", key, "-out", cert])
            atomic_write(pem, key.read_bytes() + cert.read_bytes(), 0o600)
    der = run(["openssl", "x509", "-in", pem, "-outform", "DER"], capture_output=True).stdout
    public = run(["openssl", "x509", "-in", pem, "-pubkey", "-noout"], capture_output=True).stdout
    spki = run(["openssl", "pkey", "-pubin", "-outform", "DER"], input=public, capture_output=True).stdout
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(pem)
    return context, {"certificate": hashlib.sha256(der).hexdigest(),
                     "public_key": base64.b64encode(hashlib.sha256(spki).digest()).decode()}


def read_file(path):
    # Seeds and snapshots live outside the NFS tree and are written by the host.
    with path.open("rb") as stream:
        data = stream.read(MAX_FILE + 1)
    if len(data) > MAX_FILE:
        raise ValueError("RAM appdata file exceeds its limit")
    return data.decode()


def read_legacy(root, serial, app, name):
    # Old appdata was writable over NFS. Walk it with directory descriptors so
    # migrating settings cannot follow a Pi-controlled symlink on the server.
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for component in ("appdata", serial, app):
            child = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = child
        with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory), "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("Legacy appdata must be a regular file")
            data = stream.read(MAX_FILE + 1)
            if len(data) > MAX_FILE:
                raise ValueError("Legacy appdata file exceeds its limit")
            return data.decode()
    finally:
        os.close(directory)


def state_reply(directory, appdata, update=None, legacy=None):
    snapshot = directory / "snapshot.json"
    if snapshot.exists():
        current = json.loads(snapshot.read_text())
    else:
        files = {}
        for name in appdata["sync"]:
            try:
                files[name] = read_file(directory / name)
            except FileNotFoundError:
                if legacy:
                    try:
                        files[name] = read_legacy(*legacy, name)
                    except (FileNotFoundError, NotADirectoryError):
                        pass
        current = {"version": 0, "files": files}
        if files:
            write_json(snapshot, current)
    if update is not None:
        files = update.get("files")
        if (type(update.get("version")) is not int or not isinstance(files, dict)
                or not files.keys() <= set(appdata["sync"])
                or any(not isinstance(value, str) or len(value.encode()) > MAX_FILE for value in files.values())):
            raise ValueError("Invalid RAM appdata update")
        if files != current["files"]:
            if update["version"] != current["version"]:
                return None
            current = {"version": current["version"] + 1, "files": files}
            write_json(snapshot, current)
        return current
    return {**current, "server_time": int(time.time()),
            "seeds": {name: read_file(directory / name) for name in appdata["seed"]}}


def handler(store):
    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(15)

        def handle(self):
            try:
                super().handle()
            except (ConnectionError, TimeoutError, ssl.SSLError):
                pass

        def locate(self):
            match = re.fullmatch(r"/v1/clients/([a-f0-9]{8})/ram/([a-f0-9]{24})/(root|state|ssh-host-key)", self.path)
            if not match:
                self.send_error(404)
                return None
            serial, generation, resource = match.groups()
            entry = store.state["clients"].get(serial)
            if not entry or self.client_address[0] != entry["client"]["ip"]:
                self.send_error(403)
                return None
            directory = store.root(serial, generation).parent
            if resource != "root" and not hmac.compare_digest(
                    "Bearer " + entry["token"], self.headers.get("Authorization", "")):
                self.send_error(403)
                return None
            if resource != "ssh-host-key" and not (directory / "root.squashfs").is_file():
                self.send_error(404)
                return None
            return entry, directory, resource

        def do_GET(self):
            location = self.locate()
            if location is None:
                return
            entry, directory, resource = location
            if resource == "ssh-host-key":
                self.host_key(entry, directory)
                return
            if resource == "state":
                self.appdata(entry, directory)
                return
            with (directory / "root.squashfs").open("rb") as stream:
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(os.fstat(stream.fileno()).st_size))
                self.end_headers()
                shutil.copyfileobj(stream, self.wfile, 128 * 1024)

        def do_POST(self):
            location = self.locate()
            if location is not None:
                entry, directory, resource = location
                if resource != "state":
                    self.send_error(405)
                else:
                    self.appdata(entry, directory)

        def host_key(self, entry, directory):
            serial = entry["client"]["serial"]
            try:
                with store.lock:
                    if (store.state["clients"].get(serial) is not entry
                            or directory.name not in (entry["active"], store.desired(serial))):
                        raise ValueError("Unpublished generation")
                    manifest = json.loads((directory / "manifest.json").read_text())
                    fingerprint = entry.get("ssh_host_fingerprint")
                    if not fingerprint or not manifest.get("ssh_enabled"):
                        raise ValueError("SSH unavailable for this generation")
                    key = store.host_key(serial).read_bytes()
            except ValueError:
                self.send_error(403)
                return
            except (OSError, RuntimeError):
                self.send_error(500)
                return
            self.send_response(200)
            self.send_header("X-Fleet-SSH-Fingerprint", fingerprint)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(key)))
            self.end_headers()
            self.wfile.write(key)

        def appdata(self, entry, directory):
            try:
                update = None
                if self.command == "POST":
                    size = int(self.headers.get("Content-Length", "0"))
                    if not 0 < size <= MAX_STATE:
                        raise ValueError("Invalid RAM appdata request length")
                    update = json.loads(self.rfile.read(size))
                    if not isinstance(update, dict):
                        raise ValueError("Invalid RAM appdata request")
                manifest = json.loads((directory / "manifest.json").read_text())
                client = manifest["client"]
                appdata = client["alpine"]["appdata"]
                if appdata is None:
                    self.send_error(404)
                    return
                location = store.path / "private" / client["serial"] / appdata["name"]
                with store.lock:
                    if store.state["clients"].get(client["serial"]) is not entry:
                        raise ValueError("Registration changed")
                    reply = state_reply(location, appdata, update,
                                        legacy=(store.path, client["serial"], appdata["name"]))
                if reply is None:
                    self.send_error(409)
                    return
                body = canonical(reply)
                if len(body) > MAX_STATE:
                    raise ValueError("RAM appdata exceeds its limit")
            except FileNotFoundError:
                self.send_error(404)
                return
            except ValueError:
                self.send_error(400)
                return
            except OSError:
                self.send_error(500)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    return Handler
