#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# Materialize and authenticate the native apk tool and distribution keys.
set -euo pipefail
if [[ $# != 2 || ( $1 != fetch && $1 != verify ) ]]; then
    echo "usage: bootstrap.sh fetch|verify CACHE" >&2
    exit 2
fi
mode=$1
cache=$2
if [[ $mode == fetch ]]; then mkdir -p "$cache"; fi
cd "$cache"
stage=$(mktemp -d .verify.XXXXXXXX)
trap 'rm -rf "$stage"' EXIT
chmod 700 "$stage"

# A changed key, package or release file requires an explicit lock update.
check_input() {
    local name=$1 size=$2 digest=$3 url=$4
    if [[ $mode == fetch && ! -e $name ]]; then
        curl -qfsS --proto '=https' --max-time 120 --max-filesize "$size" \
            -o "$stage/$name" "$url"
        (cd "$stage"; echo "$digest  $name" | sha256sum -c -)
        mv "$stage/$name" "$name"
    fi
    test -f "$name" && test ! -L "$name" || exit 1
    test "$(wc -c < "$name")" -eq "$size"
    echo "$digest  $name" | sha256sum -c -
}

arch=$(uname -m)
if [[ $arch == arm64 ]]; then arch=aarch64; fi
case "$arch" in
    x86_64)
        bytes=3722961
        root=b1382140c8e6c1b83d2aa7a1e2f1ea96d049110e9e75f79ea64af63ec0fa5a53
        sig=9d4022669ecf951ed83d36dbf2f8e93d5e14b379f6cc9409228622560dfa1ea7
        ;;
    aarch64)
        bytes=4048131
        root=ec3045bc27d4fdb0a6f4405f7f8a71058477832225c03f853f062e949d442964
        sig=f2ebbf1c3d2276ff55f6a9e40ca6008ac2577c660546a4113c2b066fb5815379
        ;;
    *) exit 2 ;;
esac

base=https://dl-cdn.alpinelinux.org/alpine/v3.25/releases
archive=alpine-minirootfs-3.25.1-$arch.tar.gz
check_input "$archive" "$bytes" "$root" "$base/$arch/$archive"
check_input "$archive.asc" 870 "$sig" "$base/$arch/$archive.asc"
check_input ncopa.asc 3092 \
    75a9a7e0cc35bfa946ce40c26133b3ed29a204fbd98a3b33331b659d927b3027 \
    https://alpinelinux.org/keys/ncopa.asc
gpg --homedir "$stage" --batch --dearmor < ncopa.asc > "$stage/ncopa.gpg"
gpgv --keyring "$PWD/$stage/ncopa.gpg" --status-fd 1 "$archive.asc" "$archive" \
    > "$stage/status"
grep -F '[GNUPG:] VALIDSIG 0482D84022F52DF1C4E7CD43293ACD0907D9495A ' "$stage/status"
