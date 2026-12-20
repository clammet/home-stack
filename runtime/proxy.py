"""Root-side operations for the optional nginx and Let's Encrypt gateway."""
import fcntl
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit

if __package__:
    from . import gateway
    from .controller import CONFIG, ROOT, atomic_json
    from .web import web_endpoints
else:
    import gateway
    from controller import CONFIG, ROOT, atomic_json
    from web import web_endpoints

STATE = ROOT.with_name("home-stack-proxy")
SERVICE = "home-stack-proxy.service"
CERTIFICATE = Path("certbot", "live", "home-stack", "fullchain.pem")
ROUTES = "routes.json"


def web_targets(apps):
    return {name: f"{scheme}://127.0.0.1:{port}" for name, (scheme, port) in web_endpoints(apps).items()}


def validate_routes(routes, targets):
    if not isinstance(routes, list) or len(routes) > 64:
        raise ValueError("Specify up to 64 routes.")
    prefixes = []
    for route in routes:
        if not isinstance(route, dict) or set(route) != {"prefix", "target", "strip", "enabled"}:
            raise ValueError("Each route needs a prefix, target, strip and enabled flag.")
        prefix, target = route["prefix"], route["target"]
        if (not isinstance(prefix, str) or len(prefix) > 128
                or (prefix != "/" and not re.fullmatch(r"(/[a-zA-Z0-9_-]+)+", prefix))):
            raise ValueError("Use / or a path like /media with letters, numbers, underscores and hyphens.")
        if not isinstance(target, str) or target not in targets:
            raise ValueError("Select an enabled web application.")
        if type(route["enabled"]) is not bool or type(route["strip"]) is not bool:
            raise ValueError("Route options must be booleans.")
        # Even a disabled child must never fall through to an enabled parent.
        path = prefix.rstrip("/") + "/"
        if any(path.startswith(other) or other.startswith(path) for other in prefixes):
            raise ValueError("Prefixes cannot overlap. A route at / needs the entire public host.")
        prefixes.append(path)


def public_locations(routes, targets):
    locations = []
    for route in routes:
        if not route["enabled"]:
            continue
        prefix = route["prefix"].rstrip("/")
        if prefix:
            locations.append(f"    location = {prefix} {{ return 308 {prefix}/$is_args$args; }}")
        upstream_path = "/" if route["strip"] else prefix + "/"
        locations.append(f"""    location ^~ {prefix}/ {{
        proxy_pass {targets[route['target']]}{upstream_path};
    }}""")
        if not prefix:
            return locations[0]
    locations.append("    location / { return 404; }")
    return "\n".join(locations)


def nginx_config(settings, routes, targets, tls, generation="boot"):
    validate_routes(routes, targets)
    origin = urlsplit(settings["origin"])
    proxy = settings["proxy"]
    public, http = proxy["public_host"], proxy["http_port"]
    servers = f"""
  server {{
    listen {http} default_server;
    return 404;
  }}
  server {{
    listen {http};
    server_name localhost;
    if ($remote_addr != 127.0.0.1) {{ return 404; }}
    location = /generation {{ return 200 "{generation}"; }}
    location / {{ return 404; }}
  }}
  server {{
    listen {http};
    server_name {origin.hostname} {public};
    location ~ ^/\\.well-known/acme-challenge/[a-zA-Z0-9_-]+$ {{
        root webroot;
        try_files $uri =404;
    }}
    location / {{ return 404; }}
  }}
"""
    if tls:
        servers += f"""
  ssl_protocols TLSv1.2 TLSv1.3;
  ssl_certificate {CERTIFICATE};
  ssl_certificate_key {CERTIFICATE.with_name('privkey.pem')};
  server {{
    listen 443 ssl default_server;
    listen {origin.port} ssl default_server;
    ssl_reject_handshake on;
    return 404;
  }}
  server {{
    listen {origin.port} ssl;
    server_name {origin.hostname};
    if ($http_host != "{origin.netloc}") {{ return 400; }}
    allow 127.0.0.1;
    allow 10.0.0.0/8;
    allow 172.16.0.0/12;
    allow 192.168.0.0/16;
    deny all;
    location / {{
        proxy_set_header Host {origin.netloc};
        proxy_pass http://127.0.0.1:{settings['port']};
    }}
  }}
  server {{
    listen 443 ssl;
    server_name {public};
    if ($host != "{public}") {{ return 404; }}
    absolute_redirect off;
    client_max_body_size 0;
    proxy_request_buffering off;
    proxy_buffering off;
    proxy_http_version 1.1;
    proxy_read_timeout 3600s;
    proxy_ignore_headers X-Accel-Redirect;
    proxy_set_header Host {public};
    proxy_set_header Forwarded "";
    proxy_set_header X-Forwarded-Host {public};
    proxy_set_header X-Forwarded-Port 443;
    proxy_set_header X-Forwarded-Proto https;
    proxy_set_header X-Forwarded-For $remote_addr;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection $connection_upgrade;
{public_locations(routes, targets)}
  }}
"""
    return nginx_config_with_servers(servers)


