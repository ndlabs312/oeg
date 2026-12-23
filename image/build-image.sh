#!/usr/bin/env bash
# OpenEdge Gate image builder.
#
# Produces a BIOS-bootable raw disk, its qcow2 conversion and a root filesystem
# tar from a Debian minbase root via debootstrap. `--print-plan` is offline and
# unprivileged. `--build` requires root and downloads packages; it never runs
# implicitly. A snapshot pins archive contents, not bit-for-bit reproducibility.
#
# Known limitations (see packaging/README.md):
#  * BIOS/MBR only (grub-pc, one primary ext4 partition).
#  * No NoCloud seed mounting; first boot reads /etc/oeg/seed.json.
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: build-image.sh [--suite CODENAME] [--snapshot YYYYMMDDTHHMMSSZ]
                      [--size SIZE] (--print-plan | --build OUTPUT_DIR)

  --suite NAME      Debian codename to bootstrap (default: bookworm)
  --snapshot TS     snapshot.debian.org timestamp; makes the header PINNED
  --size SIZE       raw disk size for --build (default: 4G)
  --lab-access      provision interactive login for lab use: install an SSH key
                    for root (generated into OUTPUT_DIR if --ssh-pubkey is not
                    given) and set a random root console password. Writes
                    OUTPUT_DIR/CREDENTIALS.txt. Off by default (hardened image).
  --ssh-pubkey FILE install this public key for root (implies key login is
                    permitted). Use with or without --lab-access.
  --print-plan      print what would happen; no root, no network
  --build DIR       build artifacts into DIR (requires root, downloads)
  --help            this text
EOF
}

