"""Update the PXE Fleet controller managed by its Podman Quadlet."""

import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import time

if __package__:
    from .applications import registry_reference
    from .controller import CONFIG, MAINTENANCE_LOCK, ROOT, Status, atomic_json, command
else:
    from applications import registry_reference
    from controller import CONFIG, MAINTENANCE_LOCK, ROOT, Status, atomic_json, command


UNIT = "pxe-fleet.service"
UPDATE_UNIT = "home-stack-fleet-update.service"
CONTAINER = "pxe-fleet"
IMAGE = "localhost/pxe-fleet:local"
PREVIOUS = "localhost/pxe-fleet:previous"
LOADER = CONFIG.with_name("pxe-fleet-load-image.sh")
FLEET_CONFIG = CONFIG.parent.parent / "pxe-fleet" / "fleet.yaml"
ACTIVATION_LOCK = MAINTENANCE_LOCK.with_name("home-stack-fleet-activation.lock")
PENDING = ROOT / "fleet-pending.json"
ERRORS = (OSError, RuntimeError, ValueError, subprocess.SubprocessError)

# The client HTTP listener is available with or without the Fleet dashboard.
# When the dashboard is enabled it can also report a paused controller.
PROBE = """\
import http.client
import json
import os
from pathlib import Path
import socket
from fleet.server import parse_config, read_config, resolve_server_ip, validate

cfg = validate(parse_config(read_config(Path(os.sep, 'config', 'fleet.yaml'))), require_client=False)
address = cfg['server_ip']
if path := os.environ.get('PXE_FLEET_DASHBOARD_SOCKET'):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(2)
        sock.connect(path)
        sock.sendall(b'GET /api/fleet HTTP/1.0\\r\\nHost: localhost\\r\\n\\r\\n')
        response = http.client.HTTPResponse(sock)
        response.begin()
        if response.status != 200:
            raise SystemExit(1)
        state = json.loads(response.read(1024 * 1024))
    if state['startup_error'] or state['config_errors'] or state['reload_error']:
        raise SystemExit(1)
    # With automatic addressing, Fleet waits for its first client before
    # opening the control listener. The dashboard is the only endpoint then.
    if not cfg.get('clients') and address is None and state['clients'] == []:
        if state['controller_status'] == 'paused' and state['server'] is None:
            raise SystemExit(0)
        # Removing the last client can leave the existing listener running.
        address = state['server']
    if state['controller_status'] != 'running':
        raise SystemExit(1)
connection = http.client.HTTPConnection(address or resolve_server_ip(cfg), cfg['control_port'], timeout=2)
try:
    connection.request('GET', '/')
    if connection.getresponse().status != 404:
        raise SystemExit(1)
finally:
    connection.close()
"""


def image_source(loader=LOADER):
    try:
        lines = loader.read_text().splitlines()
    except FileNotFoundError:
        try:
            lines = (loader.parent.parent / "pxe-fleet" / "load-image.sh").read_text().splitlines()
        except FileNotFoundError:
            return None
    for line in lines:
        if line.startswith("reference="):
            fields = shlex.split(line.removeprefix("reference="))
            if len(fields) != 1:
                raise ValueError("Invalid Fleet image reference")
            reference = registry_reference(fields[0])
            if reference in (IMAGE, PREVIOUS):
                raise ValueError("The Fleet registry image must differ from the local deployment tags")
            return reference
    return None


def image_id(value):
    digest = value.removeprefix("sha256:")
    if not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise ValueError("Podman did not return a valid Fleet image ID")
    return digest


def pull(reference):
    candidate = command("podman", "pull", "--quiet", "--retry=0", "--platform", "linux/arm64",
                        reference, timeout=60)
    digest, platform = command("podman", "image", "inspect", "--format", "{{.Id}} {{.Os}}/{{.Architecture}}",
                               image_id(candidate), timeout=10).split()
    if platform != "linux/arm64":
        raise ValueError("Fleet image must be Linux ARM64")
    return image_id(digest)


