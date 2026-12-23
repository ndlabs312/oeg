"""Tests for oeg.deploy, the privileged boot-time policy integrator.

No real system state is touched: subprocess and tool lookup are mocked, and the
module's path constants are redirected into a temp dir. The example document
(examples/hub.json) is committed into a throwaway store so every step --
hostname, firewall, routing (BGP) and VPN (PSK tunnels) -- is exercised.
"""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from oeg import deploy
from oeg.store import Store

HUB = json.loads((Path(__file__).parent.parent / "examples/hub.json").read_text())


class FakeProc:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


class DeployTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.state = self.tmp / "state"
        self.state.mkdir()
        # Seed a committed revision from the example document.
        Store(self.state).commit_document(HUB, "test")

        # Redirect every absolute path the steps write to.
        self.frr_dir = self.tmp / "frr"
        self.frr_dir.mkdir()
        (self.frr_dir / "daemons").write_text("bgpd=no\nospfd=no\nzebra=yes\n")
        self.swan_dir = self.tmp / "swanctl"
        self.dnsmasq_dir = self.tmp / "dnsmasq.d"
        self.snmp_conf = self.tmp / "snmp" / "snmpd.conf"
        self.sflow_conf = self.tmp / "hsflowd.conf"
        self.chrony_conf = self.tmp / "chrony" / "chrony.conf"
        self.hosts = self.tmp / "hosts"
        self.hosts.write_text("127.0.0.1\tlocalhost\n127.0.1.1\told-name\n")
        self.hostname = self.tmp / "hostname"
        self._patches = [
            mock.patch.object(deploy, "FRR_CONF", self.frr_dir / "frr.conf"),
            mock.patch.object(deploy, "FRR_DAEMONS", self.frr_dir / "daemons"),
            mock.patch.object(deploy, "SWANCTL_DIR", self.swan_dir),
            mock.patch.object(deploy, "DNSMASQ_DIR", self.dnsmasq_dir),
            mock.patch.object(deploy, "DNSMASQ_CONF", self.dnsmasq_dir / "oeg.conf"),
            mock.patch.object(deploy, "SNMP_CONF", self.snmp_conf),
            mock.patch.object(deploy, "SFLOW_CONF", self.sflow_conf),
            mock.patch.object(deploy, "CHRONY_CONF", self.chrony_conf),
            mock.patch.object(deploy, "HOSTS", self.hosts),
            mock.patch.object(deploy, "HOSTNAME", self.hostname),
            mock.patch.object(deploy, "MANIFEST", self.tmp / "etc-oeg" / "owned.json"),
            mock.patch.object(deploy, "ORIG_DIR", self.tmp / "etc-oeg" / "owned-orig"),
        ]
        for p in self._patches:
            p.start()
        # All referenced tools are "installed" unless a test overrides this.
        self.tools = {t: "/usr/bin/" + t for t in
                      ("hostnamectl", "hostname", "nft", "vtysh", "swanctl", "dnsmasq",
                       "snmpd", "hsflowd", "chronyd", "systemctl", "chown")}
        self.calls = []  # recorded argv lists

    def tearDown(self):
        for p in self._patches:
            p.stop()
        self._tmp.cleanup()

    # -- helpers ----------------------------------------------------------
    def which(self, name):
        return self.tools.get(name)

    def fake_run(self, cmd, **kw):
        self.calls.append(list(cmd))
        return FakeProc(0)

    def argv_for(self, tool):
        return [c for c in self.calls if c and c[0] == tool]

    def run_deploy(self, apply, run=None):
        with mock.patch.object(deploy.shutil, "which", side_effect=self.which), \
             mock.patch.object(deploy.subprocess, "run", side_effect=run or self.fake_run):
            return deploy.deploy(self.state, apply)

    # -- plan mode --------------------------------------------------------
    def test_plan_lists_every_step_without_touching_system(self):
        rows = self.run_deploy(apply=False)
        status = {name: st for name, st, _ in rows}
        self.assertEqual(status["render"], "PLAN")
        for step in ("hostname", "firewall", "dhcp", "snmp", "sflow", "ntp", "routing", "vpn"):
            self.assertEqual(status[step], "PLAN", step)
        detail = {name: d for name, _, d in rows}
        self.assertIn("oeg-hub", detail["hostname"])
        self.assertIn("nft -f", detail["firewall"])
        self.assertIn("bgpd", detail["routing"])
        self.assertIn("2 connection", detail["vpn"])
        self.assertIn("1 scope", detail["dhcp"])
        self.assertIn("1 manager", detail["snmp"])
        self.assertIn("2 source", detail["ntp"])
        # Plan mode ran no commands and wrote no config.
        self.assertEqual(self.calls, [])
        self.assertFalse((self.frr_dir / "frr.conf").exists())
        self.assertEqual(self.hosts.read_text().count("127.0.1.1"), 1)

    # -- apply mode -------------------------------------------------------
    def test_apply_loads_all_subsystems(self):
        rows = self.run_deploy(apply=True)
        self.assertTrue(all(st in ("OK", "SKIP") for _, st, _ in rows),
                        [r for r in rows if r[1] not in ("OK", "SKIP")])

        # hostname: hostnamectl called, /etc/hosts rewritten to one 127.0.1.1.
        self.assertEqual(self.argv_for("hostnamectl"),
                         [["hostnamectl", "set-hostname", "oeg-hub"]])
        hosts = self.hosts.read_text()
        self.assertEqual(hosts.count("127.0.1.1"), 1)
        self.assertIn("127.0.1.1\toeg-hub", hosts)
        self.assertNotIn("old-name", hosts)

        # firewall: rendered ruleset loaded. (A separate `nft -c -f` runs at
        # render time as a syntax check; the live load is `nft -f`.)
        loads = [c for c in self.argv_for("nft") if "-c" not in c]
        self.assertEqual(len(loads), 1)
        self.assertEqual(loads[0][:2], ["nft", "-f"])
        self.assertTrue(loads[0][2].endswith("firewall.nft"))

        # routing: frr.conf installed, bgpd flipped on, FRR reloaded.
        self.assertTrue((self.frr_dir / "frr.conf").is_file())
        self.assertIn("bgpd=yes", (self.frr_dir / "daemons").read_text())
        self.assertIn("zebra=yes", (self.frr_dir / "daemons").read_text())
        self.assertIn(["systemctl", "restart", "frr"], self.calls)

        # Tier 1 services: generated files are installed and their units are
        # restarted independently of the routing/VPN steps.
        self.assertTrue((self.dnsmasq_dir / "oeg.conf").is_file())
        self.assertIn(["systemctl", "restart", "dnsmasq"], self.calls)
        self.assertTrue(self.snmp_conf.is_file())
        self.assertIn(["systemctl", "restart", "snmpd"], self.calls)
        self.assertTrue(self.sflow_conf.is_file())
        self.assertIn(["systemctl", "restart", "hsflowd"], self.calls)
        self.assertTrue(self.chrony_conf.is_file())
        self.assertIn(["systemctl", "restart", "chronyd"], self.calls)

        # vpn: connection file + 0600 secrets with both PSKs, loaded into charon.
        self.assertTrue((self.swan_dir / "oeg.conf").is_file())
        secrets = self.swan_dir / "oeg-secrets.conf"
        self.assertTrue(secrets.is_file())
        self.assertEqual(secrets.stat().st_mode & 0o777, 0o600)
        body = secrets.read_text()
        self.assertIn("lab-psk-a", body)
        self.assertIn("lab-psk-b", body)
        self.assertIn(["swanctl", "--load-all"], self.calls)

    def test_apply_is_idempotent(self):
        self.run_deploy(apply=True)
        first = (self.frr_dir / "daemons").read_text()
        self.calls.clear()
        self.run_deploy(apply=True)
        # bgpd stays =yes (not doubled), and the steps still run cleanly.
        self.assertEqual((self.frr_dir / "daemons").read_text().count("bgpd=yes"), 1)
        self.assertIn("bgpd=yes", first)
        self.assertIn(["swanctl", "--load-all"], self.calls)

    # -- missing tools skip, present-but-rejecting fails ------------------
    def test_missing_tools_skip_not_fail(self):
        self.tools.pop("nft")
        self.tools.pop("vtysh")
        self.tools.pop("swanctl")
        self.tools.pop("dnsmasq")
        self.tools.pop("snmpd")
        self.tools.pop("hsflowd")
        self.tools.pop("chronyd")
        rows = self.run_deploy(apply=True)
        status = {name: st for name, st, _ in rows}
        self.assertEqual(status["firewall"], "SKIP")
        self.assertEqual(status["routing"], "SKIP")
        self.assertEqual(status["vpn"], "SKIP")
        self.assertEqual(status["dhcp"], "SKIP")
        self.assertEqual(status["snmp"], "SKIP")
        self.assertEqual(status["sflow"], "SKIP")
        self.assertEqual(status["ntp"], "SKIP")
        self.assertEqual(status["hostname"], "OK")

    def test_rejecting_tool_fails_loudly(self):
        def run(cmd, **kw):
            self.calls.append(list(cmd))
            # Pass the render-time syntax check (`nft -c -f`) but reject the
            # live load (`nft -f`), so the failure surfaces at the apply step.
            if cmd[0] == "nft" and "-c" not in cmd:
                return FakeProc(1, stderr="syntax error near line 3")
            return FakeProc(0)
        with self.assertRaises(deploy.DeployError) as cm:
            self.run_deploy(apply=True, run=run)
        rows = cm.exception.rows  # attached for main() to print
        status = {name: st for name, st, _ in rows}
        self.assertEqual(status["firewall"], "FAIL")
        self.assertIn("syntax error", str(cm.exception))
        # Other steps still ran despite the firewall failure.
        self.assertIn(["swanctl", "--load-all"], self.calls)

    def test_no_committed_revision(self):
        empty = self.tmp / "empty"
        empty.mkdir()
        with self.assertRaises(deploy.DeployError):
            deploy.deploy(empty, apply=False)


if __name__ == "__main__":
    unittest.main()
