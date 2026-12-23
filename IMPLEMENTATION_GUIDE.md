# OpenEdge Gate — Implementation guide (Tier 1 / 2 / 3)

Step-by-step instructions for building the features in [`FEATURES.md`](FEATURES.md).
Each feature follows the existing shape in this repo, so read the referenced
files before starting: a renderer in `oeg/render.py`, a deploy step in
`oeg/deploy.py`, validation in `oeg/schema.py`, tests in `tests/`, and an
example document in `examples/`.

Ground rules (already established in this codebase — do not regress them):

- **Renderers never execute.** `oeg/render.py` produces text; `oeg/deploy.py`
  is the only thing that runs commands, and even it plans first (`--print-plan`
  is the default).
- **Skip vs fail in deploy.** A missing tool is a `SKIP`; a tool that is
  present but rejects the config is a `FAIL` that makes `systemctl --failed`
  surface it. Preserve this contract in every new `step_*`.
- **Schema errors report all problems at once** via `schema.SchemaError`,
  using the existing `_ip`, `_network`, `_port`, `_list_of`, `_object` helpers
  and the family-check pattern used by `routes` and `vpn.tunnels`.
- **No external runtime dependencies** for the Python daemon. dnsmasq, chrony,
  snmpd, keepalived etc. are *system* tools discovered at deploy time via
  `shutil.which`, exactly like `nft`, `vtysh`, and `swanctl` today.
- **One renderer per subsystem**, one `step_*` per subsystem, one schema
  section per subsystem. When dnsmasq backs more than one feature they share
  *one* renderer and *one* step, not three.

---

## Tier 1 — DHCP, DNS, counters/SNMP/sFlow, NTP

### 1.1 DHCP server + router advertisement

Reference: `dhcpd`, `dhcp6s`, `dhcp6r`, `radvd`. Platform: **dnsmasq**.

#### 1.1.1 Schema — add a `dhcp` section

In `oeg/schema.py`, add validation under a new top-level `dhcp` key. Design:

```json
"dhcp": {
  "scopes": [
    {
      "interface": "lan1",
      "range": ["192.168.10.100", "192.168.10.200"],
      "gateway": "192.168.10.1",
      "dns": ["192.168.10.1"],
      "domain": "lab",
      "lease": "12h",
      "reservations": [
        {"mac": "52:54:00:ab:cd:ef", "address": "192.168.10.10"}
      ]
    }
  ]
}
```

Rules to enforce (reuse the helpers):

- `_object(doc.get("dhcp"), "dhcp", problems)` — the section is optional.
- Each scope is an object at `dhcp.scopes[i]`.
- `interface` (`_name` + must be a member of `iface_names`, same as `routes[]`
  and `firewall.zones[].interfaces` do today).
- `range` is a 2-list of `_ip` values in the **same family**, and both must lie
  inside the referenced interface's subnet (`iface address/prefix`). Compute
  the network with `ipaddress.ip_network(f"{addr}/{prefix}", strict=False)` and
  check `ip in network`; mismatch → problem.
- `gateway` is a `_ip` in the same family; optional for IPv6 (SLAAC/RDNSS), but
  require it for IPv4 scopes.
- `dns` is a list of `_ip`; `domain` is a bare string (no validation beyond
  "is a string").
- `lease` — accept either an integer (seconds) or a string dnsmasq understands
  (`"12h"`, `"30m"`, `"infinite"`); validate the string against
  `^[0-9]+[smhdw]?$|^infinite$`.
- `reservations[i]` — `mac` validated against a MAC regex
  (`^([0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}$`), `address` a `_ip` inside the range
  or subnet.

Add a `problems.append(...)` warning (not error) if a scope's `range` overlaps
another scope on the same interface — mirror the existing `_warnings` idiom.

#### 1.1.2 Renderer — `render.dnsmasq(doc)`

