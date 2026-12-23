"""Application contracts shared by provisioning and the standalone appliance."""
import ipaddress
from pathlib import PurePosixPath
import re
from urllib.parse import urlsplit

if __package__:
    from .images import image_references, jellyfin_ports, transmission_ports
    from .storage import POOL_UUID_KEYS
else:
    from images import image_references, jellyfin_ports, transmission_ports
    from storage import POOL_UUID_KEYS

COMMON = {"name": "", "kind": "container", "enabled": True, "auto_update": True,
          "image": "", "environment": {}, "ports": [], "network": "bridge",
          "data_path": "/data", "privileged": False, "health": {}, "settings": {},
          "bulk_pool": None, "seed": None, "setup": None}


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


def validate_application(app):
    kind = app["kind"]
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
    if (len(path.parts) < 2 or path.anchor != "/" or ".." in path.parts
            or any(c in str(path) for c in ":, ")):
        raise ValueError("data_path must be a container directory")
    if app["bulk_pool"] is not None:
        if kind not in ("container", "immich", "opencloud", "transmission") or app["bulk_pool"] not in tuple(POOL_UUID_KEYS):
            raise ValueError("bulk_pool must select nvme or usb for a generic container, Immich, OpenCloud or Transmission")
        if kind == "container" and path.parts[1] == "bulk":
            raise ValueError("A generic app's data_path must be separate from its /bulk mount")
    if kind == "jellyfin":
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
    if kind == "pihole":
        p = app["settings"]
        ip_list(p["upstream_dns"], "upstream_dns")
        for key in ("dnssec", "domain_needed"):
            if type(p[key]) is not bool:
                raise ValueError(f"pihole.{key} must be boolean")
        integer(p["cache_optimizer"], -1, 86400, "pihole.cache_optimizer")
        integer(p["web_session_timeout"], 1, 31536000, "pihole.web_session_timeout")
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
    if kind == "container":
        h = app["health"]
        if not isinstance(h, dict):
            raise ValueError("health must be an object")
        if h.get("kind") == "http" and set(h) == {"kind", "url"}:
            parsed = url(h["url"], "health")
            if parsed.hostname != "127.0.0.1" or not health_port(h):
                raise ValueError("HTTP health must check 127.0.0.1 on a host-accessible port")
        elif h.get("kind") == "tcp" and set(h) == {"kind", "port"}:
            integer(h["port"], 1, 65535, "health.port")
        else:
            raise ValueError("Generic container requires HTTP url or TCP port health check")


def host_bindings(app):
    kind = app["kind"]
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
    if kind == "container" and app["network"] == "host":
        port = health_port(app["health"])
        return [f"{port}:{port}/tcp"]
    return bindings


def health_port(health):
    if health["kind"] == "tcp":
        return health["port"]
    parsed = urlsplit(health["url"])
    return parsed.port if parsed.port is not None else (443 if parsed.scheme == "https" else 80)


def pihole_preferences(settings):
    dns = {"upstreams": settings["upstream_dns"], "dnssec": settings["dnssec"],
           "domainNeeded": settings["domain_needed"], "hosts": settings["local_records"]}
    if forwarding := settings["conditional_forwarding"]:
        servers = [f"true,{network},{forwarding['server']}" for network in forwarding["networks"]]
        servers[0] += "," + forwarding["domain"]
        dns["revServers"] = servers
    return {"dns": dns, "dns.cache": {"optimizer": settings["cache_optimizer"]},
            "webserver.session": {"timeout": settings["web_session_timeout"]}}


def environment(config, app):
    env = dict(app["environment"], TZ=config["timezone"])
    if app["kind"] == "pihole":
        p = app["settings"]
        # Old appliances rely on these overrides. Removing them resets FTL settings.
        if not p.get("seed_preferences"):
            env["FTLCONF_webserver_api_password"] = p["admin_password"]
            for section, fields in pihole_preferences(p).items():
                for key, value in fields.items():
                    if key == "hosts":
                        value = ["192.0.2.1 home-stack-health.test", *value]
                    name = "FTLCONF_" + section.replace(".", "_") + "_" + key
                    env[name] = ";".join(value) if isinstance(value, list) else str(value).lower()
        env.update({
            "FTLCONF_webserver_port": "80", "FTLCONF_dns_listeningMode": "ALL",
            "FTLCONF_dns_queryLogging": "false", "FTLCONF_misc_privacylevel": "3",
            "FTLCONF_database_maxDBdays": "0", "FTLCONF_database_DBimport": "false",
            "FTLCONF_database_forceDisk": "false", "FTLCONF_files_database": "/dev/shm/pihole-FTL.db",
            "FTLCONF_webserver_session_restore": "false", "TAIL_FTL_LOG": "0",
            "FTLCONF_ntp_ipv4_active": "false", "FTLCONF_ntp_ipv6_active": "false",
            "FTLCONF_ntp_sync_active": "false",
        })
        dnsmasq_lines = ["hostsdir=/run/home-stack-dns"] if "gateway_dns_names" in config else []
        if p.get("seed_preferences"):
            dnsmasq_lines.append("host-record=home-stack-health.test,192.0.2.1")
        forwarding = p["conditional_forwarding"]
        if forwarding and p["dnssec"] and forwarding.get("unsigned_local_zone", False):
            dnsmasq_lines.append("trust-anchor=" + forwarding["domain"])
        if dnsmasq_lines:
            env["FTLCONF_misc_dnsmasq_lines"] = ";".join(dnsmasq_lines)
    if app["kind"] == "immich":
        env.update(DB_HOSTNAME="database", DB_PORT="5432", DB_USERNAME="postgres",
                   DB_DATABASE_NAME="immich", REDIS_HOSTNAME="redis", REDIS_PORT="6379")
        if app["settings"]["config_file"] is not None:
            env["IMMICH_CONFIG_FILE"] = "/config/" + app["settings"]["config_file"]
    if app["kind"] == "opencloud":
        env.update(OC_CONFIG_DIR="/etc/opencloud", OC_BASE_DATA_PATH="/var/lib/opencloud",
                   PROXY_HTTP_ADDR="0.0.0.0:9200", IDM_CREATE_DEMO_USERS="false",
                   PROXY_TLS=str(app["settings"]["proxy_tls"]).lower(),
                   OC_INSECURE=str(app["settings"]["insecure"]).lower())
        env.setdefault("OC_LOG_LEVEL", "error")
    return env


def environment_files(config, app):
    values = {app["name"]: environment(config, app)}
    if app["kind"] == "immich":
        worker = {key: value for key, value in app["environment"].items()
                  if key.startswith("MACHINE_LEARNING_") or key in ("IMMICH_LOG_LEVEL", "NO_COLOR")}
        values[app["name"] + "-machine-learning"] = dict(worker, TZ=config["timezone"])
    return {name + ".env": "".join(f"{k}={v}\n" for k, v in env.items()) for name, env in values.items()}
