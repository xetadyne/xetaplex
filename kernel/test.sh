#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
# Boot an isolated RAM-only guest and exercise the exact module payload.
set -eu
test "$#" = 1
payload=$(cd "$1" && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cd "$work"
mkdir bin dev proc sys
cp "$(command -v busybox)" bin/busybox
if readelf -l bin/busybox | grep -q INTERP; then
    echo "Use a static BusyBox for the test guest" >&2
    exit 1
fi
cp "$payload"/*.ko "$payload"/kernel.release .
cat > init <<'GUEST'
#!/bin/busybox sh
set -eu
# The guest owns its RAM filesystem and has no external storage.
export PATH=/bin
/bin/busybox --install -s /bin
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev
exec </dev/console >/dev/console 2>&1
test "$(uname -r)" = "$(cat /kernel.release)"
for module in fuse cuse virtiofs xetafs; do
    insmod "/$module.ko"
    test -s "/sys/module/$module/initstate"
    test "$(cat "/sys/module/$module/initstate")" = live
done
for fs in fuse virtiofs xetafs; do
    grep -qw "$fs" /proc/filesystems
done
for module in xetafs virtiofs cuse fuse; do
    rmmod "$module"
    test ! -e "/sys/module/$module"
done
echo "kernel module test passed"
poweroff -f
GUEST
chmod 755 init
find bin dev proc sys init kernel.release ./*.ko -print > files
cpio --quiet -o -H newc --owner=0:0 < files > test.cpio
gzip -n test.cpio

# TCG also works on hosted runners without nested virtualization.
case "$(uname -m)" in
    x86_64) console=ttyS0; set -- qemu-system-x86_64 -machine q35 -cpu max ;;
    aarch64) console=ttyAMA0; set -- qemu-system-aarch64 -machine virt -cpu max ;;
    *) exit 2 ;;
esac
result=0
timeout 150 "$@" -accel tcg -m 512 -smp 1 -no-reboot -nodefaults \
    -display none -serial stdio -nic none -kernel "$payload/kernel" \
    -initrd test.cpio.gz -append "console=$console panic=1 panic_on_warn=1 oops=panic" \
    > console.log 2>&1 || result=$?
cat console.log
test "$result" = 0
grep -q '^kernel module test passed' console.log
if grep -Eq 'Kernel panic|BUG:|WARNING:|Oops:' console.log; then
    exit 1
fi
