# Home Stack dashboard

MicroOS runs the dashboard directly as the `home-stack-dashboard.service` systemd unit under its own unprivileged service account. A separate socket-activated service runs the allowed appliance commands on the host. Passkey registration persists under the dashboard's systemd state directory.

**Overview** shows application health, CPU and memory use, uptime, disk capacity, recorded faults, and recent controller jobs. The dashboard follows your system's light or dark appearance. While the tab is visible, status refreshes 30 seconds after the last check, or after 4 seconds while a job is in progress or the health report is unavailable. Status refreshes immediately when you return to the tab or select **Refresh status**. During maintenance, available readings continue to refresh. An application whose probe has yet to finish shows **Unknown**.

**Applications** lets you search by name or image and filter by status. Select an application name for its controls, latest update result, Home Assistant setup progress where applicable, and active, pending and previous generations. The arrow next to a healthy web app opens its gateway hostname or its permitted LAN endpoint. The PXE Fleet link uses the existing Home Stack passkey session. See [Fleet dashboard access](pxe-fleet.md#client-dashboard-access).

**Maintenance** runs recovery, automatic container updates, MicroOS updates and, on appliances with a USB mirror, a scrub. An accepted action is queued in systemd. The status banner names the running maintenance jobs and links to Maintenance.

**Diagnostics** opens on **Problems**, with links from failed maintenance jobs, application setup errors and failed application checks to their details. A job's status badge opens its systemd result, exit status and journal. Reconcile, container updates and MicroOS updates save the result of their latest controller run independently of the journal. When a run predates that reporting or exits before saving a result, the page shows the current recorded faults alongside the systemd result.

Home Assistant setup details show the failing steps and the requested entity ID from the current manifest for each name collision. A healthy Home Assistant container can still report a setup failure. Reconcile and Update containers both run setup, so they can both fail while all image checks report **Up to date**.

Diagnostics also runs fixed checks for the host and disks, containers, networking, timers, and the maintenance journal. Job journals and each application's **Journal** tab use the current boot. The appliance logging policy controls which entries are retained. Recent activity stores the last 24 controller actions and image update results.

## Eject and reconnect the USB mirror

In **Overview → Storage**, select **Eject** beside **USB mirror** and confirm the list of affected apps. You can also use **Maintenance → Eject USB mirror**. Home Stack stops those apps, flushes writes and unmounts the filesystem. Other apps keep running.

**Wait for “Safe to unplug both disks” before disconnecting the enclosure.** If eject fails, leave both disks connected and open **View journal**. Let any running scrub or SMART check finish, close other users of the mirror and retry. A failed eject may leave some apps stopped until the next recovery run.

The mirror stays unmounted while the same disks remain attached. Disconnect and reconnect the whole enclosure. The five-minute recovery job checks the configured filesystem UUID, both members and the Btrfs RAID1 data and metadata profiles before resuming dependent apps. Select **Maintenance → Reconcile apps** to check sooner. Apps you stopped manually stay stopped. SMART checks and monthly scrubs resume on their normal schedules.

Eject applies to the configured USB mirror for the current boot. A reboot restores normal automatic mounting. It does not power down the enclosure or eject other filesystems.

## Drive and RAID health

**Overview → Drive and RAID health** shows each drive's SMART status and temperature when available. **Diagnostics → Host and disks** also shows device paths, serial numbers and the time of the last reading. Storage warnings and failures appear under **Diagnostics → Problems**. The background check runs after boot and five minutes after each completed check. **Refresh status** shows the latest completed check.

The dashboard checks the configured USB mirror for both Btrfs RAID1 members, device error counters and scrub results. It also shows degraded arrays and synchronization activity for Linux MD RAID. A hardware RAID enclosure can expose a single logical disk. When it does, the enclosure's own RAID state requires its management tools. [Btrfs device statistics](https://btrfs.readthedocs.io/en/latest/btrfs-device.html#device-stats) · [Linux MD array status](https://docs.kernel.org/admin-guide/md.html#md-devices-in-sysfs)

New dashboard installations include `smartmontools`. On an existing MicroOS appliance, install it if `smartctl` is absent. Run the following before staging the [runtime update](runtime-updates.md) that contains storage monitoring, or reboot into the package snapshot if you already installed the runtime. [SUSE transactional updates](https://documentation.suse.com/sle-micro/6.1/html/Micro-transactional-updates/index.html)

```sh
sudo transactional-update --continue pkg install smartmontools
```

### JMicron JMS56x enclosures

Add `smart_jms56x` under `storage` in your private `config.json`. On a provisioned appliance, merge the same setting into `storage` in the root filesystem's `etc/home-stack/config.json`. Use a stable `by-id/` or `by-path/` name relative to the Linux disk symlink directory. Verify that each link resolves to the whole USB disk you already tested with `smartctl`. Use one entry per occupied slot. When both slots use the same Linux disk node, repeat the device name with the other slot number.

```json
{
  "storage": {
    "smart_jms56x": [
      {"device": "by-id/usb-YOUR_ENCLOSURE", "slot": 0},
      {"device": "by-id/usb-YOUR_ENCLOSURE", "slot": 1}
    ]
  }
}
```

Home Stack reads the configured slots in order. JMS56x passthrough uses LBA 33 for bridge commands and relies on `smartctl` to restore the sector when it closes the device. Configure only verified JMS56x devices and let each check finish. The bridge may wake disks during a check. [smartctl JMS56x options and sector handling](https://manpages.debian.org/trixie/smartmontools/smartctl.8.en.html)

## Add an application

Choose **Add application** from Overview or Applications. The dashboard supports one unprivileged, bridge-networked container per new application. For example, an HTTP service might use these values.

| Field | Example |
| --- | --- |
| Application ID | `site` |
| Container image | `docker.io/library/nginx:stable` |
| Port mappings | `8088:80/tcp` |
| Health check | HTTP |
| Host TCP port | `8088` |
| Health path | `/` |
| Container data path | `/data` |

Use a trusted, fully qualified image that runs on the appliance. Pick an unused host port of 1024 or higher. Separate multiple TCP or UDP mappings with commas. The probe must use one of this application's published TCP ports. For HTTP or HTTPS, choose a path that returns 200 on loopback. Use TCP to check whether a non-web service accepts connections. Only apps with an HTTP or HTTPS endpoint appear in Web access.

The data path is a directory **inside the container**. Home Stack manages the backing data generation. A configured bulk pool can also be mounted at `/bulk` on creation. Moving existing bulk data, binding arbitrary host directories, privileged or host-networked containers, and adding multi-container presets require provisioning.

Choose **Deploy application** to save the definition and queue the initial pull and health checks. Verify the result in Applications. On a subdomain gateway the new web port starts blocked. Enable **Direct LAN access** to use the port, or provision a hostname to use gateway HTTPS. The gateway protects the identified web port. Other published ports can be reachable directly. Review all mappings before deployment.

## Edit application settings

Select the gear on an application row. The editor offers the fields supported by that application.

- Include or exclude a container application from scheduled updates. This alone does not restart it.
- Set, replace or remove custom environment variables on supported containers. Stored values stay on the appliance. Leave a value blank to preserve it, or remove the row to unset it.
- For ordinary bridge containers, change the data mount, published ports or health probe. Keep the web endpoint fixed when a gateway is configured. Save image changes separately to queue a pull and deployment.
- Legacy environment-managed Pi-hole installations expose upstream DNS servers, DNSSEC, forwarding of single-label queries, the cache optimizer and the web session timeout. Jellyfin accepts existing read-only media directories within configured pools, outside managed application data.

Changes to the container environment or mounts queue a restart. A manually stopped app stays stopped and picks up the settings on its next start. Run an update check after starting to pull a changed image. If an existing deployment fails the new settings check, the controller attempts to restore the previous settings against the same data. This cannot undo changes the app itself made to its files.

Edits update the appliance's private runtime configuration. They do not rewrite the original configuration directory on your workstation. Keep that directory in sync for future rebuilds. The editor does not use application APIs to change accounts or other settings inside running services.

## Start, stop, or restart an application

Use the row shortcuts or select the application name for **Start**, **Stop**, and **Restart**. Home Stack applies container actions to the whole application, including database and worker containers in multi-container deployments. A stopped app stays stopped during scheduled maintenance and starts again when you choose **Start** or **Restart**, or when Home Stack reboots.

For PXE Fleet, **Restart** restarts `pxe-fleet.service` so it can load the saved Fleet configuration. It also briefly interrupts the client dashboard.

Open the **Power menu** in the dashboard header, choose **Power off** or **Restart**, and confirm. Both options stop applications and PXE Fleet before turning off or restarting the appliance. The dashboard shows each application's progress. If a stop fails, Home Stack cancels the power action and links to the shutdown journal. You can start any stopped applications from the dashboard.

## Check for application updates

Select the cloud download icon or open the application and select **Check for updates** to pull its configured container images and deploy them if they’ve changed. The selected app may go offline briefly while Home Stack tests the new deployment. If it fails the health checks, Home Stack restores the previous generation. Multi-container apps update as a group.

A per-app check queues behind other Home Stack maintenance and runs even if the app has `auto_update` set to `false`. **Update containers** in Maintenance runs the same check as the daily timer for apps with `auto_update` enabled. The Applications list shows the result of the last check. See **Recorded faults** or **Maintenance journal** for failures. If a Transmission update changes the active download generation, the regular recovery job refreshes any linked Jellyfin mounts.

PXE Fleet checks and validates its registry image while the controller is running. A changed image is installed automatically and Fleet restarts to verify it can serve client requests. If verification fails, Home Stack restores the previous controller image. **Last check** shows the result and time. To opt in to the regular container update schedule, open **PXE Fleet → Settings** and select **Include in scheduled updates**. With a local-only image, Fleet shows **Local image** and the update check is unavailable.

## Deploy changes to Home Stack

In **Maintenance → Home Stack runtime**, select **Check for updates** to compare the running runtime with the latest published release. Select **Install and reboot** to activate the release in a new MicroOS snapshot. Application image updates and **Update MicroOS** have their own controls. [Home Stack runtime updates](runtime-updates.md)

## Use a LAN subdomain gateway

Set a top-level `domain` in your private `config.json` and map enabled web app names to subdomain labels. Home Stack reserves `dashboard.<domain>` for the dashboard. OpenWISP also uses `api.<its-hostname>`. Both OpenWISP names follow the same access settings.

```json
{
  "domain": "home.example.net",
  "dashboard": {
    "proxy": {
      "email": "owner@example.net",
      "http_port": 8080,
      "setup_port": 8766,
      "wan_port": 8444,
      "subdomains": {
        "homeassistant": "ha",
        "jellyfin": "jelly",
        "pihole": "dns",
        "openwisp": "mgmt"
      }
    }
  }
}
```

The gateway takes LAN TCP 80 and 443. Set Pi-hole's `settings.web_port` to a free port such as 8081. The controller adds the gateway names as local Pi-hole records using the Pi's current IPv4 address, including DHCP addresses. Configure LAN clients to use Pi-hole for DNS. You can also provide equivalent records on another LAN resolver. The appliance adds `domain` to its own DNS search list.

The LAN listeners accept private IPv4 ranges by default. Set `dashboard.proxy.lan_networks` to the IPv4 CIDRs you want to allow, including any routed LAN or VPN ranges. Direct access to web service ports starts disabled. To open a service's port to the LAN, toggle **Direct LAN access** in **Web access**. The gateway keeps supporting services such as Pi-hole DNS and MQTT on their own protocol ports.

In an existing Home Assistant installation with UI-managed HTTP settings, open **Settings → System → Network → HTTP server**. Turn on **Trust X-Forwarded-For** and add `127.0.0.1/32` to **Trusted proxies**. Home Assistant uses its saved HTTP settings once it has imported the YAML configuration. [Home Assistant reverse proxy configuration](https://www.home-assistant.io/integrations/http/#reverse-proxies)

For a fresh installation on a release that imports HTTP settings from YAML, add the following to its `configuration.yaml`. Merge it into any existing `http` section.

```yaml
http:
  use_x_forwarded_for: true
  trusted_proxies:
    - 127.0.0.1
```

OpenCloud uses its gateway hostname as the canonical URL for new app state. Existing OpenCloud data retains its original issuer. An existing OpenWISP installation likewise has provisioned hostnames. Plan those apps' hostname migrations before switching a live deployment.

### Get a trusted certificate and optionally publish services

1. Point public A records for every configured hostname at your internet-facing IPv4 address. Include the dashboard and the OpenWISP API hostname. Remove any stale AAAA records for this IPv4 appliance.
2. Forward **WAN TCP 80 to the Pi's `http_port` (8080 above)** for HTTP-01 validation and renewal. LAN HTTP on port 80 redirects to HTTPS. After certificate issuance, the WAN HTTP listener also redirects configured hostnames to HTTPS and continues to serve ACME tokens.
3. Add your SSH public key before deploying. Open a setup tunnel with `ssh -N -L localhost:8766:127.0.0.1:8766 root@<pi-address>`. Visit `http://localhost:8766`, use **Test validation**, and then **Request certificate** after agreeing to the Let's Encrypt Subscriber Agreement. The LAN HTTPS listener presents a self-signed certificate until a valid Let's Encrypt certificate is installed.
4. Open `https://dashboard.<domain>` from the LAN and use the private setup code to enroll a passkey. An exported passkey for the same hostname can be imported instead.

WAN access starts off for every service. To allow it, configure `wan_port` and, after a certificate covers all gateway hostnames, enable **WAN access** for the desired services. Forward **WAN TCP 443 to `wan_port` (8444 above)**. Keep LAN ports 80 and 443 and direct service ports off the router's WAN forwards. The dashboard appears only on the LAN listener. Published services use their own authentication and have separate browser origins. Omit `wan_port` to remove the WAN HTTPS listener option.

## Existing two-hostname path proxy

Installations with `dashboard.proxy.public_host` use the configuration below.

Use this mode for a browser-trusted dashboard on your LAN with optional internet access to individual apps. nginx terminates HTTPS. Certbot obtains one certificate covering two names you control. Separate hostnames keep the dashboard session cookie and browser permissions away from the apps. The dashboard always requires a passkey after enrollment.

This mode uses [Let's Encrypt HTTP-01](https://letsencrypt.org/docs/challenge-types/). You need public DNS and inbound TCP 80 for validation and renewal. If your ISP blocks port 80 or uses carrier-grade NAT, you can instead supply a certificate obtained externally with DNS-01 using [direct LAN access](#enable-direct-lan-access).

### Configure the image and router

Add your public key to `ssh_authorized_keys` for the setup tunnel. Add this dashboard section to your private `config.json`, replacing both names and the contact email. Omit `dashboard.tls`. Use two distinct DNS names such as sibling subdomains. The dashboard origin needs an explicit free LAN port other than 80 or 443. For example, use 9000 if OpenWISP already owns 8443.

```json
{
  "dashboard": {
    "origin": "https://stack.example.net:8443",
    "proxy": {
      "public_host": "apps.example.net",
      "email": "owner@example.net",
      "http_port": 8080,
      "setup_port": 8766
    }
  }
}
```

1. Give the Pi a stable LAN address. Point both public A records at your router's public IPv4 address and keep them up to date. This appliance disables IPv6, so remove stale AAAA records for these names.
2. In LAN DNS, resolve both names directly to the Pi. With Pi-hole you can put `"192.168.1.2 stack.example.net apps.example.net"` in its `settings.local_records` array, substituting the Pi's address.
3. Build and boot the image. Configure only the following router forwards. Check the internal port carefully if Pi-hole uses its default port 80.

| Router TCP port | Pi TCP port | Purpose |
| --- | --- | --- |
| 80 | 8080 (`http_port`) | Keep this forward for the life of the certificate. Only ACME challenge files are public over HTTP. |
| 443 | 443 | Optional. Enable this forward when you want internet access to published apps. Unmatched paths return 404. |

Keep the dashboard's HTTPS port, SSH, setup port, dashboard backend (default 8765), DNS and individual application ports off the internet. Avoid router DMZ or automatic port mappings. The existing LAN app ports remain open as before. The proxy assumes a LAN behind a router with unsolicited inbound traffic blocked. The dashboard HTTPS listener accepts private IPv4 and loopback clients. It has no route on public port 443.

### Validate and enroll

From your computer, open a local tunnel using the same setup port on both ends.

```sh
ssh -N -L localhost:8766:127.0.0.1:8766 root@<pi-address>
```

1. Open `http://localhost:8766`. Check that nginx is running. Read the [Let's Encrypt Subscriber Agreement](https://letsencrypt.org/repository/), then use **Test validation**. Certbot performs a staging dry run. If it fails, check both public DNS records and the port 80 forward before retrying.
2. Select **Request certificate**. Wait for the certificate expiry date. The local page reports the last operation and any error. Certbot checks for renewal twice daily with a randomized delay after the first certificate is installed.
3. Copy the private enrollment code and open `https://stack.example.net:8443` from the LAN. Enter the code and select **Register passkey**, then **Sign in with passkey**. The code expires on registration or dashboard restart. An imported passkey for this hostname skips enrollment. If you previously used a different hostname such as `stack.home.arpa`, register a new passkey on the new deployment. Close the SSH tunnel when finished.

The setup listener binds only to IPv4 loopback. It can display the code, test validation, request a certificate and report certificate status without a passkey. It cannot configure routes, export credentials or run maintenance. Processes with access to host loopback, including host-network containers, are trusted for setup. Never proxy the setup port. The regular HTTP backend enforces authentication even for loopback connections.

### Publish a route

In **Web access**, select an application and add a disabled route. Check the app's own account settings and finish its onboarding before selecting **Enable**. Verify the result from a device off your LAN. Select **Disable** to stop new requests or **Remove** to forget the rule. No image rebuild is needed for route changes.

- For `/media`, nginx redirects the exact path to `/media/`. With **Strip prefix** checked, `/media/photos` reaches the app as `/photos`. Uncheck it for apps configured with a base path of `/media`. Query strings and WebSocket upgrades are supported.
- Apps that generate links or redirects from the site root may need their own base URL or trusted proxy settings. A route at `/` gives one app the entire public host. Prefixes cannot overlap, even when disabled.
- Targets come from enabled web presets and generic containers with an HTTP health check on a published TCP port or host network. nginx connects to loopback. For apps with their own HTTPS listeners, the local hop uses TLS without verifying the app's certificate. The public connection always uses the Let's Encrypt certificate.

**The dashboard passkey does not protect published apps.** A prefix mounts the whole application there. Apps on the public hostname share a [browser origin](https://developer.mozilla.org/en-US/docs/Web/Security/Defenses/Same-origin_policy) and may receive each other's cookies. Only publish mutually trusted services with appropriate authentication. To take everything offline independently of the Pi, remove the router's 443 forward.

Routes and certificate material persist in the `home-stack-proxy` systemd state directory. The privileged operations service validates targets and prefixes, checks the candidate with `nginx -t`, reloads nginx and verifies activation through a loopback probe. Old workers have five seconds to drain, which can interrupt streams. On SELinux hosts the policy service labels the gateway state and listener ports for HTTP and enables `httpd_can_network_connect` at boot. That boolean applies to all host services in the HTTP server domain. SELinux stays enforcing.

If the dashboard reports **Out of sync** or **Unconfirmed** routes, the running proxy could differ from the saved settings. Remove the 443 forward if necessary and use **Check renewal** to reconcile the configuration. If the dashboard is unavailable, inspect the local setup page and check the units over SSH.

```sh
systemctl status home-stack-proxy-policy.service home-stack-proxy.service
systemctl status home-stack-certificate@request.service home-stack-certificate@renew.timer
```

## Enable direct LAN access

Point a LAN DNS name such as `stack.home.arpa` at the Pi. Put a PEM certificate chain for that name and its unencrypted private key in your private configuration directory. Use a certificate your browser trusts so it can offer passkey registration. [MDN Web Authentication API](https://developer.mozilla.org/en-US/docs/Web/API/Web_Authentication_API)

Add this field to your private `config.json`, then build and boot the image.

```json
{
  "dashboard": {
    "origin": "https://stack.home.arpa:8765",
    "tls": {
      "certificate": {"secret_file": "secrets/dashboard-cert.pem"},
      "key": {"secret_file": "secrets/dashboard-key.pem"}
    }
  }
}
```

Open `https://stack.home.arpa:8765` and select **Register passkey**, then **Sign in with passkey**. The first successful registration establishes the owner. Sessions expire after eight hours or when the service restarts.

With TLS configured, the service listens on the IPv4 address in `network.address` when the Pi uses a static IP. With DHCP it listens on all IPv4 interfaces by default. Set `dashboard.listen_address` to the Pi's reserved address to listen on just that address. The listener uses the port in `origin` or 443 for a standard HTTPS URL. Provisioning opens that TCP port in the appliance firewall when available.

### Use an existing reverse proxy or SSH tunnel

Omit `tls` to keep an HTTP listener on loopback. For a local HTTPS reverse proxy, set `origin` to the browser-facing HTTPS URL and forward to `http://127.0.0.1:8765` with the original `Host` and `Origin` headers. The optional `dashboard.port` setting changes the backend port. For an SSH tunnel, set `origin` to `http://localhost:8765` and run `ssh -N -L localhost:8765:127.0.0.1:8765 root@<pi-address>`.

The dashboard requires device verification at sign-in by default. Set `dashboard.user_verification` to `"preferred"` to accept a signed passkey response with user presence even if the passkey provider skips device verification. The passkey provider can still prompt to verify you. Enrollment always requires device verification.

## Reuse the passkey on a new deployment

Once signed in, open **Owner** in the sidebar and select **Export passkey settings**. Save `dashboard-auth.json` inside your private configuration directory as `secrets/dashboard-auth.json` and reference it in `config.json`.

```json
{
  "dashboard": {
    "origin": "https://stack.home.arpa:8765",
    "auth": "secrets/dashboard-auth.json",
    "tls": {
      "certificate": {"secret_file": "secrets/dashboard-cert.pem"},
      "key": {"secret_file": "secrets/dashboard-key.pem"}
    }
  }
}
```

Use the same browser-facing hostname when you deploy again. The export contains the server-side public credential and owner ID. Signing in still requires the passkey on your device or synced through its passkey provider. For initial enrollment through HTTPS, use the hostname you plan to keep. An existing appliance uses its saved enrollment ahead of the credential bundled into its image.
