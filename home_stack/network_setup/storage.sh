#!/bin/bash
set -euo pipefail

fail() { printf '%s\n' "$*" >&2; exit 1; }

exec 9>/run/lock/home-stack-setup.lock
flock -n 9 || fail 'Another setup process is running.'
test -f /var/lib/home-stack-bootstrap/enrolled || fail 'Use the Home Stack Network Setup image first.'
test ! -f /etc/home-stack/config.json || fail 'Home Stack is already provisioned on this system.'

total_mib=$1
bulk_mib=$2
[[ $total_mib =~ ^[0-9]+$ && $bulk_mib =~ ^[0-9]+$ ]] || fail 'Invalid storage sizes.'
(( total_mib >= 16384 && total_mib <= 1048576 && bulk_mib <= total_mib - 16384 )) || fail 'Invalid storage sizes.'

source=$(findmnt -n -o SOURCE /)
root=$(readlink -f "${source%%\[*}")
[[ $root =~ ^/dev/nvme[0-9]+n[0-9]+p2$ ]] || fail 'Expected the running root on partition 2 of the NVMe.'
disk=${root%p2}
seed=${disk}p3
bulk=${disk}p4
[[ $(blockdev --getss "$disk") = 512 ]] || fail 'Expected 512-byte NVMe sectors.'
[[ $(blkid -p -s TYPE -o value "$root") = btrfs ]] || fail 'Expected a Btrfs root filesystem.'
[[ $(blkid -p -s LABEL -o value "$seed") = combustion ]] || fail 'The commissioning partition is missing.'
(( $(blockdev --getsize64 "$disk") >= total_mib * 1048576 )) || fail 'NVMe is smaller than image_size_mib.'

table=$(sfdisk --dump "$disk")
grep -Fxq 'label: dos' <<< "$table" || fail 'Expected an MBR partition table.'
geometry() {
    awk -v partition="$1" '$1 == partition { print }' <<< "$table" |
        sed -nE 's/.*start=[[:space:]]*([0-9]+),[[:space:]]*size=[[:space:]]*([0-9]+),.*/\1 \2/p'
}
read -r root_start old_root_size <<< "$(geometry "$root")"
read -r seed_start seed_size <<< "$(geometry "$seed")"
(( seed_size == 65536 && seed_start + seed_size == root_start )) || fail 'Unexpected commissioning partition layout.'

bulk_start=$(( (total_mib - bulk_mib - 1) * 2048 ))
root_size=$(( bulk_start - root_start ))
bulk_size=$(( bulk_mib * 2048 ))
(( root_size >= old_root_size )) || fail 'The requested layout would shrink the running root.'
existing_bulk=$(geometry "$bulk")
if [[ -n $existing_bulk && ( $bulk_size = 0 || $existing_bulk != "$bulk_start $bulk_size" ) ]]; then
    fail 'The existing bulk partition has different boundaries.'
fi

if [[ $root_size != "$old_root_size" || ( $bulk_size != 0 && -z $existing_bulk ) ]]; then
    updated=$(awk -v partition="$root" -v sectors="$root_size" '
        $1 == partition { sub(/size=[[:space:]]*[0-9]+/, "size=" sectors) }
        { print }
    ' <<< "$table")
    if [[ $bulk_size != 0 && -z $existing_bulk ]]; then
        printf -v updated '%s\n%s : start=%s, size=%s, type=83' "$updated" "$bulk" "$bulk_start" "$bulk_size"
    fi
    sfdisk --no-reread --no-tell-kernel --wipe never --wipe-partitions never "$disk" <<< "$updated" >&2
fi

if [[ $(blockdev --getsz "$root") != "$root_size" ]]; then
    partx --update --nr 2 "$disk" >&2 || true
    [[ $(blockdev --getsz "$root") = "$root_size" ]] || fail 'Reboot the Pi and rerun setup to pick up the new partition table.'
fi
mountpoint=$(mktemp -d /run/home-stack-root.XXXXXX)
trap 'if mountpoint -q "$mountpoint"; then umount "$mountpoint"; fi; rmdir "$mountpoint"' EXIT
mount -t btrfs -o rw,subvolid=5 "$root" "$mountpoint"
btrfs filesystem resize max "$mountpoint" >&2
umount "$mountpoint"

if (( bulk_size )); then
    if [[ ! -b $bulk ]]; then
        partx --add --nr 4 "$disk" >&2
        udevadm settle
    fi
    [[ $(blockdev --getsz "$bulk") = "$bulk_size" ]] || fail 'The bulk partition size does not match the requested layout.'
    fs=$(blkid -p -s TYPE -o value "$bulk") || [[ $? = 2 ]] || fail 'Could not identify the bulk partition filesystem.'
    if [[ -z $fs ]]; then
        [[ -z $(wipefs --no-act --noheadings --output TYPE "$bulk") ]] || fail 'The bulk partition already contains a signature.'
        mkfs.btrfs --quiet --nodiscard --label home-stack-nvme "$bulk" >&2
    elif [[ $fs != btrfs || $(blkid -p -s LABEL -o value "$bulk") != home-stack-nvme ]]; then
        fail 'The bulk partition already contains another filesystem.'
    fi
    blkid -p -s UUID -o value "$bulk"
fi