Add to `oeg/render.py`. Return `None` when there is no `dhcp` section (and no
`dns` section — see 1.2), so `apply_config` skips writing a file. Shape:

```
# Emitted by oeg; do not edit. Managed by oeg-deploy.
domain-needed
bogus-priv
# per scope:
dhcp-range=tag:lan1,192.168.10.100,192.168.10.200,12h
dhcp-option=tag:lan1,option:router,192.168.10.1
dhcp-option=tag:lan1,option:dns-server,192.168.10.1
dhcp-host=52:54:00:ab:cd:ef,192.168.10.10
# interface binding:
interface=eth0
```

Key decisions to document in the function docstring:

- Use the interface **device** (not the OEG interface *name*) in `interface=`;
  resolve it the way `render.nftables()` already maps names→devices via
  `doc["interfaces"]`.
- Use a per-scope `tag:` so an interface with VLANs or multiple scopes does not
  leak options across scopes. Bind each scope's options to `tag:<iface-name>`.
- IPv6: `enable-ra` plus `dhcp-range=::,constructor:<device>,ra-stateless`
  (SLAAC) or `ra-names,ra-stateless`; RDNSS via `dhcp-option=option6:dns-server`.
  Do **not** emit IPv4 `option:router` for an IPv6 scope.

#### 1.1.3 Deploy step — `step_dhcp`

In `oeg/deploy.py`, mirror `step_firewall`/`step_frr` exactly:

- A module constant like `DNSMASQ_DIR = Path("/etc/dnsmasq.d")` and
  `DNSMASQ_CONF = DNSMASQ_DIR / "oeg.conf"`.
- `if not shutil.which("dnsmasq"): return "dhcp: dnsmasq not installed (skip)"`.
- `if not (state / "rendered" / "dnsmasq.conf").is_file(): skip` (symmetric
  with `step_firewall`).
- Apply: write the rendered file into `DNSMASQ_DIR`, `chown root:root`,
  `chmod 0o644`, then `systemctl restart dnsmasq` (guarded by
  `shutil.which("systemctl")`, as `step_frr` does).
- Register `"dhcp"` in the `STEPS` tuple and add a `record("dhcp", ...)` line
  in `deploy()`. Return a count of scopes in the detail string.

#### 1.1.4 Wire into `configd.apply_config`

Add `"dnsmasq.conf": render.dnsmasq(doc)` to the `configs` mapping in
`oeg/configd.py`. The existing `apply_config` already handles `is not None` →
write / `is None` → `unlink` + "no DHCP/DNS configured", so no new logic is
needed there. Do **not** add a separate syntax checker for dnsmasq in this
tier (there is no clean `--check` mode; deploy-idempotency tests cover it).

#### 1.1.5 Tests

- In `tests/test_oeg.py`, a `RenderTests` case: build a doc with a `dhcp`
  block, assert `render.dnsmasq(doc)` contains the `dhcp-range=`, `interface=`,
  and `dhcp-host=` lines, and that `render.dnsmasq(doc-without-dhcp) is None`.
- Schema cases: valid scope accepted; range outside the interface subnet is a
  problem; IPv4/IPv6 family mismatch in range is a problem; bad MAC rejected.
- In `tests/test_deploy.py`, add `dnsmasq` to the `tools` set, `DNSMASQ_DIR`
  patched into `self.tmp`, and assert apply writes the file, restarts the unit,
  and that a missing `dnsmasq` tool yields `SKIP`.

#### 1.1.6 Example

Extend one scenario file (or add `examples/scenario_lan_services.json`) with a
`dhcp` block on the LAN interface. The `scenario_*.json` test in
`tests/test_scenarios.py` will automatically validate + render it if it
follows the existing node shape.

---

### 1.2 DNS resolver / forwarder / proxy

Reference: `dnsproxy`, `ddnscd`. Same platform as 1.1 (**dnsmasq**), so this is
an extension of `render.dnsmasq()`, *not* a separate renderer.

