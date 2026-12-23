# OpenEdge Gate — Feature roadmap

This is the gap analysis between the FortiGate 7.4.12 reference material we
assembled (the 156-daemon registry and the `ARCHITECTURE_7412.md` study) and
what OpenEdge Gate implements today. Each candidate feature cites its FortiGate
study reference (a daemon or subsystem from `inventory/daemon_registry_7.4.12.json`,
read as design inspiration only, never as a thing to copy) and maps it to a
clean, self-contained OEG subsystem.

Everything here is original work. No vendor source, binary, config string, or
asset is copied; the references below are pointers into *our own* recovered
inventory for design context.

## Scope rule (unchanged from ARCHITECTURE §2.3)

The cloud/SDN/registration daemons stay out: `fgfmd`, `forticldd`, `awsd`,
`azd`, `gcpd`, `ocid`, `openstackd`, `kubed`, `autod`, `fortilinkd`,
`fds_notify`, `updated`, `uploadd`. Their entire purpose is vendor registration
and cloud coupling, which is the thing this project exists to avoid. No feature
here introduces a vendor communication path.

---

## What OEG has today (baseline)

| OEG subsystem | Does | Study reference |
|---|---|---|
| `oeg/configd.py` + `store.py` | candidate/commit/rollback, revision journal, atomic apply | `cmdbsvr` concept |
| `oeg/render.py` → `nftables()` | zones, inter-zone policies, NAT, default-drop input/forward | `wad` / `ipldbd` |
| `oeg/render.py` → `strongswan()` | IKEv2 hub/spoke/mesh, ADVPN-shaped shortcut model | `iked` |
| `oeg/render.py` → `frr()` | BGP rendering (peers, prefix-lists, advertise) | `bgpd` / `zebos_launcher` |
| `oeg/netcfg.py` | interface addressing + static routes (argv planner, no shell) | `nsm` / `route_tag` |
| `oeg/mesh.py` | multi-node reachability planner (hub/spoke/mesh), overlap + unreachable detection | sessionsync-ish planning |
| `oeg/bootstrap.py` | cloud-init-style seed (YAML-subset or JSON) → plan → apply | `cloudinitd` |
| `oeg/api.py` + `ui/` | loopback token-auth REST API + static SPA | `httpsd` / `newcli` |
| `oeg/deploy.py` | boot-time integrator: hostname, `nft -f`, FRR reload, `swanctl --load-all` | launcher role |
| schema `logging.syslog` | UDP/TCP/TLS syslog sinks (declared, not yet exported) | `fgtlogd` / `syslogd` |
| schema `vpn.ca`, `system.timezone` | declared, partially wired (see Tier 2 notes) | — |

Routes rendered today are static + BGP. The `logging.syslog` block is validated
but no renderer/deploy step ships it. DHCP, DNS, NTP, monitoring, and
redundancy are the open surface.

---

## Tier 1 — high value, small surface (build next) — DONE (see TIER1_PROGRESS.md)

These are each a new renderer (or a small extension to an existing one) plus a
deploy step, in the style of the existing `render.nftables()` / `step_firewall`
pair. No new daemon architecture beyond what already exists.

### 1. DHCP server + RA — the biggest everyday gap

Reference: `dhcpd`, `dhcp6s`, `dhcp6r`, `radvd`

The schema has no `dhcp` block, so an OEG edge cannot assign addresses to its
own LAN. The firewall demo (FIREWALL_DEMO.md) hand-configures VPCS hosts
precisely because there is no DHCP. Adding one makes the lab self-contained.

- New schema object `dhcp` (or `services.dhcp`): a list of scopes, each scoped
  to an interface, with a range, gateway, DNS, lease time, and (optional) static
  reservations.
- Render to `dnsmasq` (`interface=`, `dhcp-range=`, `dhcp-option=`,
  `dhcp-host=`). Router advertisements (`enable-ra` for IPv6, with optional
  `dhcp-range=::,constructor:<if>` for stateless/stateful DHCPv6) come from the
  same daemon — no separate `radvd` needed.