def nginx_config_with_servers(servers):
    return """user home-stack-proxy;
pid nginx.pid;
error_log stderr crit;
worker_shutdown_timeout 5s;
events {}
http {
  server_tokens off;
  access_log off;
  client_body_temp_path body;
  proxy_temp_path cache;
  fastcgi_temp_path fastcgi;
  uwsgi_temp_path uwsgi;
  scgi_temp_path scgi;
  map $http_upgrade $connection_upgrade {
    default upgrade;
    '' close;
  }
""" + servers + "}\n"


def read_json(name, default):
    try:
        return json.loads((STATE / name).read_text())
    except FileNotFoundError:
        return default


def revision(routes):
    return hashlib.sha256(json.dumps(routes, sort_keys=True).encode()).hexdigest()


def generation(routes):
    cert = STATE / CERTIFICATE
    if not cert.exists():
        return "boot"
    enabled = revision([route for route in routes if route["enabled"]])
    return hashlib.sha256(enabled.encode() + cert.read_bytes()).hexdigest()


def run(*args, timeout=12, input=None):
    return subprocess.run(args, stdin=subprocess.DEVNULL if input is None else None,
                          input=input, capture_output=True, text=True,
                          errors="replace", timeout=timeout, check=True)


def configure_ports(settings):
    # Leave the distribution's existing HTTP and caching proxy port labels intact.
    proxy = settings["proxy"]
    ports = (set(gateway.listener_ports(proxy)) if "hosts" in proxy
             else {proxy["http_port"], urlsplit(settings["origin"]).port, 443})
    for line in run("semanage", "port", "-l", "-n", timeout=30).stdout.splitlines():
        parts = line.split(None, 2)
        if len(parts) != 3 or parts[0] not in ("http_port_t", "http_cache_port_t") or parts[1] != "tcp":
            continue
        for item in parts[2].split(","):
            bounds = item.split("-")
            ports = {port for port in ports if not int(bounds[0]) <= port <= int(bounds[-1])}
    for port in sorted(ports):
        run("semanage", "port", "-a", "-t", "http_port_t", "-p", "tcp", str(port), timeout=60)


def prepare(settings, targets):
    # systemd re-renders from the committed state on every start, including crash recovery.
    (STATE / "webroot").mkdir(mode=0o755, exist_ok=True)
    if "hosts" in settings["proxy"]:
        services = gateway_access(settings, targets)
        configure_firewall(settings, services)
        config, _ = gateway_candidate(settings, targets, services)
    else:
        routes = read_json(ROUTES, [])
        version = generation(routes)
        config = nginx_config(settings, routes, targets, version != "boot", version)
    (STATE / "nginx.conf").write_text(config)


def gateway_access(settings, targets):
    return gateway.access(settings, targets, read_json(gateway.ACCESS, {}))


def configure_firewall(settings, services):
    run("nft", "-f", "-", input=gateway.firewall_config(settings, services))


