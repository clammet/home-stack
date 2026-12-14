# Home Stack dashboard

MicroOS runs the dashboard directly as the `home-stack-dashboard.service` systemd unit under its own unprivileged service account. A separate socket-activated service runs the allowed appliance commands on the host. Passkey registration persists under the dashboard's systemd state directory.

The dashboard shows live app health and deployment generations, recorded faults, bulk storage, and Home Assistant setup progress. It can also show PXE Fleet's service status when Fleet is enabled. Diagnostics cover the host and disks, container state, network interfaces and routes, timers, and the current boot's maintenance journal. Journal entries follow the appliance's existing logging settings.

The maintenance controls queue the existing recovery, container update, and MicroOS update services. The USB scrub control appears when a USB mirror is configured. An accepted request is queued in systemd. Use **Refresh status** to see the service state and **Maintenance journal** to inspect the result.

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

## Reuse the passkey on a new deployment

Once signed in, select **Export passkey settings**. Save `dashboard-auth.json` inside your private configuration directory as `secrets/dashboard-auth.json` and reference it in `config.json`.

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
