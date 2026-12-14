# Pi-hole

The `pihole` preset serves DNS on UDP and TCP port 53 and the admin page at port 80 by default. Open `http://<pi-address>/admin/` and use the password you set in the app's `settings.admin_password`. Set a password of at least 12 characters through a [private secret file reference](configuration-directory.md#secret-references-and-seeds). Optional `settings.local_records` entries add LAN DNS names, and `settings.adlists` seeds blocklists on first deployment.

## Verify LAN DNS

From a different device on the LAN, replace `192.0.2.10` with the Pi's address and test both transports.

```sh
dig @192.0.2.10 home-stack-health.test +short
dig @192.0.2.10 home-stack-health.test +tcp +short
dig @192.0.2.10 example.com +short
```

The first two queries should return `192.0.2.1`. The third checks ordinary name resolution. Once the checks pass, configure the router to advertise the Pi as the LAN DNS server if you want clients to use it automatically. A public secondary resolver can bypass blocking. Keep the Pi's own `network.host_dns` independent so the appliance can resolve package repositories and registries while Pi-hole is starting.

Home Stack disables Pi-hole query logging and keeps its query database in memory. Gravity and blocklists persist on NVMe. For ongoing checks from a Mac, see the [DNS monitor](macos-monitor.md).
