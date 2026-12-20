"""OpenRC services and private appdata for a Fleet RAM generation."""
import ctypes
import hashlib
import http.client
import json
import logging
from logging.handlers import SysLogHandler
import os
from pathlib import Path
import ssl
import stat
import subprocess
import sys
import tempfile
import time

if __package__:
    from .client import DATA, agent, output, run
else:
    from client import DATA, agent, output, run

LOG = logging.getLogger("fleet-alpine")
MAX_FILE = 4096
MAX_STATE = 16 * 1024


def read_local(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError(f"Expected a regular appdata file: {path.name}")
        data = stream.read(MAX_FILE + 1)
    if len(data) > MAX_FILE:
        raise ValueError(f"Appdata file exceeds its size limit: {path.name}")
    return data.decode()


class AppData:
    def __init__(self, spec):
        self.spec = spec
        self.layout = spec["alpine"]["appdata"]
        self.version = None
        self.saved = {}

    def request(self, update=None):
        spec = self.spec
        path = f"/v1/clients/{spec['serial']}/ram/{spec['generation']}/state"
        # This pinned TLS connection also works before a diskless Pi gets time
        # from NTP. Validate the peer before sending the application token.
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        connection = http.client.HTTPSConnection(spec["server_ip"], spec["ram_https_port"],
                                                timeout=5, context=context)
        try:
            connection.connect()
            der = connection.sock.getpeercert(binary_form=True)
            if hashlib.sha256(der).hexdigest() != spec["ram_tls"]["certificate"]:
                raise ValueError("Fleet HTTPS certificate pin mismatch")
            body = None if update is None else json.dumps(update, ensure_ascii=False).encode()
            headers = {"Authorization": "Bearer " + spec["token"]}
            connection.request("GET" if body is None else "POST", path, body=body, headers=headers)
            reply = connection.getresponse()
            if reply.status == 409 and update is not None:
                return None
            if reply.status != 200:
                raise OSError(f"Fleet appdata returned HTTP {reply.status}")
            data = reply.read(MAX_STATE + 1)
            if len(data) > MAX_STATE:
                raise ValueError("Fleet appdata reply is too large")
            return json.loads(data)
        finally:
            connection.close()

    def prepare(self):
        if self.layout is None:
            return
        if output(["findmnt", "-n", "-o", "FSTYPE", "--mountpoint", str(DATA)]) != "tmpfs":
            raise RuntimeError("Alpine appdata must be a dedicated tmpfs")
        self.directory = DATA / self.layout["name"]
        initialized = DATA / ".fleet-appdata-ready"
        if initialized.exists():
            return
        self.directory.mkdir(exist_ok=True)
        reply = self.request()
        # Fleet and the Pi have just authenticated with pinned TLS. Seed wall
        # time for scheduled workloads while chronyd acquires its first peers.
        if abs(reply["server_time"] - time.time()) >= 5:
            time.clock_settime(time.CLOCK_REALTIME, reply["server_time"])
        for name, contents in {**reply["seeds"], **reply["files"]}.items():
            # No application process is started until all its seeds are ready.
            destination = self.directory / name
            with tempfile.NamedTemporaryFile(dir=self.directory, delete=False) as stream:
                pending = Path(stream.name)
                try:
                    stream.write(contents.encode())
                    stream.flush()
                    os.fchown(stream.fileno(), self.layout["uid"], self.layout["gid"])
                    pending.replace(destination)
                finally:
                    pending.unlink(missing_ok=True)
        os.chown(self.directory, self.layout["uid"], self.layout["gid"])
        self.directory.chmod(0o750)
        initialized.touch()
        self.version, self.saved = reply["version"], reply["files"]

    def sync(self, _spec=None):
        if self.layout is None or not self.layout["sync"]:
            return
        if self.version is None:
            reply = self.request()
            self.version, self.saved = reply["version"], reply["files"]
        files = {}
        for name in self.layout["sync"]:
            try:
                files[name] = read_local(self.directory / name)
            except FileNotFoundError:
                pass
        if files == self.saved:
            return
        reply = self.request({"version": self.version, "files": files})
        if reply is None:
            self.version = None
            raise OSError("Fleet appdata changed on the controller; refreshing before retry")
        self.version, self.saved = reply["version"], reply["files"]


def alpine_reboot(tryboot):
    if not tryboot:
        run(["/sbin/reboot"])
        return
    # The Pi 2 image is 32-bit ARM. Fleet writes and verifies the inactive
    # SD slot before this call. The running filesystems are all volatile.
    os.sync()
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.syscall(88, 0xfee1dead, 0x28121969, 0xa1b2c3d4, b"0 tryboot") != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def main():
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(SysLogHandler(address="/dev/log"))
    spec = json.loads(Path("/etc/pxe-fleet.json").read_text())
    services = spec["alpine"]["services"]
    if sys.argv[1:] == ["stop"]:
        for name in reversed(services):
            try:
                run(["rc-service", name, "stop"], timeout=15)
            except (OSError, subprocess.SubprocessError) as error:
                LOG.warning("Stopping %s: %s", name, error)
        return
    appdata = AppData(spec)
    appdata.prepare()
    for name in services:
        run(["rc-service", name, "start"], timeout=20)

    def healthy(_spec):
        return all(subprocess.run(["rc-service", "-q", name, "status"], timeout=5).returncode == 0
                   for name in services)

    def reboot(tryboot):
        try:
            appdata.sync()
        except (ValueError, OSError, http.client.HTTPException):
            LOG.warning("Could not synchronize appdata before reboot", exc_info=True)
        alpine_reboot(tryboot)

    def sync(_spec, progress):
        progress("sync")
        appdata.sync()

    agent(spec, ready_check=healthy, update=sync, reboot=reboot, update_interval=30)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        LOG.exception("Fleet Alpine client stopped")
        raise
