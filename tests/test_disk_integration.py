"""Opt-in Linux test of actual GPT/MBR, Btrfs resizing and seed assembly.

Run: sudo env HOME_STACK_DISK_TESTS=1 python3 -m unittest discover -s tests -p test_disk_integration.py -v
Only loop devices backed by newly created temporary regular files are used.
"""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from contextlib import ExitStack
from unittest.mock import patch

from home_stack.build import assemble, loop_device, mounted, run, seed_size_mib, MIB
from runtime.storage import Storage


@unittest.skipUnless(sys.platform == 'linux' and os.geteuid() == 0 and os.getenv('HOME_STACK_DISK_TESTS') == '1', 'requires opt-in Linux root filesystem tests')
class DiskIntegrationTests(unittest.TestCase):
    def test_large_archive_seed_capacity(self):
        # A sparse filesystem lets us verify real ext4 overhead without
        # downloading containers or writing eight GiB of dummy data.
        payload = 8 * 1024 * MIB
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            raw = work / 'seed.img'
            with raw.open('wb') as stream:
                stream.truncate(seed_size_mib(payload) * MIB)
            run('mkfs.ext4', '-q', '-F', '-m', '0', raw)
            with loop_device(raw) as device:
                with mounted(device, work / 'seed', 'ro') as seed:
                    filesystem = os.statvfs(seed)
                    self.assertGreater(filesystem.f_bavail * filesystem.f_frsize, payload)

    def exercise(self, label, bulk_mib=0):
        with tempfile.TemporaryDirectory() as d:
            work = Path(d)
            raw = work / 'fixture.raw'
            with raw.open('wb') as stream:
                stream.truncate(768 * 1024 * 1024)
            kind = '0FC63DAF-8483-4772-8E79-3D69D8477DE4' if label == 'gpt' else '83'
            run('sfdisk', raw, input=f'label: {label}\nstart=2048,size=65536,type={kind}\nstart=67584,size=1400000,type={kind}\n')
            with loop_device(raw) as dev:
                run('mkfs.ext4', '-q', '-L', 'BOOT-TEST', f'{dev}p1')
                run('mkfs.btrfs', '-q', '-f', '-L', 'ROOT', f'{dev}p2')
                with mounted(f'{dev}p2', work / 'fixture-root', 'rw') as root:
                    (root / 'usr/lib').mkdir(parents=True)
                    (root / 'usr/bin').mkdir()
                    (root / 'usr/lib/os-release').write_text('ID="opensuse-microos"\n')
                    # Architecture marker only; this fixture never executes it.
                    elf = b'\x7fELF\x02\x01' + b'\0' * 12 + b'\xb7\x00'
                    (root / 'usr/bin/bash').write_bytes(elf)
                    (root / 'preserve-me').write_text('base data')
                old_uuid = run('blkid', '-s', 'UUID', '-o', 'value', f'{dev}p2')
            combustion = work / 'combustion'
            combustion.mkdir()
            (combustion / 'script').write_text('#!/bin/sh\nexit 0\n')
            archives = work / 'archives'
            archives.mkdir()
            (archives / 'pihole.tar').write_bytes(b'container-fixture')
            (archives / 'homeassistant.tar').write_bytes(b'other-fixture')
            bulk_uuid = '9378f495-5133-4df5-9aa9-ef7818a08525' if bulk_mib else None
            assemble(raw, combustion, 2560, work, archives, bulk_mib=bulk_mib, bulk_uuid=bulk_uuid)
            table = json.loads(run('sfdisk', '--json', raw))['partitiontable']
            self.assertEqual(len(table['partitions']), 4 if bulk_mib else 3)
            with loop_device(raw) as dev:
                self.assertEqual(run('blkid', '-s', 'UUID', '-o', 'value', f'{dev}p2'), old_uuid)
                self.assertEqual(run('blkid', '-s', 'LABEL', '-o', 'value', f'{dev}p1'), 'BOOT-TEST')
                with mounted(f'{dev}p2', work / 'verify-root', 'ro') as root:
                    self.assertEqual((root / 'preserve-me').read_text(), 'base data')
                    self.assertGreater(os.statvfs(root).f_blocks * os.statvfs(root).f_frsize, 1024 ** 3)
                with mounted(f'{dev}p3', work / 'verify-seed', 'ro') as seed:
                    self.assertEqual((seed / 'combustion/script').read_text(), '#!/bin/sh\nexit 0\n')
                    self.assertEqual((seed / 'archives/pihole.tar').read_bytes(), b'container-fixture')
                    self.assertFalse((seed / 'combustion/archives').exists())
                if bulk_mib:
                    self.assertEqual(run('blkid', '-s', 'UUID', '-o', 'value', f'{dev}p4'), bulk_uuid)
                    self.assertEqual(table['partitions'][3]['size'] * 512, bulk_mib * MIB)
                    with mounted(f'{dev}p4', work / 'verify-bulk', 'rw') as bulk:
                        (bulk / 'sample-media').write_text('bulk file')

    def test_gpt(self):
        self.exercise('gpt')

    def test_mbr(self):
        self.exercise('dos')

    def test_nvme_bulk_partition_on_gpt_and_mbr(self):
        for label in ('gpt', 'dos'):
            with self.subTest(label=label):
                self.exercise(label, bulk_mib=512)

    def test_btrfs_usb_mirror_passes_host_validation(self):
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            work = Path(tmp)
            devices = []
            for number in range(2):
                disk = work / f'usb{number}.img'
                with disk.open('wb') as stream:
                    stream.truncate(512 * MIB)
                devices.append(stack.enter_context(loop_device(disk)))
            run('mkfs.btrfs', '-q', '-d', 'raid1', '-m', 'raid1', *devices)
            fs_uuid = run('blkid', '-s', 'UUID', '-o', 'value', devices[0])
            run('btrfs', 'device', 'scan', *devices)
            stack.enter_context(mounted(devices[0], work / 'usb', 'rw'))
            with patch('runtime.storage.POOL_ROOT', work):
                storage = Storage({'usb_uuid': fs_uuid}, lambda *args, **kwargs: run(*args))
                storage.prepare('usb', start=False)
