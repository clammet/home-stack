"""Generate the first-boot Combustion seed and systemd services."""
import base64
from ipaddress import IPv4Address
import json
import os
from pathlib import Path
import shlex
import shutil
from .config import proxy_listeners
from .pxe_fleet import (FLEET_ARCHIVE, FLEET_IMAGE, THERMOSTAT_PACKAGE, THERMOSTAT_SERVER_IP, fleet_quadlet,
                        fleet_ports, fleet_spec, load_image_script, serial_suffix, thermostat_toml)
from . import runtime_bundle
from runtime.dashboard_config import TLS_CERTIFICATE, TLS_KEY
from runtime.gateway import hostnames
from runtime.images import deployment_name, image_references, jellyfin_ports, transmission_ports
from runtime.storage import POOL_ROOT, POOL_UUID_KEYS, mount_unit

RUNTIME = Path(__file__).resolve().parents[1] / "runtime" / "controller.py"


def write(root, name, content, mode=0o600):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    path.chmod(mode)


def environment(config, app):
    env = dict(app["environment"], TZ=config["timezone"])
    if app["kind"] == "pihole":
        p = app["settings"]
        env.update({
            "FTLCONF_webserver_api_password": p["admin_password"],
            "FTLCONF_webserver_port": "80", "FTLCONF_dns_listeningMode": "ALL",
            "FTLCONF_dns_upstreams": ";".join(p["upstream_dns"]),
            "FTLCONF_dns_dnssec": str(p["dnssec"]).lower(),
            "FTLCONF_dns_domainNeeded": str(p["domain_needed"]).lower(),
            "FTLCONF_dns_cache_optimizer": str(p["cache_optimizer"]),
            "FTLCONF_webserver_session_timeout": str(p["web_session_timeout"]),
            "FTLCONF_dns_hosts": ";".join(["192.0.2.1 home-stack-health.test"] + p["local_records"]),
            "FTLCONF_dns_queryLogging": "false", "FTLCONF_misc_privacylevel": "3",
            "FTLCONF_database_maxDBdays": "0", "FTLCONF_database_DBimport": "false",
            "FTLCONF_database_forceDisk": "false", "FTLCONF_files_database": "/dev/shm/pihole-FTL.db",
            "FTLCONF_webserver_session_restore": "false", "TAIL_FTL_LOG": "0",
            "FTLCONF_ntp_ipv4_active": "false", "FTLCONF_ntp_ipv6_active": "false",
            "FTLCONF_ntp_sync_active": "false",
        })
        dnsmasq_lines = ["hostsdir=/run/home-stack-dns"] if "gateway_dns_names" in config else []
        if forwarding := p.get("conditional_forwarding"):
            servers = [f"true,{network},{forwarding['server']}" for network in forwarding["networks"]]
            servers[0] += "," + forwarding["domain"]
            env["FTLCONF_dns_revServers"] = ";".join(servers)
            if p["dnssec"] and forwarding.get("unsigned_local_zone", False):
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


def timer(service, calendar, delay):
    return f"""[Unit]
Description=Scheduled {service}
[Timer]
OnCalendar={calendar}
RandomizedDelaySec={delay}
Persistent=true
Unit={service}.service
[Install]
WantedBy=timers.target
"""


def pxe_fleet_seed(config, payload, bundled):
    fleet = config["pxe_fleet"]
    write(payload, "fleet.yaml", json.dumps(fleet_spec(config), indent=2) + "\n")
    write(payload, "pxe-fleet.container", fleet_quadlet(fleet), 0o644)
    loader = load_image_script(fleet["controller_image"], dashboard=fleet["dashboard"])
    script = """install -d -m 700 /etc/pxe-fleet /var/lib/pxe-fleet
install -d -m 755 /etc/containers/systemd
install -m 644 payload/pxe-fleet.container /etc/containers/systemd/
install -m 600 payload/fleet.yaml /etc/pxe-fleet/
install -m 700 payload/pxe-fleet-load-image.sh /etc/home-stack/
"""
    if bundled:
        script += f"install -m 600 /run/home-stack-bootstrap/archives/{FLEET_ARCHIVE} /var/lib/pxe-fleet/bootstrap.tar\n"
    thermostat = fleet["thermostat"]
    if thermostat is not None and thermostat["serial"] is not None and thermostat["ip"] is not None:
        write(payload, "thermostat.toml", thermostat_toml(config))
        serial = serial_suffix(thermostat["serial"])
        if fleet["config"].get("server_ip") is None:
            script += "install -m 0600 payload/thermostat.toml /etc/home-stack/pxe-fleet-thermostat.toml\n"
            loader += thermostat_seed(serial, automatic=True)
        else:
            script += thermostat_seed(serial)
    write(payload, "pxe-fleet-load-image.sh", loader)
    return script


