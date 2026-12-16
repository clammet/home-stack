# Update the Home Stack runtime

GitHub Actions builds `home-stack-runtime.tar.gz` from versioned source and stores it as an asset on a tagged [GitHub Release](https://github.com/clammet/home-stack/releases). The same bundle works across appliances. It contains the dashboard and its web assets, the Python controller and support modules, the Jellyfin helper scripts, and the controller's systemd units. Appliance-specific settings, certificates, SSH keys, filesystem UUIDs, app data, and generated Fleet settings stay on the Pi. A change that needs new OS packages or a new provisioning setting needs a separate maintenance deployment.

Application containers continue to use the application's registry and the existing daily update job. MicroOS packages continue to use the host's OS repositories. The Home Stack runtime installer migrates an existing PXE Fleet registry configuration to a dedicated controller update job at the next reboot. Use **Check for updates** in the PXE Fleet application row to install controller image updates after the runtime upgrade. [PXE Fleet controller updates](pxe-fleet.md#bundle-the-controller)

## Publish a runtime release

In the repository's **Settings → General → Releases**, enable **Enable release immutability** before publishing the first runtime release. GitHub locks the published tag and asset and issues a release attestation. [GitHub release immutability](https://docs.github.com/en/code-security/how-tos/secure-your-supply-chain/establish-provenance-and-integrity/prevent-release-changes)

Push to `main` to publish a runtime release automatically. The workflow tests the pushed commit, increments the patch number from the highest version tag, and attaches the archive to a draft before publishing. A rerun reuses a version already tagged on that commit. To choose a version explicitly, push a tag such as `v1.4.0` on the commit you want to release. Pushing that tag with the commit lets the automatic workflow reuse it. [Runtime release workflow](../.github/workflows/runtime-release.yml)

To build an archive locally for inspection, run this from the checkout.

```sh
python3 -m home_stack.runtime_bundle build --tag v1.0.0 --output dist/home-stack-runtime.tar.gz
```

## Update from the dashboard

Open **Maintenance → Home Stack runtime** and select **Check for updates**. The dashboard shows the running version and any newer public Home Stack release. **Install and reboot** queues the selected version. The appliance checks GitHub's immutable release metadata over HTTPS, verifies the archive's SHA-256, stages it under the maintenance lock, and reboots after staging succeeds. Sign in again after the reboot to check the running version. [GitHub release assets API](https://docs.github.com/en/rest/releases/assets)

Install the first release that contains the dashboard updater from a workstation. The workstation updater also supports manually selecting a release and verifies the archive against GitHub's signed release attestation.

## Update from a workstation

Use a current Home Stack checkout on your workstation with Python 3.9 or newer, an authenticated GitHub CLI that supports `gh release verify-asset`, and the SSH key already authorized on the Pi. The workstation downloads and verifies the selected release against GitHub's attestation before sending the archive over SSH. This also works with a private repository when your workstation's GitHub account has read access. [GitHub CLI asset verification](https://cli.github.com/manual/gh_release_verify-asset)

```sh
python3 update-appliance.py --host stack.local --check
python3 update-appliance.py --host stack.local --reboot
```

Replace `stack.local` with your Pi's name or address. Use `--identity` if SSH needs a specific key, or `--tag v1.0.0` to select a specific published release. The version check reports the runtime in the currently booted snapshot. A Pi installed before the first runtime release is reported as a provisioned build.

The update joins the existing Home Stack maintenance lock, installs the payload in a MicroOS transaction, and checks that the installed Python modules import in that snapshot. The new runtime activates at reboot. Omit `--reboot` to stage the release for the next reboot. For the first update from an older build, use `--reboot` in your maintenance window because the older MicroOS update command can supersede a separately staged snapshot. Subsequent Home Stack OS updates build on the staged snapshot. [MicroOS transactional updates](https://kubic.opensuse.org/documentation/man-pages/transactional-update.8.html)

## Roll back a runtime release

If you have already booted the release and need to revert it, use `snapper list` on the Pi to find the previous working root snapshot. Run `transactional-update rollback NUMBER` with that snapshot number, then reboot. This rolls back the host snapshot, including any MicroOS package changes staged with the release. Persistent application data follows each application's own recovery process. [MicroOS rollback](https://kubic.opensuse.org/documentation/man-pages/transactional-update.8.html)
