# OpenEdge Gate — Live Firewall Demonstration (GNS3)

This document shows OpenEdge Gate (OEG) running as a real firewall inside GNS3
on this machine, with the actual commands and captured output from the lab —
not screenshots, not mockups.

- Date: 2026-12-15
- Artifact: `image/live/oeg-live.iso` (SHA-256 `a4ec78bec299c97b9a60cbe20d8e5fba58205fb2a622af7fa59d600902dab011`)
- Appliance: OpenEdge Gate live ISO (Debian Bookworm), booted from CD-ROM in QEMU

---

## 1. What was built

A five-node topology in a GNS3 2.2.61 project (`oeg-firewall-demo`):

```
  lan-pc (VPCS)                          wan-srv (VPCS)
  192.168.10.10/24                       203.0.113.1/24
  gw 192.168.10.1                        gw 203.0.113.2
        |                                     |
     lan-sw  ─────────  OEG (QEMU, live ISO)  ─────────  wan-sw
                        eth0 = LAN  192.168.10.1/24
                        eth1 = WAN  203.0.113.2/24, gw 203.0.113.1
                        eth2 = spare (down)
```

The OEG node is a QEMU guest with 3 e1000 NICs booting the live ISO, reaching
the operator over its **serial console** (telnet `127.0.0.1:5000`). The two VPCS
hosts are the LAN client and the WAN-side "internet" host.

Every step below was driven by hand through the console and the VPCS telnet
consoles; the scripts that do this reproducibly live in `scripts/`:

- `scripts/gns3_oeg_demo.py` — build/start/status the topology
- `scripts/oeg_setup_console.py` — drive the guided gateway setup
- `scripts/oeg_firewall_tests.py` — run the cross-host packet tests
- `scripts/oeg_nft_dump.py` / `scripts/oeg_state_dump.py` — capture firewall state

---

## 2. Booting the appliance

The QEMU guest boots the ISO with a 10-second GRUB timeout, then the kernel
with `console=ttyS0,115200n8`. The tail of the boot log (serial console):

```
[  OK  ] Started serial-getty@ttyS0.service - Serial Getty on ttyS0.
[  OK  ] Reached target getty.target - Login Prompts.
[  OK  ] Started oeg-configd.service  - OpenEdge Gate management API.
[  OK  ] Started ssh.service - OpenBSD Secure Shell server.
[  OK  ] Reached target multi-user.target - Multi-User System.

Debian GNU/Linux 12 oeg ttyS0

OpenEdge Gate live session. Nothing on attached disks has been changed.
No network addresses are configured yet.

New administrator name:
```

The live image starts with **no admin, no addresses, and no firewall policy** —
it refuses to do anything until the operator walks through guided setup.

---

## 3. Guided setup (first boot)

The console prompts, in order, for:

1. an administrator name (lower-case letters/digits/`-`/`_`)
2. that administrator's password (twice)
3. the LAN interface (from the detected `eth0/eth1/eth2` list, with MACs)
4. the WAN interface (must differ from LAN)
5. LAN IPv4 address/prefix
6. WAN IPv4 address/prefix
7. WAN default gateway (must be inside the WAN subnet)
8. gateway hostname

The transcript from this run:

```
New administrator name: admin
New password:
Retype new password:
passwd: password updated successfully
Administrator admin created. Log in below.

OpenEdge Gate gateway setup
This configures the live session only. Attached disks are not modified.

Detected interfaces:
  [0] eth0  MAC 0c:df:1e:05:00:00
  [1] eth1  MAC 0c:df:1e:05:00:01
  [2] eth2  MAC 0c:df:1e:05:00:02
LAN interface number [0]: 0
WAN interface number [1]: 1
LAN IPv4 address/prefix [192.168.10.1/24]: 192.168.10.1/24
WAN IPv4 address/prefix [203.0.113.2/24]: 203.0.113.2/24
WAN default gateway [203.0.113.1]: 203.0.113.1
Gateway hostname [oeg]: oeg

Applying the gateway configuration...
[  OK  ] e1000: eth0 NIC Link is Up 1000 Mbps Full Duplex
[  OK  ] e1000: eth1 NIC Link is Up 1000 Mbps Full Duplex
Gateway is active: LAN forwarding, nftables policy, and static routing are loaded.
The live session is non-persistent; repeat setup after reboot unless this image is installed.
```

