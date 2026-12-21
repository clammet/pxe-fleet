"""Explain the last observed boot without issuing commands or inspecting the card."""
import json
import re


# Never pass arbitrary client errors through to the public dashboard.
SD_ERRORS = {
    "SD trial returned to the previous slot": "The Pi returned to its previous SD slot during the trial.",
    "SD trial did not finish before its deadline": "The SD trial timed out before confirmation.",
    "Controller rolled back during SD trial": "Fleet restored the previous OS during the SD trial.",
    "SD trial booted the wrong OS generation": "The trial slot booted a different OS than requested.",
}


def revision(value):
    return value if isinstance(value, str) and re.fullmatch("[a-f0-9]{64}", value) else None


def sd_target(storage, serial, model, generation):
    # Only use a controller-published OS ID in a path. The SD report and
    # transaction journal come from the client and may contain arbitrary fields.
    if not storage or not isinstance(generation, str) or not re.fullmatch("[a-f0-9]{24}", generation):
        return None
    directory = storage / "generations" / serial / generation / "root"
    try:
        index = json.loads((directory / "usr/lib/pxe-fleet/sd-updates/index.json").read_bytes())
        return revision(index[model]["revision"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def storage_mode(storage, serial, generation):
    if not storage or not isinstance(generation, str) or not re.fullmatch("[a-f0-9]{24}", generation):
        return None
    try:
        manifest = storage / "generations" / serial / generation / "manifest.json"
        return json.loads(manifest.read_bytes())["client"].get("os_storage", "nfs")
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def staged_slot(entry, sd, desired, target):
    # RAM agents journal a verified write before requesting tryboot. Never
    # attribute an old card's transaction to this boot or expose its journal.
    journal = entry.get("sd_journal") or {}
    pending = (journal.get("state") or {}).get("pending")
    if (isinstance(pending, dict) and sd.get("card_id") and journal.get("card_id") == sd["card_id"]
            and pending.get("boot_id") and pending["boot_id"] == entry["reported"].get("boot_id")
            and pending.get("generation") == desired and pending.get("revision") == target
            and sd.get("partition") in (2, 3) and pending.get("slot") == 5 - sd["partition"]):
        return pending["slot"]
    return None


def rollout(client, entry, storage):
    report = entry.get("reported") or {}
    sd = report.get("sd") or {}
    pending = entry.get("pending") or {}
    desired = pending.get("generation") or entry.get("active")
    running = report.get("generation")
    current = revision(sd.get("revision"))
    target = None
    if sd and (entry.get("client") or client).get("sd_updates", True):
        target = sd_target(storage, client["serial"], sd.get("model"), desired)
    slot = sd.get("partition")
    slot = slot if slot in (2, 3) else None

    def stage(code, title, detail):
        return dict(stage=code, title=title, detail=detail, slot=slot, revision=current, target=target)

    if sd.get("failed_generation") or sd.get("error"):
        if sd.get("retry", 0) < entry.get("sd_retry", 0):
            return stage("retry", "SD retry requested", "Waiting for the client to clear its previous SD failure.")
        error = sd.get("error")
        reason = SD_ERRORS.get(error) if isinstance(error, str) else None
        reason = reason or "The client reported an SD update failure."
        if not pending and desired and sd.get("failed_generation") == running and running != desired:
            return stage("sd_failed", "SD failed · returning to confirmed OS",
                         f"{reason} Fleet selected the confirmed OS for the next boot.")
        return stage("sd_failed", "SD update failed",
                     f"{reason} The failed revision is blocked until a retry or a new revision.")
    if sd.get("trial"):
        if desired and running != desired:
            return stage("trial_return", "SD trial · OS changed",
                         "The trial boot is running a different OS than requested. Waiting for the client to return to the previous slot.")
        return stage("trial", "SD trial boot · checking services",
                     "The Pi is testing the alternate SD slot. After 60 seconds of healthy services it will "
                     "make this slot the default and confirm the change on its next report.")
    if not desired:
        return stage("empty", "No OS published", "Waiting for the controller to publish an OS image.")
    if not running:
        return stage("waiting", "Awaiting first boot", "The OS is available over the network. Waiting for the first client report.")
    if pending and running != desired and pending.get("started") is None and not report.get("updating"):
        return stage("contact", "Awaiting client report", "The new OS is ready. Waiting for the client to contact Fleet before requesting a reboot.")
    work = "data sync" if client["alpine"] else "app update"
    if current and target and current != target:
        if running != desired:
            source = storage_mode(storage, client["serial"], running)
            destination = storage_mode(storage, client["serial"], desired)
            if source and destination and source != destination:
                return stage("storage", "OS reboot before SD update",
                             "Storage mode is changing. The Pi must boot the new OS using its current SD slot before updating the card. Expect a second reboot.")
        staged = staged_slot(entry, sd, desired, target)
        if staged:
            return stage("staged", "SD verified · awaiting reboot",
                         f"The client wrote and verified SD partition {staged}. Waiting for a one-time trial boot. The previous slot is still the default.")
        if report.get("updating"):
            return stage("sd_busy", f"SD update after {work}",
                         f"SD boot files differ. The client will finish its {work} before updating the inactive slot and rebooting.")
        if running == desired and not report.get("healthy"):
            return stage("sd_needed", "SD update needed · will reboot",
                         "The SD boot files differ from those packaged with this OS. After 60 seconds of "
                         "healthy services the Pi will update the inactive slot and reboot to test it.")
        if running == desired:
            return stage("sd_update", "SD update · reboot expected",
                         "Service checks passed. The Pi must write and verify the inactive SD slot before "
                         "rebooting to test the new boot files.")
        return stage("sd_reboot", "OS reboot · SD files differ",
                     "The new OS needs different SD boot files. The Pi will update the inactive slot and reboot to test it with the new OS.")
    if running != desired:
        if report.get("updating"):
            return stage("busy", f"Reboot after {work}",
                         f"Fleet is waiting for the {work} to finish before requesting an OS reboot.")
        if not pending:
            return stage("return", "Returning to confirmed OS",
                         "The reported OS differs from the confirmed OS. Waiting for the client to boot the confirmed image.")
        return stage("reboot", "OS reboot requested", "Waiting for the client to restart and report the new network OS.")
    if pending and not entry.get("active") and pending.get("started") is None:
        return stage("first_retry", "First boot still unconfirmed",
                     "There is no confirmed OS to fall back to. Fleet will keep serving this image and wait for health checks to pass.")
    if pending or not report.get("healthy"):
        match = "SD boot files already match. " if current and target == current else ""
        return stage("health", "Checking services · 60s required",
                     f"{match}Services must stay healthy for 60 seconds. The client checks them about every 30 seconds.")
    return stage("confirmed", "Confirmed", "The client reported the active OS and passed service checks.")


def changes(old, client):
    """Emit transitions once, even when the same report is read many times."""
    before, current = old["rollout"], client["rollout"]
    pending, active = client["pending"], client["active"]
    boot = client["boot_id"] and old["boot_id"] and old["boot_id"] != client["boot_id"]
    if pending and pending != old["pending"]:
        if pending == old["previous"] and client["failed"] > old["failed"]:
            yield f"Rollback requested. The next network boot will use previous OS {pending[:8]}."
        else:
            yield f"OS {pending[:8]} is ready for network boot. It becomes active after health checks pass."
    if client["failed"] > old["failed"] and old["pending"] and not pending and active:
        reason = "SD update failed" if client["sd_failed"] else "Health deadline expired"
        yield f"{reason}. Fleet blocked OS {old['pending'][:8]} and restored OS {active[:8]} as the boot target. App data was retained."
    if client["reported"] and (boot or old["reported"] != client["reported"]):
        slot = f" via SD partition {current['slot']}" if current["slot"] else ""
        same = "the same " if old["reported"] == client["reported"] else ""
        yield f"Client booted {same}OS {client['reported'][:8]}{slot}."
    if (old["trial"] and not client["trial"] and not client["sd_failed"]
            and current["revision"] and current["revision"] == before["revision"]
            and current["slot"] == before["slot"] and client["boot_id"] and client["boot_id"] == old["boot_id"]):
        yield f"SD trial passed. Boot files {current['revision'][:8]} are now the default."
    if current["stage"] != before["stage"] or current["target"] != before["target"] or boot:
        if current["stage"] in ("sd_needed", "sd_busy", "sd_reboot", "sd_update", "storage"):
            revisions = f"SD revision {current['revision'][:8]} → {current['target'][:8]}"
            yield f"{current['detail']} ({revisions})"
        elif current["stage"] not in ("confirmed", "empty", "waiting", "contact"):
            yield current["detail"]
    if active and active != old["active"]:
        yield f"Services passed health checks. Fleet confirmed OS {active[:8]} for future network boots."
    elif current["stage"] == "confirmed" and before["stage"] != "confirmed":
        yield f"OS {active[:8]} passed service checks."
