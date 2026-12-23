# Working firmware and FortiGate-like GUI: development review

Reviewed: 2026-12-19. Scope: OpenEdge Gate source, image recipes, existing
artifact metadata, and local regression tests.

The project has a useful foundation: a live firewall image, configuration
validation and revision storage, service renderers, and a substantial web form
editor. The next milestone should be **a persistent two-NIC appliance that an
operator can configure through a LAN browser, with changes taking effect on
real traffic and recoverable after failure**.

Treat “FortiGate-like” as an operator experience: dashboard, interface inventory,
ordered firewall policies, NAT, VPN, logs, and clear apply/recovery workflows.
Continue the original OEG implementation and branding described in [README.md](README.md).
This plan targets x86-64 VMs and generic test hardware. Compatibility with
FortiGate hardware is not established. Deep inspection, vendor feeds, and full
FortiOS feature parity are outside this milestone.

## What is actually present

| Area | Current evidence | Consequence |
|---|---|---|
| Live image | [ISO_NEXT_STEPS.md](ISO_NEXT_STEPS.md) records BIOS/UEFI QEMU and packet tests. The existing 325 MiB ISO and manifest pass their recorded checksums. | Prior boot evidence is useful, but was not rerun during this review. Live configuration is ephemeral. |
| Image freshness | [image/live/MANIFEST](image/live/MANIFEST) is dated December 14; its API and app.js hashes differ from current source, and it does not list model.js/form.js. | Do not present the existing ISO as containing the current form GUI. Rebuild and verify the actual payload. |
| GUI | [ui/model.js](ui/model.js), [ui/form.js](ui/form.js), and [ui/app.js](ui/app.js) include System, Interfaces, Routes, DHCP, DNS, Firewall, IPsec, Routing, VRRP, link monitors, monitoring, diagnostics, authentication, and logging forms. | The Phase 0-only progress statement in [GUI_PLAN.md](GUI_PLAN.md) is stale. Existing forms need integration and browser validation, not wholesale reimplementation. |
| Configuration contract | [oeg/api.py](oeg/api.py) implements validation, candidate, commit, rollback, and structured errors; [oeg/store.py](oeg/store.py) stores revisions and removes `_warnings` on persistence. | Preserve this foundation. A stored revision is not proof that its runtime state was applied. |
| Live apply path | Source now includes a root-owned local worker at [oeg/runtime_worker.py](oeg/runtime_worker.py). The API sends revision IDs over a Unix socket; the worker validates committed documents, renders in a temporary directory, applies netd/deploy, and rejects configured features whose daemon is unavailable. | The existing ISO predates this work. The source path has not yet been exercised in a guest. |
| Rollback gap | Failed applies attempt to reapply the previous revision, and the Store restores the revision pointer. | Recovery is best effort: netd does not remove stale addresses/routes, multi-service changes can partially apply, and management-affecting changes have no timed confirmation window. |
| Browser access | [oeg-configd.service](image/overlay/etc/systemd/system/oeg-configd.service) binds HTTP to loopback; [packaging/README.md](packaging/README.md) documents an SSH forward. | Direct LAN HTTPS and an appliance login/bootstrap experience remain to be built. |
| Service delivery | Strict runtime apply now reports an error when a configured feature's daemon is absent. The source recipe now includes dnsmasq and LAN input rules for configured DHCP/DNS/TFTP; keepalived, snmpd, hsflowd, and chrony remain absent. | Rebuild the image. Add optional daemons for the chosen release scope or keep their forms marked unsupported. |
| Unsupported settings | Strict preflight also rejects non-UTC timezone changes, WAN DHCP, link monitors, syslog forwarding, and capture-limit settings because their runtime adapters are incomplete. | This prevents an unrelated commit from claiming those settings were applied. The feature forms still need to be hidden or finished. |
| Host firewall | [oeg/render.py](oeg/render.py) allows loopback, return traffic, ICMP, and LAN SSH; when configured, it also allows LAN DNS, DHCP, and TFTP input. The API remains loopback-only and there is no LAN HTTPS listener. | Keep the scoped service rules aligned with enabled services, then add authenticated LAN HTTPS before calling the appliance browser-managed. |
| Setup completeness | The browser wizard now writes hostname, addresses, route, LAN/WAN zones, basic web/DNS/ICMP policies, and masquerading. It still asks for device names manually instead of discovering NIC inventory. | Add NIC discovery and DHCP lease setup; test the wizard against a built guest. |
| Network reconciliation | [oeg/netcfg.py](oeg/netcfg.py) uses address/route replacement; netd explicitly leaves stale-entry removal and WAN DHCP lifecycle to other work. | Editing/removing a GUI row needs runtime deletion behavior. A DHCP checkbox is not yet a managed DHCP client. |
| Runtime visibility | Overview counts are derived from configuration; `/api/v1/health` returns `ok`. | Add observed interface, service, firewall, and apply status before calling this an operational dashboard. |