The setup renders a seed config, commits it through the normal `oeg-firstboot`
path, then starts the same `oeg-netd` and `oeg-deploy` units the installed
image would use. From here on the firewall is up.

---

## 4. The resulting network state (captured from the running OEG)

```
$ ip addr
2: eth0: ... state UP
    inet 192.168.10.1/24 scope global eth0
3: eth1: ... state UP
    inet 203.0.113.2/24 scope global eth1
4: eth2: ... state DOWN

$ ip route
default via 203.0.113.1 dev eth1
192.168.10.0/24 dev eth0 proto kernel scope link src 192.168.10.1
203.0.113.0/24 dev eth1 proto kernel scope link src 203.0.113.2

$ sudo sysctl net.ipv4.ip_forward
net.ipv4.ip_forward = 1
```

---

## 5. The firewall ruleset (actual running config)

`sudo nft list ruleset` on the live appliance returns exactly this:

```
table inet oeg {
    set zone_lan {
        type ifname
        elements = { "eth0" }
    }
    set zone_wan {
        type ifname
        elements = { "eth1" }
    }

    chain input {
        type filter hook input priority filter; policy drop;
        iifname "lo" accept
        ct state established,related accept
        ip protocol 1 accept
        ip6 nexthdr 58 accept
        iifname @zone_lan tcp dport 22 accept
    }

    chain forward {
        type filter hook forward priority filter; policy drop;
        ct state established,related accept
        iifname @zone_lan oifname @zone_wan tcp dport { 80, 443 } accept
        iifname @zone_lan oifname @zone_wan udp dport 53 accept
        iifname @zone_lan oifname @zone_wan meta l4proto 1 accept
    }

    chain output {
        type filter hook output priority filter; policy accept;
    }
}
table ip oeg_nat {
    chain postrouting {
        type nat hook postrouting priority srcnat; policy accept;
        iifname "eth0" oifname "eth1" masquerade
    }
}
```

Reading this is the whole design in one screen:

- **input** (traffic *to the firewall itself*) is default-`drop`. The only
  exceptions: loopback, connection-tracked return traffic, ICMP/ICMPv6, and SSH
  **from the LAN zone only**. Nothing reaches the WAN address — the API and SSH
  are unreachable from the outside.
- **forward** (traffic *through* the firewall) is default-`drop`. LAN-to-WAN is
  permitted for exactly three things that a lab client needs: web (TCP 80/443),
  DNS (UDP 53), and ping (ICMP). Everything else — WAN-to-LAN in particular —
  hits the drop policy.
- **output** (traffic *from* the firewall) is allowed.
- **nat** masquerades LAN→WAN so LAN hosts reach the internet with the WAN IP.

This is the "default-deny, explicit allowlist" model. It is the same model
render.py emits for any OEG config; nothing here is hand-tuned for the demo.

---

## 6. Live traffic tests (real packet results)

Four tests, run against the running lab, with the raw VPCS output.

### Test 1 — LAN host reaches the firewall's LAN address (allowed)

```
lan-pc> ping 192.168.10.1 -c 3
84 bytes from 192.168.10.1 icmp_seq=1 ttl=64 time=0.938 ms
84 bytes from 192.168.10.1 icmp_seq=2 ttl=64 time=1.090 ms
84 bytes from 192.168.10.1 icmp_seq=3 ttl=64 time=1.241 ms
```

PASS. Matches the input chain's ICMP accept.

### Test 2 — LAN host reaches the internet through the firewall (forward + masquerade)

```
lan-pc> ping 203.0.113.1 -c 3
84 bytes from 203.0.113.1 icmp_seq=1 ttl=63 time=1.083 ms
84 bytes from 203.0.113.1 icmp_seq=2 ttl=63 time=0.749 ms
84 bytes from 203.0.113.1 icmp_seq=3 ttl=63 time=1.884 ms
```

