#!/usr/bin/env python3
"""Install the ISO to a throwaway QEMU/KVM disk, then boot and use that disk.

Disks are sparse files in a private work directory; no physical device is
attached. NICs are offline (restrict=on). A second, installable disk with known
contents is attached as a control and must not change.

Phases: cancel and wrong confirmation (target unchanged), install, first boot
with setup, a policy commit and rollback through the API, two reboots.
"""
import argparse
import base64
import hashlib
import re
import secrets
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from iso_boot_test import OVMF, Console, guest_values

GUEST = r'''
echo "state=$(systemctl is-system-running --wait)"
echo "failed=$(systemctl --failed --no-legend | wc -l)"
echo "failed_units=$(systemctl --failed --no-legend --plain | cut -d' ' -f1 | tr '\n' ',')"
echo "rootfs=$(findmnt -no FSTYPE /)"
echo "root_disk=$(lsblk -dno SERIAL /dev/$(lsblk -no PKNAME $(findmnt -no SOURCE /)))"
echo "esp=$(findmnt -no FSTYPE /boot/efi)"
echo "efi=$(test -d /sys/firmware/efi && echo yes || echo no)"
echo "live_cmdline=$(grep -Ec 'boot=live|oeg.install|toram' /proc/cmdline)"
echo "live_packages=$(dpkg-query -W -f='${Status}\n' 'live-boot*' 2>/dev/null | grep -c ' installed' || true)"
echo "installer_present=$(test -e /usr/lib/oeg-live/install-to-disk && echo yes || echo no)"
echo "marker=$(test -e /var/lib/oeg/setup-complete && echo yes || echo no)"
echo "revision=$(cat /var/lib/oeg/current)"
for u in oeg-configd oeg-netd oeg-deploy oeg-runtime-apply ssh; do echo "unit:$u=$(systemctl is-active $u)"; done
echo "addresses=$(ip -br -4 addr show scope global | awk '{print $3}' | sort | tr '\n' ',')"
echo "default_route=$(ip -4 route show default | awk '{print $3}')"
echo "ipv4_forward=$(cat /proc/sys/net/ipv4/ip_forward)"
echo "nft_forward_drop=$(nft list chain inet oeg forward | grep -c 'policy drop' || true)"
echo "nft_ssh_accept=$(nft list chain inet oeg forward | grep -Ec 'tcp dport (\{ 22 \}|22) accept' || true)"
echo "nft_nat=$(nft list table ip oeg_nat | grep -c masquerade || true)"
echo "id_machine=$(sha256sum /etc/machine-id | cut -c1-16)"
echo "id_hostkey=$(sha256sum /etc/ssh/ssh_host_ed25519_key.pub | cut -c1-16)"
echo "id_token=$(sha256sum /etc/oeg/api.token | cut -c1-16)"
'''

API = r'''
import json, sys, urllib.request
token = open('/etc/oeg/api.token').read().strip()
def call(path, body=None):
    request = urllib.request.Request('http://127.0.0.1:8080/api/v1/' + path,
        data=None if body is None else json.dumps(body).encode(),
        headers={'Authorization': 'Bearer ' + token})
    try:
        return json.load(urllib.request.urlopen(request, timeout=120))
    except urllib.error.HTTPError as exc:
        sys.exit(f'{path}: {exc.code} {exc.read().decode()}')
def commit(note):
    config = call('config')['config']
    config.pop('_warnings', None)
    config['firewall']['policies'].append({'name': 'lan-to-wan-ssh', 'from': 'lan', 'to': 'wan',
        'action': 'accept', 'services': [{'proto': 'tcp', 'port': 22}]})
    call('candidate', config)
    return call('commit', {'note': note})
def loaded():
    import subprocess
    text = subprocess.run(['nft', 'list', 'chain', 'inet', 'oeg', 'forward'],
                          capture_output=True, text=True, check=True).stdout
    return 'dport 22 ' in text or 'dport { 22 }' in text
base = call('config')['revision']
result = commit('add ssh')
print(f"api_commit_applied={result['applied']}")
print(f"api_commit_loaded={loaded()}")
result = call('rollback', {'revision': base})
print(f"api_rollback_applied={result['applied']}")
print(f"api_rollback_removed={not loaded()}")
result = commit('add ssh again, must survive reboot')
print(f"api_second_applied={result['applied']}")
if not result['applied']:
    print('api_apply_detail=' + json.dumps(result['apply']))
'''


