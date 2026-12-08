# OpenWISP

Add this entry to `apps`.

```json
{"name": "openwisp", "kind": "openwisp"}
```

Add DNS records for `openwisp.home.arpa` and `api.openwisp.home.arpa` pointing to the appliance. Set `settings.domain` to the dashboard name if you use another private zone. The API uses the `api.` subdomain, and both share cookies scoped to the dashboard name. Set `settings.web_port` to override the default HTTPS port of 8443. Open `https://openwisp.home.arpa:8443/admin/` and use the `admin` account. The initial password is stored in the root-only `initial-admin.json` under the app's state directory. You can supply `settings.admin_password` through a secret file reference before building.

Each hostname gets a self-signed certificate in the OpenWISP generation. Clients, including enrolled OpenWrt devices, need to trust the applicable certificate or use a trusted TLS setup. The API, PostgreSQL, Redis and internal services communicate over a dedicated Podman network. Only the ingress HTTPS port is published. This preset includes the configuration controller, API, notifications and task workers. RADIUS, VPN, firmware upgrades, topology and metrics collection require a separate deployment.

## ARM64 builds and updates

Home Stack bundles the published ARM64 images from `ghcr.io/clammet/openwisp-container` by default. Automatic updates follow the stable release published as `latest`. Set `settings.release_repository` for an alternative registry or set `auto_update` to `false` to keep the bundled release. An alternative repository must provide `nginx`, `dashboard`, `api` and `websocket` images with `latest` tags and matching OCI version labels.

Image assembly requires a complete, matching set of published images. The appliance checks that the application images also agree before a scheduled update, then deploys the group through its normal health checks and rollback. [ARM64 release repository](https://github.com/clammet/openwisp-container)