## Delivery sequence and acceptance gates

### 1. Make Apply and recovery operate on the running appliance

Primary files: [oeg/api.py](oeg/api.py), [oeg/store.py](oeg/store.py),
[oeg/configd.py](oeg/configd.py), [oeg/netd.py](oeg/netd.py),
[oeg/deploy.py](oeg/deploy.py), and the systemd units.

- Introduce one serialized apply coordinator with explicit requested, applying,
  applied, failed, and reverted states. Distinguish saved and applied revisions
  in the API and GUI, including per-service errors.
- Keep the HTTP service unprivileged. Use a narrowly scoped local worker for
  privileged operations; pass validated revision identifiers, not arbitrary
  commands or client-supplied filesystem paths.
- Validate the whole candidate and required runtime dependencies before changes.
  An enabled required service whose binary is missing must fail the apply.
- Reconcile OEG-owned addresses/routes, including removal and device changes,
  without deleting unrelated host state. Apply firewall and service changes in
  a deliberate order that maintains management access.
- Retain last-known-good configuration and runtime recovery information. Add
  timed confirmation for management-affecting changes; timeout or apply failure
  restores the previous network and service state. Recover unfinished operations
  after restart and power loss.
- Prevent an old browser tab from staging or committing over a newer candidate:
  use candidate identity and base-revision checks with clear conflict responses.

**Gate:** from a browser, change a firewall policy and observe new connections
change behavior. Change/remove an address and route and verify kernel state.
Inject a service failure and lose browser connectivity during another apply;
both must recover without manual guest commands. Verify restored service state,
not only the `current` file. Use fresh flows when testing policy changes because
existing established sessions may remain permitted by connection tracking.

### 2. Deliver LAN browser access and complete first-run setup

- Provide HTTPS on the selected LAN/management interface using an established
  TLS component. Keep the existing API behind a local boundary. Generate device
  credentials at first boot and document certificate trust/bootstrap clearly.
- Provide administrator login/logout and credential change; distinguish admin
  authentication from the existing captive-portal user sessions. If cookie
  sessions are introduced, include CSRF protection and session expiry.
- Restrict management to explicitly selected interfaces. Update input rules for
  HTTPS and enabled LAN DHCP/DNS services; verify those services are blocked on WAN.
- Discover physical NIC names, MAC addresses, and link status. Let setup select
  LAN/WAN from inventory, then create zones, a deliberate outbound policy, NAT,
  default route, and optional LAN DHCP/DNS in the same candidate.
- Implement WAN DHCP acquisition, renewal, route/DNS updates, and link recovery,
  or label the first release static-WAN-only and disable the unsupported choice.
- Include required daemons in image/package recipes. Resolve time-service
  ownership explicitly if adopting chrony alongside existing systemd-timesyncd.

**Gate:** with a fresh two-NIC guest, an operator reaches the GUI from LAN,
completes setup without editing JSON, receives a LAN lease when enabled, resolves
DNS, and reaches a controlled WAN endpoint through NAT. WAN management probes
fail. No manual service restart or SSH tunnel is needed for this workflow.

### 3. Finish the appliance GUI around working capabilities

Reuse the current vanilla JavaScript model and forms. The following grouping
is a proposed evolution of the earlier four-view plan, driven by this goal:

| Navigation | First release behavior |
|---|---|
| Dashboard | Version/build, uptime, observed links and addresses, service health, last successful apply, and actionable failures. |
| Network | Interface inventory, static addressing, supported WAN mode, routes, DHCP scopes, leases, and DNS. |
| Policy & NAT | Ordered policy table, zone selectors, service editor, counters, and clear default-deny behavior; NAT configuration. |
| VPN | Existing IPsec editor plus observed tunnel status once runtime validation passes. |
| Logs & Diagnostics | Apply journal, bounded service/firewall logs, and supported capture controls with visible privilege/dependency errors. |
| System | Administrator settings, configuration backup/restore, installed version, update and recovery status. |

- Keep a global draft/check/stage/apply flow with a readable diff and pending
  change count. Show “Applied” only after runtime confirmation.
- Preserve unknown configuration fields and Advanced JSON. Make errors accessible
  by keyboard and map them to fields without hiding the full server response.
- Separate observed values from draft settings. Never show configured tunnel or
  daemon presence as proof that it is running.
- Treat secret fields as a backend contract: password-type inputs only mask
  display. Add redacted reads and explicit preserve/replace/clear semantics so
  ordinary configuration loading does not return existing secrets to the browser.
- Expose only supported capabilities; label deferred features explicitly. Backend
  captive-portal decisions do not establish live firewall enforcement, as recorded
  in [TIER3_PROGRESS.md](TIER3_PROGRESS.md).

**Gate:** browser automation covers first setup, policy ordering, invalid input,
stage/apply, conflict handling, rollback, reload, and keyboard operation. Pair
browser assertions with guest/runtime and packet assertions. Existing model
tests alone do not establish this workflow.

