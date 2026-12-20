"""In-memory example Fleet with simulated client reports."""

from hashlib import sha256
import json

from ..progress import Controller
from .config import Config, thermostat_profile

# Hostname, model, storage, seconds since last report, health
CLIENTS = [
    ("living-room", "pi2", "ram", 3, True),
    ("kitchen-display", "pi4", "nfs", 8, True),
    ("hallway", "pi2", "ram", 12, False),
    ("office-desk", "pi5", "nfs", 6, True),
    ("bedroom", "pi2", "ram", 19, True),
    ("garage-hub", "pi3", "nfs", 2580, True),
    ("workshop", "pi4", "ram", 23, True),
    ("media-center", "pi5", "nfs", 16, True),
    ("utility-room", "pi2", "ram", 5, True),
    ("garden-sensor", "pi3", "ram", 10200, True),
    ("guest-room", "pi2", "ram", 18, True),
    ("studio", "pi4", "nfs", 10, True),
]


def example(start):
    clients, entries = [], {}
    for i, (hostname, model, storage, age, healthy) in enumerate(CLIENTS):
        digest = sha256(hostname.encode()).hexdigest()
        serial, generation = digest[:8], digest[8:32]
        client = thermostat_profile() if model == "pi2" else {}
        client.update(hostname=hostname, serial=serial, model=model, os_storage=storage, ip=f"192.0.2.{21+i}")
        clients.append(client)
        entries[serial] = dict(last_seen=start-age, active=generation, previous=digest[32:56],
                               reported=dict(healthy=healthy, generation=generation))

    config = Config(demo=json.dumps(dict(server_ip="192.0.2.10", clients=clients)).encode())
    entries[clients[1]["serial"]]["reported"].update(updating=True, update_phase="containers")
    entries[clients[2]["serial"]]["pending"] = dict(generation="b" * 24, started=start)

    controller = Controller()
    controller.status = ("running", "192.0.2.10", None)
    controller.next_check = start + 3600
    controller.progress.build = dict(status="complete", phase="OS check complete", started=start-570,
                                     finished=start-120, total=len(clients), completed=len(clients), failures=0)
    controller.progress.jobs = {serial: dict(status="current", phase="Already published", generation=entry["active"],
                                             started=start-140, finished=start-120)
                                for serial, entry in entries.items()}

    def reports(now):
        for serial in entries.keys() - {c["serial"] for c in json.loads(config.demo)["clients"]}:
            del entries[serial]
            controller.progress.jobs.pop(serial, None)
        for entry in entries.values():
            seen = entry["last_seen"]
            if seen >= start - 30:
                entry["last_seen"] += 30 * int((now - seen) / 30)
        return entries

    return config, reports, controller
