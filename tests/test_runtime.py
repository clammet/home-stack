import copy
from contextlib import redirect_stdout
import fcntl
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from home_stack.config import load
from runtime import controller as runtime
from runtime.dashboard_ops import status_report


class ApplianceShutdownTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = self.root / "poweroff.json"
        self.stopped = self.root / "stopped"
        self.config = {"apps": [{"name": name, "kind": kind, "enabled": True}
                                for name, kind in (("dns", "pihole"), ("mqtt", "mosquitto"), ("photos", "immich"),
                                                   ("media", "jellyfin"), ("ha", "homeassistant"))], "fleet_ports": []}

    def run_shutdown(self, action):
        runtime.atomic_json(self.state, {"phase": "queued", "action": action, "apps": {}})
        return runtime.shutdown(self.config, self.root, state_path=self.state, stopped_dir=self.stopped)

    def test_both_power_actions_stop_writers_before_dependencies_and_publish_progress(self):
        def command(*args, **kwargs):
            events.append((args, runtime.read_poweroff(self.state)))

        for action, target, phase in (("poweroff", "poweroff", "powering-off"), ("restart", "reboot", "restarting")):
            events = []
            with self.subTest(action=action), patch.object(runtime, "command", side_effect=command), \
                    patch.object(runtime.time, "sleep"):
                self.assertEqual(self.run_shutdown(action), 0)
                self.assertEqual([args[-1] for args, _ in events[:-1]], [
                    "home-stack-media", "home-stack-photos", "home-stack-photos-machine-learning", "home-stack-photos-redis",
                    "home-stack-photos-database", "home-stack-ha", "pxe-fleet.service", "home-stack-mqtt", "home-stack-dns",
                ])
                self.assertEqual(events[1][1]["apps"]["photos"], "stopping")
                self.assertEqual(events[1][1]["apps"]["media"], "stopped")
                self.assertEqual(events[-1][0], ("systemctl", "--no-ask-password", target))
                self.assertEqual(events[-1][1]["phase"], phase)
                self.assertTrue(all(state["action"] == action for _, state in events))
                self.assertEqual(set(events[-1][1]["apps"].values()), {"stopped"})
                self.assertEqual({item.name for item in self.stopped.iterdir()}, {"media", "photos", "ha", "mqtt", "dns"})

    def test_failed_stop_preserves_its_dependencies_and_keeps_the_appliance_on(self):
        def command(*args, **kwargs):
            if args[-1] == "home-stack-photos":
                raise RuntimeError("Podman stop failed")

        for action in ("poweroff", "restart"):
            with self.subTest(action=action), patch.object(runtime, "command", side_effect=command) as commands:
                self.assertEqual(self.run_shutdown(action), 1)
                targets = {call.args[-1] for call in commands.call_args_list}
                self.assertFalse(targets & {"poweroff", "reboot", "home-stack-photos-database"})
                self.assertEqual(runtime.read_poweroff(self.state)["apps"]["photos"], "failed")
                self.assertFalse((self.stopped / "photos").exists())
                self.assertTrue((self.stopped / "ha").exists())

    def test_shutdown_rejects_unknown_or_already_consumed_requests_before_stopping_apps(self):
        with patch.object(runtime, "command") as command:
            self.assertEqual(self.run_shutdown("halt"), 1)
            runtime.atomic_json(self.state, {"phase": "failed", "action": "restart", "apps": {}})
            self.assertEqual(runtime.shutdown(self.config, self.root, state_path=self.state, stopped_dir=self.stopped), 1)
            command.assert_not_called()

    def test_status_reads_apps_and_durable_activity_while_maintenance_holds_the_lock(self):
        config = {"apps": [self.config["apps"][0], self.config["apps"][-1]]}
        config_path = self.root / "config.json"
        config_path.write_text(json.dumps(config))
        lock_path = self.root / "maintenance.lock"
        runtime.Status(config, self.root).record_activity("ha", "update", "updated")
        output = StringIO()

        def health(app):
            if app.app["name"] == "dns":
                raise subprocess.TimeoutExpired("probe", 5)
            return True

        with lock_path.open("a") as lock, redirect_stdout(output), patch.object(runtime.App, "healthy", health), \
                patch.multiple(runtime, ROOT=self.root, CONFIG=config_path, MAINTENANCE_LOCK=lock_path,
                               POWEROFF_STATE=self.state, STOPPED_APPS=self.stopped), \
                patch.object(runtime.sys, "argv", ["controller", "status", "--stream"]):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.object(runtime.fcntl, "flock", side_effect=BlockingIOError), self.assertRaises(SystemExit) as exit_code:
                runtime.main()
            self.assertEqual(exit_code.exception.code, 0)
        result = subprocess.CompletedProcess([], 0, stdout=output.getvalue())
        report, _ = status_report(result)
        self.assertIsNone(report["apps"]["dns"]["healthy"])
        self.assertTrue(report["apps"]["ha"]["healthy"])
        self.assertEqual(report["activity"][0]["name"], "ha")
        self.assertFalse((self.root / "ha").exists())


