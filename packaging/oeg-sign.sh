#!/usr/bin/env bash
set -euo pipefail
case "${1:-}" in
 --help|-h) echo 'Usage: oeg-sign.sh --print-plan | ARTIFACT SIGNING_KEY'; exit 0;;
 --print-plan) echo 'Create SHA-256 digest manifest and sign it with an existing GPG secret key.'; exit 0;;
esac
if [ "$#" -ne 2 ]; then echo 'Expected artifact and signing key' >&2; exit 2; fi
artifact=$(realpath "$1")
manifest="$artifact.sha256"
(cd "$(dirname "$artifact")" && sha256sum "$(basename "$artifact")") > "$manifest"
gpg --batch --local-user "$2" --armor --detach-sign --output "$manifest.asc" "$manifest"
printf 'Created %s and %s.asc\n' "$manifest" "$manifest"
