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
                                  THERMOSTAT_RELEASE_ASSET, THERMOSTAT_RELEASE_URL, fleet_ports)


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
            self.assertEqual(client["boot_options"], [
                "dtparam=i2c_arm=on,i2c_arm_baudrate=100000",
                "dtoverlay=i2c-sensor,sht4x",
            ])
            alpine = client["alpine"]
            self.assertEqual(alpine["services"], ["pxe-mqtt-thermostat"])
            self.assertEqual(alpine["bundle"], {"release_url": THERMOSTAT_RELEASE_URL, "asset": THERMOSTAT_RELEASE_ASSET})
            self.assertEqual(alpine["appdata"]["seed"], ["config.toml"])
            self.assertEqual(alpine["appdata"]["sync"], ["settings.json"])
            self.assertEqual((destination / "payload/thermostat.toml").stat().st_mode & 0o777, 0o600)
            self.assertEqual(set(fleet_ports(fleet)), {(69, "udp"), (8099, "tcp"), (8100, "tcp")})

    def test_dhcp_fleet_can_render_before_the_thermostat_is_configured(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = load(EXAMPLE, [
                'dashboard={"origin":"http://localhost:8765"}',
                'network.address=null', 'network.gateway=null', 'pxe_fleet.config.server_ip=null',
                'pxe_fleet.thermostat.serial=null', 'pxe_fleet.thermostat.ip=null',
            ])
            destination = Path(tmp) / "seed"
            render(config, destination, bundled=False)
            payload = destination / "payload"
            fleet = json.loads((payload / "fleet.yaml").read_text())
            self.assertIsNone(fleet["server_ip"])
            client, = fleet["clients"]
            self.assertEqual((client["serial"], client["ip"]), (None, None))
            self.assertFalse((payload / "thermostat.toml").exists())
            self.assertIn("PXE_FLEET_DASHBOARD_SOCKET", (payload / "pxe-fleet.container").read_text())

    def test_dhcp_thermostat_seed_uses_the_controller_address_resolver(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = load(EXAMPLE, ['network.address=null', 'network.gateway=null', 'pxe_fleet.config.server_ip=null'])
            destination = root / "seed"
            render(config, destination, bundled=False)
            payload = destination / "payload"
            (payload / "thermostat.toml").rename(payload / "pxe-fleet-thermostat.toml")
            script = payload / "pxe-fleet-load-image.sh"
            state = root / "state"
            state.mkdir()
            commands = {
                "python3": '#!/bin/sh\n[ "$1" = -B ] && [ "$3" = prepare ] && [ -f "$4" ]\n',
                "timeout": '#!/bin/sh\nshift\nexec "$@"\n',
                "mv": '#!/bin/sh\nset -eu\n[ "$1" = -T ]\nshift\nexec /bin/mv "$@"\n',
                "podman": """#!/bin/sh
set -eu
case "$1:$2" in
    run:--rm)
        cat > /dev/null
        case "$3" in
            --network=host) [ "$9" = fleet.server ] && [ "${12}" = --resolve-server-ip ] &&
                            printf '%s\\n' "$TEST_FLEET_IP" ;;
            *) exit 1 ;;
        esac
        ;;
    *) exit 1 ;;
esac
""",
            }
            for name, program in commands.items():
                tool = root / name
                tool.write_text(program)
                tool.chmod(0o700)
            env = dict(os.environ, STATE_DIRECTORY=str(state), PATH=tmp + os.pathsep + os.environ["PATH"])
            seed = state / "private/1234abcd/pxe-mqtt-thermostat/config.toml"
            for ip in ("192.0.2.10", "192.0.2.11"):
                subprocess.run(["sh", script, payload / "fleet.yaml"], env={**env, "TEST_FLEET_IP": ip},
                               check=True, capture_output=True)
                host = next(line for line in seed.read_text().splitlines() if line.startswith("host = "))
                self.assertEqual(json.loads(host.removeprefix("host = ")), "192.0.2.10")
                self.assertEqual(seed.stat().st_mode & 0o777, 0o600)

            seed.unlink()
            subprocess.run(["sh", script, payload / "fleet.yaml"], env=env, check=True, capture_output=True)
            self.assertFalse(seed.exists())

    def test_rejects_configuration_conflicts_before_installation(self):
        for change, error in (
            ('pxe_fleet.config.server_ip="192.0.2.11"', "must match"),
            ('pxe_fleet.config.control_port=2049', "conflicts with NFS"),
            ('pxe_fleet.config.control_port=1883', "Conflicting host port"),
            ('pxe_fleet.dashboard=true', "needs the Home Stack dashboard"),
            ('pxe_fleet.dashboard="lan"', "must be true or false"),
            ('pxe_fleet.auto_update="daily"', "must be a boolean"),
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

    def test_fleet_dashboard_uses_private_socket_only_with_home_stack_dashboard(self):
        for dashboard_enabled, fleet_enabled in ((False, False), (True, False), (True, True)):
            with self.subTest(dashboard=dashboard_enabled, fleet=fleet_enabled), tempfile.TemporaryDirectory() as tmp:
                destination = Path(tmp) / "seed"
                overrides = ['dashboard={"origin":"http://localhost:8765"}'] if dashboard_enabled else []
                if dashboard_enabled and not fleet_enabled:
                    overrides.append("pxe_fleet.dashboard=false")
                render(load(EXAMPLE, overrides), destination)
                payload = destination / "payload"
                unit = (payload / "pxe-fleet.container").read_text()
                self.assertIn("Environment=PXE_FLEET_DASHBOARD_BIND=off", unit)
                self.assertNotIn("Environment=PXE_FLEET_DASHBOARD_PORT", unit)
                self.assertEqual("Environment=PXE_FLEET_DASHBOARD_SOCKET=" in unit, fleet_enabled)
                self.assertEqual("RuntimeDirectoryMode=2750\nGroup=home-stack-dashboard" in unit, fleet_enabled)
                mount_mode = "rw" if fleet_enabled else "ro"
                self.assertIn(f"Volume=%E/pxe-fleet:/config:{mount_mode}", unit)
                if dashboard_enabled:
                    self.assertEqual(json.loads((payload / "dashboard.json").read_text())["fleet_dashboard"],
                                     fleet_enabled)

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
