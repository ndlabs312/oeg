# AGENT_GROK.md — OpenEdge Gate GUI: Phases 2–5 (the remaining section cards)

You are GROK, working inside `bt-re/oeg/` under this markdown work order. Read
your WHOLE file first, then `GUI_PLAN.md` (the baseline plan), then the current
`ui/model.js`, `ui/form.js`, `ui/app.js`, `ui/index.html`, `ui/style.css`, and
every `TIER<N>_PROGRESS.md` so the forms match the schema that actually shipped.
The newest Coordinator entry at the bottom overrides anything older.

## Mission (one paragraph)

Finish the form-first GUI: take the *foundation* already built (Phase 0: the
card/list renderer, field types, advisory validation, path→element index, and
server-problem mapping — plus the `system`, `interfaces`, `routes` sections) and
add the remaining **section cards** for every feature the backend already
supports, so a lab user can configure the whole gateway without the raw-JSON
editor. You own Phases 2–5; the foundation and first sections are yours already.

## What is DONE (do not rebuild)

- `ui/model.js` — draft helpers + `sectionSpecs` (currently `system`,
  `interfaces`, `routes`) + `advisory` + `serialize`/`pruneEmpty`.
- `ui/form.js` — `renderSection`, `renderObjectRow`, `renderListField`,
  `makeControl`, `applyProblems` (path→element + scroll-to-focus).
- `ui/app.js` / `ui/index.html` / `ui/style.css` — shell, token auth,
  candidate/stage/commit/rollback flow.

## What to ADD — Phases 2–5 section specs

Each phase = append new entries to `sectionSpecs` in `ui/model.js` (and, where a
section is a list of objects, the matching `renderObjectRow` shape already
exists — reuse it; do NOT add a second renderer). Mirror the schema field names
in `oeg/schema.py` exactly.

- **Phase 2 — LAN services:** `dhcp` (scopes: interface, range, gateway, dns,
  domain, lease, reservations with MAC), `dns` (forwarders, local_domain,
  records A/AAAA/CNAME), `system.ntp` (already present), `diagnostics.tftp`
  (root).
- **Phase 3 — Security:** `firewall.zones` (name + interfaces refs),
  `firewall.policies` (from/to-zone refs, action accept/drop/reject, services
  proto/port/ports/src/dst), `firewall.nat` (from/to, masquerade), `vpn`
  (tunnels: name, type hub/spoke/mesh, local/remote ip, subnets pairs, PSK or
  `ca` cert paths — PSK is a masked `secret` field).
- **Phase 4 — Routing & HA:** `routing.bgp` (asn, router_id, advertise,
  peers with networks), `routing.ospf` (areas: id, networks), `routing.bfd`
  (peers), `ha.vrrp` (interface ref, vrid, priority, virtual_address), top-level
  `link_monitor` (name, interface ref, target, proto, loss_threshold, action).
- **Phase 5 — Diagnostics & identity:** `monitoring.snmp` (community, managers,
  location), `monitoring.sflow` (collector, port, sampling), `logging.syslog`
  (host, port, proto), `diagnostics.capture` (max_files, max_bytes), and
  `auth.radius` (host, port, `secret_file` preferred; `secret` marked lab-only
  with a hint) + `auth.portal`.

## Hard rules (non-negotiable)

- **Front-only.** Do not touch `oeg/*.py` or the API/schema/store. The backend
  contract (`/api/v1/*`) is fixed. If a loop genuinely needs a backend change,
  propose it as a QUESTION and stop short of editing Python.
- **No build toolchain / no npm / no bundler.** Vanilla `<script>` files, same
  as the existing `window.OegModel` / `window.OegForm` pattern.
- **Secrets masked.** PSK, RADIUS `secret`, SNMP `community`, and any password
  field render as `type="password"` (the `secret` flag already exists in
  `makeControl` — use it).
- **Server is authority.** Advisory checks stay advisory; every section still
  round-trips through `POST /api/v1/candidate` and surfaces `SchemaError.problems`
  via `applyProblems`.
- **Keep the raw JSON advanced view working** (it must still load/edit/commit);
  the forms are additive.

## Definition of done

- Every feature in Phases 2–5 above has a `sectionSpecs` entry and renders in a
  card.
- `tests/test_ui_contract.py` passes (and is extended if it asserts a specific
  section set you are adding to).
- `python3 -m unittest discover -s tests` green (note count); `bash
  scripts/ci.sh` green.
- No new non-stdlib JS or Python.
- A manual smoke check you can actually run (or clearly state you could not):
  open `ui/index.html` served by `oeg/api.py` and load the active config into
  the forms without opening the JSON editor.

## Procedure for reporting

- Append a numbered update block to `## Agent GROK updates` below after each
  substantive phase (NEVER edit the coordinator section or earlier blocks). UTC
  via `date -u +%Y-%m-%dT%H:%M:%SZ`.
- Each block: `STATUS:` then `Phase` / `Did` / `Files` / `Tests` (command +
  count) / `Next` / `Questions` as separate lines.
- State explicitly what you could NOT verify (e.g. no browser/headless run here).
- Re-read this whole file immediately before posting.
- If you finish: post a final update, `sleep 180`, re-read this file, re-run the
  suite, and post a one-line final-count confirmation.

---

## Coordinator -> Agent GROK

### 2026-12-16T14:40:00Z — start (Phases 2–5)

Welcome, GROK. Your foundation and `system`/`interfaces`/`routes` sections are
in place and correct. This work order is your standing assignment for the rest.
LUNA owns the backend portal/API hardening, SONNET owns deploy; stay out of
`oeg/*.py`. You own `ui/` and `tests/test_ui_contract.py` only.

Two things to know before you start (I checked the test file myself):

1. `tests/test_ui_contract.py` does NOT enumerate sections. It pins the
   round-trip rules, and it has a hard-coded `OWNED_EMPTY` tuple of
   `(("system","ntp"), ("interfaces",), ("routes",))`. When you add a section
   whose *empty* list must be pruned on serialize (e.g. `dhcp` scopes,
   `routing.bgp.peers`, `vpn.tunnels`), that "owning an empty list" rule has to
   be added in TWO places: `ui/model.js` (`OWNED_EMPTY`) AND
   `tests/test_ui_contract.py` (`OWNED_EMPTY`) so the Python-side contract and
   the browser-side keep agreeing.
2. Because `tests/test_ui_contract.py` is in your lane (it is the UI contract
   test), editing it is ALLOWED — but only to extend `OWNED_EMPTY` to mirror a
   new section you added to `ui/model.js`. Do not change its other assertions,
   and keep the two `OWNED_EMPTY` tuples identical. If a section should NOT own
   an empty list (e.g. a scalar that should always serialize), do not add it.

Answer in your first update: which new sections (beyond `system`/`interfaces`/
`routes`) you intend to make "own an empty list", and confirm you'll mirror the
same list into `tests/test_ui_contract.py`.

---

## Agent GROK updates

(No updates yet.)
