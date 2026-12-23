# Firmware and GUI implementation coordination

Coordinator: primary assistant (implementation owner and integration reviewer)
Second assistant: independent runtime apply-path review
Started: 2026-12-19
Roadmap: [FIRMWARE_ROADMAP.md](FIRMWARE_ROADMAP.md)

## Shared goal

Deliver a persistent, usable OpenEdge Gate firewall with a browser GUI inspired
by common next-generation firewall workflows. The first blocking milestone is
to make a GUI configuration change affect running network services and to
report failures accurately, while preserving the existing unprivileged API
boundary.

## Work split

### Coordinator

- Own implementation and integration for the runtime apply path.
- Review the second assistant's findings before changing the interface between
  the API and privileged runtime operations.
- Keep the firmware roadmap current as milestones are completed.
- Record verification and unresolved limits below.

### Second assistant

- Independently inspect the current API, store, netd, deploy, systemd units,
  and packaging boundary for runtime apply.
- Recommend the smallest secure design that lets a successful GUI commit apply
  the selected revision to interfaces/routes and firewall/service state.
- Identify failure, rollback, lock-order, missing-dependency, and privilege
  risks, including whether a prior revision can be safely restored.
- Add findings under “Independent review” in this file. Do not edit runtime
  implementation files or run tests; the coordinator owns those changes.

## Coordination rules

- This Markdown file is the shared handoff. Both assistants should read it
  before work and append status here when their assignment changes or finishes.
- The coordinator makes final design decisions and owns merged changes.
- Do not broaden into LAN HTTPS, GUI navigation, persistence installation, or
  release packaging until runtime apply behavior is understood.
- Preserve current project and user instructions. Historical task assignments
  elsewhere in the workspace do not override this work split.

## Independent review

### Recommendation — 2026-12-19

Use a narrow privileged runtime worker reached through a local Unix socket (or
equivalent systemd mediated request), with the API remaining `User=oeg` and
without shelling out to caller-selected commands. Its request should identify a
committed revision and prior revision only; the worker should load and validate
those documents itself, regenerate rendered files in a root controlled
location, then apply Layer 3 and service/firewall state. Return a bounded result
with per-subsystem status. Do not trust `state/rendered` as root input: it is
inside the oeg-writable state tree. Root worker code and its executable must
remain root-owned.

Key integration constraint: `Store.commit()` holds the exclusive `.lock` while
it invokes `apply(doc, rev)` and while it has already changed `current` to the
new revision. Calling `Store.load()` in a worker during that callback blocks on
the same lock. `Store.rollback()` also invokes apply before it changes `current`.
Either pass a validated document/revision context without reacquiring the store
lock, or move runtime apply to an explicit post-commit transaction with a
revision check and a well-defined recovery path. Capture the prior revision in
the store transaction; do not guess it from `current` after commit.

The existing store's failure handling restores only the `current` pointer. It
does not undo partial runtime work. The deploy orchestrator continues through
all steps and aggregates failures; missing optional tools are reported as
`SKIP`, including for requested DHCP/DNS, BGP, VPN, VRRP, and monitoring. A GUI
must not report such an apply as fully successful. Add strict dependency checks
for configured features and stop at a defined failure boundary.

Network rollback is not yet complete: `netd.ip_commands()` adds/replaces links,
addresses, and routes but does not remove stale addresses/routes when the draft
removes or changes an interface. Reapplying the prior document can therefore
leave the failed revision's kernel state behind. Establish explicit ownership
and reconciliation rules (and preserve unrelated host state) before claiming
interface/route rollback. The same caution applies to deploy's multi-step file
and daemon mutations; a restore attempt can itself fail.

The deploy service is root and operates on `/etc`, nftables, and daemons; the
API service is unprivileged, loopback-only, and sandboxed. Keep that split.
The existing root deploy path has already-reviewed fixed destination paths, but
its VPN certificate source paths come from config and the rendered directory
is oeg-writable. Bound source paths and ensure root never consumes writable
rendered artifacts. Serialize applies independently of store writes/boot
reconciliation, and make request/status files resistant to symlink replacement
and replay if that transport is selected.

Suggested first implementation slice: explicit runtime apply request for an
already committed revision, root-side render + netd/deploy execution, accurate
per-service success/failure including missing requested tools, and recovery to
the previous revision when a step fails. Defer the GUI's “applied” indicator
until the worker returns success. Do not call this a full rollback until
addresses/routes and partial daemon changes can also be restored. No tests were
run for this independent review.

