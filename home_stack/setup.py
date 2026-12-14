"""Provision a Network Setup Pi over SSH using a private configuration directory."""

import argparse
import ipaddress
import os
from pathlib import Path
import re
import shlex
import subprocess
import tarfile
import tempfile

from .build import bundle_dashboard_dependency
from .config import load
from .provision import render
from runtime.storage import UUID_RE


SCRIPTS = Path(__file__).with_name("network_setup")


def ssh_host(name):
    try:
        return str(ipaddress.ip_address(name))
    except ValueError:
        if re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}", name):
            return name
        raise argparse.ArgumentTypeError("Use the Pi's IP address or DNS hostname") from None


def provision(args):
    config = load(args.config_dir / "config.json", [])
    if config["pxe_fleet"] and not config["pxe_fleet"]["controller_image"]:
        raise ValueError("Network setup needs a registry image for the PXE Fleet controller")
    identity = args.state_dir / "id_ed25519"
    if not identity.is_file():
        raise ValueError("Commissioning key missing. Use the same state directory as serve-image.py.")
    known_hosts = args.state_dir / "known_hosts"
    ssh = ["ssh", "-i", str(identity), "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=ask",
           "-o", f'UserKnownHostsFile="{known_hosts.absolute()}"', "-o", "PasswordAuthentication=no",
           "-o", "KbdInteractiveAuthentication=no", "-o", "ConnectTimeout=10", "-l", "root", "--", args.host]

    with tempfile.TemporaryDirectory(prefix="home-stack-setup-") as directory:
        work = Path(directory)
        payload = work / "provisioning"
        size, bulk = config["image_size_mib"], config["storage"]["nvme_bulk_mib"]
        print("Checking the Pi's NVMe layout and available space", flush=True)
        storage = shlex.join(["bash", "-s", "--", str(size), str(bulk)])
        with (SCRIPTS / "storage.sh").open("rb") as script:
            result = subprocess.run([*ssh, storage], stdin=script, stdout=subprocess.PIPE,
                                    text=True, check=True).stdout.strip()
        if (bulk and not re.fullmatch(UUID_RE, result)) or (not bulk and result):
            raise ValueError("The Pi did not report the expected storage layout")
        render(config, payload, nvme_uuid=result or None, bundled=False)
        if config["dashboard"]:
            bundle_dashboard_dependency(payload, work)
        archive = work / "configuration.tar"
        with tarfile.open(archive, "w") as tar:
            for path in payload.iterdir():
                tar.add(path, arcname=path.name)
        print("Applying the private configuration over SSH", flush=True)
        install = shlex.join(["bash", "-c", (SCRIPTS / "apply.sh").read_text()])
        with archive.open("rb") as stream:
            subprocess.run([*ssh, install], stdin=stream, check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", required=True, type=ssh_host, help="Pi address shown by the console or the image server")
    parser.add_argument("--config-dir", required=True, type=Path)
    parser.add_argument("--state-dir", type=Path, default=Path("build/network-install"))
    args = parser.parse_args()
    os.umask(0o077)
    try:
        provision(args)
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"Setup failed: {error}\n")
