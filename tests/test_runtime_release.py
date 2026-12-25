import argparse
import hashlib
from io import BytesIO
import json
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from home_stack import runtime_bundle, update
from runtime import dashboard_ops, runtime_update


class RuntimeBundleTests(unittest.TestCase):
    def test_install_preserves_appliance_config_and_uses_the_enabled_runtime_components(self):
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory).resolve()
            root = work / "snapshot"
            private = {
                runtime_bundle.CONFIG: b'{"apps":[{"kind":"jellyfin","enabled":true}],"gateway_hosts":{},"storage":{"usb_uuid":"mirror"}}\n',
                runtime_bundle.SETTINGS: b'{"proxy":{"hosts":{}},"auth":{"credential":"existing-owner"}}\n',
                Path("etc/home-stack/jellyfin.env"): b"PRIVATE=existing-value\n",
                Path("etc/home-stack-dashboard/tls-key.pem"): b"private TLS key",
                Path("var/lib/home-stack-dashboard/auth.json"): b"enrollment state",
                Path("etc/systemd/system/home-stack-update.timer"): b"existing calendar",
            }
            for name, data in private.items():
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
                path.chmod(0o600)
            bundle = work / runtime_bundle.ASSET
            runtime_bundle.make_bundle("v1.2.3", bundle)
            digest = hashlib.sha256(bundle.read_bytes()).hexdigest()
            with patch.object(runtime_bundle.subprocess, "run") as imports:
                self.assertTrue(runtime_bundle.install_bundle(bundle, "v1.2.3", digest, root))
                self.assertFalse(runtime_bundle.install_bundle(bundle, "v1.2.3", digest, root))
                self.assertEqual(imports.call_count, 2)
            for name, data in private.items():
                path = root / name
                self.assertEqual(path.read_bytes(), data)
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertTrue((root / "etc/home-stack-dashboard/dashboard_ui/dashboard.js").is_file())
            self.assertTrue((root / "etc/home-stack/proxy.py").is_file())
            self.assertTrue((root / "etc/home-stack/runtime_update.py").is_file())
            self.assertEqual((root / "etc/systemd/system" / runtime_bundle.UPDATE_UNIT).read_text(),
                             runtime_bundle.UPDATE_SERVICE)
            self.assertEqual((root / "etc/systemd/system" / runtime_bundle.POWEROFF_UNIT).read_text(),
                             runtime_bundle.POWEROFF_SERVICE)
            self.assertTrue((root / "etc/home-stack" / runtime_bundle.STORAGE_HEALTH_MODULE).is_file())
            for name, unit in (runtime_bundle.STORAGE_HEALTH_UNITS | runtime_bundle.USB_UNITS).items():
                self.assertEqual((root / "etc/systemd/system" / name).read_text(), unit)
            self.assertEqual((root / "etc/home-stack/jellyfin/ffmpeg").stat().st_mode & 0o777, 0o755)
            service = (root / "etc/systemd/system/home-stack-update@.service").read_text()
            self.assertIn("Requires=home-stack-gateway-firewall.service", service)
            self.assertIn("controller.py update --app %i", service)
            for action in ("start", "stop", "restart"):
                control = (root / f"etc/systemd/system/home-stack-app-{action}@.service").read_text()
                self.assertIn(f"controller.py {action} --app %i", control)
            self.assertEqual(json.loads((root / runtime_bundle.MARKER).read_text())["sha256"], digest)

    def test_runtime_release_migrates_an_existing_fleet_without_losing_its_source_or_seed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            config = root / runtime_bundle.CONFIG
            config.parent.mkdir(parents=True)
            config.write_text('{"apps": []}')
            loader = root / runtime_bundle.FLEET_LOADER
            bootstrap = '#!/bin/sh\nif [ -f "$STATE_DIRECTORY/bootstrap.tar" ]; then\n    load_archive\nfi\n'
            reference = "reference=example.net/fleet:latest\n"
            legacy = 'config_file="$1"\nvalidate_candidate() {\n    case "$result" in\n        0|78) return 0 ;;\n    esac\n}\n'
            legacy += 'if pull_and_validate; then\n    promote\nelse\n    use_local\nfi\n'
            thermostat = 'private="$STATE_DIRECTORY/private"\nif [ ! -e "$private" ]; then\n    seed_thermostat\nfi\n'
            loader.write_text(bootstrap + reference + legacy + thermostat)
            quadlet = root / "etc/containers/systemd/pxe-fleet.container"
            quadlet.parent.mkdir(parents=True)
            quadlet.write_text("existing Fleet Quadlet")
            bundle = root / runtime_bundle.ASSET
            runtime_bundle.make_bundle("v1.2.3", bundle)
            digest = hashlib.sha256(bundle.read_bytes()).hexdigest()
            self.assertTrue(runtime_bundle.install_bundle(bundle, "v1.2.3", digest, root))
            expected = bootstrap + reference + runtime_bundle.FLEET_PREPARE + " --dashboard-recovery\n" + thermostat
            self.assertEqual(loader.read_text(), expected)
            self.assertEqual(config.read_text(), '{"apps": []}')
            self.assertEqual(quadlet.read_text(), "existing Fleet Quadlet")
            self.assertTrue((root / "etc/systemd/system" / runtime_bundle.FLEET_UPDATE_UNIT).is_file())
            self.assertTrue(runtime_bundle.migrate_fleet_loader(loader))
            self.assertEqual(loader.read_text(), expected)

    def test_archive_rejects_unverified_or_non_runtime_content(self):
        with tempfile.TemporaryDirectory() as directory:
            bundle = Path(directory) / runtime_bundle.ASSET
            runtime_bundle.make_bundle("v1.2.3", bundle)
            with self.assertRaisesRegex(ValueError, "integrity"):
                runtime_bundle.read_bundle(bundle, "v1.2.3", "0" * 64)
            with tarfile.open(bundle, "w:gz") as archive:
                member = tarfile.TarInfo(str(runtime_bundle.CONFIG))
                member.size = 2
                archive.addfile(member, BytesIO(b"{}"))
            digest = hashlib.sha256(bundle.read_bytes()).hexdigest()
            with self.assertRaisesRegex(ValueError, "Unexpected runtime archive entry"):
                runtime_bundle.read_bundle(bundle, "v1.2.3", digest)


class ApplianceUpdateTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.state = self.root / "state"
        context = patch.multiple(runtime_update, STATE=self.state, MARKER=self.root / "running.json",
                                 WORK_ROOT=self.root)
        context.start()
        self.addCleanup(context.stop)
        self.tag = "v1.3.0"
        asset = self.root / runtime_bundle.ASSET
        runtime_bundle.make_bundle(self.tag, asset)
        self.archive = asset.read_bytes()
        self.asset = {"name": runtime_bundle.ASSET, "size": len(self.archive),
                      "digest": "sha256:" + hashlib.sha256(self.archive).hexdigest(),
                      "browser_download_url": f"{runtime_update.DOWNLOAD}/{self.tag}/{runtime_bundle.ASSET}"}
        self.metadata = {"tag_name": self.tag, "draft": False, "prerelease": False,
                         "immutable": True, "assets": [self.asset]}

    def test_check_pins_the_immutable_release_and_rejects_unchecked_or_older_versions(self):
        with patch.object(runtime_update, "fetch", return_value=json.dumps(self.metadata).encode()) as fetch:
            runtime_update.check()
            fetch.assert_called_once_with(runtime_update.API + "/latest", 1024 * 1024)
            self.assertTrue(runtime_update.status()["available"])
            with self.assertRaisesRegex(ValueError, "Check for updates"):
                runtime_update.prepare_install("v1.3.1")
            runtime_update.MARKER.write_text('{"tag":"v1.4.0"}')
            self.assertFalse(runtime_update.status()["available"])
            with self.assertRaisesRegex(ValueError, "Check for updates"):
                runtime_update.prepare_install(self.tag)
        for changes in ({"immutable": False}, {"draft": True}, {"prerelease": True},
                        {"assets": [dict(self.asset, digest="sha256:123")]},
                        {"assets": [dict(self.asset, browser_download_url="https://example.net/other")]}):
            with patch.object(runtime_update, "fetch", return_value=json.dumps(dict(self.metadata, **changes)).encode()):
                with self.assertRaises(ValueError):
                    runtime_update.check()

    def test_install_verifies_the_download_and_stages_before_scheduling_a_reboot(self):
        metadata = json.dumps(self.metadata).encode()
        with patch.object(runtime_update, "fetch", return_value=metadata):
            runtime_update.check()
            runtime_update.prepare_install(self.tag)
        with patch.object(runtime_update, "fetch", side_effect=(metadata, b"x" + self.archive[1:])), \
                patch.object(runtime_bundle, "stage_bundle") as stage, \
                patch.object(runtime_update.subprocess, "run") as reboot:
            self.assertEqual(runtime_update.install(), 1)
            self.assertEqual(runtime_update.status()["install"]["phase"], "failed")
            stage.assert_not_called()
            reboot.assert_not_called()

        def inspect_transaction(bundle, tag, digest, installer):
            self.assertEqual(tag, self.tag)
            self.assertEqual(digest, self.asset["digest"].removeprefix("sha256:"))
            self.assertEqual(bundle.read_bytes(), self.archive)
            self.assertEqual(installer.read_bytes(), Path(runtime_bundle.__file__).read_bytes())
            reboot.assert_not_called()

        with patch.object(runtime_update, "fetch", side_effect=(metadata, self.archive)), \
                patch.object(runtime_bundle, "stage_bundle", side_effect=inspect_transaction) as stage, \
                patch.object(runtime_update.subprocess, "run") as reboot:
            self.assertEqual(runtime_update.install(), 0)
            stage.assert_called_once()
            self.assertEqual(runtime_update.status()["install"]["phase"], "rebooting")
            self.assertEqual(reboot.call_args.args[0][-2:], ["systemctl", "reboot"])

    def test_dashboard_checks_and_queues_only_the_selected_runtime_update(self):
        service = {runtime_update.UNIT: {"LoadState": "loaded", "ActiveState": "inactive", "Job": "0"}}
        with patch.object(dashboard_ops, "units_status", return_value=service), \
                patch.object(runtime_update, "fetch", return_value=json.dumps(self.metadata).encode()) as fetch, \
                patch.object(dashboard_ops, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
            self.assertFalse(dashboard_ops.runtime_release("status")[1]["available"])
            fetch.assert_not_called()
            self.assertEqual(dashboard_ops.runtime_release(f"install:{self.tag}")[0], 409)
            self.assertTrue(dashboard_ops.runtime_release("check")[1]["available"])
            self.assertEqual(dashboard_ops.runtime_release("install:v1.3.1")[0], 409)
            run.assert_not_called()
            self.assertEqual(dashboard_ops.runtime_release(f"install:{self.tag}")[0], 202)
            run.assert_called_once_with("systemctl", "--no-ask-password", "--no-block", "start", "--", runtime_update.UNIT)
            service[runtime_update.UNIT]["ActiveState"] = "activating"
            self.assertEqual(dashboard_ops.runtime_release(f"install:{self.tag}")[0], 409)


class UpdateCommandTests(unittest.TestCase):
    def test_failed_release_verification_prevents_staging(self):
        args = argparse.Namespace(tag=None, identity=None, host="stack.local", check=False, reboot=True)
        release = {"tagName": "v1.2.3", "isDraft": False, "isPrerelease": False, "isImmutable": True,
                   "assets": [{"name": runtime_bundle.ASSET}]}
        rejected = subprocess.CalledProcessError(1, ["gh", "release", "verify-asset"])
        with patch.object(update.subprocess, "check_output", side_effect=[json.dumps(release), "{}"]), \
                patch.object(update.subprocess, "run", side_effect=[None, rejected]) as run:
            with self.assertRaises(subprocess.CalledProcessError):
                update.update(args)
        self.assertEqual([call.args[0][:3] for call in run.call_args_list],
                         [["gh", "release", "download"], ["gh", "release", "verify-asset"]])
