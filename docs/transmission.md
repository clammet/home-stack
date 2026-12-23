# Transmission

Add this entry to `apps` and configure the selected storage pool.

```json
{"name": "transmission", "kind": "transmission", "bulk_pool": "nvme"}
```

Home Stack bundles the ARM64 image made by [transmission-container](https://github.com/clammet/transmission-container). The preset uses `/downloads/complete` for finished downloads and `/downloads/incomplete` for unfinished ones. These are initial defaults. Keep changes within the downloads mount for persistence. Jellyfin's linked library continues to read the original complete directory. Both defaults are on the selected bulk pool so completing a torrent can rename its files within one filesystem. On the host, the currently active generation is identified by the `active.data` field in the app's root-only `state.json`. Its downloads are under `/srv/bulk/<pool>/apps/<name>/<active.data>/`. The daemon configuration and resume data are stored on the NVMe system filesystem.

On the trusted LAN, open `http://<pi-address>:9091/transmission/web/`. The default username is `transmission`. Read the generated password from the app's root-only `initial-admin.json`, or supply `settings.rpc_password` via a relative secret reference before building. Set `settings.web_port` to change the host UI port. The peer port is 51413 for TCP and UDP. Keep the HTTP web UI on the trusted LAN. The controller checks that the RPC endpoint requires authentication before accepting a generation.

Normal updates copy the stopped configuration and download generation together so rollback can restore consistent resume state and files. Keep enough free space for writes while a rollback generation exists. [Storage and rollback](storage.md)

Set Jellyfin's `settings.transmission` to this app's name to seed a **Transmission Downloads** library on a fresh installation. [Shared media mount](storage.md#transmission-downloads-in-jellyfin)
