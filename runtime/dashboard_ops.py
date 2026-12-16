"""Serve fixed appliance operations over a group-restricted systemd socket."""
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys

if __package__:
    from . import runtime_update
    from .controller import APP_CONTROL_ACTIONS, CONFIG, ROOT
    from .storage import StorageUnavailable, child_path
    from .web import appliance_ipv4, web_endpoints
else:
    import runtime_update
    from controller import APP_CONTROL_ACTIONS, CONFIG, ROOT
    from storage import StorageUnavailable, child_path
    from web import appliance_ipv4, web_endpoints

MAINTENANCE = {
    "reconcile": "home-stack.service",
    "update": "home-stack-update.service",
    "os-update": "home-stack-os-update.service",
    "usb-scrub": "home-stack-usb-scrub.service",
}
WEB_PATHS = {"pihole": "/admin/", "openwisp": "/admin/", "transmission": "/transmission/web/"}
FLEET_UNIT = "pxe-fleet.service"


def run(*args, timeout=5):
    return subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                          errors="replace", timeout=timeout, check=False)


def units_status(units):
    result = run("systemctl", "show", "--no-pager", "--property=Id,LoadState,ActiveState,SubState,Result,Job",
                 "--", *units)
    states = {}
    for block in result.stdout.strip().split("\n\n"):
        values = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        if "Id" in values:
            states[values.pop("Id")] = values
    return states


def overview(config, actions, app_updates, app_controls, services):
    units = units_status(services)
    try:
        result = run(sys.executable, str(CONFIG.with_name("controller.py")), "status", "--no-wait", timeout=30)
    except subprocess.TimeoutExpired:
        report, message = None, "The app health check timed out."
    else:
        report, message = status_report(result)
    return {"hostname": config["hostname"], "report": report, "message": message,
            "app_links": app_links(config, report) if report else {},
            "actions": actions, "app_updates": app_updates, "app_controls": app_controls, "units": units}


def opencloud_url(name, generation):
    # OpenCloud keeps the canonical origin with each generation, including
    # when the LAN address changes after deployment.
    if not re.fullmatch(r"gen-[a-f0-9]{32}", generation):
        return None
    try:
        path = child_path(ROOT, Path(name) / generation / "server.env")
        with path.open() as environment:
            line = environment.readline(512).strip()
    except (OSError, StorageUnavailable):
        return None
    if re.fullmatch(r"OC_URL=https://[A-Za-z0-9][A-Za-z0-9.-]*(?::[0-9]{1,5})?/?", line):
        return line.removeprefix("OC_URL=").rstrip("/") + "/"
    return None


def app_links(config, report):
    endpoints = web_endpoints(config["apps"])
    try:
        lan_host = appliance_ipv4(config["network"])
    except OSError:
        lan_host = None
    links = {}
    for app in config["apps"]:
        name, kind = app["name"], app["kind"]
        status = report["apps"].get(name, {})
        if name not in endpoints or not status.get("healthy") or not status.get("active"):
            continue
        if "gateway_hosts" in config:
            if names := config["gateway_hosts"].get(name):
                links[name] = f"https://{names[0]}{WEB_PATHS.get(kind, '/')}"
            continue
        if kind == "opencloud":
            url = opencloud_url(name, status["active"]["data"])
            if url:
                links[name] = url
            continue
        host = app["settings"]["domain"] if kind == "openwisp" else lan_host
        if host:
            scheme, port = endpoints[name]
            authority = host if port == (443 if scheme == "https" else 80) else f"{host}:{port}"
            links[name] = f"{scheme}://{authority}{WEB_PATHS.get(kind, '/')}"
    return links


def status_report(result):
    try:
        report = json.loads(result.stdout)
        return report, None
    except ValueError:
        message = ("Maintenance is running. Refresh to check app health when it finishes."
                   if result.returncode == os.EX_TEMPFAIL else "The controller did not return a status report.")
        return None, message


def diagnostic(name, units):
    if name == "host":
        commands = [("uname", "-srmo"), ("free", "-h"),
                    ("df", "-hl", "-x", "tmpfs", "-x", "devtmpfs"),
                    ("lsblk", "-o", "NAME,SIZE,TYPE,FSTYPE,MOUNTPOINTS")]
    elif name == "containers":
        commands = [("podman", "ps", "--all", "--format", "table {{.Names}}\t{{.Image}}\t{{.Status}}")]
    elif name == "network":
        commands = [("ip", "-brief", "address"), ("ip", "route", "show"), ("ip", "-6", "route", "show")]
    elif name == "timers":
        commands = [("systemctl", "list-timers", "--all", "--no-pager", "--", "home-stack*.timer")]
    elif name == "journal":
        filters = ["--unit=" + unit for unit in units]
        commands = [("journalctl", "--boot", "--no-pager", "--lines=100", "--output=short-iso", *filters)]
    else:
        return 404, {"error": "Unknown diagnostic."}
    readings = []
    for args in commands:
        try:
            result = run(*args)
            output = (result.stdout + result.stderr).strip()
            readings.append({"name": " ".join(args), "code": result.returncode, "output": output[:24000]})
        except (OSError, subprocess.TimeoutExpired):
            readings.append({"name": " ".join(args), "code": 1, "output": "Command failed to start or timed out."})
    return 200, {"readings": readings}


