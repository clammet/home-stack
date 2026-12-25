"""Collect SMART and RAID readings for the dashboard's background timer."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

if __package__:
    from .controller import atomic_json
    from .storage import MirrorDegraded, Storage, StorageUnavailable, ejected_disks, jms56x_probes, usb_access
else:
    from controller import atomic_json
    from storage import MirrorDegraded, Storage, StorageUnavailable, ejected_disks, jms56x_probes, usb_access

REPORT = Path(os.sep, "run", "home-stack-storage-health.json")
SYS_BLOCK = Path(os.sep, "sys", "block")
DEV = Path(os.sep, "dev")
MAX_AGE = 15 * 60


def run(*args, timeout=5):
    return subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                          errors="replace", env=dict(os.environ, LC_ALL="C"), timeout=timeout)


def command(*args, timeout=5):
    result = run(*args, timeout=timeout)
    if result.returncode:
        raise RuntimeError(f"{args[0]} exited with status {result.returncode}")
    return result.stdout


def read_report():
    try:
        report = json.loads(REPORT.read_text())
        if report.get("usb_ejected", False) != bool(ejected_disks()):
            return {"pending": True}
        report["stale"] = time.monotonic() - report.pop("sampled_at") > MAX_AGE
        return report
    except FileNotFoundError:
        if time.monotonic() < 90:
            return {"pending": True}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return {"error": "Storage health readings are unavailable."}


def smart_reading(data, code):
    details = {"model": data.get("model_name") or data.get("scsi_model_name") or data.get("product"),
               "serial": data.get("serial_number"), "temperature": data.get("temperature", {}).get("current")}
    if code == 128:
        return dict(details, status="standby", issues=[])
    messages = data.get("smartctl", {}).get("messages", [])
    passed = data.get("smart_status", {}).get("passed")
    issues = []
    failed = passed is False or (code > 0 and bool(code & 0x18))
    if failed:
        issues.append("SMART reported a failure.")
    if code > 0 and code & 0x20:
        issues.append("A SMART attribute fell below its threshold in the past.")
    counters = {5: "Reallocated sectors", 197: "Pending sectors", 198: "Offline uncorrectable sectors"}
    for attribute in data.get("ata_smart_attributes", {}).get("table", []):
        label = counters.get(attribute.get("id"))
        raw = attribute.get("raw", {}).get("value")
        if label and type(raw) is int and raw > 0:
            issues.append(f"{label}: {raw}")
    media_errors = data.get("nvme_smart_health_information_log", {}).get("media_errors", 0)
    if type(media_errors) is int and media_errors > 0:
        issues.append(f"Media and data integrity errors: {media_errors}")

    attribute_check = any("based on an Attribute check" in item.get("string", "") for item in messages)
    incomplete = code < 0 or bool(code & 3) or (bool(code & 4) and not attribute_check)
    if incomplete or passed is None:
        error = next((item["string"] for item in messages if item.get("severity") == "error" and item.get("string")),
                     "SMART readings are incomplete.")
        issues.append(error)
    if failed:
        status = "failed"
    elif issues:
        status = "warning" if passed is True else "unavailable"
    else:
        status = "healthy"
    return dict(details, status=status, issues=issues, attribute_check=attribute_check)


def smart_probe(device, *, slot=None, resolved=None):
    row = {"device": str(resolved or device), "slot": slot}
    if slot is not None:
        row["configured_device"] = str(device)
        if resolved is None:
            return dict(row, status="unavailable", issues=["Configured JMS56x USB disk is unavailable."])
    options = ("-n", "standby,128") if slot is None else ("-d", f"jms56x,{slot}")
    try:
        # The bridge protocol restores its command sector on close. Let smartctl finish.
        result = run("smartctl", "-j", "-i", "-H", "-A", *options, str(device),
                     timeout=10 if slot is None else None)
        return {**row, **smart_reading(json.loads(result.stdout), result.returncode)}
    except (OSError, ValueError, TypeError, AttributeError, subprocess.TimeoutExpired):
        return dict(row, status="unavailable", issues=["Could not read SMART data from this device."])


def smart_devices(settings, excluded=()):
    try:
        configured = jms56x_probes(settings.get("smart_jms56x", []))
    except ValueError as error:
        return {"error": str(error), "drives": []}
    if not shutil.which("smartctl"):
        return {"error": "Install smartmontools on the appliance to read SMART data.", "drives": []}
    try:
        block = json.loads(command("lsblk", "--json", "--nodeps", "--paths", "--output", "NAME,TYPE,TRAN"))
        disks = {Path(item["name"]): item.get("tran") for item in block["blockdevices"]
                 if item["type"] == "disk" and re.fullmatch(r"(?:sd[a-z]+|hd[a-z]+|nvme[0-9]+n[0-9]+)",
                                                           Path(item["name"]).name)}
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.TimeoutExpired):
        return {"error": "Could not discover host disks.", "drives": []}

    bridge_devices = []
    probed = set()
    for relative, slot in configured:
        device = DEV / "disk" / relative
        try:
            resolved = device.resolve(strict=True)
        except (OSError, RuntimeError):
            resolved = None
        if excluded and (resolved is None or resolved.name in excluded):
            continue
        if disks.get(resolved) != "usb":
            resolved = None
        if resolved is not None and (resolved, slot) in probed:
            continue
        bridge_devices.append((device, slot, resolved))
        if resolved is not None:
            probed.add((resolved, slot))

    overridden = {device for device, _ in probed}
    drives = [smart_probe(device) for device in disks if device not in overridden and device.name not in excluded]
    # Run each slot sequentially, including slots reached through the same device node.
    drives.extend(smart_probe(device, slot=slot, resolved=resolved) for device, slot, resolved in bridge_devices)
    return {"drives": drives}


def usb_mirror(settings):
    mirror = {"name": "USB mirror", "level": "Btrfs RAID1", "status": "healthy", "issues": []}
    storage = Storage(settings, command)
    try:
        root = storage.path("usb")
    except StorageUnavailable as error:
        return dict(mirror, status="unavailable", issues=[str(error)])
    try:
        storage.verify_usb_mirror(root)
        mirror["detail"] = "2 members · mirrored data and metadata"
    except MirrorDegraded as error:
        mirror.update(status="degraded", issues=[str(error)])
    except StorageUnavailable as error:
        mirror.update(status="warning", issues=[str(error)])

    issues = mirror["issues"]
    try:
        stats = run("btrfs", "device", "stats", "-c", str(root))
        if stats.returncode not in (0, 64):
            raise RuntimeError
        counters = re.findall(r"(?m)^\[([^\]]+)\]\.(\w+)\s+([1-9][0-9]*)\s*$", stats.stdout)
        issues.extend(f"{dev} {name.replace('_', ' ')}: {count}" for dev, name, count in counters)
        if stats.returncode == 64 and not counters:
            issues.append("Btrfs recorded device errors.")
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        issues.append("Could not read Btrfs device error counters.")
    try:
        scrub = command("btrfs", "scrub", "status", str(root))
        status = re.search(r"(?m)^Status:\s*([\w-]+)", scrub)
        if status:
            state = status[1]
            mirror["scrub"] = state
            if state not in ("running", "finished"):
                issues.append(f"Btrfs scrub status: {state}.")
        elif "no stats available" in scrub:
            mirror["scrub"] = "no recorded scrub"
        else:
            issues.append("Btrfs scrub status is unavailable.")
        for kind, count in re.findall(r"(?m)^\s*(Corrected|Uncorrectable|Unverified):\s*([1-9][0-9]*)\s*$", scrub):
            issues.append(f"{kind} scrub errors: {count}")
            if kind == "Uncorrectable":
                mirror["status"] = "failed"
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        issues.append("Could not read Btrfs scrub status.")
    if mirror["status"] == "healthy" and issues:
        mirror["status"] = "warning"
    return mirror


def md_array(path):
    array = {"name": str(DEV / path.parent.name), "level": "Linux MD", "issues": []}
    try:
        level = (path / "level").read_text().strip()
        state = (path / "array_state").read_text().strip()
        members = int((path / "raid_disks").read_text())
        degraded = path / "degraded"
        missing = int(degraded.read_text()) if degraded.exists() else 0
        sync = path / "sync_action"
        action = sync.read_text().strip() if sync.exists() else "idle"
        mismatch = path / "mismatch_cnt"
        mismatches = int(mismatch.read_text()) if action == "idle" and mismatch.exists() else 0
    except (OSError, ValueError):
        return dict(array, status="unavailable", issues=["Could not read Linux MD array status."])
    issues = array["issues"]
    offline = state in ("clear", "inactive", "suspended", "broken") or not members
    if offline:
        issues.append(f"Array state: {state}.")
    elif state == "readonly":
        issues.append("Array is read-only.")
    if missing:
        issues.append(f"{missing} of {members} RAID members missing or failed.")
    if mismatches:
        issues.append(f"Sectors with RAID mismatches: {mismatches}")
    if action == "frozen":
        issues.append("RAID synchronization is paused.")
    status = "failed" if offline else "degraded" if missing else "warning" if issues else "healthy"
    detail = f"{members - missing} of {members} members active"
    if action != "idle":
        detail += f" · {action}"
    return dict(array, level=f"Linux MD {level}", detail=detail, status=status)


def collect(settings):
    sampled_at = time.monotonic()
    excluded = ejected_disks()
    arrays = [usb_mirror(settings)] if settings.get("usb_uuid") and not excluded else []
    arrays.extend(md_array(path) for path in sorted(SYS_BLOCK.glob("*/md")))
    return {"sampled_at": sampled_at, "checked_at": int(time.time()), "arrays": arrays,
            "usb_ejected": bool(excluded), **smart_devices(settings, excluded)}


if __name__ == "__main__":
    config = json.loads(Path(sys.argv[1]).read_text())
    with usb_access():
        atomic_json(REPORT, collect(config.get("storage", {})))
