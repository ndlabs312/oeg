# OpenEdge Gate Tier 1 progress

Updated: 2026-12-15

This file tracks the Tier 1 implementation described in
[`IMPLEMENTATION_GUIDE.md`](IMPLEMENTATION_GUIDE.md). The four Tier 1 workstreams
are implemented in the current working tree; live daemon behavior still needs
to be exercised on an OEG guest with the corresponding system packages.

## Status

| Workstream | Status | Current implementation |
|---|---|---|
| DHCP server + IPv6 router advertisements | Complete | `dhcp` schema, tagged `dnsmasq` rendering, `step_dhcp`, example and tests |
| DNS resolver / forwarder / local records | Complete | Shared `render.dnsmasq()` and `dnsmasq` deploy step |
| nftables counters | Complete | Counters on input allows, forward policy rules, established traffic, and explicit final drop |
| SNMP | Complete | `monitoring.snmp`, `render.snmp()`, `step_snmp`, manager restrictions |
| sFlow | Complete | `monitoring.sflow`, documented `hsflowd` output, `step_sflow` |
| NTP | Complete | `system.ntp`, `render.chrony()`, `step_ntp` |

## Delivered changes

- Added accumulated schema validation for DHCP ranges, interface subnet and
  family checks, gateways, leases, reservations, overlap warnings, DNS records,
  SNMP/sFlow settings, and NTP IPs or hostnames.
- Added deterministic renderers for `dnsmasq`, `snmpd`, `hsflowd`, and chrony;
  absent sections remove their rendered artifact instead of leaving stale
  configuration behind.
- Added Tier 1 artifacts to `configd.apply_config()` and registered the
  `dhcp`, `snmp`, `sflow`, and `ntp` deployment steps with skip-on-missing-tool
  behavior and root-owned installed files.
- Extended the hub example with all Tier 1 sections.
- Added renderer, schema, and deploy coverage in `tests/test_oeg.py` and
  `tests/test_deploy.py`.

## Verification

- `python3 -m compileall -q oeg` — passed.
- `python3 -m unittest discover -s tests` — passed, 184 tests.
- `bash scripts/ci.sh` — passed; offline image, scenario, namespace selftest,
  package-plan, and import-hygiene checks all passed.
- Direct checks covered empty renderer behavior, IPv6 RA/RDNSS output, and
  overlapping DHCP scope warnings.

## Remaining validation

- On an OEG guest, install and exercise dnsmasq, snmpd, hsflowd, and chrony;
  verify each unit accepts its generated file and that the service restart is
  idempotent.
- Run the privileged `nft -c` validation with the counter-bearing ruleset;
  this checkout's CI environment skipped it because `nft` is unavailable.

