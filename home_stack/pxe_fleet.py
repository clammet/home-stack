"""Build-time contracts for the PXE Fleet Quadlet and Pi thermostat."""
import json
import re
from shlex import quote

FLEET_IMAGE = "localhost/pxe-fleet:local"
FLEET_CONTROLLER_IMAGE = "ghcr.io/clammet/pxe-fleet:latest"
FLEET_ARCHIVE = "pxe-fleet.controller.tar"
FLEET_CONTROL_PORT = 8099
FLEET_RAM_HTTPS_PORT = 8100
THERMOSTAT_PACKAGE = "pxe-mqtt-thermostat"
THERMOSTAT_RELEASE_URL = "https://api.github.com/repos/clammet/pxe-mqtt-thermostat/releases/latest"
THERMOSTAT_RELEASE_ASSET = "pxe-mqtt-thermostat-alpine.tar.gz"
THERMOSTAT_ID = 2235


def serial_suffix(value):
    if not isinstance(value, str) or not re.fullmatch(r"(?:0x)?[a-fA-F0-9]{8,16}", value):
        raise ValueError("PXE Fleet serials must contain 8 to 16 hexadecimal digits")
    return value[-8:].lower()


def fleet_ports(spec, *, thermostat=False):
    clients = spec.get("clients", [])
    ports = [(69, "udp"), (spec.get("control_port", FLEET_CONTROL_PORT), "tcp")]
    if any("alpine" not in client for client in clients):
        ports.append((2049, "tcp"))
    if thermostat or any("alpine" in client for client in clients):
        ports.append((spec.get("ram_https_port", FLEET_RAM_HTTPS_PORT), "tcp"))
    return ports


def fleet_spec(config):
    fleet = config["pxe_fleet"]
    spec = fleet["config"]
    thermostat = fleet["thermostat"]
    if thermostat is None:
        return spec
    if thermostat["bundle_url"] is not None:
        bundle = {"url": thermostat["bundle_url"], "sha256": thermostat["bundle_sha256"]}
    else:
        bundle = {"release_url": thermostat["bundle_release_url"], "asset": thermostat["bundle_asset"]}
    client = {
        "serial": serial_suffix(thermostat["serial"]),
        "ip": thermostat["ip"],
        "hostname": thermostat["hostname"],
        "model": "pi2",
        "os_storage": "ram",
        "sd_updates": True,
        "ram_root_size": "256M",
        "ram_data_size": "8M",
        "alpine": {
            "packages": ["py3-paho-mqtt", "py3-pyserial"],
            "services": [THERMOSTAT_PACKAGE],
            "bundle": bundle,
            "appdata": {"name": THERMOSTAT_PACKAGE, "uid": THERMOSTAT_ID, "gid": THERMOSTAT_ID,
                        "groups": ["dialout"], "seed": ["config.toml"], "sync": ["settings.json"]},
        },
    }
    return {**spec, "clients": [*spec.get("clients", []), client]}


def thermostat_toml(config):
    fleet = config["pxe_fleet"]
    thermostat = fleet["thermostat"]
    broker = next(app for app in config["apps"] if app["enabled"] and app["kind"] == "mosquitto")
    username = thermostat["mqtt_username"]
    password = next(user["password"] for user in broker["settings"]["users"] if user["username"] == username)
    device = {key: thermostat[key] for key in ("device_id", "name", "serial_device")}
    device["timezone"] = config["timezone"]
    mqtt = {"host": fleet["config"]["server_ip"], "port": 1883, "username": username,
            "password": password, "tls": False}
    # JSON's string escaping is also TOML basic string escaping for single-line text.
    def fields(values):
        return "".join(f"{key} = {json.dumps(value, ensure_ascii=False)}\n" for key, value in values.items())
    return fields(device) + "\n[mqtt]\n" + fields(mqtt)


# Keep the container contract aligned with PXE Fleet's deploy/pxe-fleet.container.
QUADLET = f"""[Unit]
Description=Raspberry Pi PXE Fleet
Wants=network-online.target
After=network-online.target
RequiresMountsFor=%S/pxe-fleet

[Container]
Image={FLEET_IMAGE}
ContainerName=pxe-fleet
Network=host
UserNS=host
PodmanArgs=--privileged --pull=never
Volume=%E/pxe-fleet/fleet.yaml:/config/fleet.yaml:ro
Volume=%S/pxe-fleet:/data/fleet
LogDriver=k8s-file
LogOpt=max-size=10mb
StopTimeout=25

[Service]
StateDirectory=pxe-fleet
StateDirectoryMode=0700
ExecStartPre=/bin/sh %E/pxe-fleet/load-image.sh
ExecStartPre=modprobe loop
ExecStartPre=-modprobe nfsd
Restart=on-failure
RestartSec=10s
TimeoutStartSec=15min
TimeoutStopSec=45s

[Install]
WantedBy=multi-user.target
"""


LOAD_IMAGE = f"""#!/bin/sh
set -eu
archive="$STATE_DIRECTORY/bootstrap.tar"
if [ -f "$archive" ]; then
    podman load --input "$archive"
    podman image exists {FLEET_IMAGE}
    rm -- "$archive"
fi
"""


def load_image_script(reference):
    if reference is None:
        return LOAD_IMAGE
    return LOAD_IMAGE + f"""
reference={quote(reference)}
config_file="$(dirname "$0")/fleet.yaml"
if candidate=$(timeout 60s podman pull --quiet --retry=0 --platform linux/arm64 "$reference") &&
    [ -n "$candidate" ] &&
    [ "$(podman image inspect --format '{{{{.Os}}}}/{{{{.Architecture}}}}' "$candidate")" = linux/arm64 ] &&
    timeout 30s podman run --rm --network=none --pull=never -i "$candidate" \
        python3 -m fleet.server --config /dev/stdin --validate < "$config_file" &&
    podman tag "$candidate" {FLEET_IMAGE}; then
    printf '%s\n' "Using PXE Fleet image from $reference"
else
    printf '%s\n' "Could not use PXE Fleet image from $reference. Trying the local controller image." >&2
    podman image exists {FLEET_IMAGE}
fi
"""