def validate(candidate, config_file, *, dashboard_recovery=False):
    with config_file.open("rb") as source:
        result = subprocess.run(["podman", "run", "--rm", "--network=none", "--pull=never", "-i", candidate,
                                 "python3", "-m", "fleet.server", "--config", os.path.join(os.sep, "dev", "stdin"), "--validate"],
                                stdin=source, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
    if result.returncode and not (dashboard_recovery and result.returncode == os.EX_CONFIG):
        raise RuntimeError("Fleet image rejected the installed configuration")


def restore():
    try:
        previous = image_id(json.loads(PENDING.read_text())["previous"])
    except FileNotFoundError:
        return None
    command("podman", "tag", previous, IMAGE, timeout=15)
    clear_pending()
    return previous


def clear_pending():
    PENDING.unlink()
    directory = os.open(PENDING.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def prepare(config_file, *, dashboard_recovery=False):
    # A trial restart uses the trial image while the updater holds this lock.
    # A start after an interrupted trial restores the previous image first.
    with ACTIVATION_LOCK.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        restore()
        if command("podman", "image", "exists", IMAGE, check=False, timeout=10) == 0:
            return
        reference = image_source(LOADER)
        if not reference:
            raise ValueError("PXE Fleet has no registry image configured")
        candidate = pull(reference)
        validate(candidate, config_file, dashboard_recovery=dashboard_recovery)
        command("podman", "tag", candidate, IMAGE, timeout=15)


def active():
    return command("systemctl", "is-active", "--quiet", UNIT, check=False, timeout=5) == 0


def running_container():
    digest, container = command("podman", "container", "inspect", "--format", "{{.Image}} {{.Id}}", CONTAINER,
                                timeout=10).split()
    return image_id(digest), container


def restart_and_check(expected):
    command("systemctl", "--no-ask-password", "restart", "--", UNIT, timeout=120)
    deadline = time.monotonic() + 90
    successes, previous_container = 0, None
    while time.monotonic() < deadline:
        try:
            digest, container = running_container()
            ready = digest == expected and active() and command(
                "podman", "exec", CONTAINER, "python3", "-c", PROBE, check=False, timeout=8) == 0
        except ERRORS:
            ready = False
        if ready:
            successes = successes + 1 if container == previous_container else 1
            previous_container = container
            if successes == 3:
                return
        else:
            successes = 0
        time.sleep(2)
    raise RuntimeError("Fleet controller failed readiness checks")


def update(reference):
    with ACTIVATION_LOCK.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if (restored := restore()) and active() and running_container()[0] != restored:
            restart_and_check(restored)
        if not active():
            raise RuntimeError("Start PXE Fleet before checking for updates")
        candidate = pull(reference)
        previous, _ = running_container()
        if candidate == previous:
            return "up-to-date"
        validate(candidate, FLEET_CONFIG)
        if not active():
            raise RuntimeError("PXE Fleet stopped during the update check")
        command("podman", "tag", previous, PREVIOUS, timeout=15)
        atomic_json(PENDING, {"previous": previous})
        try:
            command("podman", "tag", candidate, IMAGE, timeout=15)
        except ERRORS:
            restore()
            raise
        try:
            restart_and_check(candidate)
        except ERRORS as error:
            try:
                restore()
                restart_and_check(previous)
            except ERRORS as rollback_error:
                raise RuntimeError("Fleet update failed and the previous controller could not be verified") from rollback_error
            raise RuntimeError("Fleet update failed readiness checks. Restored the previous controller image.") from error
        clear_pending()
        return "updated"


def check():
    with MAINTENANCE_LOCK.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        status = Status(json.loads(CONFIG.read_text()), ROOT)
        result, error = "failed", None
        try:
            reference = image_source(LOADER)
            if not reference:
                raise ValueError("PXE Fleet has no registry image configured")
            result = update(reference)
        except ERRORS as failure:
            error = str(failure)
            print(error, file=sys.stderr)
        status.record(UNIT + ":update", error)
        status.record_activity(UNIT, "update", result)
        status.flush()
        return int(result == "failed")


if __name__ == "__main__":
    os.umask(0o077)
    if sys.argv[1:] == ["check"]:
        raise SystemExit(check())
    if len(sys.argv) >= 3 and sys.argv[1] == "prepare" and sys.argv[3:] in ([], ["--dashboard-recovery"]):
        prepare(Path(sys.argv[2]), dashboard_recovery=bool(sys.argv[3:]))
    else:
        raise SystemExit("Expected check or prepare CONFIG [--dashboard-recovery]")
