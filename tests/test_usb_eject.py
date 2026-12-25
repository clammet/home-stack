from contextlib import ExitStack, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from runtime import controller, storage, storage_health


class UsbEjectTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.config = {
            "hostname": "stack", "notifications": {"webhook_url": None}, "storage": {"usb_uuid": "mirror"},
            "apps": [
                {"name": "local", "kind": "container", "enabled": True},
                {"name": "downloads", "kind": "transmission", "bulk_pool": "usb", "enabled": True},
                {"name": "media", "kind": "jellyfin", "enabled": True,
                 "settings": {"media": {"usb": None}, "transmission": "downloads"}},
                {"name": "photos", "kind": "immich", "bulk_pool": "usb", "enabled": True},
            ],
        }
        self.stopped = self.root / "stopped"
        self.stopped.mkdir()
        (self.stopped / "media").touch()
        self.marker = self.root / "ejected.json"
        self.fs = self.root / "btrfs/mirror"
        (self.fs / "devices").mkdir(parents=True)
        (self.fs / "allocation").mkdir()
        self.uuid = self.root / "by-uuid/mirror"
        self.uuid.parent.mkdir()
        self.uuid.touch()
        self.block = self.root / "block"
        for seq, name in enumerate(("sda", "sdb"), 1):
            disk = self.block / name
            member = disk / (name + "1")
            member.mkdir(parents=True)
            (member / "partition").write_text("1")
            (disk / "diskseq").write_text(str(seq))
            (self.fs / "devices" / member.name).symlink_to(member)
        stack.enter_context(patch.multiple(storage, SYS_BTRFS=self.fs.parent, SYS_DISKS=self.block,
                                           USB_LOCK=self.root / "usb.lock", BY_UUID=self.uuid.parent,
                                           USB_EJECTED=self.marker, POOL_ROOT=self.root / "bulk"))
        stack.enter_context(patch.object(controller, "USB_EJECTED", self.marker))
        stack.enter_context(patch.object(controller, "command", self.command))
        self.events = []
        self.fail = None

    def command(self, *args, **kwargs):
        self.events.append(args)
        if self.fail == args[0]:
            raise RuntimeError("busy")
        if args[0] == "findmnt":
            return "mirror btrfs rw,noatime"
        if args[0] == "umount" and self.fail != "other-mount":
            (self.fs / "allocation").rmdir()
        if args[0] == "systemctl":
            (self.fs / "allocation").mkdir(exist_ok=True)
        if args[:3] == ("btrfs", "filesystem", "show"):
            return "missing" if self.fail == "member" else "Total devices 2 FS bytes used 1024"
        if args[:3] == ("btrfs", "filesystem", "usage"):
            return "Data,RAID1: 1024\nMetadata,RAID1: 1024"

    def operate(self, action, name=None):
        return controller.operate(self.config, action, self.root, stopped_dir=self.stopped, app_name=name)

    def test_eject_stops_only_usb_consumers_then_holds_across_maintenance(self):
        self.assertEqual(self.operate("usb-eject"), 0)
        self.assertEqual([args[-1] for args in self.events if args[0] == "podman"], [
            "home-stack-media", "home-stack-downloads", "home-stack-photos", "home-stack-photos-machine-learning",
            "home-stack-photos-redis", "home-stack-photos-database"])
        mount = str(self.root / "bulk/usb")
        self.assertEqual(self.events[-2:], [("sync", "-f", mount), ("umount", mount)])
        self.assertEqual(json.loads(self.marker.read_text()), {"sda": 1, "sdb": 2})
        self.events.clear()
        visited = []
        with patch.object(controller.App, "reconcile", lambda app: visited.append(app.app["name"])):
            self.assertEqual(self.operate("reconcile"), 0)
            self.uuid.unlink()
            self.assertEqual(self.operate("reconcile"), 0)
            self.assertEqual(self.operate("start", "media"), 1)
            self.assertEqual(self.operate("restart", "downloads"), 1)
            controller.scrub_usb(self.config)
        self.assertEqual(visited, ["local", "local"])
        self.assertFalse(self.events)
        self.assertTrue((self.stopped / "media").exists())
        output = StringIO()
        with redirect_stdout(output), patch.object(controller.App, "healthy", return_value=True):
            self.assertEqual(self.operate("status"), 0)
        report = json.loads(output.getvalue())
        self.assertTrue(report["apps"]["downloads"]["usb_paused"])
        self.assertFalse(report["mounted"]["usb"])
        self.assertEqual(report["usb_state"], "ejected")

    def test_fast_reconnect_with_reused_names_checks_raid_and_preserves_manual_stop(self):
        self.assertEqual(self.operate("usb-eject"), 0)
        self.events.clear()
        visited = []
        with patch.object(controller.App, "reconcile", lambda app: visited.append(app.app["name"])):
            (self.block / "sda/diskseq").write_text("3")
            self.assertEqual(self.operate("reconcile"), 0)
            self.assertFalse(self.events)
            (self.block / "sdb/diskseq").write_text("4")
            self.fail = "member"
            self.assertEqual(self.operate("reconcile"), 1)
            self.assertEqual(self.events[0], ("systemctl", "start", storage.mount_unit("usb")))
            self.assertEqual(visited, ["local", "local"])
            self.fail = None
            self.assertEqual(self.operate("reconcile"), 0)
            self.assertEqual(visited[2:], ["local", "downloads", "photos"])
            self.assertFalse(self.marker.exists())
            with patch.object(controller.subprocess, "run") as run:
                controller.scrub_usb(self.config)
                run.assert_called_once_with(["btrfs", "scrub", "start", "-B", str(self.root / "bulk/usb")], check=True)

    def test_failure_never_authorizes_removal(self):
        with storage.usb_access():
            self.assertEqual(self.operate("usb-eject"), 1)
            self.assertFalse(self.events)
        for failure in ("findmnt", "podman", "sync", "umount", "other-mount"):
            with self.subTest(failure=failure):
                self.fail = failure
                self.events.clear()
                self.assertEqual(self.operate("usb-eject"), 1)
                self.assertFalse(self.marker.exists())
                if failure not in ("umount", "other-mount"):
                    self.assertNotIn("umount", [args[0] for args in self.events])

    def test_ejected_disks_excluded_from_smart_and_raid_checks(self):
        self.assertEqual(self.operate("usb-eject"), 0)
        devices = {"blockdevices": [{"name": str(self.block / name), "type": "disk", "tran": transport}
                                    for name, transport in (("sda", "usb"), ("sdb", "usb"), ("nvme0n1", "nvme"))]}
        with patch.object(storage_health.shutil, "which", return_value=True), \
                patch.object(storage_health, "command", return_value=json.dumps(devices)), \
                patch.object(storage_health, "smart_probe") as probe, patch.object(storage_health, "usb_mirror") as mirror:
            storage_health.collect(self.config["storage"])
            probe.assert_called_once_with(self.block / "nvme0n1")
            mirror.assert_not_called()
