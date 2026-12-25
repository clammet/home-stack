"""Serve fixed appliance operations over a group-restricted systemd socket."""
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

if __package__:
    from . import dashboard_apps, runtime_update, storage_health
    from .controller import (APP_CONTROL_ACTIONS, CONFIG, MAINTENANCE_LOCK, POWEROFF_ACTIVE, POWEROFF_STATE,
                             POWEROFF_UNIT, ROOT, STOPPED_APPS, atomic_json, read_poweroff)
    from .fleet_update import UNIT as FLEET_UNIT, UPDATE_UNIT as FLEET_UPDATE_UNIT, image_source as fleet_image_source
    from .storage import POOL_ROOT, StorageUnavailable, child_path, ejected_disks
    from .web import appliance_ipv4, web_endpoints
else:
    import dashboard_apps, runtime_update, storage_health
    from controller import (APP_CONTROL_ACTIONS, CONFIG, MAINTENANCE_LOCK, POWEROFF_ACTIVE, POWEROFF_STATE,
                            POWEROFF_UNIT, ROOT, STOPPED_APPS, atomic_json, read_poweroff)
    from fleet_update import UNIT as FLEET_UNIT, UPDATE_UNIT as FLEET_UPDATE_UNIT, image_source as fleet_image_source
    from storage import POOL_ROOT, StorageUnavailable, child_path, ejected_disks
    from web import appliance_ipv4, web_endpoints

MAINTENANCE = {
    "reconcile": "home-stack.service",
    "update": "home-stack-update.service",
    "os-update": "home-stack-os-update.service",
    "usb-eject": "home-stack-usb-eject.service",
    "usb-scrub": "home-stack-usb-scrub.service",
}
WEB_PATHS = {"pihole": "/admin/", "openwisp": "/admin/", "transmission": "/transmission/web/"}
POWER_REQUESTS = {"poweroff:start": "poweroff", "poweroff:restart": "restart"}


def run(*args, timeout=5):
    return subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                          errors="replace", timeout=timeout, check=False)


def units_status(units):
    result = run("systemctl", "show", "--no-pager",
                 "--property=Id,LoadState,ActiveState,SubState,Result,Job,InvocationID,"
                 "ExecMainCode,ExecMainStatus,ExecMainExitTimestamp",
                 "--", *units)
    states = {}
    for block in result.stdout.strip().split("\n\n"):
        values = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        if "Id" in values:
            states[values.pop("Id")] = values
    return states


def cpu_sample():
    try:
        with Path(os.sep, "proc", "stat").open() as stream:
            counters = list(map(int, stream.readline().split()[1:9]))
        return sum(counters), counters[3] + counters[4]
    except (OSError, ValueError, IndexError):
        return None


def resources(start, report):
    proc = Path(os.sep, "proc")
    data = {"cores": os.cpu_count(), "disks": {}}
    end = cpu_sample()
    if start and end and end[0] > start[0]:
        data["cpu"] = max(0, min(100, round(100 * (1 - (end[1] - start[1]) / (end[0] - start[0])))))
    try:
        data["uptime"] = int(float((proc / "uptime").read_text().split()[0]))
        memory = {k: int(v.split()[0]) * 1024 for k, v in
                  (line.split(":", 1) for line in (proc / "meminfo").read_text().splitlines())}
        data["memory"] = {"total": memory["MemTotal"], "used": memory["MemTotal"] - memory["MemAvailable"]}
    except (OSError, ValueError, KeyError, IndexError):
        pass
    disks = {"system": ROOT}
    for name, mounted in (report or {}).get("mounted", {}).items():
        if mounted:
            disks[name] = POOL_ROOT / name
    for name, path in disks.items():
        try:
            usage = shutil.disk_usage(path)
            data["disks"][name] = {"total": usage.total, "used": usage.used}
        except OSError:
            continue
    return data


def fleet_image():
    try:
        return fleet_image_source(CONFIG.with_name("pxe-fleet-load-image.sh"))
    except (OSError, ValueError):
        return None


