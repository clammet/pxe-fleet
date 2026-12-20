"""Public, in-process controller telemetry. Never forward command output or specs."""
from collections import deque
from contextvars import ContextVar
from copy import deepcopy
import threading
import time


# Nested build helpers also run outside the controller (e.g. integration tools).
_current = ContextVar("fleet_build", default=None)


class Superseded(Exception):
    """A saved configuration superseded the current build."""


def phase(name, **details):
    progress = _current.get()
    if progress:
        if not progress.current():
            raise Superseded
        progress.phase(name, **details)


class Progress:
    def __init__(self):
        self.lock = threading.Lock()
        self.events = deque(maxlen=200)
        self.build = {}
        self.jobs = {}
        self.client = None
        self.arch = None

    def snapshot(self):
        with self.lock:
            return deepcopy(dict(build=self.build, jobs=self.jobs, events=list(self.events)))

    def record(self, message):
        self.events.appendleft(dict(time=time.time(), hostname=self.client["hostname"] if self.client else
                                    self.arch or "Controller", message=message))

    def applied(self, clients, archives):
        with self.lock:
            self.jobs = {}
            self.build = {}
            for serial, path in archives.items():
                self.events.appendleft(dict(time=time.time(), hostname=serial, message=f"Unregistered · Files archived at {path}"))
            self.record(f"Configuration applied · {len(clients)} clients")

    def begin(self, clients, current):
        self.current = current
        with self.lock:
            self.build = dict(status="running", started=time.time(), phase="Checking retained roots",
                              total=len(clients), completed=0, failures=0)
            self.jobs = {c["serial"]: dict(status="queued", phase="Queued") for c in clients}
            self.record("OS check started")
        return _current.set(self)

    def phase(self, name, **details):
        with self.lock:
            self.build.update(phase=name, changed=time.time())
            if self.client:
                self.jobs[self.client["serial"]].update(phase=name, **details)
            else:
                self.build.update(details)
            self.record(name)

    def base(self, arch):
        self.arch = arch
        with self.lock:
            self.build.update(arch=arch, hostname=None, base=None)
        self.phase("Looking up OS image")

    def start(self, client):
        self.client = client
        with self.lock:
            self.jobs[client["serial"]].update(status="running", started=time.time(), base=self.build.get("base"))
            self.build.update(hostname=client["hostname"])
        self.phase("Checking generation")

    def result(self, client, status, message):
        with self.lock:
            job = self.jobs[client["serial"]]
            if job["status"] not in ("queued", "running"):
                return
            job.update(status=status, phase=message, finished=time.time())
            self.build["completed"] += 1
            self.build["failures"] += int(status == "failed")
            self.client = client
            self.record(message)
            self.client = None

    def finish(self, token, interrupted=False):
        _current.reset(token)
        self.current = None
        with self.lock:
            self.client = self.arch = None
            for job in self.jobs.values():
                if job["status"] in ("queued", "running"):
                    job.update(status="skipped", phase="Check interrupted")
            if interrupted:
                status, message = "interrupted", "Check interrupted"
            elif self.build["failures"]:
                status, message = "failed", "Check finished with errors"
            else:
                status, message = "complete", "OS check complete"
            self.build.update(status=status, phase=message, finished=time.time(), hostname=None)
            self.record(message)


class Controller:
    def __init__(self):
        self.progress = Progress()
        self.check = threading.Event()
        # Serialize dashboard config replacement with the last pre-publication check.
        self.publication = threading.Lock()
        self.status = ("starting", None, None)
        self.version = None
        self.next_check = None
        self.reload_error = None

    def snapshot(self):
        status, server, error = self.status
        return dict(controller_status=status, server=server, startup_error=error,
                    applied_version=self.version, reload_error=self.reload_error,
                    next_check=self.next_check, check_queued=self.check.is_set(),
                    **self.progress.snapshot())