#### 1.2.1 Schema — add a `dns` section

```json
"dns": {
  "forwarders": ["1.1.1.1", "8.8.8.8"],
  "local_domain": "lab",
  "records": [
    {"name": "printer", "type": "A",    "value": "192.168.10.50"},
    {"name": "mail",    "type": "CNAME", "value": "oeg.lab"}
  ]
}
```

- `forwarders` — list of `_ip` (IPv4 or IPv6).
- `local_domain` — bare string, validated with a light hostname/domain regex.
- `records[i]` — `name` is a bare hostname (no dots, regex
  `^[a-z0-9]([a-z0-9-]*[a-z0-9])?$`), `type` in `("A", "AAAA", "CNAME")`,
  `value` validated by family: `A` → IPv4, `AAAA` → IPv6, `CNAME` → non-empty
  string.

#### 1.2.2 Renderer — extend `render.dnsmasq(doc)`

Emit, when `dns` is present:

```
server=1.1.1.1
server=8.8.8.8
domain=lab
local=/lab/
address=/printer.lab/192.168.10.50
cname=mail.lab,oeg.lab
```

Keep the 1.1 DHCP output too when both sections are present; the function
returns `None` only when **neither** `dhcp` nor `dns` is configured.

#### 1.2.3–1.2.6

Deploy step, configd wiring, tests, and example are identical in shape to 1.1
(the single `dnsmasq.conf` already covers both). Rename the step's SKIP/return
strings to mention DNS where appropriate, and update the detail line to report
scope count + resolver presence.

---

### 1.3 SNMP + nftables counters + sFlow export

Reference: `snmpd`, `sflowd`.

This is two independent pieces; land them separately.

#### 1.3a Per-policy nftables counters

In `render.nftables()` (`oeg/render.py`), add `counter` to the forward-chain
policy lines (and the input allow rules) so drops and flows are countable:

```
# before
iifname @zone_lan oifname @zone_wan tcp dport { 80, 443 } accept
# after
iifname @zone_lan oifname @zone_wan counter tcp dport { 80, 443 } accept
```

Also add a `counter` to the final implicit-drop (`policy drop` is per-chain;
add an explicit `counter drop` rule as the last forward rule, or annotate the
`ct state established,related` line). Guard: this changes the existing
`test_nft_syntax_shape` assertions, so update those to the counter-bearing
form. A namespace selftest (`oeg/selftest.py`) or labcheck run confirms `nft -c`
still accepts it.

#### 1.3b Schema — add a `monitoring` section

```json
"monitoring": {
  "snmp": {
    "community": "public",
    "location": "rack-1",
    "managers": ["192.168.10.20"]
  },
  "sflow": {"collector": "172.27.1.17", "port": 6343, "sampling": 1024}
}
```

- `snmp.community` — non-empty string.
- `snmp.managers` — list of `_ip`/`_network` (accept both; source restriction).
- `sflow.collector` — `_ip`; `sflow.port` — `_port`; `sflow.sampling` — int in
  `1..65535`.

#### 1.3c Renderers — `render.snmp(doc)` and `render.sflow(doc)`

- `render.snmp` → `snmpd.conf`-style output (`rocommunity <community> <prefix>`,
  `syslocation`). Return `None` when `monitoring.snmp` absent.
- `render.sflow` → an sFlow agent config (pick `hsflowd` and document it, or
  emit a `host-sflow`-style config). Return `None` when `monitoring.sflow`
  absent.

Both follow the `render.nftables()` conventions: plain text, deterministic
order, `None` when not configured.

#### 1.3d Deploy — `step_snmp` and `step_sflow`

Mirror the skip/apply pattern. snmpd lives at `/etc/snmp/snmpd.conf`;
sFlow agent config at its distribution path. Register in `STEPS` as
`"snmp"` and `"sflow"`. Wire `render*` names into `configd.apply_config`'s
`configs` mapping.

