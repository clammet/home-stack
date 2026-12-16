"""Strict JSON configuration; renderers never interpolate unvalidated shell text."""
import base64
import copy
import ipaddress
import json
from pathlib import Path, PurePosixPath
import os
import tempfile

from .config_directory import expand, validate_setup
from .pxe_fleet import (FLEET_CONTROLLER_IMAGE, FLEET_CONTROL_PORT, FLEET_RAM_HTTPS_PORT,
                        THERMOSTAT_RELEASE_ASSET, THERMOSTAT_RELEASE_URL, fleet_ports, serial_suffix)
from runtime.dashboard_config import (DEFAULT_PORT, LOOPBACK, TLS_CERTIFICATE, TLS_KEY,
                                      dashboard_origin, dashboard_tls_context, validate_dashboard_auth)
from runtime.gateway import listener_ports
from runtime.images import (IMMICH_DATABASE, IMMICH_REDIS, OPENWISP_RELEASE_REPOSITORY,
                            deployment_name, image_references, jellyfin_ports, transmission_ports)
from runtime.storage import UUID_RE, POOL_UUID_KEYS
from runtime.web import web_endpoints
import re
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULTS = {
    "hostname": "home-stack", "domain": None, "timezone": "Etc/UTC", "image_size_mib": 32768,
    "ssh_authorized_keys": [],
    "network": {"interface": None, "address": None, "gateway": None,
                "host_dns": ["1.1.1.1", "9.9.9.9"]},
    "logging": {"storage": "volatile", "max_level": "crit"},
    "updates": {"container_calendar": "*-*-* 03:00:00", "os_calendar": "Sun *-*-* 04:00:00",
                "random_delay_seconds": 600, "health_timeout_seconds": 600,
                "health_successes": 3, "retry_failed_after_hours": 24},
    "notifications": {"webhook_url": None},
    "storage": {"nvme_bulk_mib": 0, "usb_uuid": None},
    "pxe_fleet": None,
    "dashboard": None,
    "apps": [{"name": "pihole", "kind": "pihole"},
             {"name": "homeassistant", "kind": "homeassistant"},
             {"name": "immich", "kind": "immich"},
             {"name": "opencloud", "kind": "opencloud"}],
}
COMMON = {"name": "", "kind": "container", "enabled": True, "auto_update": True,
          "image": "", "environment": {}, "ports": [], "network": "bridge",
          "data_path": "/data", "privileged": False, "health": {}, "settings": {},
          "bulk_pool": None, "seed": None, "setup": None}
PRESETS = {
    "pihole": {"image": "docker.io/pihole/pihole:latest", "data_path": "/etc/pihole",
               "settings": {"admin_password": "", "web_port": 80,
                            "upstream_dns": ["1.1.1.1", "9.9.9.9"], "adlists": None,
                            "local_records": [], "conditional_forwarding": None,
                            "dnssec": False, "domain_needed": False,
                            "cache_optimizer": 3600, "web_session_timeout": 1800}},
    "homeassistant": {"image": "ghcr.io/home-assistant/home-assistant:stable",
                      "network": "host", "privileged": True, "data_path": "/config"},
    "mosquitto": {"image": "docker.io/eclipse-mosquitto:2",
                  "data_path": os.path.join(os.sep, "mosquitto"),
                  "settings": {"users": []}},
    "immich": {"image": "ghcr.io/immich-app/immich-server:release",
               "settings": {"web_port": 2283, "config_file": None,
                            "machine_learning_image": None,
                            "database_image": IMMICH_DATABASE, "redis_image": IMMICH_REDIS}},
    "opencloud": {"image": "docker.io/opencloudeu/opencloud:latest", "data_path": "/var/lib/opencloud",
                  "settings": {"web_port": 9200, "server_url": None, "admin_password": None,
                               "proxy_tls": True, "insecure": True}},
    "openwisp": {"image": OPENWISP_RELEASE_REPOSITORY + "/nginx:latest",
                 "settings": {"web_port": 8443, "domain": "openwisp.home.arpa", "admin_password": None,
                              "release_repository": None}},
    "transmission": {"image": "ghcr.io/clammet/transmission-container:latest", "data_path": "/config",
                     "settings": {"web_port": 9091, "rpc_username": "transmission", "rpc_password": None}},
    "jellyfin": {"image": "docker.io/jellyfin/jellyfin:latest", "data_path": "/config",
                 "settings": {"web_port": 8096, "media": {"nvme": None, "usb": None}, "transmission": None}},
    "container": {},
}


def merge(base, override, prefix=""):
    if not isinstance(override, dict):
        raise ValueError(f"{prefix or 'config'} must be an object")
    result = copy.deepcopy(base)
    for key, value in override.items():
        if key not in base:
            raise ValueError(f"Unknown setting: {prefix}{key}")
        if isinstance(base[key], dict):
            result[key] = merge(base[key], value, prefix + key + ".")
        else:
            result[key] = value
    return result


def line(value, name, empty=False):
    if not isinstance(value, str) or (not value and not empty) or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError(f"{name} must be a single line of text")
    return value


def integer(value, low, high, name):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{name} must be an integer between {low} and {high}")


