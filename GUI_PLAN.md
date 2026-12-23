# OpenEdge Gate — User-Friendly GUI Plan (`GUI_PLAN.md`)

Updated: 2026-12-16

A plan to turn the raw-JSON console into a guided, form-first management UI.
The revisioned store and the candidate/commit/rollback workflow stay. Two
small API responses are added so the UI can do its job; the document schema
is not widened.

---

## 0. What this is, and why the previous plan was rewritten

OpenEdge Gate (`oeg/`) is an original, clean-room edge-gateway appliance.
One JSON document describes the gateway. `oeg/schema.py` validates it,
`oeg/store.py` keeps revisions, `oeg/render.py` turns it into nftables / FRR /
strongSwan / dnsmasq / keepalived text, and `oeg/deploy.py` applies that text.
`oeg/api.py` plus the static files in `oeg/ui/` are the management plane.

The UI today is a three-view page (Overview / Configuration / Activity).
Configuration is a `<textarea>` of the whole document. That is correct and
already has token auth, staging, commit, and rollback. It is also the only
way to touch DHCP, DNS, OSPF, VRRP, IPsec, or capture.

The previous draft of this plan said "no backend change" and "derive every
form from a hand-written mirror of schema.py, then map server errors back to
fields by path." Both are wrong against the code that exists:

1. **Server errors have no path.** `SchemaError` joins every problem with
   `"; "` and `api.py` returns that string as `{"error": "..."}`. Several
   problem texts contain a semicolon (`must match '^[a-z0-9]...'; got ...`),
   so the client cannot even split the string back into problems, let alone
   find `interfaces[0].address`. A field-level UI without a problem list is a
   banner with better CSS.

2. **`schema.validate()` writes into the document.** On success it sets
   `doc["_warnings"]`. `store.set_candidate` then persists that object.
   A form that reloads the candidate and posts it back will commit
   `_warnings` into the revision. The editor must strip that key on load and
   never send it. The API should also stop persisting it (see §5).

3. **The API serves exactly four paths:** `/`, `/index.html`, `/style.css`,
   `/app.js`. A new `fields.js` 404s. CSP is
   `default-src 'self'` with no `style-src` exception, so inline style
   attributes and inline event handlers are already blocked. New files must
   be added to that allowlist; behavior stays in external scripts.

4. **The schema is not a form spec.** `routing.bgp.advertise` is rendered by
   `render.frr` and present in `examples/hub.json`, but `validate()` never
   checks it. `logging.flows` is the same shape. `interfaces[].wan` is read
   by `netcfg` and unvalidated. A mirror of `validate()` would hide those
   fields; a mirror of the examples would invent others. The form spec has to
   be written from schema + renderer + examples together, and the drift check
   has to know which source each key came from.

5. **There is no `/api/v1/validate`.** "Inline validation before staging"
   would require either posting a candidate (which replaces the staged one —
   a foot-gun) or duplicating the schema in JavaScript. Neither is
   acceptable. Advisory checks (required, integer range, ip/cidr shape) run
   locally. The authoritative check is a validate call that does not stage.

6. **A five-view information architecture is a navigation rewrite, not a
   usability win.** Interfaces, DHCP, zones, policies, tunnels, peers, and
   monitors are all lists of objects with cross-references (a DHCP scope
   names an interface, a policy names two zones, a VRRP VIP must sit in the
   interface subnet). The useful unit is the section, not the view. One
   Configuration view with a section index beats six near-empty views.

What does not change: token auth on every write, the candidate/commit/rollback
stepper, no framework, no bundler, no npm, secrets stay masked and RADIUS
prefers `secret_file`.

### Reference, not a source

`ARCHITECTURE_7412.md` records the FortiOS management plane as a static GUI
plus REST plus a config-generated server include, and maps our UI to that
role only. OPNsense (the 26.7 ISO in `~/Downloads`) uses the same shape: a
left menu grouped by function (Lobby, Interfaces, Firewall, VPN, Services,
System), a per-page form, and an apply step that is separate from editing.
Those are the workflow ideas worth keeping.

They are not a source. No vendor menu label, icon, color, string, or file is
copied. Our section names stay the schema's names (Interfaces, Routes, DHCP,
Firewall, VPN, Routing, Diagnostics), and the apply step stays the
candidate/commit stepper this gateway already has. The OPNsense ISO was not
mounted for this pass; the menu grouping is the well-known layout, and
nothing in the implementation depends on a file inside that ISO.

---

## 1. Who it is for

- **Lab operator.** Sets up a gateway from scratch and gets a human-readable
  reason when a field is wrong, next to that field, before anything is staged.
- **Student.** Opens one section (BGP, DHCP, IPsec) and sees the fields that
  section actually has, with a one-line description and a starter row.
