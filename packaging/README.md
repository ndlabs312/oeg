# OpenEdge Gate packaging and image status

Last verified: 2026-12-14 on GNS3 2.2.61 and QEMU/KVM.

## What is verified

| Check | How | Result |
|---|---|---|
| Package builds without dpkg-deb/ar | `bash packaging/build-deb.sh --print-plan` | plan printed, no root, no network |
| Package payload and control fields | `python3 -m unittest tests.test_packaging` (9 tests) | root mode 0755, Version/Maintainer/Description present, `oeg-netd` 0755, units in `/usr/lib/systemd/system`, no vendor strings |
| postinst idempotency | offline Debian-slim container, run twice | `/var/lib/oeg` stays `oeg:oeg 0700`; token created once (64 hex chars), unchanged on re-run |
| configd commit + netd apply as unprivileged user | `unshare -Urn` → `python3 -m oeg.selftest --run` | revision 1 committed, `ip addr`/`ip route` show both addresses and the static route, second apply is a no-op |
| Management API round trip | isolated namespace, `Server` on port 0 | 401 without/with wrong token, 200 health, candidate→commit→rollback→journal, commit without candidate → 400 |
| Image recipe plan | `bash image/smoke.sh` (30 checks) | pinned/unpinned headers, units enabled, FRR and charon-systemd listed, no vendor-name string in overlay |
| nft syntax of rendered firewall | `unshare -Urn ... bash scripts/ci.sh` | `nft -c -f hub.nft` accepted |
| Workshop lab image | GNS3 2.2.61 and a separate two-link QEMU/KVM test | Serial login, first-boot revision, both static addresses, default route, authenticated API health, and IPv4 forwarding |

## Build the lab image

On a Debian Bookworm build host with working loop devices, install
`debootstrap qemu-utils fdisk e2fsprogs util-linux openssh-client`. From the
`oeg` directory, build into a fresh output directory as root:

```bash
bash image/build-image.sh --lab-access --build /var/tmp/oeg-lab
```

The image uses BIOS/MBR and an unpinned Debian archive by default. For a dated
package archive, pass `--snapshot YYYYMMDDTHHMMSSZ`. Build timestamps and
filesystem metadata still vary.

The lab image reads `image/overlay/etc/oeg/seed.json` at build time and includes
it as `/etc/oeg/seed.json`. The seed commits once, before the static network
service applies the interface addresses and routes. To build for another
topology, supply the matching seed in your build checkout and use a new output
directory. Separate lab builds generate fresh console passwords and SSH keys.
Copies of the same image start with the same build-time login credentials.

## Accounts and credentials

* `oeg` is a system user with no password and no login shell. Services run as
  `oeg`; the only writable path is `/var/lib/oeg`.
* `/etc/oeg/api.token` is generated once by postinst: random 32 bytes (64 hex),
  `oeg:oeg 0600`. The image generates a token on first service start; there are no default credentials.
* SSH uses key authentication. Root SSH is disabled in the default image and
  enabled for the provisioned key in a lab-access image.

## Management API token

The package creates an `oeg:oeg` mode `0600` token during installation. The
image generates one on first service start so clones do not share a token.
The service reads the token as the unprivileged `oeg` user.

## GNS3 setup

Create a QEMU VM with these settings:

| Setting | Value |
| --- | --- |
| Disk | `oeg.qcow2`, virtio |
| Emulator | `qemu-system-x86_64`, BIOS |
| RAM and vCPUs | 1024 MiB, 2 vCPUs |
| Console | Telnet serial console, 115200 baud |
| Network | 2 adapters, `virtio-net-pci` |

| GNS3 adapter | Guest device | Workshop seed |
| --- | --- | --- |
| Adapter 0 | `eth0` | LAN, `192.168.10.1/24` |
| Adapter 1 | `eth1` | WAN, `203.0.113.2/24`, default gateway `203.0.113.1` |

Boot the VM and open its console. Sign in as `root` with the password from the
image's `CREDENTIALS.txt`. For SSH, use the corresponding `oeg_lab_key`
private key or the key supplied to the builder. Keep the credentials and
private key local.

In the guest, check `systemctl is-active oeg-configd oeg-firstboot oeg-netd`,
`ip -br address`, and `ip route`. The management API listens on the guest
loopback at port 8080 and creates a token on first start.

The API also serves the web dashboard. Open it through a local SSH forward and
sign in with the token from the guest's `/etc/oeg/api.token`. Overview shows
interfaces and routes from the active revision. Configuration provides guided
forms, JSON import, staging, commit, and rollback. Commit and rollback wait for
the root-owned local runtime worker to apply the selected revision and report
success. Requested features whose runtime packages are missing fail the apply.
The worker renders from the committed revision in a private temporary directory;
it does not trust rendered files in the oeg-writable state directory.
VPN certificate and node-key source files must be placed out of band under
`/etc/oeg-certs`; the privileged worker rejects paths outside that root-owned
directory.
The browser can apply changes after an initial runtime revision exists. The disk
image seed provides that baseline; the live ISO's console setup creates it. A
fresh package installation with no seed still needs this initial bootstrap
outside the browser.