def thermostat_seed(serial, *, automatic=False):
    private = '"$STATE_DIRECTORY/private"' if automatic else '/var/lib/pxe-fleet/private'
    script = f"""private={private}
client_data="$private/{serial}"
thermostat_data="$client_data/{THERMOSTAT_PACKAGE}"
for path in "$private" "$client_data" "$thermostat_data" "$thermostat_data/config.toml"; do
    test ! -L "$path"
done
install -d -m 0700 "$private" "$client_data" "$thermostat_data"
"""
    if automatic:
        # Use Fleet's own resolver in the host network namespace, as the controller will.
        script += f"""if [ ! -e "$thermostat_data/config.toml" ]; then
    if fleet_ip=$(timeout 30s podman run --rm --network=host --pull=never -i {FLEET_IMAGE} \
        python3 -m fleet.server --config /dev/stdin --resolve-server-ip < "$1"); then
        case "$fleet_ip" in
            ''|*[!0-9.]*) printf '%s\\n' 'Invalid Fleet address for the thermostat seed.' >&2 ;;
            *)
                seed_config=$(mktemp "$thermostat_data/.home-stack-config.XXXXXX")
                sed 's/^host = "{THERMOSTAT_SERVER_IP}"$/host = "'"$fleet_ip"'"/' \
                    "$(dirname "$0")/pxe-fleet-thermostat.toml" > "$seed_config"
                mv -T "$seed_config" "$thermostat_data/config.toml"
                ;;
        esac
    fi
fi
"""
    else:
        script += """if [ ! -e "$thermostat_data/config.toml" ]; then
    seed_config=$(mktemp "$thermostat_data/.home-stack-config.XXXXXX")
    install -m 0600 payload/thermostat.toml "$seed_config"
    mv -T "$seed_config" "$thermostat_data/config.toml"
fi
"""
    return script


def storage_units(storage, units):
    for pool, key in POOL_UUID_KEYS.items():
        if storage.get(key):
            write(units, mount_unit(pool), f"""[Unit]
Description=Home Stack {pool} bulk storage
JobTimeoutSec=12s
[Mount]
What=/dev/disk/by-uuid/{storage[key]}
Where={POOL_ROOT / pool}
Type=btrfs
Options=rw,noatime,compress=zstd:1,nosuid,nodev,noexec,nofail
TimeoutSec=10s
DirectoryMode=0755
""", 0o644)
    if storage.get("usb_uuid"):
        unit = mount_unit("usb")
        write(units, "home-stack-usb-scrub.service", f"""[Unit]
Description=Check and scrub the USB mirror
Requires={unit}
After={unit}
[Service]
Type=oneshot
ExecStart=btrfs scrub start -B {POOL_ROOT / 'usb'}
TimeoutStartSec=infinity
""", 0o644)
        write(units, "home-stack-usb-scrub.timer",
              timer("home-stack-usb-scrub", "monthly", 3600), 0o644)


