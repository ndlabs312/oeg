#!/usr/bin/env python3
"""Boot the live ISO in a throwaway QEMU/KVM guest and check the live session.

The harness drives the serial console to a logged-in shell, verifies the guest
state, and checks that an attached disk is unchanged. It also attaches a decoy
disk containing ``/live/filesystem.squashfs`` by default, so a generic GRUB file
search cannot silently select the wrong medium.
"""
import argparse
import base64
import hashlib
import os
import re
import secrets
import select
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

OVMF = Path('/usr/share/edk2/x64')
ANSI = re.compile(r'\x1b\[[0-9;?=]*[A-Za-z]|\x1b[()][A-Z0-9]|\r')
GUEST = r'''
echo "state=$(systemctl is-system-running)"
echo "hostname_resolves=$(getent hosts "$(hostname)" >/dev/null && echo yes || echo no)"
echo "failed=$(systemctl --failed --no-legend | wc -l)"
for u in oeg-configd oeg-hostkeys ssh oeg-firstboot oeg-netd oeg-deploy; do echo "unit:$u=$(systemctl is-active $u)"; done
echo "seed=$(test -e /etc/oeg/seed.json && echo present || echo absent)"
echo "ipv4=$(ip -br -4 addr show scope global | wc -l)"
echo "machine_id_bytes=$(wc -c </etc/machine-id)"
echo "hostkeys=$(ls /etc/ssh/ssh_host_*_key | wc -l)"
echo "root_password=$(passwd -S root | cut -d' ' -f2)"
echo "disk_mounts=$(grep -c '^/dev/vd' /proc/mounts)"
echo "swaps=$(tail -n +2 /proc/swaps | wc -l)"
echo "disk_seen=$(test -b /dev/vda2 && echo yes || echo no)"
echo "efi=$(test -d /sys/firmware/efi && echo yes || echo no)"
echo "toram=$(grep -qw toram /proc/cmdline && echo yes || echo no)"
echo "nft_table=$(nft list table inet oeg >/dev/null 2>&1 && echo yes || echo no)"
echo "nft_input_drop=$(nft list chain inet oeg input 2>/dev/null | grep -c 'policy drop' || true)"
echo "nft_forward_drop=$(nft list chain inet oeg forward 2>/dev/null | grep -c 'policy drop' || true)"
echo "nft_web_accept=$(nft list chain inet oeg forward 2>/dev/null | grep -c 'tcp dport { 80, 443 } accept' || true)"
echo "nft_dns_accept=$(nft list chain inet oeg forward 2>/dev/null | grep -Ec 'udp dport (\\{ 53 \\}|53) accept' || true)"
echo "nft_nat=$(nft list table ip oeg_nat 2>/dev/null | grep -c masquerade || true)"
echo "ipv4_forward=$(cat /proc/sys/net/ipv4/ip_forward)"
echo "default_routes=$(ip -4 route show default | wc -l)"
'''


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def make_disk(path):
    with path.open('wb') as f:
        f.truncate(200 * 1024 * 1024)
    quiet = dict(check=True, capture_output=True)
    subprocess.run(['sfdisk', str(path)], input='label: dos\n2048,204800,L\n206848,,S\n',
                   text=True, **quiet)
    subprocess.run(['mkfs.ext4', '-q', '-F', '-E', 'offset=1048576', str(path), '100m'], **quiet)
    subprocess.run(['mkswap', '--offset', str(206848 * 512), str(path)], **quiet)
    subprocess.run(['debugfs', '-w', '-R', 'feature needs_recovery', f'{path}?offset=1048576'], **quiet)


def make_decoy(path):
    """Make a non-bootable disk that can fool a generic GRUB file search."""
    with path.open('wb') as f:
        f.truncate(96 * 1024 * 1024)
    quiet = dict(check=True, capture_output=True)
    subprocess.run(['mkfs.ext4', '-q', '-F', '-L', 'DECOY', str(path)], **quiet)
    subprocess.run(['debugfs', '-w', '-R', 'mkdir /live', str(path)], **quiet)
    subprocess.run(['debugfs', '-w', '-R', 'write /dev/null /live/filesystem.squashfs', str(path)], **quiet)


