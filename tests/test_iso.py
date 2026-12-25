import os
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

IMAGE = Path(__file__).resolve().parents[1] / 'image'


class LiveIsoRecipeTest(unittest.TestCase):
    def test_plan_is_offline_and_clean(self):
        plan = subprocess.run(['bash', str(IMAGE / 'build-iso.sh'), '--print-plan'],
                              capture_output=True, text=True, check=True).stdout
        for text in ('live-boot', 'frr', 'oeg-hostkeys.service', 'no seed'):
            self.assertIn(text, plan)

    def test_builder_offers_no_lab_access(self):
        result = subprocess.run(['bash', str(IMAGE / 'build-iso.sh'), '--lab-access', '--print-plan'],
                                capture_output=True)
        self.assertEqual(result.returncode, 2)

    def test_menu_is_safe_on_both_consoles(self):
        menu = (IMAGE / 'iso' / 'grub.cfg').read_text()
        for text in ('terminal_output console serial', 'nopersistence', 'noswap', 'noresume',
                     'systemd.gpt_auto=0', 'console=tty0 console=ttyS0'):
            self.assertIn(text, menu)
        self.assertIn('search --no-floppy --label OEG_LIVE --set=root', menu)
        self.assertIn('live-media=/dev/disk/by-label/OEG_LIVE', menu)

    def test_guided_setup_is_shipped_and_starts_normal_services(self):
        overlay = IMAGE / 'iso' / 'overlay'
        setup = overlay / 'usr/lib/oeg-live/network-setup'
        console = (overlay / 'usr/lib/oeg-live/console-setup').read_text()
        self.assertTrue(os.access(setup, os.X_OK))
        self.assertEqual(subprocess.run(['bash', '-n', str(setup)]).returncode, 0)
        self.assertIn('/usr/lib/oeg-live/network-setup', console)
        self.assertIn('systemctl start oeg-firstboot.service', setup.read_text())
        self.assertIn('systemctl start oeg-netd.service', setup.read_text())
        self.assertIn('systemctl start oeg-deploy.service', setup.read_text())

    def test_guided_setup_writes_schema_valid_seed(self):
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            root = tmp / 'root'
            sysnet = tmp / 'sys-class-net'
            fakebin = tmp / 'bin'
            (root / 'etc/oeg').mkdir(parents=True)
            (root / 'var/lib/oeg').mkdir(parents=True)
            for dev, mac in (('eth0', '02:00:00:00:00:10'), ('eth1', '02:00:00:00:00:11')):
                (sysnet / dev).mkdir(parents=True)
                (sysnet / dev / 'address').write_text(mac + '\n')
            fakebin.mkdir()
            (fakebin / 'ip').write_text(
                '#!/bin/sh\nprintf "%s\\n" "1: lo: <LOOPBACK>" "2: eth0@if2: <BROADCAST>" "3: eth1@if3: <BROADCAST>"\n')
            (fakebin / 'systemctl').write_text(
                '#!/bin/sh\n'
                'printf "%s\\n" "$*" >> "$OEG_TEST_LOG"\n'
                'if [ "$2" = oeg-firstboot.service ]; then touch "$OEG_LIVE_ROOT/var/lib/oeg/current"; fi\n'
                'exit 0\n')
            for path in (fakebin / 'ip', fakebin / 'systemctl'):
                path.chmod(0o755)
            log = tmp / 'systemctl.log'
            env = os.environ | {
                'OEG_LIVE_ROOT': str(root),
                'OEG_SYS_CLASS_NET': str(sysnet),
                'OEG_TEST_LOG': str(log),
                'PATH': f'{fakebin}:/usr/bin:/bin',
            }
            result = subprocess.run(
                [str(IMAGE / 'iso/overlay/usr/lib/oeg-live/network-setup')],
                input='0\n1\n\n\n\n\n', text=True, capture_output=True, env=env,
            )
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            seed = json.loads((root / 'etc/oeg/seed.json').read_text())
            from oeg import schema
            schema.validate(seed['gateway']['inline_config'])
            self.assertEqual(seed['gateway']['inline_config']['interfaces'][0]['device'], 'eth0')
            self.assertEqual(seed['gateway']['inline_config']['interfaces'][1]['device'], 'eth1')
            self.assertIn('start oeg-deploy.service', log.read_text())

    def test_prompts_do_not_wait_for_the_other_console(self):
        script = (IMAGE / 'iso/overlay/usr/lib/oeg-live/network-setup').read_text()
        prompts = script.index('mapfile -t devices')
        self.assertIn('flock -u 8', script[:prompts])
        self.assertNotIn('flock 8', script[prompts:script.index('valid_gateway "$gateway"')])

    def test_console_setup_has_no_autologin_or_shell(self):
        overlay = IMAGE / 'iso' / 'overlay'
        script = overlay / 'usr/lib/oeg-live/console-setup'
        self.assertTrue(os.access(script, os.X_OK))
        text = script.read_text()
        self.assertEqual(subprocess.run(['bash', '-n', str(script)]).returncode, 0)
        self.assertIn('exec /bin/login', text)
        for path in overlay.rglob('*.conf'):
            self.assertNotIn('--autologin', path.read_text())


if __name__ == '__main__':
    unittest.main()
