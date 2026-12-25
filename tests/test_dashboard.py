import base64
from datetime import datetime, timedelta, timezone
import hashlib
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler
from importlib.util import find_spec
import json
from pathlib import Path
import subprocess
from socketserver import UnixStreamServer
import tempfile
from threading import Thread
import time
import unittest
from unittest.mock import patch

from home_stack.config import load
from home_stack.provision import render
from runtime import dashboard_ops
from runtime.dashboard_ops import app_links, dispatch, status_report


class DashboardConfigTests(unittest.TestCase):
    def test_export_is_loaded_into_the_dashboard_settings_only(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            private = root / "secrets"
            private.mkdir()
            auth = {"version": 1, "rp_id": "stack.example.net",
                    "user_id": base64.urlsafe_b64encode(bytes(32)).decode().rstrip("="),
                    "credential": base64.urlsafe_b64encode(bytes(48)).decode()}
            export = private / "dashboard-auth.json"
            export.write_text(json.dumps(auth))
            path = root / "config.json"
            path.write_text(json.dumps({"apps": [{"name": "ha", "kind": "homeassistant"}],
                                        "dashboard": {"origin": "https://stack.example.net",
                                                      "auth": "secrets/dashboard-auth.json"}}))
            config = load(path)
            self.assertEqual(config["dashboard"]["auth"], auth)
            rendered = root / "rendered"
            render(config, rendered)
            payload = rendered / "payload"
            self.assertEqual(json.loads((payload / "dashboard.json").read_text())["auth"], auth)
            self.assertNotIn("dashboard", json.loads((payload / "config.json").read_text()))
            export.write_text("null")
            with self.assertRaises(ValueError):
                load(path)
            auth["rp_id"] = "other.example.net"
            export.write_text(json.dumps(auth))
            with self.assertRaises(ValueError):
                load(path)

    def test_plaintext_lan_origin_and_host_port_collisions_are_rejected(self):
        apps = 'apps=[{"name":"ha","kind":"homeassistant"}]'
        with self.assertRaisesRegex(ValueError, "dashboard.origin"):
            load(overrides=[apps, 'dashboard={"origin":"http://stack.example.net:8765"}'])
        with self.assertRaisesRegex(ValueError, "Conflicting host port"):
            load(overrides=[apps, 'dashboard={"origin":"http://localhost:8123"}'])
        with self.assertRaisesRegex(ValueError, "LAN listener requires dashboard.tls"):
            load(overrides=[apps, 'dashboard={"origin":"https://stack.home.arpa","listen_address":"0.0.0.0"}'])
        config = load(overrides=[apps, 'dashboard={"origin":"http://localhost:8876"}'])
        self.assertEqual(config["dashboard"]["port"], 8876)
        self.assertEqual(config["dashboard"]["listen_address"], "127.0.0.1")

    @unittest.skipUnless(find_spec("cryptography"), "requires cryptography to generate a test certificate")
    def test_lan_tls_uses_the_appliance_address_and_keeps_the_key_out_of_runtime_config(self):
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import NameOID

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            private = root / "secrets"
            private.mkdir()
            key = ec.generate_private_key(ec.SECP256R1())
            subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "stack.home.arpa")])
            now = datetime.now(timezone.utc)
            cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject)
                    .public_key(key.public_key()).serial_number(x509.random_serial_number())
                    .not_valid_before(now - timedelta(hours=1)).not_valid_after(now + timedelta(days=1))
                    .sign(key, hashes.SHA256()))
            (private / "chain.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
            (private / "key.pem").write_bytes(key.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
            settings = {"apps": [{"name": "ha", "kind": "homeassistant"}],
                        "network": {"address": "192.168.5.8/24", "gateway": "192.168.5.1"},
                        "dashboard": {"origin": "https://stack.home.arpa:8765", "tls": {
                            "certificate": {"secret_file": "secrets/chain.pem"},
                            "key": {"secret_file": "secrets/key.pem"}}}}
            path = root / "config.json"
            path.write_text(json.dumps(settings))
            rendered = root / "rendered"
            render(load(path), rendered)
            payload = rendered / "payload"
            runtime = json.loads((payload / "dashboard.json").read_text())
            self.assertEqual((runtime["listen_address"], runtime["port"], runtime["tls"]),
                             ("192.168.5.8", 8765, True))
            self.assertEqual((payload / "tls-key.pem").stat().st_mode & 0o777, 0o600)
            self.assertNotIn("PRIVATE KEY", (payload / "dashboard.json").read_text())
            self.assertIn("firewall-offline-cmd --add-port=8765/tcp", (rendered / "script").read_text())
            settings.pop("network")
            path.write_text(json.dumps(settings))
            self.assertEqual(load(path)["dashboard"]["listen_address"], "0.0.0.0")


class DashboardOperationTests(unittest.TestCase):
    def test_app_links_follow_active_web_apps_and_their_canonical_addresses(self):
        config = load(overrides=['network.address="192.0.2.20/24"', 'network.gateway="192.0.2.1"',
                                 'storage.nvme_bulk_mib=512', "apps=" + json.dumps([
            {"name": "dns", "kind": "pihole", "settings": {"admin_password": "test-password", "web_port": 8081}},
            {"name": "ha", "kind": "homeassistant"},
            {"name": "files", "kind": "opencloud"},
            {"name": "network", "kind": "openwisp", "settings": {"domain": "wisp.example.net"}},
            {"name": "downloads", "kind": "transmission", "bulk_pool": "nvme"},
            {"name": "photos", "kind": "immich"},
            {"name": "broker", "kind": "mosquitto", "settings": {"users": [
                {"username": "test", "password": "test-only"}]}},
        ])])
        generation = "gen-" + "1" * 32
        ready = {"healthy": True, "active": {"data": generation}}
        report = {"apps": dict.fromkeys(("dns", "ha", "files", "network", "downloads", "broker"), ready)}
        report["apps"]["photos"] = {"healthy": False, "active": None}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            data = root / "files" / generation
            data.mkdir(parents=True)
            (data / "server.env").write_text("OC_URL=https://files.example.net:9200\nIDM_ADMIN_PASSWORD=test-only\n")
            with patch("runtime.dashboard_ops.ROOT", root):
                self.assertEqual(app_links(config, report), {
                    "dns": "http://192.0.2.20:8081/admin/",
                    "ha": "http://192.0.2.20:8123/",
                    "files": "https://files.example.net:9200/",
                    "network": "https://wisp.example.net:8443/admin/",
                    "downloads": "http://192.0.2.20:9091/transmission/web/",
                })

    def test_controller_fault_exit_can_still_provide_status(self):
        report = {"faults": {"pihole:runtime": "Probe failed"}, "apps": {}, "storage": {}}
        result = subprocess.CompletedProcess(["controller", "status"], 1, stdout=json.dumps(report))
        self.assertEqual(status_report(result), (report, None))

    def test_status_timeout_keeps_completed_readings(self):
        snapshot = {"apps": {"fast": {"healthy": None}, "slow": {"healthy": None}}, "storage": {}, "mounted": {}}
        output = "\n".join((json.dumps(snapshot), json.dumps(["apps", "fast", {"healthy": True}]),
                            json.dumps(["mounted", "usb", True]), '["apps","slow",'))
        timeout = subprocess.TimeoutExpired("controller", 15, output=output.encode())
        with patch.object(dashboard_ops, "run", side_effect=timeout):
            report, _ = dashboard_ops.controller_readings()
        self.assertTrue(report["apps"]["fast"]["healthy"])
        self.assertIsNone(report["apps"]["slow"]["healthy"])
        self.assertTrue(report["mounted"]["usb"])

    def test_power_actions_share_one_job_and_cannot_overlap_updates(self):
        unit = dashboard_ops.POWEROFF_UNIT
        idle = {"LoadState": "loaded", "ActiveState": "inactive", "Job": "0"}
        with tempfile.TemporaryDirectory() as tmp, patch.object(dashboard_ops, "POWEROFF_STATE", Path(tmp) / "shutdown.json"), \
                patch.object(dashboard_ops, "units_status", return_value={unit: idle}) as states, \
                patch.object(dashboard_ops, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
            states.return_value[dashboard_ops.runtime_update.UNIT] = {**idle, "ActiveState": "activating"}
            self.assertEqual(dispatch("poweroff:start", {}, False)[0], 409)
            self.assertEqual(dispatch("poweroff:restart", {}, False)[0], 409)
            self.assertEqual(dispatch("poweroff:halt", {}, False)[0], 404)
            run.assert_not_called()
            del states.return_value[dashboard_ops.runtime_update.UNIT]
            self.assertEqual(dispatch("poweroff:restart", {}, False)[0], 202)
            self.assertEqual(dispatch("poweroff:start", {}, False)[0], 409)
            run.assert_called_once_with("systemctl", "--no-ask-password", "--no-block", "start", "--", unit)
            states.return_value[unit] = {**idle, "ActiveState": "activating"}
            self.assertEqual(dispatch("poweroff:restart", {}, False)[0], 409)
            status = dispatch("poweroff:status", {}, False)[1]
            self.assertEqual((status["phase"], status["action"]), ("queued", "restart"))
            dashboard_ops.atomic_json(dashboard_ops.POWEROFF_STATE, {"phase": "restarting", "action": "restart", "apps": {}})
            states.return_value[unit] = idle
            self.assertEqual(dispatch("poweroff:start", {}, False)[0], 409)
            states.return_value[unit] = {**idle, "ActiveState": "failed"}
            self.assertEqual(dispatch("poweroff:status", {}, False)[1]["phase"], "failed")
            self.assertEqual(dispatch("poweroff:start", {}, False)[1]["action"], "poweroff")

    @patch("runtime.dashboard_ops.run")
    def test_actions_only_queue_the_configured_systemd_services(self, run):
        run.return_value = subprocess.CompletedProcess([], 0)
        config = {"storage": {}, "apps": []}
        self.assertEqual(dispatch("action:sshd.service", config, False)[0], 404)
        self.assertEqual(dispatch("action:update --now", config, False)[0], 404)
        self.assertEqual(dispatch("action:usb-scrub", config, False)[0], 404)
        self.assertEqual(dispatch("action:usb-eject", config, False)[0], 404)
        run.assert_not_called()
        self.assertEqual(dispatch("action:update", config, False)[0], 202)
        run.assert_called_once_with("systemctl", "--no-ask-password", "--no-block", "start", "--",
                                    "home-stack-update.service")

    @patch("runtime.dashboard_ops.units_status")
    @patch("runtime.dashboard_ops.run")
    def test_usb_eject_queues_only_when_scrub_is_idle(self, run, states):
        config = {"storage": {"usb_uuid": "mirror"}, "apps": []}
        states.return_value = {"home-stack-usb-scrub.service": {"ActiveState": "activating"}}
        self.assertEqual(dispatch("action:usb-eject", config, False)[0], 409)
        run.assert_not_called()
        states.return_value = {}
        run.return_value = subprocess.CompletedProcess([], 0)
        self.assertEqual(dispatch("action:usb-eject", config, False)[0], 202)
        run.assert_called_once_with("systemctl", "--no-ask-password", "--no-block", "start", "--",
                                    "home-stack-usb-eject.service")

    @patch("runtime.dashboard_ops.run")
    def test_job_diagnostics_read_only_the_configured_units(self, run):
        config = {"storage": {}, "apps": []}
        for operation in ("diagnostic:job-sshd", "diagnostic:job-usb-scrub", "diagnostic:job-update --all"):
            self.assertEqual(dispatch(operation, config, False)[0], 404)
        run.assert_not_called()
        run.return_value = subprocess.CompletedProcess([], 0, stdout="-- No entries --\n", stderr="")
        code, response = dispatch("diagnostic:job-update", config, False)
        self.assertEqual(code, 200)
        run.assert_called_once_with("journalctl", "--boot", "--no-pager", "--lines=100", "--output=short-iso",
                                    "--unit=home-stack-update.service")
        self.assertEqual(response["readings"][0]["code"], 0)

    @patch("runtime.dashboard_ops.units_status", return_value={})
    @patch("runtime.dashboard_ops.run")
    def test_manual_updates_only_queue_enabled_apps_by_exact_name(self, run, units):
        run.return_value = subprocess.CompletedProcess([], 0)
        name = "media-" + "a" * 34
        config = {"storage": {}, "apps": [{"name": name, "enabled": True, "auto_update": False},
                                          {"name": "disabled", "enabled": False}]}
        for rejected in ("unknown", "disabled", name + ".service", name + "\nreconcile"):
            self.assertEqual(dispatch("app-update:" + rejected, config, False)[0], 404)
        run.assert_not_called()
        unit = f"home-stack-update@{name}.service"
        self.assertEqual(dispatch("app-update:" + name, config, False), (202, {"unit": unit}))
        run.assert_called_once_with("systemctl", "--no-ask-password", "--no-block", "start", "--", unit)

    @patch("runtime.dashboard_ops.units_status", return_value={})
    @patch("runtime.dashboard_ops.run")
    def test_service_controls_queue_only_enabled_apps_and_target_fleet_directly(self, run, units):
        run.return_value = subprocess.CompletedProcess([], 0)
        config = {"storage": {}, "apps": [{"name": "pxe-fleet", "enabled": True},
                                          {"name": "disabled", "enabled": False}]}
        for request in ("start:disabled", "enable:pxe-fleet", "restart:sshd.service", "restart:pxe-fleet.service"):
            self.assertEqual(dispatch("app-control:" + request, config, False)[0], 404)
        run.assert_not_called()
        for action in ("start", "stop", "restart"):
            for name, verb, unit in (("pxe-fleet", "start", f"home-stack-app-{action}@pxe-fleet.service"),
                                     ("pxe-fleet.service", action, "pxe-fleet.service")):
                self.assertEqual(dispatch(f"app-control:{action}:{name}", config, True), (202, {"unit": unit}))
                run.assert_called_with("systemctl", "--no-ask-password", "--no-block", verb, "--", unit)
        run.reset_mock()
        units.return_value = {"home-stack-app-stop@pxe-fleet.service": {"Job": "12", "ActiveState": "inactive"}}
        self.assertEqual(dispatch("app-control:start:pxe-fleet", config, True)[0], 409)
        run.assert_not_called()


@unittest.skipUnless(find_spec("fido2"), "requires the dashboard's FIDO2 dependency")
class DashboardPasskeyTests(unittest.TestCase):
    def test_power_actions_require_an_owner_session_same_origin_and_confirmation(self):
        from runtime.dashboard import DashboardServer, Handler

        origin = "http://localhost:8765"
        settings = {"origin": origin, "port": 0, "auth": None}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            assets = Path(__file__).resolve().parents[1] / "runtime/dashboard_ui"
            with DashboardServer(settings, root, root / "ops.sock", assets) as dashboard, \
                    patch.object(Handler, "operation", autospec=True) as operation:
                operation.side_effect = lambda handler, _: handler.send_json(202, {})
                thread = Thread(target=dashboard.serve_forever)
                thread.start()
                connection = HTTPConnection("127.0.0.1", dashboard.server_port, timeout=3)
                try:
                    dashboard.auth.sessions["owner"] = (time.monotonic() + 60, None)

                    def request(body, *, path="/api/power", authorized=True, request_origin=origin):
                        headers = {"Host": "localhost:8765", "Origin": request_origin, "Content-Type": "application/json"}
                        if authorized:
                            headers["Cookie"] = f"{dashboard.auth.cookie}=owner"
                        connection.request("POST", path, json.dumps(body), headers)
                        response = connection.getresponse()
                        response.read()
                        return response.status

                    self.assertEqual(request({"confirm": True}), 400)
                    self.assertEqual(request({"confirm": True, "action": "halt"}), 400)
                    self.assertEqual(request({"confirm": True, "action": "restart"}, path="/api/poweroff"), 400)
                    operation.assert_not_called()
                    for action, expected in (("poweroff", "poweroff:start"), ("restart", "poweroff:restart")):
                        operation.reset_mock()
                        body = {"action": action, "confirm": True}
                        self.assertEqual(request(body, authorized=False), 401)
                        self.assertEqual(request(body, request_origin="https://elsewhere.example"), 403)
                        self.assertEqual(request({**body, "confirm": 1}), 400)
                        operation.assert_not_called()
                        self.assertEqual(request(body), 202)
                        self.assertEqual(operation.call_args.args[1], expected)
                    self.assertEqual(request({"confirm": True}, path="/api/poweroff"), 202)
                    self.assertEqual(operation.call_args.args[1], "poweroff:start")
                finally:
                    connection.close()
                    dashboard.shutdown()
                    thread.join()

    def test_fleet_http_requires_active_owner_session_and_same_origin_edits(self):
        from runtime.dashboard import DashboardServer

        forwarded = []

        class FleetBackend(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self.respond()

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.respond()

            def respond(self):
                forwarded.append((self.command, self.path, self.headers.get("Cookie"), self.headers.get("Origin")))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"clients":[]}')

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            socket_dir = root / "pxe-fleet-dashboard"
            socket_dir.mkdir()
            origin = "http://localhost:8765"
            settings = {"origin": origin, "port": 0, "auth": None, "fleet_dashboard": True}
            with UnixStreamServer(str(socket_dir / "dashboard.sock"), FleetBackend) as fleet:
                assets = Path(__file__).resolve().parents[1] / "runtime/dashboard_ui"
                with DashboardServer(settings, root, root / "ops.sock", assets) as dashboard:
                    threads = [Thread(target=server.serve_forever) for server in (fleet, dashboard)]
                    for thread in threads:
                        thread.start()
                    try:
                        connection = HTTPConnection("127.0.0.1", dashboard.server_port, timeout=3)
                        self.addCleanup(connection.close)

                        def call(method, path, *, cookie=None, request_origin=origin):
                            headers = {"Host": "localhost:8765", "Origin": request_origin}
                            if cookie:
                                headers["Cookie"] = f"{dashboard.auth.cookie}={cookie}"
                            if method == "POST":
                                headers["Content-Type"] = "application/json"
                            connection.request(method, path, b"{}" if method == "POST" else None, headers)
                            response = connection.getresponse()
                            return response.status, response.read()

                        self.assertEqual(call("GET", "/fleet/")[0], 303)
                        self.assertEqual(call("GET", "/fleet/app.js")[0], 401)
                        self.assertEqual(call("GET", "/fleet/api/fleet")[0], 401)
                        self.assertEqual(call("POST", "/fleet/api/fleet")[0], 401)
                        self.assertEqual(forwarded, [])

                        dashboard.auth.sessions["owner"] = (time.monotonic() + 60, None)
                        self.assertEqual(call("GET", "/fleet/api/fleet", cookie="owner"),
                                         (200, b'{"clients":[]}'))
                        self.assertEqual(call("POST", "/fleet/api/fleet", cookie="owner",
                                              request_origin="https://other.example.net")[0], 403)
                        self.assertEqual(call("POST", "/fleet/api/fleet", cookie="owner")[0], 200)
                        self.assertEqual(call("GET", "/fleet//api/fleet", cookie="owner")[0], 404)
                        self.assertEqual(forwarded, [("GET", "/api/fleet", None, None),
                                                     ("POST", "/api/fleet", None, "http://localhost")])
                        self.assertEqual(call("POST", "/api/logout", cookie="owner")[0], 200)
                        self.assertEqual(call("GET", "/fleet/api/fleet", cookie="owner")[0], 401)
                    finally:
                        dashboard.shutdown()
                        fleet.shutdown()
                        for thread in threads:
                            thread.join()

    def test_first_https_enrollment_with_fleet_requires_a_private_code(self):
        from runtime.dashboard import DashboardServer, RequestError

        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            settings = {"origin": "https://stack.example.net", "port": 0, "auth": None, "fleet_dashboard": True}
            assets = Path(__file__).resolve().parents[1] / "runtime/dashboard_ui"
            with DashboardServer(settings, state, state / "ops.sock", assets) as server:
                with self.assertRaises(RequestError):
                    server.auth.begin()
                code_file = state / "fleet-enrollment.json"
                self.assertEqual(code_file.stat().st_mode & 0o777, 0o600)
                self.assertTrue(server.auth.begin(json.loads(code_file.read_text())["code"])["registering"])

    def test_signed_assertion_works_after_import_and_cannot_be_replayed(self):
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        from fido2.cose import ES256
        from fido2.utils import websafe_encode
        from fido2.webauthn import AttestationObject, AttestedCredentialData, AuthenticatorData, CollectedClientData

        from runtime.dashboard import Passkeys, RequestError

        origin = "https://stack.example.net"
        rp_hash = hashlib.sha256(b"stack.example.net").digest()
        private_key = ec.generate_private_key(ec.SECP256R1())
        credential_id = b"synthetic-test-credential"
        public_key = ES256.from_cryptography_key(private_key.public_key())
        attested = AttestedCredentialData.create(bytes(16), credential_id, public_key)
        flags = AuthenticatorData.FLAG.UP | AuthenticatorData.FLAG.UV
        registration_data = AuthenticatorData.create(rp_hash, flags | AuthenticatorData.FLAG.AT, 0, attested)
        attestation = AttestationObject.create("none", registration_data, {})
        descriptor = {"rawId": websafe_encode(credential_id), "type": "public-key"}

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            original = Passkeys(origin, root / "auth.json", None)
            registration = original.begin()
            client_data = CollectedClientData.create("webauthn.create", registration["publicKey"]["challenge"], origin)
            self.assertIsNone(original.complete(registration["flow"], {
                **descriptor, "response": {"clientDataJSON": websafe_encode(client_data),
                                           "attestationObject": websafe_encode(attestation)}}))
            export = json.loads((root / "auth.json").read_text())
            restored = Passkeys(origin, root / "restored.json", export)
            self.assertEqual(json.loads((root / "restored.json").read_text()), export)

            def assertion(options, assertion_origin, assertion_flags=flags):
                client = CollectedClientData.create("webauthn.get", options["publicKey"]["challenge"], assertion_origin)
                auth_data = AuthenticatorData.create(rp_hash, assertion_flags, 1)
                signature = private_key.sign(auth_data + client.hash, ec.ECDSA(hashes.SHA256()))
                return {**descriptor, "response": {
                    "clientDataJSON": websafe_encode(client), "authenticatorData": websafe_encode(auth_data),
                    "signature": websafe_encode(signature), "userHandle": export["user_id"]}}

            options = restored.begin()
            with self.assertRaises(RequestError):
                restored.complete(options["flow"], assertion(options, "https://other.example.net"))
            options = restored.begin()
            with self.assertRaises(RequestError):
                restored.complete(options["flow"], assertion(options, origin, AuthenticatorData.FLAG.UP))
            options = restored.begin()
            response = assertion(options, origin)
            token = restored.complete(options["flow"], response)
            self.assertTrue(restored.signed_in(token))
            with self.assertRaises(RequestError):
                restored.complete(options["flow"], response)
            restored.sign_out(token)
            self.assertFalse(restored.signed_in(token))

            preferred = Passkeys(origin, root / "preferred.json", export, user_verification="preferred")
            options = preferred.begin()
            self.assertEqual(options["publicKey"]["userVerification"], "preferred")
            with self.assertRaises(RequestError):
                preferred.complete(options["flow"], assertion(options, origin, 0))
            options = preferred.begin()
            token = preferred.complete(options["flow"], assertion(options, origin, AuthenticatorData.FLAG.UP))
            self.assertTrue(preferred.signed_in(token))

            enrolling = Passkeys(origin, root / "enrolling.json", None, user_verification="preferred")
            options = enrolling.begin()
            self.assertEqual(options["publicKey"]["authenticatorSelection"]["userVerification"], "required")