class Console:
    def __init__(self, process):
        self.process, self.text = process, ''

    def expect(self, pattern, timeout):
        end = time.monotonic() + timeout
        while True:
            match = re.search(pattern, self.text)
            if match:
                self.text = self.text[match.end():]
                return match
            left = end - time.monotonic()
            if left <= 0 or self.process.poll() is not None:
                raise SystemExit(f'FAIL waiting for {pattern!r}; last output:\n{self.text[-1500:]}')
            if select.select([self.process.stdout], [], [], min(left, 1))[0]:
                chunk = os.read(self.process.stdout.fileno(), 4096).decode(errors='replace')
                self.text = ANSI.sub('', self.text + chunk)

    def send(self, data):
        self.process.stdin.write(data.encode())
        self.process.stdin.flush()


def guest_values(output):
    return dict(line.split('=', 1) for line in output.splitlines()
                if re.match(r'[a-z0-9_:-]+=.*', line))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('iso', type=Path)
    parser.add_argument('--firmware', choices=('bios', 'uefi'), default='bios')
    parser.add_argument('--boot', choices=('optical', 'usb'), default='optical',
                        help='boot as optical media or a USB mass-storage device')
    parser.add_argument('--toram', action='store_true', help='pick the copy-to-RAM entry')
    parser.add_argument('--screenshot', type=Path, help='PNG of the display console')
    parser.add_argument('--no-decoy', action='store_true',
                        help='do not attach the GRUB decoy disk')
    parser.add_argument('--configure', dest='configure', action='store_true',
                        help='answer live gateway setup with default LAN/WAN values (default)')
    parser.add_argument('--skip-configure', dest='configure', action='store_false',
                        help='leave the live session unconfigured after boot')
    parser.add_argument('--control-write', action='store_true',
                        help='mount the disk in the guest; the result must then be CHANGED')
    parser.set_defaults(configure=True)
    args = parser.parse_args()

    with tempfile.TemporaryDirectory() as tmp_name:
        tmp = Path(tmp_name)
        disk, decoy, monitor = tmp / 'disk.raw', tmp / 'decoy.raw', tmp / 'monitor.sock'
        make_disk(disk)
        if not args.no_decoy:
            make_decoy(decoy)
        before = digest(disk)
        command = ['qemu-system-x86_64', '-enable-kvm', '-m', '2048', '-smp', '2', '-display', 'none',
                   '-serial', 'stdio', '-monitor', f'unix:{monitor},server=on,wait=off',
                   '-drive', f'file={disk},if=virtio,format=raw',
                   '-nic', 'user,model=virtio-net-pci,restrict=on',
                   '-nic', 'user,model=virtio-net-pci,restrict=on']
        if args.boot == 'usb':
            command += ['-drive', f'if=none,format=raw,readonly=on,file={args.iso.resolve()},id=usbiso',
                        '-device', 'qemu-xhci,id=xhci',
                        '-device', 'usb-storage,drive=usbiso,bootindex=1',
                        '-boot', 'menu=on,strict=on']
        else:
            command += ['-cdrom', str(args.iso.resolve()), '-boot', 'd']
        if not args.no_decoy:
            command += ['-drive', f'file={decoy},if=virtio,format=raw,readonly=on']
        if args.firmware == 'uefi':
            shutil.copy(OVMF / 'OVMF_VARS.4m.fd', tmp / 'vars.fd')
            command += ['-drive', f'if=pflash,format=raw,readonly=on,file={OVMF / "OVMF_CODE.4m.fd"}',
                        '-drive', f'if=pflash,format=raw,file={tmp / "vars.fd"}']

        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT)
        output = ''
        try:
            console = Console(process)
            console.expect('Try OpenEdge Gate', 90)
            if args.toram:  # third entry, after Install
                for _ in range(2):
                    console.send('\x1b[B')
                    time.sleep(0.5)
            console.send('\r')
            console.expect('New administrator name: ', 90)
            if args.screenshot:
                time.sleep(5)
                subprocess.run(['python3', '-c',
                                'import socket,sys,time;s=socket.socket(socket.AF_UNIX);s.connect(sys.argv[1]);'
                                's.sendall(f"screendump {sys.argv[2]} -f png\\n".encode());time.sleep(2)',
                                str(monitor), str(args.screenshot.resolve())], check=True)
            name, password = 'labadmin', secrets.token_hex(12)
            console.send(name + '\r')
            console.expect('New password: ', 30)
            console.send(password + '\r')
            console.expect('Retype new password: ', 30)
            console.send(password + '\r')
            console.expect('LAN interface number', 60)
            if args.configure:
                # eth0/eth1 and the documented workshop addresses are the
                # deterministic defaults in the disposable QEMU guest.
                console.send('0\r1\r\r\r\r\r')
                console.expect('Gateway is active', 180)
            else:
                console.send('s\r')
            console.expect('login: ', 60)
            console.send(name + '\r')
            console.expect('Password: ', 30)
            console.send(password + '\r')
            console.expect(r'\$ ', 60)
            payload = base64.b64encode(GUEST.encode()).decode()
            console.send("stty -echo; echo " + payload +
                         " | base64 -d > /tmp/check.sh; sudo -k -S -p SUDO: sh /tmp/check.sh; "
                         "rc=$?; echo CHECKS-RESULT=$rc; echo CHECKS-DONE\r")
            console.expect('SUDO:', 60)
            console.send(password + '\r')
            checks = console.expect(r'(?s)^(.*)CHECKS-RESULT=(\d+)', 120)
            output = checks.group(1)
            console.expect('CHECKS-DONE', 30)
            if int(checks.group(2)) != 0:
                raise SystemExit(f'FAIL guest checks returned {checks.group(2)}; output:\n{output[-2000:]}')
            if args.control_write:
                console.send('sudo -k -S -p SUDO: mount /dev/vda1 /mnt; rc=$?; echo MOUNT-RESULT=$rc\r')
                console.expect('SUDO:', 30)
                console.send(password + '\r')
                mount = console.expect(r'MOUNT-RESULT=(\d+)', 60)
                if int(mount.group(1)) != 0:
                    raise SystemExit('FAIL control-write mount did not succeed')
            console.send('sudo -k -S -p SUDO: poweroff\r')
            console.expect('SUDO:', 30)
            console.send(password + '\r')
            if process.wait(120) != 0:
                raise SystemExit(f'FAIL QEMU exited with status {process.returncode}')
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()

        values = guest_values(output)
        expected = {
            'state': 'running',
            'hostname_resolves': 'yes',
            'failed': '0',
            'disk_seen': 'yes',
            'disk_mounts': '0',
            'swaps': '0',
            'seed': 'present' if args.configure else 'absent',
            'efi': 'yes' if args.firmware == 'uefi' else 'no',
            'toram': 'yes' if args.toram else 'no',
        }
        if args.configure:
            expected.update({
                'unit:oeg-firstboot': 'active',
                'unit:oeg-netd': 'active',
                'unit:oeg-deploy': 'active',
                'ipv4': '2',
                'nft_table': 'yes',
                'nft_input_drop': '1',
                'nft_forward_drop': '1',
                'nft_web_accept': '1',
                'nft_dns_accept': '1',
                'nft_nat': '1',
                'ipv4_forward': '1',
                'default_routes': '1',
            })
        else:
            expected.update({
                'unit:oeg-firstboot': 'inactive',
                'unit:oeg-netd': 'inactive',
                'unit:oeg-deploy': 'inactive',
                'ipv4': '0',
                'nft_table': 'no',
            })
        missing = {key: (values.get(key), want) for key, want in expected.items()
                   if values.get(key) != want}
        if missing:
            raise SystemExit(f'FAIL guest assertions: {missing}\n{output[-2500:]}')
        changed = digest(disk) != before
        if changed != args.control_write:
            want = 'CHANGED' if args.control_write else 'UNCHANGED'
            raise SystemExit(f'FAIL target disk is {"CHANGED" if changed else "UNCHANGED"}; expected {want}')
        print(f'firmware={args.firmware} boot={args.boot} decoy={not args.no_decoy}')
        print('\n'.join(line for line in output.splitlines() if re.match(r'[a-z0-9_:-]+=.*', line)))
        print('disk=' + ('CHANGED' if changed else 'UNCHANGED'))


if __name__ == '__main__':
    sys.exit(main())
