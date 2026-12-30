"""Project the controller journal into a small, public client summary."""

from collections import deque
from contextlib import nullcontext
import json
import re
import shutil
from threading import Lock
import time

from ..config import ConfigError, architecture
from .config import Conflict, FIELDS, client_view, suffix, thermostat_profile
from .rollout import changes, rollout
from .thermostat import revision, save_seed, seed_path

STALE_SECONDS = 120

# The build worker reports short phase names shared with controller tooling.
BUILD_LABELS = {
    "Checking generation": "Checking the client OS and settings",
    "Checking target": "Comparing the requested OS with the published boot target",
    "Preparing SD updates": "Preparing SD boot files on the controller. The card is unchanged.",
    "Syncing generation to disk": "Saving the OS image and boot files on the controller",
    "Already published": "OS already published. No new rollout needed.",
    "Boot target published": "Network boot files published for the next boot.",
    "Generation quarantined": "OS blocked after a failed rollout or rollback. Retry or change the image.",
    "Waiting for existing rollout": "Waiting for the current OS rollout before building another image",
    "OS check complete": "OS check complete. See each client for deployment status.",
}


def build_labels(result):
    for job in [result.get("build"), *result.get("jobs", {}).values()]:
        if job and job.get("phase") in BUILD_LABELS:
            job["phase"] = BUILD_LABELS[job["phase"]]
    for event in result.get("events", []):
        event["message"] = BUILD_LABELS.get(event["message"], event["message"])


def read_state(path):
    state = json.loads(path.read_bytes())["clients"]
    if not isinstance(state, dict):
        raise ValueError("Invalid Fleet state.")
    return state


def locations(storage, client, entry):
    serial = suffix(client["serial"])
    roots = []
    roles = {"Active": entry.get("active"), "Pending": (entry.get("pending") or {}).get("generation"),
             "Reported": (entry.get("reported") or {}).get("generation"), "Previous": entry.get("previous")}
    for generation in dict.fromkeys(roles.values()):
        if not generation or not re.fullmatch("[a-f0-9]{24}", generation):
            continue
        directory = storage / "generations" / serial / generation
        image = directory / "root.squashfs"
        alpine = image.is_file()
        root = image if alpine else directory / "root"
        roots.append(dict(generation=generation, roles=[key for key, value in roles.items() if value == generation],
                          path=str(root), available=root.exists(), export=None if alpine else f"/{serial}/roots/{generation}"))
    app = client.get("alpine", {}).get("appdata")
    data = storage / "private" / serial / app["name"] if app else storage / "appdata" / serial
    return dict(roots=roots, boot=str(storage / "tftp" / serial),
                appdata=None if client.get("os_storage") == "ram" and not app else str(data))


def describe(client, entry, now, monitoring, storage=None):
    desired = client_view(client)
    deployment = rollout(desired, entry, storage)
    registered = entry.get("client")
    report = entry.get("reported") or {}
    sd = report.get("sd") or {}
    pending = entry.get("pending") or {}
    seen = entry.get("last_seen")
    seed = None
    try:
        path = seed_path(storage, client)
        if path:
            seed = revision(path)
    except (OSError, ValueError):
        seed = "unavailable"
    if seed == "missing":
        status, reason = "attention", "Missing config.toml. Provide the private thermostat configuration to complete startup."
    elif seed == "unavailable":
        status, reason = "attention", "Cannot access config.toml. Check the private storage directory."
    elif not monitoring:
        status, reason = "unknown", "No controller state file connected."
    elif seen is None:
        status, reason = "waiting", "Waiting for the first client report."
    elif now - seen > STALE_SECONDS:
        status, reason = "offline", "No report in the last two minutes."
    elif sd.get("error") or sd.get("failed_generation"):
        status, reason = "attention", "The SD boot update reported an error."
    elif report.get("update_error"):
        status, reason = "attention", "The client reported an application update error. Check the client log."
    elif deployment["stage"] in ("trial", "staged") or (
            deployment["stage"] in ("health", "sd_needed") and pending.get("started") is not None
            and now - pending["started"] < STALE_SECONDS):
        status, reason = "waiting", "Waiting for the client to finish boot checks."
    elif not report.get("healthy"):
        status, reason = "attention", "Health checks have not passed. The client may still be starting."
    else:
        status, reason = "online", "The last report passed health checks."
    update_phase = report.get("update_phase")

    def report_time(field, sign):
        value = report.get(field)
        return seen + sign * value if seen and type(value) is int and 0 <= value < 2**32 else None

    return {
        **desired, "architecture": architecture(client["model"]), "thermostat_revision": seed,
        "ssh_host_fingerprint": entry.get("ssh_host_fingerprint"),
        "rollout": deployment,
        "locations": locations(storage, client, entry) if storage else None,
        "pending_since": pending.get("started"), "update_failed": bool(report.get("update_error")),
        "update_phase": update_phase if update_phase in ("packages", "services", "containers", "sync") else None,
        "last_update": report_time("update_age", -1), "next_update": report_time("next_update", 1),
        "sd_failed": bool(sd.get("error") or sd.get("failed_generation")),
        "status": status, "reason": reason, "last_seen": seen,
        "needs_reload": bool(registered and "serial" in registered and client_view(registered) != desired),
        "reported": report.get("generation"), "active": entry.get("active"),
        "pending": pending.get("generation"), "previous": entry.get("previous"),
        "failed": len(entry.get("failed", [])), "updating": bool(report.get("updating")),
        "trial": bool(sd.get("trial")), "boot_id": report.get("boot_id"),
    }


