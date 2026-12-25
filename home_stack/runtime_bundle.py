"""Build and install Home Stack's configuration-free runtime payload."""

import argparse
import fcntl
import gzip
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile


ASSET = "home-stack-runtime.tar.gz"
MARKER = Path("usr/share/home-stack/runtime-release.json")
CONFIG = Path("etc/home-stack/config.json")
SETTINGS = Path("etc/home-stack-dashboard/settings.json")
LOCK = Path("run/home-stack.lock")
MAX_BUNDLE = 2 * 1024 * 1024
TAG = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", re.ASCII)
INSTALLER = "runtime/runtime_bundle.py"
UPDATE_UNIT = "home-stack-runtime-install.service"
POWEROFF_UNIT = "home-stack-poweroff.service"
POWEROFF_SERVICE = """[Unit]
Description=Stop Home Stack applications and power off or restart

[Service]
Type=oneshot
ExecStart=python3 -B %E/home-stack/controller.py shutdown
TimeoutStartSec=infinity
UMask=0077
"""
USB_UNITS = {
    f"home-stack-usb-{action}.service": f"""[Unit]
Description=Home Stack USB mirror {action}

[Service]
Type=oneshot
ExecStart=python3 -B %E/home-stack/controller.py usb-{action}
TimeoutStartSec=infinity
UMask=0077
""" for action in ("scrub", "eject")
}
STORAGE_HEALTH_MODULE = "storage_health.py"
STORAGE_HEALTH_DROP_IN = "home-stack-dashboard.service.d/80-storage-health.conf"
STORAGE_HEALTH_UNITS = {
    STORAGE_HEALTH_DROP_IN: """[Unit]
Wants=home-stack-storage-health.timer
""",
    "home-stack-storage-health.timer": """[Unit]
Description=Poll Home Stack storage health

[Timer]
OnBootSec=15s
OnUnitInactiveSec=5min
AccuracySec=15s
""",
    "home-stack-storage-health.service": """[Unit]
Description=Read Home Stack SMART and RAID status

[Service]
Type=oneshot
ExecStart=python3 -B %E/home-stack/storage_health.py %E/home-stack/config.json
TimeoutStartSec=infinity
UMask=0077
""",
}
BLUETOOTH_DROP_IN = Path("etc/systemd/system/home-stack.service.d/80-bluetooth.conf")
BLUETOOTH_UNIT = "units/" + BLUETOOTH_DROP_IN.name
# Home Assistant checks the adapter during startup, so start BlueZ before the container.
BLUETOOTH_ORDERING = "[Unit]\nWants=bluetooth.service\nAfter=bluetooth.service\n"
FLEET_LOADER = Path("etc/home-stack/pxe-fleet-load-image.sh")
EARLY_FLEET_LOADER = Path("etc/pxe-fleet/load-image.sh")
FLEET_MODULE = "fleet_update.py"
FLEET_UPDATE_UNIT = "home-stack-fleet-update.service"
FLEET_UPDATE_SERVICE = """[Unit]
Description=Check for PXE Fleet controller updates
Wants=network-online.target
After=network-online.target health-checker.service

[Service]
Type=oneshot
ExecStart=python3 -B %E/home-stack/fleet_update.py check
TimeoutStartSec=5h
UMask=0077
"""
FLEET_PREPARE = 'python3 -B "$(dirname "$0")/fleet_update.py" prepare "$1"'
EARLY_FLEET_PREPARE = ('python3 -B "$(dirname "$0")/../home-stack/fleet_update.py" '
                       'prepare "$(dirname "$0")/fleet.yaml"')
LEGACY_FLEET_PULL = re.compile(
    r'^config_file=(?:"\$1"\nvalidate_candidate\(\) \{\n|"\$\(dirname "\$0"\)/fleet\.yaml"\nif candidate=).*?^fi\n',
    re.M | re.S)
UPDATE_SERVICE = """[Unit]
Description=Install a Home Stack runtime release
Wants=network-online.target
After=network-online.target health-checker.service

[Service]
Type=oneshot
ExecStart=python3 -B %E/home-stack/runtime_update.py
TimeoutStartSec=4h
UMask=0077
"""

APP_CONTROL_UNITS = {
    "home-stack-app-start@.service": "start --app %i",
    "home-stack-app-stop@.service": "stop --app %i",
    "home-stack-app-restart@.service": "restart --app %i",
}
CONTROLLER_ACTIONS = {
    "home-stack.service": "reconcile",
    "home-stack-update.service": "update",
    "home-stack-update@.service": "update --app %i",
    "home-stack-os-update.service": "os-update",
    **APP_CONTROL_UNITS,
}
CORE = {name: (Path("etc/home-stack") / name, 0o644)
        for name in ("applications.py", "controller.py", FLEET_MODULE, "ha_setup.py", "images.py", "storage.py", "web.py")}
