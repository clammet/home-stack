# PXE Fleet and thermostat deployment

Home Stack can bundle the PXE Fleet controller and start it as a rootful Podman Quadlet. The controller handles TFTP, NFSv4.1 and Pi OS rollouts. Its state lives under `/var/lib/pxe-fleet`, where it retains Alpine generations and the private thermostat configuration and settings. Other clients can still use persistent NFS. Manage the controller image with `pxe-fleet.service` and Podman. Home Stack's regular application image updater manages Mosquitto and Home Assistant. [Podman Quadlet documentation](https://docs.podman.io/en/stable/markdown/podman-systemd.unit.5.html)

## Configure Home Stack

Add `pxe_fleet` and a dedicated thermostat MQTT account to your private configuration. The example uses documentation addresses and placeholder credentials. [Configuration example](../examples/configuration/pxe-fleet.example.json)

- Set `pxe_fleet.config.server_ip` to Home Stack's static LAN IPv4 address or DHCP reservation. Set `dns` to reachable resolvers. Add other boards to `pxe_fleet.config.clients` using the normal [Fleet client settings](https://github.com/clammet/pxe-fleet/blob/main/pxe_fleet/DOCS.md). Home Stack places the configuration on the host as `/etc/pxe-fleet/fleet.yaml`. The Fleet parser accepts the generated JSON as YAML.
- Set `pxe_fleet.thermostat.serial` and `ip` to the Pi 2's serial and DHCP reservation. Set `serial_device` relative to the Pi's device directory, preferably `serial/by-id/…` once you know its USB identity. Home Stack generates an Alpine ARMv7 client with a compressed RAM root and automatic SD bootloader updates enabled. Omit the thermostat block for a Fleet-only deployment.
- The default thermostat source is the latest stable release from `clammet/pxe-mqtt-thermostat`. The optional `bundle_release_url` and `bundle_asset` fields select the release API endpoint and archive filename. Fleet resolves the asset and verifies its SHA-256 on each OS check before staging. Use `bundle_url` and `bundle_sha256` together for a pinned HTTPS bundle. Remove the previous `apt_url`, `key_url`, and `key_sha256` fields when migrating.
- Enable Mosquitto and give the thermostat its own secret file. Set `mqtt_username` to that account. Home Stack seeds `config.toml` under `private/<serial-suffix>/pxe-mqtt-thermostat` in the controller's storage. The root-owned file has mode 0600 and is preserved on subsequent provisioning runs. It uses the appliance time zone and the broker on port 1883. Coordinate credential changes in Mosquitto and the private seed.
- The thermostat receives its configuration and last saved settings over pinned HTTPS at boot. It keeps changes in RAM and synchronizes the latest settings in the background. The first Alpine boot can import the existing NFS settings for the same serial. Previous NFS OS generations remain eligible for rollback.
- Configure Home Assistant's MQTT integration with its own Mosquitto account. For a new Home Assistant installation the [setup manifest example](../examples/configuration/homeassistant-setup.json) does this over loopback. For an existing installation, configure MQTT in Home Assistant.

## Bundle the controller

Set `pxe_fleet.controller_image` to a fully qualified registry reference. It
defaults to `ghcr.io/clammet/pxe-fleet:latest`. Both Home Stack builders fetch
the Linux ARM64 image and bundle it for bootstrap. At each controller service
start, Home Stack also tries the registry and validates the candidate against
the installed Fleet configuration before using it. If the registry is
unavailable or the candidate fails validation, it uses the local controller
image.

To assemble the appliance on macOS with the default registry source, run:

```sh
python3 build-macos.py --config-dir ../my-private-appliance \
  --base-image downloads/microos-pi5-nvme.raw.xz --base-sha256 '<trusted checksum>'
```

Before releases are published, or for a local build, create a single-image
ARM64 Docker archive from the PXE Fleet checkout:

```sh
docker buildx build --platform linux/arm64 --load \
  -t localhost/pxe-fleet:local ../pxe-fleet/pxe_fleet
docker save -o pxe-fleet-arm64.tar localhost/pxe-fleet:local
```

Pass `--pxe-fleet-image pxe-fleet-arm64.tar` to either builder as a fallback
when the registry image cannot be fetched. Set `controller_image` to `null`
to use only the archive. If the thermostat release is unavailable, configure a
locally built thermostat bundle at a reachable HTTPS URL and supply its SHA-256.
Both GitHub publishing workflows are disabled by default.

Allow about 20 GB of Fleet build/cache headroom per client OS architecture, plus client storage and other Home Stack data. Adjust `image_size_mib` before assembling the image. Keep the personalized image and seed files private.

## Commission the deployment

1. Boot Home Stack on the Pi 5 and verify the MicroOS kernel can load `loop` with SELinux enforcing. On the trusted client LAN allow TFTP, the Fleet control port (TCP 8099), and the RAM image HTTPS port (TCP 8100 by default). NFS clients and retained NFS rollbacks also need `nfsd` and TCP 2049. Home Stack adds these to the default firewalld zone during provisioning where firewalld is available. Verify the wired interface uses the intended zone.
2. Check `systemctl status pxe-fleet.service` and `podman logs pxe-fleet` as root. Wait for the Pi 2's `Boot target` message. Run `podman exec pxe-fleet python3 -m fleet.ctl status` to see reported client state.
3. Build the Pi 2 SD retry card from the [Fleet boot-media instructions](https://github.com/clammet/pxe-fleet/tree/main/boot-media), using its serial and the Fleet server address. The card uses the router's DHCP reservation and the embedded server address. For other boards using native Ethernet boot, configure their network bootloader and DHCP/ProxyDHCP separately.
4. Wire, calibrate and flash the ESP32-C3 using the [thermostat project instructions](https://github.com/clammet/pxe-mqtt-thermostat). With the Pi booted, check the Pi’s reported generation and health from the Fleet controller. The OpenRC thermostat service sends diagnostics to the client’s bounded `run/fleet.log`. In Home Assistant, check that MQTT discovery shows the climate entity, room sensor and valve diagnostics.
5. Verify closure, position feedback and a small controlled opening on the bench before enabling Heat or Auto. Check behavior during Pi, USB, broker, network and power interruptions. A powered-off or disconnected actuator can leave the valve at its last position. Provide a separate fail-close mechanism if the installation requires one.
6. Confirm the Pi boots with NFS disabled for an Alpine-only deployment. While heating, take Home Stack offline and verify that local valve control continues. Restore the server before rebooting the Pi and check that synchronized settings come back. Back up the Fleet state and Home Stack app data before an appliance reflash or in-place controller upgrade.

Restart `pxe-fleet.service` in a maintenance window to pick up the current controller image or an edited Fleet configuration. Keep `/var/lib/pxe-fleet` attached at the same location for controller upgrades.
