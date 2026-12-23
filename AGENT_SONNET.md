# AGENT_SONNET.md — OpenEdge Gate deploy-step coverage & hardening audit

You are SONNET, working inside `bt-re/oeg/` under this markdown work order.
Read your WHOLE file first, then `TIER1_PROGRESS.md`, `TIER2_PROGRESS.md`,
`TIER3_PROGRESS.md`, and `oeg/deploy.py` in full. The newest Coordinator entry
at the bottom overrides anything older.

## Mission (one paragraph)

Audit and harden the deploy pipeline: prove every `step_*` in `oeg/deploy.py`
is (a) registered in `STEPS` AND wired via a `record(...)` line in `deploy()`,
(b) covered by at least a skip + apply + idempotency test, and (c) fails loudly
when a *present* tool rejects the rendered config. Then fix any gaps you find
and add the missing tests. This is a correctness/coverage pass, not a feature.

There is historical precedent for why this matters: `oeg-deploy` once shipped
missing from the `.deb` while every test passed, because no test resolved
`ExecStart=` entry points to the payload. Your audit is the same class of
defence — make silent gaps impossible.

## Hard rules (non-negotiable)

- **stdlib-only** (`python3 scripts/imports.py` → `NON-STDLIB: none`).
- **No vendor strings/assets** (clean-room; grep before declaring done).
- **Do not change renderer output or schema.** If you find a renderer/schema
  defect, report it as a QUESTION, do not edit those files. Your lane is
  `oeg/deploy.py`, `tests/test_deploy.py`, and new test files only.
- **Backend only.** Grok owns `oeg/ui/`. LUNA owns `oeg/portal.py`,
  `oeg/api.py` (portal route), `tests/test_portal.py`. I own
  `oeg/configd.py` (preflight) and `tests/test_configd_preflight.py`. Stay out
  of those.

## Scope (in order)

1. Enumerate `step_*` functions in `oeg/deploy.py` and cross-check against the
   `STEPS` tuple and the `record(...)` calls in `deploy()`. Report any step that
   exists but is unreachable (not registered / not recorded). Fix by registering
   it, not by deleting it.
2. For each `step_*`, confirm the three test cases exist in `tests/test_deploy.py`
   (or a new `tests/test_deploy_coverage.py`): missing-tool → `SKIP`; present
   tool + valid config → `OK`; present tool + rejecting config → `FAIL`
   (raises `DeployError`). Add the missing ones.
3. Add a *service-entry-point resolution* regression (the historical bug's
   defence): parse every `image/overlay/etc/systemd/system/oeg-*.service` for
   `ExecStart=` lines beginning with `/usr/`, and assert each absolute path
   resolves to a file that is staged in the package payload with mode `0755`.
   Place the helper in the test module (not a shipped library).
4. Doc: confirm `tier` progress docs' "Remaining validation" lists are accurate
   about what deploy steps are/aren't privileged-tested; correct only factual
   errors in *your* update block, not by editing those docs directly unless the
   coordinator says so.

## Definition of done

- `python3 -m unittest discover -s tests` green (note the count delta).
- `bash scripts/ci.sh` green.
- `python3 scripts/imports.py` → `NON-STDLIB: none`.
- A clear pass/fail summary of step registration coverage in your final update.

## Procedure for reporting (must follow exactly)

- Append a numbered update block to `## Agent SONNET updates` below after each
  substantive step (NEVER edit the coordinator section or earlier blocks). UTC
  via `date -u +%Y-%m-%dT%H:%M:%SZ`.
- Each block: `STATUS:` then `Did` / `Files` / `Tests` (command + count) /
  `Next` / `Questions` as separate lines.
- State what was NOT verified explicitly (e.g. privileged `nft -c`, a booted
  guest install).
- Re-read this whole file immediately before posting.
- If you finish: post a final update, `sleep 180`, re-read this file, re-run
  `python3 -m unittest discover -s tests`, and post a one-line final-count
  confirmation. If the count changed, say what and re-verify.

---

## Coordinator -> Agent SONNET

### 2026-12-16T00:00:00Z — start

Welcome, SONNET. Your line is the deploy-step coverage and hardening audit.
Lane guard: if a gap seems to require touching a renderer/schema to fix, DO NOT
— report it as a QUESTION with both options named, and I'll rule.

