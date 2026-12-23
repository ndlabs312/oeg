# OpenEdge Gate Tier 2 progress

Updated: 2026-12-15

This file tracks the Tier 2 implementation described in
[`IMPLEMENTATION_GUIDE.md`](IMPLEMENTATION_GUIDE.md) and prioritized in
[`FEATURES.md`](FEATURES.md). All four Tier 2 workstreams are implemented in
the current working tree; multi-node protocol behavior (OSPF adjacency, VRRP
failover timing, link-degradation failover, certificate PKI bootstrap) still
needs to be exercised on live OEG guests with the corresponding system packages.

## Status

| Workstream | Status | Current implementation |
|---|---|---|
| OSPF + BFD routing | Complete | `routing.ospf` + `routing.bfd` schema, `render.frr()` OSPF/BFD stanzas, data-driven daemon enablement in `step_frr` |
| VRRP / HA redundancy | Complete | `ha.vrrp` schema, `render.keepalived()`, `step_ha`, subnet-scoped VIP validation |
| Link monitoring + policy routing | Complete | `link_monitor` schema, `oeg/linkd.py` agent (pure `evaluate` + privileged runtime), `step_linkd` |
| Certificate-based IPsec | Complete | `vpn.ca` cert/key paths, `render.strongswan()` `auth = pubkey`, `_place_certs()` in `step_vpn` |

## Deliverables

- `oeg/linkd.py` — the first long-running OEG agent beyond the config store.
  `load_monitors()` derives probes from the document, `evaluate()` is a pure
  decision function (degrade on loss threshold, immediate recover on a healthy
  probe), `render_state()` serializes to `link-state.json`, and the runtime
  probes via injectable runners (no shell, no exec on the fast path).
- `oeg/render.py` — `frr()` extended for OSPF/BFD (returns `None` only when no
  routing protocol is configured); new `keepalived()`; `strongswan()` extended
  for `auth = pubkey` when `vpn.ca` carries `cert`/`node_cert`/`node_key`.
- `oeg/deploy.py` — new `step_ha`, `step_linkd`, `_place_certs`, `_frr_daemons`;
  `step_frr` enables `bgpd`/`ospfd`/`bfdd` from the protocol map; `STEPS`
  extended to `(hostname, firewall, dhcp, snmp, sflow, ntp, routing, vpn, ha, linkd)`.
- `oeg/schema.py` — `routing.ospf` (areas with IPv4 area-id + IPv4-network
  checks), `routing.bfd`, `ha.vrrp` (vrid/priority ranges, duplicate-vrid
  detection, virtual-address-inside-subnet), `link_monitor`, and `vpn.ca`
  cert/key path validation.
- `tests/test_tier2.py` — 19 tests across OSPF/BFD render+schema, VRRP
  render+schema, cert-IPsec render, linkd pure logic, and the packaged
  `examples/tier2_ha.json` end-to-end.
- `examples/tier2_ha.json` — a single-node appliance config exercising every
  Tier 2 feature (OSPF + BFD + dual VRRP + cert IPsec + link monitor + NTP).

## Verification

- `python3 -m unittest discover -s tests` — passed, 184 tests.
- `bash scripts/ci.sh` — passed; import hygiene reports no non-stdlib deps
  (`dataclasses`/`contextlib` are stdlib; the rest were already present).
- `python3 -m oeg.labcheck --no-nft` — 3/3 existing multi-node scenarios pass.
- `schemas/examples` render check: `tier2_ha.json` produces valid
  `router ospf`/`bfd`, `vrrp_instance`, and `auth = pubkey` output.

## Remaining validation

- On live OEG guests, install FRR/keepalived/strongSwan and verify OSPF
  adjacency, BFD session establishment, VRRP master election + failover, and
  link-degradation route withdrawal in the lab.
- Provision a real CA/node cert/key on a guest and confirm strongSwan loads the
  pubkey-authenticated connection end to end (the `_place_certs` path is unit
  covered but not lab exercised).
- Commit-time validation covers nft, FRR, dnsmasq, keepalived and chrony when
  the tool is installed; snmpd and hsflowd configs are only checked at
  `systemctl restart`.
- Run `OEG_GUEST=1 scripts/guest-verify.sh` as root on a disposable guest
  (disruptive). It covers the chronyd flags and unit name, each daemon accepting
  its rendered file, and ownership-manifest removal on section removal. It has
  not been run yet.
