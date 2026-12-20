# Raspberry Pi PXE Fleet

A containerized controller for Raspberry Pi network boot: 32-bit Pi 1/2 and
64-bit Pi 3/4/5. An optional [SD retry loader](boot-media/README.md) supports
Pi 1, 2, 3B, 3B+ and 4 when the server may start later than the clients. Its firmware
and loader update through A/B slots only when their contents change. The controller serves
versioned Raspberry Pi OS Lite roots over NFSv4 and boot files over TFTP, and runs
applications from signed APT repositories, OCI images using Podman, or both.

Each client chooses its storage mode **when first registered**:

- `os_storage: nfs` (default): a writable NFS OS root, separate persistent NFS
  appdata, and Podman images on an ext4 file backed by NFS. Changes survive reboot.
- `os_storage: ram`: the complete OS is copied into RAM during boot, then NFS is
  unmounted. Appdata and Podman storage use separate RAM filesystems. Once apps
  have started, an NFS/controller outage does not stop them. All runtime data and
  updates disappear on reboot; every boot needs the server again.

Pi 2 clients also support [Alpine RAM images](pxe_fleet/DOCS.md#alpine-ram-images-for-pi-2).
They keep a compressed root in RAM and fetch it over HTTPS during boot. A Fleet
controller serving only Alpine generations needs no NFS service.

Later edits to `os_storage` are ignored and logged. Existing clients remain in
NFS mode. There is no storage migration or RAM-to-NFS writeback. RAM mode needs
space for the complete prepared OS, containers, application data and processes;
use NFS mode on boards without sufficient memory.

The controller installs OS updates and initial APT applications on its own local disk,
using QEMU when necessary. It publishes a new generation and reboots the Pi after
the build succeeds; it never runs host-side APT against a root used by a client.
Neither mode needs local client storage. See the [storage settings](pxe_fleet/DOCS.md#client-storage-mode)
for RAM limits and update behavior.

```mermaid
flowchart LR
    Upstream[Upstream image checksum] --> Cache[Prepared OS cache on host SSD]
    Apt[OS APT repositories] --> Cache
    Cache --> Build[Private host-side build with QEMU as needed]
    Build --> Boot[Matching immutable TFTP payload]
    Build --> Root[Per-client OS generation]
    Boot --> Pi[Pi boot]
    Root --> Pi
    Pi --> NFS[NFS mode: persistent root, data and Podman]
    Pi --> RAM[RAM mode: copy OS, disconnect NFS, volatile data and Podman]
```

Every day by default, the controller checks the official Lite image checksum and APT
repositories for each configured architecture. A fresh image download/extraction
and base build happens only on first use or a changed upstream SHA256. The verified
hash and updated base are retained. With an unchanged hash, APT checks the prepared
base; only package or builder changes cause a private update and boot-file rebuild.
An unchanged result creates no generation and requests no reboot.

This uses checksum gating rather than guessing major versions from image filenames.
A same-release image refresh with a new hash can therefore trigger a clean build;
new major Raspberry Pi OS releases also do. APT applications and mutable container
tags update hourly on clients, using their selected storage mode.

## Client dashboard

Use the dashboard to follow OS builds and client updates, inspect boot roots,
run an update check, and add, edit or remove clients while Fleet is running. See the [dashboard setup](pxe_fleet/DOCS.md#client-dashboard).

## Release publishing

Each push to `main` queues the [ARM64 publish workflow](.github/workflows/publish.yaml).
It increments the patch version (for example, `v0.6.1` after `v0.6.0`) and builds
and tests the controller. After validation, it tags the pushed commit, publishes
the versioned image to `ghcr.io/clammet/pxe-fleet`, and creates a GitHub Release.
The `:latest` image follows the newest released commit on `main`.

Check the workflow under **Actions** and the published version under **Releases**.
To allow anonymous pulls of a new GHCR package, make it public in the package
settings. [GitHub Container registry documentation](https://docs.github.com/en/packages/working-with-a-github-packages-registry/working-with-the-container-registry)

For manual testing from an untagged commit, use the local Podman build below.
Build per-device SD cards with the [local boot media scripts](boot-media/README.md)
and flash them with Raspberry Pi Imager.

## Deploy on Home Stack (MicroOS)

Run the controller as a rootful Podman Quadlet alongside the apps managed by
Home Stack. The [Quadlet](deploy/pxe-fleet.container) starts at boot after the
network comes online, restarts on failure, loads the host's loop and NFS server
modules, and gives the controller persistent space under `/var/lib/pxe-fleet`.
Host networking preserves the client IPs used for export and control access.
The privileged container handles NFS, loop mounts and chroot builds. It registers
QEMU binfmt interpreters only for clients that need cross-architecture builds.
Use an ARM64 or x86-64 Linux host with kernel NFS server support. [Podman Quadlet documentation](https://docs.podman.io/en/stable/markdown/podman-systemd.unit.5.html)

On the MicroOS host, from the PXE Fleet checkout, build the image and install the
unit and a private copy of the example configuration. Enter your real client
IPs, serials, and DNS. Omit `server_ip` to use the host address selected by the
routes to the clients, or set it to the host's reserved LAN IPv4 address.

```sh
sudo podman build -t localhost/pxe-fleet:local pxe_fleet
sudo install -Dm644 deploy/pxe-fleet.container /etc/containers/systemd/pxe-fleet.container
sudo install -Dm600 examples/fleet.yaml /etc/pxe-fleet/fleet.yaml
sudoedit /etc/pxe-fleet/fleet.yaml
sudo cat /etc/pxe-fleet/fleet.yaml | sudo podman run --rm -i --pull=never \
  localhost/pxe-fleet:local python3 -m fleet.server --config /dev/stdin --validate
```

Allow TFTP (UDP 69 and its negotiated transfers), NFSv4.1 (TCP 2049), and the
configured control port (TCP 8099 by default) on the clients' LAN. If firewalld
is active, select the zone for that LAN from `firewall-cmd --get-active-zones`.
For example, for a zone named `home` and the default control port:

```sh
sudo firewall-cmd --permanent --zone=home --add-service=tftp --add-port=2049/tcp --add-port=8099/tcp
sudo firewall-cmd --reload
```

Load and start the service:

```sh
sudo systemctl daemon-reload
sudo systemctl start pxe-fleet.service
sudo podman logs -f pxe-fleet
```

Reserve each Pi's IP in your router or DHCP server. For native Ethernet boot,
configure your DHCP/ProxyDHCP service to direct the Pis to this TFTP server and
enable network boot in their bootloaders. An optional [SD retry card](boot-media/README.md)
uses the server IP embedded on the card and only needs the DHCP reservation.
Wait for a `Boot target` in the controller log before booting the first Pi.

Keep the prepared bases and generations on the same Btrfs SSD filesystem so
staging can share unchanged file extents. Allow about 20 GB of build/cache
headroom per architecture, plus client storage and room for other Home Stack
apps. Set Home Stack's `image_size_mib` accordingly before building the appliance.
Keep the same state mount across controller upgrades to preserve the files that
NFS exports. Back up fleet configuration and the durable state under `/var`
separately from MicroOS system snapshots. [MicroOS architecture](https://get.opensuse.org/microos/)

Rebuild or load a new controller image and run `sudo systemctl restart pxe-fleet.service`
in a maintenance window. Client OS and application update schedules continue to
run independently of controller image updates. Fleet loads changes to client settings in
`fleet.yaml` automatically.

See the [operations guide](pxe_fleet/DOCS.md) for configuration, persistence,
updates and rollback. See [the developer guide](CONTRIBUTING.md) for tests and
real-image and NFS/TFTP integration checks. Commission physical Pi boot and
MicroOS host restarts on the target hardware before relying on the deployment.