def overview(config, actions, app_updates, app_controls, services):
    start = cpu_sample()
    report, message = controller_readings()
    try:
        units = units_status([*services, POWEROFF_UNIT])
    except (OSError, subprocess.SubprocessError):
        units = {}
    try:
        address = appliance_ipv4(config["network"])
    except OSError:
        address = None
    direct = set()
    if "gateway_hosts" in config:
        if __package__:
            from . import proxy
        else:
            import proxy
        try:
            direct = proxy.direct_services(config)
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    return {"hostname": config["hostname"], "address": address, "report": report, "message": message,
            "poweroff": poweroff_status(units.get(POWEROFF_UNIT, {})),
            "storage_health": storage_health.read_report(),
            "resources": resources(start, report), "pools": dashboard_apps.pools(config),
            "applications": {a["name"]: dashboard_apps.describe(a) for a in config["apps"] if a["enabled"]},
            "fleet_image": fleet_image() if FLEET_UNIT in app_controls else None,
            "fleet_auto_update": config.get("fleet_auto_update") is True,
            "app_links": app_links(config, report, direct) if report else {},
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


def app_links(config, report, direct=()):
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
            if name not in direct:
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
    lines = (result.stdout or b"").splitlines()
    if lines:
        try:
            return json.loads(result.stdout), None
        except ValueError:
            pass
        try:
            report = json.loads(lines[0])
            for line in lines[1:]:
                try:
                    section, key, value = json.loads(line)
                except ValueError:
                    break  # A timeout can interrupt the final line.
                report[section][key] = value
            return report, None
        except (ValueError, KeyError, TypeError):
            pass
    return None, "The controller did not return a status report."


def controller_readings():
    try:
        result = run(sys.executable, str(CONFIG.with_name("controller.py")), "status", "--stream", timeout=15)
    except subprocess.TimeoutExpired as result:
        report, _ = status_report(result)
        return report, "Some live readings timed out."
    except OSError:
        return None, "Could not start the controller status check."
    return status_report(result)


def unit_busy(state):
    return (state.get("Job", "0") not in ("", "0") or
            state.get("ActiveState") in ("activating", "active", "deactivating", "reloading"))


def poweroff_status(unit):
    state = read_poweroff(POWEROFF_STATE)
    awaiting_start = state["phase"] == "queued" and time.monotonic() - state.get("queued_at", 0) < 6
    if (state["phase"] in ("queued", "stopping") and unit and not unit_busy(unit) and not awaiting_start) or (
            state["phase"] in ("powering-off", "restarting") and unit.get("ActiveState") == "failed"):
        state.update(phase="failed", error="The shutdown job stopped. Check the shutdown journal.",
                     apps={name: "failed" if step == "stopping" else step for name, step in state["apps"].items()})
    state.pop("queued_at", None)
    return {**state, "available": unit.get("LoadState") == "loaded"}


def poweroff_operation(request):
    if request != "poweroff:status" and request not in POWER_REQUESTS:
        return 404, {"error": "Unknown power operation."}
    reboot_jobs = [runtime_update.UNIT, "home-stack-os-update.service", "home-stack-runtime-reboot.timer"]
    units = units_status([POWEROFF_UNIT, *reboot_jobs] if request in POWER_REQUESTS else [POWEROFF_UNIT])
    unit = units.get(POWEROFF_UNIT, {})
    state = poweroff_status(unit)
    if request == "poweroff:status":
        return 200, state
    if not state["available"]:
        return 503, {"error": "The shutdown service is unavailable."}
    if unit_busy(unit) or state["phase"] in POWEROFF_ACTIVE:
        return 409, {"error": "A shutdown is already in progress."}
    if any(unit_busy(units.get(job, {})) for job in reboot_jobs):
        return 409, {"error": "An update is preparing to reboot the appliance."}
    queued = {"action": POWER_REQUESTS[request], "phase": "queued", "apps": {}}
    atomic_json(POWEROFF_STATE, {**queued, "queued_at": time.monotonic()})
    result = run("systemctl", "--no-ask-password", "--no-block", "start", "--", POWEROFF_UNIT)
    if result.returncode:
        error = "Could not queue the shutdown. Check the shutdown journal."
        atomic_json(POWEROFF_STATE, {**queued, "phase": "failed", "error": error})
        return 503, {"error": error}
    return 202, {**queued, "available": True}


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
            if name == "journal" and result.returncode == 0 and output in ("", "-- No entries --"):
                output = "No entries were retained for these units in the current boot. Check the appliance logging policy."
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


def save_application(data, settings):
    # Queue under the same lock the controller takes before reading config.
    with MAINTENANCE_LOCK.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 409, {"error": "The controller is busy. Try saving again after maintenance."}
        config = json.loads(CONFIG.read_text())
        if isinstance(data, dict) and data.get("name") == FLEET_UNIT:
            if not settings["fleet"] or not fleet_image():
                return 404, {"error": "PXE Fleet has no registry image configured."}
            changes = data.get("changes")
            if not isinstance(changes, dict) or changes.keys() != {"auto_update"} or type(changes["auto_update"]) is not bool:
                return 400, {"error": "Only the PXE Fleet scheduled update setting can be changed here."}
            current = config.get("fleet_auto_update") is True
            if data.get("revision") != ("enabled" if current else "disabled"):
                return 409, {"error": "PXE Fleet settings have changed. Reopen the settings and try again."}
            enabled = changes["auto_update"]
            if enabled != current:
                atomic_json(CONFIG, dict(config, fleet_auto_update=enabled))
            return 200, {"saved": enabled != current}
        try:
            candidate, job = dashboard_apps.change(config, settings, data, ROOT)
        except dashboard_apps.StaleSettings as error:
            return 409, {"error": str(error)}
        except ValueError as error:
            return 400, {"error": str(error)}
        name = data["name"]
        if candidate == config:
            return 200, {"saved": False}
        if "gateway_hosts" in config and web_endpoints(candidate["apps"]) != web_endpoints(config["apps"]):
            # Install default-deny rules before the new port can be published.
            if __package__:
                from . import proxy
            else:
                import proxy
            proxy.register_web_app(settings, candidate, name)
        else:
            atomic_json(CONFIG, candidate)
        if not job or (STOPPED_APPS / name).exists():
            return 200, {"saved": True, "pending": bool(job)}
        request = f"app-update:{name}" if job == "update" else f"app-control:{job}:{name}"
        try:
            code, body = dispatch(request, candidate, settings["fleet"], settings)
        except (OSError, subprocess.SubprocessError):
            code = 503
        if code != 202:
            return 200, {"saved": True, "warning": "Settings saved. Could not queue the job. " +
                         ("Check for updates manually." if job == "update" else "Start or restart the application.")}
        return code, {"saved": True, "job": job, **body}


def dispatch(request, config, fleet, settings=None):
    if request.startswith("poweroff:"):
        return poweroff_operation(request)
    if request.startswith("app-save:") and settings:
        return save_application(json.loads(request.partition(":")[2]), settings)
    if request.startswith("runtime-update:"):
        action = request.removeprefix("runtime-update:")
        if action == "check" or action.startswith("install:"):
            with open(runtime_update.STATE.with_suffix(".lock"), "a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                return runtime_release(action)
        return runtime_release(action)
    if request.startswith("proxy:") and settings and settings.get("proxy"):
        if __package__:
            from .proxy import operation
        else:
            from proxy import operation
        return operation(request, settings, config["apps"])
    actions = dict(MAINTENANCE)
    if not config["storage"].get("usb_uuid"):
        del actions["usb-scrub"], actions["usb-eject"]
    app_updates = {app["name"]: f"home-stack-update@{app['name']}.service"
                   for app in config["apps"] if app["enabled"]}
    app_controls = {name: {verb: f"home-stack-app-{verb}@{name}.service" for verb in APP_CONTROL_ACTIONS}
                    for name in app_updates}
    if fleet:
        app_controls[FLEET_UNIT] = dict.fromkeys(APP_CONTROL_ACTIONS, FLEET_UNIT)
        if fleet_image():
            app_updates[FLEET_UNIT] = FLEET_UPDATE_UNIT
    controlled_units = dict.fromkeys(unit for controls in app_controls.values() for unit in controls.values())
    services = [*actions.values(), *app_updates.values(), *controlled_units]
    if request == "status":
        return 200, overview(config, actions, app_updates, app_controls, services)
    kind, _, key = request.partition(":")
    if kind == "diagnostic":
        if key.startswith("job-"):
            unit = POWEROFF_UNIT if key == "job-poweroff" else actions.get(key.removeprefix("job-"))
            return diagnostic("journal", [unit]) if unit else (404, {"error": "Unknown maintenance job."})
        return diagnostic(key, [*services, "health-checker.service", runtime_update.UNIT])
    if kind == "app-journal" and key in app_controls:
        jobs = list(dict.fromkeys(app_controls[key].values()))
        if key in app_updates and app_updates[key] not in jobs:
            jobs.append(app_updates[key])
        return diagnostic("journal", jobs)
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
        if kind == "action" and key in ("usb-eject", "usb-scrub"):
            jobs = [actions["usb-eject"], actions["usb-scrub"]]
            if any(unit_busy(state) for state in units_status(jobs).values()):
                return 409, {"error": "Another USB operation is running."}
            if ejected_disks():
                return 409, {"error": "The USB mirror is already ejected."}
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
        settings = json.loads(Path(sys.argv[1]).read_text())
        operation = request[:-1].decode("ascii")
        if operation.startswith(("action:", "app-control:", "app-update:", "app-save:", "proxy:apply:",
                                 "runtime-update:install:")) or operation in (*POWER_REQUESTS, "proxy:test", "proxy:request"):
            with open("/run/home-stack-dashboard-apps.lock", "a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                phase = read_poweroff(POWEROFF_STATE)["phase"]
                if (operation not in POWER_REQUESTS and phase in POWEROFF_ACTIVE and
                        poweroff_status(units_status([POWEROFF_UNIT]).get(POWEROFF_UNIT, {}))["phase"] in POWEROFF_ACTIVE):
                    status, body = 409, {"error": "The appliance is shutting down."}
                else:
                    status, body = dispatch(operation, json.loads(CONFIG.read_text()), settings["fleet"], settings)
        else:
            status, body = dispatch(operation, json.loads(CONFIG.read_text()), settings["fleet"], settings)
    except (OSError, ValueError, subprocess.SubprocessError):
        status, body = 503, {"error": "The appliance diagnostics command failed or timed out."}
    print(json.dumps({"status": status, "body": body}))


if __name__ == "__main__":
    main()