- **Reviewer.** Reads the committed config as labeled rows, and can still open
  the exact JSON the gateway stored.

Success: a first-time user can set hostname, WAN/LAN addresses, a default
route, one DHCP scope, one policy, and one IPsec tunnel without hand-writing
JSON, and a server rejection lands on the field that caused it.

---

## 2. Principles

1. **The server remains the authority.** Client checks are advisory and only
   cover shape (required, type, range, ip/cidr/mac). They never claim a
   document is valid.
2. **Errors are data, not a sentence.** The API returns
   `{"error": "...", "problems": ["interfaces[0].address: ...", ...]}`.
   The client parses the path prefix (everything before the first `": "`)
   and scrolls to the control that owns that path. Unparsed problems stay in
   the banner. Do not split on `"; "`.
3. **Round-trip the document, do not rebuild it.** The form loads the
   candidate if one is staged, otherwise the committed config, and edits that
   object in place. Keys the form does not understand (`logging.flows`, a
   future field) are preserved and shown in the Advanced JSON view. `_warnings`
   is stripped on load and on serialize.
4. **One section component, many sections.** Lists of objects share one
   renderer: add, remove, reorder, inline edit. A modal hides the cross-field
   context (the other interfaces, the zone list) that makes the error
   understandable.
5. **Secrets are write-only.** `vpn.tunnels[].psk`, `auth.radius.secret`, and
   `monitoring.snmp.community` render as `type=password` with autocomplete off.
   RADIUS defaults the operator to `secret_file`. The form never copies a
   secret into a `title`, placeholder, or status string.
6. **No toolchain.** Vanilla HTML/CSS/JS. New static files are allowlisted in
   `api.py`. No inline handlers, no inline style attributes.

---

## 3. Information architecture

Keep the sidebar shell, the token field, and the status banner. Replace the
three views with four:

1. **Overview.** Revision, hostname, interface and route counts, plus one card
   per section that is either "not set" or a one-line summary
   ("2 scopes", "OSPF 1 area", "capture idle"). Each card jumps to its section.
2. **Setup.** A short wizard that writes into the same draft: hostname, one
   WAN interface, one LAN interface, addresses, a default route, and an
   optional "add a DHCP scope for this LAN". It is not a second document.
3. **Configure.** The working view. A sticky section index on the left of the
   content area, one card per section:
   - System (hostname, timezone, NTP)
   - Interfaces
   - Routes
   - DHCP scopes and reservations
   - DNS forwarders, domain, records
   - Zones, policies, NAT
   - IPsec CA and tunnels
   - BGP, OSPF, BFD
   - VRRP, link monitors
   - Monitoring (SNMP, sFlow)
   - Diagnostics (capture limits, TFTP root, live capture start/stop)
   - Auth (RADIUS, portal listen)
   - Logging
4. **Advanced.** The existing textarea, import, and "load active", kept for
   reviewers and for keys the form does not model. Editing it marks the draft
   dirty. Switching back to Configure re-parses and discards the form's
   in-memory copy only after confirm.

Activity is not its own view. The journal is a panel at the bottom of
Overview, and rollback stays in the stepper (below), where the decision to
roll back is actually made.

The stepper is global, pinned under the top bar on Configure and Advanced:

    draft  →  Check  →  Stage  →  Commit
              (no write)  (candidate)  (note)

Rollback sits beside Commit, disabled until a revision exists. A dirty draft
disables Commit until the draft is staged, so the operator cannot commit a
candidate their editor no longer shows.

---

## 4. The form model

`ui/model.js` owns the draft. It exports, as globals (no bundler, classic
scripts in order):

- `emptyDocument()` — the smallest document `validate()` accepts shape for:
  hostname plus one interface. Not posted until the operator fills it.
- `loadDocument(doc)` — deep copy, delete `_warnings`, keep unknown keys.
- `serialize(draft)` — deep copy, delete `_warnings`, drop empty optional
  sections so an untouched card does not emit `"dhcp": {"scopes": []}`.
- `sectionSpecs` — the field spec in §4.1.

`ui/form.js` renders a section spec into a card, tracks
`path → element`, and paints problems. `ui/app.js` does routing, the stepper,
and the capture panel.

### 4.1 Field spec

