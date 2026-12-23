import fcntl
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from urllib.request import Request
from unittest.mock import patch

from home_stack.config import app_config, load
from runtime import controller, dashboard_apps, dashboard_ops, proxy


class DashboardApplicationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.config = load(overrides=[
            'apps=[{"name":"ha","kind":"homeassistant"},{"name":"photos","kind":"immich"},'
            '{"name":"dns","kind":"pihole","environment":{"TOKEN":"stored-secret","OLD":"remove"},'
            '"settings":{"admin_password":"synthetic-password","web_port":8081}}]',
            'dashboard={"origin":"http://localhost:8765"}'])
        self.settings = dict(self.config.pop("dashboard"), fleet=False)
        self.path = self.root / "config.json"
        self.path.write_text(json.dumps(self.config))
        self.lock = self.root / "lock"
        for target, changes in (
                (dashboard_ops, dict(CONFIG=self.path, ROOT=self.root, STOPPED_APPS=self.root / "stopped",
                                     MAINTENANCE_LOCK=self.lock)),
                (controller, dict(CONFIG=self.path)), (proxy, dict(CONFIG=self.path, STATE=self.root))):
            patches = patch.multiple(target, **changes)
            patches.start()
            self.addCleanup(patches.stop)
        self.changes = {"image": "example.net/app:stable", "ports": ["8088:80/tcp"],
                        "health": {"kind": "http", "url": "http://127.0.0.1:8088/health"},
                        "environment": {"KEY": "new-secret"}}

    def save(self, changes, name="media", revision=None):
        return dashboard_ops.save_application(dict(name=name, revision=revision, changes=changes), self.settings)

    def test_media_mounts_require_existing_directories_on_configured_pools(self):
        jellyfin = app_config({"name": "media", "kind": "jellyfin", "settings": {"media": {"nvme": "Movies"}}})
        self.config["apps"].append(jellyfin)
        self.config["storage"]["nvme_uuid"] = "test-pool"
        (self.root / "Library").mkdir()
        (self.root / "Alias").symlink_to(self.root / "Library")

        def change(media):
            data = {"name": "media", "revision": "provisioned", "changes": {"media": media}}
            return dashboard_apps.change(self.config, self.settings, data, self.root)

        with patch.object(dashboard_apps.Storage, "path", return_value=self.root):
            for media in ({"nvme": None}, {"usb": "Library"}, {"nvme": "../Library"},
                          {"nvme": "apps/photos"}, {"nvme": "Missing"}, {"nvme": "Alias"}):
                with self.subTest(media=media), self.assertRaises(ValueError):
                    change(media)
            config, job = change({"nvme": "Library"})
        self.assertEqual(job, "restart")
        self.assertEqual(config["apps"][-1]["settings"]["media"]["nvme"], "Library")
        self.assertEqual(jellyfin["settings"]["media"]["nvme"], "Movies")

    def test_container_health_redirect_stays_on_the_original_endpoint(self):
        initial = Request("http://127.0.0.1:8088/")
        redirect = controller.LocalRedirect().redirect_request
        self.assertIsNone(redirect(initial, None, 302, "", {}, "http://127.0.0.1:8766/api/session"))
        self.assertIsNone(redirect(initial, None, 302, "", {}, "https://example.net/"))
        self.assertEqual(redirect(initial, None, 302, "", {}, "http://127.0.0.1:8088/ready").host, initial.host)

    @patch.object(dashboard_ops, "run")
    def test_app_journal_is_limited_to_that_apps_known_units(self, run):
        run.return_value = subprocess.CompletedProcess([], 0, stdout="event", stderr="")
        self.assertEqual(dashboard_ops.dispatch("app-journal:sshd.service", self.config, False)[0], 404)
        run.assert_not_called()
        code, result = dashboard_ops.dispatch("app-journal:photos", self.config, False)
        self.assertEqual(code, 200)
        self.assertEqual(result["readings"][0]["output"], "event")
        self.assertEqual({arg for arg in run.call_args.args if arg.startswith("--unit=")}, {
            "--unit=home-stack-app-start@photos.service", "--unit=home-stack-app-stop@photos.service",
            "--unit=home-stack-app-restart@photos.service", "--unit=home-stack-update@photos.service"})

    @patch.object(dashboard_ops, "units_status", return_value={})
    @patch.object(dashboard_ops, "run", return_value=subprocess.CompletedProcess([], 0))
    def test_created_app_uses_the_controller_and_preserves_private_configuration(self, run, units):
        self.assertEqual(self.save(self.changes)[0], 202)
        run.assert_called_once_with("systemctl", "--no-ask-password", "--no-block", "start", "--",
                                    "home-stack-app-start@media.service")
        config = json.loads(self.path.read_text())
        self.assertEqual(config["apps"][:-1], self.config["apps"])
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        app = config["apps"][-1]
        self.assertFalse(app["privileged"])
        self.assertEqual(app["network"], "bridge")
        self.assertNotIn("new-secret", json.dumps(dashboard_apps.describe(app)))
        managed = controller.App(config, app, self.root)
        with patch.object(managed, "bootstrap") as bootstrap:
            managed.reconcile()
            bootstrap.assert_called_once()
        self.assertEqual((self.root / "media.env").read_text().splitlines(), ["KEY=new-secret", "TZ=Etc/UTC"])
        self.assertFalse(managed.settings_pending())
        self.assertEqual(self.save(self.changes)[0], 400)
        self.assertEqual(self.save({"auto_update": False}, "media", app["revision"])[0], 200)
        self.assertEqual(self.save({"auto_update": True}, "media", app["revision"])[0], 409)
        self.assertEqual(run.call_count, 1)

    def test_rejects_collision_unsafe_placement_and_unsupported_host_controls(self):
        before = self.path.read_bytes()
        with self.lock.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(self.save(self.changes)[0], 409)
        for name in ("photos-machine-learning", "ha", "../unsafe"):
            self.assertEqual(self.save(self.changes, name)[0], 400)
        self.settings["fleet"] = True
        for edit in ({"privileged": True}, {"network": "host"}, {"kind": "pihole"}, {"seed": {}},
                     {"data_path": "../data"}, {"bulk_pool": "usb"}, {"image": "short"},
                     {"ports": ["8088:80/udp"]}, {"ports": ["8088:80/tcp", "8088:81/tcp"]},
                     {"environment": {"BAD": "evil\nSECOND=value"}}, {"auto_update": 1},
                     {"health": {"kind": "http", "url": "http://example.org:8088"}},
                     {"health": {"kind": "tcp", "port": 8765}}):
            with self.subTest(edit=edit):
                self.assertEqual(self.save({**self.changes, **edit})[0], 400)
        for port in (22, 443, 8099, 8123, 8765, 2283, 8081):
            data = dict(self.changes, ports=[f"{port}:80/tcp"], health={"kind": "tcp", "port": port})
            self.assertEqual(self.save(data)[0], 400)
        for name, changes in (("ha", {"image": "example.net/other"}), ("ha", {"environment": {"A": "B"}}),
                              ("photos", {"environment": {"DB_HOSTNAME": "bad"}}),
                              ("dns", {"dns": {"admin_password": "bad"}})):
            self.assertEqual(self.save(changes, name, "provisioned")[0], 400)
        self.assertEqual(self.path.read_bytes(), before)

    @patch.object(dashboard_ops, "run")
    def test_stopped_app_keeps_its_stop_marker_and_restores_settings_on_failed_start(self, run):
        self.assertNotIn("dns", dashboard_apps.editable(self.config["apps"][-1]))
        # Existing installations retain their environment-managed DNS editor.
        self.config["apps"][-1]["settings"].pop("seed_preferences")
        self.path.write_text(json.dumps(self.config))
        marker = dashboard_ops.STOPPED_APPS / "dns"
        marker.parent.mkdir()
        marker.touch()
        self.assertEqual(self.save({"dns": {"dnssec": True}, "environment": {"OLD": None, "EXTRA": "abc"}},
                                   "dns", "provisioned"), (200, {"saved": True, "pending": True}))
        run.assert_not_called()
        self.assertTrue(marker.exists())
        config = json.loads(self.path.read_text())
        app = config["apps"][-1]
        visible = json.dumps(dashboard_apps.describe(app))
        for secret in ("synthetic-password", "stored-secret", "abc"):
            self.assertNotIn(secret, visible)
        self.assertEqual(app["environment"], {"TOKEN": "stored-secret", "EXTRA": "abc"})
        managed = controller.App(config, app, self.root)
        generation = {"image": "same", "data": "gen-" + "1" * 32}
        managed.state.update(active=generation, previous={"image": "older"})
        launched = []

        def start(active):
            self.assertEqual(active, generation)
            launched.append((self.root / "dns.env").read_text())

        with patch.object(managed, "start", start), patch.object(managed, "stop"), \
                patch.object(managed, "wait_healthy", side_effect=[False, True]):
            with self.assertRaisesRegex(RuntimeError, "restored"):
                managed.reconcile()
        self.assertIn("FTLCONF_dns_dnssec=true", launched[0])
        self.assertIn("FTLCONF_dns_dnssec=false", launched[1])
        self.assertNotIn("EXTRA=abc", launched[1])
        restored = json.loads(self.path.read_text())["apps"][-1]
        self.assertEqual(restored["environment"], self.config["apps"][-1]["environment"])
        self.assertNotIn("restore_settings", restored)
        self.assertFalse(managed.settings_pending())

    @patch.object(dashboard_ops, "units_status", return_value={})
    @patch.object(dashboard_ops, "run", return_value=subprocess.CompletedProcess([], 0))
    def test_web_app_is_blocked_before_publishing_and_port_cannot_bypass_gateway(self, run, units):
        self.settings.update(proxy={"http_port": 8080, "setup_port": 8766, "hosts": {}, "wan_port": 8444,
                                    "lan_networks": ["192.168.0.0/16"]})
        self.config["gateway_hosts"] = {}
        self.path.write_text(json.dumps(self.config))
        before = self.path.read_bytes()
        with patch.object(proxy, "configure_firewall", side_effect=OSError):
            with self.assertRaises(OSError):
                self.save(self.changes)
        self.assertEqual(self.path.read_bytes(), before)
        run.assert_not_called()
        with patch.object(proxy, "configure_firewall") as firewall:
            self.assertEqual(self.save(self.changes)[0], 202)
            service = firewall.call_args.args[1]["media"]
            self.assertFalse(service["direct"] or service["wan"])
        config = json.loads(self.path.read_text())
        revision = config["apps"][-1]["revision"]
        self.assertEqual(self.save({"health": {"kind": "tcp", "port": 8088}}, "media", revision)[0], 400)
        for port in (8080, 8766, 8444):
            self.assertEqual(self.save(dict(self.changes, ports=[f"{port}:80/tcp"],
                                            health={"kind": "tcp", "port": port}), "other")[0], 400)

    @patch.object(dashboard_ops, "units_status", return_value={})
    @patch.object(dashboard_ops, "run", return_value=subprocess.CompletedProcess([], 0))
    def test_fleet_update_requires_an_image_source_and_queues_its_update_job(self, run, units):
        request = "app-update:pxe-fleet.service"
        self.assertEqual(dashboard_ops.dispatch(request, self.config, True)[0], 404)
        loader = self.root / "pxe-fleet-load-image.sh"
        loader.write_text("reference=example.net/fleet:latest\n")
        self.assertEqual(dashboard_ops.dispatch(request, self.config, False)[0], 404)
        self.assertEqual(dashboard_ops.dispatch(request, self.config, True)[0], 202)
        run.assert_called_once_with("systemctl", "--no-ask-password", "--no-block", "start", "--",
                                    dashboard_ops.FLEET_UPDATE_UNIT)
        units.return_value = {dashboard_ops.FLEET_UPDATE_UNIT: {"ActiveState": "activating"}}
        self.assertEqual(dashboard_ops.dispatch("app-control:stop:pxe-fleet.service", self.config, True)[0], 409)

    def test_fleet_scheduled_updates_are_opt_in(self):
        loader = self.root / "pxe-fleet-load-image.sh"
        loader.write_text("reference=example.net/fleet:latest\n")
        data = {"name": "pxe-fleet.service", "revision": "disabled", "changes": {"auto_update": True}}
        settings = dict(self.settings, fleet=True)
        self.assertEqual(dashboard_ops.save_application(data, settings), (200, {"saved": True}))
        self.assertTrue(json.loads(self.path.read_text())["fleet_auto_update"])
        self.assertEqual(dashboard_ops.save_application(data, settings)[0], 409)
