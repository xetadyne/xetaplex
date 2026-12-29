#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# Extract the actual image and start it with no network or shared directories.
set -euo pipefail
test "$#" = 3
tool=$(realpath "$1")
image=$(realpath "$2")
work=$(realpath -m "$3")
"$tool" verify -image "$image"
mkdir "$work"
cd "$work"
zstd -q -d --sparse "$image" -o disk.img
"$tool" extract -image disk.img -out boot
case "$(uname -m)" in
    x86_64) console=ttyS0; set -- qemu-system-x86_64 -machine q35 -cpu max ;;
    aarch64) console=ttyAMA0; set -- qemu-system-aarch64 -machine virt -cpu max ;;
    *) exit 2 ;;
esac

# Utility receives no drive. Use a temporary snapshot for writable guests.
case "$(basename "$image")" in
    xetaplex-utility-*) ;;
    *) set -- "$@" -drive file=disk.img,format=raw,if=virtio,snapshot=on ;;
esac
status=0
timeout 180 "$@" -accel tcg -m 768 -smp 1 -no-reboot -nodefaults \
    -display none -serial stdio -nic none -kernel boot/kernel \
    -initrd boot/initramfs \
    -append "console=$console panic=1 panic_on_warn=1 oops=panic guest.selftest=1" \
    > console.log 2>&1 || status=$?
cat console.log
test "$status" = 0
grep -q '^guest disk self-test passed' console.log
if grep -Eq 'Kernel panic|BUG:|WARNING:|Oops:' console.log; then
    exit 1
fi
