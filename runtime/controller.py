#!/usr/bin/env python3
"""Crash-recoverable multi-container updates. Uses only the Python standard library."""
import argparse
import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
import fcntl
import hashlib
import http.client
import json
import os
from pathlib import Path
import shutil
import secrets
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit
import uuid
import xml.etree.ElementTree as ET

if __package__:
    from .applications import environment_files, pihole_preferences
    from .images import (OPENWISP_ROLES, deployment_name, image_references, jellyfin_ports,
                         openwisp_release_version, transmission_ports)
    from .storage import Storage, StorageUnavailable, USB_EJECTED, child_path, usb_access
    from .web import appliance_ipv4
else:
    from applications import environment_files, pihole_preferences
    from images import (OPENWISP_ROLES, deployment_name, image_references, jellyfin_ports,
                        openwisp_release_version, transmission_ports)
    from storage import Storage, StorageUnavailable, USB_EJECTED, child_path, usb_access
    from web import appliance_ipv4

ROOT = Path("/var/lib/home-stack")
CONFIG = Path("/etc/home-stack/config.json")
STOPPED_APPS = Path("/run/home-stack-stopped")
MAINTENANCE_LOCK = Path(os.sep, "run", "home-stack.lock")
POWEROFF_UNIT = "home-stack-poweroff.service"
POWEROFF_STATE = MAINTENANCE_LOCK.with_name("home-stack-poweroff.json")
POWEROFF_ACTIVE = ("queued", "stopping", "powering-off", "restarting")
APP_CONTROL_ACTIONS = ("start", "stop", "restart")
CANARY = "home-stack-health.test"
CANARY_IP = "192.0.2.1"
TRANSMISSION_MEDIA_PATH = "/media/transmission"
SERIAL_BY_ID = Path(os.sep, "dev", "serial", "by-id")
GATEWAY_DNS = ".gateway-dns"


def image_ids(image):
    return set(image.values()) if isinstance(image, dict) else {image}


def image_key(image):
    if isinstance(image, dict):
        return "group:" + hashlib.sha256(json.dumps(image, sort_keys=True).encode()).hexdigest()
    return image


def command(*args, check=True, timeout=900):
    result = subprocess.run(args, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    if check and result.returncode:
        # Arguments can include paths to secrets, but never secret values.
        raise RuntimeError(f"{args[0]} failed (exit {result.returncode})")
    return result.stdout.strip() if check else result.returncode


def mount_args(mounts):
    return [arg for source, target, mode in mounts for arg in ("--volume", f"{source}:{target}:{mode}")]


def mounts_match(info, mounts):
    return all(any(entry.get("Source") == str(source) and entry.get("Destination") == target
                   and ("ro" not in mode.split(",") or entry.get("RW") is False)
                   for entry in info.get("Mounts", [])) for source, target, mode in mounts)


def atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with tmp.open("w") as stream:
        os.chmod(tmp, 0o600)
        json.dump(value, stream)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(tmp, path)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def skip_name(data, offset):
    for _ in range(128):
        if offset >= len(data):
            raise ValueError("Truncated DNS name")
        size = data[offset]
        if size & 0xC0 == 0xC0:
            if offset + 1 >= len(data):
                raise ValueError("Truncated DNS pointer")
            return offset + 2
        if size & 0xC0:
            raise ValueError("Invalid DNS label")
        offset += 1
        if not size:
            return offset
        offset += size
    raise ValueError("Invalid DNS name")


def dns_answers(data, ident):
    if len(data) < 12:
        raise ValueError("Truncated DNS header")
    rid, flags, questions, answers, _, _ = struct.unpack("!6H", data[:12])
    if rid != ident or not flags & 0x8000 or flags & 0x020F or questions != 1:
        raise ValueError("Invalid, truncated, or failed DNS response")
    offset = skip_name(data, 12) + 4
    addresses = []
    for _ in range(answers):
        offset = skip_name(data, offset)
        kind, cls, _, size = struct.unpack("!HHIH", data[offset:offset + 10])
        offset += 10
        payload = data[offset:offset + size]
        if len(payload) != size:
            raise ValueError("Truncated DNS answer")
        if kind == 1 and cls == 1 and size == 4:
            addresses.append(socket.inet_ntoa(payload))
        offset += size
    return addresses


def receive(sock, size):
    data = b""
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise ValueError("Truncated TCP DNS response")
        data += chunk
    return data


def dns_probe(tcp=False, domain=CANARY):
    ident = int.from_bytes(os.urandom(2), "big")
    name = b"".join(bytes([len(p)]) + p.encode() for p in domain.split(".")) + b"\0"
    packet = struct.pack("!6H", ident, 0x100, 1, 0, 0, 0) + name + struct.pack("!HH", 1, 1)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM if tcp else socket.SOCK_DGRAM) as sock:
        sock.settimeout(3)
        sock.connect(("127.0.0.1", 53))
        if tcp:
            sock.sendall(struct.pack("!H", len(packet)) + packet)
            data = receive(sock, struct.unpack("!H", receive(sock, 2))[0])
        else:
            sock.send(packet)
            data = sock.recv(4096)
    return CANARY_IP in dns_answers(data, ident)


