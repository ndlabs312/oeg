# OpenEdge Gate firmware audit and execution plan

Reviewed: 2026-12-23 UTC

## Purpose

This document converts the firmware-status audit from the preceding Astra
session update into an executable plan. It also records what was independently
rechecked against the current working tree.

## Executive decision

OpenEdge Gate is a working development and lab prototype, but it is not a
release-ready persistent firewall appliance.

The next milestone is not another feature tier. It is a reproducible image in
which a browser-originated configuration change is applied to live firewall and
network state, survives reboot where required, and recovers safely from failure.

Development of optional features should remain frozen until Phases 0 through 3
below pass.

## Verified baseline

The following checks were run against the current working tree:

| Check | Result | Evidence or qualification |
|---|---|---|
| Python regression suite | PASS | `python3 -m unittest discover -s tests -q`: 285 tests passed |
| Standard-library dependency check | PASS | `python3 scripts/imports.py`: `NON-STDLIB: none` |
| JavaScript syntax | PASS | `node --check` passed for the current UI JavaScript files during the audit |
| Existing ISO checksum | PASS | `image/live/SHA256SUMS` verifies `oeg-live.iso` and `MANIFEST` |
| Existing ISO SHA-256 | PASS | `a4ec78bec299c97b9a60cbe20d8e5fba58205fb2a622af7fa59d600902dab011` |
| Full offline CI | FAIL | `bash scripts/ci.sh` fails in `image/smoke.sh` at `firstboot runs after configd` |
| Git whitespace check | FAIL | Extra trailing blank lines in `image/packages.txt` and `ui/style.css` |
| Current-source guest validation | NOT RUN | Latest runtime worker, GUI, DHCP/DNS and apply-path changes are newer than the ISO |
| Persistent installation | NOT IMPLEMENTED | Current ISO provides live and copy-to-RAM modes only |

The current live ISO is 325 MiB and was built on December 14. The runtime worker
source and related integration work were updated later. Therefore, the ISO is
valid only as evidence for the older live-image baseline; it does not validate
the current source tree. See `CLAUDE.md`, `FIRMWARE_ROADMAP.md`,
`PACKAGE_READINESS.md`, and `WORK_COORDINATION.md`.

## Review of the preceding audit

The preceding audit's main conclusions are supported by the repository:

1. The unit-test foundation is healthy, but the complete CI gate is red.
2. The checked-in ISO is older than current management-plane and runtime-apply
   source.
3. The current source contains a privileged local apply worker while keeping the
   HTTP API unprivileged, but this path has not been exercised in a booted guest.
4. Recovery still lacks a durable applied-revision record, request-result
   journal, power-loss recovery, complete address/route reconciliation, and
   timed confirmation for management-affecting changes.
5. The live ISO is not a persistent installer.
6. The repository has a large uncommitted development set, so the current HEAD
   alone cannot reproduce the audited working tree.

One qualification is important: the CI failure appears to be a stale smoke-test
expectation, not proof that the new ordering is wrong. The service now declares
`Before=oeg-configd.service`, while `image/smoke.sh` still requires the opposite.
The intended boot graph must be reviewed and then encoded consistently; the test
must not simply be changed to obtain a green result.

## Release scope for the first supported appliance

Include:

- two-NIC x86-64 VM appliance;
- static LAN and static WAN addressing;
- explicit routes;
- default-deny nftables policy;
- ordered firewall policies and IPv4 masquerading;
- LAN DHCP and DNS through dnsmasq;
- browser management from an explicitly selected LAN/management interface;
- configuration revisions, applied-state reporting, rollback and recovery;
- console and SSH recovery access;
- persistent configuration across reboot.

Defer or visibly disable until separately accepted:

- WAN DHCP;
- IPv6 release claims;
- BGP, OSPF and BFD;
- IPsec;
- VRRP/HA;
- SNMP and sFlow;
- link-monitor route actions;
- captive-portal enforcement;
- privileged packet capture;
- configurable NTP/timezone;
- syslog forwarding;
- generic bare-metal support and Secure Boot.

A schema, renderer, form or unit test is not enough to mark a deferred feature
supported. Support requires a built artifact, guest/runtime evidence and an
operator-facing recovery path.

## Execution plan

### Phase 0 — Reconcile and freeze the working tree

Goal: establish a reviewable and reproducible source baseline before building
new firmware.

Tasks:

- [x] Inventory the 29 modified tracked files and 41 untracked paths by feature
      and owner.
- [x] Separate generated artifacts and historical agent work orders from files
      required by the product or its tests.
- [x] Review the runtime worker, ownership-manifest deletion path, GUI forms,
      portal/RADIUS code and packaging changes as distinct diffs.
