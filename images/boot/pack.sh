#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# Assemble a complete initramfs from a fresh locked boot or utility root.
set -euo pipefail
test "$#" = 5
role=$1
root=$(realpath "$2")
payload=$(realpath "$3")
programs=$(realpath "$4")
out=$(realpath -m "$5")
test ! -e "$out" && test ! -L "$out" || exit 1
case "$role" in
    boot) touch "$root/etc/guest-workload" ;;
    utility) test ! -e "$root/etc/guest-workload" ;;
    *) exit 2 ;;
esac
release=$(python3 -IB kernel/build.py release)
test "$(cat "$payload/kernel.release")" = "$release"
mkdir -p "$root"/{bin,sbin,usr/bin,usr/sbin,proc,sys,dev,run,mnt,tmp}
chmod 1777 "$root/tmp"
install -m755 "$(dirname "$0")/init" "$root/init"

# Keep the driver directory and the module index in the same boot archive.
modules="$root/lib/modules/$release"
install -D -m644 "$payload/xetafs.ko" "$modules/extra/xetafs.ko"
for module in fuse cuse virtiofs; do
    install -D -m644 "$payload/$module.ko" "$modules/kernel/fs/fuse/$module.ko"
done
depmod -b "$root" "$release"
for program in xetafsd xetafs-direct-receiver; do
    install -m755 "$programs/$program" "$root/usr/sbin/$program"
done

# The cpio order and timestamps do not depend on the package installation time.
cd "$root"
find . -exec touch -h -d @0 {} +
find . -print0 | LC_ALL=C sort -z |
    cpio --quiet --null --reproducible -o -H newc | gzip -n > "$out"