class LocalRedirect(urllib.request.HTTPRedirectHandler):
    """A health check must not follow a container to a different service."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        if (target.scheme, target.netloc) != (req.type, req.host):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class App:
    def __init__(self, config, app, root=ROOT, storage=None, *, read_only=False):
        self.config, self.app = config, app
        self.storage = storage if storage is not None else Storage(config.get("storage", {}), command)
        self.name = "home-stack-" + app["name"]
        self.root = root / app["name"]
        self.read_only = read_only
        if not read_only:
            self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "state.json"
        self.state = json.loads(self.path.read_text()) if self.path.exists() else {
            "active": None, "previous": None, "pending": None, "failed": {}, "images": []}
        self.saved = json.dumps(self.state, sort_keys=True) if self.path.exists() else None

    def save(self):
        value = json.dumps(self.state, sort_keys=True)
        if value != self.saved:
            atomic_json(self.path, self.state)
            self.saved = value

    def data(self, generation):
        import re
        if not re.fullmatch(r"gen-[a-f0-9]{32}", generation["data"]):
            raise ValueError("Invalid generation path")
        path = self.root / generation["data"]
        if path.is_symlink():
            raise ValueError("Generation cannot be a symlink")
        return path

    def storage_pools(self):
        pool = self.app.get("bulk_pool")
        return (pool,) if pool else ()

    def check_storage(self):
        self.bulk_root()

    def bulk_root(self):
        if pool := self.app.get("bulk_pool"):
            root = child_path(self.storage.path(pool), Path("apps") / self.app["name"])
            try:
                marker = child_path(root, ".home-stack-owner.json")
                owner = json.loads(marker.read_text()) if marker.exists() else None
                if owner is not None:
                    if not isinstance(owner, str) or owner != self.state.get("bulk_owner"):
                        raise ValueError
                elif root.exists() and any(root.iterdir()):
                    raise ValueError
                elif any(g and g.get("bulk_uuid") == self.storage.identities[pool]
                         for g in (self.state["active"], self.state["previous"], self.state["pending"])):
                    raise StorageUnavailable("Managed bulk data is missing from its pool")
            except (OSError, ValueError):
                raise StorageUnavailable("Bulk directory belongs to another installation or needs recovery") from None
            return root
        return None

    def prepare_bulk_root(self):
        if (root := self.bulk_root()) and not (marker := root / ".home-stack-owner.json").exists():
            self.state.setdefault("bulk_owner", uuid.uuid4().hex)
            self.save()
            atomic_json(marker, self.state["bulk_owner"])

    def check_placement(self, generation):
        expected = self.storage.identities.get(self.app.get("bulk_pool"))
        if generation.get("bulk_uuid") != expected:
            raise RuntimeError("The configured bulk filesystem does not match the stored application generation")

    def bulk_data(self, generation):
        self.check_placement(generation)
        if root := self.bulk_root():
            return child_path(root, self.data(generation).name)
        return None

    def restart_policy(self):
        return "on-failure" if self.storage_pools() else "always"

    def container_dns(self):
        # Keep the host and Pi-hole independent of the service on port 53.
        if self.app["kind"] == "pihole":
            return [], []
        pihole = next((app["settings"] for app in self.config.get("apps", [])
                       if app["enabled"] and app["kind"] == "pihole"), None)
        if not pihole:
            return [], []
        forwarding = pihole.get("conditional_forwarding")
        if not (forwarding or pihole.get("local_records") or self.config.get("gateway_dns_names")):
            return [], []
        server = "127.0.0.1" if self.app["network"] == "host" else appliance_ipv4(self.config["network"])
        search = [forwarding["domain"]] if forwarding else []
        if (domain := self.config.get("domain")) and domain not in search:
            search.append(domain)
        if search and isinstance(self, GroupApp):
            # Explicit --dns-search replaces Podman's default. Resolve service aliases first.
            search.insert(0, "dns.podman")
        return [server], search

    def dns_args(self):
        servers, search = self.container_dns()
        return [arg for flag, values in (("--dns", servers), ("--dns-search", search))
                for value in values for arg in (flag, value)]

    def container_matches(self, info, image):
        if not info or not info["State"]["Running"] or info["Image"] != image:
            return False
        # Podman records explicit flags here, even when Aardvark handles the queries.
        host = info.get("HostConfig", {})
        return (host.get("Dns") or [], host.get("DnsSearch") or []) == self.container_dns()

    def mount_specs(self, generation):
        result = [(self.data(generation), self.app["data_path"], "Z")]
        if bulk := self.bulk_data(generation):
            result.append((bulk, "/bulk", "Z"))
        if self.app["kind"] == "pihole" and "gateway_dns_names" in self.config:
            result.append((self.root.parent / GATEWAY_DNS, "/run/home-stack-dns", "ro,Z"))
        return result

    def serial_mounts(self):
        setup = self.app.get("setup")
        if self.app["kind"] != "homeassistant":
            return []
        names = {values["serial_by_id"] for integration in (setup or {}).get("integrations", [])
                 for values in integration["steps"].values() if "serial_by_id" in values}
        names.update(self.app["settings"].get("serial_by_id", []))
        mounts = []
        for name in sorted(names):
            target = SERIAL_BY_ID / name
            source = target.resolve()
            if source.is_char_device():
                # Follow the host symlink while keeping its stable name in HA.
                mounts.append((source, str(target), "rw"))
        return mounts

    def inspect(self, name=None):
        try:
            return json.loads(command("podman", "container", "inspect", name or self.name, timeout=30))[0]
        except (RuntimeError, ValueError, IndexError):
            return None

    def matches(self, generation):
        info = self.inspect()
        mounts = self.mount_specs(generation) + self.serial_mounts()
        return self.container_matches(info, generation["image"]) and mounts_match(info, mounts)

    def container_names(self):
        return (self.name,)

    def stop(self):
        # Stop writers before their dependencies. Ignore only absent containers.
        for name in self.container_names():
            command("podman", "stop", "--ignore", "--time", "60", name, timeout=90)

    def remove(self):
        command("podman", "rm", "--force", "--ignore", self.name, timeout=90)

    def start(self, generation):
        mounts = self.mount_specs(generation)
        if not all(source.is_dir() for source, _, _ in mounts):
            raise RuntimeError("Generation data missing; refusing an empty replacement")
        a = self.app
        args = ["--network", a["network"], *self.dns_args(), "--env-file", str(CONFIG.parent / (a["name"] + ".env")),
                *mount_args(mounts + self.serial_mounts())]
        self.stop()
        self.remove()
        if a["privileged"]:
            args.append("--privileged")
        ports = a["ports"]
        image_args = []
        if a["kind"] == "pihole":
            ports = ["53:53/udp", "53:53/tcp", f"{a['settings']['web_port']}:80/tcp"]
            for path, options in (("/var/log", "size=16m,mode=0755"), ("/run", "size=16m,mode=0755"),
                                  ("/tmp", "size=128m,mode=1777"), ("/var/tmp", "size=16m,mode=1777")):
                args.extend(("--tmpfs", f"{path}:rw,nosuid,nodev,{options}"))
        elif a["kind"] == "mosquitto":
            ports = ["1883:1883/tcp"]
        elif a["kind"] == "homeassistant":
            # Host D-Bus must not be relabelled; the upstream container requires host privileges.
            args.extend(("--volume", "/run/dbus:/run/dbus:ro"))
        elif a["kind"] == "transmission":
            ports = transmission_ports(a)
            args.append("--security-opt=no-new-privileges")
            # Override the image's default --download-dir argument without
            # overriding the owner's saved download directory.
            image_args = ["--config-dir", self.app["data_path"]]
        elif a["kind"] == "jellyfin":
            ports = jellyfin_ports(a)
            args.extend(("--image-volume=ignore", "--security-opt=no-new-privileges",
                         "--env", "JELLYFIN_FFMPEG=/home-stack-ffmpeg/ffmpeg"))
        for port in ports:
            args.extend(("--publish", port))
        # Detached conmon must survive the controller oneshot's service cgroup.
        command("systemd-run", "--scope", "--quiet", "--collect", "--slice=machine.slice",
                "--unit=" + self.name + "-" + uuid.uuid4().hex,
                "podman", "run", "--detach", "--name", self.name, "--pull=never",
                "--restart=" + self.restart_policy(), "--log-driver=none", "--health-cmd=none",
                *args, generation["image"], *image_args, timeout=180)

    def healthy(self):
        try:
            info = self.inspect()
            if not info or not info["State"]["Running"]:
                return False
            kind = self.app["kind"]
            if kind == "pihole":
                if not dns_probe() or not dns_probe(tcp=True):
                    return False
                url = f"http://127.0.0.1:{self.app['settings']['web_port']}/admin/"
            elif kind == "mosquitto":
                with socket.create_connection(("127.0.0.1", 1883), timeout=5):
                    return True
            elif kind == "homeassistant":
                url = "http://127.0.0.1:8123/"
            elif kind == "jellyfin":
                url = f"http://127.0.0.1:{self.app['settings']['web_port']}/health"
            elif self.app["health"]["kind"] == "tcp":
                with socket.create_connection(("127.0.0.1", self.app["health"]["port"]), timeout=5):
                    return True
            else:
                url = self.app["health"]["url"]
            handlers = [urllib.request.ProxyHandler({})]
            if kind == "container":
                handlers.append(LocalRedirect())
            opener = urllib.request.build_opener(*handlers)
            with opener.open(url, timeout=5) as response:
                # Jellyfin also returns HTTP 200 while running startup migrations.
                return response.status == 200 and (kind != "jellyfin" or response.read(32).strip() == b"Healthy")
        except (OSError, ValueError, RuntimeError, struct.error, subprocess.TimeoutExpired):
            return False

    def wait_healthy(self):
        deadline = time.monotonic() + self.config["updates"]["health_timeout_seconds"]
        successes = 0
        while time.monotonic() < deadline:
            self.check_storage()
            successes = successes + 1 if self.healthy() else 0
            if successes >= self.config["updates"]["health_successes"]:
                return True
            time.sleep(5)
        return False

    def boot_health_problem(self):
        return None if self.healthy() else "readiness probe failed"

    def image(self, reference):
        return json.loads(command("podman", "image", "inspect", reference, timeout=30))[0]["Id"]

    def resolve_images(self, references):
        return self.image(references["server"])

    def pull_images(self):
        for reference in dict.fromkeys(image_references(self.app).values()):
            command("podman", "pull", reference)

    def seed_pihole(self, directory, image):
        settings = self.app["settings"]
        # FTL reads TOML once, then owns it. Generate the password hash with the
        # actual image in isolation. No password in argv or the service environment.
        toml = directory / "pihole.toml"
        with toml.open("w") as stream:
            for section, fields in pihole_preferences(settings).items():
                print(f"[{section}]", file=stream)
                for key, value in fields.items():
                    print(f"{key} = {json.dumps(value)}", file=stream)
        with tempfile.NamedTemporaryFile(mode="w", dir=self.root) as password:
            password.write("FTLCONF_webserver_api_password=" + settings["admin_password"] + "\n")
            password.flush()
            command("podman", "run", "--rm", "--network=none", "--log-driver=none",
                    "--env-file", password.name, "--volume", f"{directory}:/etc/pihole:Z",
                    "--entrypoint=sh", image, "-ec",
                    'pihole-FTL >/dev/null && unset FTLCONF_webserver_api_password && '
                    'test -n "$(pihole-FTL --config webserver.api.pwhash)"')

    def seed(self, directory, image=None):
        if self.app["kind"] == "pihole":
            if self.app["settings"].get("seed_preferences"):
                self.seed_pihole(directory, image)
            lists = self.app["settings"]["adlists"]
            if lists is not None:
                (directory / "adlists.list").write_text("".join(item + "\n" for item in lists))
        elif self.app["kind"] == "homeassistant":
            (directory / "configuration.yaml").write_text("default_config:\nautomation: !include automations.yaml\nscript: !include scripts.yaml\nscene: !include scenes.yaml\n")
            for name, content in (("automations.yaml", "[]\n"), ("scripts.yaml", "{}\n"), ("scenes.yaml", "[]\n")):
                (directory / name).write_text(content)
        elif self.app["kind"] == "mosquitto":
            root = Path(self.app["data_path"])
            for name in ("config", "data"):
                (directory / name).mkdir()
            configuration = ("listener 1883 0.0.0.0\nallow_anonymous false\n"
                             f"password_file {root / 'config' / 'passwords'}\n"
                             f"persistence true\npersistence_location {root / 'data'}/\n"
                             "autosave_interval 300\nlog_dest stdout\nlog_type error\nlog_type warning\n")
            (directory / "config" / "mosquitto.conf").write_text(configuration)
            passwords = directory / "config" / "passwords"
            passwords.write_text("".join(user["username"] + ":" + user["password"] + "\n"
                                         for user in self.app["settings"]["users"]))
            passwords.chmod(0o600)
            # Convert the private temporary plaintext file in place; secrets never
            # appear in argv, stdout, or the process environment.
            try:
                command("podman", "run", "--rm", "--network=none", "--user=0",
                        "--entrypoint=mosquitto_passwd", "--volume", f"{directory}:{root}:Z",
                        image or self.image(self.app["image"]), "-H", "sha512-pbkdf2", "-U",
                        str(root / "config" / "passwords"))
            except BaseException:
                passwords.unlink(missing_ok=True)
                raise
        for name, encoded in (self.app.get("seed") or {}).get("files", {}).items():
            # Build-time validation is repeated at the write boundary.
            relative = Path(name)
            if relative.is_absolute() or ".." in relative.parts or any(p.startswith(".") for p in relative.parts):
                raise ValueError("Invalid seed filename")
            target = directory / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(base64.b64decode(encoded, validate=True))
            target.chmod(0o600)
        if self.app["kind"] == "mosquitto":
            for path in [directory, *directory.rglob("*")]:
                os.chown(path, 1883, 1883)
                path.chmod(0o750 if path.is_dir() else 0o640)

    def setup(self):
        # Only first deployment opens a setup session. An existing installation
        # (including one without a checkpoint) never implicitly starts a new one.
        if not self.state.get("setup_pending") or not self.app.get("setup"):
            return
        # The running HA image supplies aiohttp; no additional host packages.
        try:
            result = subprocess.run(
                ["podman", "exec", "--interactive", self.name, "python", "-c",
                 (CONFIG.parent / "ha_setup.py").read_text()],
                input=json.dumps(self.app["setup"]), text=True, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, timeout=120)
            progress = json.loads(result.stdout)
            if result.returncode or progress.get("status") not in ("waiting", "complete", "error"):
                raise ValueError
            for field in ("pending", "errors"):
                entries = progress.get(field)
                if not isinstance(entries, list) or not all(isinstance(entry, str) for entry in entries):
                    raise ValueError
        except subprocess.TimeoutExpired:
            error = "setup_timed_out"
        except OSError:
            error = "setup_could_not_start"
        except (ValueError, AttributeError):
            error = "setup_result_unavailable"
        else:
            error = None
        if error:
            progress = {"status": "error", "pending": [], "errors": [error]}
        atomic_json(self.root / "setup.json", progress)
        if progress["status"] == "complete":
            self.state.pop("setup_pending")
            self.save()
        if progress["status"] == "error":
            errors = progress["errors"]
            codes = ", ".join(errors[:3])
            if len(errors) > 3:
                codes += f" and {len(errors) - 3} more"
            raise RuntimeError(f"Home Assistant setup failed ({codes})" if codes else "Home Assistant setup failed")

    def setup_status(self):
        manifest = self.app.get("setup")
        path = self.root / "setup.json"
        if self.app["kind"] != "homeassistant" or not manifest or not path.exists():
            return None
        progress = json.loads(path.read_text())
        errors = set(progress.get("errors", []))
        progress["collision_targets"] = {
            code: item["entity_id"] for index, item in enumerate(manifest.get("entities", []))
            if (code := f"entity_name_collision:{index}") in errors
        }
        return progress


    def rollback_pending(self):
        pending = self.state["pending"]
        if not pending:
            return
        if not pending.get("storage_interrupted"):
            self.state["failed"][image_key(pending["image"])] = time.time()
        self.save()
        if self.state["active"]:
            self.start(self.state["active"])
            if not self.wait_healthy():
                raise RuntimeError("Rollback failed health checks; recovery will retry")
        else:
            self.stop()
            self.remove()
        self.state["pending"] = None
        self.save()
        self.cleanup()

    def deploy(self, image):
        old = self.state["active"]
        candidate = {"image": image, "data": "gen-" + uuid.uuid4().hex}
        if pool := self.app.get("bulk_pool"):
            candidate["bulk_uuid"] = self.storage.identities[pool]
        if old:
            self.check_placement(old)
        self.prepare_bulk_root()
        self.state["images"] = sorted(set(self.state["images"]) | image_ids(image))
        self.save()
        try:
            self.stop()
            if old:
                command("cp", "--archive", "--reflink=auto", str(self.data(old)), str(self.data(candidate)))
                if bulk := self.bulk_data(candidate):
                    command("cp", "--archive", "--reflink=auto", str(self.bulk_data(old)), str(bulk))
            else:
                self.data(candidate).mkdir(mode=0o700)
                if bulk := self.bulk_data(candidate):
                    bulk.mkdir(parents=True, mode=0o700)
                self.seed(self.data(candidate), image)
            os.sync()
            self.state["pending"] = candidate
            self.save()  # journal is durable before any candidate touches its database
            self.start(candidate)
            if not self.wait_healthy():
                raise RuntimeError("Candidate failed health probation; restored previous image and data")
            if not old and self.app.get("setup"):
                self.state["setup_pending"] = True
            self.state.update(active=candidate, previous=old, pending=None)
            self.save()
        except StorageUnavailable:
            if self.state["pending"]:
                self.state["pending"]["storage_interrupted"] = True
                self.save()
            raise
        except Exception:
            if self.state["pending"]:
                self.rollback_pending()
            elif old:
                self.start(old)
            raise
        self.cleanup()

    def cooldown(self, image):
        return time.time() - self.state["failed"].get(image_key(image), 0) < self.config["updates"]["retry_failed_after_hours"] * 3600

    def bootstrap(self):
        references, archives = {}, []
        for component, reference in image_references(self.app).items():
            archive = self.root / ("bootstrap.tar" if component == "server" else "bootstrap-" + component + ".tar")
            if archive.exists():
                command("podman", "load", "--input", str(archive))
                reference = "localhost/home-stack-" + deployment_name(self.app, component) + ":build"
                archives.append(archive)
            else:
                command("podman", "pull", reference)
            references[component] = reference
        image = self.resolve_images(references)
        if self.cooldown(image):
            raise RuntimeError("Initial image failed; waiting for retry cooldown")
        if image_key(image) in self.state["failed"]:
            # An initially broken bundled release must not trap the appliance
            # on that release forever. Pull again after its retry cooldown.
            self.pull_images()
            image = self.resolve_images(image_references(self.app))
        self.deploy(image)
        for archive in archives:
            archive.unlink(missing_ok=True)
        for component in references:
            command("podman", "untag", "localhost/home-stack-" + deployment_name(self.app, component) + ":build", check=False)

    def settings_pending(self):
        return self.app.get("settings_revision") != self.state.get("settings_revision")

    def apply_environment(self):
        # config.json is the transaction boundary. Rebuild derived files under the
        # maintenance lock, including on retry after an interrupted save.
        for filename, content in environment_files(self.config, self.app).items():
            with tempfile.NamedTemporaryFile(mode="w", dir=CONFIG.parent, delete=False) as stream:
                staged = Path(stream.name)
                try:
                    stream.write(content)
                    stream.flush()
                    os.fsync(stream.fileno())
                    staged.replace(CONFIG.parent / filename)
                finally:
                    staged.unlink(missing_ok=True)

    def apply_settings(self):
        revision = self.app.get("settings_revision")
        active = self.state["active"]
        if active:
            try:
                self.apply_environment()
                self.stop()
                self.start(active)
                if not self.wait_healthy():
                    raise RuntimeError("New settings failed health checks")
            except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as error:
                # Restore settings against the same data, never a previous image generation.
                if "restore_settings" not in self.app:
                    raise
                self.app.update(self.app.pop("restore_settings"))
                self.app["revision"] = secrets.token_hex(16)
                self.apply_environment()
                atomic_json(CONFIG, self.config)
                self.stop()
                self.start(active)
                if not self.wait_healthy():
                    raise RuntimeError("Restored previous settings but the application is unhealthy") from error
                raise RuntimeError("Settings rejected. Previous settings restored.") from error
        else:
            self.apply_environment()
            if self.state.get("attempted_settings") != revision:
                self.state.update(failed={}, attempted_settings=revision)
                self.save()
            self.bootstrap()
        if self.app.pop("restore_settings", None) is not None:
            atomic_json(CONFIG, self.config)
        self.state["settings_revision"] = revision
        self.save()

    def reconcile(self):
        self.check_storage()
        for generation in (self.state["active"], self.state["previous"], self.state["pending"]):
            if generation:
                self.check_placement(generation)
        if self.state["pending"]:
            self.rollback_pending()
            # Surface the interruption even if the old generation recovered.
            raise RuntimeError("Recovered interrupted deployment; previous generation restored")
        if self.settings_pending():
            self.apply_settings()
            return
        if not self.state["active"]:
            self.bootstrap()
            return
        active = self.state["active"]
        if self.matches(active) and self.healthy():
            self.cleanup()
            return
        self.start(active)
        if self.wait_healthy():
            return
        previous = self.state["previous"]
        if previous:
            self.state.update(active=previous, previous=None, pending=active)
            self.save()
            self.rollback_pending()
            raise RuntimeError("Unhealthy active generation rolled back to previous image and data")
        raise RuntimeError("Unhealthy application without a rollback generation")

    def update(self):
        self.reconcile()
        self.pull_images()
        image = self.resolve_images(image_references(self.app))
        if image == self.state["active"]["image"]:
            return
        self.state["images"] = sorted(set(self.state["images"]) | image_ids(image))
        self.save()
        if self.cooldown(image):
            raise RuntimeError("Rejected image remains in retry cooldown")
        self.deploy(image)

    def cleanup(self):
        retained = [g for g in (self.state["active"], self.state["previous"], self.state["pending"]) if g]
        paths = {self.data(g) for g in retained}
        images = set().union(*(image_ids(g["image"]) for g in retained))
        protected = set(images)
        for app in self.config["apps"]:
            state_path = self.root.parent / app["name"] / "state.json"
            if state_path.exists():
                other = json.loads(state_path.read_text())
                for generation in (other["active"], other["previous"], other["pending"]):
                    if generation:
                        protected.update(image_ids(generation["image"]))
        for path in self.root.glob("gen-*"):
            if path not in paths and path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
        if root := self.bulk_root():
            names = {g["data"] for g in retained}
            for path in root.glob("gen-*"):
                if path.name not in names and path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path)
        for image in set(self.state["images"]) - protected:
            if command("podman", "image", "exists", image, check=False, timeout=30) == 0:
                if command("podman", "image", "rm", image, check=False, timeout=60) != 0:
                    images.add(image)
        self.state["images"] = sorted(images)
        self.state["failed"] = dict(sorted(self.state["failed"].items(), key=lambda p: p[1])[-32:])
        self.save()


class TransmissionApp(App):
    def mount_specs(self, generation):
        return [(self.data(generation), "/config", "Z"),
                (self.bulk_data(generation), "/downloads", "z")]

    def seed(self, directory, image=None):
        bulk = self.bulk_root() / directory.name
        for name in ("complete", "incomplete"):
            (bulk / name).mkdir(mode=0o700)
        settings = self.app["settings"]
        credentials = self.root / "initial-admin.json"
        if credentials.exists():
            login = json.loads(credentials.read_text())
        else:
            login = {"username": settings["rpc_username"],
                     "password": settings["rpc_password"] or secrets.token_urlsafe(32)}
            atomic_json(credentials, login)
        atomic_json(directory / "settings.json", {
            "rpc-authentication-required": True,
            "rpc-username": login["username"],
            "rpc-password": login["password"],
            "rpc-whitelist-enabled": False,
            "download-dir": "/downloads/complete",
            "incomplete-dir": "/downloads/incomplete",
            "incomplete-dir-enabled": True,
            "port-forwarding-enabled": False,
        })
        for path in (directory, directory / "settings.json", bulk, bulk / "complete", bulk / "incomplete"):
            os.chown(path, 1000, 1000)

    def healthy(self):
        info = self.inspect()
        if not info or not info["State"]["Running"]:
            return False
        url = f"http://127.0.0.1:{self.app['settings']['web_port']}/transmission/rpc"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(url, timeout=5):
                return False
        except urllib.error.HTTPError as error:
            with error:
                return error.code == 401 and error.headers.get("WWW-Authenticate", "").startswith("Basic ")
        except (OSError, ValueError):
            return False


class JellyfinApp(App):
    def storage_pools(self):
        pools = [pool for pool, folder in self.app["settings"]["media"].items() if folder is not None]
        if source := self.transmission_source():
            pools.append(source["bulk_pool"])
        return tuple(dict.fromkeys(pools))

    def transmission_source(self):
        if name := self.app["settings"].get("transmission"):
            return next(app for app in self.config["apps"] if app["name"] == name)
        return None

    def media_paths(self):
        return {pool: child_path(self.storage.path(pool), folder)
                for pool, folder in self.app["settings"]["media"].items() if folder is not None}

    def transmission_downloads(self):
        if source := self.transmission_source():
            transmission = TransmissionApp(self.config, source, self.root.parent, self.storage, read_only=self.read_only)
            if not (active := transmission.state["active"]):
                raise StorageUnavailable("Jellyfin is waiting for Transmission's first download generation")
            downloads = child_path(transmission.bulk_data(active), "complete")
            if not downloads.is_dir():
                raise StorageUnavailable("Transmission's completed downloads directory is unavailable")
            return downloads
        return None

    def check_storage(self):
        paths = self.media_paths()
        if (self.state["active"] or self.state["pending"]) and not all(path.is_dir() for path in paths.values()):
            raise StorageUnavailable("A Jellyfin media directory is unavailable")
        self.transmission_downloads()

    def seed(self, directory, image=None):
        super().seed(directory, image)
        for path in self.media_paths().values():
            path.mkdir(parents=True, exist_ok=True, mode=0o755)

    def wait_healthy(self):
        if not super().wait_healthy():
            return False
        pending = self.state["pending"]
        if self.state["active"] or not pending or not self.transmission_source():
            return True
        library = self.data(pending) / "root" / "default" / "Transmission Downloads"
        if library.exists():
            return True  # An explicit seed takes precedence.
        # Jellyfin must initialize its database before seeing any libraries.
        # Stop it before writing the same virtual folder and shortcut as the UI.
        self.stop()
        library.mkdir(parents=True)
        (library / "transmission.mblink").write_text(TRANSMISSION_MEDIA_PATH, encoding="utf-8")
        options = ET.Element("LibraryOptions")
        ET.SubElement(options, "EnableRealtimeMonitor").text = "true"
        ET.SubElement(options, "SaveSubtitlesWithMedia").text = "false"
        location = ET.SubElement(ET.SubElement(options, "PathInfos"), "MediaPathInfo")
        ET.SubElement(location, "Path").text = TRANSMISSION_MEDIA_PATH
        ET.ElementTree(options).write(library / "options.xml", encoding="utf-8", xml_declaration=True)
        os.sync()
        self.start(pending)
        return super().wait_healthy()

    def mount_specs(self, generation):
        mounts = [*super().mount_specs(generation),
                  (self.root / "cache", "/cache", "Z"),
                  (CONFIG.parent / "jellyfin", "/home-stack-ffmpeg", "ro,Z"),
                  *((path, "/media/" + pool, "ro,z") for pool, path in self.media_paths().items())]
        if downloads := self.transmission_downloads():
            mounts.append((downloads, TRANSMISSION_MEDIA_PATH, "ro,z"))
        return mounts

    def matches(self, generation):
        info = self.inspect()
        if not self.container_matches(info, generation["image"]):
            return False
        if not self.app["settings"].get("transmission") and any(
            mount.get("Destination") == TRANSMISSION_MEDIA_PATH for mount in info.get("Mounts", [])
        ):
            return False
        return mounts_match(info, self.mount_specs(generation))

    def start(self, generation):
        child_path(self.root, "cache").mkdir(exist_ok=True, mode=0o700)
        super().start(generation)


class GroupApp(App):
    """Resolve, stop and recover dependency containers as one generation."""
    def component_name(self, component):
        return "home-stack-" + deployment_name(self.app, component)

    def resolve_images(self, references):
        return {component: self.image(reference) for component, reference in references.items()}

    def container_names(self):
        return tuple(self.component_name(component) for component in self.components)

    def remove(self):
        for component in self.components:
            command("podman", "rm", "--force", "--ignore", self.component_name(component), timeout=90)

    def matches(self, generation):
        for component in self.components:
            info = self.inspect(self.component_name(component))
            _, target = self.mounts[component]
            if not (self.container_matches(info, generation["image"][component])
                    and any(m.get("Source") == str(self.component_data(generation, component)) and m.get("Destination") == target
                            for m in info.get("Mounts", []))):
                return False
        return True


class OpenWispApp(GroupApp):
    """Run OpenWISP's dashboard, API, ingress and workers as one generation."""
    components = ("server", "websocket", "api", "celery", "celerybeat", "dashboard", "redis", "database")

    def resolve_images(self, references):
        images = super().resolve_images(references)
        versions = []
        for image in dict.fromkeys(images[role] for role in OPENWISP_ROLES):
            info = json.loads(command("podman", "image", "inspect", image, timeout=30))[0]
            labels = (info.get("Config") or {}).get("Labels") or {}
            versions.append(labels.get("org.opencontainers.image.version"))
        openwisp_release_version(versions)
        return images

    @property
    def hosts(self):
        domain = self.app["settings"]["domain"]
        return domain, f"api.{domain}"

    def seed(self, directory, image=None):
        for folder in ("postgres", "redis", "certs", "static", "media", "private", "ssh", "schedule"):
            path = directory / folder
            path.mkdir(mode=0o700)
            if folder in ("static", "media", "private", "ssh", "schedule"):
                os.chown(path, 1001, 0)
            if folder in ("static", "media", "private"):
                # The ingress worker has a different UID from Django.
                path.chmod(0o755)
        settings = self.app["settings"]
        dashboard, api = self.hosts
        password = secrets.token_urlsafe(32)
        for host in self.hosts:
            target = directory / "certs" / "live" / host
            target.mkdir(parents=True)
            command("openssl", "req", "-x509", "-nodes", "-newkey", "rsa:2048", "-days", "3650",
                    "-subj", f"/CN={host}", "-addext", f"subjectAltName=DNS:{host}",
                    "-keyout", str(target / "privkey.pem"), "-out", str(target / "fullchain.pem"), timeout=60)
        credentials = self.root / "initial-admin.json"
        if credentials.exists():
            login = json.loads(credentials.read_text())
        else:
            login = {"username": "admin", "password": settings["admin_password"] or secrets.token_urlsafe(32)}
            atomic_json(credentials, login)
        for name, values in {
            "database.env": {"POSTGRES_DB": "openwisp_db", "POSTGRES_USER": "openwisp", "POSTGRES_PASSWORD": password},
            "admin.env": {"HOME_STACK_OPENWISP_ADMIN_PASSWORD": login["password"]},
            "openwisp.env": {
                "DASHBOARD_DOMAIN": dashboard, "API_DOMAIN": api, "DJANGO_ALLOWED_HOSTS": f"{dashboard},{api}",
                "HOME_STACK_OPENWISP_COOKIE_DOMAIN": "." + settings["domain"],
                "NGINX_SSL_PORT": str(443 if self.app["name"] in self.config.get("gateway_hosts", {})
                                      else settings["web_port"]), "SSL_CERT_MODE": "SelfSigned",
                "TZ": self.config["timezone"],
                "UWSGI_PROCESSES": "1", "UWSGI_THREADS": "2", "UWSGI_LISTEN": "100",
                "DJANGO_SECRET_KEY": secrets.token_urlsafe(48), "DB_USER": "openwisp", "DB_PASS": password,
                "VPN_DOMAIN": "", "OPENWISP_GEOCODING_CHECK": "False", "USE_OPENWISP_RADIUS": "False",
                "USE_OPENWISP_MONITORING": "False", "USE_OPENWISP_TOPOLOGY": "False",
                "USE_OPENWISP_FIRMWARE": "False", "USE_OPENWISP_CELERY_NETWORK": "True",
                "USE_OPENWISP_CELERY_MONITORING": "False", "USE_OPENWISP_CELERY_FIRMWARE": "False",
                "EMAIL_BACKEND": "django.core.mail.backends.dummy.EmailBackend",
            },
        }.items():
            target = directory / name
            target.touch(mode=0o600)
            target.write_text("".join(f"{key}={value}\n" for key, value in values.items()))

    def component_mounts(self, directory, component):
        if component == "server":
            return [(directory / "certs", "/etc/letsencrypt", "Z"),
                    (directory / "static", "/opt/openwisp/public/static", "ro,z"),
                    (directory / "media", "/opt/openwisp/public/media", "ro,z"),
                    (directory / "private", "/opt/openwisp/public/private", "ro,z")]
        if component == "database":
            return [(directory / "postgres", "/var/lib/postgresql/data", "Z")]
        if component == "redis":
            return [(directory / "redis", "/data", "Z")]
        mounts = [(directory / folder, f"/opt/openwisp/{folder}", "z")
                  for folder in ("static", "media", "private")]
        if component in ("dashboard", "celery"):
            mounts.append((directory / "ssh", "/home/openwisp/.ssh", "z"))
        if component == "celerybeat":
            mounts.append((directory / "schedule", "/opt/openwisp/schedule", "Z"))
        return mounts

    def matches(self, generation):
        for component in self.components:
            info = self.inspect(self.component_name(component))
            if not (self.container_matches(info, generation["image"][component])
                    and mounts_match(info, self.component_mounts(self.data(generation), component))):
                return False
        return True

    def start(self, generation):
        directory = self.data(generation)
        if not all((directory / name).is_file() for name in ("database.env", "openwisp.env", "admin.env")) or not all(
            source.is_dir() for component in self.components for source, _, _ in self.component_mounts(directory, component)
        ):
            raise RuntimeError("OpenWISP generation data is missing")
        dns = self.dns_args()
        self.stop()
        self.remove()
        network = self.name + "-network"
        command("podman", "network", "create", "--ignore", network)
        for component in reversed(self.components):
            args = ["--network", network, *dns, "--network-alias", "postgres" if component == "database" else component,
                    *mount_args(self.component_mounts(directory, component))]
            tail = []
            if component == "database":
                args.extend(("--env-file", str(directory / "database.env"), "--shm-size=128m"))
            elif component == "redis":
                tail = ["redis-server", "--appendonly", "yes"]
            elif component == "server":
                dashboard, api = self.hosts
                args.extend(("--publish", f"{self.app['settings']['web_port']}:443/tcp",
                             "--network-alias", "dashboard.internal", "--network-alias", "api.internal",
                             "--env", f"DASHBOARD_DOMAIN={dashboard}", "--env", f"API_DOMAIN={api}",
                             "--env", "SSL_CERT_MODE=SelfSigned"))
            else:
                args.extend(("--env-file", str(directory / "openwisp.env")))
                if component == "dashboard":
                    args.extend(("--env-file", str(directory / "admin.env")))
                if component in ("celery", "celerybeat"):
                    args.extend(("--env", f"MODULE_NAME={component}"))
            name = self.component_name(component)
            command("systemd-run", "--scope", "--quiet", "--collect", "--slice=machine.slice",
                    "--unit=" + name + "-" + uuid.uuid4().hex,
                    "podman", "run", "--detach", "--name", name, "--pull=never",
                    "--restart=always", "--log-driver=none", "--health-cmd=none",
                    *args, generation["image"][component], *tail, timeout=180)

    def healthy(self):
        if not all((self.inspect(self.component_name(component)) or {}).get("State", {}).get("Running")
                   for component in self.components):
            return False
        try:
            command("podman", "exec", self.component_name("api"), "python", "services.py",
                    "uwsgi_status", "127.0.0.1:8001", timeout=10)
            connection = http.client.HTTPSConnection(
                "127.0.0.1", self.app["settings"]["web_port"], timeout=5, context=ssl._create_unverified_context())
            try:
                connection.request("GET", "/admin/login/", headers={"Host": self.hosts[0]})
                return connection.getresponse().status == 200
            finally:
                connection.close()
        except (OSError, RuntimeError, http.client.HTTPException, subprocess.TimeoutExpired):
            return False