def strings(value, name):
    if not isinstance(value, list):
        raise ValueError(f"{name} must be an array")
    for item in value:
        line(item, name)


def ip_list(value, name):
    strings(value, name)
    if not value:
        raise ValueError(f"{name} cannot be empty")
    for item in value:
        address = ipaddress.IPv4Address(item)
        if address.is_loopback or address.is_unspecified or address.is_multicast:
            raise ValueError(f"{name} must use independent unicast DNS servers")


def conditional_forwarding(value):
    required = {"server", "domain", "networks"}
    if not isinstance(value, dict) or required - value.keys() or value.keys() - (required | {"unsigned_local_zone"}):
        raise ValueError("Pi-hole conditional_forwarding requires server, domain and networks")
    prefix = "pihole.conditional_forwarding."
    ip_list([value["server"]], prefix + "server")
    domain = line(value["domain"], prefix + "domain")
    if dashboard_origin("https://" + domain).netloc != domain or ":" in domain:
        raise ValueError(prefix + "domain must be a DNS suffix")
    strings(value["networks"], prefix + "networks")
    networks = [ipaddress.IPv4Network(network) for network in value["networks"]]
    if not networks or any(not network.prefixlen for network in networks) or len(set(networks)) != len(networks):
        raise ValueError(prefix + "networks must list distinct IPv4 subnets")
    if type(value.get("unsigned_local_zone", False)) is not bool:
        raise ValueError(prefix + "unsigned_local_zone must be boolean")
    return dict(value, networks=[str(network) for network in networks])


def url(value, name, https=False):
    line(value, name)
    parsed = urlsplit(value)
    if parsed.scheme not in (("https",) if https else ("http", "https")) or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError(f"Invalid {name} URL")
    return parsed


def registry_reference(value):
    ref = line(value, "image")
    registry = ref.split("/", 1)[0]
    if (not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.:-]*/[a-zA-Z0-9_/.:@-]+", ref)
            or not ("." in registry or ":" in registry or registry == "localhost")):
        raise ValueError("Container image must be a fully qualified registry reference")
    return ref


def proxy_config(value, origin, tls):
    proxy = merge({"public_host": None, "email": None, "http_port": 8080, "setup_port": 8766},
                  value, "dashboard.proxy.")
    if tls is not None or origin.scheme != "https" or not origin.port or origin.port == 80:
        raise ValueError("dashboard.proxy needs an HTTPS dashboard.origin with a separate LAN port "
                         "(such as 8443) and no dashboard.tls")
    host = line(proxy["public_host"], "dashboard.proxy.public_host")
    if not re.fullmatch(r"[a-z0-9.-]+", host):
        raise ValueError("dashboard.proxy.public_host must be a DNS hostname")
    dashboard_origin("https://" + host)
    for name in (host, origin.hostname):
        if "." not in name or name == "home.arpa" or name.endswith((".home.arpa", ".local", ".localhost", ".internal")):
            raise ValueError("Let's Encrypt needs publicly registered DNS names")
    if host == origin.hostname or host.endswith("." + origin.hostname) or origin.hostname.endswith("." + host):
        raise ValueError("Use separate dashboard and public hostnames, such as stack.example.net and apps.example.net")
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", line(proxy["email"], "dashboard.proxy.email")):
        raise ValueError("dashboard.proxy.email must be a contact email address")
    integer(proxy["http_port"], 1, 65535, "dashboard.proxy.http_port")
    integer(proxy["setup_port"], 1024, 65535, "dashboard.proxy.setup_port")
    return proxy