def digest(path):
    value = hashlib.sha256()
    with path.open('rb') as handle:
        for chunk in iter(lambda: handle.read(1 << 22), b''):
            value.update(chunk)
    return value.hexdigest()


class VM:
    def __init__(self, work, firmware, iso, disks, log):
        command = ['qemu-system-x86_64', '-enable-kvm', '-m', '2048', '-smp', '2', '-display', 'none',
                   '-serial', 'stdio', '-monitor', 'none', '-device', 'ahci,id=ahci']
        for index, (path, serial) in enumerate(disks):
            command += ['-drive', f'if=none,id=d{index},format=raw,file={path}', '-device',
                        f'ide-hd,drive=d{index},bus=ahci.{index},serial={serial}'
                        + (',bootindex=1' if index == 0 and iso is None else '')]
        for index in (0, 1):
            command += ['-netdev', f'user,id=n{index},restrict=on',
                        '-device', f'e1000,netdev=n{index},mac=52:54:00:0e:60:0{index}']
        if iso:
            command += ['-cdrom', str(iso), '-boot', 'd']
        if firmware == 'uefi':
            # Fresh variables on every start: only the fallback path can boot.
            shutil.copy(OVMF / 'OVMF_VARS.4m.fd', work / 'vars.fd')
            command += ['-drive', f'if=pflash,format=raw,readonly=on,file={OVMF / "OVMF_CODE.4m.fd"}',
                        '-drive', f'if=pflash,format=raw,file={work / "vars.fd"}']
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT)
        self.console = Console(self.process)
        self.log = log

    def expect(self, pattern, timeout=60):
        before = self.console.text
        match = self.console.expect(pattern, timeout)
        self.log.write(match.string[:match.end()])
        self.log.flush()
        return match

    def send(self, text):
        self.console.send(text)

    def powered_off(self):
        end = time.monotonic() + 180
        while self.process.poll() is None:
            if time.monotonic() > end:
                raise SystemExit('FAIL guest did not power off')
            # keep draining the console so the guest is never blocked
            try:
                self.console.expect(r'(?!x)x', 1)
            except SystemExit:
                pass

    def kill(self):
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait()


def installer(vm, *, answer):
    """Drive the wizard on the serial console; answer=None means confirm."""
    vm.expect('Try OpenEdge Gate', 90)
    vm.send('\x1b[B')
    time.sleep(0.5)
    vm.send('\r')
    vm.expect('Press Enter to run the installer on this console', 120)
    time.sleep(1)
    vm.send('\r')
    listing = vm.expect(r'(?s)^(.*?)Disk number \(Enter to cancel\): ', 180).group(1)
    offered = dict((serial, number) for number, serial in
                   re.findall(r'\[(\d+)\][^\n]*\n[^\n]*serial: (\S+)', listing))
    if 'OEGTARGET' not in offered:
        raise SystemExit(f'FAIL target not offered:\n{listing}')
    vm.send(offered['OEGTARGET'] + '\r')
    vm.expect('to continue, or press Enter to cancel: ', 30)
    vm.send(('ERASE OEGTARGET' if answer is None else answer) + '\r')
    if answer is None:
        vm.expect('Installation complete and verified', 1200)
    else:
        vm.expect('cancelled. No disk was written', 30)
    vm.expect('shut down or  r  to reboot: ', 60)
    vm.send('s\r')
    vm.powered_off()
    return sorted(offered)


