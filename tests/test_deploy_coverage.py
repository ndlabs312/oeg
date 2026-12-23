"""Coverage audit for oeg.deploy: registration, a skip/apply/idempotency/fail
matrix for every step, and resolution of every unit's entry points.

Everything runs against a temp dir with tool lookup and subprocess mocked.
"""
import ast
import inspect
import io
import re
import tarfile
import unittest
from pathlib import Path
from unittest import mock

from oeg import deploy
from oeg.store import Store
from tests import test_deploy, test_packaging

ROOT = Path(__file__).parent.parent

# STEPS name -> step function. A new step_* must be added here and to CASES.
FUNCTIONS = {
    "hostname": "step_hostname", "firewall": "step_firewall", "dhcp": "step_dhcp",
    "snmp": "step_snmp", "sflow": "step_sflow", "ntp": "step_ntp",
    "routing": "step_frr", "vpn": "step_vpn", "ha": "step_ha", "linkd": "step_linkd",
}

# name -> (tool whose absence skips the step, argv the step runs when applying)
CASES = {
    "firewall": ("nft", ["nft", "-f"]),
    "dhcp": ("dnsmasq", ["systemctl", "restart", "dnsmasq"]),
    "snmp": ("snmpd", ["systemctl", "restart", "snmpd"]),
    "sflow": ("hsflowd", ["systemctl", "restart", "hsflowd"]),
    "ntp": ("chronyd", ["systemctl", "restart", "chronyd"]),
    "routing": ("vtysh", ["systemctl", "restart", "frr"]),
    "vpn": ("swanctl", ["swanctl", "--load-all"]),
    "ha": ("keepalived", ["systemctl", "restart", "keepalived"]),
}

FULL = dict(
    test_deploy.HUB,
    ha={"vrrp": [{"interface": "lan1", "vrid": 10, "priority": 100,
                  "virtual_address": "172.27.1.254"}]},
    link_monitor=[{"name": "wan-uptime", "interface": "wan1", "target": "8.8.8.8",
                   "proto": "icmp", "loss_threshold": 10, "action": "drop"}],
)


class RegistrationTests(unittest.TestCase):
    def test_every_step_function_is_registered_and_recorded(self):
        defined = {n for n, _ in inspect.getmembers(deploy, inspect.isfunction)
                   if n.startswith("step_")}
        self.assertEqual(defined, set(FUNCTIONS.values()))
        self.assertEqual(deploy.STEPS, tuple(FUNCTIONS))

        recorded = {}
        for node in ast.walk(ast.parse(inspect.getsource(deploy.deploy))):
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "record":
                name, fn = node.args
                recorded[name.value] = fn.body.func.id
        self.assertEqual(recorded, FUNCTIONS)
        self.assertEqual(tuple(recorded), deploy.STEPS)