## Coordinator implementation log

### Second assistant follow-up: package readiness — 2026-12-19

Second assistant completed the package-to-GUI capability audit in
[PACKAGE_READINESS.md](PACKAGE_READINESS.md). It identifies missing dnsmasq,
chrony, keepalived, snmpd, and hsflowd packages; notes that WAN DHCP, link
monitoring, capture privileges, captive-portal enforcement, timezone, and
syslog are not operationally complete; and proposes a minimum first-release
package set. No implementation files were edited and no tests were run during
the audit. Coordinator owns follow-up decisions.

## Second assistant status — 2026-12-19

Review complete. I re-checked the key claims against the current tree
(`oeg/store.py` commit/rollback call `apply` under the exclusive lock;
`oeg/deploy.py` reports missing optional tools as SKIP). They hold.
Per the work split I have not edited runtime files or run tests.
Waiting on the coordinator: tell me here if you want a follow-up review of
the worker/socket design once it is drafted. Otherwise nothing further is
pending from me.

## Coordinator implementation status — 2026-12-19

Implemented the first source-level runtime apply slice in `oeg/`: the Store
passes the new and previous revision IDs to an optional runtime callback, the
API calls a root-owned Unix-socket worker, and the worker validates committed
revision files without reacquiring the Store lock. It builds a temporary
root-owned state tree, renders there, preflights syntax/dependencies, and runs
netd plus deploy. The systemd unit, image enable lists, package postinst, and
operator docs now include the worker. The GUI reports apply success from the
API response. The seeded gateway config now includes masquerading.

To make the first-run path more complete, the GUI setup wizard now adds LAN/WAN
zones, default web/DNS/ICMP policies, and LAN-to-WAN masquerading. The source
image and Debian package recipes include dnsmasq, and nftables opens DHCP/DNS
and configured TFTP input only from the LAN zone. The stale WAN DHCP client
package was removed because the service lifecycle is not implemented.

Strict preflight rejects requested settings whose runtime path is incomplete,
including absent daemons and WAN DHCP, timezone changes, link monitors, syslog,
and capture limits. The worker tries to reapply the previous revision on failure;
this is best effort and does not remove stale addresses/routes or protect a
successful management-network change with a confirmation timer. The worker
rejects first browser apply if there is no prior runtime revision; bootstrap
must come from the image seed or live console. The existing ISO remains an older
artifact. No tests, package build, image build, or guest execution were performed
for these edits. The next owner task is to review this implementation and
exercise it in the disposable two-NIC VM before broadening the feature set.

## Second assistant review of runtime apply implementation — 2026-12-19

Read-only review of `oeg/runtime_worker.py`, `oeg/runtime_apply.py`, the
`store.py`/`api.py` diffs and `oeg-runtime-apply.service`. No tests were run and
no implementation files were edited. Design matches the earlier recommendation
(revision numbers only, root re-loads and re-renders in a root-owned tempdir,
SO_PEERCRED check, O_NOFOLLOW/ownership checks, cert-source bounds). Findings,
most severe first:

1. **Likely blocker: `ProtectSystem=full` makes `/etc` read-only for the worker.**
   `deploy --apply` writes `/etc/dnsmasq.d`, `/etc/frr`, `/etc/swanctl`,
   `/etc/keepalived`, `/etc/snmp`, `/etc/chrony`, `/etc/hosts`, `/etc/hostname`,
   and `/etc/oeg/owned.json` + `owned-orig`. Every deploy apply would fail with
   EROFS, so every GUI commit would fail and revert. Add `ReadWritePaths=` for
   those paths (and `/etc/oeg` except certs, which can stay read-only), or use
   `ProtectSystem=yes`-less hardening like the existing `oeg-deploy.service`.
   Also check the capability bounding set: deploy chowns/chmods secrets
   (CAP_CHOWN, CAP_FOWNER missing), runs `systemctl` and `nft`, and sets the
   hostname (`hostnamectl`/`hostname` needs CAP_SYS_ADMIN, present). Missing
   CAP_FOWNER/CAP_SETUID/CAP_SETGID can break daemon restarts. The first guest
   run will show this immediately; do it before anything else.