DASHBOARD = {name: (Path("etc/home-stack-dashboard") / name, 0o644)
             for name in ("dashboard.py", "dashboard_config.py", "dashboard_ui/index.html",
                          "dashboard_ui/dashboard.js", "dashboard_ui/dashboard.css", "dashboard_ui/ui.js",
                          "dashboard_ui/apps.js", "dashboard_ui/access.js", "dashboard_ui/lucide.svg",
                          "dashboard_ui/inter.woff2", "dashboard_ui/licenses.txt")}
DASHBOARD["dashboard_apps.py"] = (Path("etc/home-stack/dashboard_apps.py"), 0o600)
DASHBOARD["dashboard_ops.py"] = (Path("etc/home-stack/dashboard_ops.py"), 0o600)
DASHBOARD[STORAGE_HEALTH_MODULE] = (Path("etc/home-stack") / STORAGE_HEALTH_MODULE, 0o600)
PROXY = {name: (Path("etc/home-stack") / name, 0o600) for name in ("proxy.py", "gateway.py")}
JELLYFIN = {name: (Path("etc/home-stack") / name, 0o755) for name in ("jellyfin/ffmpeg", "jellyfin/ffprobe")}
UPDATER = {name: (Path("etc/home-stack") / name, 0o600) for name in ("runtime_bundle.py", "runtime_update.py")}


def version(tag):
    match = TAG.fullmatch(tag) if isinstance(tag, str) else None
    if match is None:
        raise ValueError("Runtime release tags must use vMAJOR.MINOR.PATCH")
    return tuple(int(part) for part in match.groups())


def controller_units(subdomains):
    firewall = ("Requires=home-stack-gateway-firewall.service\nAfter=home-stack-gateway-firewall.service\n"
                if subdomains else "")
    units = {}
    for unit, action in CONTROLLER_ACTIONS.items():
        boot_check = "After=health-checker.service\n" if action != "reconcile" else ""
        template = unit.endswith("@.service")
        description = action.split()[0] + " for %i" if template else action
        install = "" if template else "[Install]\nWantedBy=multi-user.target\n"
        units[unit] = f"""[Unit]
Description=Home Stack {description}
Wants=network-online.target
After=network-online.target
{firewall}{boot_check}[Service]
Type=oneshot
Environment=REBOOT_METHOD=systemd
ExecStart=python3 %E/home-stack/controller.py {action}
TimeoutStartSec=4h
UMask=0077
{install}"""
    return units


def make_bundle(tag, output):
    version(tag)
    runtime = Path(__file__).resolve().parents[1] / "runtime"
    files = {f"runtime/{name}": (runtime / name).read_bytes()
             for name in {*CORE, *DASHBOARD, *PROXY, *JELLYFIN, "runtime_update.py"}}
    files[INSTALLER] = Path(__file__).read_bytes()
    files[f"units/{UPDATE_UNIT}"] = UPDATE_SERVICE.encode()
    files[f"units/{POWEROFF_UNIT}"] = POWEROFF_SERVICE.encode()
    files.update({f"units/{name}": unit.encode() for name, unit in STORAGE_HEALTH_UNITS.items()})
    files.update({f"units/{name}": unit.encode() for name, unit in USB_UNITS.items()})
    files[BLUETOOTH_UNIT] = BLUETOOTH_ORDERING.encode()
    files[f"units/{FLEET_UPDATE_UNIT}"] = FLEET_UPDATE_SERVICE.encode()
    for variant in ("default", "gateway"):
        files.update({f"units/{variant}/{name}": unit.encode()
                      for name, unit in controller_units(variant == "gateway").items()})
    files["release.json"] = (json.dumps({"format": 1, "tag": tag}) + "\n").encode()
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("wb") as stream, gzip.GzipFile(filename="", fileobj=stream, mode="wb", mtime=0) as zipped:
        with tarfile.open(fileobj=zipped, mode="w", format=tarfile.USTAR_FORMAT) as archive:
            for name, data in sorted(files.items()):
                member = tarfile.TarInfo(name)
                member.size = len(data)
                member.mode = 0o644
                archive.addfile(member, BytesIO(data))
    if output.stat().st_size > MAX_BUNDLE:
        raise ValueError("Runtime archive exceeds the supported bundle size")