class PowerLoss(BaseException):
    pass


class ContainerDnsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        apps = [
            {"name": "dns", "kind": "pihole", "settings": {
                "admin_password": "synthetic-test-password",
                "conditional_forwarding": {"server": "192.0.2.1", "domain": "lan.example.net",
                                           "networks": ["192.0.2.0/24"]}}},
            {"name": "ha", "kind": "homeassistant"},
            {"name": "photos", "kind": "immich"},
            {"name": "video", "kind": "jellyfin", "settings": {"media": {"nvme": "films"}}},
        ]
        self.config = load(overrides=("apps=" + json.dumps(apps), 'domain="lan.example.net"', "storage.nvme_bulk_mib=4096"))
        self.dns, self.ha, self.photos, self.video = [
            runtime.app_instance(self.config, app, root, None) for app in self.config["apps"]]

    def test_host_network_uses_loopback_without_making_pihole_depend_on_itself(self):
        self.assertEqual(self.dns.dns_args(), [])
        self.assertEqual(self.ha.dns_args(), ["--dns", "127.0.0.1", "--dns-search", "lan.example.net"])
        self.dns.app["enabled"] = False
        self.assertEqual(self.ha.dns_args(), [])
        self.dns.app["enabled"] = True
        self.dns.app["settings"]["conditional_forwarding"] = None
        self.assertEqual(self.ha.dns_args(), [])

    def test_group_keeps_private_aliases_ahead_of_dhcp_and_gateway_names(self):
        self.config["network"]["address"] = "192.0.2.10/24"
        self.config["domain"] = "example.net"
        generation = {"image": {key: key for key in self.photos.components}, "data": "gen-" + "a" * 32}
        directory = self.photos.data(generation)
        directory.mkdir()
        self.photos.seed(directory)
        with patch.object(runtime, "command") as command:
            self.photos.start(generation)
        runs = [call.args for call in command.call_args_list if call.args[0] == "systemd-run"]
        self.assertEqual(len(runs), len(self.photos.components))
        for args in runs:
            self.assertEqual(args[args.index("--dns") + 1], "192.0.2.10")
            self.assertEqual([args[i + 1] for i, arg in enumerate(args) if arg == "--dns-search"],
                             ["dns.podman", "lan.example.net", "example.net"])

    def test_jellyfin_recreates_once_and_tracks_the_appliance_lease(self):
        generation = {"image": "video", "data": "gen-" + "b" * 32}
        self.video.state["active"] = generation
        self.video.data(generation).mkdir()
        info = {"Image": "video", "State": {"Running": True}, "HostConfig": {"Dns": [], "DnsSearch": None}}
        with (patch.object(runtime, "appliance_ipv4", return_value="192.0.2.10") as address,
              patch.object(runtime, "CONFIG", self.video.root / "config.json"),
              patch.object(self.video, "media_paths", return_value={}),
              patch.object(self.video, "inspect", return_value=info),
              patch.object(self.video, "healthy", return_value=True),
              patch.object(self.video, "wait_healthy", return_value=True),
              patch.object(runtime, "command") as command):
            (self.video.root / "jellyfin").mkdir()
            info["Mounts"] = [{"Source": str(source), "Destination": target, "RW": not mode.startswith("ro")}
                              for source, target, mode in self.video.mount_specs(generation)]
            self.video.reconcile()
            args = command.call_args.args
            self.assertEqual(args[args.index("--dns") + 1], "192.0.2.10")
            self.assertEqual(args.count("--dns-search"), 1)
            self.assertEqual(args[args.index("--dns-search") + 1], "lan.example.net")
            info["HostConfig"].update(Dns=["192.0.2.10"], DnsSearch=["lan.example.net"])
            command.reset_mock()
            self.video.reconcile()
            command.assert_not_called()
            address.return_value = "192.0.2.11"
            self.assertFalse(self.video.matches(generation))