Each field is `{path, type, label, help, required, options, min, max, secret}`.
Types: `text`, `name` (the schema's name regex, checked locally), `hostname`,
`integer`, `ip`, `cidr`, `mac`, `select`, `password`, `path`. Lists of
scalars (`system.ntp`, `dns.forwarders`, `routing.bgp.advertise`) are a
repeating single field, not a fake object.

Cross-references are selects filled from the draft, not free text:

- DHCP scope `interface`, route `iface`, VRRP `interface`, link-monitor
  `interface` — interface names.
- Zone `interfaces` — interface names, multi-select.
- Policy and NAT `from` / `to` — zone names.
- Policy services — a small sub-form: proto (tcp/udp/icmp/any), one port or a
  port list, optional src, optional dst.

`routing.bgp.advertise` and `logging.flows` are in the spec because the
renderer reads them, with a comment that schema does not constrain them yet.
The form still edits and preserves them. `interfaces[].wan` is a checkbox,
because `netcfg` treats it as "this WAN is DHCP" together with `0.0.0.0`.

### 4.2 Path mapping

Server problems look like `interfaces[2].address: not an IP address: 'nope'`
or `firewall.policies[0].from: unknown zone 'nope'`. The mapper takes the
substring before the first `": "` and walks it (`interfaces`, `2`, `address`).
Each control sets `data-path`. A problem whose path is a missing index scrolls
to the list and highlights the card. A problem with no `": "` stays in the
banner only.

This is best-effort by design. The banner always shows the full problem list,
so a mapping miss degrades to today's behavior instead of hiding the error.

### 4.3 What the client checks, and what it refuses to check

Local, on input: required, integer range, IPv4/IPv6 shape, CIDR shape, MAC
shape, hostname shape, name shape. These light the field border. They do not
enable Stage.

Not local, because the rules are in Python and re-implementing them would
drift: address family agreement, "range inside interface subnet", VRRP VIP
inside the interface subnet, duplicate names, unknown zone references. Those
come back from Check / Stage and land on the field through §4.2.

---

## 5. API additions (small, and the reason they exist)

The document schema, store layout, and commit/rollback semantics do not change.

1. **`problems` on every 400.** `Handler.reply` is unchanged. The `except`
   block in `dispatch` adds `"problems": list(exc.problems)` when the
   exception has that attribute (`SchemaError` does). `ValueError` and
   `StoreError` stay a single `error` string. Existing clients that only read
   `error` keep working.

2. **`POST /api/v1/validate`.** Body is the document. Response is
   `{"valid": true, "warnings": [...]}` or 400 with `problems`. It calls
   `schema.validate` on a copy and writes nothing. This is what the Check
   button calls. Staging remains `POST /api/v1/candidate`, and it is the only
   call that replaces the candidate.

3. **Do not persist `_warnings`.** `schema.validate` may keep annotating its
   input — `bootstrap.py` already depends on that, and changing it would break
   a caller this plan does not own. `store.set_candidate` and
   `store._commit_locked` drop `_warnings` from the object they serialize.
   Revisions already on disk that contain it still load; the UI strips it.

4. **Static allowlist.** Add `/model.js` and `/form.js` next to `/app.js`.
   Same CSP, same no-store. The allowlist is checked before auth, so an
   unknown path falls through to the token check and comes back 401, not 404.
   Do not "fix" that into a 404; it would tell an unauthenticated caller which
   paths exist.

No new auth scheme, no cookies, no CORS change. Token still gates every API
path; static files stay unauthenticated, as they are now.

---

## 6. Delivery order

Each phase ships on its own and leaves the suite green. Phase 0 is the one
that makes the rest cheap; the later phases are section specs plus wiring,
not new architecture.

### Phase 0 — contract and shell

- API: `problems` on 400, `POST /api/v1/validate`, strip `_warnings` on write,
  allowlist the two new scripts.
- `model.js`: load / serialize / strip, empty document, section spec for
  System, Interfaces, Routes only.
- `form.js`: card renderer, path index, problem painter.
- `app.js`: four views, stepper (Check, Stage, Commit, Rollback), Advanced
  textarea preserved.
- Tests: `tests/test_api.py` gains validate-does-not-stage,
  problems-is-a-list, and warnings-not-persisted. `tests/test_ui_model.py`
  loads `model.js` with the stdlib `node` only if present, otherwise skips;
  the same assertions are also expressed in Python against the JSON fixture
  the model emits, so CI without node still pins the strip/`_warnings`
  behavior via the API test.

Done when: an interface row added in the form survives Check and Stage, a
bad address comes back on that row, and the staged file has no `_warnings`.

### Phase 1 — Setup wizard

- Hostname, WAN, LAN, addresses, default route, optional DHCP scope, written
  into the same draft. Re-running the wizard updates those objects instead of
  appending duplicates (match on interface name).

### Phase 2 — LAN services

- DHCP scopes with reservations, DNS forwarders / domain / records, NTP
  already covered in Phase 0, TFTP root.

### Phase 3 — Security

- Zones with a member picker, policies with the service sub-form, NAT
  masquerade, IPsec CA paths and tunnels. PSK is write-only. A tunnel with
  neither PSK nor CA shows the server problem on the tunnel card.

### Phase 4 — Routing and HA

- BGP peers and advertise, OSPF areas, BFD peers, VRRP, link monitors.
  Interface and zone selects refresh when those lists change.

### Phase 5 — Diagnostics and identity

- SNMP community (masked), sFlow, syslog sinks.
- Capture panel: interface select, filter, start, stop, file list from
  `GET /api/v1/capture`. This talks to the capture endpoints directly; it is
  not part of the draft.
- RADIUS: host, port, nas_identifier, secret_file shown first, secret behind
  a "lab only" disclosure. Portal listen is a read-only note that this
  release accepts `127.0.0.1` only.

### Phase 6 — Overview and polish

- Overview cards from the draft plus capture status.
- Per-section "add example row" that inserts a valid starter object.
- `color-scheme: dark` token block beside the existing light tokens.
- Keyboard: the stepper is a real set of buttons, list rows are reachable,
  errors move focus to the first bad field.

---

## 7. Tests

- `tests/test_api.py`: validate does not create a candidate; a schema failure
  returns `problems` as a list whose join equals `error`; a staged document's
  on-disk JSON has no `_warnings` key; `/model.js` and `/form.js` return 200
  with no token; an unknown path stays 401, because the allowlist is checked
  before auth and a 404 would confirm the path exists.
- `tests/test_ui_contract.py`: for each example in `examples/*.json` that is a
  single document (not a scenario), run the serialize rules in Python
  (strip `_warnings`, drop empty optional sections) and assert
  `schema.validate` still accepts the result. This pins the part of the form
  contract that can be pinned without a browser. It does not pretend to be a
  browser test.
- No new dependency. `python3 scripts/imports.py` stays `NON-STDLIB: none`.

A browser smoke (token, wizard, stage, commit, rollback, capture start/stop)
needs a running guest. It is not claimed done from this tree.

---

## 8. Out of scope

- Rewriting the schema as JSON Schema, or generating the form from it.
- A bundler, TypeScript, React, or any package install.
- Session cookies, RBAC, or persistent login.
- The captive-portal redirect page (tracked in `TIER3_PROGRESS.md`; it is a
  backend feature).
- Validating `routing.bgp.advertise` and `logging.flows` inside `schema.py`.
  The form preserves them. Tightening the schema is a separate change with its
  own tests, and this plan does not smuggle it in.

---

## 10. Progress

Phase 0 is implemented and exercised, not just written.

- `oeg/api.py`: `POST /api/v1/validate` checks a copy and writes nothing;
  400 responses carry `problems` when the exception has that list; `/model.js`
  and `/form.js` are on the static allowlist.
- `oeg/store.py`: `_persistable` drops `_warnings` from the bytes written for a
  candidate and a revision. The object handed to the apply callback is
  unchanged, which is what `bootstrap.py` and the store tests rely on.
- `oeg/ui/`: Overview, Setup, Configure, Advanced. Configure renders System,
  Interfaces, and Routes from `ui/model.js`, with add/remove/reorder, advisory
  checks, and server problems mapped onto `data-path`. Setup writes hostname,
  wan1, lan1, and a default route into the same draft. Advanced keeps the JSON
  editor for keys the form does not model.
- Tests: `tests/test_api.py` (validate does not stage, problems list,
  warnings not persisted, new assets served), `tests/test_ui_contract.py`
  (examples round-trip, empty owned lists dropped, unknown keys kept).
  `tests/test_oeg.py` now asserts the stored candidate omits `_warnings`.
  Full suite: 238 tests, OK. `node --check` on the three scripts, clean.

Browser smoke, against a local `Server` on 127.0.0.1:8765 with token
`secret`, not against a guest: connect, add an interface, Check
("Nothing was staged"), Stage. The staged file was exactly the interface plus
system, with no `_warnings`. Setting the address to `nope` and staging again
put `interfaces[0].address: not an IP address: 'nope'` on that input, added
the `invalid server` class, and moved focus to it.

Not done: DHCP, DNS, firewall, VPN, routing, HA, monitoring, diagnostics,
RADIUS (Phases 2–5), and the overview/dark-mode polish (Phase 6). No guest
boot was run.

---

## 9. Risks

- **Path parsing is best-effort.** Mitigated by always printing the full
  `problems` list in the banner. A miss is today's behavior, not a lost error.
- **Unknown keys.** Mitigated by editing the loaded object in place and
  round-tripping keys the spec does not model. The Advanced view shows the
  exact serialized document before Stage.
- **`_warnings` leaks back in.** Mitigated twice: stripped on serialize, and
  stripped again in `store` before the write. The API test asserts the file.
- **Scope.** A new section is a spec entry plus a card. It is not a new view,
  a new endpoint, or a new validation path. Review rejects anything else.
