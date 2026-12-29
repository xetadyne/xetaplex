#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# Prepare a native compiler on a disposable Linux runner, then disconnect it.
set -euo pipefail
test "$#" = 2
cpu=$1
work=$(realpath "$2")
root=$work/builder
arch=$(uname -m)
case "$cpu-$arch" in
    amd64-x86_64)
        base=cdaa38cb8de3537967ee5b6c9b6cd00cc962da2b018e6eea48696bb274923012
        tool=9849f4e04ee35303714e34fbc3ac8ab44ea3e448a95aa182f91e3b9b79c710ec
        ;;
    arm64-aarch64)
        base=4b14c18f7e90a063b61462ea1462a5732c154bf6adad594974fe6487cd98a8de
        tool=6c2f29b458b5add0835f18b776f69c8881a6d88428f1484a6da55755e620757e
        ;;
    *) exit 2 ;;
esac

# Check the source and patch inputs before installing build tools.
python3 -IB images/source_sets/runtime.py verify kubernetes "$work/runtime"

# Accept only the pinned build tools from the two official distribution sites.
fetch() {
    local output=$1 url=$2 digest=$3
    curl -qfsS --proto '=https' --max-time 180 --max-filesize 70000000 \
        -o "$output" "$url"
    echo "$digest  $output" | sha256sum -c -
}

mirror=https://dl-cdn.alpinelinux.org/alpine/v3.24
archive=alpine-minirootfs-3.24.4-$arch.tar.gz
fetch "$work/root.tar.gz" "$mirror/releases/$arch/$archive" "$base"
fetch "$work/go.tar.gz" "https://dl.google.com/go/go1.26.11.linux-$cpu.tar.gz" "$tool"

# Only the compiler environment uses the current signed main repository.
# The two libraries under test come from the collected source archives.
mkdir "$root"
sudo -n tar -C "$root" -xzf "$work/root.tar.gz"
echo "$mirror/main" | sudo -n tee "$root/etc/apk/repositories" >/dev/null
sudo -n cp -L /etc/resolv.conf "$root/etc/resolv.conf"
sudo -n chroot "$root" /sbin/apk --no-cache add bash binutils coreutils \
    gcc gperf linux-headers make musl-dev patch pkgconf python3 sed tar \
    zlib-dev zlib-static
sudo -n mkdir -p "$root/usr/local" "$root/src/images"
sudo -n tar -C "$root/usr/local" -xzf "$work/go.tar.gz"

# Move verified archives into place. Keep them read-only to the build user.
sudo -n cp -R images/kubernetes "$root/src/images/"
sudo -n mv "$work"/{cache,reports,runtime} "$root/src/"
sudo -n chmod -R a+rX "$root/src"
sudo -n install -d -o 65534 -g 65534 -m 0755 "$root/output"
sudo -n mkdir -p "$root/usr/lib/pkgconfig"
sudo -n ln -s /output/local/lib/pkgconfig/libseccomp.pc "$root/usr/lib/pkgconfig/"
sudo -n ln -s /output/local/lib/libsqlite3.a "$root/usr/lib/libsqlite3.a"
sudo -n ln -s /output/local/include/sqlite3.h "$root/usr/include/sqlite3.h"

# Keep the build's processes, devices and network separate from the runner.
sudo -n unshare --net --mount --pid --fork --kill-child bash -eu -c '
    root=$1
    mount -t proc proc "$root/proc"
    for device in null zero urandom; do
        touch "$root/dev/$device"
        mount --bind "/dev/$device" "$root/dev/$device"
    done
    exec chroot --userspec=65534:65534 "$root" /usr/bin/env -i \
        PATH=/usr/local/go/bin:/usr/bin:/bin:/usr/sbin:/sbin \
        HOME=/output LC_ALL=C /bin/bash /src/images/kubernetes/relink_libs.sh "$2"
' relink "$root" "$cpu"

# Export a bounded regular report only. Leave compiled code in the builder.
report=relink-$cpu.json
file=$root/output/result/$report
test -f "$file" && test ! -L "$file" && test "$(stat -c %s "$file")" -le 1048576 || exit 1
cp "$file" "$report"
