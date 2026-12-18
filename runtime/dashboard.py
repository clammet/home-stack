"""Home Stack appliance dashboard for a single passkey owner."""
import argparse
from hashlib import sha256
from http.client import HTTPConnection, HTTPException
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import IPv4Address
import json
import logging
import os
from pathlib import Path
import re
import secrets
import socket
import tempfile
from threading import BoundedSemaphore, Lock, Thread
import time

from cryptography.exceptions import UnsupportedAlgorithm
from fido2.server import Fido2Server, reject_cross_origin
from fido2.utils import websafe_encode
from fido2.webauthn import (AttestationConveyancePreference, AttestedCredentialData, AuthenticationResponse,
                           RegistrationResponse, ResidentKeyRequirement, UserVerificationRequirement)

if __package__:
    from .dashboard_config import LOOPBACK, auth_bytes, dashboard_origin, dashboard_tls_context, validate_dashboard_auth
else:
    from dashboard_config import LOOPBACK, auth_bytes, dashboard_origin, dashboard_tls_context, validate_dashboard_auth

CHALLENGE_SECONDS = 120
SESSION_SECONDS = 8 * 60 * 60
MAX_REQUEST = 32 * 1024
MAX_REPLY = 1024 * 1024
ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/dashboard.css": ("dashboard.css", "text/css; charset=utf-8"),
    **{"/" + name: (name, "text/javascript; charset=utf-8")
       for name in ("dashboard.js", "ui.js", "apps.js", "access.js")},
    "/lucide.svg": ("lucide.svg", "image/svg+xml"),
    "/inter.woff2": ("inter.woff2", "font/woff2"),
    "/licenses.txt": ("licenses.txt", "text/plain; charset=utf-8"),
}
FLEET_ROUTES = {
    "/": "text/html",
    "/style.css": "text/css",
    "/app.js": "text/javascript",
    "/art.svg": "image/svg+xml",
    "/api/fleet": "application/json",
}


class RequestError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class FleetConnection(HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=10)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(str(self.path))


def write_auth(path, value):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(value, stream)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temporary, path)
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            temporary.unlink(missing_ok=True)


def expire(entries, maximum):
    now = time.monotonic()
    for token, (deadline, _) in list(entries.items()):
        if deadline <= now:
            del entries[token]
    if len(entries) >= maximum:
        del entries[next(iter(entries))]


