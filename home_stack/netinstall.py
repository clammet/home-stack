"""Repackage a Pi 5 NVMe base with a small, public commissioning seed."""

import argparse
import hashlib
import json
import lzma
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
from types import SimpleNamespace
import uuid

from .build import MIB, checksum, checksum_text, run
from .macos import guest, source_archive, temporary_vm


BOOTSTRAP = Path(__file__).with_name("network_bootstrap")
SEED_BYTES = 32 * MIB
IMAGE_NAME = "microos-network-setup.img.xz"
RESIZE_HOOK = Path("var/lib/dracut/hooks/pre-mount/20-kiwi-repart-disk.sh")


def commissioning_key(state):
    key = state / "id_ed25519"
    if not key.exists():
        run("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "home-stack-commissioning", "-f", key)
    return (run("ssh-keygen", "-y", "-f", key) + "\n").encode()


def partition_table(raw):
    table = json.loads(run("sfdisk", "--json", raw))["partitiontable"]
    parts = table["partitions"]
    if (table["label"] != "dos" or table["sectorsize"] != 512 or len(parts) != 2
            or parts[0]["type"].lower() not in ("b", "c", "e", "ef") or parts[1]["type"] != "83"
            or parts[0]["start"] + parts[0]["size"] > parts[1]["start"]
            or not all(part["start"] > 0 and part["size"] > 0 for part in parts)
            or (parts[1]["start"] + parts[1]["size"]) * 512 > raw.stat().st_size):
        raise ValueError("Expected a Pi MicroOS MBR image with FAT boot and Linux root partitions")
    return table


def protect_bootloader(image, boot, work):
    # Package installs update u-boot.bin on the ESP. Select the tested binary
    # through the firmware config file reserved for local overrides.
    esp = work / "boot.fat"
    with image.open("rb") as disk:
        disk.seek(boot["start"] * 512)
        esp.write_bytes(disk.read(boot["size"] * 512))
    extra = subprocess.run(["mtype", "-i", str(esp), "::extraconfig.txt"],
                           capture_output=True, text=True).stdout
    override = work / "extraconfig.txt"
    override.write_text(extra.rstrip() + "\n[pi5]\ndtparam=pciex1\nkernel=u-boot-nvme.bin\n[all]\n")
    binary = work / "u-boot-nvme.bin"
    if "include extraconfig.txt" not in run("mtype", "-i", esp, "::config.txt").splitlines():
        raise ValueError("The Pi boot config does not include extraconfig.txt")
    run("mcopy", "-i", esp, "::u-boot.bin", binary)
    run("mcopy", "-o", "-i", esp, binary, override, "::/")
    with image.open("r+b") as disk:
        disk.seek(boot["start"] * 512)
        disk.write(esp.read_bytes())


def defer_resize(image, root, work):
    """Replace only the KIWI repartition hook in the original initramfs."""
    mountpoint = work / "root"
    mountpoint.mkdir()
    privileged = ("sudo",) if os.geteuid() else ()
    offset = (root["start"] * 512) + SEED_BYTES
    size = root["size"] * 512
    run(*privileged, "mount", "-t", "btrfs", "-o", f"loop,offset={offset},sizelimit={size}", image, mountpoint)
    try:
        initrds = sorted((mountpoint / "boot").glob("initrd-*"))
        if not initrds:
            raise ValueError("The MicroOS image has no versioned initramfs")
        archive_root = work / "initramfs-overlay"
        hook = archive_root / RESIZE_HOOK
        hook.parent.mkdir(parents=True)
        hook.write_text("#!/bin/sh\n# Disk growth is handled by setup-appliance.py.\nreturn 0\n")
        hook.chmod(0o755)
        archive = subprocess.run(
            ["cpio", "--quiet", "--create", "--format=newc", "--owner=0:0"], cwd=archive_root,
            input=os.fsencode(RESIZE_HOOK) + b"\n", capture_output=True, check=True,
        ).stdout
        readonly = run(*privileged, "btrfs", "property", "get", "-ts", mountpoint, "ro") == "ro=true"
        if readonly:
            run(*privileged, "btrfs", "property", "set", "-ts", mountpoint, "ro", "false")
        try:
            for initrd in initrds:
                modules = run(*privileged, "lsinitrd", "-m", initrd).splitlines()
                if "kiwi-repart" not in modules:
                    continue
                original = run(*privileged, "lsinitrd", "-f", f"/{RESIZE_HOOK}", initrd)
                if "resize_wanted" not in original or not initrd.is_file() or initrd.is_symlink():
                    raise ValueError(f"Unrecognized KIWI resize hook in {initrd.name}")
                # The kernel unpacks the archives in order. Keep the stock
                # initramfs and replace its hook with the appended file.
                padding = b"\0" * (-initrd.stat().st_size % 4)
                subprocess.run([*privileged, "tee", "-a", initrd], input=padding + archive,
                               stdout=subprocess.DEVNULL, check=True)
        finally:
            if readonly:
                run(*privileged, "btrfs", "property", "set", "-ts", mountpoint, "ro", "true")
    finally:
        run(*privileged, "umount", mountpoint)


def assemble(base, seed, output):
    """Place the seed before the root extent, keeping the root PARTUUID."""
    with tempfile.TemporaryDirectory(prefix=".netinstall-", dir=output.parent) as directory:
        work = Path(directory)
        raw = work / "base.raw"
        opener = lzma.open if base.suffix == ".xz" else open
        with opener(base, "rb") as source, raw.open("wb") as destination:
            shutil.copyfileobj(source, destination, 8 * MIB)
        table = partition_table(raw)
        boot, root = table["partitions"]
        if run("blkid", "-p", "-O", root["start"] * 512, "-S", root["size"] * 512,
               "-o", "value", "-s", "TYPE", raw) != "btrfs":
            raise ValueError("Expected a MicroOS Btrfs root filesystem")
        seed_fs = work / "seed.ext4"
        with seed_fs.open("wb") as stream:
            stream.truncate(SEED_BYTES)
        run("mkfs.ext4", "-q", "-L", "combustion", "-m", "0", "-d", seed, seed_fs)
        image = work / "install.img"
        offset = root["start"] * 512
        with raw.open("rb") as source, image.open("wb") as destination, seed_fs.open("rb") as volume:
            destination.write(source.read(offset))
            shutil.copyfileobj(volume, destination, 8 * MIB)
            shutil.copyfileobj(source, destination, 8 * MIB)
        sectors = SEED_BYTES // 512
        layout = (f"label: dos\nlabel-id: {table['id']}\nunit: sectors\n\n"
                  f"{image}1 : start={boot['start']}, size={boot['size']}, type={boot['type']}"
                  f"{', bootable' if boot.get('bootable') else ''}\n"
                  f"{image}2 : start={root['start'] + sectors}, size={root['size']}, type={root['type']}\n"
                  f"{image}3 : start={root['start']}, size={sectors}, type=83\n")
        run("sfdisk", "--no-reread", "--no-tell-kernel", image, input=layout)
        run("sfdisk", "--verify", image)
        protect_bootloader(image, boot, work)
        defer_resize(image, root, work)
        metadata = {"extract_sha256": checksum(image), "extract_size": image.stat().st_size}
        with output.open("xb") as stream:
            subprocess.run(["xz", "-T0", "-3", "-c", image], stdout=stream, check=True)
        metadata["sha256"] = checksum(output)
        output.with_suffix(".json").write_text(json.dumps(metadata) + "\n")


def assemble_on_mac(base, seed, output, digest):
    args = SimpleNamespace(vm_name="home-stack-netinstall-" + uuid.uuid4().hex[:8],
                           cpus=4, memory=4, disk=16)
    with temporary_vm(args, "aarch64" if os.uname().machine == "arm64" else "x86_64"):
        guest(args.vm_name, "sudo", "apt-get", "-qq", "update")
        guest(args.vm_name, "sudo", "apt-get", "-qq", "install", "-y", "fdisk", "e2fsprogs", "mtools",
              "xz-utils", "btrfs-progs", "cpio", "dracut-core", "zstd")
        # Store the raw and compressed images on the guest disk, outside tmpfs.
        workspace = guest(args.vm_name, "mktemp", "-d", "--tmpdir=.", "netinstall.XXXXXX", capture=True)
        workspace = guest(args.vm_name, "realpath", workspace, capture=True)
        with tempfile.TemporaryDirectory(prefix="home-stack-netinstall-") as directory:
            archive, config = (Path(directory) / name for name in ("source.tar", "seed.tar"))
            source_archive(archive, None)
            with tarfile.open(config, "w") as tar:
                tar.add(seed, arcname="seed")
            remote_base = "base.raw.xz" if base.suffix == ".xz" else "base.raw"
            run("limactl", "copy", base, f"{args.vm_name}:{workspace}/{remote_base}")
            run("limactl", "copy", archive, config, f"{args.vm_name}:{workspace}/")
        for name in ("source.tar", "seed.tar"):
            guest(args.vm_name, "tar", "-xf", f"{workspace}/{name}", "-C", workspace)
        run("limactl", "shell", "--workdir", workspace, args.vm_name, "python3", "-m", "home_stack.netinstall",
            remote_base, "seed", IMAGE_NAME, digest)
        for path in (output, output.with_suffix(".json")):
            run("limactl", "copy", f"{args.vm_name}:{workspace}/{path.name}", path)


def prepare(base, expected, origin, state):
    digest = checksum(base)
    if digest != checksum_text(expected):
        raise ValueError("The MicroOS base SHA-256 does not match")
    state.mkdir(parents=True, exist_ok=True)
    public = commissioning_key(state)
    server = f"{origin} {hashlib.sha256(public).hexdigest()}\n"
    inputs = hashlib.sha256((digest + server).encode())
    inputs.update(Path(__file__).read_bytes())
    for path in sorted(BOOTSTRAP.iterdir()):
        inputs.update(path.read_bytes())
    build_id = inputs.hexdigest()
    image = state / IMAGE_NAME
    manifest = image.with_suffix(".json")
    if image.is_file() and manifest.is_file():
        metadata = json.loads(manifest.read_text())
        if metadata.get("build_id") == build_id and checksum(image) == metadata.get("sha256"):
            return image, metadata, public

    with tempfile.TemporaryDirectory(prefix=".netinstall-", dir=state) as directory:
        work = Path(directory)
        seed = work / "seed"
        shutil.copytree(BOOTSTRAP, seed / "combustion")
        (seed / "combustion" / "script").chmod(0o700)
        (seed / "combustion" / "server").write_text(server)
        print("Preparing the MicroOS image and the 32 MiB commissioning partition", flush=True)
        output = work / IMAGE_NAME
        if os.uname().sysname == "Darwin":
            assemble_on_mac(base, seed, output, digest)
        else:
            assemble(base, seed, output)
        metadata = json.loads(output.with_suffix(".json").read_text())
        if checksum(output) != metadata["sha256"]:
            raise ValueError("The installer image failed transfer verification")
        metadata["build_id"] = build_id
        output.with_suffix(".json").write_text(json.dumps(metadata) + "\n")
        output.replace(image)
        output.with_suffix(".json").replace(manifest)
    return image, metadata, public


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("base", "seed", "output"):
        parser.add_argument(name, type=Path)
    parser.add_argument("sha256")
    args = parser.parse_args()
    if checksum(args.base) != checksum_text(args.sha256):
        parser.error("The MicroOS base failed transfer verification")
    assemble(args.base, args.seed, args.output)
