#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# Exercise the recipient instructions in an empty directory on native Linux.
# Only run this with a verified and trusted source set. It contains build code.
set -euo pipefail
export LC_ALL=C
test "$#" = 2
cpu=$1
test "$(dpkg --print-architecture)" = "$cpu"
test -z "$(ls -A)"

# Use the programs and patches shipped in the archive, including its own
# signature checker and build scripts. Do not borrow inputs from the checkout.
tar -xf "$2"
tar -xf xetaplex.tar
mkdir inputs
for file in linux/linux-*.tar.* linux/stable.gpg; do
    cp "$file" "inputs/$(sha256sum "$file" | cut -d ' ' -f 1)"
done

# The only Cargo source is the set of crate archives in this source bundle.
export CARGO_HOME="$PWD/cargo"
export CARGO_NET_OFFLINE=true
mkdir vendor
for crate in programs/*.crate; do
    name=$(basename "$crate" .crate)
    tar -xzf "$crate" -C vendor
    printf '{"files":{},"package":"%s"}' \
        "$(sha256sum "$crate" | cut -d ' ' -f 1)" \
        > "vendor/$name/.cargo-checksum.json"
done
mkdir -p xetaplex/.cargo
cat > xetaplex/.cargo/config.toml <<CONFIG
[source.crates-io]
replace-with = "vendor"
[source.vendor]
directory = "$PWD/vendor"
CONFIG
(
    cd xetaplex
    export RUSTUP_TOOLCHAIN=1.100.1
    bash images/programs.sh build ../programs-out
    for package in components/xetafs-sync/bins/xetafsd components/xetafs-direct/receiver; do
        cargo test --locked --offline --manifest-path "$package/Cargo.toml"
    done
)
sha256sum programs-out/xetafsd programs-out/xetafs-direct-receiver

# Require the recorded configuration and ABI. Print exact matches and
# differences separately so byte variation cannot mask a failed guest boot.
python3 -u xetaplex/kernel/build.py build "$cpu" inputs native
sh xetaplex/kernel/test.sh native/payload
diff -u "linux/kernel-$cpu.config" native/payload/kernel.config
sha256sum native/payload/* > rebuilt.sha256
grep '  native/payload/' "linux/build-$cpu.sha256" > original.sha256
diff -u <(cut -c67- original.sha256) <(cut -c67- rebuilt.sha256)
for leaf in kernel.config kernel.release Module.symvers; do
    grep -Fx "$(sha256sum "native/payload/$leaf")" original.sha256
done

# The latent entropy plugin can change generated code across builds. Keep
# the complete comparison visible even when configuration and ABI match.
if diff -u original.sha256 rebuilt.sha256; then
    echo "All kernel payloads match byte for byte"
else
    test "$?" = 1
    echo "::warning::Kernel or module bytes differ. Review the digests above."
fi
