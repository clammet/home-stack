"""Build and install Home Stack's configuration-free runtime payload."""

import argparse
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
        for name in ("controller.py", "ha_setup.py", "images.py", "storage.py", "web.py")}
DASHBOARD = {name: (Path("etc/home-stack-dashboard") / name, 0o644)
             for name in ("dashboard.py", "dashboard_config.py", "dashboard_ui/index.html",
                          "dashboard_ui/dashboard.js", "dashboard_ui/dashboard.css")}
DASHBOARD["dashboard_ops.py"] = (Path("etc/home-stack/dashboard_ops.py"), 0o600)
PROXY = {name: (Path("etc/home-stack") / name, 0o600) for name in ("proxy.py", "gateway.py")}
JELLYFIN = {name: (Path("etc/home-stack") / name, 0o755) for name in ("jellyfin/ffmpeg", "jellyfin/ffprobe")}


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
             for name in {*CORE, *DASHBOARD, *PROXY, *JELLYFIN}}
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


def read_bundle(bundle, tag, digest):
    version(tag)
    with bundle.open("rb") as stream:
        raw = stream.read(MAX_BUNDLE + 1)
    if len(raw) > MAX_BUNDLE or hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("Runtime archive failed the transfer integrity check")
    expected = {f"runtime/{name}" for name in {*CORE, *DASHBOARD, *PROXY, *JELLYFIN}}
    for variant in ("default", "gateway"):
        expected.update(f"units/{variant}/{name}" for name in CONTROLLER_ACTIONS if name not in APP_CONTROL_UNITS)
    control_units = {f"units/{variant}/{name}" for variant in ("default", "gateway") for name in APP_CONTROL_UNITS}
    expected.add("release.json")
    current = expected | control_units
    files = {}
    with tarfile.open(fileobj=BytesIO(raw), mode="r|gz") as archive:
        for member in archive:
            if member.name not in current or member.name in files or not member.isfile() or member.size > MAX_BUNDLE:
                raise ValueError(f"Unexpected runtime archive entry {member.name!r}")
            files[member.name] = archive.extractfile(member).read()
    if files.keys() not in (expected, current) or json.loads(files["release.json"]) != {"format": 1, "tag": tag}:
        raise ValueError("Runtime archive is incomplete or has an unsupported release manifest")
    return files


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
        if settings.get("proxy"):
            selected.update(PROXY)
    if any(app["enabled"] and app["kind"] == "jellyfin" for app in config["apps"]):
        selected.update(JELLYFIN)
    for name, (path, mode) in selected.items():
        replace_file(root / path, files[f"runtime/{name}"], mode)
    variant = "gateway" if "gateway_hosts" in config else "default"
    for name in CONTROLLER_ACTIONS:
        unit = f"units/{variant}/{name}"
        if unit in files:
            replace_file(root / "etc/systemd/system" / name, files[unit], 0o644)
    modules = "import controller, ha_setup"
    if settings is not None:
        modules += ", dashboard_ops"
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
    args = parser.parse_args()
    try:
        if args.command == "build":
            make_bundle(args.tag, args.output)
        elif install_bundle(args.archive, args.tag, args.digest, Path(os.sep)):
            print(f"Staged Home Stack {args.tag} in the MicroOS snapshot.")
        else:
            print(f"Home Stack {args.tag} is already in the selected snapshot.")
    except (OSError, ValueError, tarfile.TarError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"Runtime release failed: {error}\n")


if __name__ == "__main__":
    main()
