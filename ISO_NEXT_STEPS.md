# OpenEdge Gate ISO: next steps

## Goal

Produce an OpenEdge Gate ISO that can boot from a USB drive on bare metal or
from virtual media in a virtual machine, then operate as the intended firewall
and gateway in a test environment.

## Current status

The current artifact is a tested live USB/optical ISO:

- Artifact: `image/live/oeg-live.iso`
- SHA-256: `a4ec78bec299c97b9a60cbe20d8e5fba58205fb2a622af7fa59d600902dab011`
- BIOS raw-USB boot: verified in QEMU
- UEFI raw-USB boot: verified in QEMU
- BIOS and UEFI optical boot: verified in QEMU
- UEFI copy-to-RAM boot: verified in QEMU
- Decoy storage attached during boot: verified that the correct live medium is selected
- Normal live run: verified not to modify the attached target disk
- Guided setup: selects LAN/WAN interfaces and creates the live gateway configuration
- Firewall behavior: default-drop input/forward policy, permitted LAN-to-WAN web/DNS/ICMP, and IPv4 masquerading verified
- Regression suite: 163 tests, CI, smoke checks, ISO checksum checks, and a packet-level namespace test pass

The current image is live-only. Its configuration is lost when the machine is
rebooted, and it does not install OpenEdge Gate persistently to an internal
disk.

## Required next steps

### 1. Validate on bare-metal test hardware

- [ ] Select a disposable test computer and a disposable USB drive.
- [ ] Record the hardware model, CPU mode, RAM, NIC count, NIC MAC addresses,
  boot mode, and firmware version.
- [ ] Verify that the firmware can boot the USB in BIOS/legacy mode and UEFI
  mode, as applicable.
- [ ] Write the ISO to the USB and verify the SHA-256 before booting.
- [ ] Boot with two physical NICs attached, identify the LAN and WAN interfaces,
  and complete the guided setup.
- [ ] Confirm from a LAN client that permitted web/DNS/ICMP traffic passes and
  that undeclared inbound and forwarded traffic is blocked.
- [ ] Confirm WAN masquerading using a controlled upstream test host.
- [ ] Reboot and record the expected live-only behavior: configuration must be
  recreated unless persistence or installation has been added.
- [ ] Test shutdown and removal of the USB without leaving the target disk
  modified.

### 2. Validate in the supported VM environments

- [ ] Test BIOS and UEFI virtual machines with the ISO attached as virtual USB
  mass storage, not only as a virtual CD-ROM.
- [ ] Test a two-NIC VM topology: LAN, WAN, and an optional isolated management
  path.
- [ ] Confirm the VM has no writable disk attached during the live-only test,
  or verify its disposable disk hash before and after boot.
- [ ] Verify the same firewall traffic cases used on bare metal.
- [ ] Document the supported VM settings, NIC model, console method, and
  minimum RAM/vCPU requirements.

### 3. Decide whether persistence is required

The current ISO meets the live firewall test goal, but it is not a persistent
appliance. Choose one of these release targets:

- [ ] **Live test appliance:** keep the current behavior and document that the
  operator repeats setup after every reboot.
- [ ] **Persistent appliance:** add an installer or an explicit guided disk
  installation flow that partitions only a confirmed target disk, installs the
  system, persists the configuration, and supports reboot/recovery testing.

If persistence is required, the installer must include:

- [ ] Explicit target-disk selection and confirmation.
- [ ] BIOS and UEFI installation paths.
- [ ] Filesystem, bootloader, and initramfs setup.
- [ ] First-boot credential and API-token generation.
- [ ] Preservation of the committed OEG configuration across reboot.
- [ ] Recovery or rollback behavior when configuration deployment fails.
- [ ] Tests proving that an unselected disk is never modified.

### 4. Complete firewall and gateway release validation

- [ ] Test management access from the LAN and verify WAN-side management is
  blocked unless explicitly configured.
- [ ] Test established/related return traffic and confirm connection tracking.
- [ ] Test IPv4 NAT with more than one LAN client.
- [ ] Test the configured service allowlist and confirm that an unlisted port
  remains blocked.
- [ ] Test IPv6 behavior separately; the current guided setup is IPv4-focused.
- [ ] Confirm logging, counters, and useful operator diagnostics for accepted
  and dropped traffic.
- [ ] Confirm the firewall rules are restored correctly after service restart
  and after reboot for the chosen live or persistent release model.

### 5. Validate the additional networking features

The code renders and tests static routing, FRR/BGP, and strongSwan/IPsec
configuration, but those features still need live multi-node testing:

- [ ] Start two OEG gateways with separate configurations and verify BGP
  neighbor establishment and route exchange.
- [ ] Establish an IPsec tunnel and verify end-to-end traffic through it.
- [ ] Test the dual-hub scenario by taking each hub down and restoring it.
- [ ] Measure convergence and document an acceptable recovery target.
- [ ] Decide whether WAN DHCP is supported for this release. If it is, test
  lease acquisition, renewal, default-route installation, and link recovery.

### 6. Prepare a release candidate

- [ ] Build from a recorded source revision and, preferably, a dated Debian
  package snapshot.
- [ ] Publish the ISO, `MANIFEST`, and `SHA256SUMS` together.
- [ ] Add a detached signature and document signature verification.
- [ ] Confirm the ISO contains no private keys, passwords, API tokens, or lab
  VPN secrets.
- [ ] Write a short operator guide covering USB creation, BIOS/UEFI boot,
  interface selection, firewall defaults, and recovery steps.
- [ ] Rebuild from a clean environment and repeat the BIOS USB, UEFI USB, and
  VM checks against the release candidate hash.

## Recommended order

1. Run the bare-metal test with disposable hardware.
2. Run the two-NIC VM tests and document the supported VM configuration.
3. Decide whether a live-only test appliance is sufficient or whether a
   persistent installer is required.
4. Complete packet, firewall restart, and multi-node routing/VPN validation.
5. Build, sign, and publish a release candidate with the operator guide.

## Release decision

The current ISO is suitable for controlled live firewall testing from USB or
virtual media. It should not yet be called a persistent bare-metal firewall
appliance until the persistence decision and the corresponding reboot/recovery
tests are complete.