def direct_services(config):
    settings = {"proxy": {"hosts": config["gateway_hosts"]}}
    services = gateway_access(settings, web_targets(config["apps"]))
    return {name for name, service in services.items() if service["direct"]}


def register_web_app(settings, config, name):
    # Serialize with certificate refreshes and service starts. A concurrent
    # prepare must not drop a new port's deny rule by reading the old config.
    with (STATE / "routes.lock").open("a") as lock, (STATE / "startup.lock").open("a") as startup:
        fcntl.flock(lock, fcntl.LOCK_EX)
        fcntl.flock(startup, fcntl.LOCK_EX)
        services = gateway_access(settings, web_targets(config["apps"]))
        services[name].update(direct=False, wan=False)
        configure_firewall(settings, services)
        atomic_json(STATE / gateway.ACCESS, services)
        atomic_json(CONFIG, config)


def gateway_generation(settings, services, certificate):
    material = certificate.read_bytes() if certificate == STATE / CERTIFICATE else b"bootstrap"
    # Only mapped services affect nginx. Unmapped ports are controlled by nft.
    mapped = {k: v for k, v in services.items() if v["host"]}
    proxy = settings["proxy"]
    listeners = [settings["origin"], settings["port"], proxy["hosts"], proxy["http_port"], proxy["wan_port"]]
    return hashlib.sha256(revision([listeners, mapped]).encode() + material).hexdigest()


def bootstrap_certificate(settings):
    certificate = STATE / gateway.BOOTSTRAP_CERTIFICATE
    if certificate.is_file():
        return certificate
    names = gateway.hostnames(settings)
    with tempfile.TemporaryDirectory(dir=STATE) as scratch:
        directory = Path(scratch) / certificate.parent.name
        directory.mkdir(mode=0o700)
        run("openssl", "req", "-x509", "-nodes", "-newkey", "rsa:2048", "-days", "3650",
            "-subj", "/CN=Home Stack LAN", "-addext", "basicConstraints=critical,CA:FALSE",
            "-addext", "extendedKeyUsage=serverAuth", "-addext", "subjectAltName=" + ",".join("DNS:" + n for n in names),
            "-keyout", str(directory / "privkey.pem"), "-out", str(directory / certificate.name))
        directory.rename(certificate.parent)
    return certificate


def gateway_candidate(settings, targets, services):
    trusted = gateway.trusted_certificate(STATE / CERTIFICATE, settings)
    certificate = STATE / CERTIFICATE if trusted else bootstrap_certificate(settings)
    version = gateway_generation(settings, services, certificate)
    servers = gateway.nginx_servers(settings, targets, services, certificate.relative_to(STATE), bool(trusted), version)
    return nginx_config_with_servers(servers), version


def live_generation(port):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=0.5)
    try:
        connection.request("GET", "/generation", headers={"Host": "localhost"})
        response = connection.getresponse()
        if response.status == 200:
            return response.read(65).decode("ascii")
    except (OSError, http.client.HTTPException, UnicodeError):
        return None
    finally:
        connection.close()


def await_generation(port, generation):
    # Sending HUP succeeds even if nginx subsequently rejects the new workers.
    deadline = time.monotonic() + 4
    # Old and new workers can accept connections concurrently during reload.
    # Require consecutive matches spanning at least 200 ms.
    matches = 0
    while time.monotonic() < deadline:
        matches = matches + 1 if live_generation(port) == generation else 0
        if matches >= 5:
            return
        time.sleep(0.05)
    raise TimeoutError("nginx did not activate the requested configuration")


