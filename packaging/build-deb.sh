#!/usr/bin/env bash
# Build the OpenEdge Gate Debian package without dpkg-deb on the host by
# staging a .deb with ar+tar (both in coreutils/binutils, always present).
#
#   build-deb.sh --print-plan
#   build-deb.sh --build OUTPUT.deb        # native, uses dpkg-deb if present
#   build-deb.sh --build-manual OUTPUT.deb # ar+tar only, no dpkg tools
#
# The package is architecture: all. The staging root is forced to 0755 so the
# archive root does not inherit mktemp's 0700.
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: build-deb.sh --print-plan | --build OUTPUT.deb | --build-manual OUTPUT.deb

  --print-plan        describe the staging layout; touches nothing
  --build             stage and call dpkg-deb (falls back to ar+tar if absent)
  --build-manual      stage and assemble the .deb with ar+tar only
  --help              this text
EOF
}
case "${1:-}" in
  --help|-h) usage; exit 0;;
  --print-plan|--build|--build-manual) ;;
  *) usage >&2; exit 2;;
esac
mode=$1
if [ "$mode" != --print-plan ] && [ "$#" -ne 2 ]; then usage >&2; exit 2; fi

root=$(cd "$(dirname "$0")/.." && pwd)
version=${OEG_VERSION:-0.1.0}

if [ "$mode" = --print-plan ]; then
  echo "OpenEdge Gate package plan (version $version, architecture all)"
  echo "  payload: $root/oeg/*.py -> /usr/lib/python3/dist-packages/oeg/"
  echo "  payload: $root/ui/*      -> /usr/share/oeg/ui/"
  echo "  payload: $root/image/overlay/etc/systemd/system/* -> /usr/lib/systemd/system/"
  echo "  payload: $root/image/overlay/etc/{ssh/sshd_config.d,sysctl.d}/* -> /etc/..."
  echo "  payload: $root/image/overlay/usr/lib/oeg/* -> /usr/lib/oeg/ (mode 0755)"
  echo "  control: Package/Version/Depends from packaging/debian/control"
  echo "  scripts: postinst (idempotent account, 0700 state dir, one-time token)"
  echo "  staging root mode forced to 0755"
  if command -v dpkg-deb >/dev/null; then
    echo "  builder: dpkg-deb present"
  else
    echo "  builder: dpkg-deb absent -> ar+tar fallback (--build-manual)"
  fi
  exit 0
fi

out=$(realpath -m "$2")
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
chmod 0755 "$stage"

pkg="$stage/pkg"
install -d -m 0755 "$pkg/DEBIAN" \
  "$pkg/usr/lib/python3/dist-packages/oeg" \
  "$pkg/usr/share/oeg/ui" \
  "$pkg/usr/lib/oeg" \
  "$pkg/usr/lib/systemd/system" \
  "$pkg/usr/lib/tmpfiles.d" \
  "$pkg/etc/ssh/sshd_config.d" \
  "$pkg/etc/sysctl.d"

# control: take the binary stanza from debian/control, add Version and size.
awk 'BEGIN{RS="";FS="\n"} /^Package: oeg/{print; exit}' "$root/packaging/debian/control" > "$stage/control.raw"
# Fields dpkg requires in the binary stanza but which live in the source stanza.
maintainer=$(awk -F': ' '/^Maintainer:/{sub(/^Maintainer: /,""); print; exit}' "$root/packaging/debian/control")
{
  awk -v v="$version" '
    /^Version: /{print "Version: " v; next}
    /^Installed-Size: /{next}
    {print}' "$stage/control.raw"
  # dpkg needs a Version field; the source stanza carries none.
  grep -q '^Version: ' "$stage/control.raw" || printf 'Version: %s\n' "$version"
  grep -q '^Maintainer: ' "$stage/control.raw" || printf 'Maintainer: %s\n' "$maintainer"
} > "$pkg/DEBIAN/control"
# dpkg requires no trailing blank line inside control
sed -i -e :a -e '/^\n*$/{$d;N;ba' -e '}' "$pkg/DEBIAN/control"
printf 'Installed-Size: %s\n' "$(du -sk "$pkg" | cut -f1)" >> "$pkg/DEBIAN/control"

