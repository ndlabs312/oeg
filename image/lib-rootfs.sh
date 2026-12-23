# Shared by build-image.sh and build-iso.sh so both outputs carry one payload.

# stage_oeg_payload ROOT OEG_DIR  (ROOT is a debootstrapped tree; needs root)
stage_oeg_payload() {
  local root=$1 base=$2
  install -d "$root/usr/lib/python3/dist-packages/oeg" "$root/usr/share/oeg/ui" "$root/etc/oeg"
  install -m 0644 "$base"/oeg/*.py "$root/usr/lib/python3/dist-packages/oeg/"
  install -m 0644 "$base"/ui/* "$root/usr/share/oeg/ui/"
  # Never carry the build checkout's ownership into the guest: / and /etc would
  # belong to whichever uid owns the source tree.
  cp -a --no-preserve=ownership "$base/image/overlay/." "$root/"
  install -m 0644 "$base"/image/overlay-image/etc/systemd/system/* "$root/etc/systemd/system/"
  # debootstrap copies the build host's name; the seed sets the real one on boot.
  printf 'oeg\n' > "$root/etc/hostname"
  printf '127.0.0.1\tlocalhost\n127.0.1.1\toeg\n::1\tlocalhost ip6-localhost ip6-loopback\n' > "$root/etc/hosts"

  # Same account setup as the package postinst, so all delivery paths agree.
  if ! chroot "$root" getent group oeg >/dev/null; then
    chroot "$root" addgroup --system oeg
  fi
  if ! chroot "$root" id oeg >/dev/null 2>&1; then
    chroot "$root" adduser --system --ingroup oeg --home /var/lib/oeg --no-create-home oeg
  fi
  install -d -m 0700 "$root/var/lib/oeg"
  chroot "$root" chown oeg:oeg /var/lib/oeg
  install -d -m 0750 "$root/etc/oeg-certs"
  chroot "$root" chown root:oeg /etc/oeg-certs
}