class ImmichApp(GroupApp):
    """An Immich generation owns all dependency images and persistent data."""
    components = ("server", "machine-learning", "redis", "database")
    mounts = {"server": ("media", "/data"), "machine-learning": ("model-cache", "/cache"),
              "redis": ("redis", "/data"), "database": ("postgres", "/var/lib/postgresql/data")}

    def component_data(self, generation, component):
        if component == "server" and (bulk := self.bulk_data(generation)):
            return bulk
        return self.data(generation) / self.mounts[component][0]

    def seed(self, directory, image=None):
        folders = ["model-cache", "redis", "postgres", "config"]
        if not self.app.get("bulk_pool"):
            folders.append("media")
        for folder in folders:
            (directory / folder).mkdir(mode=0o700)
        super().seed(directory / "config", image)
        # Generated on the appliance, retained with the DB across every copy.
        password = secrets.token_urlsafe(32)
        for name, content in {
            "server.env": "DB_PASSWORD=" + password + "\n",
            "database.env": ("POSTGRES_PASSWORD=" + password + "\nPOSTGRES_USER=postgres\n"
                             "POSTGRES_DB=immich\nPOSTGRES_INITDB_ARGS=--data-checksums\n"),
        }.items():
            path = directory / name
            path.write_text(content)
            path.chmod(0o600)

    def start(self, generation):
        directory = self.data(generation)
        required = [self.component_data(generation, component) for component in self.mounts]
        if not all(path.is_dir() for path in [*required, directory / "config"]) or not all(
            (directory / name).is_file() for name in ("server.env", "database.env")
        ):
            raise RuntimeError("Generation data missing; refusing an empty replacement")
        dns = self.dns_args()
        self.stop()
        self.remove()
        network = self.name + "-network"
        command("podman", "network", "create", "--ignore", network)
        for component in reversed(self.components):
            _, target = self.mounts[component]
            args = ["--network", network, *dns, "--network-alias", "immich-machine-learning" if component == "machine-learning" else component,
                    "--volume", f"{self.component_data(generation, component)}:{target}:Z"]
            tail = []
            if component == "server":
                args.extend(("--publish", f"{self.app['settings']['web_port']}:2283/tcp",
                             "--env-file", str(CONFIG.parent / (self.app["name"] + ".env")),
                             "--env-file", str(directory / "server.env"),
                             "--volume", f"{directory / 'config'}:/config:ro,Z"))
            elif component == "database":
                args.extend(("--env-file", str(directory / "database.env"), "--shm-size=128m"))
            elif component == "redis":
                tail = ["valkey-server", "--appendonly", "yes", "--save", ""]
            elif component == "machine-learning":
                # Only worker tuning values belong in the ML container.
                args.extend(("--env-file", str(CONFIG.parent / (self.app["name"] + "-machine-learning.env"))))
            name = self.component_name(component)
            command("systemd-run", "--scope", "--quiet", "--collect", "--slice=machine.slice",
                    "--unit=" + name + "-" + uuid.uuid4().hex,
                    "podman", "run", "--detach", "--name", name, "--pull=never",
                    "--restart=" + self.restart_policy(), "--log-driver=none", "--health-cmd=none",
                    *args, generation["image"][component], *tail, timeout=180)

    def healthy(self):
        return self.boot_health_problem() is None

    def cache_ready(self, container):
        networks = container.get("NetworkSettings", {}).get("Networks", {})
        address = networks.get(self.name + "-network", {}).get("IPAddress")
        if not address:
            return False
        try:
            with socket.create_connection((address, 6379), timeout=5) as connection:
                connection.sendall(b"*1\r\n$4\r\nPING\r\n")
                with connection.makefile("rb") as response:
                    return response.readline(64) == b"+PONG\r\n"
        except OSError:
            return False

    def boot_health_problem(self):
        try:
            containers = {}
            for component in self.components:
                info = self.inspect(self.component_name(component))
                if not info or not info["State"]["Running"]:
                    return f"{component} container is unavailable"
                containers[component] = info
            if command("podman", "exec", self.component_name("database"),
                       "pg_isready", "--username=postgres", "--dbname=immich", check=False, timeout=10):
                return "database readiness probe failed"
            if not self.cache_ready(containers["redis"]):
                return "cache readiness probe failed"
            if command("podman", "exec", self.component_name("machine-learning"),
                       "python3", "healthcheck.py", check=False, timeout=10):
                return "machine learning readiness probe failed"
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(f"http://127.0.0.1:{self.app['settings']['web_port']}/api/server/ping", timeout=5) as response:
                if response.status != 200 or json.load(response).get("res") != "pong":
                    return "API readiness probe failed"
        except subprocess.TimeoutExpired:
            return "container readiness command timed out"
        except (OSError, ValueError, RuntimeError, AttributeError):
            return "could not complete a readiness probe"
        return None