install -m 0755 "$root/packaging/debian/oeg.postinst" "$pkg/DEBIAN/postinst"
install -m 0644 "$root"/oeg/*.py "$pkg/usr/lib/python3/dist-packages/oeg/"
install -m 0644 "$root"/ui/* "$pkg/usr/share/oeg/ui/"
# Every wrapper in the overlay dir, not a hand-maintained list: oeg-deploy.service
# runs /usr/lib/oeg/oeg-deploy and it was previously never staged.
install -m 0755 "$root"/image/overlay/usr/lib/oeg/* "$pkg/usr/lib/oeg/"
install -m 0644 "$root"/image/overlay/etc/systemd/system/* "$pkg/usr/lib/systemd/system/"
install -m 0644 "$root"/image/overlay/etc/tmpfiles.d/* "$pkg/usr/lib/tmpfiles.d/"
install -m 0644 "$root"/image/overlay/etc/ssh/sshd_config.d/* "$pkg/etc/ssh/sshd_config.d/"
install -m 0644 "$root"/image/overlay/etc/sysctl.d/* "$pkg/etc/sysctl.d/"
find "$pkg" -type d -exec chmod 0755 {} +
# Executable payload keeps its bit; everything else is data.
chmod 0755 "$pkg/usr/lib/oeg/"* "$pkg/DEBIAN/postinst"
find "$pkg" -type f ! -path '*/DEBIAN/postinst' ! -path "$pkg/usr/lib/oeg/*" -exec chmod 0644 {} +

# One data.tar.gz for every assembly path below.
#
# Do not enumerate paths with find and feed them to `tar -T`: the list contains
# '.', so tar recurses through it and re-adds every ancestor directory's
# contents, archiving each file once per ancestor level (observed: 241 members
# for 90 files) and pulling DEBIAN/ back in through the '.' walk. A single tar
# walk with an --exclude is correct and DEBIAN-free by construction.
#
# control.tar.gz keeps its explicit member list: DEBIAN metadata is a fixed
# contract (control + postinst), not "whatever is staged".
stage_data_tar() {
  tar -C "$pkg" --numeric-owner --owner=0 --group=0 \
      --exclude='./DEBIAN' --exclude='./DEBIAN/*' \
      -czf "$1" .
}
stage_control_tar() {
  tar --numeric-owner --owner=0 --group=0 -czf "$1" -C "$pkg/DEBIAN" ./control ./postinst
}

if [ "$mode" = --build ] && command -v dpkg-deb >/dev/null; then
  dpkg-deb --root-owner-group --build "$pkg" "$out"
elif [ "${AR_AVAILABLE:-}" = 1 ]; then
  # Testing hook: emit the ar members as a plain tar so tests can inspect the
  # staged tree on hosts where ar/dpkg-deb are absent.
  stage_data_tar "$stage/data.tar.gz"
  stage_control_tar "$stage/control.tar.gz"
  printf '2.0\n' > "$stage/debian-binary"
  ( cd "$stage" && tar -cf "$out" debian-binary control.tar.gz data.tar.gz )
  echo "staged members in $out (ar assembly skipped, AR_AVAILABLE=1)"
  exit 0
elif ! command -v ar >/dev/null; then
  # Build the ar members on the host, then hand them to a builder that has ar.
  : "${BUILDER:?ar is unavailable; set BUILDER to a command that runs a shell with ar (e.g. \"docker run --rm -i\")}"
  members="$stage/members.tar"
  stage_data_tar "$stage/data.tar.gz"
  stage_control_tar "$stage/control.tar.gz"
  printf '2.0\n' > "$stage/debian-binary"
  ( cd "$stage" && tar -cf "$members" debian-binary control.tar.gz data.tar.gz )
  # shellcheck disable=SC2086
  # `ar rc -` cannot be used here: the preceding `tar -xf -` already drained the
  # builder's stdin, so ar would read EOF and emit a 0-byte archive. Write to a
  # file inside the builder and stream it out instead. The per-build temp
  # directory is removed by a trap so repeated builds do not accumulate it.
  $BUILDER "set -e; d=\$(mktemp -d); trap 'rm -rf \"\$d\"' EXIT; tar -C \"\$d\" -xf - ; cd \"\$d\"; ar rc \"\$d/oeg.deb\" debian-binary control.tar.gz data.tar.gz; cat \"\$d/oeg.deb\"" \
    < "$members" > "$out"
else
  # ar container: debian-binary, control.tar.gz, data.tar.gz
  stage_data_tar "$stage/data.tar.gz"
  stage_control_tar "$stage/control.tar.gz"
  printf '2.0\n' > "$stage/debian-binary"
  if command -v ar >/dev/null; then
    ( cd "$stage" && ar rc "$out" debian-binary control.tar.gz data.tar.gz )
  else
    echo 'ar is required to assemble a .deb; set BUILDER or use --build with dpkg-deb' >&2
    exit 1
  fi
fi

# Report what was produced.
if command -v dpkg-deb >/dev/null; then
  echo "built $out"
  dpkg-deb --info "$out"
else
  echo "built $out (ar+tar)"
  python3 - "$out" <<'PY'
import sys
data = open(sys.argv[1], 'rb').read()
assert data.startswith(b'!<arch>\n'), 'not an ar archive'
off, names = 8, []
while off + 60 <= len(data):
    h = data[off:off+60]; name = h[:16].decode().strip()
    size = int(h[48:58].decode().strip())
    names.append((name, size)); off += 60 + size + (size % 2)
for name, size in names: print(f'  {name}  {size} bytes')
PY
fi