- [x] Confirm that no private keys, credentials, API tokens or lab secrets are
      present in source, image overlays or examples.
- [x] Resolve the two `git diff --check` failures without unrelated formatting.
- [x] Record the exact source revision plus the reviewed working-tree patch or
      create a clean integration commit when explicitly authorized.
- [ ] Freeze optional feature work until the core acceptance gates pass.

Gate:

- `git diff --check` passes.
- Every product file needed for a build is tracked or intentionally generated.
- A clean checkout plus documented inputs can recreate the same source state.

### Phase 1 — Restore green CI and prove service ordering

Goal: make startup and test expectations agree for a reason that is documented
and executable.

Tasks:

- [x] Draw the required boot order for firstboot, configd, netd, deploy and the
      runtime apply worker.
- [x] Verify there is no systemd ordering cycle and that the API cannot accept an
      apply before firstboot establishes the initial runtime baseline.
- [x] Update the unit files or `image/smoke.sh` to match the reviewed design.
- [x] Add a test that checks the complete ordering contract rather than one
      historical `After=` line.
- [x] Run the full offline pipeline, including package layout and image-plan
      checks.
- [x] Run privileged nftables syntax checks in a disposable namespace or record
      the exact environmental blocker.

Commands:

```text
python3 -m unittest discover -s tests -q
python3 scripts/imports.py
bash scripts/ci.sh
git diff --check
```

Gate:

- All 285 or more tests pass.
- `bash scripts/ci.sh` exits 0.
- No mandatory check is silently skipped; unavoidable skips are recorded.

### Phase 2 — Build source-matched firmware artifacts

Goal: replace the stale-image gap with artifacts built from the reviewed source.

Tasks:

- [ ] Preserve the existing ISO and checksum as a known historical baseline.
- [ ] Build a fresh QCOW2 appliance and hybrid live ISO from the same source
      revision and package snapshot.
- [ ] Confirm the image contains the runtime apply unit, current GUI assets,
      dnsmasq and all first-release runtime dependencies.
- [ ] Confirm deferred feature daemons are either included and disabled by
      default or their UI controls are marked unsupported.
- [ ] Generate `MANIFEST`, `SHA256SUMS`, build metadata and source-revision
      metadata together.
- [ ] Scan the resulting filesystem for credentials, host identity, private keys
      and unintended development files.
- [ ] Rebuild once from a clean environment and compare manifests.

Gate:

- Fresh ISO and QCOW2 artifacts boot under BIOS and UEFI where applicable.
- Their payload hashes match the current source and documented dependencies.
- Artifact checksums and manifests verify successfully.
- The clean rebuild is reproducible at the documented package/version level.

### Phase 3 — Prove GUI-to-runtime behavior in a disposable guest

Goal: demonstrate that saved configuration and enforced configuration are the
same, including failure and removal cases.

Topology:

```text
LAN client  <->  OpenEdge Gate LAN | OpenEdge Gate WAN  <->  controlled WAN host
```

Tasks:

- [ ] Boot a fresh two-NIC guest from the new artifact.
- [ ] Establish the initial configuration without editing JSON manually.
- [ ] Use the browser to add, reorder, edit and remove firewall policies.
- [ ] Verify each change with new packet flows and inspect nftables state and
      counters.
- [ ] Add and remove addresses and routes; verify `ip -j addr` and `ip -j route`
      contain no stale OEG-owned entries and retain unrelated host state.
- [ ] Enable LAN DHCP/DNS; verify lease acquisition, renewal, DNS forwarding and
      WAN-side isolation.
- [ ] Verify outbound NAT with at least two LAN clients.
- [ ] Verify management access is permitted only on the selected LAN or
      management interface.
- [ ] Inject renderer, daemon-validation, service-restart and partial-apply
      failures; verify the prior live state is restored.
- [ ] Exercise `scripts/guest-verify.sh` only on a disposable guest and update it
      where later runtime-worker architecture has made its TODOs stale.
- [ ] Capture command output, packet results and applied revision IDs as durable
      evidence.

Gate:

- Browser policy changes alter real traffic without manual guest commands.
- Removed configuration disappears from live kernel/service state.
- A failed apply restores both the configuration pointer and observable runtime
  behavior.
- Reboot restores the last successfully applied state.

### Phase 4 — Close the recovery model

Goal: make apply state unambiguous and recoverable across lost replies, service
failure and power loss.

Tasks:

- [ ] Store durable requested, applying, applied, failed and reverted records
      with request IDs and revision IDs.
