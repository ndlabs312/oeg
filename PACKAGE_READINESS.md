# Runtime package readiness for the GUI

Reviewed: 2026-12-19. This compares the GUI model and backend code with
`image/packages.txt`, `image/packages-live.txt`, the checked-in live ISO
manifest, and `packaging/debian/control`. Availability below means listed in
the source recipe and, where stated, present in that older ISO manifest. It is
not a claim that the current source has been rebuilt into an image.

## Feature-to-runtime map

| GUI/backend feature | Required runtime package or binary | Current image availability | First-release recommendation |
|---|---|---|---|
| API and static GUI | `python3`, `systemd` | Present in the recipe. | Include. The API is loopback-only; current operator access uses an SSH tunnel. |
| Static interfaces and routes | `iproute2` (`ip`) | Present in recipe and ISO manifest. | Include; advertise static addressing only until stale address/route cleanup is implemented. |
| Firewall policies and NAT | `nftables` (`nft`) | Present in recipe and ISO manifest. | Include; this is the strongest working appliance feature. |
| DHCP scopes, DNS, TFTP | `dnsmasq` | Added to the source image recipe and Debian package dependency after this audit; still **missing** from the existing ISO manifest. The nft input chain now allows configured DHCP/DNS and TFTP traffic from LAN only. | Rebuild the image and validate DHCP leases, DNS forwarding, WAN isolation, and TFTP only if that feature is retained. |
| WAN DHCP | `isc-dhcp-client` (`dhclient`) | Removed from the source recipe; present in the older ISO manifest. | Disable the GUI option for now: `netd` only reports that an external DHCP client is expected; it does not start or supervise one. |
| BGP, OSPF, BFD | `frr` (`vtysh`, `bgpd`, `ospfd`, `bfdd`) | `frr` is present in recipe and ISO manifest. | Keep optional until live neighbor, route exchange, and restart tests pass. Require the configured FRR daemon rather than treating it as an optional skip. |
| IPsec | `charon-systemd`, `strongswan-swanctl` (`swanctl`) | Both are present in recipe and ISO manifest. | Keep optional until live tunnel and traffic tests pass. Certificate paths do not mean the project provisions a CA or node certificates. |
| NTP source list | `chrony` (`chronyd`) | **Missing.** `systemd-timesyncd` is present, but the renderer/deployer writes chrony configuration and expects `chronyd`. | Either add `chrony` and resolve timesyncd ownership, or implement the renderer for timesyncd. Do not expose this field as applied until then. |
| Timezone | `tzdata` plus an apply path such as `timedatectl` | No OEG timezone apply path found; `system.timezone` is only declared/validated. `systemd-timesyncd` does not apply it. | Hide or mark unsupported until timezone is actually applied and survives reboot. |
| VRRP / HA | `keepalived` (`keepalived`) | **Missing** from recipe and ISO manifest. | Defer the GUI section until the package and two-node failover tests are included. |
| SNMP | `snmpd` | **Missing** from recipe and ISO manifest. | Defer, or add package and verify listener binding and manager restrictions before enabling. |
| sFlow | `hsflowd` | **Missing** from recipe and ISO manifest. | Defer, or add package and verify collector traffic and sampling. |
| Link monitors / failover | No external package beyond `iproute2` and `iputils-ping` for the current code | Base tools are present, but no link-monitor systemd unit is installed/enabled. `linkd` writes state; the default runtime path does not apply route decisions. | Disable as an operational feature until a supervised agent and route-action path are delivered. |
| Packet capture | `tcpdump` | Present in recipe and ISO manifest. | Keep disabled until a privileged capture path is provided. The API runs as `oeg` without `CAP_NET_RAW`/`CAP_NET_ADMIN`, while capture launch needs packet-capture privileges. |
| RADIUS / captive portal | Python standard library; optional network reachability to a RADIUS server | The protocol code needs no added package. Portal API/service code exists. The image recipe copies the portal unit, but its unit is not in the enabled service list. | Defer as an appliance feature: progress notes say the firewall does not enforce the portal decision. Backend login alone is not captive access control. |
| Syslog forwarding | No implemented sender in the current OEG backend | **No renderer/deploy step.** `logging.syslog` is schema-only. | Hide until a sender, TLS behavior, and destination restrictions are implemented and tested. |

The current ISO manifest explicitly includes `frr`, `charon-systemd`,
`strongswan-swanctl`, `iproute2`, `isc-dhcp-client`, `nftables`,
`systemd-timesyncd`, and `tcpdump`; it does not include `dnsmasq`, `chrony`,
`keepalived`, `snmpd`, or `hsflowd`. See [image/live/MANIFEST](image/live/MANIFEST).

## Recommended first-release package set

For the first supported appliance release, keep the feature promise narrow:
API/GUI, static interface addresses and routes, nftables policy/NAT, LAN
DHCP/DNS, console, and SSH administration. The minimum direct package set is:

```text
linux-image-amd64
grub-pc
systemd-sysv
python3
ca-certificates
openssh-server
nftables
iproute2
dnsmasq
```

Retain `sudo` for the live console's administrator account setup; the runtime
worker uses its systemd Unix socket and does not depend on sudo.
`iputils-ping`, `dnsutils`, `conntrack`, and `traceroute` are useful diagnostics,
not hard requirements for the GUI apply path. `python3-yaml` is needed only for
YAML seed support. `isc-dhcp-client` has been removed from the source recipe
until a DHCP lifecycle exists. Do not advertise packet capture until the API has a broker with the needed
capabilities.

The current recipe also includes FRR and strongSwan. Keep them in the supported
set only after live BGP and IPsec tests pass; otherwise they increase image size
without making those GUI sections ready for operators. Add `chrony` only after
selecting it as the single active time service. Add `keepalived`, `snmpd`,
or `hsflowd` only when those capabilities are included and integration tested.

`image/packages.txt` and `image/packages-live.txt` are the build source of
truth; `packaging/debian/control` describes the Debian package dependencies,
not the full guest image package set. `image/MANIFEST` and
`image/live/MANIFEST` describe different build outputs and can become stale.
For release, rebuild both intended artifacts and compare their installed
package manifests with the GUI capability list. No build or tests were run for
this audit.

Since the audit, `dnsmasq` and the basic LAN DHCP/DNS input rules were added to
the source recipe. The first-run GUI setup also writes baseline LAN/WAN zones,
web/DNS/ICMP policies, and IPv4 masquerading. These source changes are absent
from the checked-in ISO until it is rebuilt.

## Sources inspected

- [ui/model.js](ui/model.js) and [ui/index.html](ui/index.html): available form
  sections and setup controls.
- [oeg/render.py](oeg/render.py), [oeg/netcfg.py](oeg/netcfg.py), and
  [oeg/deploy.py](oeg/deploy.py): rendered outputs, runtime tool checks, and
  service application behavior.
- [oeg/capture.py](oeg/capture.py), [oeg/linkd.py](oeg/linkd.py), and
  [oeg/portal_service.py](oeg/portal_service.py): privilege and runtime-agent
  boundaries.
- [FEATURES.md](FEATURES.md) and [TIER3_PROGRESS.md](TIER3_PROGRESS.md): prior
  feature scope and explicit live-enforcement limits.
- [image/packages.txt](image/packages.txt), [image/packages-live.txt](image/packages-live.txt),
  [packaging/debian/control](packaging/debian/control), and the two manifests:
  current package recipes and previously built payloads.
