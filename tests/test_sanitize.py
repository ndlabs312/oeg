import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

OEG = Path(__file__).resolve().parents[1]
SCRIPT = OEG / 'image' / 'sanitize-rootfs.sh'
IDENTITY = (
    'etc/ssh/ssh_host_ed25519_key', 'etc/ssh/ssh_host_ed25519_key.pub',
    'etc/ssh/ssh_host_rsa_key', 'etc/oeg/api.token', 'etc/oeg/api.token.tmp',
    'var/lib/dbus/machine-id', 'var/lib/systemd/random-seed',
    'var/lib/systemd/credential.secret', 'var/log/bootstrap.log',
)
KEPT = (
    'root/.ssh/authorized_keys', 'etc/shadow', 'etc/oeg/seed.json',
    'etc/ssh/sshd_config', 'etc/ssh/sshd_config.d/90-oeg.conf',
)


def run(target):
    return subprocess.run(['bash', str(SCRIPT), str(target)], capture_output=True, text=True)


def put(path, text='x\n'):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


class SanitizeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.stage = self.tmp / 'stage'
        self.outside = self.tmp / 'outside'
        for name in IDENTITY + KEPT + ('etc/machine-id', '.oeg-staging-root'):
            put(self.stage / name)
        put(self.outside / 'ssh_host_ed25519_key', 'host\n')
        put(self.outside / 'file', 'host\n')

    def snapshot(self):
        return sorted(str(p.relative_to(self.stage)) for p in self.stage.rglob('*'))

    def assert_outside_untouched(self):
        self.assertEqual(sorted(p.name for p in self.outside.iterdir()), ['file', 'ssh_host_ed25519_key'])
        for path in self.outside.iterdir():
            self.assertEqual(path.read_text(), 'host\n')

    def test_strips_identity_and_keeps_access_and_is_idempotent(self):
        for _ in range(2):
            result = run(self.stage)
            self.assertEqual(result.returncode, 0, result.stderr)
            for name in IDENTITY:
                self.assertFalse(os.path.lexists(self.stage / name), name)
            for name in KEPT:
                self.assertEqual((self.stage / name).read_text(), 'x\n', name)
            machine_id = self.stage / 'etc/machine-id'
            self.assertEqual(machine_id.read_bytes(), b'')
            self.assertEqual(machine_id.stat().st_mode & 0o777, 0o444)

    def test_refuses_root_and_unmarked_or_linked_stage(self):
        (self.tmp / 'slash').symlink_to('/')
        (self.tmp / 'alias').symlink_to(self.stage)
        for target in ('/', '//', self.tmp / 'slash', self.tmp / 'alias', self.outside, ''):
            self.assertNotEqual(run(target).returncode, 0, repr(target))
        self.assertTrue((self.stage / IDENTITY[0]).exists())
        self.assert_outside_untouched()

    def test_refuses_directory_links_that_leave_the_stage(self):
        for name in ('etc', 'etc/ssh', 'etc/oeg', 'var/log', 'var/lib/dbus', 'var/lib/systemd'):
            with self.subTest(name=name):
                path = self.stage / name
                saved = self.tmp / 'saved'
                path.rename(saved)
                path.symlink_to(self.outside)
                before = self.snapshot()
                self.assertNotEqual(run(self.stage).returncode, 0)
                self.assertEqual(self.snapshot(), before)
                self.assert_outside_untouched()
                path.unlink()
                saved.rename(path)

    def test_leaf_links_are_not_written_through(self):
        for name in ('etc/machine-id', 'etc/oeg/api.token', 'etc/ssh/ssh_host_rsa_key'):
            (self.stage / name).unlink()
            (self.stage / name).symlink_to(self.outside / 'file')
        dbus = self.stage / 'var/lib/dbus/machine-id'
        dbus.unlink()
        dbus.symlink_to('/etc/machine-id')
        self.assertEqual(run(self.stage).returncode, 0)
        self.assert_outside_untouched()
        self.assertFalse((self.stage / 'etc/machine-id').is_symlink())
        self.assertFalse(os.path.lexists(self.stage / 'etc/oeg/api.token'))
        self.assertTrue(dbus.is_symlink())

    @unittest.skipUnless(
        shutil.which('unshare') and subprocess.run(
            ['unshare', '-Urm', 'true'], capture_output=True).returncode == 0,
        'unprivileged mount namespaces unavailable')
    def test_refuses_mounts_beneath_the_stage(self):
        result = subprocess.run(
            ['unshare', '-Urm', 'sh', '-c', 'mount --bind "$1" "$2/etc/ssh" && exec bash "$3" "$2"',
             'sh', str(self.outside), str(self.stage), str(SCRIPT)],
            capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('mounted beneath', result.stderr)
        self.assert_outside_untouched()


class BuilderWiringTest(unittest.TestCase):
    builder = (OEG / 'image' / 'build-image.sh').read_text()

    def test_sanitizes_and_trims_before_export(self):
        sanitize = self.builder.index('sanitize-rootfs.sh" "$root"')
        self.assertLess(self.builder.index('chpasswd'), sanitize)
        self.assertLess(sanitize, self.builder.index('tar --numeric-owner'))
        self.assertLess(sanitize, self.builder.index('fstrim "$root"'))
        self.assertLess(self.builder.index('fstrim "$root"'), self.builder.index('qemu-img convert'))

    def test_overlay_does_not_carry_source_ownership(self):
        library = (OEG / 'image' / 'lib-rootfs.sh').read_text()
        self.assertIn('cp -a --no-preserve=ownership "$base/image/overlay/."', library)
        self.assertIn('stage_oeg_payload "$root" "$base"', self.builder)

    def test_hostkey_unit_is_enabled_in_images_only(self):
        unit = (OEG / 'image/overlay-image/etc/systemd/system/oeg-hostkeys.service').read_text()
        self.assertIn('Before=ssh.service', unit)
        self.assertIn('ExecStart=/usr/bin/ssh-keygen -A', unit)
        self.assertFalse((OEG / 'image/overlay/etc/systemd/system/oeg-hostkeys.service').exists())
        plan = subprocess.run(['bash', str(OEG / 'image/build-image.sh'), '--print-plan'],
                              capture_output=True, text=True, check=True).stdout
        self.assertIn('oeg-hostkeys.service', plan)


if __name__ == '__main__':
    unittest.main()
