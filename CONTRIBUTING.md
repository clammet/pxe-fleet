# Development

Run the portable checks from the repository root.

```sh
python3 -m unittest discover -s tests -v
bash -n scripts/publish-home-stack.sh
shellcheck scripts/publish-home-stack.sh
```

For an installer check, prepare a release from a pinned upstream
ContainerHost-SelfInstall archive. A disposable UEFI VM with a blank virtual disk
can exercise the same iPXE and KIWI path before testing on physical hardware.

1. Deploy the example Home Stack app, publish the release and fetch `boot.ipxe`
   and its kernel alias through HTTP. Check that the serving container can read
   the bundle with SELinux enforcing.
2. Boot the VM over Ethernet. Check that an unlisted MAC exits, a listed MAC gets
   the correct profile, and the menu timeout continues firmware boot. Select
   install with the blank virtual disk and check the KIWI confirmation.
3. After KIWI boots the installed system, check the hostname, SSH access and
   example Quadlet (`systemctl status web.service` and port `8080`). Reboot from
   disk while the boot server is unavailable and verify the container starts.
4. Run `systemctl status transactional-update.timer rebootmgr.service
   podman-auto-update.timer` on the client. Exercise an OS transaction and a
   rollback. For a registry image update test, publish a known-good image and an
   image that fails the startup health check under a disposable tag, then verify
   Podman restores the previous image. Application data belongs to its volume.