#### 1.3e Tests + example

- Render tests: counter keyword present on policy lines; `render.snmp`/`render.sflow`
  return `None` without the section; correct `rocommunity` line.
- Deploy tests: missing `snmpd`/`hsflowd` → SKIP; present → file written + unit
  restarted.
- Add `monitoring` to one example.

---

### 1.4 NTP source

Reference: `ntpd`, `ptpd`. Platform: **chrony**.

#### 1.4.1 Schema — `system.ntp`

Extend `system` validation: `system.ntp` is a list of `_ip` (or hostnames —
accept both; if a string is not a valid IP, treat it as a hostname). Optional.

#### 1.4.2 Renderer — `render.chrony(doc)`

``` 
server 1.1.1.1 iburst
server time.google.com iburst
driftfile /var/lib/chrony/drift
```

`None` when no `system.ntp`.

#### 1.4.3 Deploy — `step_ntp`

Write to `/etc/chrony/chrony.conf`, `systemctl restart chronyd`. Register
`"ntp"` in `STEPS`.

#### 1.4.4 Tests + example

Render shape test; deploy skip/apply test; add `"ntp": [...]` to an example's
`system` block.

---

## Tier 2 — link monitoring, VRRP/HA, OSPF/BFD, certificate IPsec

These add a running agent or a second subsystem, so each has a "new component"
note beyond renderer + step.

### 2.1 Link monitoring + policy routing (SD-WAN shaped)

Reference: `lnkmtd`, `lnkmt_passive`, `sla_probe`, `route_tag`.

#### 2.1.1 Schema — `link-monitor`

```json
"link_monitor": [
  {
    "name": "wan-uptime",
    "interface": "wan1",
    "target": "8.8.8.8",
    "proto": "icmp",
    "interval": "5s",
    "loss_threshold": 10,
    "action": {"drop": "wan1"}   # policy: route traffic away when failing
  }
]
```

- `name` via `_name`; `interface` must be in `iface_names`; `target` is `_ip`
  (or hostname); `proto` in `("icmp", "tcp", "udp")`; `interval` a duration
  string like 1.1's lease; `loss_threshold` an int `0..100`.
- `action` describes what to do on degradation (drop the interface from
  routing, or shift a mark/weight). Keep the shape minimal and document it.

#### 2.1.2 New component — `oeg/linkd.py`

A small probe loop (threaded or timer-driven) that:
- pings/dials each `link_monitor` target on schedule;
- on threshold breach, marks the interface down via the same `route_tag`
  mechanism FRR exposes, or flushes iproute2 routes through that device;
- writes current link state to `<state>/rendered/link-state.json` so the API /
  `show` can report it.

This is the first *long-running* OEG daemon beyond the config store; model its
unit file on `oeg-deploy.service` and give it least privilege (only the cap it
needs to add/remove routes).

#### 2.1.3 Renderer

No native config file (this is behavior, not a static config); instead emit an
FRR `ip protocol/route-map` or an iproute2 ruleset via the existing `frr`/
netcfg output path. Keep the `linkd` state as the source of truth and render
only the resulting policy.

#### 2.1.4 Tests

Unit-test the threshold/state machine independently (feed fake probe results,
assert state flips and route commands). Integration is a lab question —
record it in the scenario `expect` as a mechanism, not a unit assertion.

---

### 2.2 VRRP / HA redundancy