def subdomain_proxy(value, domain, apps):
    proxy = merge({"subdomains": None, "email": None, "http_port": 8080, "setup_port": 8766,
                   "wan_port": None, "lan_networks": ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"]},
                  value, "dashboard.proxy.")
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", line(proxy["email"], "dashboard.proxy.email")):
        raise ValueError("dashboard.proxy.email must be a contact email address")
    for key in ("http_port", "setup_port", "wan_port"):
        if key != "wan_port" or proxy[key] is not None:
            integer(proxy[key], 1024, 65535, f"dashboard.proxy.{key}")
    strings(proxy["lan_networks"], "dashboard.proxy.lan_networks")
    networks = [ipaddress.IPv4Network(item) for item in proxy["lan_networks"]]
    if not networks or any(not subnet.prefixlen or subnet.overlaps(ipaddress.IPv4Network("127.0.0.0/8"))
                           for subnet in networks):
        raise ValueError("dashboard.proxy.lan_networks must list LAN IPv4 CIDRs")
    proxy["lan_networks"] = [str(subnet) for subnet in networks]
    subdomains = proxy.pop("subdomains")
    if not isinstance(subdomains, dict):
        raise ValueError("dashboard.proxy.subdomains must map enabled web apps to DNS labels")
    targets = web_endpoints(apps)
    if len({port for _, port in targets.values()}) != len(targets):
        raise ValueError("Gateway web services must use distinct direct TCP ports")
    kinds = {app["name"]: app["kind"] for app in apps}
    seen = {"dashboard." + domain}
    hosts = {}
    for name, label in subdomains.items():
        if name not in targets:
            raise ValueError("dashboard.proxy.subdomains must refer to enabled web apps")
        if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", line(label, "subdomain label")):
            raise ValueError("Each service subdomain must be a single lowercase DNS label")
        host = f"{label}.{domain}"
        aliases = [host, "api." + host] if kinds[name] == "openwisp" else [host]
        if seen.intersection(aliases):
            raise ValueError("Service subdomains and the dashboard hostname must be unique")
        for alias in aliases:
            dashboard_origin("https://" + alias)
        hosts[name] = aliases
        seen.update(aliases)
    if len(seen) > 100:
        raise ValueError("The gateway certificate supports at most 100 hostnames")
    proxy["hosts"] = hosts
    return proxy


def dashboard_config(value, network, domain=None, apps=()):
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) - {
        "origin", "port", "auth", "tls", "listen_address", "proxy", "user_verification",
    }:
        raise ValueError("dashboard must specify origin and may specify port, auth, tls, listen_address, proxy and user_verification")
    proxy = value.get("proxy")
    if proxy is not None and not isinstance(proxy, dict):
        raise ValueError("dashboard.proxy must be an object")
    gateway = domain is not None and proxy is not None and "public_host" not in proxy
    expected_origin = "https://dashboard." + domain if gateway else None
    if gateway and (value.get("origin", expected_origin) != expected_origin or value.get("tls") is not None):
        raise ValueError("The subdomain gateway sets dashboard.origin to https://dashboard.<domain> and manages TLS")
    origin = dashboard_origin(expected_origin or value.get("origin"))
    verification = value.get("user_verification", "required")
    if verification not in ("required", "preferred"):
        raise ValueError("dashboard.user_verification must be required or preferred")
    tls = value.get("tls")
    default_port, default_address = DEFAULT_PORT, LOOPBACK
    if tls is not None:
        if origin.scheme != "https":
            raise ValueError("dashboard.tls requires an HTTPS dashboard.origin")
        if (not isinstance(tls, dict) or set(tls) != {"certificate", "key"}
                or not all(isinstance(pem, str) and pem.strip() for pem in tls.values())):
            raise ValueError("dashboard.tls requires a PEM certificate and private key")
        with tempfile.TemporaryDirectory(prefix="home-stack-dashboard-tls-") as tmp:
            directory = Path(tmp)
            (directory / TLS_CERTIFICATE).write_text(tls["certificate"])
            (directory / TLS_KEY).write_text(tls["key"])
            try:
                dashboard_tls_context(directory)
            except OSError:
                raise ValueError("dashboard.tls requires a valid PEM certificate and matching unencrypted key") from None
        default_port = origin.port or 443
        default_address = str(ipaddress.IPv4Interface(network["address"]).ip) if network["address"] else "0.0.0.0"
    elif origin.scheme == "http":
        default_port = origin.port
    port = value.get("port", default_port)
    integer(port, 1 if tls is not None else 1024, 65535, "dashboard.port")
    address = ipaddress.IPv4Address(line(value.get("listen_address", default_address), "dashboard.listen_address"))
    if address.is_multicast or address.is_reserved:
        raise ValueError("dashboard.listen_address must be a LAN or loopback IPv4 address")
    if tls is None and not address.is_loopback:
        raise ValueError("A dashboard LAN listener requires dashboard.tls")
    if value.get("auth") is not None:
        validate_dashboard_auth(value["auth"], origin.hostname)
    settings = {"origin": expected_origin or value["origin"], "port": port, "auth": value.get("auth"),
                "tls": tls, "listen_address": str(address), "user_verification": verification}
    if value.get("proxy") is not None:
        if str(address) != LOOPBACK:
            raise ValueError("dashboard.proxy requires the default loopback listener")
        settings["proxy"] = (subdomain_proxy(value["proxy"], domain, apps) if gateway
                             else proxy_config(value["proxy"], origin, tls))
    return settings


def proxy_listeners(dashboard):
    proxy = dashboard["proxy"]
    if "hosts" in proxy:
        return listener_ports(proxy)
    return (proxy["http_port"], 443, urlsplit(dashboard["origin"]).port)


