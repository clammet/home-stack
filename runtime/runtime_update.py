"""Check public Home Stack releases and stage a selected release on the appliance."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

if __package__:
    from home_stack import runtime_bundle
    from .controller import atomic_json
else:
    import runtime_bundle
    from controller import atomic_json


REPOSITORY = "clammet/home-stack"
API = f"https://api.github.com/repos/{REPOSITORY}/releases"
DOWNLOAD = f"https://github.com/{REPOSITORY}/releases/download"
MARKER = Path(os.sep) / runtime_bundle.MARKER
STATE = Path(os.sep, "run", "home-stack-runtime-update")
WORK_ROOT = Path(os.sep, "root")
UNIT = runtime_bundle.UPDATE_UNIT


class ReleaseRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        if (urlsplit(request.full_url).netloc, urlsplit(newurl).scheme, urlsplit(newurl).netloc) != (
                "github.com", "https", "release-assets.githubusercontent.com"):
            raise ValueError("GitHub redirected the runtime download to an unexpected location.")
        return super().redirect_request(request, fp, code, msg, headers, newurl)


def fetch(url, limit):
    request = Request(url, headers={"User-Agent": "Home-Stack-runtime-updater"})
    with build_opener(ProxyHandler({}), ReleaseRedirect()).open(request, timeout=12) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError("GitHub returned more data than expected for the runtime release.")
    return data


def release(tag=None):
    if tag is not None:
        runtime_bundle.version(tag)
    metadata = json.loads(fetch(f"{API}/latest" if tag is None else f"{API}/tags/{tag}", 1024 * 1024))
    if (not isinstance(metadata, dict) or metadata.get("immutable") is not True
            or metadata.get("draft") is not False or metadata.get("prerelease") is not False):
        raise ValueError("GitHub did not return a published, immutable Home Stack release.")
    selected = metadata.get("tag_name")
    runtime_bundle.version(selected)
    if tag is not None and selected != tag:
        raise ValueError("GitHub returned a different Home Stack release than requested.")
    assets = metadata.get("assets")
    if not isinstance(assets, list):
        raise ValueError("GitHub did not list the Home Stack release assets.")
    candidates = [asset for asset in assets if isinstance(asset, dict) and asset.get("name") == runtime_bundle.ASSET]
    if len(candidates) != 1:
        raise ValueError("The Home Stack release has no unique runtime archive.")
    asset = candidates[0]
    digest, size = asset.get("digest"), asset.get("size")
    if (not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest)
            or type(size) is not int or not 0 < size <= runtime_bundle.MAX_BUNDLE
            or asset.get("browser_download_url") != f"{DOWNLOAD}/{selected}/{runtime_bundle.ASSET}"):
        raise ValueError("GitHub returned invalid metadata for the Home Stack runtime archive.")
    return {"tag": selected, "digest": digest.removeprefix("sha256:"), "size": size}


def read(path):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return {}


def current():
    tag = read(MARKER).get("tag")
    if tag is not None:
        runtime_bundle.version(tag)
    return tag


def status():
    running = current()
    available = read(STATE / "checked.json").get("tag")
    newer = available is not None and (
        running is None or runtime_bundle.version(available) > runtime_bundle.version(running))
    return {"current": running, "latest": available, "available": newer, "install": read(STATE / "install.json")}


def check():
    atomic_json(STATE / "checked.json", release())


def prepare_install(tag):
    checked = read(STATE / "checked.json")
    if checked.get("tag") != tag or not status()["available"]:
        raise ValueError("Check for updates and select the available Home Stack version first.")
    atomic_json(STATE / "request.json", checked)
    atomic_json(STATE / "install.json", {"tag": tag, "phase": "queued"})


def record(tag, phase, error=None):
    atomic_json(STATE / "install.json", {"tag": tag, "phase": phase, "error": error})


def install():
    requested = read(STATE / "request.json")
    tag = requested.get("tag")
    phase = "failed"
    try:
        runtime_bundle.version(tag)
        if (running := current()) is not None and runtime_bundle.version(tag) <= runtime_bundle.version(running):
            raise ValueError("The requested release is no newer than the running Home Stack version.")
        record(tag, "installing")
        if release(tag) != requested:
            raise ValueError("The release metadata changed. Check for updates again before installing.")
        data = fetch(f"{DOWNLOAD}/{tag}/{runtime_bundle.ASSET}", requested["size"])
        if len(data) != requested["size"]:
            raise ValueError("The Home Stack runtime download was incomplete.")
        with tempfile.TemporaryDirectory(prefix=".home-stack-runtime.", dir=WORK_ROOT) as directory:
            bundle = Path(directory) / runtime_bundle.ASSET
            bundle.write_bytes(data)
            installer = bundle.with_name("install.py")
            installer.write_bytes(runtime_bundle.bundled_installer(bundle, tag, requested["digest"]))
            runtime_bundle.stage_bundle(bundle, tag, requested["digest"], installer)
        phase = "staged"
        record(tag, phase)
        subprocess.run(["systemd-run", "--unit=home-stack-runtime-reboot", "--on-active=10s", "systemctl", "reboot"],
                       check=True, timeout=15)
        record(tag, "rebooting")
    except (OSError, ValueError, tarfile.TarError, subprocess.SubprocessError) as error:
        if phase == "staged":
            message = "The update is staged. Reboot Home Stack to finish installing it."
        elif isinstance(error, (ValueError, tarfile.TarError)):
            message = str(error)
        else:
            message = "Could not download or stage the runtime update. See Maintenance journal."
        record(tag, phase, message)
        print(message, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(install())