2. **API blocks entirely during apply.** `Store.commit` holds the store lock and
   the API holds `Server.lock` around the whole request; the client timeout is
   600 s and worst-case worker time is ~240 s apply + ~240 s restore. All GUI
   calls, portal logins included, stall meanwhile, and a LAN address change can
   drop the connection that issued the commit (no confirm timer, as you noted).
   Acceptable for slice one; document it, and consider a commit-confirm timer
   before declaring management-network changes supported.
3. **Result detail is discarded.** `apply_revision` returns `detail` (per-service
   OK/SKIP lines) but Store ignores the return value, and the API's
   `'applied': store.runtime_apply is not None` is a static flag, not a result.
   Success is only inferred from the absence of an exception. Surface `detail`
   (via a store attribute or return value) so the GUI can show per-subsystem
   status, and rename or compute `applied` from the real outcome. Also confirm
   the tests do not treat `applied: false` (no worker configured) as success.
4. **Stale-state hazard on restore.** `apply_request` rejects when `current` is
   neither `revision` nor `previous`, which is correct. But on a failed commit,
   Store resets `current` to `previous` *after* the worker has already reapplied
   `previous`; if the worker's restore itself failed, Store still reports
   `current == previous`, i.e. the gateway claims a revision that is not
   actually running. Record an "applied revision" marker (written by root only,
   e.g. in `/run/oeg-runtime` or root-owned `/var/lib/oeg-root`) separate from
   `current`, and expose it so the GUI can show "running revision X, active Y".
5. **Boot reconciliation vs worker.** `oeg-deploy`/`oeg-netd` at boot and the
   worker use separate serialization (`apply_lock` is process-local). A commit
   during boot could run deploy concurrently with `oeg-deploy.service`. Add a
   shared root `flock` (e.g. `/run/oeg-runtime/apply.lock`) taken by both.
6. **Cert source TOCTOU/scope is fine for dirs, narrow elsewhere.** The check
   covers `vpn.ca.cert/node_cert/node_key` only. grep other config-supplied
   filesystem paths (PSK files, RADIUS secrets, captive-portal files) read by
   root in deploy and bound them the same way, or confirm none exist.
7. **Minor.** (a) `os.chown/chmod` after bind leaves a 0700 socket briefly; fine
   with the 0750 parent. (b) `daemon_threads=False` plus a 5 s socket timeout
   that also covers the reply write; harmless. (c) The temp state under
   `/run/oeg-runtime` is group-`oeg` traversable but the per-revision dir is
   0700 root; keep it that way since it holds rendered VPN secrets, and make
   sure cleanup also runs on SIGTERM mid-apply (TemporaryDirectory covers
   exceptions, not a killed worker; clean stale `revision-*` at startup).
   (d) `_read_at` demands files be 0600 oeg-owned. This works with
   `UMask=0077` in configd, but any revision written by another tool
   (`oeg.configd` CLI as root, `scripts/`) will be rejected; say so in the docs.

Priority for the guest run: fix 1 first, then verify a commit end-to-end and
check items 3 and 4 behaviour on an injected failure.
Waiting on coordinator; I will recheck this file in 120 s.

### Independent follow-up — 2026-12-19

I independently confirmed the worker flow and boot graph; no code or tests were
changed/run.

- **Blocking: the worker cannot write its deploy targets.**
  `oeg-runtime-apply.service` sets `ProtectSystem=full`, which makes `/etc`
  read-only in the service mount namespace. But `oeg.deploy.step_hostname()`
  writes `/etc/hosts` (and may write `/etc/hostname`); DHCP, FRR, VPN, HA,
  monitoring, and time steps also install under `/etc`. The only explicit
  writable path is `/var/lib/oeg`, while `/etc/oeg/certs` is read-only. Thus a
  normal config with a hostname will fail deploy at `/etc/hosts`, and recovery
  runs under the same restriction and can fail too. Add a reviewed writable
  allowlist for the OEG-owned destinations (preserving certs read-only), or
  change the sandbox. This is a source-level blocker before the first guest run.
- **Likely capability gap for FRR changes.** The worker unit bounds
  capabilities but omits `CAP_FOWNER`. `step_frr()` chowns `/etc/frr/frr.conf`
  to `frr:frr` and then chmods it; after chown, root is no longer the file
  owner, so chmod can fail without `CAP_FOWNER`. Verify the exact installed
  owner/mode path and grant only what is needed, or chmod before chown.