def validate_pxe_fleet(value, config):
    if value is None:
        return
    fleet = merge({"config": None, "thermostat": None, "controller_image": FLEET_CONTROLLER_IMAGE,
                   "dashboard": config["dashboard"] is not None}, value, "pxe_fleet.")
    if type(fleet["dashboard"]) is not bool:
        raise ValueError("pxe_fleet.dashboard must be true or false")
    if fleet["dashboard"] and config["dashboard"] is None:
        raise ValueError("pxe_fleet.dashboard needs the Home Stack dashboard enabled")
    if fleet["controller_image"] is not None:
        registry_reference(fleet["controller_image"])
    spec = fleet["config"]
    if not isinstance(spec, dict):
        raise ValueError("pxe_fleet.config must contain the PXE Fleet configuration")
    static = config["network"]["address"]
    host_address = ipaddress.IPv4Interface(static).ip if static else None
    configured = spec.get("server_ip")
    address = host_address if configured is None else ipaddress.IPv4Address(line(configured, "pxe_fleet.config.server_ip"))
    if address is not None:
        if address.is_loopback or address.is_multicast or address.is_unspecified or int(address) == 0xffffffff:
            raise ValueError("PXE Fleet requires a LAN IPv4 address")
        if host_address is not None and address != host_address:
            raise ValueError("PXE Fleet server_ip must match Home Stack's static address")
        spec["server_ip"] = str(address)
    control_port = spec.get("control_port", FLEET_CONTROL_PORT)
    integer(control_port, 1024, 65535, "pxe_fleet.config.control_port")
    if control_port == 2049:
        raise ValueError("PXE Fleet control_port conflicts with NFS")
    ram_port = spec.get("ram_https_port", FLEET_RAM_HTTPS_PORT)
    integer(ram_port, 1024, 65535, "pxe_fleet.config.ram_https_port")
    clients = spec.setdefault("clients", [])
    if not isinstance(clients, list):
        raise ValueError("pxe_fleet.config.clients must be an array")
    serials, addresses, names = set(), {address}, set()

    thermostat = fleet["thermostat"]
    if thermostat is not None:
        thermostat = merge({"serial": None, "ip": None, "hostname": "valve-thermostat",
                            "device_id": "valve_thermostat", "name": "Valve Thermostat",
                            "serial_device": "ttyACM0", "mqtt_username": "thermostat",
                            "bundle_url": None, "bundle_sha256": None,
                            "bundle_release_url": None, "bundle_asset": None},
                           thermostat, "pxe_fleet.thermostat.")
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,39}", line(thermostat["device_id"], "thermostat.device_id")):
            raise ValueError("Invalid thermostat device_id")
        if not line(thermostat["name"], "thermostat.name").strip():
            raise ValueError("thermostat.name cannot be blank")
        device = line(thermostat["serial_device"], "thermostat.serial_device")
        if not re.fullmatch(r"[A-Za-z0-9_.:+-]+(?:/[A-Za-z0-9_.:+-]+)*", device) or any(
            part in (".", "..") for part in device.split("/")
        ):
            raise ValueError("thermostat.serial_device must be relative to the Pi's device directory")
        pinned = thermostat["bundle_url"] is not None or thermostat["bundle_sha256"] is not None
        if pinned:
            if thermostat["bundle_release_url"] is not None or thermostat["bundle_asset"] is not None:
                raise ValueError("Configure the latest thermostat release or a pinned bundle")
            url(thermostat["bundle_url"], "thermostat.bundle_url", https=True)
            if any(c.isspace() for c in thermostat["bundle_url"]):
                raise ValueError("Invalid thermostat bundle URL")
            if not re.fullmatch(r"[a-fA-F0-9]{64}", line(thermostat["bundle_sha256"], "thermostat.bundle_sha256")):
                raise ValueError("thermostat.bundle_sha256 must be a SHA-256 digest")
            thermostat["bundle_sha256"] = thermostat["bundle_sha256"].lower()
        else:
            if thermostat["bundle_release_url"] is None:
                thermostat["bundle_release_url"] = THERMOSTAT_RELEASE_URL
            if thermostat["bundle_asset"] is None:
                thermostat["bundle_asset"] = THERMOSTAT_RELEASE_ASSET
            release_url = thermostat["bundle_release_url"]
            url(release_url, "thermostat.bundle_release_url", https=True)
            if any(c.isspace() for c in release_url):
                raise ValueError("Invalid thermostat release URL")
            if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}\.tar\.gz",
                                line(thermostat["bundle_asset"], "thermostat.bundle_asset")):
                raise ValueError("thermostat.bundle_asset must be a release archive filename")
        username = line(thermostat["mqtt_username"], "thermostat.mqtt_username")
        if not any(user["username"] == username for app in config["apps"]
                   if app["enabled"] and app["kind"] == "mosquitto" for user in app["settings"]["users"]):
            raise ValueError("thermostat.mqtt_username must name a user of the enabled Mosquitto preset")
        fleet["thermostat"] = thermostat

    if not clients and thermostat is None and not fleet["dashboard"]:
        raise ValueError("PXE Fleet requires at least one client")
    for client in clients + ([thermostat] if thermostat is not None else []):
        if not isinstance(client, dict):
            raise ValueError("PXE Fleet clients must be objects")
        serial, ip = client.get("serial"), client.get("ip")
        if serial is not None or not fleet["dashboard"]:
            serial = serial_suffix(serial)
        if ip is not None or not fleet["dashboard"]:
            ip = ipaddress.IPv4Address(line(ip, "PXE Fleet client IP"))
        hostname = line(client.get("hostname"), "PXE Fleet client hostname")
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,62}", hostname):
            raise ValueError("Invalid PXE Fleet client hostname")
        if (serial is not None and serial in serials) or (ip is not None and ip in addresses) or hostname in names:
            raise ValueError("PXE Fleet client serial suffixes, IP addresses and hostnames must be unique")
        serials.add(serial)
        addresses.add(ip)
        names.add(hostname)
    if ("ram_https_port" in spec or thermostat is not None or any("alpine" in client for client in clients)) and ram_port in (control_port, 2049):
        raise ValueError("PXE Fleet ram_https_port conflicts with NFS or the Fleet control port")
    config["pxe_fleet"] = fleet


