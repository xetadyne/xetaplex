#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# Build and check a disk set on a disposable native Ubuntu runner.
set -euo pipefail
test "$#" = 4
action=$1
cache=$(realpath -m "$2")
native=$(realpath -m "$3")
out=$(realpath -m "$4")
cpu=$(dpkg --print-architecture)
case "$cpu" in
    amd64) bin=k3s ;;
    arm64) bin=k3s-arm64 ;;
    *) exit 2 ;;
esac
lock="images/alpine/locks/$cpu.json"
debian="images/debian/locks/$cpu.json"
payload="$native/payload"
release=$(python3 -IB kernel/build.py release)
tag=v1.35.11+k3s1
export GOTOOLCHAIN=local GOPROXY=off CGO_ENABLED=0

# Fetch external inputs before entering the build phase. Never resolve a
# container registry reference from the contents of the archive.
if [ "$action" = fetch ]; then
    mkdir -p "$cache/k3s"
    if [ ! -e "$cache/keys" ]; then
        bash images/debian/keyring.sh "$cache/keys"
    fi
    go run tools/debian_root/{main,control,fetch,lock,build,filesystem}.go \
        fetch -lock "$debian" -inputs "$cache/debian"
    python3 images/alpine/packages.py fetch "$cache/alpine" "$lock"
    bash images/programs.sh fetch "$out/programs"
    gh release download "$tag" --repo k3s-io/k3s --dir "$cache/k3s" \
        --skip-existing --pattern "$bin" --pattern k3s-images.txt \
        --pattern "k3s-airgap-images-$cpu.tar.zst"
    exit
fi

# Keep the public inputs together but write all generated files elsewhere.
if [ "$action" = build ]; then
    mkdir "$out"
    test "$(cat "$payload/kernel.release")" = "$release"
    python3 components/xetafs-sync/scripts/check-build.py build \
        "$(uname -m)" "$release" "$payload"
    go run tools/k3s_inventory/main.go "$cpu" \
        "$cache/k3s/k3s-airgap-images-$cpu.tar.zst" \
        "$cache/k3s/k3s-images.txt" > "$out/airgap.json"
    go build -o "$out/kernel_disk" tools/kernel_disk/{main,gpt,inputs,record}.go
    bash images/programs.sh build "$out/programs"

    # The distribution package scripts run only on this disposable builder.
    sudo -n unshare --net python3 -B images/alpine/install.py \
        "$cache/alpine" "$out/roots" boot utility container kubernetes
    # Name the input and source of each file that is added to early userspace.
    modules="lib/modules/$release"
    added=(--add init images/boot/init images/boot/init
        --add usr/sbin/xetafsd "$out/programs/xetafsd"
        components/xetafs-sync/bins/xetafsd
        --add usr/sbin/xetafs-direct-receiver
        "$out/programs/xetafs-direct-receiver" components/xetafs-direct/receiver
        --add "$modules/extra/xetafs.ko" "$payload/xetafs.ko"
        components/xetafs-sync/module)
    for module in fuse cuse virtiofs; do
        added+=(--add "$modules/kernel/fs/fuse/$module.ko" "$payload/$module.ko"
            components/xetafs-direct)
    done
    # Packing finalizes a root. Nothing changes it before the inventory.
    for role in utility boot; do
        sudo -n unshare --net bash images/boot/pack.sh "$role" \
            "$out/roots/$role" "$payload" "$out/programs" "$out/$role.gz"
        {
            sudo -n unshare --net python3 -IB images/inventory/inventory.py \
                "$role" "$out/roots/$role" "$lock" "${added[@]}"
        } > "$out/$role.inventory.json"
    done
    # Debian shares the signed early userspace but has its own root.
    go build -o "$out/debian_root" \
        tools/debian_root/{main,control,fetch,lock,build,filesystem}.go
    sudo -n unshare --net "$out/debian_root" build -lock "$debian" \
        -inputs "$cache/debian" -keyring "$cache/keys/debian.gpg" \
        -size 2048 -out "$out/debian"
    version=$(jq -er '.debianVersion' "$out/debian/root.json")
    "$out/kernel_disk" build -kind debian -cpu "$cpu" -release "$release" \
        -kernel "$payload/kernel" -initramfs "$out/boot.gz" \
        -root "$out/debian/root.ext4" -distro debian -distro-version "$version" \
        -out "$out"

    for kind in utility container kubernetes; do
        options=()
        initramfs="$out/utility.gz"
        if [ "$kind" != utility ]; then
            initramfs="$out/boot.gz"
            sudo -n unshare --net bash images/alpine/root.sh "$kind" \
                "$out/roots/$kind" "$cache/k3s" "$out/$kind.ext4"
            added=()
            if [ "$kind" = kubernetes ]; then
                archive="k3s-airgap-images-$cpu.tar.zst"
                added=(--add usr/local/bin/k3s "$cache/k3s/$bin"
                    "k3s-io/k3s@$tag"
                    --add var/lib/rancher/k3s/agent/images/airgap.tar.zst
                    "$cache/k3s/$archive" "k3s-io/k3s@$tag")
            fi
            {
                sudo -n unshare --net python3 -IB images/inventory/inventory.py \
                    "$kind" "$out/roots/$kind" "$lock" "${added[@]}"
            } > "$out/$kind.inventory.json"
            runtime="$tag"
            if [ "$kind" = container ]; then
                runtime=$(jq -er '.files[] | select(.package=="docker-engine")
                    | .version | split("-r")[0]' "$lock")
            fi
            options=(-root "$out/$kind.ext4" -runtime-version "$runtime")
        fi
        "$out/kernel_disk" build -kind "$kind" -cpu "$cpu" -release "$release" \
            -kernel "$payload/kernel" -initramfs "$initramfs" \
            -distro alpine -distro-version 3.25.1 "${options[@]}" -out "$out"
    done
    exit
fi

if [ "$action" = test ]; then
    for kind in utility debian container kubernetes; do
        disk="$out/xetaplex-$kind-$cpu.img.zst"
        sha256sum "$disk"
        bash images/boot/test.sh "$out/kernel_disk" "$disk" "$out/$kind-test"
    done
    exit
fi
exit 2