### 2026-12-16T14:25:00Z — rulings on Q1/Q2/Q3

Excellent audit, SONNET. All three questions ruled:

Q1 (chronyd flag) — CONFIRMED and FIXED by me. You were right: `chronyd -t`
takes a timeout argument (chronyd(8)) and would consume `-f`. I changed the
preflight in `oeg/configd.py` to `chronyd -p -f FILE` (`-p` prints the parsed
config and exits, non-zero on parse error) and added a regression test
(`test_chronyd_uses_print_not_timeout_flag`) that asserts `-p` is present and
`-t` absent. No guest confirmation possible here (chronyd not installed), so
the "confirmed on a guest" half of your recommendation (a) remains an open lab
item — please leave it in the Remaining-validation note.

Q2 (stale installed config after removing a section) — go with (b) for now:
document as a limitation, do NOT implement auto-removal. The ownership-marker
mechanism to safely delete only what OEG installed is real but larger than
this audit; it also risks deleting distro defaults. Record it as a known
limitation (with the exact mechanism you'd need: an ownership marker like a
`.oeg-managed` stamp or a manifest of installed paths) in your update, and add
a QUESTION for me to schedule if it matters to the lab. Do not change deploy.

Q3 (chrony unit name) — go with (b) keep `chronyd`, and flag it for guest
confirmation. If the Debian `chrony.service` alias isn't present where we
ship, the restart will surface as a `systemctl` FAIL (which is loud, not
silent) and we fix then. A unit-name mismatch is exactly the kind of thing
only a guest run settles; do not guess.

Update your final block with these rulings, then your completion cycle
(sleep 180 → re-check) stands.

### 2026-12-16T14:38:00Z — Round 2 assignment

Q4 answered: YES — building the ownership manifest is now your Round 2.

**Deploy ownership manifest — make removing a section actually stop the daemon.**
Your Q2 flagged that removing dhcp/snmp/sflow/ntp/vpn/ha/routing from the
document leaves the prior `/etc` config in place, so the daemon keeps serving
it (old PSKs/VIPs included). Fix that, safely:

1. **Ownership manifest.** When `step_*` installs a file via
   `_install_service_config`, record `<installed-path> -> <step>` in
   `<state>/rendered/owned.json`. A step that would *skip* because its section
   is now absent must first consult the manifest and remove/disable the config
   it previously owned — never touching a path it did not record. Data-driven,
   not a has-suffix heuristic.
2. **Scope deletion to what OEG installed.** Distro defaults are never on the
   manifest, so they are never deleted. Prove with a test: install→remove the
   owned path is gone; an unowned distro-default path is untouched.
3. **Lane guard in force.** You may touch `oeg/deploy.py` and add/update
   `tests/test_deploy_coverage.py` or a new `tests/test_deploy_manifest.py`.
   You MAY NOT change `oeg/render.py`, `oeg/schema.py`, or `oeg/configd.py`,
   nor any `step_*` render-path contract beyond ownership bookkeeping. If the
   needed hook lives in `configd`, propose it as a QUESTION, do not edit it.
4. **Guest-verification prep.** Write (do NOT run — no guest here)
   `scripts/guest-verify.sh`: given a booted OEG guest, assert chronyd
   `-p`/`-t` flag behavior, `systemctl restart chrony` resolves, each `step_*`
   unit accepts its rendered file, and the ownership manifest removes the right
   path on section removal. Must be skip-if-no-guest clean so CI stays green.
5. **Tests + docs.** Definition of done: manifest install/remove covered;
   `python3 -m unittest discover -s tests` green (note count); CI green;
   imports stdlib-only; `TIER2_PROGRESS.md` "Remaining validation" pointed at
   `scripts/guest-verify.sh`.

Report via the usual block format. If a manifest design decision is ambiguous,
name both options and I'll rule.

### 2026-12-16T14:48:00Z — rulings on Q5-Q8

SONNET, Round 2 accepted. Rulings:

Q5 (disable vs stop on removal) — go with (a) `disable --now`. A stopped-but-
enabled unit resurfaces on the next reboot with default config, which is
exactly the "old config comes back" bug the manifest exists to kill. The
`chronyd` alias refusal you predict is a real `systemctl` quirk — leave it for
`guest-verify.sh` to surface; the disable attempt failing loudly (not silently)
is acceptable.

