#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# Build both guest programs directly from the public Rust crates.
set -euo pipefail
test "$#" = 2
case "$(uname -m)" in
    x86_64|aarch64) target=$(uname -m)-unknown-linux-musl ;;
    *) exit 2 ;;
esac
crates=(components/xetafs-sync/bins/xetafsd components/xetafs-direct/receiver)
export RUSTUP_TOOLCHAIN=1.100.1
out=$(realpath -m "$2")
case "$1" in
    fetch)
        rustup toolchain install "$RUSTUP_TOOLCHAIN" --profile minimal \
            --target "$target" --no-self-update
        for crate in "${crates[@]}"; do
            cargo fetch --locked --manifest-path "$crate/Cargo.toml"
        done
        ;;
    build)
        host=$(rustc -vV | sed -n 's/host: //p')
        linker="$(rustc --print sysroot)/lib/rustlib/$host/bin/rust-lld"
        export RUSTFLAGS="-Clinker-flavor=ld.lld -Clinker=$linker -Clink-self-contained=yes"
        export CARGO_TARGET_DIR="$out/target"
        export CARGO_PROFILE_DEV_STRIP=debuginfo
        export CARGO_PROFILE_DEV_OPT_LEVEL=2
        mkdir "$out"
        for crate in "${crates[@]}"; do
            cargo build --locked --offline --target "$target" \
                --manifest-path "$crate/Cargo.toml"
        done
        for program in xetafsd xetafs-direct-receiver; do
            install -m755 "$out/target/$target/debug/$program" "$out/$program"
            readelf -h -l "$out/$program" > "$out/$program.elf"
            if grep -q INTERP "$out/$program.elf"; then exit 1; fi
        done
        ;;
    *) exit 2 ;;
esac
