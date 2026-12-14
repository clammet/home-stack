import json
from pathlib import Path
import subprocess
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from home_stack.setup import provision


class NetworkSetupTests(unittest.TestCase):
    def test_provisions_with_the_bulk_uuid_from_the_pi(self):
        bulk_uuid = '9378f495-5133-4df5-9aa9-ef7818a08525'
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'id_ed25519').touch()
            (root / 'config.json').write_text(json.dumps({
                'hostname': 'test-stack',
                'storage': {'nvme_bulk_mib': 512},
                'apps': [{'kind': 'homeassistant', 'name': 'homeassistant'}],
                'dashboard': {'origin': 'http://localhost:8765'},
            }))
            calls = []

            def bundle_dashboard(provisioning, _workspace):
                package = provisioning / 'payload' / 'dashboard' / 'fido2'
                package.mkdir(parents=True)
                (package / '__init__.py').touch()

            def ssh(command, *, stdin, **kwargs):
                calls.append(command)
                self.assertIn('StrictHostKeyChecking=ask', command)
                self.assertEqual(command[command.index('--') + 1], '192.0.2.10')
                if len(calls) == 1:
                    self.assertEqual(command[-1], 'bash -s -- 32768 512')
                    return subprocess.CompletedProcess(command, 0, bulk_uuid + '\n')
                with tarfile.open(fileobj=stdin) as archive:
                    rendered = json.load(archive.extractfile('payload/config.json'))
                    self.assertEqual(rendered['hostname'], 'test-stack')
                    self.assertEqual(rendered['storage']['nvme_uuid'], bulk_uuid)
                    archive.getmember('payload/dashboard/fido2/__init__.py')
                    script = archive.extractfile('script').read().decode()
                    self.assertNotIn('/run/home-stack-bootstrap/archives', script)
                    self.assertNotIn('payload/clean-seed.sh', script)
                return subprocess.CompletedProcess(command, 0)

            args = SimpleNamespace(config_dir=root, state_dir=root, host='192.0.2.10')
            with patch('home_stack.setup.subprocess.run', side_effect=ssh), \
                    patch('home_stack.setup.bundle_dashboard_dependency', side_effect=bundle_dashboard):
                provision(args)
            self.assertEqual(len(calls), 2)