def login(vm, name, password):
    vm.expect('login: ', 240)
    vm.send(name + '\r')
    vm.expect('Password: ', 30)
    vm.send(password + '\r')
    vm.expect(r'\$ ', 60)
    vm.send('stty -echo\r')
    time.sleep(0.5)


def root_run(vm, password, script, interpreter='sh', timeout=300):
    payload = base64.b64encode(script.encode()).decode()
    vm.send('rm -f /tmp/oeg-check\r')
    # Several short lines: the tty line discipline truncates very long ones.
    for start in range(0, len(payload), 512):
        vm.send(f"printf %s {payload[start:start + 512]} >> /tmp/oeg-check\r")
        time.sleep(0.05)
    vm.send(f"base64 -d /tmp/oeg-check > /tmp/oeg-run; sudo -k -S -p SUDO: {interpreter} /tmp/oeg-run; "
            "echo RESULT=$?\r")
    vm.expect('SUDO:', 60)
    vm.send(password + '\r')
    match = vm.expect(r'(?s)^(.*)RESULT=(\d+)', timeout)
    if match.group(2) != '0':
        raise SystemExit(f'FAIL guest script exit {match.group(2)}:\n{match.group(1)[-3000:]}')
    return guest_values(match.group(1))


def check(values, expected, phase):
    wrong = {k: (values.get(k), v) for k, v in expected.items() if values.get(k) != v}
    if wrong:
        raise SystemExit(f'FAIL {phase} (got, wanted): {wrong}\n{values}')
    print(f'PASS {phase}', flush=True)


def refusal(vm, pattern):
    """Choose Install and expect the wizard to stop before any question."""
    vm.expect('Try OpenEdge Gate', 90)
    vm.send('\x1b[B')
    time.sleep(0.5)
    vm.send('\r')
    vm.expect('Press Enter to run the installer on this console', 120)
    time.sleep(1)
    vm.send('\r')
    text = vm.expect(r'(?s)^(.*?)shut down or  r  to reboot: ', 180).group(1)
    if not re.search(pattern, text) or 'Disk number' in text:
        raise SystemExit(f'FAIL expected refusal {pattern!r}:\n{text}')
    vm.send('s\r')
    vm.powered_off()


