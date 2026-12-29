#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# Finalize an Alpine workload on the builder without mounting its filesystem.
set -euo pipefail
test "$#" = 4
kind=$1
root=$(realpath "$2")
inputs=$(realpath "$3")
out=$(realpath -m "$4")
test ! -e "$out" && test ! -L "$out" || exit 1
mkdir -p "$root"/{proc,dev,sys,run,etc/xetaplex}
case "$kind" in
    container)
        marker=docker
        test -x "$root/usr/bin/dockerd"
        test -x "$root/usr/bin/docker"
        ;;
    kubernetes)
        marker=k3s
        cd "$inputs"
        case "$(uname -m)" in
            x86_64)
                cpu=amd64
                bin=k3s
                digest=d8f79c8c5773ba5ac5709f20e2ad79019f2e61c9674a3a5d60b366f597cb5e97
                bundle=a6b64d13f6fefd1d8580bf8e287771d46c96136031190982d13ba44aada0634d
                ;;
            aarch64)
                cpu=arm64
                bin=k3s-arm64
                digest=089e966dccae8165de3903b19e794b6fa64e5a23a8d9c891d2ad871c7d0daf09
                bundle=c0ddd11f4fca0dfa9962597f5501abb6569c1ebb4bc779fb8abf3e109b4e4dac
                ;;
            *) exit 2 ;;
        esac
        archive=k3s-airgap-images-$cpu.tar.zst
        echo "$digest  $bin" | sha256sum -c -
        echo "$bundle  $archive" | sha256sum -c -
        install -D -m755 "$bin" "$root/usr/local/bin/k3s"
        # K3s imports compressed archives from its local images directory.
        install -D -m644 "$archive" \
            "$root/var/lib/rancher/k3s/agent/images/airgap.tar.zst"
        mkdir -p "$root/etc/rancher/k3s"
        cat > "$root/etc/rancher/k3s/config.yaml" <<'EOF'
flannel-backend: "host-gw"
write-kubeconfig-mode: "0600"
disable-cloud-controller: true
disable-default-registry-endpoint: true
EOF
        ;;
    *) exit 2 ;;
esac
echo "$marker" > "$root/etc/xetaplex/workload-runtime"

# Do not ship a builder identity. Newly created VMs get a writable clone.
test ! -s "$root/etc/machine-id"
test ! -s "$root/etc/resolv.conf"
test "$(cat "$root/etc/hostname")" = localhost
truncate -s 2G "$out"
mkfs.ext4 -q -F -m 0 -d "$root" "$out"
e2fsck -fn "$out"
