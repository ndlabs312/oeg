"""Offline checks on the packaged .deb.

These tests build the package with packaging/build-deb.sh (ar+tar path, no
dpkg-deb) into a temporary directory and inspect it with oeg.debtool.

Not covered: installing the package with dpkg, systemd unit execution,
dependency resolution. Those need a Debian guest.
"""

from __future__ import annotations

import io
import os
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

from oeg import debtool

ROOT = Path(__file__).resolve().parent.parent


def tar_member_names(payload: bytes) -> list[str]:
    """Every member name in archive order, normalized and NOT de-duplicated.

    oeg.debtool.read_tar()/read_tar_modes() return dicts, so a path archived
    six times collapses to one key and the repetition becomes invisible. The
    archive regressions need the raw sequence, with paths normalized
    (leading './' and trailing '/' removed) so that './usr' and 'usr/' compare
    equal. Kept local to the tests so the packaging fix stays confined to the
    builder and this module.
    """
    with tarfile.open(fileobj=io.BytesIO(payload)) as tar:
        raw = [member.name for member in tar.getmembers()]
    return [name.lstrip("./").rstrip("/") for name in raw]


def pick_member(members: dict[str, bytes], stem: str) -> bytes:
    """Return the payload for a member stem, whatever its compression.

    `build-deb.sh --build-manual` writes .tar.gz members while dpkg-deb writes
    .tar.xz (or .tar.zst in newer releases), so select by prefix rather than by
    a hard-coded filename. dpkg also strips the './' prefix from member names.
    """
    hits = [name for name in members if name.lstrip("./").startswith(stem + ".tar")]
    if not hits:
        raise AssertionError(f"no {stem}.tar* member in {sorted(members)}")
    return members[hits[0]]


def build_package(directory: Path) -> Path:
    out = directory / "oeg.deb"
    env = dict(os.environ)
    # Force the ar+tar path even where dpkg-deb exists, so the test is uniform.
    env["AR_AVAILABLE"] = "1"
    proc = subprocess.run(
        ["bash", str(ROOT / "packaging" / "build-deb.sh"), "--build-manual", str(out)],
        capture_output=True, text=True, env=env, cwd=ROOT,
    )
    if proc.returncode != 0:
        raise AssertionError(f"build-deb.sh failed: {proc.stderr or proc.stdout}")
    return out