The image applies static interfaces and routes. On a committed configuration,
`oeg-deploy.service` loads the nftables firewall and, when declared, FRR and
strongSwan configuration. DHCP client startup and live tunnel failover are
still separate platform work.

Runtime apply recovery currently attempts to reapply the previous revision when
a service step fails. This is best effort: stale interface addresses/routes are
not yet removed, and management-affecting changes do not have a timed
confirmation window. Do not interpret a successful apply as completion of the
firmware release or as proof of browser-disconnect recovery.

## Live and install ISO

One ISO does both. Its GRUB menu offers:

| Entry | Effect |
|---|---|
| Try OpenEdge Gate (live) | default after 10 seconds; temporary settings, no disk writes |
| Install OpenEdge Gate to disk | starts a wizard; nothing is written before typed confirmation |
| Try OpenEdge Gate (live, copy to RAM) | live, with the medium copied to memory |

Build it into a fresh output directory in a Debian Bookworm container with
mount permission:

```bash
TMPDIR=/var/tmp bash image/build-iso.sh --build /var/tmp/oeg-iso
(cd /var/tmp/oeg-iso && sha256sum -c SHA256SUMS)
```

### Installing

Scope: virtual machines with a plain SATA, virtio, SCSI or NVMe disk, BIOS or
UEFI with Secure Boot off. Works offline.

1. Choose Install, then press Enter on the console you want to use.
2. The installer checks the payload SHA-256 and lists only eligible disks. The
   install media, removable, read-only, mounted, swap, LVM/RAID/encrypted and
   undersized disks are not offered.
3. Pick a disk and type `ERASE <serial>` (the device name if it has no serial).
4. Shut down, remove the ISO and boot from the disk. The first boot asks once
   for an administrator and the LAN/WAN settings; they persist across reboots.

Layout: GPT, 1 MiB BIOS boot partition, 512 MiB FAT32 ESP, ext4 root. UEFI
installs use the fallback path `EFI/BOOT/BOOTX64.EFI` and leave firmware
variables alone.

If the installation fails or is interrupted, the selected disk may not boot.
Start the installer again and reinstall it. If first-boot setup is interrupted,
reboot: the console asks for whatever is still missing and never replaces a
committed configuration.

The digest on the medium detects damage, not tampering; verify the ISO against
`SHA256SUMS` (and a signature) before use.

Automated check (QEMU/KVM, sparse disks only):

```bash
python3 scripts/iso_boot_test.py /var/tmp/oeg-iso/oeg-live.iso
python3 scripts/iso_install_test.py /var/tmp/oeg-iso/oeg-live.iso --log /tmp/install.log
python3 scripts/iso_install_test.py /var/tmp/oeg-iso/oeg-live.iso --log /tmp/install-uefi.log --firmware uefi
```

### Writing to USB

Write `oeg-live.iso` to the test USB device only after confirming its device
name; writing the image overwrites that device:

```bash
sudo dd if=/var/tmp/oeg-iso/oeg-live.iso of=/dev/sdX bs=4M status=progress conv=fsync
sync
```

Boot the USB in BIOS or UEFI mode, create the first administrator, then choose
the LAN and WAN interfaces at the guided setup prompt. The default test values
are LAN `192.168.10.1/24`, WAN `203.0.113.2/24`, and gateway `203.0.113.1`.
The setup commits a seed, applies addresses/routes, enables IPv4 forwarding,
installs a default-drop nftables policy with LAN-to-WAN web/DNS/ICMP rules,
and masquerades LAN traffic on the WAN. It then starts the normal
`oeg-firstboot`, `oeg-netd`, and `oeg-deploy` units. The live session does not
mount or modify an attached target disk, but its configuration is held in the
live overlay and is lost on reboot. Use the Install entry to keep it.

The older live-only artifact in this checkout is `image/live/oeg-live.iso`; it passed
BIOS and UEFI raw-USB boots, BIOS optical boot, UEFI optical copy-to-RAM, and
the disk-write control boot under QEMU with a decoy disk containing a
misleading live pathname. Its SHA-256 is
`a4ec78bec299c97b9a60cbe20d8e5fba58205fb2a622af7fa59d600902dab011`.
The guided policy also passed a rootless network-namespace packet check:
TCP/80 forwarded and was masqueraded, while an undeclared TCP/22 flow was
blocked.

## Image signing

`oeg-sign.sh ARTIFACT KEY` writes `ARTIFACT.sha256` and a GPG detached
signature. Verify with `gpg --verify ARTIFACT.sha256.asc ARTIFACT.sha256` and
`sha256sum -c ARTIFACT.sha256` from the artifact directory. Signing is not
build provenance.
