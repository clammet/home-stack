"""Named host filesystems used for bulk app data."""
from pathlib import Path
import re
import subprocess

POOL_ROOT = Path("/srv/bulk")
POOL_UUID_KEYS = {"nvme": "nvme_uuid", "usb": "usb_uuid"}
UUID_RE = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"


class StorageUnavailable(RuntimeError):
    pass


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

    def prepare(self, pool, start):
        if start and Path("/dev/disk/by-uuid", self.identities[pool]).exists():
            try:
                self.command("systemctl", "start", mount_unit(pool), timeout=15)
            except (OSError, RuntimeError, subprocess.TimeoutExpired):
                pass  # The exact mount check below reports the storage fault.
        root = self.path(pool)
        if pool != "usb":
            return
        try:
            devices = self.command("btrfs", "filesystem", "show", str(root), timeout=10)
            usage = self.command("btrfs", "filesystem", "usage", "--raw", str(root), timeout=10)
            if not re.search(r"(?m)^\s*Total devices 2\s+FS bytes used", devices) or "missing" in devices.lower():
                raise ValueError
            for kind in ("Data", "Metadata"):
                if re.findall(rf"(?m)^\s*{kind},([^:]+):", usage) != ["RAID1"]:
                    raise ValueError
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
            raise StorageUnavailable("USB pool requires both members and Btrfs RAID1 for data and metadata") from None