snapshot= suite=bookworm action= output= size=4G lab_access=0 ssh_pubkey=
while (($#)); do
  case "$1" in
    --help|-h) usage; exit 0;;
    --snapshot) (($# >= 2)) || { usage >&2; exit 2; }; snapshot=$2; shift 2;;
    --suite) (($# >= 2)) || { usage >&2; exit 2; }; suite=$2; shift 2;;
    --size) (($# >= 2)) || { usage >&2; exit 2; }; size=$2; shift 2;;
    --lab-access) lab_access=1; shift;;
    --ssh-pubkey) (($# >= 2)) || { usage >&2; exit 2; }; ssh_pubkey=$2; shift 2;;
    --print-plan) action=plan; shift;;
    --build) (($# >= 2)) || { usage >&2; exit 2; }; action=build; output=$2; shift 2;;
    *) usage >&2; exit 2;;
  esac
done
[[ $suite =~ ^[a-z][a-z0-9-]*$ ]] || { echo 'Invalid suite' >&2; exit 2; }
[[ $size =~ ^[0-9]+[MG]$ ]] || { echo 'Invalid size (e.g. 4G)' >&2; exit 2; }
if [[ -n $snapshot ]]; then
  [[ $snapshot =~ ^[0-9]{8}T[0-9]{6}Z$ ]] || { echo 'Invalid snapshot timestamp' >&2; exit 2; }
  mirror="http://snapshot.debian.org/archive/debian/$snapshot"
  label="PINNED @ $snapshot"
else
  mirror=http://deb.debian.org/debian
  label=UNPINNED
fi
[[ -n $action ]] || { usage >&2; exit 2; }

base=$(cd "$(dirname "$0")/.." && pwd)
mapfile -t packages < <(sed '/^[[:space:]]*\(#\|$\)/d' "$base/image/packages.txt")
include=$(IFS=,; echo "${packages[*]}")
units=(oeg-configd.service oeg-firstboot.service oeg-netd.service oeg-deploy.service oeg-runtime-apply.service oeg-hostkeys.service)

if [[ $action == plan ]]; then
  printf 'OpenEdge Gate image plan\n'
  printf '  pin:          %s\n' "$label"
  printf '  suite:        %s (Debian, amd64)\n' "$suite"
  printf '  mirror:       %s\n' "$mirror"
  printf '  rootfs:       debootstrap --variant=minbase --arch=amd64 --include=%s\n' "$include"
  printf '  payload:      %s/oeg/*.py -> /usr/lib/python3/dist-packages/oeg\n' "$base"
  printf '                %s/ui/* -> /usr/share/oeg/ui\n' "$base"
  printf '                %s/image/overlay/. -> /\n' "$base"
  printf '                %s/image/overlay-image/ units -> /etc/systemd/system\n' "$base"
  printf '  sanitize:     strip SSH host keys, machine-id, API token, random seed before export\n'
  printf '  account:      system user oeg, home /var/lib/oeg (0700)\n'
  printf '  disk:         %s raw, MBR one primary ext4 partition, grub-pc i386-pc\n' "$size"
  printf '  enable:       %s\n' "${units[*]}"
  printf '  seed:         %s\n' "$([[ -f $base/image/overlay/etc/oeg/seed.json ]] && echo '/etc/oeg/seed.json present -> firstboot commits revision 1' || echo 'no default seed; firstboot is a no-op until one is provided')"
  if ((lab_access)) || [[ -n $ssh_pubkey ]]; then
    printf '  lab-access:   root SSH key %s%s\n' \
      "$([[ -n $ssh_pubkey ]] && echo "from $ssh_pubkey" || echo '(generated into OUTPUT_DIR)')" \
      "$(((lab_access)) && echo ' + random root console password -> OUTPUT_DIR/CREDENTIALS.txt' || echo '')"
  else
    printf '  lab-access:   off (no interactive login; key-only sshd, root disabled)\n'
  fi
  printf '  outputs:      oeg.qcow2, oeg-rootfs.tar, MANIFEST\n'
  echo '  A snapshot pins archive contents but does not by itself ensure bit-for-bit reproducibility.'
  exit 0
fi

[[ $(id -u) -eq 0 ]] || { echo 'Build requires root' >&2; exit 1; }
for tool in debootstrap qemu-img flock losetup sfdisk mkfs.ext4 e2fsck blkid mount umount chroot tar ln truncate fstrim; do
  command -v "$tool" >/dev/null || { echo "Missing tool: $tool" >&2; exit 1; }
done
# Lab-access provisioning needs a couple more tools and some validation.
provision_login=0
if ((lab_access)) || [[ -n $ssh_pubkey ]]; then
  provision_login=1
  if [[ -n $ssh_pubkey ]]; then
    [[ -f $ssh_pubkey ]] || { echo "No such SSH public key: $ssh_pubkey" >&2; exit 1; }
    [[ $(head -c 40 "$ssh_pubkey") == ssh-* || $(head -c 40 "$ssh_pubkey") == ecdsa-* ]] \
      || { echo "$ssh_pubkey does not look like an OpenSSH public key" >&2; exit 1; }
  else
    command -v ssh-keygen >/dev/null || { echo 'Missing tool: ssh-keygen (needed to generate a key; or pass --ssh-pubkey)' >&2; exit 1; }
  fi
fi
mkdir -p "$output"
output=$(cd "$output" && pwd)
artifacts=(oeg.qcow2 oeg-rootfs.tar MANIFEST)
((provision_login)) && artifacts+=(CREDENTIALS.txt)
[[ $provision_login == 1 && -z $ssh_pubkey ]] && artifacts+=(oeg_lab_key oeg_lab_key.pub)
for artifact in "${artifacts[@]}"; do
  [[ ! -e $output/$artifact ]] || { echo "Refusing to overwrite $output/$artifact" >&2; exit 1; }
done

work=$(mktemp -d "$output/.oeg-build.XXXXXXXX")
loop= root=""
published=()
cleanup() {
  local status=$?
  trap - EXIT
  # Roll back published artifacts only on failure; on success they are the output.
  if ((status != 0)) && ((${#published[@]} > 0)); then rm -f -- "${published[@]}"; fi
  if [[ -n $root && -d $root ]]; then
    # Bind mounts must go before the loop device can be detached.
    for m in sys proc dev/pts dev; do
      [[ -d $root/$m ]] || continue
      if mountpoint -q "$root/$m"; then umount "$root/$m" || status=1; fi
    done
    if mountpoint -q "$root" && ! umount "$root"; then
      echo "Could not unmount $root. Leaving $work for recovery." >&2
      exit 1
    fi
  fi
  if [[ -n $loop ]]; then losetup -d "$loop" || status=1; fi
  rm -rf "$work"
  return $status
}
trap cleanup EXIT

truncate -s "$size" "$work/oeg.raw"
printf 'label: dos\n, , L, *\n' | sfdisk "$work/oeg.raw"
loop=$(flock /dev/loop-control losetup --find --show --partscan "$work/oeg.raw")
# The partition node can lag the device by a moment.
for _ in 1 2 3 4 5 6 7 8 9 10; do [[ -b ${loop}p1 ]] && break; sleep 0.2; done
[[ -b ${loop}p1 ]] || { echo "Partition node ${loop}p1 did not appear" >&2; exit 1; }
# Disable ext4 features that GRUB 2.06 (grub-pc) cannot read: orphan_file and
# metadata_csum_seed are enabled by default in e2fsprogs >= 1.47 (Debian bookworm)
# and make GRUB unable to find /boot/grub/grub.cfg, dropping to a rescue prompt.
mkfs.ext4 -q -F -O '^orphan_file,^metadata_csum_seed' -L oeg-root "${loop}p1"
root="$work/root"
mkdir -p "$root"
mount "${loop}p1" "$root"

debootstrap --arch=amd64 --variant=minbase --include="$include" "$suite" "$root" "$mirror"

. "$base/image/lib-rootfs.sh"
stage_oeg_payload "$root" "$base"

# Optional interactive login for lab use. The default image ships none: sshd is
# key-only and root login is disabled by the overlay. --lab-access/--ssh-pubkey
# layer a root SSH key (and, with --lab-access, a random console password) on top.
cred_rootpw= cred_keyname=
if ((provision_login)); then
  if [[ -n $ssh_pubkey ]]; then
    pubkey_content=$(cat "$ssh_pubkey")
  else
    ssh-keygen -q -t ed25519 -N '' -C "oeg-lab@$suite" -f "$work/oeg_lab_key"
    pubkey_content=$(cat "$work/oeg_lab_key.pub")
    cred_keyname=oeg_lab_key
  fi
  install -d -m 0700 "$root/root/.ssh"
  printf '%s\n' "$pubkey_content" > "$root/root/.ssh/authorized_keys"
  chmod 0600 "$root/root/.ssh/authorized_keys"
  # sshd uses the first value, so load the lab override before the 90- drop-in.
  cat > "$root/etc/ssh/sshd_config.d/10-oeg-lab.conf" <<'EOF'
# Added by build-image.sh --lab-access: permit root login by key only.
PermitRootLogin prohibit-password
EOF
  if ((lab_access)); then
    cred_rootpw=$(od -An -N 16 -tx1 /dev/urandom | tr -d ' \n')
    printf 'root:%s\n' "$cred_rootpw" | chroot "$root" chpasswd
  fi
fi

# Provide a serial console for GNS3's QEMU console.
install -d "$root/etc/default/grub.d"
cat > "$root/etc/default/grub.d/oeg-serial.cfg" <<'EOF'
GRUB_CMDLINE_LINUX="console=tty0 console=ttyS0,115200n8 net.ifnames=0 biosdevname=0"
GRUB_TERMINAL="serial console"
GRUB_SERIAL_COMMAND="serial --speed=115200 --unit=0 --word=8 --parity=no --stop=1"
EOF
chroot "$root" systemctl enable serial-getty@ttyS0.service

printf 'UUID=%s / ext4 defaults 0 1\n' "$(blkid -s UUID -o value "${loop}p1")" > "$root/etc/fstab"

mount -t proc proc "$root/proc"
mount -t sysfs sys "$root/sys"
mount --bind /dev "$root/dev"
mount --bind /dev/pts "$root/dev/pts"
# BIOS target: the raw disk node, not the partition.
chroot "$root" grub-install --target=i386-pc --recheck --no-floppy "$loop"
# grub-mkconfig has been observed to exit 0 and print "done" yet leave an empty
# /boot/grub/grub.cfg on a freshly debootstrapped tree, which boots to a bare
# "grub>" rescue prompt. Verify a real menuentry landed and regenerate if not.
for attempt in 1 2 3; do
  chroot "$root" update-grub
  grep -q '^menuentry' "$root/boot/grub/grub.cfg" && break
  echo "build-image: grub.cfg has no menuentry (attempt $attempt); regenerating" >&2
done
grep -q '^menuentry' "$root/boot/grub/grub.cfg" \
  || { echo 'build-image: grub.cfg still has no menuentry after retries; aborting' >&2; exit 1; }
chroot "$root" systemctl enable "${units[@]}"

for m in sys proc dev/pts dev; do umount "$root/$m"; done

# Last change to the filesystem: everything exported below is identity-free.
: > "$root/.oeg-staging-root"
bash "$base/image/sanitize-rootfs.sh" "$root"
rm -f "$root/.oeg-staging-root"

{
  printf '# pinned: %s\n' "${snapshot:-no}"
  printf 'Suite: %s\nMirror: %s\nArchitecture: amd64\n' "$suite" "$mirror"
  printf 'Built: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  printf '# Packages:\n'
  # Read the installed package database while the root filesystem is mounted.
  if [[ -f $root/var/lib/dpkg/status ]]; then
    awk '/^Package: /{p=$2} /^Version: /{print p "\t" $2}' "$root/var/lib/dpkg/status" | LC_ALL=C sort
  else
    echo '# package list unavailable'
  fi
} > "$work/MANIFEST"

tar --numeric-owner --xattrs --acls -C "$root" -cpf "$work/oeg-rootfs.tar" .
sync -f "$root"
# Deleted keys still sit in free blocks, and qemu-img would copy them into the
# qcow2. Discard the free space so those blocks read back as zeros.
fstrim "$root"
umount "$root"
# A desktop automounter on the build host can mount the new filesystem too.
dd if=/dev/null of="${loop}p1" oflag=excl conv=notrunc,nocreat status=none 2>/dev/null \
  || echo "build-image: WARNING ${loop}p1 is still mounted elsewhere; the image is exported uncleanly. Unmount it on the build host." >&2
e2fsck -fn "${loop}p1"
losetup -d "$loop"; loop=
sync -f "$work/oeg.raw"
qemu-img convert -f raw -O qcow2 -c "$work/oeg.raw" "$work/oeg.qcow2"

for artifact in oeg.qcow2 oeg-rootfs.tar MANIFEST; do
  ln "$work/$artifact" "$output/$artifact"
  published+=("$output/$artifact")
done

# Publish lab-access secrets last, so a failed build never leaves them behind.
if ((provision_login)); then
  if [[ -n $cred_keyname ]]; then
    ln "$work/$cred_keyname" "$output/$cred_keyname"
    published+=("$output/$cred_keyname")
    ln "$work/$cred_keyname.pub" "$output/$cred_keyname.pub"
    published+=("$output/$cred_keyname.pub")
  fi
  (
    umask 077
    {
      echo "OpenEdge Gate lab-access credentials"
      echo "Generated: $(date -u +%Y-%m-%dT%H:%M:%SZ)"
      echo
      echo "SSH (root, key only):"
      if [[ -n $cred_keyname ]]; then
        echo "  ssh -i $output/$cred_keyname root@<gateway-ip>"
      else
        echo "  key supplied via --ssh-pubkey: use its matching private key as root"
      fi
      echo "  LAN management address: 192.168.10.1 (eth0)"
      if [[ -n $cred_rootpw ]]; then
        echo
        echo "Console (GNS3/serial) root password: $cred_rootpw"
      else
        echo
        echo "Console: no password set (SSH key only)."
      fi
    } > "$work/CREDENTIALS.txt"
  )
  ln "$work/CREDENTIALS.txt" "$output/CREDENTIALS.txt"
  published+=("$output/CREDENTIALS.txt")
fi
echo "Created $output/oeg.qcow2 and $output/oeg-rootfs.tar"
if ((provision_login)); then
  echo "Wrote $output/CREDENTIALS.txt (lab-access)"
fi
