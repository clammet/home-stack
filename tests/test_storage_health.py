import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from home_stack.config import load
from runtime import storage_health


class SmartTests(unittest.TestCase):
    def test_warnings_and_failures_survive_a_nonzero_smartctl_exit(self):
        data = {"smart_status": {"passed": True}, "temperature": {"current": 35},
                "ata_smart_attributes": {"table": [{"id": 197, "raw": {"value": 3}}]}}
        warning = storage_health.smart_reading(data, 0)
        self.assertEqual((warning["status"], warning["temperature"]), ("warning", 35))
        self.assertEqual(warning["issues"], ["Pending sectors: 3"])
        self.assertEqual(storage_health.smart_reading(data, 8)["status"], "failed")
        self.assertEqual(storage_health.smart_reading({}, 2)["status"], "unavailable")
        self.assertEqual(storage_health.smart_reading({}, 128)["status"], "standby")

    def test_jms56x_attribute_health_and_distinct_slots_on_one_node(self):
        with tempfile.TemporaryDirectory() as directory:
            dev = Path(directory).resolve()
            disk = dev / "sda"
            disk.touch()
            alias = dev / "disk/by-id/usb-JMicron"
            alias.parent.mkdir(parents=True)
            alias.symlink_to(disk)
            config = load(overrides=['apps=[{"name":"ha","kind":"homeassistant"}]', "storage.smart_jms56x=" + json.dumps([
                {"device": "by-id/usb-JMicron", "slot": slot} for slot in (0, 1)
            ])])

            def run(*args, timeout):
                slot = int(args[-2].split(",")[-1])
                self.assertEqual(args[-1], str(alias))
                self.assertIsNone(timeout)
                data = {"model_name": "Disk", "serial_number": f"disk-{slot}",
                        "smartctl": {"messages": [{"string": "Warning: This result is based on an Attribute check."}]},
                        "smart_status": {"passed": True}}
                return subprocess.CompletedProcess(args, 4, json.dumps(data))

            discovered = json.dumps({"blockdevices": [{"name": str(disk), "type": "disk", "tran": "usb"}]})
            with patch.object(storage_health, "DEV", dev), patch.object(storage_health.shutil, "which", return_value=True), \
                    patch.object(storage_health, "command", return_value=discovered), patch.object(storage_health, "run", side_effect=run):
                drives = storage_health.smart_devices(config["storage"])["drives"]
            self.assertEqual([(drive["slot"], drive["serial"], drive["status"]) for drive in drives],
                             [(0, "disk-0", "healthy"), (1, "disk-1", "healthy")])
            self.assertTrue(all(drive["attribute_check"] for drive in drives))

    def test_jms56x_rejects_partitions_unstable_names_and_invalid_slots(self):
        for device, slot in (("sda", 0), ("by-id/usb-JMicron-part1", 0),
                             ("by-path/../sda", 1), ("by-id/usb-JMicron", True), ("by-id/usb-JMicron", 2)):
            with self.subTest(device=device, slot=slot), self.assertRaisesRegex(ValueError, "storage.smart_jms56x"):
                load(overrides=["storage.smart_jms56x=" + json.dumps([{"device": device, "slot": slot}])])


class RaidTests(unittest.TestCase):
    def test_usb_mirror_surfaces_device_errors_and_uncorrectable_scrub_errors(self):
        disk = storage_health.DEV / "sda1"
        output = {
            "findmnt": "mirror-uuid btrfs rw,noatime",
            "filesystem show": "\tTotal devices 2 FS bytes used 320B\n",
            "filesystem usage": "Data,RAID1: Size:12\nMetadata,RAID1: Size:12\n",
            "device stats": f"[{disk}].read_io_errs 2\n[{disk}].write_io_errs 0\n",
            "scrub status": "Status: finished\nError summary: csum=3\n  Corrected: 1\n  Uncorrectable: 2\n",
        }

        def run(*args, **kwargs):
            name = args[0] if args[0] == "findmnt" else " ".join(args[1:3])
            return subprocess.CompletedProcess(args, 64 if name == "device stats" else 0, output[name])

        with patch.object(storage_health, "run", side_effect=run):
            mirror = storage_health.usb_mirror({"usb_uuid": "mirror-uuid"})
            self.assertEqual(mirror["status"], "failed")
            self.assertIn(f"{disk} read io errs: 2", mirror["issues"])
            self.assertIn("Uncorrectable scrub errors: 2", mirror["issues"])
            output["filesystem show"] += "*** Some devices missing\n"
            output["device stats"] = ""
            output["scrub status"] = "no stats available"
            mirror = storage_health.usb_mirror({"usb_uuid": "mirror-uuid"})
            self.assertEqual(mirror["status"], "degraded")
            self.assertIn("USB mirror has a missing Btrfs member", mirror["issues"])

    def test_linux_md_reports_degraded_array_during_recovery(self):
        with tempfile.TemporaryDirectory() as directory:
            md = Path(directory) / "md0/md"
            md.mkdir(parents=True)
            for name, value in {"level": "raid1", "array_state": "active", "raid_disks": "2",
                                "degraded": "1", "sync_action": "recover"}.items():
                (md / name).write_text(value + "\n")
            array = storage_health.md_array(md)
        self.assertEqual(array["status"], "degraded")
        self.assertIn("recover", array["detail"])
        self.assertEqual(array["issues"], ["1 of 2 RAID members missing or failed."])
