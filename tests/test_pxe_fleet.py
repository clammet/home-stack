import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from home_stack.build import bundle_pxe_fleet, check_pxe_fleet_image
from home_stack.config import load
from home_stack.provision import render
from home_stack.pxe_fleet import (FLEET_ARCHIVE, FLEET_CONTROLLER_IMAGE, FLEET_IMAGE, LOAD_IMAGE,
                                  THERMOSTAT_RELEASE_ASSET, THERMOSTAT_RELEASE_URL, fleet_ports, load_image_script)


EXAMPLE = Path(__file__).resolve().parents[1] / "examples/configuration/pxe-fleet.example.json"


class PXEFleetTests(unittest.TestCase):
    def test_thermostat_generates_an_alpine_ram_pi2_client(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = load(EXAMPLE)
            destination = Path(tmp) / "seed"
            render(config, destination)
            fleet = json.loads((destination / "payload/fleet.yaml").read_text())
            self.assertEqual(fleet["server_ip"], "192.0.2.10")
            (client,) = fleet["clients"]
            self.assertEqual((client["serial"], client["model"], client["os_storage"]),
                             ("1234abcd", "pi2", "ram"))
            self.assertTrue(client["sd_updates"])
            alpine = client["alpine"]
            self.assertEqual(alpine["services"], ["pxe-mqtt-thermostat"])
            self.assertEqual(alpine["bundle"], {"release_url": THERMOSTAT_RELEASE_URL, "asset": THERMOSTAT_RELEASE_ASSET})
            self.assertEqual(alpine["appdata"]["seed"], ["config.toml"])
            self.assertEqual(alpine["appdata"]["sync"], ["settings.json"])
            self.assertEqual((destination / "payload/thermostat.toml").stat().st_mode & 0o777, 0o600)
            self.assertEqual(set(fleet_ports(fleet)), {(69, "udp"), (8099, "tcp"), (8100, "tcp")})

    def test_rejects_configuration_conflicts_before_installation(self):
        for change, error in (
            ('pxe_fleet.config.server_ip="192.0.2.11"', "must match"),
            ('pxe_fleet.config.control_port=2049', "conflicts with NFS"),
            ('pxe_fleet.config.control_port=1883', "Conflicting host port"),
            ('pxe_fleet.thermostat.mqtt_username="unknown"', "enabled Mosquitto"),
            ('pxe_fleet.config.clients=[{"serial":"1234abcd","ip":"192.0.2.22",'
             '"hostname":"other","model":"pi4"}]', "serial suffixes"),
        ):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, error):
                load(EXAMPLE, [change])

    def test_controller_archive_must_be_arm64_and_is_retagged(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "controller.tar"
            source.touch()
            check_pxe_fleet_image(load(EXAMPLE), None)
            config = load(EXAMPLE, ["pxe_fleet.controller_image=null"])
            with self.assertRaisesRegex(ValueError, "needs --pxe-fleet-image"):
                check_pxe_fleet_image(config, None)
            check_pxe_fleet_image(config, source)

            def skopeo(*args):
                if args[1] == "copy":
                    self.assertEqual(args[-2], f"docker-archive:{source.resolve()}")
                    self.assertEqual(args[-1], f"docker-archive:{root / FLEET_ARCHIVE}:{FLEET_IMAGE}")
                    (root / FLEET_ARCHIVE).write_bytes(b"normalized archive")
                else:
                    return json.dumps({"os": "linux", "architecture": architecture})

            with patch("home_stack.build.run", side_effect=skopeo):
                architecture = "amd64"
                with self.assertRaisesRegex(ValueError, "linux/arm64"):
                    bundle_pxe_fleet(source, root)
                architecture = "arm64"
                metadata = bundle_pxe_fleet(source, root)
            self.assertEqual(metadata["reference"], FLEET_IMAGE)
            self.assertEqual(len(metadata["archive_sha256"]), 64)

    def test_controller_fetches_latest_before_trying_a_supplied_archive(self):
        for available in (True, False):
            with self.subTest(available=available), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                source = root / "controller.tar"
                source.touch()
                copy_sources = []

                def skopeo(*args):
                    if args[1] == "copy":
                        copy_sources.append(args[-2])
                        (root / FLEET_ARCHIVE).write_bytes(b"controller contents")
                        if args[-2].startswith("docker://") and not available:
                            raise subprocess.CalledProcessError(1, args)
                        return ""
                    return json.dumps({"os": "linux", "architecture": "arm64"})

                with patch("home_stack.build.run", side_effect=skopeo):
                    metadata = bundle_pxe_fleet(source, root, reference=FLEET_CONTROLLER_IMAGE)
                self.assertEqual(copy_sources[0], "docker://" + FLEET_CONTROLLER_IMAGE)
                self.assertEqual(copy_sources[1:], [] if available else [f"docker-archive:{source.resolve()}"])
                self.assertEqual("upstream_reference" in metadata, available)

    def test_startup_uses_latest_only_after_validating_the_image(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = root / "load-image.sh"
            script.write_text(load_image_script(FLEET_CONTROLLER_IMAGE))
            (root / "fleet.yaml").write_text("test fleet config\n")
            timeout = root / "timeout"
            timeout.write_text('#!/bin/sh\nshift\nexec "$@"\n')
            timeout.chmod(0o700)
            podman = root / "podman"
            podman.write_text("""#!/bin/sh
set -eu
case "$1:$2" in
    pull:--quiet)
        [ "$5" = linux/arm64 ]
        [ "$6" = ghcr.io/clammet/pxe-fleet:latest ]
        touch "$STATE_DIRECTORY/pulled"
        if [ "$CASE" = offline ]; then exit 1; fi
        printf '%s\n' candidate
        ;;
    image:inspect) printf '%s\n' linux/arm64 ;;
    run:--rm)
        test "$(cat)" = 'test fleet config'
        [ "$CASE" = healthy ]
        ;;
    tag:candidate) touch "$STATE_DIRECTORY/promoted" ;;
    image:exists) test -f "$STATE_DIRECTORY/bundled" ;;
    *) exit 1 ;;
esac
""")
            podman.chmod(0o700)
            (root / "bundled").touch()
            env = dict(os.environ, STATE_DIRECTORY=tmp, PATH=tmp + os.pathsep + os.environ["PATH"])
            for case in ("offline", "invalid", "healthy"):
                with self.subTest(case=case):
                    subprocess.run(["sh", script], env={**env, "CASE": case}, check=True, capture_output=True)
                    self.assertTrue((root / "pulled").exists())
                    self.assertEqual((root / "promoted").exists(), case == "healthy")
                    (root / "pulled").unlink()

    def test_bootstrap_archive_survives_failed_import_and_is_consumed_after_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "bootstrap.tar").touch()
            podman = root / "podman"
            podman.write_text('#!/bin/sh\n[ "$1" = load ] || [ -f "$STATE_DIRECTORY/imported" ]\n')
            podman.chmod(0o700)
            env = dict(os.environ, STATE_DIRECTORY=tmp, PATH=tmp + os.pathsep + os.environ["PATH"])
            result = subprocess.run(["sh", "-c", LOAD_IMAGE], env=env)
            self.assertNotEqual(result.returncode, 0)
            self.assertTrue((root / "bootstrap.tar").exists())
            (root / "imported").touch()
            subprocess.run(["sh", "-c", LOAD_IMAGE], env=env, check=True)
            self.assertFalse((root / "bootstrap.tar").exists())