def proxy_seed(payload, units, subdomains=False):
    write(payload, "proxy.py", RUNTIME.with_name("proxy.py").read_text())
    write(payload, "gateway.py", RUNTIME.with_name("gateway.py").read_text())
    firewall = ("Requires=home-stack-gateway-firewall.service\nAfter=home-stack-gateway-firewall.service\n"
                if subdomains else "")
    if subdomains:
        write(units, "home-stack-gateway-firewall.service", """[Unit]
Description=Restrict direct access to Home Stack web ports
Before=home-stack.service home-stack-update.service podman-restart.service
[Service]
Type=oneshot
RemainAfterExit=yes
StateDirectory=home-stack-proxy
StateDirectoryMode=0755
ExecStart=python3 %E/home-stack/proxy.py firewall %E/home-stack-dashboard/settings.json
""", 0o644)
    write(units, "home-stack-proxy-policy.service", """[Unit]
Description=Prepare SELinux for the Home Stack web gateway
ConditionSecurity=selinux
[Service]
Type=oneshot
RemainAfterExit=yes
StateDirectory=home-stack-proxy
StateDirectoryMode=0755
ExecStart=python3 %E/home-stack/proxy.py policy %E/home-stack-dashboard/settings.json
ExecStart=chcon -R -t httpd_var_lib_t %S/home-stack-proxy
ExecStart=setsebool httpd_can_network_connect on
""", 0o644)
    write(units, "home-stack-proxy.service", f"""[Unit]
Description=Home Stack web gateway
Requires=home-stack-proxy-policy.service
After=network.target home-stack-proxy-policy.service
{firewall}StartLimitIntervalSec=0
[Service]
Type=exec
StateDirectory=home-stack-proxy
StateDirectoryMode=0755
ExecStartPre=python3 %E/home-stack/proxy.py prepare %E/home-stack-dashboard/settings.json
ExecStart=nginx -e stderr -p %S/home-stack-proxy/ -c nginx.conf -g 'daemon off;'
ExecReload=kill -HUP $MAINPID
Restart=on-failure
RestartSec=5
TimeoutStopSec=5
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
[Install]
WantedBy=multi-user.target
""", 0o644)
    write(units, "home-stack-certificate@.service", """[Unit]
Description=Home Stack Let's Encrypt %i
Wants=network-online.target home-stack-proxy.service
After=network-online.target home-stack-proxy.service
[Service]
Type=oneshot
ExecStart=python3 %E/home-stack/proxy.py %i %E/home-stack-dashboard/settings.json
TimeoutStartSec=6min
PrivateTmp=yes
ProtectHome=yes
""", 0o644)
    write(units, "home-stack-certificate@renew.timer",
          timer("home-stack-certificate@renew", "*-*-* 00,12:00:00", 3600), 0o644)
    etc = Path(os.sep) / "etc"
    return f"""systemctl mask nginx.service
install -m 600 payload/proxy.py payload/gateway.py {etc / 'home-stack'}/
"""


def dashboard_seed(settings, fleet, payload, units):
    dashboard = payload / "dashboard"
    for name in ("dashboard.py", "dashboard_config.py"):
        write(dashboard, name, RUNTIME.with_name(name).read_text(), 0o644)
    for name in ("index.html", "dashboard.css", "dashboard.js"):
        source = RUNTIME.parent / "dashboard_ui" / name
        write(dashboard, f"dashboard_ui/{name}", source.read_text(), 0o644)
    write(payload, "dashboard_ops.py", RUNTIME.with_name("dashboard_ops.py").read_text())
    write(payload, "runtime_update.py", RUNTIME.with_name("runtime_update.py").read_text())
    write(payload, "runtime_bundle.py", Path(runtime_bundle.__file__).read_text())
    write(units, runtime_bundle.UPDATE_UNIT, runtime_bundle.UPDATE_SERVICE, 0o644)
    config = dict(settings, fleet=fleet is not None, fleet_dashboard=bool(fleet and fleet["dashboard"]))
    tls = config["tls"]
    config["tls"] = tls is not None
    write(payload, "dashboard.json", json.dumps(config, indent=2) + "\n")
    if tls is not None:
        write(payload, TLS_CERTIFICATE, tls["certificate"].rstrip() + "\n")
        write(payload, TLS_KEY, tls["key"].rstrip() + "\n")
    users = 'u home-stack-dashboard - "Home Stack dashboard"\n'
    if settings.get("proxy"):
        users += 'u home-stack-proxy - "Home Stack nginx worker"\n'
    write(payload, "dashboard.sysusers", users, 0o644)
    bind_cap = "CAP_NET_BIND_SERVICE" if settings["port"] < 1024 else ""
    write(units, "home-stack-dashboard.service", f"""[Unit]
Description=Home Stack dashboard
Wants=network-online.target
Requires=home-stack-dashboard-ops.socket
After=network-online.target home-stack-dashboard-ops.socket
[Service]
User=home-stack-dashboard
Group=home-stack-dashboard
StateDirectory=home-stack-dashboard
StateDirectoryMode=0700
UMask=0077
ExecStart=python3 %E/home-stack-dashboard/dashboard.py %E/home-stack-dashboard/settings.json %S/home-stack-dashboard %t/home-stack-dashboard-ops.sock
Restart=on-failure
RestartSec=5
NoNewPrivileges=yes
CapabilityBoundingSet={bind_cap}
AmbientCapabilities={bind_cap}
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
RestrictAddressFamilies=AF_UNIX AF_INET
[Install]
WantedBy=multi-user.target
""", 0o644)
    write(units, "home-stack-dashboard-ops.socket", """[Unit]
Description=Home Stack dashboard operations socket
[Socket]
ListenStream=%t/home-stack-dashboard-ops.sock
Accept=yes
SocketGroup=home-stack-dashboard
SocketMode=0660
MaxConnections=8
RemoveOnStop=yes
""", 0o644)
    write(units, "home-stack-dashboard-ops@.service", """[Unit]
Description=Run a Home Stack dashboard operation
[Service]
Type=exec
ExecStart=python3 %E/home-stack/dashboard_ops.py %E/home-stack-dashboard/settings.json
StandardInput=socket
StandardOutput=socket
StandardError=journal
RuntimeMaxSec=40s
UMask=0077
""", 0o644)
    etc = Path(os.sep) / "etc"
    target = etc / "home-stack-dashboard"
    sysusers = etc / "sysusers.d" / "home-stack-dashboard.conf"
    tls_install = ""
    if tls is not None:
        tls_install = f"install -m 640 -g home-stack-dashboard payload/{TLS_CERTIFICATE} payload/{TLS_KEY} {target}/\n"
    return f"""install -D -m 644 payload/dashboard.sysusers {sysusers}
systemd-sysusers {sysusers}
install -d -m 755 {target}
cp -R payload/dashboard/. {target}/
for asset in payload/dashboard/*; do
    chmod -R a+rX "{target}/${{asset##*/}}"
done
install -m 640 -g home-stack-dashboard payload/dashboard.json {target}/settings.json
{tls_install}install -m 600 payload/dashboard_ops.py payload/runtime_update.py payload/runtime_bundle.py {etc / 'home-stack'}/
"""