def app_config(raw):
    if not isinstance(raw, dict) or not isinstance(raw.get("kind"), str) or raw["kind"] not in PRESETS:
        raise ValueError("Each app requires a supported kind: " + ", ".join(PRESETS))
    kind = raw["kind"]
    base = copy.deepcopy(COMMON)
    base.update(copy.deepcopy(PRESETS[kind]))
    # Environment and generic health have dynamic keys, validated separately.
    dynamic = {k: raw[k] for k in ("environment", "health", "seed", "setup") if k in raw}
    app = merge(base, {k: v for k, v in raw.items() if k not in dynamic}, "apps.")
    app.update(dynamic)
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,39}", line(app["name"], "app name")):
        raise ValueError("Invalid app name")
    for key in ("enabled", "auto_update", "privileged"):
        if type(app[key]) is not bool:
            raise ValueError(f"apps.{key} must be boolean")
    line(app["image"], "image")
    for reference in image_references(app).values():
        registry_reference(reference)
    if app["network"] not in ("bridge", "host"):
        raise ValueError("network must be bridge or host")
    path = PurePosixPath(line(app["data_path"], "data_path"))
    if not path.is_absolute() or str(path) == "/" or ".." in path.parts or any(c in str(path) for c in ":, "):
        raise ValueError("data_path must be a container directory")
    if app["bulk_pool"] is not None:
        if kind not in ("container", "immich", "opencloud", "transmission") or app["bulk_pool"] not in tuple(POOL_UUID_KEYS):
            raise ValueError("bulk_pool must select nvme or usb for a generic container, Immich, OpenCloud or Transmission")
        if kind == "container" and path.parts[1] == "bulk":
            raise ValueError("A generic app's data_path must be separate from its /bulk mount")
    if kind == "jellyfin":
        integer(app["settings"]["web_port"], 1, 65535, "jellyfin.web_port")
        configured_media = []
        for pool, folder in app["settings"]["media"].items():
            if folder is not None:
                if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_. -]*(/[A-Za-z0-9_-][A-Za-z0-9_. -]*)*",
                                    line(folder, f"jellyfin.media.{pool}")) or folder.split("/")[0] == "apps":
                    raise ValueError("Jellyfin media must name a relative library directory outside apps/")
                configured_media.append(pool)
        transmission = app["settings"]["transmission"]
        if transmission is not None:
            line(transmission, "jellyfin.transmission")
        if app["enabled"] and not (configured_media or transmission):
            raise ValueError("Jellyfin requires a media directory or a Transmission source")
    if not isinstance(app["environment"], dict):
        raise ValueError("environment must be an object of strings")
    for key, value in app["environment"].items():
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise ValueError("Invalid environment name")
        line(value, "environment value", empty=True)
        if key == "TZ" or (kind == "pihole" and (key.startswith("FTLCONF_") or key == "TAIL_FTL_LOG")):
            raise ValueError("Use timezone/settings for managed environment values")
        if kind == "immich" and (key.startswith(("DB_", "REDIS_", "POSTGRES_")) or key in {
            "IMMICH_CONFIG_FILE", "IMMICH_MEDIA_LOCATION", "IMMICH_HOST", "IMMICH_PORT",
            "IMMICH_WORKERS_INCLUDE", "IMMICH_WORKERS_EXCLUDE", "CREDENTIALS_DIRECTORY",
            "MACHINE_LEARNING_CACHE_FOLDER", "TRANSFORMERS_CACHE"}):
            raise ValueError("Immich connection, worker, mount and port environment values are managed")
        if kind == "opencloud" and (key.startswith(("OC_", "PROXY_", "IDM_", "IDP_", "STORAGE_",
                                                    "WEB_", "NATS_", "MICRO_", "GATEWAY_", "FRONTEND_"))
                                    or key == "ADMIN_PASSWORD") and key not in {
                                        "OC_LOG_LEVEL", "OC_LOG_COLOR", "OC_LOG_PRETTY", "OC_DEFAULT_LANGUAGE"}:
            raise ValueError("OpenCloud storage, identity, networking and initialization environment values are managed")
        if kind == "transmission" and key.startswith(("TRANSMISSION_", "TR_")):
            raise ValueError("Transmission paths and startup settings are managed")
        if kind == "jellyfin" and key.upper().startswith(("JELLYFIN_", "FFMPEG")):
            raise ValueError("Jellyfin environment paths and settings are managed")
    strings(app["ports"], "ports")
    for port in app["ports"]:
        match = re.fullmatch(r"(\d+):(\d+)/(tcp|udp)", port)
        if not match or not all(1 <= int(p) <= 65535 for p in match.groups()[:2]):
            raise ValueError("Ports must be HOST:CONTAINER/tcp or HOST:CONTAINER/udp")
    if app["network"] == "host" and app["ports"]:
        raise ValueError("Host networking cannot use published ports")
    if kind != "container":
        # Preset health, mounts and ports are fixed contracts; don't silently ignore custom values.
        for key in ("data_path", "network", "privileged"):
            if app[key] != base[key]:
                raise ValueError(f"{kind}.{key} is fixed by the preset")
        if app["ports"] or app["health"]:
            raise ValueError("Preset ports and health checks are managed; use settings.web_port where supported")
    if kind == "immich":
        integer(app["settings"]["web_port"], 1, 65535, "immich.web_port")
        filename = app["settings"]["config_file"]
        if filename is not None:
            from .config_directory import seed_name
            seed_name(filename)
            files = (app.get("seed") or {}).get("files", {})
            if filename not in files:
                raise ValueError("Immich config_file must name a JSON file in its seed")
            try:
                value = json.loads(base64.b64decode(files[filename], validate=True))
            except (ValueError, TypeError, UnicodeError):
                raise ValueError("Immich config_file must contain valid JSON") from None
            if not isinstance(value, dict):
                raise ValueError("Immich config_file must contain a JSON object")
    if kind == "openwisp":
        settings = app["settings"]
        integer(settings["web_port"], 1, 65535, "openwisp.web_port")
        domain = line(settings["domain"], "openwisp.domain")
        if len(domain) > 249 or domain == "home.arpa" or not re.fullmatch(
            r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?", domain
        ):
            raise ValueError("OpenWISP domain must be a lowercase DNS name such as openwisp.home.arpa")
        repository = settings["release_repository"]
        if repository is not None and not re.fullmatch(
            r"[a-z0-9.-]+(?::[0-9]+)?(?:/[a-z0-9][a-z0-9._-]*)+",
            line(repository, "openwisp.release_repository"),
        ):
            raise ValueError("OpenWISP release_repository must be an untagged registry repository")
        settings["release_repository"] = repository or OPENWISP_RELEASE_REPOSITORY
        published_image = image_references(app)["server"]
        if app["image"] not in (base["image"], published_image) or app["environment"] or app["seed"] is not None:
            raise ValueError("OpenWISP uses managed ARM64 images and settings")
        app["image"] = published_image
        password = settings["admin_password"]
        if password is not None and len(line(password, "openwisp.admin_password")) < 12:
            raise ValueError("OpenWISP admin_password must contain at least 12 characters")
    if kind == "transmission":
        settings = app["settings"]
        integer(settings["web_port"], 1, 65535, "transmission.web_port")
        if app["enabled"] and app["bulk_pool"] is None:
            raise ValueError("Transmission requires an NVMe or USB bulk pool")
        if not re.fullmatch(r"[a-zA-Z0-9_.-]+", line(settings["rpc_username"], "transmission.rpc_username")):
            raise ValueError("Invalid Transmission RPC username")
        password = settings["rpc_password"]
        if password is not None and (len(line(password, "transmission.rpc_password")) < 12 or password.startswith("{")):
            raise ValueError("Transmission RPC passwords need at least 12 characters and cannot start with {")
        if app["seed"] is not None:
            raise ValueError("Transmission initialization uses settings")
    if kind == "opencloud":
        s = app["settings"]
        integer(s["web_port"], 1, 65535, "opencloud.web_port")
        for key in ("proxy_tls", "insecure"):
            if type(s[key]) is not bool:
                raise ValueError(f"opencloud.{key} must be boolean")
        if s["server_url"] is not None:
            parsed = url(s["server_url"], "opencloud.server_url", https=True)
            if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*(?::[0-9]+)?", parsed.netloc)
                    or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
                raise ValueError("opencloud.server_url requires a hostname/IPv4 HTTPS URL without a path")
            if parsed.port is not None:
                integer(parsed.port, 1, 65535, "opencloud.server_url port")
        if not s["proxy_tls"] and s["server_url"] is None:
            raise ValueError("OpenCloud without proxy_tls requires an explicit HTTPS server_url for the reverse proxy")
        if s["proxy_tls"] and not s["insecure"]:
            raise ValueError("OpenCloud's generated certificate requires insecure; use a trusted HTTPS reverse proxy otherwise")
        if s["admin_password"] is not None and len(line(s["admin_password"], "opencloud.admin_password")) < 12:
            raise ValueError("OpenCloud admin_password must contain at least 12 characters")
        if app["seed"] is not None:
            raise ValueError("OpenCloud initialization uses settings, not partial configuration/data seeds")
    if kind == "pihole":
        p = app["settings"]
        if len(line(p["admin_password"], "Pi-hole admin_password")) < 12:
            raise ValueError("Pi-hole admin_password must contain at least 12 characters")
        integer(p["web_port"], 1, 65535, "web_port")
        ip_list(p["upstream_dns"], "upstream_dns")
        if p["conditional_forwarding"] is not None:
            p["conditional_forwarding"] = conditional_forwarding(p["conditional_forwarding"])
        for key in ("dnssec", "domain_needed"):
            if type(p[key]) is not bool:
                raise ValueError(f"pihole.{key} must be boolean")
        integer(p["cache_optimizer"], -1, 86400, "pihole.cache_optimizer")
        integer(p["web_session_timeout"], 1, 31536000, "pihole.web_session_timeout")
        if p["adlists"] is not None:
            strings(p["adlists"], "adlists")
            for item in p["adlists"]:
                url(item, "adlist", https=True)
        strings(p["local_records"], "local_records")
        for record in p["local_records"]:
            fields = record.split()
            if len(fields) < 2:
                raise ValueError("local_records require IP HOSTNAME [HOSTNAME ...]")
            ipaddress.ip_address(fields[0])
            if any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", host) or host.lower().rstrip(".") == "home-stack-health.test" for host in fields[1:]):
                raise ValueError("Invalid/reserved local record hostname")
    if kind == "container":
        h = app["health"]
        if not isinstance(h, dict):
            raise ValueError("health must be an object")
        if h.get("kind") == "http" and set(h) == {"kind", "url"}:
            parsed = url(h["url"], "health")
            if parsed.hostname != "127.0.0.1":
                raise ValueError("HTTP health must check 127.0.0.1 on a host-accessible port")
        elif h.get("kind") == "tcp" and set(h) == {"kind", "port"}:
            integer(h["port"], 1, 65535, "health.port")
        else:
            raise ValueError("Generic container requires HTTP url or TCP port health check")
    if app["kind"] == "mosquitto":
        users = app["settings"]["users"]
        if not isinstance(users, list) or not users:
            raise ValueError("Mosquitto requires at least one password-authenticated user")
        names = set()
        for user in users:
            if not isinstance(user, dict) or set(user) != {"username", "password"}:
                raise ValueError("Mosquitto users require username and password")
            name = line(user["username"], "MQTT username")
            line(user["password"], "MQTT password")
            if name in names or ":" in name:
                raise ValueError("MQTT usernames must be unique and passwords nonempty")
            names.add(name)
    if app["seed"] is not None:
        from .config_directory import seed_files
        seed_files(Path.cwd(), app["seed"])
    if app["setup"] is not None:
        if kind != "homeassistant":
            raise ValueError("Only Home Assistant supports setup")
        validate_setup(app["setup"])
        automation = app["setup"].get("automations")
        if automation and automation["source"] not in (app.get("seed") or {}).get("files", {}):
            raise ValueError("Automation activation source is missing from the seed")
    return app