- [ ] Make worker results queryable after a client timeout or lost socket reply.
- [ ] Persist the last-known-good applied revision separately from `current`.
- [ ] Recover or revert incomplete operations at boot.
- [ ] Serialize boot, manual and browser applies with the same root-owned lock.
- [ ] Add commit-confirm behavior for management-address, route and policy
      changes that could disconnect the operator.
- [ ] Define service application order and compensating rollback for partial
      multi-service failure.
- [ ] Add candidate/base-revision conflict handling for stale browser tabs.

Gate:

- Kill the API, worker and guest at defined apply points; after restart, status
  accurately identifies the outcome and runtime state is last-known-good.
- A management-breaking change automatically reverts when not confirmed.

### Phase 5 — Deliver persistent appliance behavior

Goal: move from an ephemeral live demonstration to an appliance that survives
reboot safely.

Recommended order:

1. Support and validate the persistent QCOW2 appliance first.
2. Retain the live ISO for demonstration and recovery.
3. Add a guided disk installer only after persistent VM recovery passes.

Installer requirements:

- [ ] Explicit target-disk selection and destructive confirmation.
- [ ] BIOS and UEFI install paths.
- [ ] No writes during Try/live mode.
- [ ] Proof that unselected disks remain unchanged.
- [ ] Unique administrator credentials, API token and host keys at first boot.
- [ ] Persistent revisions, applied-state records and device identity.
- [ ] Backup/restore with schema validation and explicit secret handling.
- [ ] Recovery console and documented factory-reset behavior.

Gate:

- Install, remove the medium, reboot and retain the accepted configuration.
- Interrupted install and interrupted update tests have defined safe outcomes.
- Hashes prove that unselected disks were untouched.

### Phase 6 — LAN management and operator readiness

Goal: remove the SSH tunnel requirement and provide a defensible appliance
management boundary.

Tasks:

- [ ] Place an established HTTPS component in front of the loopback API.
- [ ] Bind management only to selected interfaces.
- [ ] Implement administrator login, logout, credential change, session expiry
      and CSRF protection where cookie sessions are used.
- [ ] Generate and document certificate bootstrap/trust behavior.
- [ ] Show configured, pending and actually applied revisions separately.
- [ ] Add observed interface, route, service, firewall and apply status.
- [ ] Redact stored secrets and implement preserve/replace/clear semantics.
- [ ] Hide or label controls for every deferred capability.
- [ ] Write an operator guide for install, first setup, backup, restore, recovery
      and artifact verification.

Gate:

- A fresh operator completes setup from a LAN browser without SSH or manual JSON.
- WAN management probes fail.
- Browser automation and packet/runtime assertions cover the same workflow.

### Phase 7 — Advanced networking and release candidate

Goal: validate optional capabilities only after the core appliance is stable.

Workstreams:

- BGP/OSPF/BFD multi-node route exchange and convergence;
- site-to-site IPsec traffic and recovery;
- VRRP failover and restoration;
- WAN DHCP lifecycle if selected for support;
- IPv6 policy, routing and NAT behavior where applicable;
- monitoring, logging and diagnostics;
- bare-metal NIC and firmware compatibility;
- performance, soak and resource-exhaustion tests;
- signed update, migration and rollback behavior.

Release-candidate gate:

- Build from a recorded clean revision and dated package snapshot.
- Publish the image, manifest, checksums, detached signature and operator guide.
- Repeat BIOS, UEFI, two-NIC packet, recovery and clean-rebuild checks against
  the exact published digest.
- Do not describe an optional capability as supported without its own runtime
  evidence.

## Immediate next work package

Status 2026-12-23: Phase 1 passes. Baseline committed as `0bfc907` on
`phase0-1-baseline`. The diff
review is done; see the evidence file for fixes and open findings. See `PHASE0_1_EVIDENCE.md`.

The next bounded work package is Phase 0 plus Phase 1 only:

1. Review and categorize the uncommitted tree.
2. Resolve the firstboot/configd ordering contract.
3. Fix the two whitespace-check failures.
4. Run the complete CI pipeline to green.
5. Record all skips and blockers.

Do not rebuild firmware until this gate is green. Rebuilding now would create a
new artifact from an unreconciled tree and preserve uncertainty rather than
reduce it.

## Required evidence format

For each completed phase, record:

- source revision and whether the tree was clean;
- artifact path, size and SHA-256;
- exact commands and exit codes;
- test count and skipped checks;
- guest firmware mode and virtual hardware;
- topology and interface mapping;
- before/after observable runtime state;
- injected failure and recovery result;
- known gaps that remain unverified.

A completed checklist without the corresponding command, artifact or runtime
evidence is not acceptance.
