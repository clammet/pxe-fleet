"""Project the controller journal into a small, public client summary."""

from collections import deque
import json
from threading import Lock
import time

from ..config import ConfigError
from .config import FIELDS, client_view, suffix, thermostat_profile

STALE_SECONDS = 120


def read_state(path):
    state = json.loads(path.read_bytes())["clients"]
    if not isinstance(state, dict):
        raise ValueError("Invalid Fleet state.")
    return state


def describe(client, entry, now, monitoring):
    desired = client_view(client)
    registered = entry.get("client")
    report = entry.get("reported") or {}
    sd = report.get("sd") or {}
    pending = entry.get("pending") or {}
    seen = entry.get("last_seen")
    if not monitoring:
        status, reason = "unknown", "No controller state file connected."
    elif seen is None:
        status, reason = "waiting", "Waiting for the first client report."
    elif now - seen > STALE_SECONDS:
        status, reason = "offline", "No report in the last two minutes."
    elif sd.get("error") or sd.get("failed_generation"):
        status, reason = "attention", "The SD boot update reported an error."
    elif report.get("update_error"):
        status, reason = "attention", "The client reported an application update error. Check the client log."
    elif not report.get("healthy"):
        status, reason = "attention", "Health checks have not passed. The client may still be starting."
    else:
        status, reason = "online", "The last report passed health checks."
    return {
        **desired, "status": status, "reason": reason, "last_seen": seen,
        "needs_reload": bool(registered and "serial" in registered and client_view(registered) != desired),
        "reported": report.get("generation"), "active": entry.get("active"),
        "pending": pending.get("generation"), "previous": entry.get("previous"),
        "failed": len(entry.get("failed", [])), "updating": bool(report.get("updating")),
        "trial": bool(sd.get("trial")), "boot_id": report.get("boot_id"),
    }


class Fleet:
    def __init__(self, config, reports=None, controller=None):
        self.config = config
        self.reports = reports
        self.controller = controller
        self.lock = Lock()
        self.events = deque(maxlen=200)
        self.previous = None
        self.thermostat = client_view(thermostat_profile())

    def record(self, now, client, message):
        self.events.appendleft(dict(time=now, hostname=client["hostname"],
                                    serial=client["serial"], message=message))

    def observe(self, clients, now):
        current = {c["serial"]: c for c in clients}
        if self.previous is not None:
            for key, old in self.previous.items():
                if key not in current:
                    self.record(now, old, "Removed from configuration")
            for key, client in current.items():
                old = self.previous.get(key)
                if not old:
                    self.record(now, client, "Added to configuration")
                    continue
                if any(old[k] != client[k] for k in FIELDS | {"alpine"}):
                    self.record(now, client, "Configuration changed")
                if client["reason"] != old["reason"]:
                    self.record(now, client, client["reason"])
                if client["reported"] != old["reported"] and client["reported"]:
                    self.record(now, client, "Reported generation " + client["reported"][:8])
                if client["pending"] and client["pending"] != old["pending"]:
                    self.record(now, client, "Rollout pending for " + client["pending"][:8])
                if old["boot_id"] and client["boot_id"] and old["boot_id"] != client["boot_id"]:
                    self.record(now, client, "New boot detected")
        self.previous = current

    def snapshot(self, request=None):
        with self.lock:
            now = time.time()
            status, server, startup_error = self.controller() if self.controller else (None, None, None)
            monitoring = self.reports is not None and status in (None, "running")
            result = dict(now=now, demo=self.config.path is None, monitoring=monitoring,
                          controller_status=status, startup_error=startup_error, thermostat=self.thermostat)
            if request is not None:
                if status == "starting" or (status == "paused" and request["action"] != "add"):
                    raise ValueError("Fleet must be running before the dashboard can save client edits.")
                entries = self.reports(now) if monitoring else {}
                if status == "paused" and self.reports is not None:
                    try:
                        entries = self.reports(now)
                    except FileNotFoundError:
                        # A new controller may not have created a journal yet.
                        pass
                self.config.save(request, entries)
            try:
                _, config, version = self.config.read()
            except ConfigError as error:
                return dict(result, clients=[], activity=list(self.events), version=None,
                            server=server, writable=False, can_add=False, config_errors=error.issues)
            if request is None:
                entries = self.reports(now) if monitoring else {}
            clients = [describe(c, entries.get(suffix(c["serial"]), {}), now, monitoring)
                       for c in config.get("clients", [])]
            if status in (None, "running"):
                self.observe(clients, now)
            can_add = status != "starting" and self.config.writable()
            return dict(result, clients=clients, version=version, server=server or config.get("server_ip"),
                        writable=can_add and status != "paused", can_add=can_add,
                        activity=list(self.events), config_errors=[])
