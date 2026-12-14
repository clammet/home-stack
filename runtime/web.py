"""Host addresses and web endpoints shared by the controller and dashboard."""

import socket
from urllib.parse import urlsplit


def appliance_ipv4(network):
    if network["address"]:
        return network["address"].split("/")[0]
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.connect((network["host_dns"][0], 53))
        return sock.getsockname()[0]


def web_endpoints(apps):
    """Select enabled HTTP services that have a host-accessible endpoint."""
    endpoints = {}
    for app in apps:
        if not app["enabled"]:
            continue
        kind, settings = app["kind"], app["settings"]
        scheme = "http"
        if kind == "homeassistant":
            port = 8123
        elif kind == "container" and app["health"]["kind"] == "http":
            health = urlsplit(app["health"]["url"])
            scheme = health.scheme
            port = health.port or (443 if scheme == "https" else 80)
            if app["network"] == "bridge" and not any(
                    int(p.split(":")[0]) == port and p.endswith("/tcp") for p in app["ports"]):
                continue
        elif kind in ("immich", "pihole", "opencloud", "openwisp", "jellyfin", "transmission"):
            port = settings["web_port"]
            if kind == "openwisp" or (kind == "opencloud" and settings["proxy_tls"]):
                scheme = "https"
        else:
            continue
        endpoints[app["name"]] = (scheme, port)
    return endpoints
