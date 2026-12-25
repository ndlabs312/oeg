"""Disk installer: disk selection, confirmation and verification. No disk access."""
import hashlib
import json
import subprocess
import tempfile
import unittest
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

ISO = Path(__file__).resolve().parents[1] / 'image/iso'
OVERLAY = ISO / 'overlay'


def load():
    path = OVERLAY / 'usr/lib/oeg-live/install-to-disk'
    loader = SourceFileLoader('oeg_installer', str(path))
    module = module_from_spec(spec_from_loader('oeg_installer', loader))
    loader.exec_module(module)
    return module


installer = load()
GIB = installer.GIB


def node(name, kind='disk', size=16 * GIB, children=None, **extra):
    data = {'name': name, 'path': f'/dev/{name}', 'type': kind, 'size': size, 'ro': False,
            'rm': False, 'tran': 'sata', 'mountpoints': [None], **extra}
    if children:
        data['children'] = children
    return data


def offered(tree, source='sr0', holders=lambda _: False, busy=lambda _: False):
    good, _ = installer.eligible_disks(tree, source, 8 * GIB, holders=holders, busy=busy)
    return [d['name'] for d in good]


class SelectionTests(unittest.TestCase):
    def test_blank_disk_is_offered(self):
        self.assertEqual(offered([node('sda'), node('vda'), node('nvme0n1')]),
                         ['sda', 'vda', 'nvme0n1'])

    def test_unsuitable_disks_are_excluded(self):
        part = lambda **kw: [node('sda1', 'part', GIB, **kw)]
        for disk in (
            node('sr0', 'rom'), node('loop0', 'loop'), node('md0', 'raid1'), node('dm-0'),
            node('sda', ro=True), node('sda', rm=True), node('sda', tran='usb'),
            node('sda', size=4 * GIB), node('sda', fstype='swap'), node('sda', label='OEG_LIVE'),
            node('sda', children=part(mountpoints=['/mnt'])),
            node('sda', children=part(mountpoints=['[SWAP]'], fstype='swap')),
            node('sda', children=part(fstype='LVM2_member')),
            node('sda', children=part(ro=True)),
            node('sda', children=[node('vg-root', 'lvm', GIB)]),
        ):
            with self.subTest(disk=disk):
                self.assertEqual(offered([disk], source='other'), [])

    def test_source_held_and_busy_disks_are_excluded(self):
        self.assertEqual(offered([node('sda')], source='sda'), [])
        self.assertEqual(offered([node('sda')], holders=lambda _: True), [])
        self.assertEqual(offered([node('sda')], busy=lambda _: True), [])

    def test_source_partition_resolves_to_its_disk(self):
        tree = [node('sda', children=[node('sda1', 'part')]), node('sdb')]
        self.assertEqual(installer.source_disk(tree, '/dev/sda1'), 'sda')
        with self.assertRaises(installer.InstallError):
            installer.source_disk(tree, '/dev/sdz')

    def test_fingerprint_detects_changes(self):
        before = installer.fingerprint(node('sda', serial='A'))
        for changed in (node('sda', serial='B'), node('sda', serial='A', size=8 * GIB),
                        node('sda', serial='A', children=[node('sda1', 'part')])):
            self.assertNotEqual(installer.fingerprint(changed), before)

    def test_confirmation_is_exact(self):
        disk = node('sda', serial='VB123')
        self.assertTrue(installer.confirmed('ERASE VB123', disk))
        for answer in ('', 'ERASE', 'erase VB123', 'ERASE sda', 'ERASE VB123 '):
            self.assertFalse(installer.confirmed(answer, disk))
        self.assertTrue(installer.confirmed('ERASE vda', node('vda')))


class PayloadTests(unittest.TestCase):
    def test_digest_and_size_are_checked(self):
        with tempfile.TemporaryDirectory() as tmp:
            medium = Path(tmp)
            (medium / 'install').mkdir()
            squash = medium / 'install/rootfs.squashfs'
            squash.write_bytes(b'payload')
            meta = {'sha256': hashlib.sha256(b'payload').hexdigest(), 'size': 7,
                    'expanded_bytes': 100}
            (medium / 'install/payload.json').write_text(json.dumps(meta))
            self.assertEqual(installer.load_payload(medium)['path'], squash)
            for damaged in (b'payloae', b'payload!'):
                squash.write_bytes(damaged)
                with self.assertRaises(installer.InstallError):
                    installer.load_payload(medium)


class GrubTests(unittest.TestCase):
    OPTIONS = 'root=UUID=abc ro net.ifnames=0 biosdevname=0 console=tty0 console=ttyS0,115200n8'

    def check(self, options, initrd='initrd.img-6'):
        with tempfile.TemporaryDirectory() as tmp:
            for name in ('vmlinuz-6', 'initrd.img-6'):
                (Path(tmp) / name).touch()
            text = (f"menuentry 'x' {{\n  linux /boot/vmlinuz-6 {options}\n"
                    f'  initrd /boot/{initrd}\n}}\n')
            installer.check_grub_config(text, 'abc', Path(tmp))

    def test_good_entry(self):
        self.check(self.OPTIONS)

    def test_bad_entries(self):
        for options in (self.OPTIONS + ' boot=live', self.OPTIONS + ' oeg.install=1',
                        self.OPTIONS.replace('UUID=abc', 'UUID=def'),
                        self.OPTIONS.replace('net.ifnames=0 ', '')):
            with self.assertRaises(installer.InstallError):
                self.check(options)
        with self.assertRaises(installer.InstallError):
            self.check(self.OPTIONS, initrd='initrd.img-5')


class BootChoiceTests(unittest.TestCase):
    def test_generator_needs_the_exact_flag(self):
        generator = OVERLAY / 'usr/lib/systemd/system-generators/oeg-install-generator'
        for cmdline, expected in (('boot=live oeg.install=1', True), ('boot=live', False),
                                  ('boot=live oeg.install=10', False)):
            with tempfile.TemporaryDirectory() as tmp:
                (Path(tmp) / 'cmdline').write_text(cmdline + '\n')
                subprocess.run([str(generator), tmp, tmp, tmp], check=True,
                               env={'OEG_CMDLINE': f'{tmp}/cmdline', 'PATH': '/usr/bin:/bin'})
                self.assertEqual((Path(tmp) / 'default.target').is_symlink(), expected, cmdline)

    def test_menu_order_and_install_entry(self):
        menu = (ISO / 'grub.cfg').read_text()
        entries = [line.split('"')[1] for line in menu.splitlines() if line.startswith('menuentry')]
        self.assertEqual(entries, ['Try OpenEdge Gate (live)', 'Install OpenEdge Gate to disk',
                                   'Try OpenEdge Gate (live, copy to RAM)'])
        self.assertIn('set default=0\nset timeout=10', menu)
        self.assertEqual(menu.count('linux /live/vmlinuz $live oeg.install=1\n'), 1)
        self.assertEqual(menu.count('oeg.install=1'), 1)


if __name__ == '__main__':
    unittest.main()