class OpenCloudApp(App):
    """Keep OpenCloud's embedded identity, configuration and files together."""
    mounts = {"config": "/etc/opencloud", "data": "/var/lib/opencloud"}

    def server_url(self):
        configured = self.app["settings"]["server_url"]
        if configured is not None:
            return configured.rstrip("/")
        host = appliance_ipv4(self.config["network"])
        port = self.app["settings"]["web_port"]
        return "https://" + host + ("" if port == 443 else ":" + str(port))

    def opencloud_mounts(self, directory, bulk):
        mounts = [(directory / folder, target, "Z") for folder, target in self.mounts.items()]
        if bulk:
            mounts.append((bulk, "/var/lib/opencloud/storage/users", "Z"))
        return mounts

    def seed(self, directory, image=None):
        for folder in self.mounts:
            (directory / folder).mkdir(mode=0o700)
        bulk = self.bulk_root()
        if bulk is not None:
            bulk = child_path(bulk, directory.name)
            (directory / "data/storage/users").mkdir(parents=True, mode=0o700)
        # The upstream image runs as UID/GID 1000. Only these two bind mounts
        # need that owner; the generation and credential files stay root-only.
        owners = [directory / folder for folder in self.mounts]
        if bulk:
            owners += [directory / "data/storage", directory / "data/storage/users", bulk]
        command("chown", "1000:1000", *(str(path) for path in owners))
        credentials = self.root / "initial-admin.json"
        if credentials.exists():
            admin = json.loads(credentials.read_text())
        else:
            admin = {"username": "admin", "password": self.app["settings"]["admin_password"] or secrets.token_urlsafe(32)}
            atomic_json(credentials, admin)
        # Persist the canonical URL once: DHCP changes must not silently change
        # the issuer or URLs in an accepted generation during health checks.
        env = directory / "server.env"
        env.write_text("OC_URL=" + self.server_url() + "\nIDM_ADMIN_PASSWORD=" + admin["password"] + "\n")
        env.chmod(0o600)
        self.remove()
        try:
            command("podman", "run", "--rm", "--name", self.name, "--pull=never",
                    "--network=none", "--user", "1000:1000", "--image-volume=ignore", "--log-driver=none",
                    *mount_args(self.opencloud_mounts(directory, bulk)),
                    "--env-file", str(CONFIG.parent / (self.app["name"] + ".env")),
                    "--env-file", str(env), image, "init", "--config-path", "/etc/opencloud",
                    "--insecure", str(self.app["settings"]["insecure"]).lower(), timeout=180)
        finally:
            self.remove()
        if not (directory / "config" / "opencloud.yaml").is_file():
            raise RuntimeError("OpenCloud initialization did not create its configuration")

    def matches(self, generation):
        info = self.inspect()
        mounts = self.opencloud_mounts(self.data(generation), self.bulk_data(generation))
        return self.container_matches(info, generation["image"]) and mounts_match(info, mounts)

    def start(self, generation):
        directory = self.data(generation)
        mounts = self.opencloud_mounts(directory, self.bulk_data(generation))
        if not all(source.is_dir() for source, _, _ in mounts) or not all(
            (directory / name).is_file() for name in ("server.env", "config/opencloud.yaml")
        ):
            raise RuntimeError("Generation data missing; refusing an empty replacement")
        dns = self.dns_args()
        self.stop()
        self.remove()
        hosts = self.config.get("gateway_hosts", {}).get(self.app["name"])
        host_mapping = ("--add-host", f"{hosts[0]}:host-gateway") if hosts else ()
        command("systemd-run", "--scope", "--quiet", "--collect", "--slice=machine.slice",
                "--unit=" + self.name + "-" + uuid.uuid4().hex,
                "podman", "run", "--detach", "--name", self.name, "--pull=never",
                "--restart=" + self.restart_policy(), "--log-driver=none", "--health-cmd=none", "--image-volume=ignore",
                "--network", "bridge", *dns, *host_mapping, "--user", "1000:1000", *mount_args(mounts),
                "--publish", f"{self.app['settings']['web_port']}:9200/tcp",
                "--env-file", str(CONFIG.parent / (self.app["name"] + ".env")),
                "--env-file", str(directory / "server.env"), generation["image"], "server", timeout=180)

    def healthy(self):
        try:
            info = self.inspect()
            if not info or not info["State"]["Running"]:
                return False
            # Probe the running generation's issuer, including while rollback
            # still has a failed candidate recorded in the pending journal.
            env = info.get("Config", {}).get("Env", [])
            issuer = next(line[len("OC_URL="):] for line in env if line.startswith("OC_URL="))
            # Self-signed TLS is accepted only on this fixed loopback probe.
            context = ssl.create_default_context()
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
            class NoRedirect(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, *args, **kwargs):
                    return None
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect(),
                                                 urllib.request.HTTPSHandler(context=context))
            scheme = "https" if self.app["settings"]["proxy_tls"] else "http"
            def probe(path):
                request = urllib.request.Request(f"{scheme}://127.0.0.1:{self.app['settings']['web_port']}" + path,
                                                 headers={"Host": urlsplit(issuer).netloc, "Accept": "application/json"})
                with opener.open(request, timeout=5) as response:
                    return json.load(response) if response.status == 200 else None
            status = probe("/status.php")
            oidc = probe("/.well-known/openid-configuration")
            return (status.get("installed") is True and status.get("maintenance") is False
                    and oidc.get("issuer") == issuer and bool(oidc.get("authorization_endpoint"))
                    and bool(oidc.get("token_endpoint")))
        except (OSError, ValueError, RuntimeError, AttributeError, StopIteration, subprocess.TimeoutExpired):
            return False


