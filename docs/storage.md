# NVMe and USB bulk storage

Use [the 512 GB storage example](../examples/configuration/storage-512gb.example.json) as a reference for your private configuration. Keep your network settings, SSH keys, and application preferences. Replace the example USB UUID with your mirror's filesystem UUID.

| Area | Example allocation | Contents |
| --- | --- | --- |
| NVMe system and apps | 244,000 MiB (~238 GiB) of the raw image, including boot and seed partitions | MicroOS, Podman images and writable layers, app configuration, Jellyfin database and cache, Immich PostgreSQL, Valkey and model cache, and OpenCloud's configuration, identity and internal data |
| NVMe bulk | 244,000 MiB (~238 GiB) Btrfs partition mounted at `/srv/bulk/nvme` | Immich's `/data` in the example. Other apps can use this pool |
| USB bulk | Two 1 TB disks, approximately 1 TB usable before filesystem overhead, mounted at `/srv/bulk/usb` | OpenCloud user and project files and Jellyfin's media library in the example |

The image size in the example is 488,000 MiB (511,705,088,000 bytes). Check the NVMe's actual byte capacity before writing the image. Boot and the archive seed take part of the system allocation. The builder preserves the base boot layout and formats the NVMe bulk partition inside the raw image. Bases using MBR need two free primary partition slots. The raw image is sparse, but hashing and flashing still process its full logical size. The Pi 5 still needs a [MicroOS base qualified for NVMe boot](pi5-boot.md).

`storage.nvme_bulk_mib` selects the bulk partition size within `image_size_mib`. Omitting it keeps the existing single-data-filesystem layout. `storage.usb_uuid` can be used independently of the NVMe split.

## Commission the USB mirror once

Set the enclosure to individual-disk mode. Linux should see two separate disks with stable identifiers. Use a powered enclosure.

On the Pi or on another Linux machine, identify the members with `lsblk -o NAME,PATH,SIZE,MODEL,SERIAL,TRAN,FSTYPE,MOUNTPOINTS` and `ls -l /dev/disk/by-id/`. Compare the identifiers with the two intended physical disks. If the enclosure supplies only one logical disk or gives both members indistinguishable identifiers, fix that before proceeding.

Back up any existing contents. For **two empty disks**, create a GPT with one aligned Linux filesystem partition on each. Set `disk_a` and `disk_b` to their verified, distinct whole-disk paths under `/dev/disk/by-id/`. The partition commands replace each selected disk's partition table.

```bash
printf 'label: gpt\n, , L\n' | sudo sfdisk "$disk_a"
printf 'label: gpt\n, , L\n' | sudo sfdisk "$disk_b"
sudo udevadm settle
sudo mkfs.btrfs -L home-stack-usb -d raid1 -m raid1 "${disk_a}-part1" "${disk_b}-part1"
sudo btrfs device scan
sudo blkid -s UUID -o value "${disk_a}-part1"
```

Use the shared Btrfs filesystem UUID in `storage.usb_uuid`. Both members must be present for normal startup. Home Stack mounts by UUID, verifies both devices and the RAID1 profiles, and retries on its recovery timer. If a pool is unavailable, dependent apps pause and apps using other available storage continue. Diagnose a missing disk before choosing a degraded recovery mount or replacement. [Btrfs device management](https://btrfs.readthedocs.io/en/latest/Volume-management.html) · [Btrfs RAID profiles](https://btrfs.readthedocs.io/en/latest/mkfs.btrfs.html#profiles)

The image schedules a monthly USB scrub. On the Pi, check current storage and device errors with:

```bash
sudo python3 /etc/home-stack/controller.py status
sudo btrfs filesystem usage /srv/bulk/usb
sudo btrfs device stats /srv/bulk/usb
sudo btrfs scrub status /srv/bulk/usb
```

Keep an independent backup. The mirror handles one disk failure. Accidental deletion, enclosure failure, and loss of the Pi or both drives can still affect both copies.

## Choose where each app stores bulk data

| App | Setting | Container mount |
| --- | --- | --- |
| Immich | `bulk_pool` set to `nvme` or `usb` | `/data` |
| OpenCloud | `bulk_pool` set to `nvme` or `usb` | `/var/lib/opencloud/storage/users` |
| Transmission | `bulk_pool` set to `nvme` or `usb` | `/downloads` |
| Generic container | `bulk_pool` set to `nvme` or `usb` | `/bulk` plus the existing managed `data_path` |
| Jellyfin | `settings.media.nvme` and/or `settings.media.usb` set to a relative directory | `/media/nvme` and/or `/media/usb`, read-only |

Immich and OpenCloud keep application metadata on NVMe. For apps with writable bulk data, the controller pairs each NVMe generation with its bulk directory under the pool's `apps/<name>/`. It stops writers before copying both directories and retains the same pair for rollback. Btrfs reflinks allow the copy to share unchanged file contents. Keep free space on both filesystems for updates. Use each application's backup procedure before moving an existing deployment to a different pool. Restore into an installation configured for the destination pool. Changing `bulk_pool` or replacing its filesystem UUID in an existing configuration does not migrate the data. After NVMe loss or reimaging, Home Stack protects existing managed bulk files and requires the corresponding restored app state. [OpenCloud storage layout](https://docs.opencloud.eu/docs/admin/configuration/storage/storage-posix/)

## Jellyfin

The example assigns Jellyfin to `usb/media`. Home Stack creates its library directory on first initialization. Copy media to `/srv/bulk/usb/media`, open `http://<pi-address>:8096`, and add `/media/usb` during Jellyfin setup. Add a second pool directory in `settings.media` if you want both sources. Jellyfin waits for all its configured media directories before starting.

Jellyfin uses the official ARM64 image and the controller checks `/health` during deployment. The preset permits playback of original files. It keeps `ffprobe` for reading media metadata and blocks FFmpeg jobs, including transcoding, remuxing, trickplay generation, and server-side subtitle extraction. Use a client that supports your files and subtitles directly. In Jellyfin user settings, you can turn off playback that requires transcoding or remuxing so clients get the corresponding capability restrictions up front. [Container setup](https://jellyfin.org/docs/general/installation/container/?method=podman) · [Jellyfin user permissions](https://jellyfin.org/docs/general/server/users/)

### Transmission downloads in Jellyfin

Set `settings.transmission` on the Jellyfin app to the name of an enabled Transmission app.

```json
{"name": "jellyfin", "kind": "jellyfin", "settings": {"media": {"nvme": "media"}, "transmission": "transmission"}}
```

Home Stack creates a **Transmission Downloads** library at `/media/transmission` on the first Jellyfin installation. It enables real-time monitoring and mounts the active Transmission generation's completed directory read-only. For an existing Jellyfin installation, add `/media/transmission` in the Jellyfin dashboard. The separate `/media/nvme` mount is available for regular media libraries. When Transmission commits a new generation, Home Stack recreates Jellyfin with the new source at the same in-container path. [Jellyfin libraries](https://jellyfin.org/docs/general/server/libraries/)