def render(config, destination, *, nvme_uuid=None, bundled=True):
    root = Path(destination)
    root.mkdir(parents=True, mode=0o700)
    root.chmod(0o700)
    payload = root / "payload"
    apps = [a for a in config["apps"] if a["enabled"]]
    jellyfin = any(a["kind"] == "jellyfin" for a in apps)
    storage = dict(config.get("storage", {}), nvme_uuid=nvme_uuid)
    if bool(storage.get("nvme_bulk_mib")) != bool(nvme_uuid):
        raise ValueError("Rendering NVMe bulk storage requires its filesystem UUID")
    pxe_fleet = config.get("pxe_fleet")
    dashboard = config.get("dashboard")
    proxy = (dashboard or {}).get("proxy", {})
    subdomains = "hosts" in proxy
    n = config["network"]
    network = f"""[connection]
id=home-stack-wired
type=ethernet
autoconnect=true
autoconnect-priority=100
{('interface-name=' + n['interface']) if n['interface'] else ''}
[ipv4]
method={'manual' if n['address'] else 'auto'}
ignore-auto-dns=true
dns={';'.join(n['host_dns'])};
dns-priority=-100
"""
    if n["address"]:
        network += f"address1={n['address']},{n['gateway']}\n"
    if config.get("domain"):
        network += f"dns-search={config['domain']};\n"
    network += "[ipv6]\nmethod=disabled\n"
    runtime_config = {key: value for key, value in config.items() if key not in ("pxe_fleet", "dashboard")}
    runtime_config["storage"] = storage
    if subdomains:
        runtime_config["gateway_hosts"] = proxy["hosts"]
        runtime_config["gateway_dns_names"] = hostnames(dashboard)
    write(payload, "config.json", json.dumps(runtime_config, indent=2) + "\n")
    for app in apps:
        write(payload, app["name"] + ".env", "".join(f"{k}={v}\n" for k, v in environment(runtime_config, app).items()))
        if app["kind"] == "immich":
            worker_env = {key: value for key, value in app["environment"].items()
                          if key.startswith("MACHINE_LEARNING_") or key in ("IMMICH_LOG_LEVEL", "NO_COLOR")}
            worker_env["TZ"] = config["timezone"]
            write(payload, app["name"] + "-machine-learning.env", "".join(f"{k}={v}\n" for k, v in worker_env.items()))
    shutil.copyfile(RUNTIME, payload / "controller.py")
    shutil.copyfile(RUNTIME.with_name("ha_setup.py"), payload / "ha_setup.py")
    shutil.copyfile(RUNTIME.with_name("images.py"), payload / "images.py")
    shutil.copyfile(RUNTIME.with_name("storage.py"), payload / "storage.py")
    shutil.copyfile(RUNTIME.with_name("web.py"), payload / "web.py")
    if jellyfin:
        for name in ("ffmpeg", "ffprobe"):
            write(payload, f"jellyfin/{name}", (RUNTIME.parent / "jellyfin" / name).read_text(), 0o755)
    write(payload, "authorized_keys", "\n".join(config["ssh_authorized_keys"]) + "\n")
    write(payload, "journald.conf", f"""[Journal]
Storage={config['logging']['storage']}
MaxLevelStore={config['logging']['max_level']}
RuntimeMaxUse=16M
ForwardToSyslog=no
ForwardToKMsg=no
ForwardToConsole=no
ForwardToWall=no
""", 0o644)
    units = payload / "units"
    storage_units(storage, units)
    firewall = ("Requires=home-stack-gateway-firewall.service\nAfter=home-stack-gateway-firewall.service\n"
                if subdomains else "")
    if subdomains:
        write(payload, "podman-gateway.conf", "[Unit]\n" + firewall, 0o644)
    for name, contents in runtime_bundle.controller_units(subdomains).items():
        write(units, name, contents, 0o644)
    write(units, "home-stack.timer", """[Unit]
Description=Recover applications and retry problem notifications
[Timer]
OnBootSec=5min
OnUnitInactiveSec=5min
Unit=home-stack.service
[Install]
WantedBy=timers.target
""", 0o644)
    enabled = ["home-stack.service", "home-stack.timer"]
    if storage.get("usb_uuid"):
        enabled.append("home-stack-usb-scrub.timer")
    for key, service in (("container_calendar", "home-stack-update"), ("os_calendar", "home-stack-os-update")):
        if config["updates"][key]:
            write(units, service + ".timer", timer(service, config["updates"][key], config["updates"]["random_delay_seconds"]), 0o644)
            enabled.append(service + ".timer")
    dashboard_install = ""
    if dashboard:
        dashboard_install = dashboard_seed(dashboard, pxe_fleet, payload, units)
        enabled.append("home-stack-dashboard.service")
        if dashboard.get("proxy"):
            dashboard_install += proxy_seed(payload, units, subdomains)
            enabled.extend(["home-stack-proxy.service", "home-stack-certificate@renew.timer"])
    encoded = base64.b64encode(network.encode()).decode()
    packages = "podman python3 health-checker curl bluez"
    if any(a["kind"] in ("immich", "opencloud", "jellyfin", "openwisp", "transmission") for a in apps):
        packages += " netavark aardvark-dns"
    if any(a["kind"] == "openwisp" for a in apps):
        packages += " openssl"
    if nvme_uuid or storage.get("usb_uuid"):
        packages += " btrfsprogs util-linux"
    if dashboard:
        crypto_version = 42 if dashboard.get("proxy") else 40
        packages += f" 'python3dist(cryptography) >= {crypto_version}' iproute2 procps"
        if dashboard.get("proxy"):
            packages += " nginx certbot policycoreutils policycoreutils-python-utils"
        if subdomains:
            packages += " nftables openssl"
        if not (nvme_uuid or storage.get("usb_uuid")):
            packages += " util-linux"
    jellyfin_install = ("install -d -m 755 /etc/home-stack/jellyfin\n"
                        "install -m 755 payload/jellyfin/* /etc/home-stack/jellyfin/\n") if jellyfin else ""
    script = f"""#!/bin/bash
# combustion: network prepare
set -euo pipefail
umask 077
mkdir -p /etc/NetworkManager/system-connections
printf '%s' '{encoded}' | base64 -d > /etc/NetworkManager/system-connections/home-stack.nmconnection
chmod 600 /etc/NetworkManager/system-connections/home-stack.nmconnection
if [ "${{1-}}" = --prepare ]; then exit 0; fi

zypper --non-interactive install --no-recommends {packages}
# Persistent subvolumes must be mounted inside the first-boot transaction.
mountpoint -q /var || mount /var
mountpoint -q /usr/local || mount /usr/local
install -d -m 700 /etc/home-stack /var/lib/home-stack
install -m 600 payload/config.json payload/*.env /etc/home-stack/
install -m 644 payload/controller.py payload/ha_setup.py payload/images.py payload/storage.py payload/web.py /etc/home-stack/
{jellyfin_install}{dashboard_install}install -m 644 payload/units/* /etc/systemd/system/
printf '%s\\n' {shlex.quote(config['hostname'])} > /etc/hostname
ln -snf {shlex.quote('/usr/share/zoneinfo/' + config['timezone'])} /etc/localtime
"""

    if any(a["kind"] == "pihole" for a in apps):
        # Pi-hole publishes host port 53. Aardvark needs a separate listener
        # for container names on the OpenWISP and Immich bridges.
        write(payload, "podman-dns.conf", "[network]\ndns_bind_port = 1053\n", 0o644)
        script += "install -Dm644 payload/podman-dns.conf /etc/containers/containers.conf.d/90-home-stack-dns.conf\n"
    if subdomains:
        script += ("install -Dm644 payload/podman-gateway.conf "
                   "/etc/systemd/system/podman-restart.service.d/90-home-stack-gateway.conf\n")

    if bundled:
        script += """
# Keep container archives out of Combustion's RAM copy.
mkdir -p /run/home-stack-bootstrap
mount -o ro,nosuid,nodev,noexec /dev/disk/by-label/combustion /run/home-stack-bootstrap
trap 'umount /run/home-stack-bootstrap' EXIT
"""
        for app in apps:
            name = app["name"]
            script += f"install -d -m 700 /var/lib/home-stack/{name}\n"
            for component in image_references(app):
                archive = deployment_name(app, component)
                target = "bootstrap.tar" if component == "server" else "bootstrap-" + component + ".tar"
                script += f"install -m 600 /run/home-stack-bootstrap/archives/{archive}.tar /var/lib/home-stack/{name}/{target}\n"
    if pxe_fleet:
        script += pxe_fleet_seed(config, payload, bundled)
    if bundled:
        script += """umount /run/home-stack-bootstrap
trap - EXIT
"""
    script += f"""mkdir -p /etc/systemd/resolved.conf.d /etc/NetworkManager/conf.d
printf '[Resolve]\\nDNSStubListener=no\\n' > /etc/systemd/resolved.conf.d/home-stack.conf
printf '[main]\\ndns=default\\n' > /etc/NetworkManager/conf.d/home-stack.conf
ln -snf /run/NetworkManager/resolv.conf /etc/resolv.conf
systemctl mask transactional-update.timer podman-auto-update.timer kiwi-repart.service
printf 'REBOOT_METHOD=systemd\\nUPDATE_METHOD=dup\\n' > /etc/transactional-update.conf
systemctl enable NetworkManager.service NetworkManager-wait-online.service health-checker.service {' '.join(enabled)}
# The builder fixes the filesystem boundaries.
passwd -l root
mkdir -p /etc/ssh/sshd_config.d
printf 'PasswordAuthentication no\\nKbdInteractiveAuthentication no\\nPermitRootLogin prohibit-password\\n' > /etc/ssh/sshd_config.d/home-stack.conf
"""
    if any(a["kind"] == "homeassistant" for a in apps):
        script += "systemctl enable bluetooth.service\n"
    if config["ssh_authorized_keys"]:
        script += "install -d -m 700 /root/.ssh\ninstall -m 600 payload/authorized_keys /root/.ssh/authorized_keys\nsystemctl enable sshd.service\n"
    else:
        script += "systemctl disable sshd.service\n"
    script += "if command -v firewall-offline-cmd >/dev/null; then\n"
    for app in apps:
        ports = app["ports"]
        if app["kind"] == "pihole":
            ports = ["53:53/tcp", "53:53/udp", f"{app['settings']['web_port']}:80/tcp"]
        elif app["kind"] == "mosquitto":
            ports = ["1883:1883/tcp"]
        elif app["kind"] == "homeassistant":
            ports = ["8123:8123/tcp", "5353:5353/udp", "1900:1900/udp"]
        elif app["kind"] == "immich":
            ports = [f"{app['settings']['web_port']}:2283/tcp"]
        elif app["kind"] == "opencloud":
            ports = [f"{app['settings']['web_port']}:9200/tcp"]
        elif app["kind"] == "openwisp":
            ports = [f"{app['settings']['web_port']}:443/tcp"]
        elif app["kind"] == "transmission":
            ports = transmission_ports(app)
        elif app["kind"] == "jellyfin":
            ports = jellyfin_ports(app)
        elif app["network"] == "host":
            port = app["health"].get("port")
            if app["health"]["kind"] == "http":
                from urllib.parse import urlsplit
                parsed = urlsplit(app["health"]["url"])
                port = parsed.port or (443 if parsed.scheme == "https" else 80)
            ports = [f"{port}:{port}/tcp"]
        for port in ports:
            host = port.split(":")[0]
            protocol = port.split("/")[1]
            script += f"    firewall-offline-cmd --add-port={host}/{protocol}\n"
    if dashboard and not IPv4Address(dashboard["listen_address"]).is_loopback:
        script += f"    firewall-offline-cmd --add-port={dashboard['port']}/tcp\n"
    if dashboard and dashboard.get("proxy"):
        for port in proxy_listeners(dashboard):
            script += f"    firewall-offline-cmd --add-port={port}/tcp\n"
    if config["ssh_authorized_keys"]:
        script += "    firewall-offline-cmd --add-service=ssh\n"
    if pxe_fleet:
        for port, protocol in fleet_ports(pxe_fleet["config"], thermostat=pxe_fleet["thermostat"] is not None):
            rule = "--add-service=tftp" if (port, protocol) == (69, "udp") else f"--add-port={port}/{protocol}"
            script += f"    firewall-offline-cmd {rule}\n"
    script += """fi
mkdir -p /etc/systemd/system/health-checker.service.d
cat > /etc/systemd/system/health-checker.service.d/home-stack.conf <<'UNIT'
[Unit]
Wants=home-stack.service
After=home-stack.service
[Service]
TimeoutStartSec=4h
UNIT
# The plugin is a stable shim; versioned code lives on the OS snapshot in /etc.
install -d /usr/local/libexec/health-checker
cat > /usr/local/libexec/health-checker/home-stack.sh <<'PLUGIN'
#!/bin/sh
case "$1" in
  check|stop) exec /usr/bin/python3 /etc/home-stack/controller.py "$1" ;;
esac
PLUGIN
chmod 755 /usr/local/libexec/health-checker/home-stack.sh
mkdir -p /etc/systemd/journald.conf.d /etc/systemd/coredump.conf.d
install -m 644 payload/journald.conf /etc/systemd/journald.conf.d/90-home-stack.conf
systemctl mask rsyslog.service syslog-ng.service syslog.service auditd.service
printf '[Coredump]\\nStorage=none\\nProcessSizeMax=0\\n' > /etc/systemd/coredump.conf.d/90-home-stack.conf
"""
    if bundled:
        script += """install -m 700 payload/clean-seed.sh /etc/home-stack/clean-seed.sh
systemctl enable home-stack-seed-cleanup.service
"""
        seed_cleanup(payload, units)
    write(root, "script", script, 0o700)


def seed_cleanup(payload, units):
    write(units, "home-stack-seed-cleanup.service", """[Unit]
Description=Remove first-boot secrets and archives from seed
After=first-boot-complete.target home-stack.service
[Service]
Type=oneshot
ExecStart=/bin/bash /etc/home-stack/clean-seed.sh
[Install]
WantedBy=multi-user.target
""", 0o644)
    write(payload, "clean-seed.sh", """#!/bin/bash
set -euo pipefail
# Keep seed intact until every application has an accepted generation.
python3 - <<'CHECK'
import json
from pathlib import Path
config = json.loads(Path('/etc/home-stack/config.json').read_text())
for app in config['apps']:
    if app['enabled']:
        state = json.loads((Path('/var/lib/home-stack') / app['name'] / 'state.json').read_text())
        if not state['active'] or state['pending']:
            raise SystemExit(1)
CHECK
mkdir -p /run/home-stack-seed
mount -o rw,nosuid,nodev,noexec /dev/disk/by-label/combustion /run/home-stack-seed
trap 'umount /run/home-stack-seed' EXIT
rm -rf /run/home-stack-seed/combustion /run/home-stack-seed/archives
sync
""", 0o700)