class Status:
    """Durable faults independent of volatile logs, with retryable change notifications."""
    def __init__(self, config, root=ROOT):
        self.config = config
        self.path = root / "status.json"
        self.state = json.loads(self.path.read_text()) if self.path.exists() else {"faults": {}, "outbox": {}}

    def record(self, component, error=None):
        prior = self.state["faults"].get(component)
        if prior == error or (prior is None and error is None):
            return
        if error:
            self.state["faults"][component] = error
        else:
            self.state["faults"].pop(component, None)
        self.state["outbox"][component] = {"hostname": self.config["hostname"], "component": component,
            "status": "problem" if error else "recovered", "message": error or "Recovered", "time": int(time.time())}
        atomic_json(self.path, self.state)

    def record_activity(self, name, action, result):
        event = {"name": name, "action": action, "result": result, "time": int(time.time())}
        self.state["activity"] = [event, *self.state.get("activity", [])[:23]]
        if action == "update":
            self.state.setdefault("updates", {})[name] = {"result": result, "time": event["time"]}
        atomic_json(self.path, self.state)

    def record_maintenance(self, action, failures):
        self.state.setdefault("maintenance", {})[action] = {
            "time": int(time.time()), "invocation": os.environ.get("INVOCATION_ID"), "failures": failures,
        }
        atomic_json(self.path, self.state)

    def flush(self):
        url = self.config["notifications"]["webhook_url"]
        if not url:
            return
        # Do not follow redirects with notification contents or URL credentials.
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs):
                return None
        opener = urllib.request.build_opener(NoRedirect())
        for component, event in list(self.state["outbox"].items()):
            request = urllib.request.Request(url, data=json.dumps(event).encode(), headers={"Content-Type": "application/json"}, method="POST")
            try:
                with opener.open(request, timeout=15) as response:
                    if not 200 <= response.status < 300:
                        continue
            except OSError:
                continue
            del self.state["outbox"][component]
            atomic_json(self.path, self.state)