class FakeApp(runtime.App):
    running = None
    unhealthy = set()
    crash = None

    def stop(self):
        self.running = None

    def start(self, generation):
        self.running = generation
        # Simulate an incompatible database migration by the new image.
        database = self.data(generation) / 'database'
        if generation['image'] == 'old' and database.exists() and database.read_text() != 'old':
            raise RuntimeError('Old release cannot read the migrated schema')
        database.write_text(generation['image'])
        if generation['image'] == self.crash:
            raise PowerLoss()

    def wait_healthy(self):
        return self.running['image'] not in self.unhealthy

    def healthy(self):
        return self.running is not None and self.wait_healthy()

    def matches(self, generation):
        return self.running == generation

    def image(self, reference):
        return 'new'


def fake_command(*args, **kwargs):
    if args[0] == 'cp':
        shutil.copytree(args[-2], args[-1])
    return 1 if kwargs.get('check') is False else ''


class DeploymentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        apps = [
            {'name': 'pihole', 'kind': 'pihole', 'settings': {'admin_password': 'synthetic-test-password'}},
            {'name': 'homeassistant', 'kind': 'homeassistant'},
            {'name': 'immich', 'kind': 'immich'},
            {'name': 'opencloud', 'kind': 'opencloud'},
        ]
        self.config = load(overrides=('apps=' + json.dumps(apps),))
        self.app = FakeApp(self.config, self.config['apps'][0], self.root)
        self.command = patch.object(runtime, 'command', side_effect=fake_command)
        self.command.start()
        self.addCleanup(self.command.stop)
        self.sync = patch.object(runtime.os, 'sync', create=True)
        self.sync.start()
        self.addCleanup(self.sync.stop)

    def test_pihole_preferences_only_seed_the_initial_generation(self):
        self.app.deploy("old")
        path = self.app.data(self.app.state["active"]) / "pihole.toml"
        self.assertIn('upstreams = ["1.1.1.1", "9.9.9.9"]', path.read_text())
        self.assertNotIn("synthetic-test-password", str(runtime.command.call_args_list))
        path.write_text('[dns]\nupstreams = ["192.0.2.11"]\n')
        self.app.deploy("new")
        self.assertEqual((self.app.data(self.app.state["active"]) / "pihole.toml").read_text(), path.read_text())

    def test_success_preserves_previous_image_and_data(self):
        self.app.deploy('old')
        old = copy.deepcopy(self.app.state['active'])
        self.app.deploy('new')
        self.assertEqual(self.app.state['previous'], old)
        self.assertEqual((self.app.data(old) / 'database').read_text(), 'old')
        self.assertEqual(self.app.state['active']['image'], 'new')
        self.assertIsNone(self.app.state['pending'])

    def test_app_controls_keep_the_active_generation_and_respect_a_manual_stop(self):
        self.app.deploy('old')
        active = copy.deepcopy(self.app.state['active'])
        stopped_dir = self.root / 'stopped'
        self.config['apps'] = self.config['apps'][:1]
        with patch.object(runtime, 'App', return_value=self.app), \
                patch.object(self.app, 'pull_images') as pull, \
                patch.object(self.app, 'start', wraps=self.app.start) as start:
            def operate(action, name=None):
                return runtime.operate(self.config, action, self.root, app_name=name, stopped_dir=stopped_dir)

            self.assertEqual(operate('stop', 'pihole'), 0)
            self.assertIsNone(self.app.running)
            self.assertTrue((stopped_dir / 'pihole').exists())
            self.assertEqual(operate('reconcile'), 0)
            self.assertEqual(operate('update'), 0)
            self.assertEqual(operate('check'), 0)
            pull.assert_not_called()
            start.assert_not_called()

            self.assertEqual(operate('start', 'pihole'), 0)
            self.assertFalse((stopped_dir / 'pihole').exists())
            self.assertEqual(operate('restart', 'pihole'), 0)
            self.assertEqual([call.args for call in start.call_args_list], [(active,), (active,)])
            self.assertEqual(self.app.state['active'], active)
            self.assertEqual((self.app.data(active) / 'database').read_text(), 'old')
            pull.assert_not_called()

    def test_home_assistant_recreates_when_a_configured_serial_device_appears(self):
        config = copy.deepcopy(self.config)
        ha = next(app for app in config['apps'] if app['kind'] == 'homeassistant')
        ha['setup'] = {'integrations': [{'steps': {
            'user': {'serial_by_id': 'test-radio'},
            'manual_port_config': {'serial_by_id': 'test-radio'},
        }}]}
        app = runtime.App(config, ha, self.root)
        generation = {'image': 'test-image', 'data': 'gen-' + '1' * 32}
        app.data(generation).mkdir()
        info = {'State': {'Running': True}, 'Image': 'test-image',
                'Mounts': [{'Source': str(app.data(generation)), 'Destination': '/config'}]}
        serial = self.root / 'serial'
        serial.mkdir()
        adapter = serial / 'test-radio'
        device = Path(os.devnull).resolve()
        with patch.object(runtime, 'SERIAL_BY_ID', serial), patch.object(app, 'inspect', return_value=info):
            self.assertTrue(app.matches(generation))
            adapter.symlink_to(device)
            self.assertFalse(app.matches(generation))
            app.start(generation)
            self.assertIn(f'{device}:{adapter}:rw', runtime.command.call_args.args)
            info['Mounts'].append({'Source': str(device), 'Destination': str(adapter)})
            self.assertTrue(app.matches(generation))
            ha.update(setup=None, settings={"serial_by_id": ["test-radio"]})
            self.assertTrue(app.matches(generation))

    def test_failed_migration_restores_previous_data(self):
        self.app.deploy('old')
        old = copy.deepcopy(self.app.state['active'])
        self.app.unhealthy = {'new'}
        def simulate_image_cleanup(*args, **kwargs):
            if args[:2] == ('podman', 'image'):
                return 0
            return fake_command(*args, **kwargs)

        with patch.object(runtime, 'command', side_effect=simulate_image_cleanup) as command:
            with self.assertRaises(RuntimeError):
                self.app.deploy('new')
            self.app.cleanup()
            removals = [call.args[3] for call in command.call_args_list
                        if call.args[:3] == ('podman', 'image', 'rm')]
            self.assertEqual(removals, ['new'])
        self.assertEqual(self.app.state['active'], old)
        self.assertEqual((self.app.data(old) / 'database').read_text(), 'old')
        self.assertTrue(self.app.cooldown('new'))
        self.assertIsNone(self.app.state['pending'])
        self.assertEqual(len(list(self.app.root.glob('gen-*'))), 1)

    def test_bulk_update_rollback_restores_matching_files_and_database(self):
        pool = (self.root / 'pool').resolve()
        pool.mkdir()
        self.app.app['bulk_pool'] = 'nvme'
        self.app.storage.identities['nvme'] = 'fixture-uuid'
        with patch.object(self.app.storage, 'path', return_value=pool):
            self.app.deploy('old')
            old = copy.deepcopy(self.app.state['active'])
            (self.app.bulk_data(old) / 'photo').write_text('original')
            start = self.app.start

            def mutate_candidate(generation):
                start(generation)
                if generation['image'] == 'new':
                    (self.app.bulk_data(generation) / 'photo').write_text('changed')

            self.app.unhealthy = {'new'}
            with patch.object(self.app, 'start', side_effect=mutate_candidate), self.assertRaises(RuntimeError):
                self.app.deploy('new')
            self.assertEqual(self.app.state['active'], old)
            self.assertEqual((self.app.bulk_data(old) / 'photo').read_text(), 'original')
            self.assertEqual((self.app.data(old) / 'database').read_text(), 'old')
            self.assertEqual(list(self.app.bulk_root().glob('gen-*')), [self.app.bulk_data(old)])

    def test_missing_bulk_pool_skips_only_dependent_app(self):
        self.config['storage']['usb_uuid'] = 'missing'
        next(app for app in self.config['apps'] if app['kind'] == 'opencloud')['bulk_pool'] = 'usb'
        visited = []
        with patch.object(runtime.App, 'reconcile', lambda app: visited.append(app.app['name'])):
            self.assertEqual(runtime.operate(self.config, 'reconcile', self.root), 1)
        self.assertEqual(visited, ['pihole', 'homeassistant', 'immich'])
        status = json.loads((self.root / 'status.json').read_text())
        self.assertIn('storage:usb', status['faults'])
        self.assertIn('opencloud:runtime', status['faults'])
        self.assertFalse((self.root / 'opencloud/state.json').exists())

    def test_boot_check_allows_a_recovered_probe_and_rejects_a_persistent_failure(self):
        self.app.deploy('old')
        for probe_results, expected in (([False, True], 0), ([False] * 6, 1)):
            with self.subTest(probe_results=probe_results):
                with patch.object(runtime.App, 'healthy', side_effect=probe_results) as probe, \
                        patch.object(runtime.time, 'sleep'):
                    self.assertEqual(runtime.operate(self.config, 'check', self.root), expected)
                self.assertEqual(probe.call_count, len(probe_results))

    def test_new_installation_cannot_claim_external_generations_from_lost_nvme(self):
        pool = (self.root / 'pool').resolve()
        pool.mkdir()
        self.app.app['bulk_pool'] = 'usb'
        self.app.storage.identities['usb'] = 'fixture-uuid'
        with patch.object(self.app.storage, 'path', return_value=pool):
            self.app.deploy('old')
            original = self.app.bulk_data(self.app.state['active'])
            (original / 'photo').write_text('original')
        new_install = FakeApp(self.config, self.app.app, self.root / 'new-ssd')
        new_install.storage.identities['usb'] = 'fixture-uuid'
        with patch.object(new_install.storage, 'path', return_value=pool):
            with self.assertRaisesRegex(runtime.StorageUnavailable, 'another installation'):
                new_install.deploy('new')
        self.assertEqual((original / 'photo').read_text(), 'original')

    def test_power_loss_during_candidate_recovers_from_durable_journal(self):
        self.app.deploy('old')
        self.app.crash = 'new'
        with self.assertRaises(PowerLoss):
            self.app.deploy('new')
        recovered = FakeApp(self.config, self.config['apps'][0], self.root)
        self.assertEqual(recovered.state['pending']['image'], 'new')
        with self.assertRaisesRegex(RuntimeError, 'interrupted'):
            recovered.reconcile()
        self.assertEqual(recovered.state['active']['image'], 'old')
        self.assertIsNone(recovered.state['pending'])
        self.assertEqual((recovered.data(recovered.state['active']) / 'database').read_text(), 'old')

    def test_failed_rollback_keeps_pending_journal(self):
        self.app.deploy('old')
        self.app.unhealthy = {'new', 'old'}
        with self.assertRaisesRegex(RuntimeError, 'Rollback failed'):
            self.app.deploy('new')
        loaded = json.loads(self.app.path.read_text())
        self.assertEqual(loaded['pending']['image'], 'new')
        self.assertEqual(loaded['active']['image'], 'old')
        self.app.unhealthy = set()
        self.app.rollback_pending()
        self.assertIsNone(self.app.state['pending'])

    def test_copy_failure_restarts_old_without_candidate(self):
        self.app.deploy('old')
        old = copy.deepcopy(self.app.state['active'])
        def fail_copy(*args, **kwargs):
            if args[0] == 'cp':
                raise OSError('disk full')
            return fake_command(*args, **kwargs)
        with patch.object(runtime, 'command', side_effect=fail_copy), self.assertRaises(OSError):
            self.app.deploy('new')
        self.assertEqual(self.app.running, old)
        self.assertEqual(json.loads(self.app.path.read_text())['active'], old)

    def test_pull_failure_never_stops_active(self):
        self.app.deploy('old')
        old = copy.deepcopy(self.app.state['active'])
        with patch.object(runtime, 'command', side_effect=RuntimeError('offline')):
            with self.assertRaises(RuntimeError):
                self.app.update()
        self.assertEqual(self.app.running, old)
        self.assertEqual(self.app.state['active'], old)

    def test_rejected_image_is_not_redeployed_during_cooldown(self):
        self.app.deploy('old')
        self.app.state['failed']['new'] = time.time()
        with patch.object(self.app, 'deploy') as deploy:
            with self.assertRaisesRegex(RuntimeError, 'cooldown'):
                self.app.update()
            deploy.assert_not_called()
        self.assertEqual(self.app.state['active']['image'], 'old')

    def test_cleanup_retains_two_generations(self):
        for image in ('one', 'two', 'three'):
            self.app.deploy(image)
        self.assertEqual(len(list(self.app.root.glob('gen-*'))), 2)
        self.assertEqual(self.app.state['previous']['image'], 'two')

    def test_late_failure_rolls_back_once(self):
        self.app.deploy('old')
        self.app.deploy('new')
        self.app.unhealthy = {'new'}
        with self.assertRaisesRegex(RuntimeError, 'rolled back'):
            self.app.reconcile()
        self.assertEqual(self.app.state['active']['image'], 'old')
        self.assertIsNone(self.app.state['previous'])
        self.assertTrue(self.app.cooldown('new'))

    def test_invalid_state_cannot_escape_data_tree(self):
        with self.assertRaises(ValueError):
            self.app.data({'data': 'gen-../../outside'})

    def test_missing_data_is_not_silently_replaced(self):
        with patch.object(runtime, 'command') as command:
            with self.assertRaisesRegex(RuntimeError, 'data missing'):
                runtime.App.start(self.app, {'data': 'gen-' + 'a' * 32, 'image': 'old'})
            command.assert_not_called()

    def test_cleanup_protects_another_apps_rollback_image(self):
        self.app.deploy('old')
        other = FakeApp(self.config, self.config['apps'][1], self.root)
        other.deploy('shared')
        other.deploy('other-new')
        self.app.state['images'].append('shared')
        with patch.object(runtime, 'command', return_value=0) as command:
            self.app.cleanup()
        self.assertFalse(any(call.args[:3] == ('podman', 'image', 'rm') and call.args[3] == 'shared'
                             for call in command.call_args_list))

    def test_other_apps_continue_after_failure(self):
        visited = []
        def update(app):
            visited.append(app.app['name'])
            if app.app['name'] == 'pihole':
                raise RuntimeError('candidate unhealthy')
        with patch.object(runtime.App, 'update', update):
            self.assertEqual(runtime.operate(self.config, 'update', self.root), 1)
        self.assertEqual(visited, ['pihole', 'homeassistant', 'immich', 'opencloud'])
        faults = json.loads((self.root / 'status.json').read_text())['faults']
        self.assertEqual(list(faults), ['pihole:update'])

    def test_manual_update_targets_one_app_and_records_the_result(self):
        self.app.app['auto_update'] = False
        self.config['storage']['usb_uuid'] = 'unrelated-storage'
        self.app.deploy('old')
        with patch.object(runtime, 'App', FakeApp):
            for result in ('updated', 'up-to-date'):
                with self.subTest(result=result):
                    self.assertEqual(runtime.operate(self.config, 'update', self.root, app_name='pihole'), 0)
                    state = json.loads(self.app.path.read_text())
                    self.assertEqual(state['active']['image'], 'new')
                    self.assertEqual(state['previous']['image'], 'old')
                    status = json.loads((self.root / 'status.json').read_text())
                    self.assertEqual(status['updates']['pihole']['result'], result)
        self.assertEqual(list(self.root.glob('*/state.json')), [self.app.path])

    def test_reconcile_cannot_clear_rejected_update_fault(self):
        status = runtime.Status(self.config, self.root)
        status.record('pihole:update', 'bad version')
        with patch.object(runtime.App, 'reconcile'):
            runtime.operate(self.config, 'reconcile', self.root)
        self.assertIn('pihole:update', json.loads(status.path.read_text())['faults'])

    def test_maintenance_preserves_setup_failure_separately_from_image_check(self):
        app = self.config['apps'][1]
        self.config['apps'] = [app]
        app['setup'] = {'entities': [{'entity_id': 'sensor.temperature'}]}
        managed = runtime.App(self.config, app, self.root)
        managed.state["setup_pending"] = True
        managed.save()
        progress = {'status': 'error', 'pending': [], 'errors': ['entity_name_collision:0']}
        result = subprocess.CompletedProcess([], 0, stdout=json.dumps(progress), stderr='private initializer output')
        with patch.object(runtime, 'CONFIG', Path(runtime.__file__).with_name('config.json')), \
                patch.object(runtime.App, 'reconcile'), patch.object(runtime.App, 'update'), \
                patch.object(runtime.subprocess, 'run', return_value=result) as initialize, \
                patch.dict(os.environ, INVOCATION_ID='image-update'):
            self.assertEqual(runtime.operate(self.config, 'update', self.root), 1)
            saved = json.loads((self.root / 'status.json').read_text())
            failure = saved['maintenance']['update']
            self.assertEqual(failure['invocation'], 'image-update')
            self.assertIn('entity_name_collision:0', failure['failures']['homeassistant:setup'])
            self.assertEqual(saved['updates']['homeassistant']['result'], 'up-to-date')
            self.assertNotIn('private initializer output', json.dumps(saved))

            with patch.object(runtime.App, 'healthy', return_value=True), patch('builtins.print') as output:
                self.assertEqual(runtime.operate(self.config, 'status', self.root), 1)
                report = json.loads(output.call_args.args[0])
            self.assertEqual(report['apps']['homeassistant']['setup']['collision_targets'],
                             {'entity_name_collision:0': 'sensor.temperature'})

            initialize.side_effect = subprocess.TimeoutExpired('podman', 120)
            with patch.dict(os.environ, INVOCATION_ID='app-reconcile'):
                self.assertEqual(runtime.operate(self.config, 'reconcile', self.root), 1)
                saved = json.loads((self.root / 'status.json').read_text())
                self.assertIn('setup_timed_out', saved['maintenance']['reconcile']['failures']['homeassistant:setup'])
                self.assertEqual(saved['maintenance']['update'], failure)

                initialize.side_effect = None
                initialize.return_value.stdout = json.dumps({'status': 'complete', 'pending': [], 'errors': []})
                self.assertEqual(runtime.operate(self.config, 'reconcile', self.root), 0)
                saved = json.loads((self.root / 'status.json').read_text())
                self.assertEqual(saved['maintenance']['reconcile']['failures'], {})
                self.assertEqual(saved['maintenance']['update'], failure)
                self.assertNotIn('homeassistant:setup', saved['faults'])
                initialize.reset_mock()
                self.assertEqual(runtime.operate(self.config, 'reconcile', self.root), 0)
                initialize.assert_not_called()

    def test_notifications_are_change_only_and_retryable(self):
        status = runtime.Status(self.config, self.root)
        status.record('pihole:update', 'bad version')
        before = status.path.read_bytes()
        status.record('pihole:update', 'bad version')
        self.assertEqual(status.path.read_bytes(), before)
        config = copy.deepcopy(self.config)
        config['notifications']['webhook_url'] = 'https://example.test/hook'
        status.config = config
        with patch.object(runtime.urllib.request, 'build_opener') as opener:
            opener.return_value.open.side_effect = OSError('offline')
            status.flush()
        self.assertIn('pihole:update', status.state['outbox'])
        status.record('pihole:update')
        self.assertEqual(status.state['outbox']['pihole:update']['status'], 'recovered')
        self.assertFalse(status.state['faults'])


class DNSTests(unittest.TestCase):
    def test_parses_address_and_rejects_mismatched_or_truncated_response(self):
        packet = struct.pack('!6H', 42, 0x8180, 1, 1, 0, 0)
        packet += b'\x01a\x04test\0' + struct.pack('!HH', 1, 1)
        packet += b'\xc0\x0c' + struct.pack('!HHIH', 1, 1, 60, 4) + b'\xc0\x00\x02\x01'
        self.assertEqual(runtime.dns_answers(packet, 42), ['192.0.2.1'])
        with self.assertRaises(ValueError):
            runtime.dns_answers(packet, 43)
        with self.assertRaises(ValueError):
            runtime.dns_answers(packet[:-1], 42)
