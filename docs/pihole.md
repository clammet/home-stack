# Pi-hole

The `pihole` preset serves DNS on UDP and TCP port 53 and the admin page at port 80 by default. Open `http://<pi-address>/admin/` and use the password you set in the app's `settings.admin_password`. Set a password of at least 12 characters through a [private secret file reference](configuration-directory.md#secret-references-and-seeds). Optional `settings.local_records` entries add LAN DNS names, and `settings.adlists` seeds blocklists on first deployment.

New installations seed the admin password, DNS preferences, forwarding, user records and session timeout into Pi-hole once. Edit them in Pi-hole afterwards. The appliance retains its health record, gateway routing, listener and privacy settings. Existing installations keep their environment overrides and dashboard editor because removing those overrides can reset FTL settings. Setting `settings.seed_preferences` to `false` selects this legacy behaviour for a new deployment.

## Verify LAN DNS

From a different device on the LAN, replace `192.0.2.10` with the Pi's address and test both transports.

```sh
dig @192.0.2.10 home-stack-health.test +short
dig @192.0.2.10 home-stack-health.test +tcp +short
dig @192.0.2.10 example.com +short
```

The first two queries should return `192.0.2.1`. The third checks ordinary name resolution. Once the checks pass, configure the router to advertise the Pi as the LAN DNS server if you want clients to use it automatically. A public secondary resolver can bypass blocking. Keep the Pi's own `network.host_dns` independent so the appliance can resolve package repositories and registries while Pi-hole is starting.

## Resolve names registered by the DHCP server

Keep DHCP on the router and advertise Pi-hole as the DNS server for clients. Configure `settings.conditional_forwarding` on the Pi-hole app to send lookups for the DHCP domain and reverse lookups for the listed networks to the router. Pi-hole serves its local records, including the gateway hostnames, before forwarding. The router needs to answer for the DHCP domain locally, including unknown names, to avoid a forwarding loop. [Pi-hole reverse server configuration](https://docs.pi-hole.net/ftldns/configfile/#revservers)

```json
{
  "server": "192.0.2.1",
  "domain": "home.example.net",
  "networks": ["192.0.2.0/24", "198.51.100.0/24"]
}
```

If Pi-hole uses DNSSEC and the router returns unsigned local answers for a public DNS suffix, set `unsigned_local_zone` to `true` in that object. Pi-hole treats only the configured DHCP zone as unsigned and continues validating other domains. [dnsmasq trust anchors](https://thekelleys.org.uk/dnsmasq/docs/dnsmasq-man.html)

Home Stack disables Pi-hole query logging and keeps its query database in memory. Gravity and blocklists persist on NVMe. For ongoing checks from a Mac, see the [DNS monitor](macos-monitor.md).

## Use short LAN names in apps

When Pi-hole has conditional forwarding, configured local records, or gateway records, the controller points the other managed apps at Pi-hole. With the forwarding example above, an app can use `workstation` for a DHCP client registered as `workstation.home.example.net`. The search list uses the DHCP domain followed by the top-level `domain` if different. Immich and OpenWISP search their private Podman network first so service names such as `redis` stay local.

The host and Pi-hole keep their independent DNS settings. Apps rely on Pi-hole for both LAN and public DNS while this feature is active. Reserve a stable address for the Pi. The controller recreates affected containers on the next reconciliation if the address or search list changes.

To check the lookup from Jellyfin, substitute your app name and a registered LAN hostname.

```sh
podman exec home-stack-jellyfin getent ahostsv4 workstation
```