def load(path=None, overrides=()):
    raw = json.loads(path.read_text()) if path else {}
    if not isinstance(raw, dict):
        raise ValueError("Configuration must be an object")
    for override in overrides:
        key, sep, value = override.partition("=")
        if not sep:
            raise ValueError("Override must be KEY=JSON")
        node = raw
        parts = key.split(".")
        for part in parts[:-1]:
            node = node.setdefault(part, {})
            if not isinstance(node, dict):
                raise ValueError("Override path must traverse objects")
        node[parts[-1]] = json.loads(value)
    raw = expand(raw, path.parent if path else Path.cwd())
    config = merge(DEFAULTS, raw)
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", line(config["hostname"], "hostname")):
        raise ValueError("Invalid hostname")
    domain = config["domain"]
    if domain is not None:
        line(domain, "domain")
        if "." not in domain or domain == "home.arpa" or domain.endswith((".home.arpa", ".local", ".localhost", ".internal")):
            raise ValueError("domain must be a publicly registered DNS suffix")
        if dashboard_origin("https://dashboard." + domain).hostname != "dashboard." + domain:
            raise ValueError("domain must only contain DNS labels")
    try:
        ZoneInfo(line(config["timezone"], "timezone"))
    except (ValueError, ZoneInfoNotFoundError) as error:
        raise ValueError("Unknown IANA timezone") from error
    integer(config["image_size_mib"], 16384, 1048576, "image_size_mib")
    storage = config["storage"]
    integer(storage["nvme_bulk_mib"], 0, config["image_size_mib"] - 16384, "storage.nvme_bulk_mib")
    if 0 < storage["nvme_bulk_mib"] < 512:
        raise ValueError("The NVMe bulk partition must be at least 512 MiB")
    if storage["usb_uuid"] is not None and not re.fullmatch(UUID_RE, line(storage["usb_uuid"], "storage.usb_uuid")):
        raise ValueError("storage.usb_uuid must be the Btrfs filesystem UUID")
    strings(config["ssh_authorized_keys"], "ssh_authorized_keys")
    for key in config["ssh_authorized_keys"]:
        if not re.fullmatch(r"(?:ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(?:256|384|521)) [A-Za-z0-9+/]+={0,3}(?: .*)?", key):
            raise ValueError("Expected an OpenSSH public key without options")
    n = config["network"]
    if n["interface"] is not None and not re.fullmatch(r"[A-Za-z0-9_.-]{1,15}", line(n["interface"], "interface")):
        raise ValueError("Invalid interface")
    if (n["address"] is None) != (n["gateway"] is None):
        raise ValueError("Static address and gateway must be specified together")
    if n["address"] is not None:
        interface = ipaddress.IPv4Interface(n["address"])
        gateway = ipaddress.IPv4Address(n["gateway"])
        if gateway not in interface.network or gateway == interface.ip:
            raise ValueError("Gateway must be a different address in the local subnet")
    ip_list(n["host_dns"], "host_dns")
    if n["address"] and str(interface.ip) in n["host_dns"]:
        raise ValueError("Host DNS must not depend on this Pi")
    if config["logging"]["storage"] not in ("volatile", "none") or config["logging"]["max_level"] not in ("emerg", "alert", "crit", "err", "warning", "notice", "info", "debug"):
        raise ValueError("Invalid logging policy")
    u = config["updates"]
    for key in ("container_calendar", "os_calendar"):
        if u[key] is not None:
            line(u[key], key)
            if "%" in u[key]:
                raise ValueError("Calendar cannot contain systemd specifiers")
    for key, low, high in (("random_delay_seconds", 0, 86400), ("health_timeout_seconds", 30, 3600),
                           ("health_successes", 1, 20), ("retry_failed_after_hours", 1, 8760)):
        integer(u[key], low, high, key)
    if config["notifications"]["webhook_url"]:
        url(config["notifications"]["webhook_url"], "webhook", https=True)
    elif config["notifications"]["webhook_url"] is not None:
        raise ValueError("webhook_url must be an HTTPS URL or null")
    if not isinstance(config["apps"], list) or not config["apps"]:
        raise ValueError("apps must be a nonempty array")
    config["apps"] = [app_config(app) for app in config["apps"]]
    dashboard = config["dashboard"] = dashboard_config(config["dashboard"], n, domain, config["apps"])
    hosts = (dashboard or {}).get("proxy", {}).get("hosts", {})
    for app in config["apps"]:
        if app["name"] not in hosts:
            continue
        host = hosts[app["name"]][0]
        if app["kind"] == "opencloud":
            canonical = "https://" + host
            if (app["settings"]["server_url"] or canonical).rstrip("/") != canonical:
                raise ValueError("OpenCloud server_url must match its gateway subdomain")
            app["settings"]["server_url"] = canonical
        elif app["kind"] == "openwisp":
            app["settings"]["domain"] = host
    validate_pxe_fleet(config["pxe_fleet"], config)
    transmission_apps = {app["name"] for app in config["apps"] if app["enabled"] and app["kind"] == "transmission"}
    names, deployments, presets, ports = set(), set(), set(), set()
    fleet = config["pxe_fleet"]
    pxe_ports = set(fleet_ports(fleet["config"], thermostat=fleet["thermostat"] is not None)) if fleet else set()
    ports.update(pxe_ports)
    dashboard_ports = {(dashboard["port"], "tcp")} if dashboard else set()
    if dashboard and "proxy" in dashboard:
        for port in (*proxy_listeners(dashboard), dashboard["proxy"]["setup_port"]):
            if (port, "tcp") in dashboard_ports:
                raise ValueError("Conflicting dashboard proxy host port")
            dashboard_ports.add((port, "tcp"))
    if dashboard_ports & ports or (config["ssh_authorized_keys"] and (22, "tcp") in dashboard_ports):
        raise ValueError("Conflicting dashboard host port")
    ports.update(dashboard_ports)
    for app in config["apps"]:
        if app["name"] in names:
            raise ValueError("App names must be unique")
        names.add(app["name"])
        if not app["enabled"]:
            continue
        kind = app["kind"]
        used_pools = [app["bulk_pool"]] if app["bulk_pool"] else []
        if kind == "jellyfin":
            used_pools.extend(pool for pool, folder in app["settings"]["media"].items() if folder is not None)
            source = app["settings"]["transmission"]
            if source is not None and source not in transmission_apps:
                raise ValueError("jellyfin.transmission must name an enabled Transmission app")
        for pool in used_pools:
            if not storage["nvme_bulk_mib" if pool == "nvme" else "usb_uuid"]:
                raise ValueError(f"{app['name']} references an unconfigured {pool} bulk pool")
        for component in image_references(app):
            name = deployment_name(app, component)
            if name in deployments:
                raise ValueError("App names conflict with a managed dependency container")
            deployments.add(name)
        if kind != "container":
            if kind in presets:
                raise ValueError("Only one enabled instance of each preset is supported")
            presets.add(kind)
        bindings = app["ports"]
        if kind == "pihole":
            bindings = ["53:53/tcp", "53:53/udp", f"{app['settings']['web_port']}:80/tcp"]
        if kind == "mosquitto":
            bindings = ["1883:1883/tcp"]
        if kind == "homeassistant":
            bindings = ["8123:8123/tcp"]
        if kind == "immich":
            bindings = [f"{app['settings']['web_port']}:2283/tcp"]
        if kind == "opencloud":
            bindings = [f"{app['settings']['web_port']}:9200/tcp"]
        if kind == "openwisp":
            bindings = [f"{app['settings']['web_port']}:443/tcp"]
        if kind == "transmission":
            bindings = transmission_ports(app)
        if kind == "jellyfin":
            bindings = jellyfin_ports(app)
        if kind == "container" and app["network"] == "host" and (pxe_ports or dashboard_ports):
            health = app["health"]
            if health["kind"] == "http":
                parsed = urlsplit(health["url"])
                port = parsed.port or (443 if parsed.scheme == "https" else 80)
            else:
                port = health["port"]
            if (port, "tcp") in (pxe_ports | dashboard_ports):
                raise ValueError("Conflicting host port")
        for binding in bindings:
            host, _, protocol = re.split(r"[:/]", binding)
            pair = (int(host), protocol)
            if pair in ports or (config["ssh_authorized_keys"] and pair == (22, "tcp")):
                raise ValueError("Conflicting host port")
            ports.add(pair)
    if not any(app["enabled"] for app in config["apps"]):
        raise ValueError("At least one app must be enabled")
    return config