class Fleet:
    def __init__(self, config, reports=None, controller=None, storage=None, *, state_path=None):
        self.storage = storage
        self.config = config
        self.state_path = state_path
        self.reports = (lambda _: read_state(state_path)) if state_path else reports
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
                    if client["status"] == "offline" or (client["status"] == "attention" and not client["sd_failed"]):
                        self.record(now, client, client["reason"])
                    elif old["status"] == "offline":
                        self.record(now, client, "Client reports resumed.")
                    elif old["status"] == "attention" and client["status"] == "online" and old["update_failed"]:
                        self.record(now, client, "The client cleared its application update error.")
                for message in changes(old, client):
                    self.record(now, client, message)
                if client["updating"] != old["updating"]:
                    work = "Application data sync" if client["alpine"] else "Application update"
                    result = "started" if client["updating"] else "failed" if client["update_failed"] else "finished"
                    self.record(now, client, f"{work} {result}")
        self.previous = current

    def snapshot(self, request=None):
        with self.lock:
            now = time.time()
            result = self.controller.snapshot() if self.controller else dict(controller_status=None, server=None)
            build_labels(result)
            status = result["controller_status"]
            monitoring = self.reports is not None and status in (None, "running")
            result.update(now=now, demo=self.config.path is None, monitoring=monitoring, thermostat=self.thermostat)
            if request is not None and request["action"] == "check":
                if status != "running" or result["demo"]:
                    raise ValueError("Update checks require the running controller.")
                self.controller.check.set()
                result["check_queued"] = True
            elif request is not None:
                if status == "starting" or (status == "paused" and request["action"] not in ("add", "ssh", "thermostat")):
                    raise ValueError("Fleet must be running before the dashboard can save client edits.")
                try:
                    entries = self.reports(now) if self.reports else {}
                except FileNotFoundError:
                    if status != "paused":
                        raise
                    entries = {}
                with self.controller.publication if self.controller else nullcontext():
                    if request["action"] == "thermostat":
                        _, config, version = self.config.read()
                        if not self.config.writable():
                            raise ValueError("The Fleet configuration is mounted read-only.")
                        if request["version"] != version:
                            raise Conflict("Fleet configuration changed. Reopen the form.")
                        save_seed(self.storage, config, request)
                    else:
                        self.config.save(request, entries)
            try:
                _, config, version = self.config.read()
            except ConfigError as error:
                return dict(result, clients=[], activity=list(self.events), version=None,
                            writable=False, can_add=False, config_errors=error.issues)
            entries = self.reports(now) if monitoring else {}
            jobs = result.pop("jobs", {})
            clients = []
            for client in config.get("clients", []):
                serial = suffix(client["serial"])
                item = describe(client, entries.get(serial, {}), now, monitoring, self.storage)
                item["build"] = jobs.get(serial)
                clients.append(item)
            if status in (None, "running"):
                self.observe(clients, now)
            if self.storage and self.storage.exists():
                disk = shutil.disk_usage(self.storage)
                result["storage"] = dict(path=str(self.storage), free=disk.free, total=disk.total,
                                         reserve=config.get("min_free_gib", 8))
            events = result.pop("events", []) + list(self.events)
            can_add = status != "starting" and self.config.writable()
            return dict(result, clients=clients, version=version, server=result["server"] or config.get("server_ip"),
                        ssh_authorized_keys=config.get("ssh_authorized_keys", []),
                        applying=status == "running" and not result["demo"] and version != result["applied_version"],
                        timeout=config.get("boot_timeout_seconds", 900),
                        writable=can_add and status != "paused", can_add=can_add,
                        activity=sorted(events, key=lambda e: e["time"], reverse=True)[:200], config_errors=[])