def update_gateway_dns(config, root):
    directory = root / GATEWAY_DNS
    directory.mkdir(mode=0o755, parents=True, exist_ok=True)
    directory.chmod(0o755)  # Pi-hole reads this mount after dropping root privileges.
    address = appliance_ipv4(config["network"])
    desired = "".join(f"{address} {name}\n" for name in config["gateway_dns_names"])
    path = directory / "gateway.hosts"
    if not path.exists() or path.read_text() != desired:
        with tempfile.NamedTemporaryFile(mode="w", dir=directory, prefix=".hosts-", delete=False) as stream:
            staged = Path(stream.name)
            try:
                stream.write(desired)
                stream.flush()
                staged.chmod(0o644)
                staged.replace(path)
            finally:
                staged.unlink(missing_ok=True)


def app_instance(config, app, root, storage, *, read_only=False):
    presets = {"immich": ImmichApp, "opencloud": OpenCloudApp, "openwisp": OpenWispApp,
               "transmission": TransmissionApp, "jellyfin": JellyfinApp}
    return presets.get(app["kind"], App)(config, app, root, storage, read_only=read_only)


def report_status(config, root, stopped_dir, *, stream=False):
    # State and configuration files are atomically replaced by maintenance.
    # Probe each app and pool independently while those jobs are running.
    storage = Storage(config.get("storage", {}), command)
    try:
        state = Status(config, root).state
    except (OSError, ValueError):
        state = {"faults": {"controller:status": "Could not read recorded controller status"}}
    report = {"faults": state["faults"], "activity": state.get("activity", []),
              "maintenance": state.get("maintenance", {}), "fleet_last_update": state.get("updates", {}).get("pxe-fleet.service"),
              "storage": {}, "mounted": {}, "apps": {}}
    usb = storage.usb_state()
    if usb:
        report["usb_state"] = usb
        report["storage"]["usb"] = {"ejected": "Unmounted", "disconnected": "Disconnected",
                                      "reconnecting": "Waiting for recovery"}[usb]
        report["mounted"]["usb"] = False
        if storage.usb_mounted():
            report["usb_state"] = "in-use"
            report["storage"]["usb"] = "USB mirror is still in use. Do not disconnect."
    shutdown = read_poweroff()
    apps = {}
    for spec in config["apps"]:
        if not spec["enabled"]:
            continue
        name = spec["name"]
        stopped = (stopped_dir / name).exists()
        entry = report["apps"][name] = {"healthy": False if stopped else None, "stopped": stopped,
                                        "last_update": state.get("updates", {}).get(name)}
        try:
            app = app_instance(config, spec, root, storage, read_only=True)
            entry.update({key: app.state[key] for key in ("active", "pending", "previous")},
                         settings_pending=app.settings_pending(), setup=app.setup_status())
            if "usb" in storage.identities and "usb" in app.storage_pools():
                entry["uses_usb"] = True
            if usb and entry.get("uses_usb"):
                entry.update(healthy=False, usb_paused=True)
            elif not stopped and not (shutdown["phase"] == "stopping" and shutdown["apps"].get(name) == "stopping"):
                apps[name] = app
        except (OSError, ValueError, KeyError):
            report["faults"][name + ":status"] = "Could not read application state"

    def probe(app):
        try:
            app.check_storage()
            return {"healthy": app.healthy()}
        except StorageUnavailable as error:
            return {"healthy": False, "storage_error": str(error)}
        except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError):
            return {"healthy": None}

    def mounted(pool):
        try:
            storage.path(pool)
            return True
        except StorageUnavailable:
            return False

    def pool_status(pool):
        try:
            storage.prepare(pool, start=False)
        except StorageUnavailable as error:
            return str(error)
        return "mounted"

    def publish(section, key, value):
        report[section][key] = value
        if stream:
            print(json.dumps([section, key, value]), flush=True)

    if stream:
        print(json.dumps(report), flush=True)
    with ThreadPoolExecutor(max_workers=8) as workers:
        pools = [pool for pool in storage.identities if not (usb and pool == "usb")]
        tasks = {workers.submit(mounted, pool): ("mounted", pool) for pool in pools}
        tasks.update({workers.submit(pool_status, pool): ("storage", pool) for pool in pools})
        tasks.update({workers.submit(probe, app): ("apps", name) for name, app in apps.items()})
        for task in as_completed(tasks):
            section, key = tasks[task]
            value = task.result()
            publish(section, key, {**report[section][key], **value} if section == "apps" else value)
    if not stream:
        print(json.dumps(report, indent=2))
    return int(bool(report["faults"] or report.get("usb_state") == "in-use"
                    or any(report["storage"][pool] != "mounted" for pool in pools)
                    or any(app.get("storage_error") for app in report["apps"].values())))