### 4. Make it a persistent appliance

Use a persistent x86-64 VM image as the first release target; retain the live ISO
for demonstrations and recovery. Follow with a guided installer for generic
bare-metal test hardware. This is a proposed release order, not an assertion
that the existing live ISO already installs a persistent system.

- Define persistent configuration, revision history, device identity, credentials,
  and bounded logs separately from replaceable system files.
- Restore the last successfully applied configuration automatically at boot;
  verify boot ordering and default-deny behavior before exposing WAN traffic.
- Add backup/restore with schema/version validation and explicit handling of secrets.
- Define an update format, signature verification using established tooling,
  configuration migration, and rollback to a known-good system version. Test
  failed/interrupted updates before offering an Update button.
- For the installer, require explicit target-disk selection, support the chosen
  BIOS/UEFI modes, and prove unselected disks are unchanged. Test only disposable
  disks during development.

**Gate:** apply configuration, reboot and power-cycle the VM, and verify GUI
access and packet behavior persist. Restore a backup on a fresh instance. A
failed update returns to a bootable known-good version. Repeat the relevant
checks on identified bare-metal hardware before claiming hardware support.

### 5. Rebuild and qualify the exact release artifact

- Rebuild from an identifiable source snapshot and pinned package inputs.
  Record the source repository revision, or a source archive digest if no
  revision is available.
- Verify installed API/UI hashes and all required service packages against the
  source/build manifest, including model.js and form.js.
- Record ISO/disk-image digest, firmware boot mode, VM or hardware details, test
  commands, observed results, and recovery results together.
- Run unit tests, package/image checks, browser tests against the built guest,
  and two-client packet tests. Exercise BIOS/UEFI where claimed, reboot,
  service restart, default-deny, NAT, management isolation, and IPv6 behavior.
- Gate BGP, IPsec, HA, monitoring, and capture individually with live integration
  results. Keep unfinished capabilities out of the initial supported feature list.

**Gate:** a fresh instance built from the published artifact passes the full
LAN-browser-to-packet workflow and persistence/recovery checks. Source-tree
tests or historical tests of a different image do not satisfy this gate.

## Immediate work order

1. Exercise the new worker in a disposable two-NIC VM. Add address/route
   reconciliation and a timed confirmation window before claiming complete
   recovery from management changes.
2. Rebuild with the new dnsmasq package and verify DHCP leases, DNS, LAN/WAN
   isolation, and the packet path through a browser-driven configuration.
3. Add LAN HTTPS and complete the observed-status GUI views.
4. Deliver persistence and reboot recovery, then rebuild and qualify an artifact.

Avoid expanding the feature list until these gates pass. The target demonstration
is: **boot → open LAN GUI → configure → apply → pass/block traffic as configured
→ reboot → retain configuration → recover from a bad change**.

## Baseline checks recorded before runtime-worker changes

- `python3 -m unittest discover -s tests`: **285 tests, OK**.
- `node --check` on `ui/model.js`, `ui/form.js`, and `ui/app.js`: passed.
- `sha256sum -c SHA256SUMS` in `image/live`: ISO and manifest both passed.
- Compared current API/app.js hashes with the existing artifact manifest:
  both differ. The ISO was not unpacked or booted in this review.
- No new browser session, image rebuild, live service deployment, packet test,
  hardware test, or persistence test was performed. Those are acceptance gates
  above, not completed claims.

The runtime worker and source/build integration were added after those checks.
No tests or guest validation were run for the new implementation during this
turn, so the baseline test count does not validate the current source state.

## Runtime apply implementation added after the review

- API commits and rollback now invoke a root-owned Unix-socket worker with the
  target and previous revision IDs. Store passes those IDs without making the
  worker reacquire its held lock.
- The worker reads committed files through no-follow file descriptors, checks
  owner/mode/size, validates the schema, and renders in a temporary directory.
  Its systemd unit sees the real state directory read-only and receives only
  fixed revision requests from the `oeg` service account.
- Apply preflight checks rendered syntax and required runtime tools before
  changing interfaces. The default seeded gateway now includes LAN-to-WAN
  masquerading. The GUI says “applied” only after the worker returns success.
- On failure the worker attempts to reapply the previous revision and the store
  restores its pointer. This remains best effort: removed routes/addresses are
  not reconciled, and an operator can still lose management access during a
  successful change. The worker refuses a first browser apply without a prior
  runtime revision; the initial revision must come from the image seed or live
  console setup until a safe clean-state apply path exists.
- Source/build recipes include the worker service and a root-owned VPN
  certificate directory. The checked-in ISO was not rebuilt; it does not contain
  this implementation until a new image is produced.
- No tests, image build, or guest runtime validation were run after these edits.

This review supersedes older progress summaries for planning purposes where
they conflict with the checked source. Preserve the earlier reports as historical
evidence; use this document for the firmware/GUI delivery sequence.
