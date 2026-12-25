# OpenEdge Gate: one ISO for live use and installation

Status (2026-12-23): implemented and tested in QEMU/KVM. Candidate:
`image/build-install/oeg-live.iso`, SHA-256
`ce685693afffc0e028a7f720584eea0b83c0cb137f6a845eabae863b70c79e37`, built from
`bf2a74c` plus uncommitted changes. No disk changes merely because the operator
boots the ISO or highlights Install.

Verified in QEMU/KVM (SATA disks, e1000 NICs, offline): BIOS and UEFI installs,
wrong confirmation and cancel, no disk, undersized disk, damaged payload,
interrupted install and first boot, API commit and rollback, two reboots, an
unchanged control disk, and live boots (BIOS, UEFI copy-to-RAM, USB).

Not done: the VirtualBox acceptance run below; packet-flow tests with real LAN
and WAN hosts; Secure Boot; the recovery work in `CLAUDE.md` phases 3 and 4
(step 1 below is therefore only partly met). The candidate is not a release.

## What the operator should see

    Try OpenEdge Gate (live)                 ← default after 10 seconds
    Install OpenEdge Gate to disk
    Try OpenEdge Gate (live, copy to RAM)

Live runs from the ISO with temporary settings. Install starts a wizard, not an automatic disk erase. After installation, eject the ISO and boot from disk. The installed system asks for an administrator and LAN/WAN settings once, then keeps them across reboots.

## Implementation order

1. **Prove the disk system first.** Follow `CLAUDE.md` phases 2–5. Use `image/build-image.sh` to validate persistent boot, configuration changes, reboot and recovery on a disposable VM before adding disk writes to the ISO. Its existing BIOS/MBR recipe is a reference, not a UEFI installer. Do not distribute a lab-access disk or its workshop credentials. Keep the known-good live ISO and checksums intact.

2. **Prepare a clean install payload.** In `image/build-iso.sh`, stage the common Debian/OEG system with `image/lib-rootfs.sh`. Before adding the live console overlay, create a separate sanitized `install/rootfs.squashfs` in the ISO tree. Include the kernel, initramfs tools, OEG units, UI and installed first-boot wizard. Exclude live-only hooks, installer services, workshop seed, admin accounts, tokens, SSH host keys and machine identity. Use `image/sanitize-rootfs.sh` on the staging copy only. Never copy the running live overlay onto disk. Record the payload digest, size, expanded space requirement, packages and source revision in the build metadata.

3. **Include offline installation tools.** Update `image/packages-live.txt` and the builder to provide disk discovery, GPT partitioning, ext4/FAT formatting, SquashFS extraction and both GRUB platforms. Check `lsblk`, `blkid`, `sfdisk`, `mkfs.ext4`, `mkfs.fat`, `unsquashfs` and `grub-install` in the actual guest. Include `grub-pc-bin` and `grub-efi-amd64-bin` plus common GRUB tools where the target chroot can use them. Do not assume tools installed in the build container are on the ISO. Test with networking disconnected.

4. **Add the boot choice.** In `image/iso/grub.cfg`, keep the default, timeout, label-based media lookup and existing live options. Add an Install entry using the same kernel and initrd with `$live oeg.install=1`, without `toram`. Under `image/iso/overlay/`, add a dedicated installer target/service activated only by that explicit flag. Give one console exclusive control; suppress normal live setup and network services during installation. Support the VirtualBox display and serial console without two competing wizards. On cancellation offer reboot or shutdown, never automatic retry.

5. **Select the target without writing.** Verify the payload checksum first. Identify the actual mounted source and its backing disk; refuse ambiguous sources. List only writable whole disks, showing model, capacity, serial, path and existing partitions. Exclude the source and its parent, loop devices, optical media, mounted or active disks, swap, devices with holders and undersized disks. For the first version support only plain VM disks. With no eligible disk, explain how to attach a blank VDI and exit. Never preselect the first disk.

6. **Require explicit confirmation.** Show the selected disk identity, partitions that will be lost, proposed layout and an irreversible erase warning. Default to Cancel. Require typing `ERASE` plus the displayed disk identifier. Recheck identity, capacity and use immediately before writing. Abort on any change. Do not allow unattended erase through a boot argument.

