# OpenEdge Gate

OpenEdge Gate (OEG) is a minimal edge gateway / firewall appliance that boots
from a live USB or virtual media and operates as a default-drop firewall with
IPv4 masquerading, guided LAN/WAN setup, a management API, static routing,
FRR/BGP, and strongSwan/IPsec.

## Origin and licensing

OpenEdge Gate is an original, clean-room implementation written for lab
practice. Its behaviors are *inspired by* the concepts and workflows of
commercial next-generation firewall appliances in general — including, but not
limited to, Fortinet's FortiGate family: default-deny policies, a guided
WAN/LAN interface setup, an authenticated management API, and BGP/IPsec
support.

No vendor source code, binaries, firmware, or configuration files were copied
or derived in this project. All code in this repository is original work.

This project is not affiliated with, endorsed by, or sponsored by Fortinet or
any other vendor.

## Status

This is a development/lab project, not a production release. See
[FIRMWARE_ROADMAP.md](FIRMWARE_ROADMAP.md) for the December 19 development
review and next steps toward a persistent appliance with a FortiGate-like GUI.
[ISO_NEXT_STEPS.md](ISO_NEXT_STEPS.md) records the earlier live-ISO test status.
For the active two-assistant implementation assignment, see
[WORK_COORDINATION.md](WORK_COORDINATION.md).
For the runtime-to-package capability map, see
[PACKAGE_READINESS.md](PACKAGE_READINESS.md).

## Layout

- `oeg/` — Python source (config daemon, network daemon, schema, render, store)
- `image/` — live image build recipes, overlay, smoke checks
- `packaging/` — Debian package build (`build-deb.sh`, control, postinst)
- `tests/` — unit and packaging tests
- `ui/` — management web UI
- `examples/` — example gateway/scenario JSON configs

## Running the test suite

    python3 -m unittest discover -s tests
