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


class RuntimeBundleTests(unittest.TestCase):
    def test_install_preserves_appliance_config_and_uses_the_enabled_runtime_components(self):
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory).resolve()
            root = work / "snapshot"
            private = {
                runtime_bundle.CONFIG: b'{"apps":[{"kind":"jellyfin","enabled":true}],"gateway_hosts":{}}\n',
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
            self.assertEqual((root / "etc/home-stack/jellyfin/ffmpeg").stat().st_mode & 0o777, 0o755)
            service = (root / "etc/systemd/system/home-stack-update@.service").read_text()
            self.assertIn("Requires=home-stack-gateway-firewall.service", service)
            self.assertIn("controller.py update --app %i", service)
            for action in ("start", "stop", "restart"):
                control = (root / f"etc/systemd/system/home-stack-app-{action}@.service").read_text()
                self.assertIn(f"controller.py {action} --app %i", control)
            self.assertEqual(json.loads((root / runtime_bundle.MARKER).read_text())["sha256"], digest)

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