PASS, and note `ttl=63` — the reply was routed (one hop through the firewall).
This succeeds **only because of the masquerade rule**: `wan-srv` has no route
back to `192.168.10.0/24` (verified below), so the firewall rewrites the source
to its own WAN address `203.0.113.2`.

### Test 3 — WAN host probes a LAN host (unsolicited, default-dropped)

```
wan-srv> ping 192.168.10.10 -c 3
192.168.10.10 icmp_seq=1 timeout
192.168.10.10 icmp_seq=2 timeout
192.168.10.10 icmp_seq=3 timeout
```

BLOCKED. There is no WAN→LAN policy, so the forward chain's default `drop`
silently discards the packets. The LAN host is not reachable from the outside.

### Test 4 — LAN host reaches the firewall's WAN address (ICMP to the host itself)

```
lan-pc> ping 203.0.113.2 -c 3
84 bytes from 203.0.113.2 icmp_seq=1 ttl=64 time=0.385 ms
84 bytes from 203.0.113.2 icmp_seq=2 ttl=64 time=0.584 ms
84 bytes from 203.0.113.2 icmp_seq=3 ttl=64 time=0.622 ms
```

PASS. The input chain accepts ICMP regardless of interface, so the firewall's
own WAN address answers ping — but no management service (SSH/API) does.

---

## 7. Why Test 2 proves masquerade (not just routing)

`wan-srv`'s routing table has no route to the LAN:

```
wan-srv> show ip
NAME        : wan-srv[1]
IP/MASK     : 203.0.113.1/24
GATEWAY     : 203.0.113.2
```

Its only path to `192.168.10.0/24` would be via the gateway, but OEG would have
to route the reply, which the default-drop forward policy forbids. Test 2 still
succeeds because the `oeg_nat` table **masquerades** the LAN client's source
address to `203.0.113.2` on the way out, so `wan-srv` believes it is talking to
its own subnet neighbor — the reply comes straight back, and connection tracking
(`ct state established,related`) lets it through.

---

## 8. Summary of demonstrated behavior

| Behavior | Mechanism | Result |
|---|---|---|
| LAN client → internet | forward policy (TCP 80/443, UDP 53, ICMP) | allowed |
| LAN client → internet | `oeg_nat` masquerade (source NAT to WAN IP) | applies automatically |
| Internet → LAN client | forward chain default drop | blocked |
| Management (SSH/API) from LAN | input `@zone_lan tcp dport 22` | SSH allowed, API loopback-only |
| Management from WAN | input chain default drop | blocked |
| Firewall answers ping | input `ip protocol 1 accept` | yes, both interfaces |
| IP forwarding | `net.ipv4.ip_forward = 1` | enabled |
| Live persistence | live session, no install | config lost on reboot |

---

## 9. Reproducing it

The lab scripts read credentials at run time. Set `OEG_LAB_PASSWORD` to the guest
admin password you want to use. The GNS3 server password comes from
`OEG_GNS3_PASSWORD`, or from the local `gns3_server.conf` if that is unset.

```bash
read -rsp 'Lab guest password: ' OEG_LAB_PASSWORD && export OEG_LAB_PASSWORD

# 1. upload the ISO (or reference it as the QEMU image)
cp image/live/oeg-live.iso ~/GNS3/images/QEMU/

# 2. create the QEMU template + topology (already done here)
python3 scripts/gns3_oeg_demo.py build
python3 scripts/gns3_oeg_demo.py start

# 3. drive guided setup over the serial console
python3 scripts/oeg_setup_console.py

# 4. run the cross-host packet tests
python3 scripts/oeg_firewall_tests.py

# 5. capture the live ruleset
python3 scripts/oeg_nft_dump.py
```

The GNS3 server runs locally (`http://127.0.0.1:3080/v2`, 2.2.61), and the
project persists under `~/GNS3/projects/oeg-firewall-demo/`.
