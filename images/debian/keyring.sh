#!/bin/bash
# SPDX-License-Identifier: MIT
# Augment the distribution keyring on Ubuntu 24.04 for Debian 13.
set -euo pipefail
test "$#" = 1
directory=$(realpath -m "$1")
# Only publish a complete keyring. A failed fetch must be safe to repeat.
test ! -e "$directory" && test ! -L "$directory" || exit 1
work=$(mktemp -d "$directory.XXXXXXXX")
trap 'rm -rf -- "$work"' EXIT
cd "$work"
for name in archive-key-13 archive-key-13-security release-13; do
    curl -qfsS --retry 3 --max-time 60 --proto '=https' \
        "https://ftp-master.debian.org/keys/$name.asc" -o "$name.asc"
done
sha256sum -c - <<'KEYS'
844c07d242db37f283afab9d5531270a0550841e90f9f1a9c3bd599722b808b7  archive-key-13-security.asc
6f1d277429dd7ffedcc6f8688a7ad9a458859b1139ffa026d1eeaadcbffb0da7  archive-key-13.asc
4d097bb93f83d731f475c5b92a0c2fcf108cfce1d4932792fca72d00b48d198b  release-13.asc
KEYS

# Leave the host trust store untouched.
cat /usr/share/keyrings/debian-archive-keyring.gpg > debian.gpg
for key in *.asc; do
    gpg --no-options --batch --dearmor < "$key" >> debian.gpg
done
cd /
mv -T "$work" "$directory"
trap - EXIT
