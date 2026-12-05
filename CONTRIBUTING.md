# Development

Use Linux with Python 3.11 or newer. Run the tests and configuration validation:

```sh
python3 -m pip install PyYAML
PYTHONPATH=pxe_fleet python3 -m unittest discover -s tests -v
PYTHONPATH=pxe_fleet python3 -m fleet.server --config examples/fleet.yaml --validate
shellcheck pxe_fleet/assets/fleet-hook pxe_fleet/assets/fleet-nfsmount pxe_fleet/assets/fleet-nfs pxe_fleet/assets/fleet-ram-root boot-media/*.sh boot-media/scripts/*.sh pxe_fleet/bootloader/build-tools.sh
docker build -t pxe-fleet:test pxe_fleet
```

The integration checks use real Linux mounts. Run them in disposable containers,
with isolated networking. Do not add host networking to these test commands.
The image check downloads the official ARM64 Lite image and runs APT; allow
approximately 20 GB of disk space per architecture and several minutes. On an x86-64 test host,
it registers a QEMU binfmt interpreter so ARM64 package scripts can execute.

```sh
docker run --rm --privileged \
  --mount type=volume,src=pxe-fleet-validation,dst=/data \
  --mount "type=bind,src=$(pwd),dst=/workspace,readonly" \
  pxe-fleet:test python3 /workspace/scripts/integration_build.py

# The network test additionally runs native Podman containers from a minimal
# local image. These dependencies are for the disposable test image only.
docker build -t pxe-fleet:network-test -f - . <<'EOF'
FROM pxe-fleet:test
RUN apt-get update && apt-get install -y --no-install-recommends podman busybox-static
EOF

docker run --rm --privileged \
  --mount type=volume,src=pxe-fleet-network-test,dst=/data \
  --mount "type=bind,src=$(pwd),dst=/workspace,readonly" \
  pxe-fleet:network-test python3 /workspace/scripts/integration_network.py

docker run --rm --privileged \
  --mount type=volume,src=pxe-fleet-validation,dst=/data \
  --mount "type=bind,src=$(pwd),dst=/workspace,readonly" \
  pxe-fleet:test python3 /workspace/scripts/integration_units.py
```

The network check requires the Linux host's NFS server and OverlayFS support.
It verifies OS writes survive NFS remounts, separate appdata, late-server mount
retries, TFTP, and actual Podman images/writable layers on an ext4 file opened
through NFS. It unmounts/remounts the container filesystem and runs a saved image
again. It also copies a real NFS root to RAM using the initramfs helper, rejects
an undersized RAM filesystem, checks link/permission preservation, disconnects
all NFS mounts and stops the NFS server. It then executes code from the RAM root
and a Podman container with a RAM appdata volume. The image check verifies extraction, host-side package updates, boot-file
construction and staging, then checks that a second unchanged APT/image check
reuses the prepared base without extraction or boot-file regeneration. The units check uses the
real Podman generator and installs an APT application in an unpublished root.
These checks do not substitute
for booting physical Pi 3, 4 and 5 boards against the MicroOS deployment.

Remove the disposable test volumes when finished:

```sh
docker volume rm pxe-fleet-validation pxe-fleet-network-test
```

Before a release, test each board, loss of the controller during staging, an
unreachable application repository, reboot during an update, NFS server restart
with an open data file, failed service health, and a changed upstream major OS
release. Verify application data and stable UIDs survive each case. Do not claim
hardware compatibility from unit tests alone.

## SD boot media and 32-bit OS checks

Install `dosfstools`, `mtools` and `u-boot-tools` to include the real FAT image
round-trip and SD update fault checks in the portable suite. Push/PR CI installs
these tools plus `e2fsprogs` for container disk identity/preservation checks;
checks whose required tools are absent are explicitly skipped.

Run `./boot-media/build.sh all` to cross-compile all five loaders. See
[boot-media/README.md](boot-media/README.md) for preparing per-device images.
The manual **Build SD boot media** workflow also builds every variant and uploads
per-model SD image artifacts, with no registry/release publication.

For the new ARMv6/v7 path, run `scripts/integration_build.py --arch armhf` using
the privileged image-check command above and a **different disposable volume**
(e.g. `pxe-fleet-validation-armhf`). It builds the official 32-bit Lite image,
checks both v6/v7 initramfs files and stages a Pi 2 SD/native payload. Remove that
volume when finished. The ARM64 check covers v8/2712 and a Pi 4 SD payload.

Hardware acceptance must cover Pi 1B/B+, Pi 2, Pi 3B/3B+ and Pi 4: power the Pi
up first, start the controller several minutes later, and verify unattended boot. Repeat with
DHCP unavailable, an interrupted TFTP download, NFS starting after TFTP, and an
OS rollback. Check SD contents/checksums before and after repeated boots and
updates. Verify native Ethernet boot separately on capable boards.

The SD update tests use regular temporary files, never block devices. They build
real three-partition FAT images, interrupt inactive-slot writes, check recovery
and active partitions are unchanged, simulate trial failure/commit interruption,
verify signed download handling, and check unchanged firmware causes zero SD
writes. Physical `tryboot`, cold-start, early firmware hang and electrical
power-loss checks remain required on each supported board.
