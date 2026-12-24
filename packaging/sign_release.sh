#!/usr/bin/env bash
# Sign the checksums of the four packages for this release. Import the signer
# from stdin in an isolated GnuPG home and verify against the shipped keyring.
set -euo pipefail

version="${1:?usage: sign_release.sh VERSION DIST_DIR PUBLIC_KEYRING}"
dist="$(cd "${2:?missing dist directory}" && pwd)"
keyring="$(cd "$(dirname "${3:?missing public keyring}")" && pwd)/$(basename "$3")"
[[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]

sign_home="$(mktemp -d /tmp/qm-sign.XXXXXX)"
cleanup() {
    gpgconf --homedir "$sign_home" --kill gpg-agent || true
    rm -rf -- "$sign_home"
}
trap cleanup EXIT

cd "$dist"
sha256sum -- \
    "matrix_${version}_all.deb" \
    "matrix-${version}.tar.gz" \
    "matrix-${version}-1.noarch.rpm" \
    "matrix-${version}-1-any.pkg.tar.zst" > "$sign_home/SHA256SUMS"

gpg --homedir "$sign_home" --batch --import
gpg --homedir "$sign_home" --batch --pinentry-mode loopback --passphrase '' \
    --digest-algo SHA256 --detach-sign "$sign_home/SHA256SUMS"
# gpgv cannot read an ASCII-armored keyring ("Invalid packet"): convert to
# binary first. The shipped keyring is armored for apt; test keyrings are
# already binary, so only dearmor when the file is actually armored.
binary_keyring="$sign_home/release-keyring.gpg"
if head -c 100 "$keyring" | grep -q "BEGIN PGP PUBLIC KEY BLOCK"; then
    gpg --homedir "$sign_home" --batch --yes --dearmor -o "$binary_keyring" "$keyring"
else
    cp -- "$keyring" "$binary_keyring"
fi
gpgv --homedir "$sign_home" --keyring "$binary_keyring" \
    --weak-digest SHA1 "$sign_home/SHA256SUMS.sig" "$sign_home/SHA256SUMS"
mv -- "$sign_home/SHA256SUMS" "$sign_home/SHA256SUMS.sig" "$dist/"