class DebPackageTests(unittest.TestCase):
    """Inspects the staged ar members produced by build-deb.sh.

    AR_AVAILABLE=1 makes build-deb.sh write the members as a plain tar, so this
    suite needs no dpkg-deb/ar and behaves the same on every host.
    """

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.staged = build_package(Path(cls._tmp.name))
        outer = debtool.read_tar(cls.staged.read_bytes())
        cls.members = {name: body for name, (_, body) in outer.items()}
        cls.data_modes = debtool.read_tar_modes(pick_member(cls.members, "data"))
        cls.data = debtool.read_tar(pick_member(cls.members, "data"))
        cls.control = debtool.control_fields(
            debtool.read_tar(pick_member(cls.members, "control"))["./control"][1].decode()
        )

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_archive_layout(self):
        self.assertEqual(self.members["debian-binary"], b"2.0\n")
        # dpkg-deb names these .tar.xz; the manual path writes .tar.gz.
        for stem in ("control", "data"):
            self.assertTrue(
                [n for n in self.members if n.startswith(stem + ".tar")],
                f"no {stem}.tar* member",
            )

    def test_data_root_is_0755(self):
        # Regression: staging under mktemp used to leak 0700 into the archive.
        self.assertEqual(self.data_modes["."], 0o755)

    def test_control_fields(self):
        self.assertEqual(self.control["Package"], "oeg")
        self.assertEqual(self.control["Architecture"], "all")
        self.assertEqual(self.control["Version"], "0.1.0")
        for dep in ("python3", "systemd", "nftables", "iproute2"):
            self.assertIn(dep, self.control["Depends"])
        self.assertTrue(self.control["Description"].startswith("OpenEdge Gate"))
        # dpkg rejects a stanza missing any of these.
        for field in ("Package", "Version", "Architecture", "Maintainer", "Description"):
            self.assertIn(field, self.control)

    def test_postinst_is_executable_and_installed(self):
        control_tar = debtool.read_tar(pick_member(self.members, "control"))
        mode, body = control_tar["./postinst"]
        self.assertEqual(mode, 0o755)
        self.assertIn(b"api.token", body)

    def test_runtime_payload_present(self):
        for name in ("configd.py", "api.py", "firstboot.py", "netd.py", "store.py"):
            self.assertIn(f"./usr/lib/python3/dist-packages/oeg/{name}", self.data)
        self.assertIn("./usr/share/oeg/ui/index.html", self.data)
        # dpkg's --root-owner-group semantics do not touch modes, so the wrapper
        # must be staged 0755 or the unit's ExecStart cannot run.
        self.assertEqual(self.data["./usr/lib/oeg/oeg-netd"][0], 0o755)
        self.assertEqual(
            self.data["./usr/lib/python3/dist-packages/oeg/configd.py"][0], 0o644
        )

    def test_units_go_to_lib_systemd(self):
        for unit in ("oeg-configd", "oeg-firstboot", "oeg-netd"):
            self.assertIn(f"./usr/lib/systemd/system/{unit}.service", self.data)

    def test_no_vendor_strings_in_package(self):
        blob = b"".join(body for _, body in self.data.values())
        for needle in (b"vendor-name-lower", b"Vendor-Name-Mixed", b"VENDOR-NAME-UPPER"):
            self.assertNotIn(needle, blob)

    def test_no_default_credentials(self):
        # Nothing in the package may ship a literal token or password.
        self.assertNotIn("./etc/oeg/api.token", self.data)
        self.assertNotIn("./etc/shadow", self.data)

    def test_install_manifest_matches_payload(self):
        manifest = (ROOT / "packaging" / "debian" / "install").read_text().split()
        # install file alternates source glob / destination
        sources, dests = manifest[0::2], manifest[1::2]
        self.assertEqual(len(sources), len(dests))
        for dest in dests:
            self.assertTrue(
                any(path.startswith(f"./{dest.rstrip('/')}") for path in self.data),
                f"destination {dest} has no payload",
            )

    # --- regressions for the ar+tar packaging defects ---------------------

    def test_data_archive_has_no_duplicate_members(self):
        """Regression: tar -T was fed a list containing '.', so tar recursed and
        archived every file once per ancestor directory (up to six times)."""
        names = tar_member_names(pick_member(self.members, "data"))
        self.assertEqual(
            len(names), len(set(names)),
            "data.tar.gz contains repeated members: "
            f"{len(names) - len(set(names))} extra",
        )

    def test_data_archive_has_no_debian_metadata(self):
        """Regression: the 'through .' walk pulled DEBIAN/ back into the data
        archive even though the file list pruned it."""
        names = tar_member_names(pick_member(self.members, "data"))
        leaked = [n for n in names if n == "DEBIAN" or n.startswith("DEBIAN/")]
        self.assertEqual(leaked, [], f"DEBIAN metadata leaked into data.tar.gz: {leaked}")

    def test_control_archive_is_exactly_control_and_postinst(self):
        names = tar_member_names(pick_member(self.members, "control"))
        # dpkg-deb includes a root './' directory entry; the manual path omits
        # it. Only the file contract matters: exactly control and postinst.
        self.assertEqual(sorted(n for n in names if n), ["control", "postinst"])

    def test_oeg_deploy_wrapper_is_staged_executable(self):
        """Regression: oeg-deploy.service runs /usr/lib/oeg/oeg-deploy but the
        builder only staged oeg-netd and oeg-token-init."""
        self.assertIn("./usr/lib/oeg/oeg-deploy", self.data)
        self.assertEqual(self.data["./usr/lib/oeg/oeg-deploy"][0], 0o755)

    def test_all_oeg_owned_executables_are_0755(self):
        for name, (mode, _) in self.data.items():
            if name.startswith("./usr/lib/oeg/"):
                self.assertEqual(mode, 0o755, f"{name} is not executable")

    def test_service_entry_points_resolve_to_payload(self):
        """Every OEG-owned ExecStart command must exist in the payload.

        Scoped to /usr/lib/oeg/ rather than all of /usr/, because a bare /usr/
        prefix also matches system programs (/usr/bin/python3) that come from
        declared dependencies.
        """
        names = set(tar_member_names(pick_member(self.members, "data")))
        units = sorted((ROOT / "image/overlay/etc/systemd/system").glob("oeg-*.service"))
        self.assertTrue(units, "no oeg-*.service units found")
        checked = 0
        for unit in units:
            for line in unit.read_text().splitlines():
                if not line.startswith("ExecStart="):
                    continue
                command = line.split("=", 1)[1].split()[0]
                if not command.startswith("/usr/lib/oeg/"):
                    continue
                checked += 1
                self.assertIn(
                    command.lstrip("/"), names,
                    f"{unit.name} ExecStart {command} is not in the package payload",
                )
        self.assertGreater(checked, 0, "no OEG-owned ExecStart lines were checked")

    def test_manifest_wrapper_glob_matches_payload(self):
        wrappers = sorted(p.name for p in (ROOT / "image/overlay/usr/lib/oeg").iterdir())
        staged = sorted(
            Path(n).name for n in self.data if n.startswith("./usr/lib/oeg/")
        )
        self.assertEqual(staged, wrappers)


class DebToolTests(unittest.TestCase):
    def test_rejects_non_ar(self):
        with self.assertRaises(debtool.DebError):
            debtool.read_members(b"not an archive")

    def test_rejects_truncated(self):
        blob = b"!<arch>\n" + b"short"
        with self.assertRaises(debtool.DebError):
            debtool.read_members(blob)

    def test_control_fields_folds_continuation(self):
        text = "Package: x\nDescription: short\n long line\n"
        self.assertEqual(debtool.control_fields(text)["Description"], "short\nlong line")


if __name__ == "__main__":
    unittest.main()
