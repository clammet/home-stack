# Validation record

24 October 2026.

Completed:

- Configuration validation and generated shell syntax checked locally on macOS/Python 3.9. Generated systemd units also passed `systemd-analyze verify` in Linux (only unrelated Ubuntu vendor-unit deprecation notices).
- Standard-library unit tests cover parsed configuration, image geometry/checksums, compressed catalogue metadata, DNS packets, generation acceptance, failed migrations, interrupted deployments, failed recovery, data-copy/pull failures, cleanup and persistent faults.
- All 25 local tests passed. The three Linux disk tests passed as root in a temporary Ubuntu 26.04 ARM64 Lima VM: GPT and MBR assembly, and an ext4 capacity regression check for an 8 GiB archive payload. They resized Btrfs, preserved boot/root identity and copied two application archives outside Combustion's in-memory payload. VM deletion completed successfully.
- Full assembly of a 32 GiB experimental upstream MicroOS image with both real ARM64 containers completed. The macOS wrapper verified the transferred image's SHA-256 and deleted the temporary VM. The output and nonsecret manifest are in `dist/`; a generated private test configuration is in `build/validation.json`. This validates assembly, not Pi boot. That build used an explicit `eth0` setting; use the current example's automatic wired-interface selection for a new deployment build.
- After adding the macOS monitor and local server, 34 local tests pass. These include actual localhost HTTP requests, byte-range resumption, compressed-image validators, rejected traversal/unlisted files, and changed-image detection. Monitor tests exercise DNS-answer parsing, consecutive failures, recovery, notification retries and sleep gaps. Installation/reinstallation/removal are tested in temporary directories with native `plutil`; launchd and desktop notifications are mocked, so no real monitor was installed during testing.

Not established by these tests:

- Physical Raspberry Pi 5 / NVMe HAT boot.
- Full MicroOS first boot, SELinux behaviour, network/firewall reachability and Home Assistant integrations on the target.
- Successful and failed transactional OS update/reboot on hardware.
- Embedded Imager's custom-catalogue behaviour or writing an SSD by Network Install.
- Actual desktop notification permission/banner delivery and a real LaunchAgent's login lifecycle on the target Mac; use the monitor's `test-notification` after installation.

Unit tests simulate container execution to inject failure and power-loss states. Disk integration tests use synthetic MicroOS/AArch64 markers, not a Pi boot. Do not interpret either as a hardware-certified appliance release.

Use the [Pi 5 acceptance checklist](pi5-boot.md) before deployment.

## Immich support — 29 October 2026

Local validation covers Immich configuration parsing, matching image tags and explicit pins, optional JSON seeds and transfer, reserved environment values, port/dependency-name collisions, all four ARM64 archive build inputs, private dependency networking, credential handling and first-run health checks without an account. Simulated deployments cover dependency-only updates, partial pull failures, interrupted upgrades, group rollback with media/database preservation, initial failure cleanup, missing-data refusal and cross-application image retention.

Both the default configuration and the synthetic configuration directory render successfully. Generated shell scripts pass `bash -n`, and the rendered standalone controller imports its bundled helpers successfully. The optional Immich configuration example also loads and renders. The local test suite has 72 tests: 69 pass and the three opt-in Linux disk integration tests are skipped.

These checks mock container execution; no live Immich onboarding, upload, processing, database migration or Podman/SELinux acceptance on the Pi has been established. The earlier complete disk-image build predates Immich support. Follow the [Immich acceptance steps](immich.md#storage-and-hardware) before relying on a new installation.

## OpenCloud support — 1 November 2026

The official production image's manifest includes Linux/ARM64. Local validation covers configuration and secret transfer, HTTPS origins, direct/reverse-proxy TLS settings, managed environment values, port collisions, and one ARM64 archive input. Runtime tests exercise explicit initialization with private credentials, stable credentials across retries, UID/GID ownership setup, preservation of both persistent mounts, missing-data refusal, persisted URL/issuer checks, and configuration/file/credential recovery after failed or interrupted updates. Updates do not rerun initialization.

No Docker daemon was running locally. Container execution was simulated. Live OpenCloud first login, file transfers, desktop sync, reverse proxy routing, Podman/SELinux behavior and real update/rollback on the Pi remain unverified. The earlier complete image build predates OpenCloud. Follow the [OpenCloud acceptance steps](opencloud.md#storage-and-acceptance) on the target.

## PXE Fleet and thermostat support — 6 December 2026

Both upstream parsers accepted Home Stack's generated configuration. The ARM64 Linux VM built the real Fleet controller image, converted it to the bundled Docker archive and loaded it through the generated Quadlet. The test fetched a file over TFTP, connected to the NFS and control listeners before and after restart, confirmed the Pi 2 registration, and verified that rerunning provisioning preserved the private thermostat configuration with UID/GID 2235 and mode 0600.

All 68 Fleet tests and all nine thermostat tests passed. Home Stack passed 102 tests in Linux, including all three disk assembly tests. The macOS-only test was skipped there and passed in the separate macOS run. The thermostat Debian package built successfully, and the daemon passed a local MQTT integration test against simulated USB telemetry.

Physical acceptance still covers Pi 5 MicroOS/NVMe boot with SELinux enforcing, Pi 2 boot from the prepared SD card, thermostat bundle startup, Home Assistant discovery, and ESP32-C3 calibration and valve behavior. [Commissioning steps](pxe-fleet.md#commission-the-deployment)

## Alpine RAM thermostat

The Linux VM built the ARMv7 Alpine root using the Raspberry Pi v7 kernel and
generated a matching initramfs and SD update payload. The root was about 42 MiB
compressed and the initramfs about 18 MiB. The Home Stack, Fleet, and thermostat
suites passed. A Linux mount-namespace test downloaded and verified the real
SquashFS over HTTPS, started the ARMv7 thermostat with simulated serial
telemetry, synchronized an MQTT setpoint, and continued issuing valve targets
with Fleet HTTPS and MQTT stopped.

The Pi 2 emulator reached early Linux startup and stalled at emulated USB
networking. Physical SD boot, tryboot and valve commissioning remain acceptance
checks.

## Dashboard web access

Local tests exercised the setup listener, passkey enrollment gate, port and target validation, route conflicts, rejected reloads and recovery. An unprivileged nginx process served synthetic HTTP-01 tokens, rejected a dashboard hostname on the public port, forwarded path prefixes and query strings to a loopback server, and disabled one route while preserving another. The subdomain gateway test also verifies LAN and WAN routing with matching and mismatched request and TLS hostnames. These integration tests run when nginx and OpenSSL are available to a non-root user.

A separate local test used Certbot with Pebble, Let's Encrypt's test ACME server. The dry run, issuance and renewal check succeeded. Both HTTPS listeners served a certificate verified against the test CA. No production certificate was requested.

The appliance still needs a MicroOS boot with SELinux enforcing to verify package installation, systemd units and labels. Follow the [dashboard commissioning steps](dashboard.md#get-a-trusted-certificate-and-optionally-publish-services) to verify public DNS and forwarding, a real trusted passkey enrollment and off-LAN reachability before relying on it.