def read_poweroff(path=None):
    try:
        return json.loads((path or POWEROFF_STATE).read_text())
    except FileNotFoundError:
        return {"phase": "idle", "apps": {}}


def shutdown(config, root=ROOT, *, action=None, state_path=None, stopped_dir=STOPPED_APPS):
    if __package__:
        from .fleet_update import UNIT as fleet_unit
    else:
        from fleet_update import UNIT as fleet_unit

    path = state_path or POWEROFF_STATE
    if action is None:
        request = read_poweroff(path)
        if request.get("phase") == "queued":
            action = request.get("action")
    if action not in ("poweroff", "restart"):
        print("No valid appliance power action queued", file=sys.stderr)
        return 1
    storage = Storage(config.get("storage", {}), command)
    # Keep name resolution and MQTT available until their consumers are stopped.
    priority = {"jellyfin": 0, "mosquitto": 3, "pihole": 4}
    def stop_app(app):
        app_instance(config, app, root, storage, read_only=True).stop()

    steps = [(priority.get(app["kind"], 1), app["name"], lambda app=app: stop_app(app))
             for app in config["apps"] if app["enabled"]]
    if "fleet_ports" in config:
        steps.append((2, fleet_unit, lambda: command("systemctl", "--no-ask-password", "stop", "--", fleet_unit, timeout=90)))
    steps.sort(key=lambda step: step[0])
    progress = {"action": action, "phase": "stopping", "apps": dict.fromkeys((name for _, name, _ in steps), "pending")}
    atomic_json(path, progress)
    stopped_dir.mkdir(mode=0o700, exist_ok=True)
    for _, name, stop in steps:
        progress["apps"][name] = "stopping"
        atomic_json(path, progress)
        try:
            stop()
            if name != fleet_unit:
                (stopped_dir / name).touch()
            progress["apps"][name] = "stopped"
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
            progress["apps"][name] = "failed"
            print(f"Could not stop {name}: {error}", file=sys.stderr)
        atomic_json(path, progress)
    if "failed" in progress["apps"].values():
        progress.update(phase="failed", error="An application could not be stopped. The appliance is still on.")
    else:
        progress["phase"] = "restarting" if action == "restart" else "powering-off"
        atomic_json(path, progress)
        time.sleep(3)  # Give the dashboard a chance to read the final state.
        try:
            command("systemctl", "--no-ask-password", "reboot" if action == "restart" else "poweroff", timeout=10)
            return 0
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            verb = "restart" if action == "restart" else "power off"
            print(f"Could not {verb}: {error}", file=sys.stderr)
            progress.update(phase="failed", error=f"Could not {verb} the appliance. Check the shutdown journal.")
    atomic_json(path, progress)
    return 1


def eject_usb(storage, apps):
    with usb_access(eject=True):
        root = storage.path("usb")
        disks = storage.usb_disks()
        for app in apps:
            if "usb" in app.storage_pools():
                print(f"Stopping {app.app['name']}", flush=True)
                app.stop()
        # Recheck identity after waiting for writers. A normal unmount must
        # succeed, and no bind mount may keep the filesystem alive.
        storage.path("usb")
        command("sync", "-f", str(root))
        command("umount", str(root))
        if storage.usb_mounted():
            raise StorageUnavailable("Another mount still holds the USB mirror")
        atomic_json(USB_EJECTED, disks)


