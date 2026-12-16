"""Check or stage an immutable Home Stack release on an installed Pi over SSH."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import tarfile
import tempfile

from . import runtime_bundle
from .setup import ssh_host


REPOSITORY = "github.com/clammet/home-stack"
PI_ROOT = Path(os.sep)

# The checkout supplies the installer. Only the release archive travels on stdin.
READ_RUNNING = """if [ ! -f "$1" ]; then
    printf '%s\\n' 'Home Stack is not provisioned on this host.' >&2
    exit 1
fi
if [ -f "$2" ]; then cat "$2"; else printf '%s\\n' '{}'; fi
"""

STAGE = """umask 077
exec 9>"$1"
flock --exclusive 9
work=$(mktemp -d "$2/.home-stack-runtime.XXXXXX")
trap 'rm -rf -- "$work"' EXIT
cat > "$work/runtime.tar.gz"
printf '%s\\n' "$3" > "$work/install.py"
transactional-update --non-interactive --continue --drop-if-no-change run \\
    python3 -B "$work/install.py" install "$work/runtime.tar.gz" "$4" "$5"
if [ "$6" = yes ]; then
    systemd-run --unit=home-stack-runtime-reboot --on-active=5s systemctl reboot
fi
"""


def get_release(tag):
    if tag is not None:
        runtime_bundle.version(tag)
    command = ["gh", "release", "view", *([tag] if tag else []), "--repo", REPOSITORY,
               "--json", "tagName,isDraft,isPrerelease,isImmutable,assets"]
    release = json.loads(subprocess.check_output(command, text=True))
    selected = release["tagName"]
    runtime_bundle.version(selected)
    if (tag is not None and tag != selected) or release["isDraft"] or release["isPrerelease"]:
        raise ValueError("Select a published stable Home Stack release")
    if not release["isImmutable"]:
        raise ValueError(f"Release {selected} is mutable. Publish Home Stack from a repository with immutable releases enabled.")
    if not any(asset["name"] == runtime_bundle.ASSET for asset in release["assets"]):
        raise ValueError(f"Release {selected} has no Home Stack runtime archive")
    return selected


def update(args):
    tag = get_release(args.tag)
    ssh = ["ssh", "-T", "-a", "-o", "ConnectTimeout=10", "-o", "StrictHostKeyChecking=ask",
           "-o", "PasswordAuthentication=no", "-o", "KbdInteractiveAuthentication=no"]
    if args.identity is not None:
        ssh.extend(["-i", str(args.identity), "-o", "IdentitiesOnly=yes"])
    ssh.extend(["-l", "root", "--", args.host])
    status = shlex.join(["sh", "-eu", "-c", READ_RUNNING, "home-stack-release-status",
                         str(PI_ROOT / runtime_bundle.CONFIG), str(PI_ROOT / runtime_bundle.MARKER)])
    running = json.loads(subprocess.check_output([*ssh, status], text=True, stdin=subprocess.DEVNULL)).get("tag")
    print(f"Running Home Stack runtime: {running or 'provisioned build'}", flush=True)
    print(f"Selected GitHub release: {tag}", flush=True)
    if running == tag:
        print("Home Stack is up to date.")
        return
    if running is not None and runtime_bundle.version(running) > runtime_bundle.version(tag):
        raise ValueError("The Pi is running a newer release. Use a MicroOS snapshot to roll back.")
    if args.check:
        return

    with tempfile.TemporaryDirectory(prefix="home-stack-release-") as directory:
        archive = Path(directory) / runtime_bundle.ASSET
        subprocess.run(["gh", "release", "download", tag, "--repo", REPOSITORY,
                        "--pattern", runtime_bundle.ASSET, "--dir", directory], check=True)
        subprocess.run(["gh", "release", "verify-asset", tag, str(archive), "--repo", REPOSITORY], check=True)
        if archive.stat().st_size > runtime_bundle.MAX_BUNDLE:
            raise ValueError("Runtime archive exceeds the supported bundle size")
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        # Validate the package layout before connecting to stage it, then verify the same bytes on the Pi.
        runtime_bundle.read_bundle(archive, tag, digest)
        installer = Path(runtime_bundle.__file__).read_text()
        command = shlex.join(["bash", "-eu", "-c", STAGE, "home-stack-release-update",
                              str(PI_ROOT / runtime_bundle.LOCK), str(PI_ROOT / "root"), installer,
                              tag, digest, "yes" if args.reboot else "no"])
        with archive.open("rb") as stream:
            subprocess.run([*ssh, command], stdin=stream, check=True)
    print("Reboot scheduled." if args.reboot else "The staged release activates on the next reboot.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", required=True, type=ssh_host, help="Pi address or SSH hostname")
    parser.add_argument("--identity", type=Path, help="SSH private key for the provisioned root account")
    parser.add_argument("--tag", help="Select a published release tag instead of the latest release")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Report the running and available versions")
    mode.add_argument("--reboot", action="store_true", help="Reboot after staging the release")
    args = parser.parse_args()
    try:
        update(args)
    except (OSError, ValueError, tarfile.TarError, subprocess.CalledProcessError) as error:
        detail = (f"{error.cmd[0]} exited with status {error.returncode}"
                  if isinstance(error, subprocess.CalledProcessError) else error)
        parser.exit(1, f"Home Stack update failed: {detail}\n")