def archive_files(bundle, digest):
    with bundle.open("rb") as stream:
        raw = stream.read(MAX_BUNDLE + 1)
    if len(raw) > MAX_BUNDLE or hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("Runtime archive failed the transfer integrity check")
    files = {}
    size = 0
    with tarfile.open(fileobj=BytesIO(raw), mode="r|gz") as archive:
        for member in archive:
            size += member.size
            if (len(files) >= 256 or size > MAX_BUNDLE * 4 or member.size > MAX_BUNDLE
                    or member.name in files or not member.isfile() or member.issparse()):
                raise ValueError(f"Unexpected runtime archive entry {member.name!r}")
            files[member.name] = archive.extractfile(member).read()
    return files


def read_bundle(bundle, tag, digest):
    version(tag)
    expected = {f"runtime/{name}" for name in {*CORE, *DASHBOARD, *PROXY, *JELLYFIN}
                - {FLEET_MODULE, STORAGE_HEALTH_MODULE}}
    for variant in ("default", "gateway"):
        expected.update(f"units/{variant}/{name}" for name in CONTROLLER_ACTIONS if name not in APP_CONTROL_UNITS)
    control_units = {f"units/{variant}/{name}" for variant in ("default", "gateway") for name in APP_CONTROL_UNITS}
    expected.add("release.json")
    current = expected | control_units
    updatable = current | {f"runtime/{name}" for name in UPDATER} | {f"units/{UPDATE_UNIT}"}
    # Workstation installers can also target a release from before the dashboard redesign.
    additions = {"runtime/applications.py", "runtime/dashboard_apps.py",
                 *(f"runtime/dashboard_ui/{name}" for name in
                   ("ui.js", "apps.js", "access.js", "lucide.svg", "inter.woff2", "licenses.txt"))}
    bluetooth = updatable | {BLUETOOTH_UNIT}
    latest = bluetooth | {f"runtime/{FLEET_MODULE}", f"units/{FLEET_UPDATE_UNIT}"}
    with_poweroff = latest | {f"units/{POWEROFF_UNIT}"}
    with_storage_health = with_poweroff | {f"runtime/{STORAGE_HEALTH_MODULE}"} | {
        f"units/{name}" for name in STORAGE_HEALTH_UNITS}
    with_usb_eject = with_storage_health | {f"units/{name}" for name in USB_UNITS}
    manifests = (with_usb_eject, with_storage_health, with_poweroff, latest, bluetooth, updatable,
                 updatable - additions, current - additions, expected - additions)
    files = archive_files(bundle, digest)
    for name in files.keys() - with_usb_eject:
        raise ValueError(f"Unexpected runtime archive entry {name!r}")
    if files.keys() not in manifests or json.loads(files["release.json"]) != {"format": 1, "tag": tag}:
        raise ValueError("Runtime archive is incomplete or has an unsupported release manifest")
    return files


def bundled_installer(bundle, tag, digest):
    # A verified newer release supplies its installer so it can introduce new runtime files.
    version(tag)
    files = archive_files(bundle, digest)
    manifest = json.loads(files.get("release.json", b"{}"))
    if not isinstance(manifest, dict) or manifest.get("tag") != tag or not files.get(INSTALLER):
        raise ValueError("The release does not contain a matching dashboard installer.")
    return files[INSTALLER]