def scrub_usb(config):
    storage = Storage(config["storage"], command)
    with usb_access():
        if storage.usb_state():
            print("Skipping scrub while the USB mirror is ejected.")
            return
        storage.prepare("usb", start=True)
        # Preserve scrub details in the systemd journal.
        subprocess.run(["btrfs", "scrub", "start", "-B", str(storage.path("usb"))], check=True)


def operate(config, action, root=ROOT, *, app_name=None, stopped_dir=STOPPED_APPS):
    if action == "status":
        return report_status(config, root, stopped_dir)
    storage = Storage(config.get("storage", {}), command)
    apps = [app_instance(config, app, root, storage) for app in config["apps"]
            if app["enabled"] and (app_name is None or app["name"] == app_name)]
    if app_name is not None and not apps:
        print(f"No enabled application named {app_name!r}", file=sys.stderr)
        return 1
    # Start DNS first and refresh Jellyfin after Transmission commits its generation.
    apps.sort(key=lambda app: (app.app["kind"] != "pihole",
                               isinstance(app, JellyfinApp) and bool(app.app["settings"].get("transmission"))),
              reverse=action in ("stop", "usb-eject"))
    if action == "usb-eject":
        try:
            eject_usb(storage, apps)
        except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as error:
            print(f"USB eject failed. Do not disconnect. {error}", file=sys.stderr)
            return 1
        return 0
    usb = storage.usb_state()
    if usb == "reconnecting" and app_name is None and action in ("reconcile", "update"):
        USB_EJECTED.unlink()
        usb = None
    if usb and action != "stop":
        apps = [app for app in apps if "usb" not in app.storage_pools()]
        if app_name is not None and not apps:
            print("Reconnect the USB mirror first.", file=sys.stderr)
            return 1
    status = Status(config, root)
    failures = {}

    def record_failure(component, error):
        failures[component] = str(error) or type(error).__name__
        status.record(component, failures[component])

    if action == "stop" and app_name is None:
        for app in apps:
            app.stop()
        return 0
    if app_name is not None and action in APP_CONTROL_ACTIONS:
        marker = stopped_dir / app_name
        if action == "stop":
            stopped_dir.mkdir(mode=0o700, exist_ok=True)
            marker.touch()
        else:
            marker.unlink(missing_ok=True)
    stopped = {app for app in apps if (stopped_dir / app.app["name"]).exists()}
    if action == "update" and app_name is not None and stopped:
        print(f"Start {app_name} before checking for updates.", file=sys.stderr)
        return 1
    active_apps = [app for app in apps if app not in stopped]
    manage = action in ("reconcile", "update", "start", "restart")
    if manage and "gateway_dns_names" in config and any(app.app["kind"] == "pihole" for app in active_apps):
        try:
            update_gateway_dns(config, root)
            status.record("gateway:dns")
        except OSError:
            record_failure("gateway:dns", "Unable to update Pi-hole's gateway host records")
    for pool in (() if action == "stop" else storage.identities):
        if (usb and pool == "usb") or (app_name is not None and pool not in apps[0].storage_pools()):
            continue
        try:
            storage.prepare(pool, start=manage)
        except StorageUnavailable as error:
            storage.errors[pool] = str(error)
        if manage:
            if pool in storage.errors:
                record_failure("storage:" + pool, storage.errors[pool])
            else:
                status.record("storage:" + pool)
    unavailable = {}
    if action in ("check", "os-update"):
        for app in active_apps:
            try:
                app.check_storage()
            except StorageUnavailable as error:
                unavailable[app] = str(error)
    if action == "check":
        # A missing bulk device is a storage fault, independent of the OS snapshot.
        candidates = [app for app in active_apps if app not in unavailable and app.state["active"]]
        unhealthy = {app: problem for app in candidates if (problem := app.boot_health_problem())}
        # Let a transient service or container probe settle before rolling back the OS.
        for delay in (5, 5, 10, 20, 30):
            if not unhealthy:
                return 0
            print("Retrying boot health checks for: " +
                  ", ".join(f"{app.app['name']} ({problem})" for app, problem in unhealthy.items()),
                  file=sys.stderr, flush=True)
            time.sleep(delay)
            unhealthy = {app: problem for app in unhealthy if (problem := app.boot_health_problem())}
        if unhealthy:
            print("Boot health checks failed for: " +
                  ", ".join(f"{app.app['name']} ({problem})" for app, problem in unhealthy.items()),
                  file=sys.stderr)
        return int(bool(unhealthy))
    if action == "os-update":
        if any(a not in unavailable and (not a.state["active"] or not a.healthy()) for a in active_apps):
            record_failure("os", "OS update deferred: applications are unhealthy or not initialized")
        else:
            try:
                command("transactional-update", "--non-interactive", "--continue", "--drop-if-no-change",
                        "cleanup", "dup", "reboot", timeout=10800)
                status.record("os")
            except (RuntimeError, OSError, subprocess.TimeoutExpired):
                record_failure("os", "Transactional OS update failed; previous system retained")
        status.record_maintenance(action, failures)
        status.flush()
        return int(bool(failures))
    for app in apps:
        name = app.app["name"]
        updating = action == "update" and (app_name is not None or app.app["auto_update"])
        update_result = "failed"
        try:
            if app in stopped:
                app.stop()
                status.record(name + ":runtime")
                if action == "stop":
                    status.record_activity(name, action, "success")
                continue
            app.check_storage()
            # Updating one application must not prevent recovery of another.
            if updating:
                active = app.state["active"]
                app.update()
                update_result = "up-to-date" if app.state["active"] == active else "updated"
                status.record(name + ":update")
            else:
                if action == "restart" and not app.settings_pending():
                    app.stop()
                app.reconcile()
            status.record(name + ":runtime")
            try:
                app.setup()
                status.record(name + ":setup")
            except RuntimeError as error:
                record_failure(name + ":setup", error)
            except (OSError, ValueError, subprocess.TimeoutExpired):
                record_failure(name + ":setup", "Home Assistant setup could not be completed or its result could not be saved")
        except StorageUnavailable as error:
            message = str(error)
            try:
                app.stop()
            except (RuntimeError, OSError, subprocess.TimeoutExpired) as stop_error:
                message += f". Failed to pause the service ({stop_error})"
            record_failure(name + ":runtime", message)
        except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as error:
            # Runtime exceptions never include command output/environment secrets.
            record_failure(name + (":update" if action == "update" else ":runtime"), error)
        if updating or action in APP_CONTROL_ACTIONS:
            try:
                app_failed = any(name + suffix in failures for suffix in (":runtime", ":setup"))
                result = update_result if updating else ("failed" if app_failed else "success")
                status.record_activity(name, action, result)
            except OSError:
                failures[name + ":activity"] = "Could not save the application activity result"
                print(f"Could not save the activity result for {name}", file=sys.stderr)
    if app_name is None and action in ("reconcile", "update"):
        status.record_maintenance(action, failures)
    status.flush()
    return int(bool(failures))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("reconcile", "update", "check", "status", "os-update", "poweroff", "shutdown",
                                           "usb-eject", "usb-scrub", *APP_CONTROL_ACTIONS))
    parser.add_argument("--app", help="Target one enabled application for a lifecycle action or manual update")
    parser.add_argument("--no-wait", action="store_true", help=argparse.SUPPRESS)  # Compatibility with older dashboard releases.
    parser.add_argument("--stream", action="store_true", help="Emit status as individual readings are ready")
    args = parser.parse_args()
    if args.app is not None and args.action not in ("update", *APP_CONTROL_ACTIONS):
        parser.error("--app is only available for update, start, stop, and restart")
    if args.app is None and args.action in ("start", "restart"):
        parser.error("start and restart require --app")
    if (args.no_wait or args.stream) and args.action != "status":
        parser.error("--no-wait and --stream are only available for status")
    os.umask(0o077)
    if args.action == "status":
        raise SystemExit(report_status(json.loads(CONFIG.read_text()), ROOT, STOPPED_APPS, stream=args.stream))
    if args.action == "usb-scrub":
        scrub_usb(json.loads(CONFIG.read_text()))
        return
    # OS and container maintenance share this lock, including health-checker.
    with MAINTENANCE_LOCK.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        config = json.loads(CONFIG.read_text())
        if args.action == "shutdown":
            raise SystemExit(shutdown(config))
        if args.action == "poweroff":
            raise SystemExit(shutdown(config, action="poweroff"))
        result = operate(config, args.action, app_name=args.app)
        if args.action == "update" and args.app is None and config.get("fleet_auto_update") is True:
            if __package__:
                from .fleet_update import UPDATE_UNIT, active
            else:
                from fleet_update import UPDATE_UNIT, active
            # The unit takes the same maintenance lock after this job releases it.
            if active():
                result |= bool(command("systemctl", "--no-ask-password", "--no-block", "start", "--", UPDATE_UNIT,
                                       check=False, timeout=15))
        raise SystemExit(result)


if __name__ == "__main__":
    main()
