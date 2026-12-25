"""Named host filesystems used for bulk app data."""
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess

POOL_ROOT = Path("/srv/bulk")
USB_EJECTED = Path(os.sep, "run", "home-stack-usb-ejected.json")
USB_LOCK = USB_EJECTED.with_name("home-stack-usb.lock")
SYS_BTRFS = Path(os.sep, "sys", "fs", "btrfs")
SYS_DISKS = Path(os.sep, "sys", "block")
BY_UUID = Path(os.sep, "dev", "disk", "by-uuid")
POOL_UUID_KEYS = {"nvme": "nvme_uuid", "usb": "usb_uuid"}
UUID_RE = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
JMS_DEVICE = re.compile(r"by-(?:id|path)/[A-Za-z0-9][A-Za-z0-9_.:+-]{0,254}")


class StorageUnavailable(RuntimeError):
    pass


class MirrorDegraded(StorageUnavailable):
    pass


def jms56x_probes(value):
    if not isinstance(value, list):
        raise ValueError("storage.smart_jms56x must be a list of device and slot objects")
    probes = []
    for entry in value:
        if not isinstance(entry, dict) or entry.keys() != {"device", "slot"}:
            raise ValueError("storage.smart_jms56x entries require device and slot")
        device, slot = entry["device"], entry["slot"]
        if (not isinstance(device, str) or not JMS_DEVICE.fullmatch(device) or
                re.search(r"-part[0-9]+$", device) or type(slot) is not int or slot not in (0, 1)):
            raise ValueError("storage.smart_jms56x requires a whole-disk by-id or by-path name and slot 0 or 1")
        if (device, slot) in probes:
            raise ValueError("storage.smart_jms56x contains a duplicate device and slot")
        probes.append((device, slot))
    return probes


@contextmanager
def usb_access(*, eject=False):
    # A scrub can run for hours. Keep it and SMART probes independent of app maintenance.
    with USB_LOCK.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB if eject else fcntl.LOCK_SH)
        except BlockingIOError:
            raise StorageUnavailable("A scrub or drive check is running. Retry eject when it finishes.") from None
        yield


def ejected_disks():
    try:
        return json.loads(USB_EJECTED.read_text())
    except FileNotFoundError:
        return {}


def mount_unit(pool):
    return f"srv-bulk-{pool}.mount"


def child_path(root, relative):
    """Keep access and cleanup inside a real directory on the chosen pool."""
    path = root / relative
    try:
        if path.resolve() != path or not path.is_relative_to(root) or ".." in Path(relative).parts:
            raise ValueError
    except (OSError, RuntimeError, ValueError):
        raise StorageUnavailable(f"Unsafe storage directory: {path}") from None
    return path


class Storage:
    def __init__(self, config, command):
        self.identities = {pool: config.get(key) for pool, key in POOL_UUID_KEYS.items() if config.get(key)}
        self.command = command
        self.errors = {}

    def path(self, pool):
        if pool in self.errors:
            raise StorageUnavailable(self.errors[pool])
        root = POOL_ROOT / pool
        try:
            uuid, kind, options = self.command(
                "findmnt", "--noheadings", "--raw", "--output", "UUID,FSTYPE,OPTIONS",
                "--mountpoint", str(root), timeout=5,
            ).split()
            if (uuid != self.identities[pool] or kind != "btrfs"
                    or "rw" not in options.split(",") or root.resolve() != root):
                raise ValueError
        except (KeyError, OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
            raise StorageUnavailable(f"Bulk pool {pool} is unavailable or has the wrong filesystem") from None
        return root

    def usb_disks(self):
        # Resolve partitions to their parent disks. Device names can be reused
        # even when an entire unplug/replug happens between recovery runs.
        fs = SYS_BTRFS / self.identities["usb"]
        (fs / "allocation").stat()
        disks = {}
        for member in (fs / "devices").iterdir():
            disk = member.resolve(strict=True)
            if (disk / "partition").exists():
                disk = disk.parent
            disks[disk.name] = int((disk / "diskseq").read_text())
        if len(disks) != 2:
            raise StorageUnavailable("Could not identify both USB disks")
        return disks

    def usb_mounted(self):
        # This Btrfs directory survives while another mount or namespace
        # still holds the filesystem, even after the host mount goes away.
        try:
            (SYS_BTRFS / self.identities["usb"] / "allocation").stat()
            return True
        except FileNotFoundError:
            return False

    def usb_state(self):
        if "usb" not in self.identities or not (disks := ejected_disks()):
            return None
        for name, sequence in disks.items():
            try:
                if int((SYS_DISKS / name / "diskseq").read_text()) == sequence:
                    return "ejected"
            except FileNotFoundError:
                continue
        return "reconnecting" if (BY_UUID / self.identities["usb"]).exists() else "disconnected"

    def prepare(self, pool, start):
        if pool == "usb" and USB_EJECTED.exists():
            raise StorageUnavailable("USB mirror is ejected")
        if start and (BY_UUID / self.identities[pool]).exists():
            try:
                self.command("systemctl", "start", mount_unit(pool), timeout=15)
            except (OSError, RuntimeError, subprocess.TimeoutExpired):
                pass  # The exact mount check below reports the storage fault.
        root = self.path(pool)
        if pool == "usb":
            self.verify_usb_mirror(root)

    def verify_usb_mirror(self, root):
        try:
            devices = self.command("btrfs", "filesystem", "show", str(root), timeout=10)
            if "missing" in devices.lower():
                raise MirrorDegraded("USB mirror has a missing Btrfs member")
            if not re.search(r"(?m)^\s*Total devices 2\s+FS bytes used", devices):
                raise ValueError
            usage = self.command("btrfs", "filesystem", "usage", "--raw", str(root), timeout=10)
            for kind in ("Data", "Metadata"):
                if re.findall(rf"(?m)^\s*{kind},([^:]+):", usage) != ["RAID1"]:
                    raise ValueError
        except MirrorDegraded:
            raise
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
            raise StorageUnavailable("USB pool requires both members and Btrfs RAID1 for data and metadata") from None