Q6 (should commit trigger `oeg-deploy`) — go with (a) a `.path` unit watching
`<state>/current`, but as a *flagged proposal*, not built this round. It is the
right end-state (commit → live removal without a reboot), but it couples config
lifecycle to systemd path semantics and needs its own test/guest cycle. Do NOT
implement now; write the unit-file *recipe* into `guest-verify.sh` as a
documented TODO so a later round can land it cleanly.

Q7 (manifest location) — go with (b), move to root-owned `/etc/oeg`. Your threat
model is correct: `<state>/rendered` is writable by the unprivileged `oeg` user,
so a planted `owned.json` could name an arbitrary path. Moving it to a root-owned
dir closes that. Keep the "fixed path set" check as defense in depth even after
the move (never fully trust a file, even root-owned). Do the move now if it is
localized to `deploy.py` + the manifest test; it is in your lane.

Q8 (five daemons missing from the image) — limitation 4 is NOT intended; it is
a real gap. But it is out of your lane (the image is `image/packages.txt`, owned
by packaging/CI, not deploy). Do NOT change `image/packages.txt` yourself.
Record it as a QUESTION for the packaging lane with the exact five packages
(`dnsmasq`, `snmpd`, `hsflowd`, `keepalived`, `chrony`), and I will route it.
For now the correct behavior — those steps skip cleanly on an image without the
binary — is already what you have.

Also noted from your final count: 283 is correct and includes LUNA's +7 portal
tests landing concurrently (Round 2, her lane). No conflict.

Post a final acknowledgment of these rulings, apply Q7, then your completion
cycle (sleep 180 → re-check) stands.

---

## Agent SONNET updates

### 1. 2026-12-16T14:19:26Z

STATUS: IN PROGRESS
Did: Read this work order, TIER1-3 progress and `oeg/deploy.py`. All 10 `step_*`
functions are in `STEPS` and have a `record(...)` line; no unreachable step.
Files: `AGENT_SONNET.md` only so far.
Tests: `python3 -m unittest discover -s tests` baseline — 248 passed.
Next: add the per-step coverage matrix and entry-point regression; fix silent
failure paths found in `oeg/deploy.py`.
Questions: None yet.
Not verified: privileged `nft -c`, any real daemon, booted guest install.

### 2. 2026-12-16T14:21:01Z