- A `step_dhcp` in `deploy.py` (mirror of `step_firewall`): skip when `dnsmasq`
  is absent, install the rendered conf, restart the unit.
- Validation: scope range must lie inside the referenced interface's subnet;
  reservations must be inside the range or subnet; IPv4/IPv6 scopes validated
  separately (the schema already has `_ip`, `_network`, and family helpers).

Shared-platform note: dnsmasq also covers Tier 1 items 2 and 11, so this one
renderer unlocks three features.

### 2. DNS resolver / forwarder / proxy

Reference: `dnsproxy`, `ddnscd`

The firewall demo permits LAN→WAN UDP 53 but nothing local answers DNS. A
`dns` block gives the edge a resolver role it currently lacks.

- Schema `dns`: upstream forwarders, local A/AAAA/CNAME overrides, a
  `local-domain`, and optional caching.
- Render to `dnsmasq` (or `unbound`; pick one and document the choice) —
  `server=`, `address=`, `domain=`, `local=/<domain>/`.
- Same validate/deploy pairing as DHCP. When both `dhcp` and `dns` are present
  they render into one `dnsmasq` config.

### 3. SNMP + nftables counters / flow export

Reference: `snmpd`, `sflowd`

The ISO checklist (ISO_NEXT_STEPS.md §4) already demands "confirm logging,
counters, and useful operator diagnostics" but no counter or export path
exists. `render.nftables()` emits no `counter` keywords today.

- Add per-policy `counter` to the forward/input rules (nftables supports it
  natively; `counter bytes 0 packets 0` on each policy line).
- Schema `monitoring`: optional `snmp` (community, allowed managers — render
  `snmpd`) and `sflow` (collector host, sampling rate — render an sFlow agent).
- This doubles as the "did the drop actually happen" observability the lab
  needs for failover testing.

### 4. NTP source

Reference: `ntpd`, `ptpd`

`system.timezone` exists but nothing keeps the clock correct; tunnel/key and
log correlation both need it.

- Schema `system.ntp`: a list of servers.
- Render to `chrony` (or `systemd-timesyncd`; prefer chrony for a lab that
  wants to *serve* time too). A `step_ntp` in `deploy.py`.

---

## Tier 2 — higher surface, still self-contained — DONE (see TIER2_PROGRESS.md)

These need more than a renderer: either a new planner, a running agent, or a
second subsystem daemon.

### 5. Link monitoring + SD-WAN-style policy routing

Reference: `lnkmtd`, `lnkmt_passive`, `sla_probe`, `route_tag`

The registry carries a whole cluster here, and the dual-hub/failover test target
in NEXT_STEPS.md §3 is impossible without *some* link-health signal.

- Schema `link-monitor`: a named probe (target, protocol, interval, threshold,
  loss/penalty) attached to an interface.
- A `linkd`-style agent that probes and sets per-link state; policy routing
  (`route_tag`) installs/adjusts nftables marks or iproute2 rules when a link
  degrades.
- This is the natural prerequisite to Redundant WAN actually failing over, so
  it precedes/feeds the VRRP item below.

### 6. VRRP / HA redundancy

Reference: `vrrpd`, `hatalk`, `hasync`, `harelay`, `hamonitord`

Dual-node active/passive for the LAN gateway role. FRR ships its own VRRP
implementation, or use `keepalived`; the OEG work is a schema object
(`ha`/`vrrp`: group id, virtual addresses, priority, interface) and a renderer,
not a protocol implementation.

### 7. OSPF + BFD

Reference: `ospfd`, `ospf6d`, `bfdd`

`render.frr()` handles BGP only. FRR supports OSPFv2/OSPFv3 and BFD natively, so
this is a renderer extension, not new machinery:

- Schema `routing.ospf` (areas, networks, cost) and `routing.bfd` (peer, timer).
- Extend `render.frr()` to emit the `router ospf` / `ipv6 router ospf6` and
  `bfd` stanzas; extend `step_frr` to enable `ospfd`/`bfdd` in addition to
  `bgpd`.

### 8. Certificate-based IPsec (finish the PKI loop)

Reference: `ikecryptd`, `iked`, `fips_self_test`

ARCHITECTURE §2.4 promises "our own CA, each node gets a cert" and
"IPsec certificates come from the same CA", but `render.strongswan()` hardcodes
`auth = psk` today. The schema already carries a `vpn.ca` object.

- Render the `ca` + `private`/`certs` sections and `auth = pubkey` in
  `render.strongswan()` when `vpn.ca` is configured.
- Extend `step_vpn`/`_swanctl_secrets` to write the CA cert, node cert, and key
  to `/etc/swanctl/x509*` with correct modes; add a CA bootstrap step.

---

## Tier 3 — larger / more opinionated (flag, don't start silently) — see TIER3_PROGRESS.md

These are legitimate FortiGate features but each is a project in itself, and
several are the least clean-room-friendly to reimplement from public sources.
Start them only if the lab goal explicitly expands to cover them.

### 9. Captive portal / identity / RADIUS

Reference: `radiusd`, `radius-das`, `fssod`, `clearpass`, `fcnacd`

LAN authentication (captive portal + RADIUS client + eventual SSO). Real, but
the auth cluster is its own subsystem with security-sensitive semantics. Only
for a NAC-style lab.

### 10. Packet capture / live diagnostics

Reference: `snifferd`, `httpsnifferd`, `tftp`

`tcpdump`-backed capture surfaced through the API/CLI, plus an optional TFTP
server for config/log collection. Modest individually; mostly an API/UI feature.

### 11. Deep-inspection / NGFW tier — do NOT build soon

Reference: `proxyd`, `urlfilter`, `wad`, `scanunitd`, `ipsengine`,
`dlpfingerprint`, `dlpfpcache`, `cw_acd`, `wa_cs`/`wa_dbd`

Full proxy, URL filtering, IPS, antivirus, DLP, and WAF. This is the single
largest FortiGate subsystem and the hardest to do clean-room (it depends on
continuously-fresh signature/URL/geo feeds, which in FortiGate's case come from
the vendor cloud — the exact dependency ARCHITECTURE §2.3 says to avoid). Any
future attempt must use public feeds only and be gated behind an explicit
decision. Not on the near-term roadmap.

---

## Suggested order

1. Tier 1 item 1 (DHCP) — because it also seeds the shared dnsmasq platform.
2. Tier 1 item 2 (DNS) — same renderer, trivial once DHCP lands.
3. Tier 1 item 3 (counters/SNMP/sFlow) — unblocks the failover observability
   the NEXT_STEPS §3 tests need.
4. Tier 1 item 4 (NTP).
5. Tier 2 in order: 5 (link monitoring) → 6 (VRRP) → 7 (OSPF/BFD) → 8 (PKI).
6. Tier 3 only on explicit request.

Rationale for putting DHCP/DNS first: they are the difference between a lab
that needs hand-tuned VPCS hosts and one a student can bring up cold. Counters
third because every converge/failover assertion downstream depends on being
able to *see* drops and flows.

---

## Implementation conventions (for whatever lands first)

- Follow the existing `render.<subsystem>()` → `step_<subsystem>()` →
  `STEPS`/`deploy()` shape; skip cleanly when the backing tool is absent, fail
  loudly when a present tool rejects the config (the `deploy.py` contract).
- Validation rules live in `schema.validate()` using the existing `_ip`,
  `_network`, `_port`, `_list_of`, `_object` helpers; add family checks the way
  `routes` and `vpn.tunnels` already do.
- Each feature ships a unit test (render output shape + schema acceptance) and
  an example entry in `examples/`, matching the three scenario files that
  already exist.
- Never introduce a vendor communication path; feeds/DBs come from public
  sources only, per ARCHITECTURE §2.3.
