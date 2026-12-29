# Building xetafsd

The guest bridge is a standalone Rust crate. Build from this directory
with its Cargo.lock and the adjacent component tree. The tests use
`../../tests/guest-link-v1.jsonl`. Keep that arbitration fixture in its
original location.

The following commands use a Rust toolchain supporting edition 2024,
the selected Linux musl standard library, and the bundled rust-lld
linker. The examples use Rust 1.100.1 and a Unix shell. Choose
`aarch64-unknown-linux-musl` or `x86_64-unknown-linux-musl` to match the
guest. Supply the target, the package index and the locked dependency
sources separately before using offline mode. Set `CARGO_TARGET_DIR`
to a writable output directory outside the source tree.

```sh
target=aarch64-unknown-linux-musl
host=$(rustc -vV | sed -n 's/host: //p')
linker="$(rustc --print sysroot)/lib/rustlib/$host/bin/rust-lld"
cargo test --locked --offline
RUSTFLAGS="-Clinker-flavor=ld.lld -Clinker=$linker -Clink-self-contained=yes" \
    cargo build --locked --offline --target "$target"
```

These commands produce a development build for local use. Rust can
embed local source and dependency paths even after stripping debug
information. To compare builds in different directories, use the same
toolchain and consistent `--remap-path-prefix` settings for the source,
dependency cache, toolchain and target directories. Include those
settings alongside the linker options in the same flags list. If you
compare stripped binaries, use the same strip tool and options on both
builds. Compare the resulting bytes separately on each architecture.

The development binary is at `$CARGO_TARGET_DIR/$target/debug/xetafsd`.
Native tests exercise the host-independent protocol code. Run the
Linux-specific tests in a matching Linux environment. The kernel module,
its build inputs and the VM host are separate from the bridge build.