7. **Install only to the confirmed disk.** Create a GPT with a small BIOS boot partition, a 512 MiB FAT32 EFI System Partition and an ext4 root using the remaining space. Resolve partition devices through the kernel rather than appending digits to a disk name. Mount root and its ESP under a private target directory. Extract the verified payload preserving ownership, modes, links, capabilities and extended attributes. Write the target's `/etc/fstab` using its new filesystem UUIDs. Never reuse the live fstab.

8. **Make the target independently bootable.** Bind the required virtual filesystems into the target, disable probing other operating systems and rebuild the initramfs. For BIOS install GRUB `i386-pc` to the selected whole disk. For UEFI install `x86_64-efi` to the selected ESP with a fallback boot path, without changing unrelated firmware entries. Preserve `net.ifnames=0 biosdevname=0` and console support; remove `boot=live`, `live-media`, `toram` and installer flags. Generate GRUB configuration and verify a real menu entry, matching kernel/initrd and correct root UUID. See `image/build-image.sh:187–216`. Secure Boot is out of scope.

9. **Provision the installed system once.** Adapt `image/iso/overlay/usr/lib/oeg-live/console-setup` and `network-setup` into shared setup logic with separate installed-mode wording and state. Generate unique identity, host keys and API token on the installed machine. Create the administrator, collect LAN/WAN settings and write the selected seed. Use `oeg-firstboot`, `oeg-netd` and `oeg-deploy` to commit and apply it. Respect the existing revision guards in `image/overlay/etc/systemd/system/oeg-firstboot.service`; never overwrite an existing configuration on retry. Mark setup complete only after successful application. Keep console recovery available if interrupted.

10. **Finish safely.** Verify the target, sync and unmount in reverse order on success or failure. On failure report the failed stage and warn that the selected disk may be incomplete. Do not reboot automatically or erase another disk. On success prompt for shutdown, ISO removal and disk boot.

## Build and test the candidate

From the `oeg` directory, after implementing the changes:

    bash scripts/ci.sh
    unshare -Urn python3 -m oeg.labcheck
    bash image/build-iso.sh --print-plan

In the Debian Bookworm build container with mount permissions, all required build tools and a fresh output directory mounted at `/out`:

    TMPDIR=/var/tmp bash image/build-iso.sh --build /out
    (cd /out && sha256sum -c SHA256SUMS)

Update the builder's plan, help text, `image/smoke.sh` and `packaging/README.md` to describe both modes. Verify the new ISO contains the installer, payload and digest. The above commands on today's unchanged builder still produce a live-only image.

### VirtualBox acceptance test

Use a disposable Debian 12 (64-bit) VM, 2 CPUs, 2 GiB RAM, a new 16 GiB dynamically allocated SATA VDI and the candidate ISO in the optical drive. Add a second disposable disk with known contents as a control. Do not attach a physical disk. Use Intel PRO/1000 adapters: adapter 1 Internal Network `OEG-LAN`, adapter 2 NAT explicitly configured for `10.0.3.0/24`.

- [ ] Let the menu time out. Run live setup, shut down and compare both disks' logical contents against pre-boot hashes. Repeat for copy-to-RAM. Neither disk may change.
- [ ] Test no disk, insufficient space, invalid confirmation, cancellation and corrupted payload. Confirm no writes before authorization.
- [ ] Install offline to the blank VDI. Confirm the control disk is unchanged. Shut down, detach the ISO and boot only from the VDI.
- [ ] Create an administrator. Use LAN `192.168.10.1/24`, WAN `10.0.3.15/24`, gateway `10.0.3.2`. Match interfaces by MAC. Verify the root filesystem is on disk, not an overlay.
- [ ] Commit a policy change. Reboot twice without the ISO. Verify login, interface addresses, default route, applied revision, firewall behavior and absence of the setup wizard. Test rollback.
- [ ] Repeat on a fresh VDI in UEFI mode with Secure Boot off. Check that separate installations have distinct identities and keys without recording secrets.
- [ ] Interrupt installation and first boot separately. Verify recovery instructions work and no unselected disk changes. Record firmware mode, source revision, ISO hash, disk hashes and results before publishing.
