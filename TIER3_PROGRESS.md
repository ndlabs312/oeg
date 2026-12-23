# OpenEdge Gate Tier 3 progress

Updated: 2026-12-16

Tier 3 in `FEATURES.md` / `IMPLEMENTATION_GUIDE.md` is a deliberately-gated set:
three features of very different weight, only one of which is on the near-term
roadmap. This file records what was built, what was explicitly deferred, and
what is closed.

## Status

| Item | Decision | Status |
|---|---|---|
| 3.1 Captive portal / identity / RADIUS | Build as its own scoped work | DONE — RADIUS auth layer, signed sessions, walled-garden decision, API routes, and loopback portal service |
| 3.2 Packet capture + TFTP diagnostics | Build now | DONE |
| 3.3 Deep-inspection / NGFW tier | Do NOT build | CLOSED |

## 3.2 — Packet capture + TFTP (done)

- `oeg/capture.py` — `CaptureManager`: a bounded tcpdump wrapper. Start/status/
  stop with a pid-file state machine, a rotating capture ring (`-C`/`-W`) under
  `<state>/captures`, SIGTERM→SIGKILL shutdown, and stale-pid recovery. No
  shell: capture launch uses an argv list into `subprocess.Popen` only.
- Schema `diagnostics` block: `diagnostics.capture.max_files` (1..100) and
  `max_bytes` (>= 1 MiB), plus `diagnostics.tftp.root` (absolute path).
- TFTP rides the existing dnsmasq renderer: `render.dnsmasq()` emits
  `enable-tftp` + `tftp-root=` when `diagnostics.tftp` is present, so it shares
  the Tier 1 `step_dhcp` install path with no new deploy step.
- API (`oeg/api.py`): `GET /api/v1/capture` (status + file listing),
  `POST /api/v1/capture` (start with interface + optional filter),
  `POST /api/v1/capture/stop`. All token-authed; `CaptureError` maps to 400.
- Tests (`tests/test_tier3.py`, 15 tests): schema bounds, TFTP render, capture
  manager state machine (tcpdump mocked), and API endpoints over a live
  loopback server with capture launch stubbed.
- Example: `diagnostics` added to `examples/tier2_ha.json`.

## 3.1 — Captive portal / RADIUS (done)

Tier 3.1 now has a usable backend portal boundary. The RADIUS client and login
helper authenticate users; the portal service issues signed sessions, exposes
the login/session API, and returns a testable walled-garden decision. The
firewall hook remains the enforcement boundary described below; no firewall
command is hidden inside the HTTP service.

- `oeg/radius.py` — a dependency-free RADIUS client (RFC 2865) in pure stdlib:
  PAP (User-Password with the XOR/padded-MD5 construction) and CHAP
  (RFC 1994), Request/Response Authenticator generation and constant-time
  verification, and explicit Accept/Reject/Challenge/Timeout exception types.
  No third-party RADIUS library, so the `.deb` remains stdlib-only (matching
  `scripts/imports.py` and `packaging/debian/control`).
- CHAP is implemented correctly per RFC 2865 §5.19: the Request Authenticator
  is the CHAP challenge by default (an explicit `challenge` override supports
  the CHAP-Challenge=60 case), and the response is `MD5(chap_id || secret ||
  challenge)` with `CHAP-Password` = chap_id (1 byte) || digest (16 bytes) =
  17 bytes. Verified against an external known vector, not just self-consistency.
- `oeg/portal.py` — the portal login: `resolve_secret` (prefers a 0600
  `secret_file` over inline `secret`, rejects non-private files), `authenticate`
  (PAP), `authenticate_chap`, and `handle_login` (JSON login → accept/reject/
  error). No password is ever logged.
- `oeg/portal_service.py` — `SessionSigner` creates or reads a private session
  key from the state root (or configured absolute `session_secret_file`), then
  signs `username:expiry` with HMAC-SHA256. Tokens are verified with
  `hmac.compare_digest`, expiry checks, and an HttpOnly `oeg_session` cookie.
  `PortalPolicy` models the redirect URL and host/CIDR walled garden.
- API routes: `POST /api/v1/portal/login` is the public login entry point and
  returns a session token plus cookie on RADIUS accept; `GET
  /api/v1/portal/session` validates the cookie; `GET /api/v1/portal/policy`
  returns the allow/redirect decision. All responses use `Cache-Control:
  no-store`.