class StepMatrixTests(test_deploy.DeployTests):
    """Reuses the DeployTests sandbox with every optional section configured."""

    def setUp(self):
        super().setUp()
        Store(self.state).commit_document(FULL, "full")
        self.keepalived_conf = self.tmp / "keepalived" / "keepalived.conf"
        patch = mock.patch.object(deploy, "KEEPALIVED_CONF", self.keepalived_conf)
        patch.start()
        self._patches.append(patch)
        self.tools["keepalived"] = "/usr/sbin/keepalived"

    def statuses(self, rows):
        return {name: status for name, status, _ in rows}

    def ran(self, prefix):
        return [c for c in self.calls if c[:len(prefix)] == prefix and "-c" not in c]

    def rejecting(self, prefix):
        def run(cmd, **kw):
            self.calls.append(list(cmd))
            if list(cmd[:len(prefix)]) == prefix and "-c" not in cmd:
                return test_deploy.FakeProc(1, stderr="rejected-by-tool")
            return test_deploy.FakeProc(0)
        return run

    def failing_deploy(self, run=None):
        with self.assertRaises(deploy.DeployError) as cm:
            self.run_deploy(apply=True, run=run)
        return cm.exception

    def test_case_table_covers_every_tool_backed_step(self):
        self.assertEqual(set(CASES) | {"hostname", "linkd"}, set(deploy.STEPS))

    def test_every_step_missing_tool_skips(self):
        for name, (tool, prefix) in CASES.items():
            with self.subTest(step=name):
                saved = self.tools.pop(tool)
                self.calls.clear()
                rows = self.run_deploy(apply=True)
                self.assertEqual(self.statuses(rows)[name], "SKIP")
                self.assertEqual(self.ran(prefix), [])
                self.tools[tool] = saved

    def test_every_step_applies_and_is_idempotent(self):
        first_rows = self.run_deploy(apply=True)
        self.assertEqual(self.statuses(first_rows),
                         {n: "OK" for n in ("render", *deploy.STEPS)})

        def snapshot():
            # The store and render staging are not step output.
            return {str(p.relative_to(self.tmp)): (p.read_bytes(), p.stat().st_mode)
                    for p in self.tmp.rglob("*") if p.is_file()}
        def argv():  # the preflight staging directory name is random
            return [[re.sub(r"\.render-\w+", ".render", a) for a in c] for c in self.calls]
        before, first_calls = snapshot(), argv()
        for name, (_, prefix) in CASES.items():
            self.assertEqual(len(self.ran(prefix)), 1, name)

        self.calls.clear()
        self.assertEqual(self.run_deploy(apply=True), first_rows)
        self.assertEqual(snapshot(), before)
        self.assertEqual(argv(), first_calls)

    def test_every_step_rejecting_tool_fails_only_that_step(self):
        for name, (_, prefix) in CASES.items():
            with self.subTest(step=name):
                self.calls.clear()
                exc = self.failing_deploy(self.rejecting(prefix))
                failed = [n for n, s, _ in exc.rows if s == "FAIL"]
                self.assertEqual(failed, [name])
                self.assertIn("rejected-by-tool", str(exc))
                self.assertEqual(exc.rows[-1][0], "linkd")

    # hostname and linkd have no skippable tool; cover their own three cases.
    def test_hostname_skip_without_name_and_fallback_without_hostnamectl(self):
        self.assertTrue(deploy.step_hostname({}, True).endswith("(skip)"))
        self.tools.pop("hostnamectl")
        self.run_deploy(apply=True)
        self.assertEqual(self.hostname.read_text(), "oeg-hub\n")

    def test_hostname_fails_when_fallback_is_rejected(self):
        self.tools.pop("hostnamectl")
        exc = self.failing_deploy(self.rejecting(["hostname"]))
        self.assertEqual(self.statuses(exc.rows)["hostname"], "FAIL")

    def test_linkd_skips_without_monitors_and_fails_on_bad_monitor(self):
        self.assertTrue(deploy.step_linkd({}, self.state, True).endswith("(skip)"))
        with mock.patch("oeg.linkd.load_monitors", side_effect=KeyError("interface")):
            exc = self.failing_deploy()
        self.assertEqual(self.statuses(exc.rows)["linkd"], "FAIL")

    # -- silent-failure regressions ---------------------------------------
    def test_preflight_runs_without_nft(self):
        self.tools.pop("nft")
        self.tools["dnsmasq"] = "/usr/sbin/dnsmasq"
        with self.assertRaisesRegex(deploy.DeployError, "render failed: dnsmasq"):
            self.run_deploy(apply=True, run=self.rejecting(["dnsmasq", "--test"]))

    def test_unwritable_target_fails_step_and_runs_the_rest(self):
        self.snmp_conf.mkdir(parents=True)  # a directory where the file goes
        exc = self.failing_deploy()
        self.assertEqual(self.statuses(exc.rows)["snmp"], "FAIL")
        self.assertEqual(self.statuses(exc.rows)["linkd"], "OK")

    def test_missing_frr_daemons_file_fails(self):
        (self.frr_dir / "daemons").unlink()
        exc = self.failing_deploy()
        self.assertEqual(self.statuses(exc.rows)["routing"], "FAIL")

    def cert_doc(self):
        paths = {k: str(self.tmp / f"src-{k}") for k in ("cert", "node_cert", "node_key")}
        return dict(FULL, vpn=dict(FULL["vpn"], ca=dict(paths, name="oeg-lab"))), paths

    def test_missing_certificate_fails_before_installing(self):
        doc, _ = self.cert_doc()
        Store(self.state).commit_document(doc, "certs")
        exc = self.failing_deploy()
        self.assertIn("certificate material not found", str(exc))
        self.assertFalse((self.swan_dir / "oeg.conf").exists())
        self.assertEqual(self.ran(["swanctl", "--load-all"]), [])

    def test_certificates_are_placed_with_private_key_mode(self):
        doc, paths = self.cert_doc()
        for name, path in paths.items():
            Path(path).write_text(name)
            Path(path).chmod(0o644)
        Store(self.state).commit_document(doc, "certs")
        with mock.patch.object(deploy, "SWANCTL_DIR", self.swan_dir / "conf.d"):
            self.run_deploy(apply=True)
            self.run_deploy(apply=True)
        key = self.swan_dir / "private" / "node.key"
        self.assertEqual(key.read_text(), "node_key")
        self.assertEqual(key.stat().st_mode & 0o777, 0o600)
        self.assertEqual((self.swan_dir / "x509ca" / "ca.crt").read_text(), "cert")


# Do not collect the base class's tests a second time from this module.
for _name in [n for n in vars(test_deploy.DeployTests) if n.startswith("test_")]:
    setattr(StepMatrixTests, _name, None)


class EntryPointTests(unittest.TestCase):
    """Every unit entry point must resolve to the staged package payload."""

    @classmethod
    def setUpClass(cls):
        cls.packaging = test_packaging.DebPackageTests
        cls.packaging.setUpClass()
        data = test_packaging.pick_member(cls.packaging.members, "data")
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            cls.modes = {m.name.removeprefix("./"): m.mode for m in tar if m.isfile()}

    @classmethod
    def tearDownClass(cls):
        cls.packaging.tearDownClass()

    def test_exec_lines_resolve(self):
        # System interpreters come from declared Depends, not from our payload.
        system = {"/usr/bin/python3"}
        checked = 0
        for unit in sorted((ROOT / "image/overlay/etc/systemd/system").glob("oeg-*.service")):
            for line in unit.read_text().splitlines():
                key, _, value = line.partition("=")
                if key not in ("ExecStart", "ExecStartPre"):
                    continue
                argv = value.split()
                command = argv[0].lstrip("-+!@:")
                if not command.startswith("/usr/"):
                    continue
                with self.subTest(unit=unit.name, command=command):
                    checked += 1
                    if command in system:
                        self.assertEqual(argv[1], "-m")
                        module = argv[2].replace(".", "/")
                        self.assertIn(f"usr/lib/python3/dist-packages/{module}.py", self.modes)
                    else:
                        self.assertEqual(self.modes.get(command.lstrip("/")), 0o755)
        self.assertGreater(checked, 0)


if __name__ == "__main__":
    unittest.main()
