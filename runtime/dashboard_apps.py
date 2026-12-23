"""Owner-editable application settings. Never send raw appliance configuration to the browser."""
import re
import secrets
from urllib.parse import urlsplit

if __package__:
    from .applications import COMMON, health_port, host_bindings, validate_application
    from .images import deployment_name, image_references
    from .controller import command
    from .storage import POOL_UUID_KEYS, Storage, StorageUnavailable, child_path
    from .web import web_endpoints
else:
    from applications import COMMON, health_port, host_bindings, validate_application
    from images import deployment_name, image_references
    from controller import command
    from storage import POOL_UUID_KEYS, Storage, StorageUnavailable, child_path
    from web import web_endpoints


RUNTIME_FIELDS = ("settings", "environment", "ports", "data_path", "health")
DNS_OPTIONS = {"dnssec", "domain_needed", "upstream_dns", "cache_optimizer", "web_session_timeout"}


class StaleSettings(ValueError):
    pass


def editable(app):
    keys = {"auto_update"}
    if not app["privileged"] and app["kind"] != "openwisp":
        keys.add("environment")
    if app["kind"] == "pihole" and not app["settings"].get("seed_preferences"):
        keys.add("dns")
    if app["kind"] == "jellyfin":
        keys.add("media")
    if app["kind"] == "container" and app["network"] == "bridge" and not app["privileged"]:
        keys.update(("image", "data_path", "ports", "health"))
    return keys


def describe(app):
    result = {k: app[k] for k in ("name", "kind", "auto_update", "image", "network", "bulk_pool", "privileged")}
    result.update(revision=app.get("revision", "provisioned"), ports=host_bindings(app),
                  environment=sorted(app["environment"]), editable=sorted(editable(app)))
    if app["kind"] == "container":
        result.update(health=app["health"], data_path=app["data_path"])
    if app["kind"] == "pihole" and not app["settings"].get("seed_preferences"):
        result["dns"] = {k: app["settings"][k] for k in DNS_OPTIONS}
    if app["kind"] == "jellyfin":
        result["media"] = app["settings"]["media"]
        result["transmission"] = app["settings"]["transmission"]
    return result


def pools(config):
    return [name for name, key in POOL_UUID_KEYS.items() if config["storage"].get(key)]


def reserved_ports(config, settings):
    ports = {(22, "tcp"), (settings["port"], "tcp")}
    proxy = settings.get("proxy")
    if proxy:
        for port in (443, proxy["http_port"], proxy["setup_port"], proxy.get("wan_port"),
                     80 if "hosts" in proxy else urlsplit(settings["origin"]).port):
            if port:
                ports.add((port, "tcp"))
    if settings.get("fleet"):
        ports.update({(69, "udp"), (2049, "tcp"), (8099, "tcp"), (8100, "tcp")})
        ports.update(map(tuple, config.get("fleet_ports", [])))
    return ports


def bindings(app):
    for binding in host_bindings(app):
        host, _, protocol = re.split(r"[:/]", binding)
        yield int(host), protocol


def validate_ports(config, settings, app, original):
    taken = reserved_ports(config, settings)
    for other in config["apps"]:
        if other["enabled"] and other is not original:
            taken.update(bindings(other))
            if "restore_settings" in other:
                taken.update(bindings({**other, **other["restore_settings"]}))
            if other["kind"] == "homeassistant":
                taken.update({(5353, "udp"), (1900, "udp")})
    old = set(bindings(original)) if original else set()
    ports = set()
    if len(app["ports"]) > 32:
        raise ValueError("Specify at most 32 published ports.")
    for pair in bindings(app):
        port, protocol = pair
        if pair in ports or pair not in old and (port < 1024 or pair in taken):
            raise ValueError(f"Host port {port}/{protocol} is reserved or already in use.")
        ports.add(pair)
    if (health_port(app["health"]), "tcp") not in ports:
        raise ValueError("Health checks must use a published host TCP port on this application.")
    if original and settings.get("proxy") and web_endpoints([original]) != web_endpoints([app]):
        raise ValueError("Keep the web protocol and host port fixed on a gateway. Reprovision to change the endpoint.")


def change(config, settings, data, root):
    """Produce a candidate configuration and the controller job needed to apply it."""
    if not isinstance(data, dict) or set(data) != {"name", "revision", "changes"}:
        raise ValueError("Expected an application name, revision and settings.")
    name, changes = data["name"], data["changes"]
    if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,39}", name):
        raise ValueError("Use a lowercase application name of up to 40 letters, numbers and hyphens.")
    original = next((a for a in config["apps"] if a["name"] == name), None)
    if data["revision"] is None:
        if original or (root / name).exists() or (root / name).is_symlink() or any(
                name == deployment_name(a, role) for a in config["apps"] for role in image_references(a)):
            raise ValueError("This name already belongs to an application, component or data directory.")
        app = dict(COMMON, name=name)
        allowed = editable(app) | {"bulk_pool"}
    else:
        if not original or not original["enabled"] or data["revision"] != original.get("revision", "provisioned"):
            raise StaleSettings("Application settings changed. Refresh and reopen the editor.")
        app = original.copy()
        allowed = editable(app)
    if not isinstance(changes, dict) or changes.keys() - allowed:
        raise ValueError("Unsupported application setting.")
    app.update({k: v for k, v in changes.items() if k not in ("environment", "dns", "media")})
    if "environment" in changes:
        env = app["environment"].copy()
        if not isinstance(changes["environment"], dict):
            raise ValueError("Environment changes must map names to strings or null.")
        for key, value in changes["environment"].items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
        app["environment"] = env
    if "dns" in changes:
        dns = changes["dns"]
        if not isinstance(dns, dict) or dns.keys() - DNS_OPTIONS:
            raise ValueError("Unsupported DNS setting.")
        app["settings"] = {**app["settings"], **dns}
    if "media" in changes:
        media = changes["media"]
        if not isinstance(media, dict) or media.keys() - set(pools(config)):
            raise ValueError("Use configured pools for media directories.")
        app["settings"] = dict(app["settings"], media={**app["settings"]["media"], **media})
    validate_application(app)
    if "media" in changes:
        storage = Storage(config["storage"], command)
        for pool, folder in changes["media"].items():
            if folder is not None and folder != original["settings"]["media"][pool]:
                try:
                    if not child_path(storage.path(pool), folder).is_dir():
                        raise ValueError("Choose an existing library directory on the selected pool.")
                except StorageUnavailable as error:
                    raise ValueError("The library is unavailable or outside the managed pool.") from error
    if app["bulk_pool"] and app["bulk_pool"] not in pools(config):
        raise ValueError("Choose a configured bulk pool.")
    if not original or app["ports"] != original["ports"] or app["health"] != original["health"]:
        validate_ports(config, settings, app, original)
    if original == app:
        return config, None
    # The controller recreates an existing container only for runtime changes.
    job = None
    app["revision"] = secrets.token_hex(16)
    if not original or any(app[k] != original[k] for k in RUNTIME_FIELDS):
        if original:
            # Multiple edits while stopped must retain the last applied configuration.
            app.setdefault("restore_settings", {k: original.get(k) for k in (*RUNTIME_FIELDS, "settings_revision")})
        app["settings_revision"] = app["revision"]
        job = "restart" if original else "start"
    if original and original["image"] != app["image"]:
        if job and (root / name / "state.json").exists():
            raise ValueError("Change the image separately from the container settings.")
        job = "update"
    apps = [app if a is original else a for a in config["apps"]]
    if not original:
        apps.append(app)
    return dict(config, apps=apps), job