class Passkeys:
    def __init__(self, origin, path, seed, *, require_code=False, user_verification="required"):
        self.path = path
        self.origin = dashboard_origin(origin)
        self.rp_id = self.origin.hostname
        self.user_verification = UserVerificationRequirement(user_verification)
        self.cookie = "__Host-home-stack" if self.origin.scheme == "https" else "home-stack"
        self.fido = Fido2Server({"id": self.rp_id, "name": "Home Stack"},
                               attestation=AttestationConveyancePreference.NONE,
                               verify_origin=lambda actual: actual == origin,
                               verify_top_origin=reject_cross_origin, timeout=CHALLENGE_SECONDS * 1000)
        self.lock = Lock()
        self.pending = {}
        self.sessions = {}
        self.enrollment_code = secrets.token_hex(10) if require_code else None
        imported = False
        try:
            self.settings = json.loads(path.read_text())
            validate_dashboard_auth(self.settings, self.rp_id)
        except FileNotFoundError:
            self.settings = seed
            imported = seed is not None
        self.credential = None
        if self.settings is not None:
            validate_dashboard_auth(self.settings, self.rp_id)
            self.credential = AttestedCredentialData(auth_bytes(self.settings["credential"], 19, 8192))
            if imported:
                write_auth(self.path, self.settings)

    def signed_in(self, token):
        with self.lock:
            return token in self.sessions and self.sessions[token][0] > time.monotonic()

    def sign_out(self, token):
        with self.lock:
            self.sessions.pop(token, None)

    def begin(self, code=None):
        with self.lock:
            registering = self.credential is None
            if registering and self.enrollment_code and not (
                    isinstance(code, str) and code.isascii() and secrets.compare_digest(code, self.enrollment_code)):
                raise RequestError(403, "Enter your private enrollment code.")
            user_id = secrets.token_bytes(32) if registering else auth_bytes(self.settings["user_id"], 32, 32)
            if registering:
                options, state = self.fido.register_begin(
                    {"id": user_id, "name": "owner", "displayName": "Home Stack owner"},
                    resident_key_requirement=ResidentKeyRequirement.REQUIRED,
                    user_verification=UserVerificationRequirement.REQUIRED)
            else:
                options, state = self.fido.authenticate_begin(
                    [self.credential], user_verification=self.user_verification)
            expire(self.pending, 64)
            token = secrets.token_urlsafe(32)
            self.pending[token] = (time.monotonic() + CHALLENGE_SECONDS, (registering, state, user_id))
            return {"flow": token, "registering": registering, **dict(options)}

    def complete(self, flow, response):
        if not isinstance(flow, str) or not isinstance(response, dict):
            raise RequestError(400, "Invalid passkey response.")
        with self.lock:
            deadline, ceremony = self.pending.pop(flow, (0, None))
            if deadline <= time.monotonic():
                raise RequestError(400, "This passkey request expired. Try again.")
            registering, state, user_id = ceremony
            if registering != (self.credential is None):
                raise RequestError(409, "The passkey has already been registered. Sign in to continue.")
            try:
                if registering:
                    credential = self.fido.register_complete(state, RegistrationResponse.from_dict(response)).credential_data
                    settings = {"version": 1, "rp_id": self.rp_id, "user_id": websafe_encode(user_id),
                                "credential": websafe_encode(credential)}
                    validate_dashboard_auth(settings, self.rp_id)
                else:
                    assertion = AuthenticationResponse.from_dict(response)
                    if assertion.response.user_handle not in (None, user_id):
                        raise ValueError("Unexpected WebAuthn user handle")
                    self.fido.authenticate_complete(state, [self.credential], assertion)
            except (ValueError, TypeError, KeyError, AttributeError, IndexError, OverflowError, UnsupportedAlgorithm):
                raise RequestError(400, "Passkey verification failed. Try again.") from None
            if registering:
                write_auth(self.path, settings)
                self.settings, self.credential = settings, credential
                self.enrollment_code = None
                return None
            expire(self.sessions, 32)
            token = secrets.token_urlsafe(32)
            self.sessions[token] = (time.monotonic() + SESSION_SECONDS, None)
            return token

    def session_cookie(self, token):
        secure = "; Secure" if self.origin.scheme == "https" else ""
        age = SESSION_SECONDS if token else 0
        return f"{self.cookie}={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age={age}{secure}"


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(10)
        super().setup()

    def log_message(self, *args):
        pass

    def reply(self, status, payload, content_type, headers=(), *, images=False):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self'; "
                         "connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
                         + ("; img-src 'self'; font-src 'self'" if images else ""))
        for key, value in headers:
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(payload)

    def send_json(self, status, value, headers=()):
        self.reply(status, (json.dumps(value, indent=2) + "\n").encode(), "application/json", headers)

    def do_GET(self):
        self.dispatch()

    def do_POST(self):
        self.dispatch()

    def dispatch(self):
        try:
            auth = self.server.auth
            origin = self.server.origin
            if self.headers.get_all("Host") != [origin.netloc]:
                raise RequestError(400, "Open the dashboard at its configured address.")
            if self.command == "POST" and self.headers.get_all("Origin") != [origin.geturl()]:
                raise RequestError(403, "Request origin does not match the dashboard address.")
            cookies = SimpleCookie()
            try:
                cookies.load(self.headers.get("Cookie", ""))
            except CookieError:
                pass
            token = cookies[auth.cookie].value if auth.cookie in cookies else ""
            self.route(auth, token)
        except RequestError as error:
            self.send_json(error.status, {"error": str(error)})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            logging.exception("Dashboard request failed")
            self.send_json(500, {"error": "Dashboard request failed. Check the dashboard service journal."})

    def route(self, auth, token):
        path = self.path
        if path == "/fleet" or path.startswith("/fleet/"):
            if self.server.fleet_socket is None or self.server.setup_only:
                raise RequestError(404, "Page not found.")
            if not auth.signed_in(token):
                if self.command == "GET" and path in ("/fleet", "/fleet/"):
                    self.reply(303, b"", "text/plain", [("Location", "/")])
                    return
                raise RequestError(401, "Sign in with your Home Stack passkey.")
            if self.command == "GET" and path == "/fleet":
                self.reply(308, b"", "text/plain", [("Location", "/fleet/")])
                return
            self.fleet_route(path.removeprefix("/fleet"))
            return
        if self.command == "GET":
            if path in self.server.assets:
                payload, mime = self.server.assets[path]
                self.reply(200, payload, mime, images=True)
                return
            if path == "/api/session":
                self.send_json(200, {"authenticated": not self.server.setup_only and auth.signed_in(token),
                                     "registered": auth.credential is not None, "setup": self.server.setup_only,
                                     "proxy": self.server.proxy,
                                     "fleet_dashboard": self.server.fleet_socket is not None and not self.server.setup_only,
                                     "code_required": auth.enrollment_code is not None and auth.credential is None})
                return
        data = self.read_json() if self.command == "POST" else None
        if self.server.setup_only:
            if path == "/api/enrollment-code" and self.command == "POST":
                self.send_json(200, {"code": auth.enrollment_code if auth.credential is None else None})
                return
            return self.proxy_route(path, data)
        if self.command == "POST":
            if path == "/api/passkey/begin":
                self.send_json(200, auth.begin(data.get("code")))
                return
            if path == "/api/passkey/complete":
                session = auth.complete(data.get("flow"), data.get("credential"))
                if session is None and self.server.enrollment_path:
                    self.server.enrollment_path.unlink(missing_ok=True)
                headers = [("Set-Cookie", auth.session_cookie(session))] if session else []
                self.send_json(200, {"authenticated": session is not None}, headers)
                return
            if path == "/api/logout":
                auth.sign_out(token)
                self.send_json(200, {}, [("Set-Cookie", auth.session_cookie(""))])
                return
        if not auth.signed_in(token):
            raise RequestError(401, "Sign in with your passkey.")
        if self.server.proxy and path.startswith("/api/proxy"):
            self.proxy_route(path, data)
        elif self.command == "GET" and path == "/api/auth-export":
            self.send_json(200, auth.settings, [("Content-Disposition", 'attachment; filename="dashboard-auth.json"')])
        elif self.command == "GET" and path == "/api/status":
            self.operation("status")
        elif path in ("/api/power", "/api/poweroff"):
            if self.command == "GET":
                self.operation("poweroff:status")
            else:
                action = data.get("action", "poweroff" if path == "/api/poweroff" else None)
                if action not in ("poweroff", "restart") or (path == "/api/poweroff" and action != "poweroff"):
                    raise RequestError(400, "Invalid power action.")
                if data.get("confirm") is not True:
                    raise RequestError(400, "Confirm the appliance power action.")
                self.operation("poweroff:restart" if action == "restart" else "poweroff:start")
        elif path == "/api/runtime-update":
            if self.command == "GET":
                self.operation("runtime-update:status")
            elif data.get("action") == "check":
                self.operation("runtime-update:check")
            elif data.get("action") == "install":
                tag = data.get("tag")
                if not isinstance(tag, str) or len(tag) > 40 or not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag):
                    raise RequestError(400, "Invalid Home Stack release version.")
                self.operation("runtime-update:install:" + tag)
            else:
                raise RequestError(400, "Invalid runtime update action.")
        elif self.command == "POST" and path == "/api/app-save":
            self.operation("app-save:" + json.dumps(data, separators=(",", ":")))
        elif self.command == "POST" and path in ("/api/app-update", "/api/app-control", "/api/app-journal"):
            name = data.get("name")
            fleet = name == "pxe-fleet.service"
            if not fleet and (not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,39}", name)):
                raise RequestError(400, "Invalid application name.")
            if path != "/api/app-control":
                self.operation(path.removeprefix("/api/") + ":" + name)
            else:
                action = data.get("action")
                if action not in ("start", "stop", "restart"):
                    raise RequestError(400, "Invalid application action.")
                self.operation(f"app-control:{action}:{name}")
        elif self.command == "POST" and path in ("/api/diagnostic", "/api/action"):
            key = data.get("name")
            if not isinstance(key, str) or not key.isascii() or not key.replace("-", "").isalnum() or len(key) > 32:
                raise RequestError(400, "Invalid operation.")
            self.operation(("action:" if path == "/api/action" else "diagnostic:") + key)
        else:
            raise RequestError(404, "Page not found.")

    def fleet_route(self, path):
        mime = FLEET_ROUTES.get(path)
        headers, body = {}, None
        if mime is None or (self.command == "POST" and path != "/api/fleet"):
            raise RequestError(404, "Page not found.")
        if self.command == "POST":
            body = json.dumps(self.read_json(), ensure_ascii=False).encode()
            headers = {"Content-Type": "application/json", "Origin": "http://localhost", "X-PXE-Dashboard": "1"}
        connection = FleetConnection(self.server.fleet_socket)
        try:
            connection.request(self.command, path, body, headers)
            with connection.getresponse() as response:
                payload = response.read(MAX_REPLY + 1)
                status = response.status
                content_type = response.headers.get_content_type()
            if not (status == 200 or 400 <= status < 500) or len(payload) > MAX_REPLY:
                raise ValueError
            if content_type != (mime if status == 200 else "application/json"):
                raise ValueError
        except (OSError, ValueError, HTTPException):
            raise RequestError(503, "The PXE Fleet dashboard is unavailable. Check the controller service.") from None
        finally:
            connection.close()
        self.reply(status, payload, f"{content_type}; charset=utf-8", images=True)

    def proxy_route(self, path, data):
        if self.command == "GET" and path == "/api/proxy":
            self.operation("proxy:certificate" if self.server.setup_only else "proxy:routes")
        elif self.command == "POST" and path in ("/api/proxy/test", "/api/proxy/request"):
            if data.get("agree") is not True:
                raise RequestError(400, "Confirm the Let's Encrypt subscriber agreement first.")
            self.operation("proxy:" + path.rsplit("/", 1)[1])
        elif self.command == "POST" and path == "/api/proxy/routes" and not self.server.setup_only:
            self.operation("proxy:apply:" + json.dumps(data, separators=(",", ":")))
        else:
            raise RequestError(404, "Page not found.")

    def read_json(self):
        if self.headers.get_content_type() != "application/json":
            raise RequestError(415, "Expected JSON.")
        try:
            if self.headers.get("Transfer-Encoding") or len(self.headers.get_all("Content-Length", [])) != 1:
                raise ValueError
            length = int(self.headers["Content-Length"])
            if not 0 < length <= MAX_REQUEST:
                raise ValueError
            payload = self.rfile.read(length)
            if len(payload) != length:
                raise ValueError
            value = json.loads(payload)
            if not isinstance(value, dict):
                raise ValueError
        except (ValueError, TimeoutError):
            raise RequestError(400, "Invalid JSON request.") from None
        return value

    def operation(self, request):
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.settimeout(45)
                connection.connect(str(self.server.ops_socket))
                connection.sendall(request.encode("ascii") + b"\n")
                with connection.makefile("rb") as stream:
                    payload = stream.readline(MAX_REPLY + 1)
            if len(payload) > MAX_REPLY or not payload.endswith(b"\n"):
                raise ValueError
            result = json.loads(payload)
        except (OSError, ValueError):
            raise RequestError(503, "The dashboard could not reach the appliance diagnostics service.") from None
        self.send_json(result["status"], result["body"])


