# PXE Fleet and thermostat deployment

Home Stack can bundle the PXE Fleet controller and start it as a rootful Podman Quadlet. The controller handles TFTP, NFSv4.1 and Pi OS rollouts. Its state lives under `/var/lib/pxe-fleet`, where it retains Alpine generations and the private thermostat configuration and settings. Other clients can still use persistent NFS. Use **Check for updates** in the PXE Fleet application row to update the controller image. [Podman Quadlet documentation](https://docs.podman.io/en/stable/markdown/podman-systemd.unit.5.html)

## Configure Home Stack

Add `pxe_fleet` and a dedicated thermostat MQTT account to your private configuration. The example uses documentation addresses and placeholder credentials. [Configuration example](../examples/configuration/pxe-fleet.example.json)

- Reserve a stable LAN IPv4 address for the Home Stack Pi. Fleet shares the host's networking. Home Stack uses the appliance's static address when configured. With DHCP, Fleet selects its address from the routes to the configured clients. You can override it with `pxe_fleet.config.server_ip`. Set `dns` to reachable resolvers. Add other boards to `pxe_fleet.config.clients` using the normal [Fleet client settings](https://github.com/clammet/pxe-fleet/blob/main/pxe_fleet/DOCS.md). Home Stack installs the generated Fleet configuration as `fleet.yaml`.
- Set `pxe_fleet.thermostat.serial` and `ip` to the Pi 2's serial and DHCP reservation. Set `serial_device` relative to the Pi's device directory, preferably `serial/by-id/…` once you know its USB identity. Home Stack generates an Alpine ARMv7 client with a compressed RAM root and automatic SD bootloader updates enabled. Omit the thermostat block for a Fleet-only deployment.
- The default thermostat source is the latest stable release from `clammet/pxe-mqtt-thermostat`. The optional `bundle_release_url` and `bundle_asset` fields select the release API endpoint and archive filename. Fleet resolves the asset and verifies its SHA-256 on each OS check before staging. Use `bundle_url` and `bundle_sha256` together for a pinned HTTPS bundle.
- Enable Mosquitto and give the thermostat its own secret file. Set `mqtt_username` to that account. Home Stack seeds `config.toml` under `private/<serial-suffix>/pxe-mqtt-thermostat` in the controller's storage. The root-owned file has mode 0600 and is preserved on subsequent provisioning runs. It uses the appliance time zone and the broker on port 1883. Coordinate credential changes in Mosquitto and the private seed.
- The thermostat receives its configuration and any settings saved since commissioning over pinned HTTPS at boot. It keeps changes in RAM and synchronizes the latest settings in the background.
- Configure Home Assistant's MQTT integration with its own Mosquitto account. The setup manifest example does this over loopback during onboarding. [Home Assistant setup manifest](../examples/configuration/homeassistant-setup.json)

## Bundle the controller

Set `pxe_fleet.controller_image` to a fully qualified registry reference. It
defaults to `ghcr.io/clammet/pxe-fleet:latest`. Both Home Stack builders fetch
the Linux ARM64 image and bundle it for bootstrap. Fleet starts with the
installed image and uses the registry at startup if it has no local image.
With the Fleet dashboard enabled, a controller that reports a
configuration error can still start its dashboard and list the fields to fix.
This requires a controller image with dashboard recovery support.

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

## Client dashboard access

When Home Stack's own dashboard is enabled, sign in with your usual passkey
and choose **Open client dashboard** in the **PXE Fleet** row under **Applications**. You can also
bookmark `/fleet/` on the same Home Stack dashboard address. Both monitoring
and editing require the signed-in Home Stack session.

The PXE Fleet container serves the page and API through a private Unix socket
that the Home Stack dashboard account can reach. There is no separate Fleet
web port to open. This uses the appliance's existing dashboard HTTPS or SSH
tunnel setup. Use a current Fleet controller image that supports the private socket.

Set `pxe_fleet.dashboard` to `false` to hide the client dashboard while keeping
PXE Fleet running. To opt in explicitly, set it to `true` and enable Home Stack's
top-level `dashboard` settings. Deployments that used the separate Fleet
listener settings can remove that block to use the default, or replace it
with the boolean.

If you already have a Home Stack passkey, use it as usual. With the Home Stack
gateway, first-time enrollment uses the private code from the gateway's local
setup page. For direct HTTPS with Fleet enabled and no passkey registered, read
the code in `fleet-enrollment.json` in the Home Stack dashboard's systemd state
directory over SSH as an administrator. The file is deleted after enrollment.
Passkeys available through a trusted synced account can sign in from its other
devices too.

The dashboard can start while Fleet's boot services are paused. For initial
setup, the thermostat's serial and IP can be left blank while the dashboard is
enabled. Complete those fields in the private Home Stack configuration and apply
the resulting configuration and thermostat seed before commissioning the client.

The client dashboard saves changes to the appliance's generated Fleet config.
Fleet applies client edits automatically. Carry the changes back to the private
`config.json` before reprovisioning, which regenerates the installed config.

## Commission the deployment

1. Boot Home Stack on the Pi 5 and verify the MicroOS kernel can load `loop` with SELinux enforcing. On the trusted client LAN allow TFTP, the Fleet control port (TCP 8099), and the RAM image HTTPS port (TCP 8100 by default). Clients configured for NFS also need `nfsd` and TCP 2049. Home Stack adds the configured ports to the default firewalld zone during provisioning where firewalld is available. Verify the wired interface uses the intended zone.
2. Check `systemctl status pxe-fleet.service` and `podman logs pxe-fleet` as root. Wait for the Pi 2's `Boot target` message. Run `podman exec pxe-fleet python3 -m fleet.ctl status` to see reported client state.
3. Build the Pi 2 SD retry card from the [Fleet boot-media instructions](https://github.com/clammet/pxe-fleet/tree/main/boot-media), using its serial and the Fleet server address. The card uses the router's DHCP reservation and the embedded server address. For other boards using native Ethernet boot, configure their network bootloader and DHCP/ProxyDHCP separately.
4. Wire, calibrate and flash the ESP32-C3 using the [thermostat project instructions](https://github.com/clammet/pxe-mqtt-thermostat). With the Pi booted, check the Pi’s reported generation and health from the Fleet controller. The OpenRC thermostat service sends diagnostics to the client’s bounded `run/fleet.log`. In Home Assistant, check that MQTT discovery shows the climate entity, room sensor and valve diagnostics.
5. Verify closure, position feedback and a small controlled opening on the bench before enabling Heat or Auto. Check behavior during Pi, USB, broker, network and power interruptions. A powered-off or disconnected actuator can leave the valve at its last position. Provide a separate fail-close mechanism if the installation requires one.
6. Confirm the Pi boots with NFS disabled for an Alpine-only deployment. While heating, take Home Stack offline and verify that local valve control continues. Restore the server before rebooting the Pi and check that synchronized settings come back. Back up the Fleet state and Home Stack app data before an appliance reflash or in-place controller upgrade.

## Update the controller

To check for a new controller image from the host, start
`home-stack-fleet-update.service`. The job validates a changed image before
restarting Fleet and restores the previous image if readiness checks fail.
Both images use the same persistent Fleet data.

With automatic addressing and no clients, Fleet waits for the first client
before starting boot services. Home Stack accepts this paused state only when
the dashboard responds and reports no errors. A running controller must still
answer on its client control port.

Set `pxe_fleet.auto_update` to `true` when provisioning to opt in to scheduled
container updates, or enable the setting in the dashboard afterward.
