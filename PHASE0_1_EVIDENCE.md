# Phase 0 and Phase 1 evidence (2026-12-23)

Status: **Phase 1 gate passes. The three Phase 0 gate conditions pass**, but the
line-level review of the GUI and packaging diffs is still open. Nothing was built
as firmware or booted in a guest.

## Committed baseline

Commit `0bfc907a87fa3f991521a2c3302985b8b378ddf7` on branch
`phase0-1-baseline` (not pushed). A fresh local clone of it passed
`bash scripts/ci.sh`: exit 0, 291 tests, namespace selftest PASS. The sections
below describe the tree as it was just before that commit.

## Source state

- HEAD: `2094e5e34f1aa9a47a7e45f02c277560781fd93a`, tree **not clean**.
- Working tree identity (all non-ignored files, before this document and the
  CLAUDE.md checkbox update): git tree `f7187d890f125de6b4cd962fa6e4d6f0a639a071`.
  It is an unreferenced object, so git may prune it; it identifies, not preserves.
- Historical ISO untouched: `sha256sum -c SHA256SUMS` in `image/live/` passes.

## Inventory of uncommitted work

| Feature / owner area | Files |
|---|---|
| Runtime apply path | `oeg/runtime_{apply,worker,lock}.py`, `oeg/{api,netd,store,configd}.py`, runtime-apply unit, tmpfiles.d, other units, `lib-rootfs.sh`, postinst |
| Deploy and ownership manifest | `oeg/deploy.py`, `tests/test_deploy*.py`, `tests/test_configd_preflight.py` |
| Schema and renderers | `oeg/{schema,render}.py`, `examples/`, `tests/test_{oeg,tier2,tier3}.py` |
| GUI | `ui/`, `tests/test_ui_contract.py`, `tests/test_api.py` |
| Portal / RADIUS (deferred) | `oeg/{portal,portal_service,radius}.py`, portal unit, their tests |
| Capture, link monitor (deferred) | `oeg/{capture,linkd}.py` |
| Image and packaging | `image/{build-image,build-iso}.sh`, `packages.txt`, `MANIFEST`, `seed.json`, `packaging/` |
| Lab tooling (not in the product) | `scripts/{gns3_oeg_demo,lab_credentials,oeg_*}.py`, `scripts/guest-verify.sh` |
| Docs | `README.md`, `CLAUDE.md`, `FEATURES.md`, `FIREWALL_DEMO.md`, `FIRMWARE_ROADMAP.md`, `GUI_PLAN.md`, `IMPLEMENTATION_GUIDE.md`, `PACKAGE_READINESS.md` |
| Historical work orders and progress | `AGENT_*.md`, `TIER*_PROGRESS.md`, `WORK_COORDINATION.md` |
| Redundant | `OPENEDGE_FIRMWARE_AUDIT_PLAN.md` (was byte-identical to CLAUDE.md) |

Generated output (`image/build*/`, the ISO) is already ignored.

## Boot order

    oeg-firstboot -> oeg-netd -> oeg-deploy -> oeg-runtime-apply -> oeg-configd

The units already declared this; `image/smoke.sh` expected the old order.
Ordering does not require firstboot to succeed (and live mode starts the API
before setup). In that case the worker refuses an apply with no prior revision,
`Store` removes `current`, and firstboot still runs. `tests/test_boot_order.py`
covers the graph, enablement and this fallback.

## Changes made

- `image/smoke.sh`: check the reviewed ordering.
- `tests/test_boot_order.py`: new, 6 tests.
- `oeg/selftest.py`: second CI failure, hidden behind the first. `netd --apply`
  needed `/run/oeg-runtime/apply.lock`, absent off-appliance; the namespaced
  selftest now marks the lock held for its own subprocess.
- Removed a hardcoded GNS3 server password (2 scripts) and lab guest password
  (3 scripts); see `scripts/lab_credentials.py`. A search of all git history for
  the GNS3 password found nothing.
- Trailing blank lines in `image/packages.txt`, `ui/style.css`.

## Commands and results

| Command | Result |
|---|---|
| `bash scripts/ci.sh` | exit 0; 291 tests OK; 3/3 scenarios; smoke OK; namespace selftest PASS; no non-stdlib imports |
| `git diff --check` | exit 0 |
| `unshare -Urn nft -c -f` on hub, tier2_ha and seed renders | exit 0 |
| `unshare -Urn python3 -m oeg.labcheck` | exit 0 |
| `node --check ui/*.js` | exit 0 |
| `systemd-analyze verify` on the units | no cycle reported; only missing-wrapper warnings on this host |

## Skipped or not verified

- `ci.sh` itself still skips `nft -c` unless root (covered above by hand).
- No real `.deb` build with `dpkg-deb`; no image build; no guest boot.
- The changed lab scripts were not run against GNS3.
- GUI form and packaging diffs have **not** had a line-level review.

## GUI and packaging review (later on 2026-12-23)

Found by driving the GUI in headless Chromium, and fixed in `ui/form.js`:

- rendering edited the draft, so connecting never loaded the gateway config and
  an empty draft could be staged and committed over it;
- lists nested in rows (services, ports, reservations, selectors, peers'
  networks) rendered as a single text box;
- scalar-list Add/Remove did nothing, row Add in most sections did not redraw,
  and "Add link monitor" raised an exception;
- integer lists stored strings once edited.

`tests/test_ui_browser.py` covers these and skips without node and chromium.
Packaging: `packaging/debian/install` lacked the tmpfiles.d entry (added).

Still open: policies and NAT rules cannot be reordered in the form (Phase 3
needs this); an interface-less document commits with only a warning; adding the
`dnsmasq` package may start its default service before OEG configures it (not
checked in a guest).

`bash scripts/ci.sh` after these changes: exit 0, 301 tests, none skipped.

## Review findings

Items 1 and 2 are fixed, covered by `tests/test_input_validation.py`, along with
a third found there: `-C` takes millions of bytes, so the 10 MiB per-file cap
was about 10 TB. Items 3 to 5 are open.

1. `oeg/schema.py` accepts a VPN PSK containing quotes and newlines, and
   `deploy._swanctl_secrets` interpolates it unescaped: an API user can inject
   swanctl configuration applied by root. Reproduced.
2. `oeg/capture.py`: the interface name is not validated (`../` escapes the
   capture directory) and the filter is passed without `--`, so it can be a
   tcpdump option. Reproduced at argv level. `tcpdump` is in the image and the
   endpoint is reachable with the API token.
3. `oeg/api.py`: `POST /api/v1/portal/login` needs no token and holds the
   server-wide lock across the RADIUS round trip, so it can stall management
   requests. From code reading.
4. `oeg/radius.py`: no Message-Authenticator attribute (BlastRADIUS,
   CVE-2024-3596). From code reading.
5. Boot-time `oeg-deploy` runs as root on `oeg`-owned state without the worker's
   ownership and certificate-path checks, and renders into that directory.
   From code reading; impact not tested. Belongs with Phase 4.
