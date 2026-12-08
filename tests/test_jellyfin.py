from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

from home_stack.config import app_config, load
from runtime import controller


class JellyfinTests(unittest.TestCase):
    def test_health_waits_for_startup_migrations_despite_http_200(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = app_config({'name': 'video', 'kind': 'jellyfin', 'settings': {'media': {'usb': 'films'}}})
            jellyfin = controller.JellyfinApp({}, app, Path(tmp))
            with (patch.object(jellyfin, 'inspect', return_value={'State': {'Running': True}}),
                  patch.object(controller.urllib.request, 'build_opener') as opener):
                for body, healthy in [(b'Degraded', False), (b'Healthy', True)]:
                    response = BytesIO(body)
                    response.status = 200
                    opener.return_value.open.return_value = response
                    self.assertIs(jellyfin.healthy(), healthy)

    def test_library_is_read_only_and_outside_the_data_generation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            pool = root / 'usb'
            pool.mkdir()
            (pool / 'films').mkdir()
            wrappers = root / 'jellyfin'
            wrappers.mkdir()
            app = app_config({'name': 'video', 'kind': 'jellyfin', 'settings': {'media': {'usb': 'films'}}})
            jellyfin = controller.JellyfinApp({}, app, root)
            generation = {'image': 'image', 'data': 'gen-' + '1' * 32}
            jellyfin.data(generation).mkdir()
            with (patch.object(jellyfin.storage, 'path', return_value=pool),
                  patch.object(controller, 'CONFIG', root / 'config.json'),
                  patch.object(controller, 'command') as command):
                jellyfin.start(generation)
            args = command.call_args.args
            self.assertIn(f'{pool / "films"}:/media/usb:ro,z', args)
            self.assertIn(f'{jellyfin.data(generation)}:/config:Z', args)
            self.assertIn(f'{jellyfin.root / "cache"}:/cache:Z', args)
            self.assertIn(f'{wrappers}:/home-stack-ffmpeg:ro,Z', args)
            self.assertIn('JELLYFIN_FFMPEG=/home-stack-ffmpeg/ffmpeg', args)

    def test_completed_download_mount_follows_only_the_accepted_transmission_generation(self):
        config = load(overrides=("storage.nvme_bulk_mib=4096", "apps=" + json.dumps([
            {"name": "video", "kind": "jellyfin", "settings": {"media": {"nvme": "films"}, "transmission": "seedbox"}},
            {"name": "seedbox", "kind": "transmission", "bulk_pool": "nvme"},
        ])))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            pool = root / "bulk"
            (pool / "films").mkdir(parents=True)
            jellyfin = controller.JellyfinApp(config, config["apps"][0], root)
            transmission = controller.TransmissionApp(config, config["apps"][1], root, jellyfin.storage)
            generation = {"data": "gen-" + "0" * 32, "image": "jellyfin-image"}
            old = {"data": "gen-" + "1" * 32, "image": "old-image", "bulk_uuid": "pool-id"}
            new = {"data": "gen-" + "2" * 32, "image": "new-image", "bulk_uuid": "pool-id"}
            jellyfin.storage.identities["nvme"] = "pool-id"
            with patch.object(jellyfin.storage, "path", return_value=pool):
                transmission.prepare_bulk_root()
                for item in (old, new):
                    for folder in ("complete", "incomplete"):
                        (transmission.bulk_data(item) / folder).mkdir(parents=True)
                with self.assertRaisesRegex(controller.StorageUnavailable, "first download generation"):
                    jellyfin.check_storage()

                transmission.state.update(active=old, pending=new)
                transmission.save()
                binds = jellyfin.mount_specs(generation)
                self.assertIn((pool / "films", "/media/nvme", "ro,z"), binds)
                self.assertIn((transmission.bulk_data(old) / "complete", "/media/transmission", "ro,z"), binds)
                self.assertNotIn(transmission.bulk_data(old) / "incomplete", [source for source, _, _ in binds])
                info = {"Image": generation["image"], "State": {"Running": True},
                        "Mounts": [{"Source": str(source), "Destination": target, "RW": not mode.startswith("ro")}
                                   for source, target, mode in binds]}
                with patch.object(jellyfin, "inspect", return_value=info):
                    self.assertTrue(jellyfin.matches(generation))
                    transmission.state.update(active=new, previous=old, pending=None)
                    transmission.save()
                    self.assertFalse(jellyfin.matches(generation))
                self.assertIn((transmission.bulk_data(new) / "complete", "/media/transmission", "ro,z"),
                              jellyfin.mount_specs(generation))

    def test_controller_reconciles_transmission_before_jellyfin_regardless_of_config_order(self):
        config = load(overrides=("storage.nvme_bulk_mib=4096", "apps=" + json.dumps([
            {"name": "video", "kind": "jellyfin", "settings": {"transmission": "seedbox"}},
            {"name": "seedbox", "kind": "transmission", "bulk_pool": "nvme"},
        ])))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            config["storage"]["nvme_uuid"] = "pool-id"
            pool = root / "bulk"
            pool.mkdir()

            def accept_downloads(source):
                generation = {"data": "gen-" + "1" * 32, "image": "seedbox-image", "bulk_uuid": "pool-id"}
                source.prepare_bulk_root()
                (source.bulk_data(generation) / "complete").mkdir(parents=True)
                source.state["active"] = generation
                source.save()

            with (patch.object(controller.Storage, "path", return_value=pool),
                  patch.object(controller.Storage, "prepare"),
                  patch.object(controller.TransmissionApp, "reconcile", autospec=True, side_effect=accept_downloads),
                  patch.object(controller.JellyfinApp, "reconcile", autospec=True,
                               side_effect=controller.JellyfinApp.check_storage)):
                self.assertEqual(controller.operate(config, "reconcile", root / "state"), 0)

    def test_installs_transmission_virtual_folder_after_jellyfin_initializes(self):
        config = load(overrides=("storage.nvme_bulk_mib=4096", "apps=" + json.dumps([
            {"name": "video", "kind": "jellyfin", "settings": {"transmission": "seedbox"}},
            {"name": "seedbox", "kind": "transmission", "bulk_pool": "nvme"},
        ])))
        with tempfile.TemporaryDirectory() as tmp:
            app = controller.JellyfinApp(config, config["apps"][0], Path(tmp).resolve())
            generation = {"data": "gen-" + "1" * 32, "image": "jellyfin-image"}
            directory = app.data(generation)
            directory.mkdir()
            app.state["pending"] = generation
            library = directory / "root" / "default" / "Transmission Downloads"
            app.seed(directory)
            self.assertFalse(library.exists())
            during_health_checks = []

            def healthy():
                during_health_checks.append(library.is_dir())
                return True

            with (patch.object(controller.App, "wait_healthy", side_effect=healthy),
                  patch.object(app, "stop") as stop, patch.object(app, "start") as start,
                  patch.object(controller.os, "sync")):
                self.assertTrue(app.wait_healthy())
            stop.assert_called_once()
            start.assert_called_once_with(generation)
            self.assertEqual(during_health_checks, [False, True])
            self.assertEqual((library / "transmission.mblink").read_text(), "/media/transmission")
            options = ET.parse(library / "options.xml")
            self.assertEqual(options.findtext("PathInfos/MediaPathInfo/Path"), "/media/transmission")
            self.assertEqual(options.findtext("EnableRealtimeMonitor"), "true")

    def test_ffmpeg_allows_capability_queries_but_never_encodes_or_remuxes(self):
        wrapper = Path(controller.__file__).parent / 'jellyfin' / 'ffmpeg'
        with tempfile.TemporaryDirectory() as tmp:
            backend = Path(tmp) / 'ffmpeg'
            backend.write_text('#!/bin/sh\nexit 73\n')
            backend.chmod(0o700)
            shell = wrapper.read_text().replace('/usr/lib/jellyfin-ffmpeg/ffmpeg', '"$BACKEND"')
            env = dict(os.environ, BACKEND=str(backend))
            for args, expected in [(('-version',), 73), (('-h', 'filter=scale'), 73),
                                   (('-i', 'input', '-c:v', 'libx264', 'output'), 1),
                                   (('-i', 'input', '-c', 'copy', 'output'), 1)]:
                with self.subTest(args=args):
                    result = subprocess.run(['sh', '-c', shell, 'ffmpeg', *args], env=env, capture_output=True)
                    self.assertEqual(result.returncode, expected)
