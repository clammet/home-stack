from contextlib import contextmanager
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.util import find_spec
import json
import os
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch

from home_stack.config import load
from home_stack.provision import render
from runtime import proxy
from runtime.dashboard_ops import dispatch


DASHBOARD = {"origin": "https://stack.example.net:9443",
             "proxy": {"email": "owner@example.net", "public_host": "apps.example.net"}}
APP = {"name": "media", "kind": "container", "image": "example.net/app:latest",
       "ports": ["1234:80/tcp"], "health": {"kind": "http", "url": "http://127.0.0.1:1234/health"}}
ROUTE = {"target": "media", "prefix": "/media", "strip": True, "enabled": True}


def config(dashboard=DASHBOARD, apps=(APP,)):
    return load(overrides=["apps=" + json.dumps(apps), "dashboard=" + json.dumps(dashboard)])


class ProxyConfigurationTests(unittest.TestCase):
    @patch.object(proxy, "run")
    def test_selinux_only_assigns_missing_http_ports(self, run):
        run.return_value.stdout = ("http_port_t  tcp  80, 443, 8443\n"
                                   "http_cache_port_t  tcp  8079-8081, 8123\n"
                                   "http_port_t  udp  9443\n")
        proxy.configure_ports(config()["dashboard"])
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args.args, ("semanage", "port", "-a", "-t", "http_port_t", "-p", "tcp", "9443"))

    def test_listener_isolation_and_port_conflicts(self):
        for origin in ("http://localhost:9443", "https://stack.example.net", "https://apps.example.net:9443",
                       "https://example.net:9443", "https://stack.example.net:8765", "https://stack.home.arpa:9443"):
            with self.subTest(origin=origin), self.assertRaises(ValueError):
                config(dict(DASHBOARD, origin=origin))
        for invalid in ({"public_host": "other.example.net;return 200"}, {"public_host": "apps.example.net:443"},
                        {"http_port": 1234}, {"setup_port": 8765}, {"setup_port": 9443}, {"http_port": 443},
                        {"setup_port": True}, {"email": ""}, {"target": "http://localhost"}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                config(dict(DASHBOARD, proxy={**DASHBOARD["proxy"], **invalid}))
        for port in (443, 8766, 8080, 9443):
            with self.subTest(port=port), self.assertRaises(ValueError):
                config(apps=[dict(APP, ports=[f"{port}:80/tcp"])])
            with self.assertRaises(ValueError):
                config(apps=[dict(APP, network="host", ports=[], health={"kind": "http",
                                                                        "url": f"http://127.0.0.1:{port}/"})])

    def test_proxy_is_optional_and_firewall_keeps_both_http_backends_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for enabled in (False, True):
                target = root / str(enabled)
                render(config(DASHBOARD if enabled else {"origin": "http://localhost:8765"}), target)
                payload = target / "payload"
                self.assertEqual((payload / "proxy.py").exists(), enabled)
                self.assertEqual((payload / "units/home-stack-certificate@renew.timer").exists(), enabled)
                script = (target / "script").read_text()
                opened = {line.split("--add-port=")[1] for line in script.splitlines() if "--add-port=" in line}
                self.assertEqual(opened, {"1234/tcp"} | ({"8080/tcp", "443/tcp", "9443/tcp"} if enabled else set()))
                self.assertNotIn("dashboard", json.loads((payload / "config.json").read_text()))

    def test_only_declared_web_endpoints_are_routable(self):
        apps = [APP, {"kind": "homeassistant", "name": "ha"},
                {"name": "files", "kind": "opencloud", "settings": {"web_port": 9234}},
                dict(APP, name="disabled", enabled=False), dict(APP, name="wrong", ports=["2345:80/tcp"]),
                dict(APP, name="tcp", ports=["3456:80/tcp"], health={"kind": "tcp", "port": 3456})]
        targets = proxy.web_targets(config(apps=apps)["apps"])
        self.assertEqual(targets, {"media": "http://127.0.0.1:1234", "ha": "http://127.0.0.1:8123",
                                   "files": "https://127.0.0.1:9234"})
        for change in ({"target": "http://127.0.0.1:8766"}, {"target": "disabled"}, {"enabled": 1}, {"strip": []},
                       {"prefix": "///"}, {"prefix": "/a/../b"}, {"prefix": "/x%2fy"}, {"prefix": "/x;return"},
                       {"prefix": "/$host"}, {"prefix": "/x\ny"}, {"prefix": "/.well-known/acme-challenge"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                proxy.validate_routes([{**ROUTE, **change}], targets)
        for prefix in ("/", "/media", "/media/a"):
            with self.assertRaises(ValueError):
                proxy.validate_routes([ROUTE, dict(ROUTE, prefix=prefix, enabled=False)], targets)
        proxy.validate_routes([ROUTE, dict(ROUTE, prefix="/media2")], targets)


class ProxyOperationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        state = patch.object(proxy, "STATE", self.root)
        state.start()
        self.addCleanup(state.stop)
        self.cert = self.root / proxy.CERTIFICATE
        self.cert.parent.mkdir(parents=True)
        path = self.root / "config.json"
        path.write_text(json.dumps(config()))
        config_path = patch.object(proxy, "CONFIG", path)
        config_path.start()
        self.addCleanup(config_path.stop)
        self.settings = config()["dashboard"]
        self.targets = proxy.web_targets(config()["apps"])
        live = patch.object(proxy, "live_generation", return_value="boot")
        self.live = live.start()
        self.addCleanup(live.stop)

    @patch.object(proxy.time, "sleep")
    def test_reload_waits_for_old_workers_to_stop_serving(self, sleep):
        self.live.side_effect = ["new", "new", "old", "new", "new", "old"] + ["new"] * 5
        proxy.await_generation(8080, "new")
        self.assertEqual(self.live.call_count, 11)

    @patch.object(proxy, "await_generation")
    @patch.object(proxy, "run")
    def test_rejected_or_failed_activation_keeps_prior_routes(self, run, wait):
        self.cert.write_text("mock")
        self.live.return_value = proxy.generation([])
        disabled = [dict(ROUTE, enabled=False)]
        request = {"revision": proxy.revision([]), "routes": disabled}
        self.assertEqual(proxy.apply(self.settings, self.targets, request)[0], 200)
        run.assert_not_called()
        self.assertEqual(proxy.apply(self.settings, self.targets, request)[0], 409)
        request = "proxy:apply:" + json.dumps({"revision": proxy.revision(disabled), "routes": [ROUTE]})
        failure = subprocess.CalledProcessError(1, "nginx")
        for sequence in ([failure], [None, failure, None]):
            run.side_effect = sequence
            self.assertEqual(dispatch(request, config(), False, self.settings)[0], 503)
            self.assertEqual(proxy.read_json(proxy.ROUTES, []), disabled)
        run.side_effect = None
        wait.side_effect = TimeoutError
        self.assertEqual(dispatch(request, config(), False, self.settings)[0], 503)
        self.assertEqual(proxy.read_json(proxy.ROUTES, []), disabled)
        wait.side_effect = None
        self.assertEqual(dispatch(request, config(), False, self.settings)[0], 200)
        self.assertEqual(proxy.read_json(proxy.ROUTES, []), [ROUTE])
        self.assertEqual(dispatch(request, config(), False)[0], 404)

    @patch.object(proxy, "await_generation", new=lambda *args: None)
    @patch.object(proxy, "run")
    def test_renewal_waits_for_consent_and_reloads_only_a_changed_certificate(self, run):
        proxy.certificate(self.settings, "renew")
        run.assert_not_called()
        proxy.certificate(self.settings, "test")
        self.assertIn("--dry-run", run.call_args.args)
        self.assertEqual(run.call_count, 1)

        def issue(*args, **kwargs):
            if args[0] == "certbot":
                self.cert.write_text("new chain")

        run.side_effect = issue
        proxy.certificate(self.settings, "request")
        self.assertEqual(run.call_args.args, ("systemctl", "reload", proxy.SERVICE))
        self.live.return_value = proxy.generation([])
        run.reset_mock()
        proxy.certificate(self.settings, "renew")
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args[0], "certbot")
        # Simulate an interruption between persisting a route change and signalling nginx.
        self.live.return_value = proxy.generation([ROUTE])
        proxy.certificate(self.settings, "renew")
        self.assertEqual(run.call_args.args, ("systemctl", "reload", proxy.SERVICE))
        run.side_effect = subprocess.CalledProcessError(1, "certbot", stderr="DNS failed")
        with self.assertRaises(subprocess.CalledProcessError):
            proxy.certificate(self.settings, "renew")
        self.assertFalse(proxy.read_json("certificate.json", {})["success"])
        self.assertEqual(self.cert.read_text(), "new chain")


@contextmanager
def serving(server):
    with server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def request(port, host, path, body=None, origin=None, tls_name=None):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        if tls_name:
            connection.connect()
            context = ssl._create_unverified_context()
            connection.sock = context.wrap_socket(connection.sock, server_hostname=tls_name)
        headers = {"Host": host, "X-Forwarded-For": "192.0.2.2", "X-Forwarded-Host": "localhost:8766",
                   "Content-Type": "application/json"}
        if origin:
            headers["Origin"] = origin
        connection.request("GET" if body is None else "POST", path, None if body is None else json.dumps(body), headers)
        response = connection.getresponse()
        return response.status, response.read(), response.getheader("Location")
    finally:
        connection.close()


@unittest.skipUnless(find_spec("fido2"), "requires the dashboard's FIDO2 dependency")
class SetupBoundaryTests(unittest.TestCase):
    def test_loopback_bypass_is_limited_to_the_setup_socket_and_certificate_operations(self):
        from runtime.dashboard import DashboardServer, Handler

        settings = config()["dashboard"]
        settings["port"] = 0
        settings["proxy"]["setup_port"] = port = free_port()
        local = f"localhost:{port}"
        host = settings["origin"].split("//")[1]
        with tempfile.TemporaryDirectory() as tmp, patch.object(Handler, "operation", autospec=True) as operation:
            root = Path(tmp)
            args = (settings, root, root / "ops.sock", Path(proxy.__file__).parent / "dashboard_ui")
            operation.side_effect = lambda handler, key: handler.send_json(200, {"key": key})
            with serving(DashboardServer(*args)) as server, serving(DashboardServer(*args, setup_auth=server.auth)):
                backend = server.server_port
                self.assertEqual(request(backend, local, "/api/session")[0], 400)
                self.assertEqual(request(port, host, "/api/session")[0], 400)
                self.assertEqual(request(backend, host, "/api/proxy")[0], 401)
                self.assertEqual(request(backend, host, "/api/proxy/routes", {}, settings["origin"])[0], 401)
                self.assertEqual(request(backend, host, "/api/app-update", {"name": "ha"}, settings["origin"])[0], 401)
                for path in ("/api/app-save", "/api/app-journal"):
                    self.assertEqual(request(backend, host, path, {}, settings["origin"])[0], 401)
                control = {"name": "pxe-fleet.service", "action": "restart"}
                self.assertEqual(request(backend, host, "/api/app-control", control, settings["origin"])[0], 401)
                release = {"action": "install", "tag": "v1.3.0"}
                self.assertEqual(request(backend, host, "/api/runtime-update")[0], 401)
                self.assertEqual(request(backend, host, "/api/runtime-update", release, settings["origin"])[0], 401)
                self.assertEqual(request(port, local, "/api/enrollment-code", {}, settings["origin"])[0], 403)
                self.assertEqual(request(port, local, "/api/proxy/request", {"agree": True}, "https://evil.test")[0], 403)
                for path in ("/api/status", "/api/auth-export", "/api/runtime-update"):
                    self.assertEqual(request(port, local, path)[0], 404)
                for path in ("/api/action", "/api/app-update", "/api/app-control", "/api/app-save", "/api/app-journal", "/api/runtime-update",
                             "/api/proxy/routes", "/api/passkey/begin"):
                    self.assertEqual(request(port, local, path, {}, "http://" + local)[0], 404)
                operation.assert_not_called()
                self.assertEqual(json.loads(request(port, local, "/api/proxy")[1])["key"], "proxy:certificate")
                code = json.loads(request(port, local, "/api/enrollment-code", {}, "http://" + local)[1])["code"]
                self.assertEqual(request(backend, host, "/api/passkey/begin", {}, settings["origin"])[0], 403)
                started = request(backend, host, "/api/passkey/begin", {"code": code}, settings["origin"])
                self.assertTrue(json.loads(started[1])["registering"])
                app = {"name": "media-" + "a" * 34}
                with patch.object(server.auth, "signed_in", return_value=True):
                    self.assertEqual(request(backend, host, "/api/app-update", app, "https://evil.test")[0], 403)
                    self.assertEqual(request(backend, host, "/api/app-update", {"name": "media\nstatus"},
                                             settings["origin"])[0], 400)
                    response = request(backend, host, "/api/app-update", app, settings["origin"])
                    self.assertEqual(json.loads(response[1]), {"key": "app-update:" + app["name"]})
                    self.assertEqual(request(backend, host, "/api/app-control", control, "https://evil.test")[0], 403)
                    invalid = dict(control, action="enable")
                    self.assertEqual(request(backend, host, "/api/app-control", invalid, settings["origin"])[0], 400)
                    response = request(backend, host, "/api/app-control", control, settings["origin"])
                    self.assertEqual(json.loads(response[1]), {"key": "app-control:restart:pxe-fleet.service"})
                    self.assertEqual(request(backend, host, "/api/runtime-update", release, "https://evil.test")[0], 403)
                    invalid = dict(release, tag="v1.3.0/status")
                    self.assertEqual(request(backend, host, "/api/runtime-update", invalid, settings["origin"])[0], 400)
                    response = request(backend, host, "/api/runtime-update", release, settings["origin"])
                    self.assertEqual(json.loads(response[1]), {"key": "runtime-update:install:v1.3.0"})


class Echo(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps([self.path, self.headers["Host"], self.headers["X-Forwarded-For"]]).encode())

    def log_message(self, *args):
        pass


@unittest.skipUnless(shutil.which("nginx") and shutil.which("openssl") and os.geteuid() != 0,
                     "requires nginx and OpenSSL as a non-root user")
class NginxIntegrationTests(unittest.TestCase):
    def test_gateway_checks_both_host_and_sni_and_keeps_dashboard_off_wan(self):
        from runtime import gateway
        with tempfile.TemporaryDirectory() as tmp, serving(ThreadingHTTPServer(("127.0.0.1", 0), Echo)) as echo:
            lan, wan, http, acme = (free_port() for _ in range(4))
            dashboard, app = "dashboard.example.net", "media.example.net"
            settings = {"origin": "https://" + dashboard, "port": echo.server_port,
                        "proxy": {"hosts": {"media": [app]}, "wan_port": wan, "http_port": acme}}
            targets = {"media": f"http://127.0.0.1:{echo.server_port}"}
            services = gateway.access(settings, targets, {})
            services["media"]["wan"] = True
            chain = Path(tmp, "fullchain.pem")
            proxy.run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj",
                      "/CN=" + app, "-keyout", str(chain.with_name("privkey.pem")), "-out", str(chain))
            servers = gateway.nginx_servers(settings, targets, services, chain, True, "test")
            local = servers.replace("listen 443 ", f"listen {lan} ")
            local = local.replace("listen 80 ", f"listen {http} ").replace("listen 80;", f"listen {http};")
            nginx = proxy.nginx_config_with_servers(local.replace("listen ", "listen 127.0.0.1:"))
            Path(tmp, "nginx.conf").write_text(nginx)
            process = subprocess.Popen(["nginx", "-e", "stderr", "-p", tmp + "/", "-c", "nginx.conf",
                                        "-g", "daemon off;"], stderr=subprocess.PIPE)
            try:
                proxy.await_generation(acme, "test")
                for port, name in ((lan, app), (lan, dashboard), (wan, app)):
                    self.assertEqual(request(port, name, "/", tls_name=name)[0], 200)
                    self.assertIn(request(port, "unknown.example.net", "/", tls_name=name)[0], (404, 421))
                self.assertEqual(request(lan, app, "/", tls_name=dashboard)[0], 421)
                with self.assertRaises(ssl.SSLError):
                    request(wan, dashboard, "/", tls_name=dashboard)
            finally:
                process.terminate()
                _, errors = process.communicate(timeout=5)
                if process.returncode:
                    self.fail(errors.decode())

    def test_bootstrap_tls_route_boundaries_and_live_disable(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(proxy, "STATE", Path(tmp)), \
                serving(ThreadingHTTPServer(("127.0.0.1", 0), Echo)) as echo:
            settings = config()["dashboard"]
            web = settings["proxy"]["public_host"]
            http, public, private = free_port(), free_port(), free_port()
            settings["proxy"]["http_port"] = http
            settings["origin"] = f"https://stack.example.net:{private}"
            settings["port"] = echo.server_port
            targets = {"media": f"http://127.0.0.1:{echo.server_port}"}
            command = ["nginx", "-e", "stderr", "-p", tmp + "/", "-c", "nginx.conf"]
            render_config, run = proxy.nginx_config, proxy.run

            def local_config(*args):
                # Exercise the appliance configuration on unprivileged, loopback-only sockets.
                return render_config(*args).replace("listen 443 ", f"listen {public} ").replace(
                    "listen ", "listen 127.0.0.1:")

            def reload(*args, **kwargs):
                if args[:2] == ("systemctl", "reload"):
                    return run(*command, "-s", "reload")
                if args[0] == "systemctl":
                    self.fail("nginx failed to activate")
                return run(*args, **kwargs)

            with patch.object(proxy, "nginx_config", local_config), patch.object(proxy, "run", reload):
                proxy.prepare(settings, targets)
                token = Path(tmp, "webroot", ".well-known", "acme-challenge", "test-token")
                token.parent.mkdir(parents=True)
                token.write_text("test-verification")
                process = subprocess.Popen([*command, "-g", "daemon off;"], stderr=subprocess.PIPE)
                try:
                    proxy.await_generation(http, "boot")
                    challenge = "/.well-known/acme-challenge/test-token"
                    for name in ("stack.example.net", web):
                        self.assertEqual(request(http, name, challenge)[1], b"test-verification")
                        self.assertEqual(request(http, name, "/api/session")[0], 404)
                    self.assertEqual(request(http, "other.test", challenge)[0], 404)
                    chain = Path(tmp) / proxy.CERTIFICATE
                    chain.parent.mkdir(parents=True)
                    run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", "/CN=apps.example.net", "-keyout", str(chain.with_name("privkey.pem")),
                        "-out", str(chain))
                    routes = [ROUTE, dict(ROUTE, prefix="/keep", strip=False)]
                    proxy.apply(settings, targets, {"revision": proxy.revision([]), "routes": routes})

                    def get(path, host=web):
                        return request(public, host, path, tls_name=web)

                    self.assertEqual(get("/media?q=x")[2], "/media/?q=x")
                    self.assertEqual(json.loads(get("/media/photos?q=x")[1]), ["/photos?q=x", web, "127.0.0.1"])
                    self.assertEqual(json.loads(get("/keep/test")[1])[0], "/keep/test")
                    for path in ("/", "/medias", "/api/proxy", "/media/../api/session", "/media/%2e%2e/secret"):
                        self.assertEqual(get(path)[0], 404)
                    self.assertEqual(get("/media/", "stack.example.net")[0], 404)
                    with self.assertRaises(ssl.SSLError):
                        request(public, "stack.example.net", "/", tls_name="stack.example.net")
                    host = f"stack.example.net:{private}"
                    self.assertEqual(json.loads(request(private, host, "/", tls_name="stack.example.net")[1])[1], host)
                    proxy.apply(settings, targets, {"revision": proxy.revision(routes),
                                                    "routes": [dict(ROUTE, enabled=False), routes[1]]})
                    self.assertEqual(get("/media/test")[0], 404)
                    self.assertEqual(get("/keep/test")[0], 200)
                finally:
                    process.terminate()
                    _, errors = process.communicate(timeout=5)
                    if process.returncode:
                        self.fail(errors.decode())
