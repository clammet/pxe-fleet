# MicroOS PXE Fleet

Install openSUSE MicroOS Container Host over the network on `aarch64` and
`x86_64` UEFI clients. Home Stack runs the HTTP boot service as a Podman
container. iPXE selects the client profile by Ethernet MAC address, KIWI
installs MicroOS to a client-local disk, and Combustion applies that client's SSH
keys, Podman Quadlets, and optional RPM packages and repositories on first boot.

Clients need a disk that their firmware and MicroOS can boot. After installation,
they boot from that disk and use its Btrfs snapshots for OS updates and rollback.
Choose network boot explicitly to install. Stock Raspberry Pi EEPROM network
boot uses a different process. A Pi would need a separately qualified UEFI, iPXE,
and local MicroOS boot path for its exact hardware. [openSUSE Pi 5 announcement](https://news.opensuse.org/2025/11/04/raspberrypi5-opensuse/)

## Prepare a boot bundle

1. Download the openSUSE **ContainerHost-SelfInstall** `.install.tar` for each
   client architecture, with its `.sha256` and `.sha256.asc`. Verify the checksum
   signature using a trusted openSUSE signing key and use the verified archive
   SHA-256 in the fleet configuration. Place the archives in `downloads/`.
   [ARM64 downloads](https://download.opensuse.org/ports/aarch64/tumbleweed/appliances/)
   [x86-64 downloads](https://download.opensuse.org/tumbleweed/appliances/)
2. Copy `examples/fleet.json` to `examples/fleet.local.json` and edit it. Set
   `base_url` to the Home Stack address and a unique `/fleet/<release>` path.
   Enter the boot NIC MAC, hostname and architecture for each client, and the SSH
   public keys that should have root access. File paths are relative to the JSON.
3. List the desired `.container`, `.volume` and `.network` Quadlets per client.
   Use fully qualified registry references and `[Install] WantedBy=multi-user.target`
   on services that should run at boot. `AutoUpdate=registry` opts a container into
   updates. Use a named volume or a persistent bind mount for application data.
   Keep credentials out of the boot bundle and provision them on the client.
   [Quadlet reference](https://docs.podman.io/en/latest/markdown/podman-systemd.unit.5.html)
4. For clients that need host packages, set `rpm.packages` and optionally select
   custom repositories as described in [RPM packages](#rpm-packages).

Run from the checkout with Python 3.9 or newer. The output directory name must
match the last segment of `base_url` when using the Home Stack publishing script.

```sh
python3 -m pxe_fleet --config examples/fleet.local.json --output dist/microos-20261202
```

## Deploy on Home Stack

1. Append the object in [examples/home-stack-app.json](examples/home-stack-app.json)
   to `apps` in your `home-stack` build configuration. Deploy it through Home Stack
   and confirm `home-stack-pxe-fleet` is running. Its normal controller manages
   NGINX and opens TCP 8088. The container can run on ARM64 while serving either
   client architecture.
2. Transfer the prepared directory and publishing script to the MicroOS host,
   preserving the kernel symlink. Run the script there as root. It locates the
   container's active data mount and places the bundle there while holding the
   Home Stack maintenance lock. Fetch `boot.ipxe` from the provisioning network.

   ```sh
   sudo bash scripts/publish-home-stack.sh dist/microos-20261202
   curl -f http://192.0.2.10:8088/fleet/microos-20261202/boot.ipxe
   ```

3. In your existing DHCP/PXE service, give UEFI clients the architecture-matched
   iPXE `snponly.efi` as their first boot file. Serve that binary over the existing
   TFTP service, or use firmware HTTP Boot if available. When DHCP sees the `iPXE`
   user class, return the full `boot.ipxe` HTTP URL instead, so iPXE chains to the
   bundle. This flow assumes UEFI trusts the selected iPXE and kernel chain. Use an
   isolated or trusted provisioning network because clients execute the served
   boot files and scripts. [iPXE chainloading and DHCP configuration](https://ipxe.org/howto/chainloading)
4. Put local disk first in the client boot order and select network boot for the
   install. The menu defaults to **Continue firmware boot**. Choose **Install
   MicroOS** and confirm the destination in KIWI. Installation erases that disk.
   KIWI hands off to the installed system with the per-client Combustion URL.
   After first boot, sign in with the configured SSH key and verify the containers.
   Select the installed disk for the next boot. Rescan boot devices in firmware
   if its boot menu was populated before the disk was installed.
   [KIWI network deployment](https://osinside.github.io/kiwi/building_images/build_expandable_disk.html#network-deployment)

Publish new installer snapshots or provisioning changes under a new release
directory, then update the DHCP boot URL. Each bundle is immutable once published.
Existing clients get OS and registry updates directly. Apply Quadlet changes to
installed clients through their normal administration workflow.

## Updates and rollback

| Component | Mechanism |
| --- | --- |
| Client OS | MicroOS `transactional-update.timer`, `rebootmgr` and Btrfs snapshots. MicroOS's health checks cover supported OS boot failures. Select a known-good snapshot at the bootloader or run `transactional-update rollback` on a running client. |
| Client containers | systemd Quadlets and `podman-auto-update.timer`. Podman can restore the previous image when the updated unit fails to start. With a container health check and `Notify=healthy`, startup readiness includes that check. |
| Boot server image | The Home Stack app controller manages the stock NGINX image as a generic container. |

Container image rollback leaves application volumes at their current contents.
Back up data separately before updates that can migrate it. [MicroOS transactional updates](https://microos.opensuse.org/blog/2018-04-20-transactionalupdates2/)
[Podman auto-update and rollback](https://docs.podman.io/en/stable/markdown/podman-auto-update.1.html)

The project-specific code prepares verified KIWI files, generates MAC-specific
iPXE and Combustion files, and publishes them to the Home Stack data mount.
That is the glue between the fleet inventory, upstream installer, and the host's
container. The boot service itself serves static files.

## RPM packages

List package names under each client's `rpm.packages`. For packages from the
standard MicroOS repositories, that is the only setting you need. You can use RPM
packages and Quadlets on the same client.

For a custom repository, define it once in the fleet's `rpm_repositories` object
and list its name under `rpm.repositories` for each client that should use it.
For example, merge these settings into a fleet configuration.

```json
{
  "rpm_repositories": {
    "tools": {
      "url": "https://packages.example.net/microos/",
      "key_file": "keys/fleet-tools.asc"
    }
  },
  "clients": [
    {
      "mac": "52:54:00:12:34:56",
      "hostname": "microos-worker",
      "arch": "aarch64",
      "rpm": {
        "packages": ["jq", "fleet-tools"],
        "repositories": ["tools"]
      }
    }
  ]
}
```

Use an HTTPS RPM-MD base URL for the directory that contains `repodata/`. The
repository must publish signed metadata and signed RPMs for the client's
architecture. Verify the signing key fingerprint with the publisher, then save
the ASCII-armored public key at `key_file`, relative to the fleet JSON. The
public key is bundled into the first-boot script and imported into the client's
RPM trust store. [SUSE RPM packaging and metadata](https://documentation.suse.com/sbp/systems-management/html/SBP-RPM-Packaging/index.html)

On first boot, Combustion imports the configured keys, refreshes the selected
repositories, and installs the packages in the MicroOS transaction. Zypper
resolves package names and dependencies using the client's enabled repositories.
An invalid signature, failed custom repository refresh, or failed package install
stops provisioning. The custom repositories stay enabled for future OS updates.
[Combustion](https://github.com/openSUSE/combustion) [Zypper reference](https://manpages.opensuse.org/Tumbleweed/zypper/zypper.8.en.html)

Publishing a revised bundle changes future installs. On an existing client,
manage its repositories directly and install packages with
`transactional-update pkg install`. Package configuration and service enablement
follow the RPM's defaults and the client's systemd configuration.