def stage_bundle(bundle, tag, digest, installer):
    version(tag)
    with open(Path(os.sep) / LOCK, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        subprocess.run(["transactional-update", "--non-interactive", "--continue", "--drop-if-no-change", "run",
                        sys.executable, "-B", str(installer), "install", str(bundle), tag, digest], check=True)


def replace_file(path, data, mode):
    if path.parent.resolve() != path.parent:
        raise ValueError(f"Runtime destination has a symlinked parent: {path.parent}")
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(data)
            stream.close()
            temporary.chmod(mode)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def migrate_fleet_loader(path, prepare=FLEET_PREPARE):
    if not path.is_file():
        return False
    loader = path.read_text()
    if not re.search(r"^reference=.+$", loader, re.M):
        return False
    if prepare not in loader:
        legacy = LEGACY_FLEET_PULL.search(loader)
        if legacy is None:
            raise ValueError("The installed PXE Fleet loader has an unrecognized registry pull block")
        recovery = " --dashboard-recovery" if "0|78)" in legacy[0] else ""
        migrated = loader[:legacy.start()] + prepare + recovery + "\n" + loader[legacy.end():]
        replace_file(path, migrated.encode(), 0o700)
    return True


def install_bundle(bundle, tag, digest, root):
    files = read_bundle(bundle, tag, digest)
    config = json.loads((root / CONFIG).read_text())
    settings_path = root / SETTINGS
    settings = json.loads(settings_path.read_text()) if settings_path.is_file() else None
    marker = root / MARKER
    if marker.exists():
        installed = json.loads(marker.read_text())
        if version(installed["tag"]) > version(tag):
            raise ValueError("A newer runtime is already staged. Use a MicroOS snapshot to roll back.")
        if installed["tag"] == tag:
            if installed["sha256"] != digest:
                raise ValueError("The installed tag has a different release digest")
            return False
    selected = dict(CORE)
    if settings is not None:
        selected.update(DASHBOARD)
        if INSTALLER in files:
            selected.update(UPDATER)
        if settings.get("proxy"):
            selected.update(PROXY)
    if any(app["enabled"] and app["kind"] == "jellyfin" for app in config["apps"]):
        selected.update(JELLYFIN)
    for name, (path, mode) in selected.items():
        if f"runtime/{name}" in files:
            replace_file(root / path, files[f"runtime/{name}"], mode)
    variant = "gateway" if "gateway_hosts" in config else "default"
    for name in CONTROLLER_ACTIONS:
        unit = f"units/{variant}/{name}"
        if unit in files:
            replace_file(root / "etc/systemd/system" / name, files[unit], 0o644)
    if BLUETOOTH_UNIT in files and any(app["enabled"] and app["kind"] == "homeassistant" for app in config["apps"]):
        replace_file(root / BLUETOOTH_DROP_IN, files[BLUETOOTH_UNIT], 0o644)
    fleet_unit = f"units/{FLEET_UPDATE_UNIT}"
    if fleet_unit in files:
        loader = root / FLEET_LOADER
        registry_fleet = (migrate_fleet_loader(loader) if loader.is_file() else
                          migrate_fleet_loader(root / EARLY_FLEET_LOADER, EARLY_FLEET_PREPARE))
        if registry_fleet:
            replace_file(root / "etc/systemd/system" / FLEET_UPDATE_UNIT, files[fleet_unit], 0o644)
    if settings is not None and INSTALLER in files:
        replace_file(root / "etc/systemd/system" / UPDATE_UNIT, files[f"units/{UPDATE_UNIT}"], 0o644)
    if settings is not None and f"units/{POWEROFF_UNIT}" in files:
        replace_file(root / "etc/systemd/system" / POWEROFF_UNIT, files[f"units/{POWEROFF_UNIT}"], 0o644)
    if config.get("storage", {}).get("usb_uuid"):
        for name in USB_UNITS:
            entry = f"units/{name}"
            if entry in files:
                replace_file(root / "etc/systemd/system" / name, files[entry], 0o644)
    if settings is not None:
        for name in STORAGE_HEALTH_UNITS:
            entry = f"units/{name}"
            if entry in files:
                replace_file(root / "etc/systemd/system" / name, files[entry], 0o644)
    modules = "import controller, ha_setup"
    if fleet_unit in files:
        modules += ", fleet_update"
    if settings is not None:
        modules += ", dashboard_ops"
        if INSTALLER in files:
            modules += ", runtime_update"
        if settings.get("proxy"):
            modules += ", proxy"
        subprocess.run([sys.executable, "-B", "-c", "import dashboard"], cwd=settings_path.parent, check=True)
    subprocess.run([sys.executable, "-B", "-c", modules], cwd=(root / CONFIG).parent, check=True)
    metadata = {"format": 1, "tag": tag, "sha256": digest}
    replace_file(marker, (json.dumps(metadata, indent=2) + "\n").encode(), 0o644)
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("build", help="Build a runtime release archive")
    build.add_argument("--tag", required=True)
    build.add_argument("--output", type=Path, required=True)
    install = commands.add_parser("install", help="Install inside the transactional snapshot")
    install.add_argument("archive", type=Path)
    install.add_argument("tag")
    install.add_argument("digest")
    stage = commands.add_parser("stage", help="Stage a runtime update in a new transactional snapshot")
    stage.add_argument("archive", type=Path)
    stage.add_argument("tag")
    stage.add_argument("digest")
    args = parser.parse_args()
    try:
        if args.command == "build":
            make_bundle(args.tag, args.output)
        elif args.command == "stage":
            stage_bundle(args.archive, args.tag, args.digest, Path(__file__).resolve())
        elif install_bundle(args.archive, args.tag, args.digest, Path(os.sep)):
            print(f"Staged Home Stack {args.tag} in the MicroOS snapshot.")
        else:
            print(f"Home Stack {args.tag} is already in the selected snapshot.")
    except (OSError, ValueError, tarfile.TarError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"Runtime release failed: {error}\n")


if __name__ == "__main__":
    main()