- `image/overlay/etc/systemd/system/oeg-portal.service` starts the same
  service on `127.0.0.1` with a restricted `oeg` account and state write path.
- Schema `auth` block: `auth.radius` (host, port, secret XOR secret_file,
  nas_identifier) and `auth.portal` (loopback listen/port, redirect URL,
  host/CIDR `walled_garden`, session TTL, and optional private key path).
- Tests (`tests/test_radius.py`, `tests/test_portal.py`): packet encoding, PAP
  obfuscation round-trip, CHAP known-vector, response-authenticator verification,
  fake-server PAP/CHAP round-trips, private session-key permissions, token
  tamper/expiry rejection, walled-garden decisions, API login/session/policy
  routes, and systemd hardening assertions.
- Round 2 hardening adds in-memory source/source+username exponential backoff,
  429/Retry-After responses, one-active-session replacement, logout revocation,
  and user-wide session invalidation; it remains ephemeral and schema-free.

### Deliberate scope decisions (recorded)

- **PAP/MD5 only, no EAP/MSCHAP.** Chosen for lab clarity and interop; the
  module docstring states this is not deployable auth strength. EAP (RFC 3579)
  and RadSec/TLS are out of scope.
- **Backend-only portal boundary.** The service defines and tests the
  redirect/allow decision but does not execute nftables changes. An
  unauthenticated destination whose host is not an exact/subdomain or IP/CIDR
  garden match returns a redirect to the configured portal URL with an encoded
  `next` value; garden destinations are allowed, and a valid session is
  allowed. The later firewall integration must enforce the same decision.
- **No GUI or browser automation.** Grok owns the GUI; this backend returns
  JSON and cookies. A real browser session and a live firewall redirect were
  not exercised in this offline verification.
- **Secret out-of-band by default.** `secret_file` (0600) is the strong form;
  inline `secret` is a lab convenience and is rejected if combined with
  `secret_file`.

## Verification

- `python3 -m unittest discover -s tests` — passed, 283 tests.
- `bash scripts/ci.sh` — passed all steps: 283 tests, examples/render,
  3/3 lab scenarios, image smoke, namespace self-test, package checks, and
  import hygiene.
- `python3 -m compileall -q oeg` — clean.
- `python3 scripts/imports.py` — `NON-STDLIB: none`.
- Portal deliverable scan — no forbidden vendor strings.

## 3.3 — Deep-inspection / NGFW tier (closed)

`proxyd`, `urlfilter`, `wad`, `scanunitd`, `ipsengine`, `dlpfingerprint`,
`dlpfpcache`, `cw_acd`, `wa_cs`/`wa_dbd`.

Closed, per ARCHITECTURE §2.3 and the FEATURES/IMPLEMENTATION guides. This
tier depends on continuously-fresh signature/URL/geo feeds that are, in
FortiGate's case, vendor-cloud-supplied — exactly the dependency this project
exists to avoid. Reopening it requires a written decision and a commitment to
public-only feeds. Not on any roadmap.

## Agent LUNA updates

### 1. 2026-12-16T14:15:13Z

STATUS: DONE
Did: Completed the Tier 3.1 backend portal service around the existing RADIUS
layer: private HMAC session keys/tokens and cookies, host/CIDR walled-garden
policy, public login/session/policy API routes, standalone loopback service,
systemd unit, schema fields, and focused tests. Recorded the firewall boundary
and browser/live-enforcement limits explicitly.
Files: `oeg/portal_service.py`, `oeg/api.py`, `oeg/schema.py`,
`tests/test_portal.py`, `image/overlay/etc/systemd/system/oeg-portal.service`,
and this progress file.
Tests: `python3 -m unittest discover -s tests` — 248 passed; `bash
scripts/ci.sh` — passed; `python3 scripts/imports.py` — `NON-STDLIB: none`;
`python3 -m compileall -q oeg` — clean.
Next: coordinator review/merge; later firewall integration must consume the
documented policy decision if live captive redirection is desired.
Questions: None.
Not verified: an actual browser session, live RADIUS deployment, systemd boot,
and nftables enforcement of the policy decision.