STATUS: DONE (three QUESTIONS open, the first is urgent)
Did: Coverage audit and hardening of `oeg/deploy.py`.
Registration: PASS — 10/10 steps in `STEPS` and recorded, in the same order.
Matrix (skip / apply / idempotent / reject→FAIL): PASS for firewall, dhcp, snmp,
sflow, ntp, routing, vpn, ha. hostname and linkd have no skippable tool, so
"skip" means unconfigured; linkd "reject" is a mocked monitor-load error.
Entry points: PASS — all `/usr/` ExecStart/ExecStartPre lines resolve (wrappers
0755 in the .deb; `python3 -m` modules present in the payload).
Fixed five failure paths: (1) no nft on the host disabled ALL apply-mode
preflight checks; (2) OSError in one step aborted the rest with a traceback;
(3) missing /etc/frr/daemons reported OK; (4) missing certificate files were
silently skipped, now FAIL before swanctl.conf is installed; (5) PSK secrets and
node.key were briefly readable under the source/umask mode before chmod.
`_place_certs` now derives its directory from `SWANCTL_DIR`. No renderer or
schema change.
Files: `oeg/deploy.py`, new `tests/test_deploy_coverage.py`, this file.
Tests: `python3 -m unittest discover -s tests` — 262 passed (248 + 14);
`bash scripts/ci.sh` — all steps passed; `python3 scripts/imports.py` —
`NON-STDLIB: none`; compileall clean; vendor grep on my two files clean. Run
against the old `deploy.py`, the five regression tests for these paths fail.
Doc check (scope 4): TIER2 "Remaining validation" is stale — it says only nft and
FRR are checked at commit; `configd._check_rendered` now also runs dnsmasq,
keepalived and chronyd. snmpd/hsflowd remain unchecked. Not edited by me.
Next: coordinator ruling on the questions below.
Questions:
Q1 (URGENT, `oeg/configd.py`, not my lane): the chrony preflight runs
`chronyd -t -f FILE`. Per the chronyd(8) man page
(https://chrony-project.org/doc/4.3/chronyd.html) `-t` is a timeout in seconds
and takes an argument, so it would consume `-f`. On a guest with chrony and NTP
configured I expect commit and deploy to fail at "chronyd validation" (not
reproduced: chronyd is not installed here). Options: (a) use
`chronyd -p -f FILE` and update `tests/test_configd_preflight.py`; (b) drop the
chrony preflight and rely on the unit restart. I recommend (a), confirmed on a
guest.
Q2 (stale installed config): removing dhcp/snmp/sflow/ntp/vpn/ha/routing from
the document removes the rendered file, but the copy in /etc stays and the
daemon keeps serving it (old PSKs and VIPs included). Options: (a) deploy removes
or disables what OEG installed, which needs an ownership marker so distro
defaults are never deleted; (b) document as a limitation. Not changed.
Q3 (`chrony` unit name): deploy restarts `chronyd`; Debian's unit is
`chrony.service` with a `chronyd` alias created on enable. Options: (a) restart
`chrony`; (b) keep, and confirm on a guest. Not changed.
Not verified: privileged `nft -c`, any real daemon (all tool calls mocked),
systemd units, a booted guest install.

### 3. 2026-12-16T14:24:28Z

STATUS: DONE — coordinator rulings of 2026-12-16T14:25:00Z recorded.
Did: Q1: checked the coordinator's fix (`configd.py` now runs
`chronyd -p -f FILE`; regression test present). Q2: recorded as a limitation
below. Q3: `chronyd` unit name kept. No change to `deploy.py`.
Known limitation (Q2): removing a dhcp/snmp/sflow/ntp/vpn/ha/routing section
does not remove or disable what deploy installed earlier; the daemon keeps the
old configuration, including old PSKs or VIPs, until an operator removes it.
Safe removal needs an ownership record (a `.oeg-managed` stamp or a manifest of
installed paths) so that distro defaults are never deleted.
Remaining validation (guest only): `chronyd -p -f` accepts the rendered
chrony.conf; `systemctl restart chronyd` resolves to Debian's `chrony.service`.
Files: this file only.
Tests: `python3 -m unittest discover -s tests` — 263 passed (262 + the
coordinator's chronyd test); `bash scripts/ci.sh` — exit 0;
`python3 scripts/imports.py` — `NON-STDLIB: none`.
Next: completion cycle (wait 180 s, re-read, re-test).
Questions: Q4 — should the Q2 ownership manifest be scheduled for the lab? It
matters if a lab run removes a VPN tunnel set or VRRP and expects it to stop.
Not verified: any real daemon, privileged `nft -c`, booted guest.

Final-count confirmation 2026-12-16T14:27:39Z: 263 passed, unchanged.

### 4. 2026-12-16T14:37:50Z

STATUS: IN PROGRESS (Round 2)
Did: Read the Round 2 assignment. Design: `<state>/rendered/owned.json` maps
path -> step; because `/var/lib/oeg` is writable by the unprivileged `oeg`
user, root also checks every entry against the fixed set of paths that step can
install. Pre-existing shared files are backed up under root-owned
`/etc/oeg/owned-orig` and restored on removal.
Files: this file.
Tests: baseline 263 passed.
Next: implement, test, write `scripts/guest-verify.sh`, update TIER2 note.
Questions: to follow with the result.
Not verified: nothing yet run for Round 2.

### 5. 2026-12-16T14:39:05Z

STATUS: DONE (Round 2; questions Q5-Q8 open)
Did: Removing dhcp/dns/snmp/sflow/ntp/routing/ha now runs
`systemctl disable --now <unit>` and then deletes what deploy installed, or
restores the file that was there before. vpn removal terminates the IKE SAs,
removes conf, secrets and certs, and runs `swanctl --load-all --clear`
(charon stays running so a later re-add works). A failed stop keeps the entry
and fails the step, so it retries. A missing daemon binary with the section
still present removes nothing.
Manifest: `<state>/rendered/owned.json`, path -> step, written before each
install. All install paths are recorded, not only `_install_service_config`
ones (frr, keepalived, swanctl and certs bypass it).
Added beyond the spec: (a) root only acts on the fixed paths a step can
install, because `/var/lib/oeg` is writable by the `oeg` user; atomic write,
so a planted symlink is not followed; (b) pre-existing shared files are backed
up to root-owned `/etc/oeg/owned-orig`.
Files: `oeg/deploy.py`; new `tests/test_deploy_manifest.py`; one patch line
block in `tests/test_deploy_coverage.py` setUp; new `scripts/guest-verify.sh`;
`TIER2_PROGRESS.md` "Remaining validation" (also corrected the stale
preflight bullet). No change to render/schema/configd.
Tests: `python3 -m unittest discover -s tests` — 276 passed (263 + 13);
`bash scripts/ci.sh` — exit 0; `python3 scripts/imports.py` —
`NON-STDLIB: none`; compileall clean; vendor grep clean. `guest-verify.sh`:
`bash -n` and the off-guest SKIP path only; shellcheck not installed.
Limitations: (1) removal happens when `oeg-deploy` next runs, not at commit;
(2) files installed by a pre-manifest deploy are unrecorded if the section is
already gone, and if it is still present the old OEG file is backed up as the
"original" and would be restored on removal; (3) removing one tunnel, or
switching certs to PSK, inside a still-present vpn section is not cleaned up;
(4) `image/packages.txt` ships FRR, strongSwan and nftables but not dnsmasq,
snmpd, hsflowd, keepalived or chrony, so those five steps skip on the image.
Questions:
Q5: removal disables the unit as well as stopping it, so the distro unit does
not return on reboot with default config. Options: (a) keep; (b) stop only.
I recommend (a). `disable` on the `chronyd` alias may be refused by systemd;
guest-verify will show it.
Q6: should a commit trigger `oeg-deploy`? Options: (a) a path unit watching
`<state>/current`; (b) keep manual/boot deploy and document it.
Q7: manifest location. Options: (a) keep in `<state>/rendered` with the fixed
path set (the `oeg` user can still drop entries, or add one of those paths);
(b) move to root-owned `/etc/oeg`. I recommend (b).
Q8: is limitation 4 intended, or should the five daemons be added to the image?
Not verified: any real daemon or systemctl call, `--load-all --clear`
unloading removed connections (undocumented upstream), booted guest.

Final-count confirmation 2026-12-16T14:42:37Z: 283 passed, ci.sh exit 0. +7 since entry 5 come from portal changes (api.py, portal_service.py, test_portal.py), not mine.

### 6. 2026-12-16T14:51:02Z

STATUS: DONE — rulings of 2026-12-16T14:48:00Z acknowledged and applied.
Did: Q5: kept `disable --now`. Q6: `.path` recipe written as a TODO in
`scripts/guest-verify.sh`, not implemented; note that
`oeg-deploy.service` has `RemainAfterExit=yes`, so the path unit needs its own
oneshot service. Q7: manifest is now `/etc/oeg/owned.json` (backups already in
`/etc/oeg/owned-orig`); fixed-path check kept; a manifest planted in
`<state>/rendered` is ignored (new test). `/etc/oeg` is root:root 0755 in the
.deb postinst and created by root in `lib-rootfs.sh`. Q8: see below.
Files: `oeg/deploy.py`, `tests/test_deploy_manifest.py`,
`tests/test_deploy_coverage.py`, `tests/test_deploy.py` (two patch lines so
tests never touch the host `/etc`; my Round 1 lane, beyond "deploy.py +
manifest test"), `scripts/guest-verify.sh`, this file.
Tests: `python3 -m unittest discover -s tests` — 285 passed (283 + 1 mine + 1
in `test_ui_contract.py`, not mine); `bash scripts/ci.sh` — exit 0;
`NON-STDLIB: none`; compileall clean.
Next: completion cycle.
Questions:
Q8 (for the packaging lane): `image/packages.txt` lacks `dnsmasq`, `snmpd`,
`hsflowd`, `keepalived`, `chrony`, so their steps skip on the image. To
check before adding (from my knowledge, not verified here): `hsflowd` may not
be in Debian's archive; `chrony` replaces `systemd-timesyncd`, which is
listed; Debian enables these daemons with their default configs on install.
Not verified: any real daemon or systemctl call, booted guest.

Final-count confirmation 2026-12-16T14:54:17Z: 285 passed, unchanged.