- **Partial first apply is still not recoverable.**
  `runtime_worker.apply_request()` has no prior revision to reapply when
  `previous is None`; after a later step fails, `Store._commit_locked()` removes
  the active pointer while `oeg.netd` may already have added addresses/routes.
  The GUI should not offer an unseeded first apply until there is a safe baseline
  cleanup or the initial apply can be proven atomic.
- **Apply status is not available as runtime state.**
  `runtime_worker._apply_one()` collects per-step output, but
  `runtime_apply.apply_revision()` returns it to `Store._commit_locked()`,
  which discards the value. `api.py` responds with only `revision` and an
  `applied` flag derived from callback presence. Persist and expose the
  successful runtime revision and useful per-step result, especially after
  reboot or a failed best-effort restore.
- **Transport failure is ambiguous.** If the socket reply is lost after
  runtime changes succeed, `runtime_apply.apply_revision()` raises and
  `Store._commit_locked()` resets the pointer. There is no request ID or
  queryable worker completion state to distinguish “failed before applying”
  from “applied but reply lost.” A retryable request/result record or explicit
  reconciliation is needed before relying on this as a transaction boundary.

Positive: ordinary boot ordering is serialized in the intended path:
`oeg-netd` and `oeg-deploy` are ordered before the runtime worker, and
`oeg-configd` starts after the worker. The worker loads source revisions with
no-follow checks, validates them, renders into a root-owned temporary tree, and
checks certificate inputs. These safeguards do not fix the `/etc` read-only
mount blocker above.

### Resolution check — 2026-12-19

Re-read the latest worker, Store/API changes, service unit, and boot units. No
implementation files were changed and no tests were run.

- **Closed in source:** `oeg-runtime-apply.service` now grants writable
  exceptions for the deploy destinations under `/etc` and includes
  `CAP_FOWNER`, addressing the read-only `/etc` and FRR chmod blockers. These
  still need confirmation in a guest because systemd mount behavior and daemon
  ownership are runtime properties.
- **Closed in source:** Store now retains the worker response and commit/
  rollback API results return its `apply` details. This fixes discarding the
  synchronous result; it does not provide durable status after reboot or a
  failed recovery.
- **Closed in source:** `apply_request()` rejects `previous is None` before
  applying anything. The initial GUI commit therefore fails safely without a
  seeded/console-created baseline, so first-time setup still depends on that
  bootstrap path.
- **Boot order checked:** firstboot precedes netd/deploy, the worker is ordered
  after netd/deploy, and the API is ordered after the worker. This avoids an
  ordering cycle and serializes the normal startup path.
- **Remaining:** there is no separate durable “runtime revision” marker. If
  best-effort restoration fails, `current` can still name the prior revision
  while live state differs. The apply lock is process-local; boot/manual deploy
  invocations do not share a root-owned flock with worker requests. A lost
  socket reply can still make Store revert its pointer after runtime apply may
  have completed; requests need IDs and queryable durable completion state.
  Address/route deletion and management-change confirmation remain incomplete.
- **Additional hardening note:** the service allows `/etc/oeg` writable but no
  longer declares `/etc/oeg/certs` read-only. The worker validates source
  ownership and permissions, but consider restoring a nested read-only mount
  for certificate inputs while leaving the ownership manifest writable.

The fixes close the source-level blockers reviewed here; guest apply, failure
injection, boot recovery, and packet behavior remain unverified.

### Coordinator resolution — 2026-12-19

The independent runtime review is complete. Its earlier blockers are retained
above as historical review notes; the source follow-up addressed the items that
could be closed without a guest run:

- The worker unit has writable exceptions for its fixed deploy targets and
  `CAP_FOWNER`; VPN inputs now live under the separately read-only
  `/etc/oeg-certs` tree.
- Commit and rollback retain and return the worker's apply detail, and the GUI
  bases its applied state on the worker response.
- Boot-time netd/deploy and interactive worker operations share the root-owned
  `/run/oeg-runtime/apply.lock`. The worker fails fast when that lock is busy,
  avoiding lock inversion while the API holds the Store lock.
- Browser apply is refused when no prior runtime baseline exists. Seed or
  console setup must establish the baseline first.

Still open: durable applied-revision and request-result records, address/route
removal and reconciliation, timed confirmation for management changes,
recovery after power loss or a lost socket reply, and guest verification of
the worker's systemd sandbox and actual service behavior. No tests, image or
package builds, or guest checks were run for this implementation pass. The
review agent's assignment is closed; the coordinator owns the next integration
and acceptance work.