Reference: `vrrpd`, `hatalk`, `hasync`, `harelay`, `hamonitord`.
Platform: **keepalived** (or FRR's VRRP; pick one and document it).

#### Schema

```json
"ha": {
  "vrrp": [
    {
      "interface": "lan1",
      "vrid": 10,
      "priority": 100,
      "virtual_address": "192.168.10.1"
    }
  ]
}
```

Validate `vrid` (`1..255`), `priority` (`1..255`), `virtual_address` a `_ip`
inside the interface subnet, `interface` in `iface_names`.

#### Renderer

`render.keepalived(doc)` → `vrrp_instance` / `vrrp_sync_group` config.
`None` when no `ha.vrrp`.

#### Deploy

`step_ha`: write to `/etc/keepalived/keepalived.conf`, `systemctl restart
keepalived`. Register `"ha"`.

#### Tests + example

Render shape, schema validation, deploy skip/apply; add a `ha` block to a
two-node example and assert the planner still converges.

---

### 2.3 OSPF + BFD

Reference: `ospfd`, `ospf6d`, `bfdd`. Platform: **FRR** (already in use).

#### 2.3.1 Schema — extend `routing`

```json
"routing": {
  "bgp": {...},
  "ospf": {"areas": [{"id": "0.0.0.0", "networks": ["172.27.0.0/16"]}]},
  "bfd": {"peers": [{"address": "10.0.0.1"}]}
}
```

- `ospf.areas[i]` — `id` is an IPv4 address (area id), `networks` a list of
  `_network` (v4 for OSPFv2, v6 for OSPFv3 — validate family like `routes`).
- `bfd.peers[i].address` — `_ip`.

#### 2.3.2 Renderer — extend `render.frr(doc)`

Emit `router ospf` (v4) and/or `ipv6 router ospf6` (v6) stanzas, and a `bfd`
peer block, alongside the existing `router bgp`. Return `None` only when
*none* of bgp/ospf/bfd are configured (update the current "no BGP" guard to
"no routing protocols").

#### 2.3.3 Deploy — extend `step_frr`

`_enable_frr_daemons(("bgpd",))` becomes data-driven: enable `bgpd` when bgp,
`ospfd`/`ospf6d` when ospf, `bfdd` when bfd. Everything else (write conf,
`chown frr:frr`, `chmod 0o640`, `systemctl restart frr`) is unchanged.

#### 2.3.4 Tests + example

Extend `test_oeg.py::RenderTests.test_frr_*` for the ospf/bfd stanzas; update
the deploy test's `daemons` fixture to include `ospfd=no`/`bfdd=no` and assert
they flip to `yes`. Add `ospf` to a scenario and verify `labcheck` still passes.

---

### 2.4 Certificate-based IPsec (finish the PKI loop)

Reference: `ikecryptd`, `iked`, `fips_self_test`. Platform: **strongSwan**
(already in use).

#### 2.4.1 Schema

The `vpn.ca` object already exists. Extend it to carry the material paths (or
leave paths out of config and fix them by convention — document the choice):

```json
"vpn": {
  "ca": {"name": "oeg-lab",
         "cert": "/etc/oeg/pki/oeg-ca.crt",
         "node_cert": "/etc/oeg/pki/node.crt",
         "node_key": "/etc/oeg/pki/node.key"}
}
```

Validate each path is a string; do **not** require the file to exist at schema
time (it may be provisioned at first boot).

#### 2.4.2 Renderer — extend `render.strongswan(doc)`

When `vpn.ca` is set, emit `auth = pubkey` instead of `auth = psk`, and add the
`private`/`certs`/`ca` sections pointing at the paths (swanctl `.conf` schema).
Gate on the presence of `ca.cert`/`node_cert`/`node_key`; if `ca` has only a
`name` (no paths), fall back to psk with a warning rather than rendering a
broken cert config.

#### 2.4.3 Deploy — extend `step_vpn` / `_swanctl_secrets`

`_swanctl_secrets` currently writes PSKs; make it conditional — no `secrets`
block when a tunnel is cert-authed. Add a CA-bootstrap responsibility note:
`step_vpn` copies the CA/node certs from a seed location into
`/etc/swanctl/x509ca`, `x509`, `private/` with `0600` on the key, mirroring the
existing PSK handling.

#### 2.4.4 Tests + example

Render test: cert-authed tunnel emits `auth = pubkey` and no PSK; psk tunnel
unchanged. Deploy test: no secrets file written when all tunnels use the CA.
Add a cert-based tunnel to an example and assert the PSK-pairing test
(`test_tunnel_psk_pairs_agree`) still holds or is correctly skipped for pubkey
tunnels.

---

## Tier 3 — larger / opinionated (flag before building)

Each of these is a project in itself. Do **not** start one without an explicit
decision recorded (ideally in `NEXT_STEPS.md` or a new ADR-style note); the
instructions below are scoping sketches, not work plans.

### 3.1 Captive portal / identity / RADIUS

Reference: `radiusd`, `radius-das`, `fssod`, `clearpass`, `fcnacd`.

- New schema `auth` section: `radius` (server, secret, NAS id), `captive_portal`
  (enable, walled-garden list, redirect URL).
- New subsystem: a RADIUS **client** (freeradius client library or a minimal
  PAP client) plus a portal responder served by `oeg/api.py` or a separate
  small service.
- Security caution: this is the first feature that handles end-user
  authentication on the edge. Model it as a standalone daemon, least-privilege,
  with the same candidate/commit discipline. Do not store RADIUS secrets in the
  committed config in cleartext — use the same secrets-file pattern as
  `_swanctl_secrets` (0600, out-of-band).
- Only for a NAC-style lab. Not on the near-term roadmap.

### 3.2 Packet capture / live diagnostics

Reference: `snifferd`, `httpsnifferd`, `tftp`.

- API/CLI surface: `start/stop capture` over `oeg/api.py` (token-authed),
  backed by `tcpdump`/`tshark` with a bounded file ring in `<state>/captures/`.
- Optional TFTP server for config/log collection (`dnsmasq --enable-tftp`
  already supports this; it can ride the 1.1/1.2 renderer).
- Modest individually; mostly API/UI. Gate the capture endpoints behind the
  existing token auth and a per-request size cap (the `MAX_BODY` pattern in
  `api.py`).

### 3.3 Deep-inspection / NGFW tier — do NOT build soon (explicit)

Reference: `proxyd`, `urlfilter`, `wad`, `scanunitd`, `ipsengine`,
`dlpfingerprint`, `dlpfpcache`, `cw_acd`, `wa_cs`/`wa_dbd`.

- Full proxy, URL filtering, IPS, AV, DLP, WAF. Largest FortiGate subsystem and
  the hardest to do clean-room: it depends on continuously-fresh signature/URL/
  geo feeds that, in FortiGate's case, come from the vendor cloud — exactly the
  dependency `ARCHITECTURE_7412.md` §2.3 forbids.
- Any future attempt must use **public feeds only**, be gated behind an
  explicit decision, and never introduce a vendor communication path.
- Not on the near-term roadmap. Treat as closed until reopened by a written
  decision.

---

## Cross-cutting checklist (apply to every feature)

- [ ] Schema block added and validated with `_object`/`_list_of`/`_ip`/`_network`
      helpers; problems accumulate, none "fail fast" partially.
- [ ] Renderer returns `None` (or is omitted from `configs`) when the section
      is absent, so `apply_config` writes nothing instead of an empty file.
- [ ] `step_*` in `deploy.py` skips on missing tool, fails loudly on
      rejecting tool, is idempotent under re-run.
- [ ] Step registered in `STEPS` and given a `record(...)` line in `deploy()`.
- [ ] `render.<name>` wired into `configd.apply_config`'s `configs` mapping.
- [ ] Unit test for render shape, schema acceptance (valid + invalid), and
      deploy skip/apply/idempotency (using the `test_deploy.py` mock pattern).
- [ ] An example document (or an extension to an existing scenario) exercises
      the new section; `tests/test_scenarios.py` and `labcheck` pass.
- [ ] `python3 -m unittest discover -s tests` green; `scripts/ci.sh` green.
- [ ] No vendor communication path, no vendor strings/icons/config lifted.