def runtime_release(request):
    action, _, tag = request.partition(":")
    if action not in ("status", "check", "install") or (action == "install") != bool(tag):
        return 404, {"error": "Unknown runtime update action."}
    unit = runtime_update.UNIT
    state = units_status([unit]).get(unit, {})
    busy = state.get("Job", "0") not in ("", "0") or state.get("ActiveState") in ("activating", "active", "deactivating")
    if action != "status" and busy:
        return 409, {"error": "A Home Stack runtime update is already running."}
    if action == "check":
        try:
            runtime_update.check()
        except ValueError as error:
            return 503, {"error": str(error)}
        except OSError:
            return 503, {"error": "Could not reach GitHub to check for Home Stack updates."}
    if action == "install":
        if state.get("LoadState") != "loaded":
            return 503, {"error": "The Home Stack runtime installer service is unavailable."}
        try:
            runtime_update.prepare_install(tag)
        except ValueError as error:
            return 409, {"error": str(error)}
        result = run("systemctl", "--no-ask-password", "--no-block", "start", "--", unit)
        if result.returncode:
            error = "Could not start the Home Stack runtime installer. See Maintenance journal."
            runtime_update.record(tag, "failed", error)
            return 503, {"error": error}
        return 202, {**runtime_update.status(), "busy": True, "installer": True}
    status = runtime_update.status()
    install = status["install"]
    if not busy and install.get("phase") in ("queued", "installing"):
        status["install"] = dict(install, phase="failed", error="The runtime installer stopped. See Maintenance journal.")
    return 200, {**status, "busy": busy, "installer": state.get("LoadState") == "loaded"}


def dispatch(request, config, fleet, settings=None):
    if request.startswith("runtime-update:"):
        return runtime_release(request.removeprefix("runtime-update:"))
    if request.startswith("proxy:") and settings and settings.get("proxy"):
        if __package__:
            from .proxy import operation
        else:
            from proxy import operation
        return operation(request, settings, config["apps"])
    actions = dict(MAINTENANCE)
    if not config["storage"].get("usb_uuid"):
        del actions["usb-scrub"]
    app_updates = {app["name"]: f"home-stack-update@{app['name']}.service"
                   for app in config["apps"] if app["enabled"]}
    app_controls = {name: {verb: f"home-stack-app-{verb}@{name}.service" for verb in APP_CONTROL_ACTIONS}
                    for name in app_updates}
    if fleet:
        app_controls[FLEET_UNIT] = dict.fromkeys(APP_CONTROL_ACTIONS, FLEET_UNIT)
    controlled_units = dict.fromkeys(unit for controls in app_controls.values() for unit in controls.values())
    services = [*actions.values(), *app_updates.values(), *controlled_units]
    if request == "status":
        return 200, overview(config, actions, app_updates, app_controls, services)
    kind, _, key = request.partition(":")
    if kind == "diagnostic":
        return diagnostic(key, [*services, "health-checker.service", runtime_update.UNIT])
    command = "start"
    name = key
    if kind == "app-control":
        verb, _, name = key.partition(":")
        unit = app_controls.get(name, {}).get(verb)
        if name == FLEET_UNIT:
            command = verb  # Fleet is a systemd service. Other apps queue a controller job.
    else:
        unit = {"action": actions, "app-update": app_updates}.get(kind, {}).get(key)
    if unit:
        if kind in ("app-control", "app-update"):
            controls = set(app_controls[name].values())
            jobs = controls | ({app_updates[name]} if name in app_updates else set())
            states = units_status(sorted(jobs))
            if any(state.get("Job", "0") not in ("", "0") or
                   state.get("ActiveState") in ("activating", "deactivating", "reloading")
                   for state in states.values()):
                return 409, {"error": "An application action is already running."}
            if kind == "app-control":
                failed = sorted(job for job in controls if states.get(job, {}).get("ActiveState") == "failed")
                if failed:
                    run("systemctl", "--no-ask-password", "reset-failed", "--", *failed)
        result = run("systemctl", "--no-ask-password", "--no-block", command, "--", unit)
        if result.returncode:
            return 503, {"error": (result.stderr.strip() or f"Could not queue {unit}.")[:2000]}
        return 202, {"unit": unit}
    return 404, {"error": "Unknown operation."}


def main():
    limit = 32 * 1024 + 64
    request = sys.stdin.buffer.readline(limit + 1)
    if len(request) > limit or not request.endswith(b"\n"):
        return
    try:
        config = json.loads(CONFIG.read_text())
        settings = json.loads(Path(sys.argv[1]).read_text())
        operation = request[:-1].decode("ascii")
        if operation.startswith(("app-control:", "app-update:")):
            with open("/run/home-stack-dashboard-apps.lock", "a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                status, body = dispatch(operation, config, settings["fleet"], settings)
        elif operation.startswith(("runtime-update:check", "runtime-update:install:")):
            with open(runtime_update.STATE.with_suffix(".lock"), "a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                status, body = dispatch(operation, config, settings["fleet"], settings)
        else:
            status, body = dispatch(operation, config, settings["fleet"], settings)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        status, body = 503, {"error": "The appliance diagnostics command failed or timed out."}
    print(json.dumps({"status": status, "body": body}))


if __name__ == "__main__":
    main()
