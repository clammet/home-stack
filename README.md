# Home Stack

Home Stack is an openSUSE MicroOS appliance for a Raspberry Pi 5 with an NVMe SSD. Install it over Ethernet with Raspberry Pi Network Install. The Pi then boots from NVMe, pulls the containers selected in your private configuration, and manages updates with health checks and application rollback.

## Services

The example configuration enables Pi-hole, Mosquitto, Home Assistant, Immich, and OpenCloud. Choose which services to run in your private configuration.

| Service guide | Purpose |
| --- | --- |
| [Pi-hole](docs/pihole.md) | LAN DNS and ad blocking |
| [Mosquitto](docs/configuration-directory.md#mosquitto-preset) | MQTT broker |
| [Home Assistant Container](docs/configuration-directory.md#home-assistant-initialization) | Home automation |
| [Immich](docs/immich.md) | Photo and video library |
| [OpenCloud](docs/opencloud.md) | File sync and sharing |
| [Jellyfin](docs/storage.md#jellyfin) | Media streaming |
| [Transmission](docs/transmission.md) | BitTorrent downloads |
| [OpenWISP](docs/openwisp.md) | OpenWrt device management |
| [PXE Fleet](docs/pxe-fleet.md) | Network boot and Pi thermostat provisioning |
| [Home Stack dashboard](docs/dashboard.md) | Add and configure containers, monitor health, run maintenance, and manage web access |

## Choosing seeds

Seed only what you want on a new installation. Once an app has an accepted data generation, recovery restarts it and updates copy its current data. Editing the original seed does not change a running installation. Restore is a separate future operation.

- Start with the app's own onboarding when possible. For each preference, check that you can change **and delete** it in the app, then restart it. Home Stack does not inspect seed contents for UI compatibility.
- Keep ports, hardware access, routing and required service settings in the appliance definition. Environment variables and authoritative config files can lock preferences even if you only supply them once.
- In Home Assistant, use the normal automation, script and scene includes. Create dashboards and helpers through HA. Declare serial adapters in `settings.serial_by_id` independently of any optional onboarding manifest. Finish pairing and late device settings in HA.
- Use Pi-hole's UI for DNS preferences on new installs. Leave Immich's config file unset for UI control. Keep optional templates outside seed directories, since the entire selected tree is copied.

See [first-install setup](docs/configuration-directory.md) for retry and compatibility details.

## Install to NVMe

You need a Pi 5 with Network Install available, wired Ethernet, a keyboard and display, and a workstation with Python 3.9 or newer. On macOS, install Lima with `brew install lima`. See the [network install guide](docs/network-install.md#minimal-network-install-with-separate-configuration) for Linux dependencies.

Copy the [example configuration](examples/configuration/README.md) to a new private directory. In its `config.json`, choose your apps and storage layout and add your public key to `ssh_authorized_keys` for access after setup. Replace the placeholder secrets and customize any example app seeds. See the [configuration guide](docs/configuration-directory.md).

```sh
(umask 077 && cp -R examples/configuration ../my-private-appliance)
```

1. **Serve the installer.** Use your own pristine MicroOS image after verifying that a copy boots on your Pi 5 and NVMe. Supply its trusted SHA-256 in an adjacent `.sha256` file or with `--base-sha256`. Run from this checkout with the path to your image.

   ```sh
   python3 serve-image.py --network-install dist/microos-pi5-nvme.img.xz
   ```

   In the Pi's Network Install Imager, go to **App settings → Content Repository → Use custom URL** and enter the printed URL, including `/a.json`. Apply and restart Imager, select **MicroOS Network Setup (Pi 5)**, and write to the NVMe. **This erases the selected drive.** Leave the server running until it prints `MicroOS first boot requested its SSH key`.

2. **Apply the private configuration.** From a second terminal in the same checkout, use the Pi's IP from the server output in place of `192.0.2.10`.

   ```sh
   python3 setup-appliance.py --host 192.0.2.10 --config-dir ../my-private-appliance
   ```

   Verify the Pi's SSH host key when prompted. Setup sizes the NVMe, applies your configuration over SSH, and reboots the Pi. Keep the Pi online for package downloads and container pulls. After reboot, SSH as `root` with your configured key or check app status in the dashboard if enabled.

## Deployment notes

- Keep the temporary HTTP installer on a trusted LAN. Use `--bind` if it advertises an address the Pi cannot reach.
- Plan NVMe capacity and back up existing data before flashing. Leave free space for updates. Apps assigned to USB need both members of the configured Btrfs mirror online. [Storage guide](docs/storage.md)
- Give the Pi a stable LAN address. Test Pi-hole from another LAN device before advertising it to clients, and keep the Pi's own resolver independent of Pi-hole. [Pi-hole LAN check](docs/pihole.md)
- Check each service's guide for first-run steps. Home Assistant Zigbee devices can still need pairing, and OpenWISP requires both its dashboard and API names in LAN DNS.
- Configure the dashboard's browser-facing origin and access mode before setup. The Let's Encrypt setup page uses a separate SSH tunnel. Published apps rely on their own logins. [Dashboard access](docs/dashboard.md)
- `setup-appliance.py` is for first installation. Use `update-appliance.py` to stage a tagged release of the dashboard, controller, and supporting runtime code while keeping your private configuration. [Home Stack runtime updates](docs/runtime-updates.md)