def activate(settings, targets, routes, previous):
    subdomains = "hosts" in settings["proxy"]
    path = STATE / (gateway.ACCESS if subdomains else ROUTES)
    if subdomains:
        candidate, version = gateway_candidate(settings, targets, routes)
    else:
        version = generation(routes)
        candidate = nginx_config(settings, routes, targets, True, version)
    with tempfile.NamedTemporaryFile(mode="w", dir=STATE, delete=False) as stream:
        staged = Path(stream.name)
        try:
            stream.write(candidate)
            stream.flush()
            run("nginx", "-t", "-e", "stderr", "-p", str(STATE) + "/", "-c", str(staged))
            atomic_json(path, routes)
            try:
                if subdomains:
                    configure_firewall(settings, routes)
                os.replace(staged, STATE / "nginx.conf")
                run("systemctl", "reload", SERVICE)
                await_generation(settings["proxy"]["http_port"], version)
            except (OSError, subprocess.SubprocessError):
                atomic_json(path, previous)
                run("systemctl", "restart", SERVICE)
                raise
        finally:
            staged.unlink(missing_ok=True)


def apply(settings, targets, data):
    routes = data.get("routes")
    validate_routes(routes, targets)
    with (STATE / "routes.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        previous = read_json(ROUTES, [])
        if data.get("revision") != revision(previous):
            return 409, {"error": "Routes changed. Refresh before editing."}
        if not (STATE / CERTIFICATE).exists():
            return 409, {"error": "Request the certificate before configuring routes."}
        if live_generation(settings["proxy"]["http_port"]) != generation(routes):
            activate(settings, targets, routes, previous)
        else:
            atomic_json(STATE / ROUTES, routes)
    return 200, {"routes": routes, "revision": revision(routes)}


def apply_access(settings, targets, data):
    proxy = settings["proxy"]
    name, setting, enabled = data.get("app"), data.get("setting"), data.get("enabled")
    if (not isinstance(name, str) or name not in targets or setting not in ("direct", "wan")
            or type(enabled) is not bool):
        raise ValueError("Choose a web service and a valid access setting.")
    if setting == "wan" and enabled:
        if name not in proxy["hosts"] or not proxy["wan_port"]:
            return 409, {"error": "Configure the service subdomain and WAN listener first."}
    with (STATE / "routes.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        previous = gateway_access(settings, targets)
        if data.get("revision") != revision(previous):
            return 409, {"error": "Access settings changed. Refresh before editing."}
        if setting == "wan" and enabled and not gateway.trusted_certificate(STATE / CERTIFICATE, settings):
            return 409, {"error": "WAN access requires a valid Let's Encrypt certificate for all configured names."}
        services = {**previous, name: {**previous[name], setting: enabled}}
        activate(settings, targets, services, previous)
    return 200, {**status(settings, services), "services": services, "revision": revision(services)}


def certificate(settings, action):
    cert = STATE / CERTIFICATE
    with (STATE / "certificate.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if action == "renew" and not cert.exists():
            return
        proxy = settings["proxy"]
        args = ["certbot", "certonly", "--non-interactive", "--agree-tos", "--keep-until-expiring",
                "--email", proxy["email"], "--webroot", "--webroot-path", str(STATE / "webroot"),
                "--config-dir", str(STATE / "certbot"), "--cert-name", "home-stack"]
        subdomains = "hosts" in proxy
        names = gateway.hostnames(settings) if subdomains else [urlsplit(settings["origin"]).hostname,
                                                               proxy["public_host"]]
        for name in names:
            args.extend(("-d", name))
        if action == "test":
            args.append("--dry-run")
        result = {"action": action, "time": int(time.time())}
        try:
            if subdomains and action != "test" and cert.exists() and not gateway.trusted_certificate(cert, settings):
                refresh_gateway(settings)
            with tempfile.TemporaryDirectory() as scratch:
                run(*args, "--work-dir", str(Path(scratch) / "work"), "--logs-dir", str(Path(scratch) / "logs"),
                    timeout=300)
            if subdomains and action != "test":
                if not gateway.trusted_certificate(cert, settings):
                    raise ValueError("Certificate is missing, expired, or does not cover all configured hostnames.")
                refresh_gateway(settings)
            elif action != "test":
                with (STATE / "routes.lock").open("a") as routes_lock:
                    fcntl.flock(routes_lock, fcntl.LOCK_EX)
                    routes = read_json(ROUTES, [])
                    if live_generation(proxy["http_port"]) != generation(routes):
                        targets = web_targets(json.loads(CONFIG.read_text())["apps"])
                        activate(settings, targets, routes, routes)
            result["success"] = True
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            detail = str(error)
            if isinstance(error, subprocess.CalledProcessError):
                detail = "\n".join(part for part in (error.stdout, error.stderr) if part)
            result.update(success=False, error=(detail or "Certificate operation failed.")[-2000:])
            raise
        finally:
            atomic_json(STATE / "certificate.json", result)


def refresh_gateway(settings):
    with (STATE / "routes.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        targets = web_targets(json.loads(CONFIG.read_text())["apps"])
        services = gateway_access(settings, targets)
        if not status(settings, services)["current"]:
            activate(settings, targets, services, services)


def status(settings, routes):
    proxy = settings["proxy"]
    live = live_generation(proxy["http_port"])
    cert = STATE / CERTIFICATE
    result = {"origin": settings["origin"], "http_port": proxy["http_port"],
              "last": read_json("certificate.json", None), "expires": None, "busy": False, "active": live is not None}
    if "hosts" in proxy:
        parsed = gateway.trusted_certificate(cert, settings)
        expected = gateway_generation(settings, routes, cert if parsed else STATE / gateway.BOOTSTRAP_CERTIFICATE)
        result.update(hostnames=gateway.hostnames(settings), hosts=proxy["hosts"], wan_port=proxy["wan_port"],
                      wan_ready=bool(parsed and proxy["wan_port"]), current=live == expected, lan_networks=proxy["lan_networks"])
        if parsed:
            result["expires"] = parsed.not_valid_after_utc.isoformat()
    else:
        result.update(public_host=proxy["public_host"], current=live == generation(routes))
        if cert.exists():
            from cryptography import x509
            parsed = x509.load_pem_x509_certificate(cert.read_bytes())
            result["expires"] = parsed.not_valid_after_utc.isoformat()
    with (STATE / "certificate.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            result["busy"] = True
    return result


def operation(request, settings, apps):
    try:
        subdomains = "hosts" in settings["proxy"]
        targets = web_targets(apps)
        if request == "proxy:certificate":
            return 200, status(settings, gateway_access(settings, targets) if subdomains else read_json(ROUTES, []))
        if request in ("proxy:test", "proxy:request"):
            action = request.split(":")[1]
            run("systemctl", "--no-block", "start", f"home-stack-certificate@{action}.service")
            return 202, {"queued": True}
        if request == "proxy:routes":
            if subdomains:
                services = gateway_access(settings, targets)
                return 200, {**status(settings, services), "services": services, "revision": revision(services)}
            routes = read_json(ROUTES, [])
            return 200, {**status(settings, routes), "targets": targets, "routes": routes, "revision": revision(routes)}
        if request.startswith("proxy:apply:"):
            data = json.loads(request.split(":", 2)[2])
            if isinstance(data, dict):
                return apply_access(settings, targets, data) if subdomains else apply(settings, targets, data)
        return 400, {"error": "Unknown proxy request."}
    except ValueError as error:
        return 400, {"error": str(error)}
    except (OSError, subprocess.SubprocessError):
        return 503, {"error": "Proxy operation failed. Check nginx and refresh to verify the active routes."}


if __name__ == "__main__":
    action, path = sys.argv[1:]
    settings = json.loads(Path(path).read_text())
    if action == "policy":
        configure_ports(settings)
    elif action in ("prepare", "firewall"):
        # A recovery restart can already hold routes.lock in the parent.
        with (STATE / "startup.lock").open("a") as startup:
            fcntl.flock(startup, fcntl.LOCK_EX)
            targets = web_targets(json.loads(CONFIG.read_text())["apps"])
            if action == "prepare":
                prepare(settings, targets)
            else:
                configure_firewall(settings, gateway_access(settings, targets))
    elif action in ("test", "request", "renew"):
        certificate(settings, action)
    else:
        raise SystemExit("Unknown proxy operation")