def failures(work, firmware, iso, log):
    """Refusals, the default entry, and interrupted install and first boot."""
    target, control, small = work / 'target.raw', work / 'control.raw', work / 'small.raw'
    for path, size in ((target, 16), (control, 9), (small, 2)):
        with path.open('wb') as handle:
            handle.truncate(size << 30)
    subprocess.run(['mkfs.ext4', '-q', '-F', '-L', 'CONTROL', str(control)], check=True)
    blank, untouched, tiny = digest(target), digest(control), digest(small)
    both = [(target, 'OEGTARGET'), (control, 'OEGCONTROL')]
    vm = None
    try:
        vm = VM(work, firmware, iso, both, log)
        vm.expect('New administrator name: ', 180)  # no key: the menu times out
        vm.kill()
        check({'target': digest(target), 'control': digest(control)},
              {'target': blank, 'control': untouched}, 'default entry is live and writes nothing')

        vm = VM(work, firmware, iso, [], log)
        refusal(vm, 'No disk can be used')
        print('PASS no disk')
        vm = VM(work, firmware, iso, [(small, 'OEGSMALL')], log)
        refusal(vm, r'(?s)smaller than.*No disk can be used')
        check({'small': digest(small)}, {'small': tiny}, 'undersized disk refused')

        damaged = work / 'damaged.iso'
        data = iso.read_bytes()
        at = data.index(b'{"sha256": "') + len(b'{"sha256": "')
        damaged.write_bytes(data[:at] + (b'0' if data[at:at + 1] != b'0' else b'1') + data[at + 1:])
        vm = VM(work, firmware, damaged, both, log)
        refusal(vm, 'failed its SHA-256 check')
        check({'target': digest(target), 'control': digest(control)},
              {'target': blank, 'control': untouched}, 'damaged payload refused')

        # Power loss in the middle of copying, then a reinstall of the same disk.
        vm = VM(work, firmware, iso, both, log)
        vm.expect('Try OpenEdge Gate', 90)
        vm.send('\x1b[B')
        time.sleep(0.5)
        vm.send('\r')
        vm.expect('Press Enter to run the installer', 120)
        time.sleep(1)
        vm.send('\r')
        listing = vm.expect(r'(?s)^(.*?)Disk number', 180).group(1)
        number = re.findall(r'\[(\d+)\][^\n]*\n[^\n]*serial: OEGTARGET', listing)[0]
        vm.send(number + '\r')
        vm.expect('press Enter to cancel: ', 30)
        vm.send('ERASE OEGTARGET\r')
        vm.expect('Copying the system', 120)
        time.sleep(3)
        vm.kill()
        check({'control': digest(control)}, {'control': untouched},
              'interrupted install leaves control disk unchanged')
        vm = VM(work, firmware, iso, both, log)
        installer(vm, answer=None)
        print('PASS reinstall over the interrupted disk')

        # Power loss after the administrator exists, before the network is set.
        vm = VM(work, firmware, None, both, log)
        name, password = 'labadmin', secrets.token_hex(12)
        vm.expect('New administrator name: ', 240)
        vm.send(name + '\r')
        vm.expect('New password: ', 30)
        vm.send(password + '\r')
        vm.expect('Retype new password: ', 30)
        vm.send(password + '\r')
        vm.expect('LAN interface number', 60)
        time.sleep(15)  # let the account reach the disk
        vm.kill()
        vm = VM(work, firmware, None, both, log)
        seen = vm.expect(r'(?s)^(.*?)LAN interface number', 240).group(1)
        if 'New administrator name' in seen:
            raise SystemExit('FAIL administrator was asked for again')
        vm.send('0\r1\r192.168.10.1/24\r10.0.3.15/24\r10.0.3.2\r\r')
        vm.expect('Gateway is active', 240)
        login(vm, name, password)
        check(root_run(vm, password, GUEST), {'marker': 'yes', 'revision': '1', 'failed': '0',
              'addresses': '10.0.3.15/24,192.168.10.1/24,'}, 'interrupted first boot resumes')
        vm.send('sudo -k -S -p SUDO: poweroff\r')
        vm.expect('SUDO:', 30)
        vm.send(password + '\r')
        vm.powered_off()
        check({'control': digest(control)}, {'control': untouched}, 'control disk unchanged at end')
    finally:
        if vm:
            vm.kill()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('iso', type=Path)
    parser.add_argument('--firmware', choices=('bios', 'uefi'), default='bios')
    parser.add_argument('--log', type=Path, required=True, help='serial console transcript')
    parser.add_argument('--workdir', type=Path, help='where to put the sparse disks')
    parser.add_argument('--failures', action='store_true',
                        help='run the refusal and interruption cases instead')
    args = parser.parse_args()
    iso = args.iso.resolve()
    if args.failures:
        with tempfile.TemporaryDirectory(dir=args.workdir) as tmp, args.log.open('w') as log:
            failures(Path(tmp), args.firmware, iso, log)
        return

    with tempfile.TemporaryDirectory(dir=args.workdir) as tmp, args.log.open('w') as log:
        work = Path(tmp)
        target, control = work / 'target.raw', work / 'control.raw'
        for path, size in ((target, 16), (control, 9)):
            with path.open('wb') as handle:
                handle.truncate(size << 30)
        subprocess.run(['mkfs.ext4', '-q', '-F', '-L', 'CONTROL', str(control)], check=True)
        blank, untouched = digest(target), digest(control)
        disks = [(target, 'OEGTARGET'), (control, 'OEGCONTROL')]

        def boot(media):
            return VM(work, args.firmware, media, disks, log)

        vm = None
        try:
            vm = boot(iso)
            print(f'offered disks: {installer(vm, answer="ERASE sda")}')
            check({'target': digest(target), 'control': digest(control)},
                  {'target': blank, 'control': untouched}, 'wrong confirmation writes nothing')
            vm = boot(iso)
            installer(vm, answer='')
            check({'target': digest(target), 'control': digest(control)},
                  {'target': blank, 'control': untouched}, 'cancel writes nothing')

            vm = boot(iso)
            installer(vm, answer=None)
            check({'control': digest(control), 'written': str(digest(target) != blank)},
                  {'control': untouched, 'written': 'True'}, 'install leaves control disk unchanged')

            vm = boot(None)
            name, password = 'labadmin', secrets.token_hex(12)
            vm.expect('New administrator name: ', 240)
            vm.send(name + '\r')
            vm.expect('New password: ', 30)
            vm.send(password + '\r')
            vm.expect('Retype new password: ', 30)
            vm.send(password + '\r')
            vm.expect('LAN interface number', 60)
            vm.send('0\r1\r192.168.10.1/24\r10.0.3.15/24\r10.0.3.2\r\r')
            vm.expect('Gateway is active', 240)
            login(vm, name, password)

            expected = {
                'state': 'running', 'failed': '0', 'rootfs': 'ext4', 'root_disk': 'OEGTARGET',
                'esp': 'vfat', 'efi': 'yes' if args.firmware == 'uefi' else 'no',
                'live_cmdline': '0', 'live_packages': '0', 'installer_present': 'no',
                'marker': 'yes', 'unit:oeg-configd': 'active', 'unit:oeg-netd': 'active',
                'unit:oeg-deploy': 'active', 'unit:oeg-runtime-apply': 'active', 'unit:ssh': 'active',
                'addresses': '10.0.3.15/24,192.168.10.1/24,', 'default_route': '10.0.3.2',
                'ipv4_forward': '1', 'nft_forward_drop': '1', 'nft_nat': '1'}
            first = root_run(vm, password, GUEST)
            check(first, expected | {'nft_ssh_accept': '0', 'revision': '1'}, 'first boot from disk')
            api = root_run(vm, password, API, 'python3', 600)
            check(api, {f'api_{key}': 'True' for key in (
                'commit_applied', 'commit_loaded', 'rollback_applied', 'rollback_removed',
                'second_applied')}, 'policy commit and rollback')
            committed = root_run(vm, password, GUEST)

            persisted = expected | {'nft_ssh_accept': '1', 'revision': committed['revision']} | {
                key: first[key] for key in ('id_machine', 'id_hostkey', 'id_token')}
            for number in (1, 2):
                vm.send('sudo -k -S -p SUDO: reboot\r')
                vm.expect('SUDO:', 30)
                vm.send(password + '\r')
                seen = vm.expect(r'(?s)^(.*?)login: ', 300).group(1)
                if 'New administrator name' in seen:
                    raise SystemExit('FAIL setup wizard returned after reboot')
                vm.send('\r')
                login(vm, name, password)
                check(root_run(vm, password, GUEST), persisted, f'reboot {number} persists')
            vm.send('sudo -k -S -p SUDO: poweroff\r')
            vm.expect('SUDO:', 30)
            vm.send(password + '\r')
            vm.powered_off()
            check({'control': digest(control)}, {'control': untouched}, 'control disk unchanged at end')
            print(f'firmware={args.firmware} iso_sha256={digest(iso)}')
            print(f'identity machine={first["id_machine"]} hostkey={first["id_hostkey"]} '
                  f'token={first["id_token"]}')
        finally:
            if vm:
                vm.kill()


if __name__ == '__main__':
    main()
