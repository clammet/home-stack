import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, call, patch

from runtime import controller, fleet_update


PREVIOUS = "a" * 64
CANDIDATE = "b" * 64
REFERENCE = "example.net/fleet:latest"


class FleetUpdateTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.config = self.root / "config.json"
        self.config.write_text(json.dumps({"hostname": "stack", "apps": [], "notifications": {"webhook_url": None}}))
        self.loader = self.root / "pxe-fleet-load-image.sh"
        self.loader.write_text(f"reference='{REFERENCE}'\n")
        self.fleet_config = self.root / "fleet.yaml"
        self.fleet_config.write_text("clients: []\n")
        self.pending = self.root / "fleet-pending.json"
        for target, paths in (
            (fleet_update, dict(CONFIG=self.config, LOADER=self.loader, FLEET_CONFIG=self.fleet_config,
                                ROOT=self.root, PENDING=self.pending, MAINTENANCE_LOCK=self.root / "lock",
                                ACTIVATION_LOCK=self.root / "activation.lock")),
            (controller, dict(CONFIG=self.config, MAINTENANCE_LOCK=self.root / "lock")),
        ):
            mocks = patch.multiple(target, **paths)
            mocks.start()
            self.addCleanup(mocks.stop)

    def test_start_uses_cached_image_and_recovers_an_interrupted_activation(self):
        controller.atomic_json(self.pending, {"previous": PREVIOUS})
        with patch.object(fleet_update, "command", return_value=0) as command:
            fleet_update.prepare(self.fleet_config)
            self.assertEqual(command.call_args_list, [
                call("podman", "tag", PREVIOUS, fleet_update.IMAGE, timeout=15),
                call("podman", "image", "exists", fleet_update.IMAGE, check=False, timeout=10),
            ])
            self.assertFalse(self.pending.exists())
            command.reset_mock()
            fleet_update.prepare(self.fleet_config)
            command.assert_called_once_with("podman", "image", "exists", fleet_update.IMAGE, check=False, timeout=10)

    def test_network_bootstrap_keeps_dashboard_recovery_for_an_invalid_config(self):
        with patch.object(fleet_update, "command", return_value=1) as command, \
                patch.object(fleet_update, "pull", return_value=CANDIDATE), \
                patch.object(fleet_update.subprocess, "run", return_value=subprocess.CompletedProcess([], os.EX_CONFIG)):
            with self.assertRaisesRegex(RuntimeError, "installed configuration"):
                fleet_update.prepare(self.fleet_config)
            command.assert_called_once_with("podman", "image", "exists", fleet_update.IMAGE, check=False, timeout=10)
            fleet_update.prepare(self.fleet_config, dashboard_recovery=True)
            command.assert_called_with("podman", "tag", CANDIDATE, fleet_update.IMAGE, timeout=15)

    def test_check_without_a_changed_image_records_a_result_without_restarting(self):
        with patch.object(fleet_update, "active", return_value=True), \
                patch.object(fleet_update, "pull", return_value=PREVIOUS) as pull, \
                patch.object(fleet_update, "running_container", return_value=(PREVIOUS, "instance")), \
                patch.object(fleet_update, "command") as command:
            self.assertEqual(fleet_update.check(), 0)
        pull.assert_called_once_with(REFERENCE)
        command.assert_not_called()
        status = controller.Status({}, self.root).state
        self.assertEqual(status["updates"][fleet_update.UNIT]["result"], "up-to-date")
        self.assertGreater(status["updates"][fleet_update.UNIT]["time"], 0)

    def test_changed_image_is_validated_then_restarted_and_rolls_back_if_unhealthy(self):
        for healthy in (True, False):
            with self.subTest(healthy=healthy):
                events = []

                def restart(image):
                    events.append(("restart", image))
                    if image == CANDIDATE:
                        self.assertEqual(json.loads(self.pending.read_text()), {"previous": PREVIOUS})
                        if not healthy:
                            raise RuntimeError("Controller is unhealthy")

                with patch.object(fleet_update, "active", return_value=True), \
                        patch.object(fleet_update, "pull", return_value=CANDIDATE), \
                        patch.object(fleet_update, "running_container", return_value=(PREVIOUS, "instance")), \
                        patch.object(fleet_update, "validate", side_effect=lambda image, _: events.append(("validate", image))), \
                        patch.object(fleet_update, "command", side_effect=lambda *args, **_: events.append(args[1:])), \
                        patch.object(fleet_update, "restart_and_check", side_effect=restart):
                    self.assertEqual(fleet_update.check(), int(not healthy))
                expected = [("validate", CANDIDATE), ("tag", PREVIOUS, fleet_update.PREVIOUS),
                            ("tag", CANDIDATE, fleet_update.IMAGE), ("restart", CANDIDATE)]
                if not healthy:
                    expected += [("tag", PREVIOUS, fleet_update.IMAGE), ("restart", PREVIOUS)]
                self.assertEqual(events, expected)
                self.assertFalse(self.pending.exists())
                status = controller.Status({}, self.root).state
                self.assertEqual(status["updates"][fleet_update.UNIT]["result"], "updated" if healthy else "failed")

    def probe(self, cfg, state, control_status=404):
        # Execute the same Python passed to podman exec without requiring a Fleet installation.
        server = Mock()
        server.validate.return_value = dict(cfg, control_port=8099)
        server.resolve_server_ip.return_value = "192.0.2.10"
        with patch.dict("sys.modules", {"fleet.server": server}), \
                patch.dict(os.environ, PXE_FLEET_DASHBOARD_SOCKET="test.sock"), \
                patch("socket.socket"), patch("http.client.HTTPResponse") as dashboard, \
                patch("http.client.HTTPConnection") as control:
            dashboard.return_value.status = 200
            dashboard.return_value.read.return_value = json.dumps(state)
            control.return_value.getresponse.return_value.status = control_status
            try:
                exec(fleet_update.PROBE, {})
            except SystemExit as result:
                ready = result.code == 0
            else:
                ready = True
            server.validate.assert_called_once_with(server.parse_config.return_value, require_client=False)
            return ready, control.call_args

    def test_readiness_accepts_only_a_healthy_dashboard_waiting_for_its_first_client(self):
        cfg = dict(server_ip=None, clients=[])
        idle = dict(controller_status="paused", clients=[], server=None, startup_error=None,
                    config_errors=[], reload_error=None)
        self.assertEqual(self.probe(cfg, idle), (True, None))
        for change in (dict(startup_error="bind failed"), dict(config_errors=["invalid"]),
                       dict(reload_error="reload failed"), dict(controller_status="starting"),
                       dict(clients=[{}]), dict(server="192.0.2.10")):
            with self.subTest(change=change):
                self.assertFalse(self.probe(cfg, {**idle, **change})[0])
        for change in (dict(clients=[{}]), dict(server_ip="192.0.2.10")):
            with self.subTest(change=change):
                self.assertFalse(self.probe({**cfg, **change}, idle)[0])

    def test_running_controller_requires_control_listener_even_after_last_removal(self):
        state = dict(controller_status="running", server="192.0.2.20", startup_error=None,
                     config_errors=[], reload_error=None)
        for clients, address in (([], "192.0.2.20"), ([{}], "192.0.2.10")):
            cfg = dict(server_ip=None, clients=clients)
            current = dict(state, clients=clients)
            self.assertEqual(self.probe(cfg, current), (True, call(address, 8099, timeout=2)))
            self.assertFalse(self.probe(cfg, current, control_status=503)[0])

    def test_readiness_requires_one_stable_container_instance(self):
        containers = [(CANDIDATE, id_) for id_ in ("trial-1", "trial-1", "trial-2", "trial-2", "trial-2")]
        with patch.object(fleet_update, "running_container", side_effect=containers) as inspect, \
                patch.object(fleet_update, "command", return_value=0), \
                patch.object(fleet_update.time, "sleep"):
            fleet_update.restart_and_check(CANDIDATE)
        self.assertEqual(inspect.call_count, 5)

    def test_global_update_only_queues_fleet_when_opted_in_and_active(self):
        for enabled, active, queue in ((False, True, False), (True, False, False), (True, True, True)):
            with self.subTest(enabled=enabled, active=active):
                self.config.write_text(json.dumps({"fleet_auto_update": enabled}))
                with patch.object(controller.sys, "argv", ["controller.py", "update"]), \
                        patch.object(controller, "operate", return_value=0), \
                        patch.object(fleet_update, "active", return_value=active), \
                        patch.object(controller, "command", return_value=0) as command:
                    with self.assertRaises(SystemExit) as exit_:
                        controller.main()
                    self.assertEqual(exit_.exception.code, 0)
                self.assertEqual(command.called, queue)