class DashboardServer(ThreadingHTTPServer):
    def __init__(self, settings, state, ops_socket, assets, *, tls=None, setup_auth=None):
        address = IPv4Address(settings.get("listen_address", LOOPBACK))
        if tls is None and not address.is_loopback:
            raise ValueError("A dashboard LAN listener requires TLS")
        self.tls = tls
        self.proxy = bool(settings.get("proxy"))
        self.setup_only = setup_auth is not None
        self.fleet_socket = (ops_socket.with_name("pxe-fleet-dashboard") / "dashboard.sock"
                             if settings.get("fleet_dashboard") and not self.setup_only else None)
        self.enrollment_path = None
        port = settings["port"]
        if self.setup_only:
            # Access depends on the listening socket, never the source address or forwarded headers.
            address = IPv4Address(LOOPBACK)
            port = settings["proxy"]["setup_port"]
            self.auth = setup_auth
            self.origin = dashboard_origin(f"http://localhost:{port}")
        else:
            auth_path = state / "auth.json"
            if "hosts" in settings.get("proxy", {}) and auth_path.exists():
                hostname = dashboard_origin(settings["origin"]).hostname
                existing = json.loads(auth_path.read_text())
                if isinstance(existing, dict) and existing.get("rp_id") != hostname:
                    auth_path = state / ("auth-" + sha256(hostname.encode()).hexdigest() + ".json")
            private_enrollment = self.fleet_socket is not None and not self.proxy and settings["origin"].startswith("https:")
            self.auth = Passkeys(settings["origin"], auth_path, settings["auth"], require_code=self.proxy or private_enrollment,
                                 user_verification=settings.get("user_verification", "required"))
            self.origin = self.auth.origin
            if private_enrollment:
                self.enrollment_path = state / "fleet-enrollment.json"
                if self.auth.credential is None:
                    write_auth(self.enrollment_path, {"code": self.auth.enrollment_code})
                else:
                    self.enrollment_path.unlink(missing_ok=True)
        self.assets = {route: ((assets / name).read_bytes(), mime) for route, (name, mime) in ASSETS.items()}
        self.ops_socket = ops_socket
        self.slots = BoundedSemaphore(16)
        super().__init__((str(address), port), Handler)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            if self.tls is not None:
                request.settimeout(10)
                try:
                    request = self.tls.wrap_socket(request, server_side=True)
                except OSError:
                    request.close()
                    return
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("settings", type=Path)
    parser.add_argument("state", type=Path)
    parser.add_argument("ops_socket", type=Path)
    args = parser.parse_args()
    settings = json.loads(args.settings.read_text())
    tls = dashboard_tls_context(args.settings.parent) if settings.get("tls") else None
    assets = Path(__file__).with_name("dashboard_ui")
    with DashboardServer(settings, args.state, args.ops_socket, assets, tls=tls) as server:
        if server.proxy:
            with DashboardServer(settings, args.state, args.ops_socket, assets, setup_auth=server.auth) as setup:
                Thread(target=setup.serve_forever, daemon=True).start()
                try:
                    server.serve_forever()
                finally:
                    setup.shutdown()
        else:
            server.serve_forever()


if __name__ == "__main__":
    main()
