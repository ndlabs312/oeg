"""Ownership manifest: removing a section undoes what deploy installed, and
nothing else. Also checks guest-verify.sh stays inert off a guest.
"""
import json
import os
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from oeg import deploy
from oeg.store import Store
from tests import test_deploy_coverage as coverage

ROOT = Path(__file__).parent.parent

# step -> (document keys whose removal drops it, unit that must be disabled)
SECTIONS = {
    "dhcp": (("dhcp", "dns"), "dnsmasq"),
    "snmp": (("monitoring",), "snmpd"),
    "sflow": (("monitoring",), "hsflowd"),
    "ntp": (("system.ntp",), "chronyd"),
    "routing": (("routing",), "frr"),
    "ha": (("ha",), "keepalived"),
}


def without(*keys):
    doc = json.loads(json.dumps(coverage.FULL))
    for key in keys:
        parent, _, child = key.partition(".")
        if child:
            doc[parent].pop(child)
        else:
            doc.pop(parent)
    return doc


class ManifestTests(coverage.StepMatrixTests):
    def manifest(self):
        return json.loads((deploy.MANIFEST).read_text())

    def owned_by(self, step):
        return [Path(p) for p, s in self.manifest().items() if s == step]

    def commit_and_apply(self, doc, run=None):
        Store(self.state).commit_document(doc, "change")
        self.calls.clear()
        return self.run_deploy(apply=True, run=run)

    def test_install_records_every_installed_path(self):
        self.run_deploy(apply=True)
        self.assertEqual(set(self.manifest().values()), {*SECTIONS, "vpn"})
        for path, step in self.manifest().items():
            self.assertTrue(Path(path).is_file(), path)
            self.assertIn(Path(path), deploy._installable(step))

    def test_removing_each_section_removes_its_path_and_disables_the_unit(self):
        for step, (keys, unit) in SECTIONS.items():
            with self.subTest(step=step):
                self.commit_and_apply(coverage.FULL)
                paths = self.owned_by(step)
                self.assertTrue(paths)
                rows = self.commit_and_apply(without(*keys))
                self.assertEqual(self.statuses(rows)[step], "OK")
                self.assertIn(["systemctl", "disable", "--now", unit], self.calls)
                self.assertFalse(any(p.exists() for p in paths))
                self.assertEqual(self.owned_by(step), [])
                # Second run owns nothing: plain skip, nothing stopped again.
                self.calls.clear()
                rows = self.run_deploy(apply=True)
                self.assertEqual(self.statuses(rows)[step], "SKIP")
                self.assertNotIn(["systemctl", "disable", "--now", unit], self.calls)

    def test_removing_vpn_terminates_tunnels_and_deletes_secrets(self):
        self.run_deploy(apply=True)
        paths = self.owned_by("vpn")
        self.commit_and_apply(without("vpn"))
        self.assertEqual(
            [c for c in self.calls if c[0] == "swanctl"],
            [["swanctl", "--terminate", "--ike", "spoke-a"],
             ["swanctl", "--terminate", "--ike", "spoke-b"],
             ["swanctl", "--load-all", "--clear"]])
        self.assertFalse(any(p.exists() for p in paths))

    def test_distro_file_is_restored_and_unowned_files_are_untouched(self):
        self.snmp_conf.parent.mkdir(parents=True)
        self.snmp_conf.write_text("distro default\n")
        self.snmp_conf.chmod(0o600)
        bystander = self.snmp_conf.parent / "snmp.conf"
        bystander.write_text("never ours\n")
        self.run_deploy(apply=True)
        self.run_deploy(apply=True)  # must not back up OEG's own output
        self.assertNotEqual(self.snmp_conf.read_text(), "distro default\n")
        self.commit_and_apply(without("monitoring"))
        self.assertEqual(self.snmp_conf.read_text(), "distro default\n")
        self.assertEqual(self.snmp_conf.stat().st_mode & 0o777, 0o600)
        self.assertEqual(bystander.read_text(), "never ours\n")
        self.assertEqual(list(deploy.ORIG_DIR.iterdir()), [])

    def test_never_installed_distro_file_survives_an_absent_section(self):
        self.snmp_conf.parent.mkdir(parents=True)
        self.snmp_conf.write_text("distro default\n")
        self.commit_and_apply(without("monitoring"))
        self.assertEqual(self.snmp_conf.read_text(), "distro default\n")

    def test_missing_tool_with_section_present_removes_nothing(self):
        self.run_deploy(apply=True)
        self.tools.pop("snmpd")
        self.run_deploy(apply=True)
        self.assertTrue(self.snmp_conf.is_file())

    def test_uninstalled_daemon_still_has_its_config_removed(self):
        self.run_deploy(apply=True)
        self.tools.pop("snmpd")
        self.commit_and_apply(without("monitoring"))
        self.assertFalse(self.snmp_conf.exists())
        self.assertNotIn(["systemctl", "disable", "--now", "snmpd"], self.calls)

    def test_failed_stop_keeps_the_entry_for_retry(self):
        self.run_deploy(apply=True)
        stop = ["systemctl", "disable", "--now", "snmpd"]
        with self.assertRaises(deploy.DeployError):
            self.commit_and_apply(without("monitoring"), run=self.rejecting(stop))
        self.assertTrue(self.snmp_conf.is_file())
        self.assertEqual(self.owned_by("snmp"), [self.snmp_conf])
        self.run_deploy(apply=True)
        self.assertFalse(self.snmp_conf.exists())

    def test_plan_mode_removes_nothing(self):
        self.run_deploy(apply=True)
        Store(self.state).commit_document(without("monitoring"), "change")
        self.calls.clear()
        rows = self.run_deploy(apply=False)
        self.assertIn("would remove", {n: d for n, _, d in rows}["snmp"])
        self.assertTrue(self.snmp_conf.is_file())
        self.assertEqual(self.calls, [])

    def test_tampered_manifest_cannot_delete_outside_the_step(self):
        self.run_deploy(apply=True)
        victim = self.tmp / "victim"
        victim.write_text("keep")
        path = deploy.MANIFEST
        path.write_text(json.dumps(dict(self.manifest(), **{str(victim): "snmp"})))
        with self.assertRaisesRegex(deploy.DeployError, "never installs"):
            self.commit_and_apply(without("monitoring"))
        self.assertEqual(victim.read_text(), "keep")

    def test_symlinked_manifest_is_replaced_not_followed(self):
        victim = self.tmp / "victim"
        victim.write_text("{}")
        deploy.MANIFEST.parent.mkdir()
        os.symlink(victim, deploy.MANIFEST)
        self.run_deploy(apply=True)
        self.assertEqual(victim.read_text(), "{}")
        self.assertFalse((deploy.MANIFEST).is_symlink())

    def test_manifest_planted_in_the_state_directory_is_ignored(self):
        self.run_deploy(apply=True)
        planted = self.state / "rendered" / "owned.json"
        planted.write_text(json.dumps({str(self.snmp_conf): "ha"}))
        self.commit_and_apply(without("monitoring"))
        self.assertFalse(self.snmp_conf.exists())
        self.assertEqual(self.owned_by("snmp"), [])

    def test_corrupt_manifest_fails_loudly(self):
        deploy.MANIFEST.parent.mkdir()
        (deploy.MANIFEST).write_text("not json")
        with self.assertRaisesRegex(deploy.DeployError, "manifest is unreadable"):
            self.run_deploy(apply=True)


class GuestVerifyTests(unittest.TestCase):
    def test_skips_cleanly_without_a_guest(self):
        env = {k: v for k, v in os.environ.items() if k != "OEG_GUEST"}
        proc = subprocess.run(["bash", str(ROOT / "scripts/guest-verify.sh")],
                              capture_output=True, text=True, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(proc.stdout.startswith("SKIP"), proc.stdout)


# Run only this module's tests; the base classes are collected from their own.
for _name in dir(coverage.StepMatrixTests):
    if _name.startswith("test_") and _name not in vars(ManifestTests):
        setattr(ManifestTests, _name, None)


if __name__ == "__main__":
    unittest.main()
