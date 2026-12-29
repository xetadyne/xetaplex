# xetafs Direct

xetafs Direct presents host directories directly in a Linux guest. It has a
matching `fuse.ko` and `virtiofs.ko` pair and a small guest receiver for
directory observations from the host.

- [Module guide](MODULE.md): mount options, lifetime and guest files.
- [Build guide](../xetafs-sync/BUILDING.md): inputs and steps for both CPUs.
- [Observation protocol](PROTOCOL.md): authority, framing, local ABI, identity
  acquisition and interoperability limits.
- [Byte vectors](tests/observation-v1.txt) for that protocol.
- [Direct patches](patches/README.md) and [stock sources](upstream/fs/fuse/).
- [Origin of the module source](ORIGIN.md) and the changes made to it.
- [Architecture overview](../../ARCHITECTURE.md): how the parts connect.

## Receiver

The receiver is a Rust crate in `receiver/` with one locked dependency, libc
0.2.186. The examples use Rust 1.100.1. Supply the target's standard library
and the locked dependency first, and set `CARGO_TARGET_DIR` to a writable
directory outside the source tree. Run all `cargo` commands in this file from
`receiver/`:

```sh
cargo test --locked --offline -j 1
cargo clippy --locked --offline --all-targets -j 1 -- -D warnings

target=aarch64-unknown-linux-musl  # or x86_64-unknown-linux-musl
host=$(rustc -vV | sed -n 's/host: //p')
linker="$(rustc --print sysroot)/lib/rustlib/$host/bin/rust-lld"
RUSTFLAGS="-Clinker-flavor=ld.lld -Clinker=$linker -Clink-self-contained=yes" \
  cargo build --locked --offline -j 1 --target "$target"
```

The single dependency is libc, only on Linux,
for Linux vsock, directory identity observation and one local ioctl. There
are no dependency downloads, callbacks, configuration files or shell helpers.

The guest administrator opens the root of the private base mount and starts
`xetafs-direct-receiver --admin-fd N` with that descriptor. The administrator
also chooses the mounts and passes the descriptor on. The receiver never opens
a path supplied by a peer. This executable requires the matching kernel
observation ABI. A successful start on another FUSE mount would not show that
the mount is authorized.

The independent example prints counts, preserving names as raw bytes internally:

```sh
cargo run --locked --offline --bin direct-peer -- pair
cargo run --locked --offline --bin direct-peer -- produce 9 21 sample |
  cargo run --locked --offline --bin direct-peer -- consume
```

The numbers above are illustrative framing data. For actual known identities,
an explicitly selected guest directory can be observed through its held FD:

```sh
exec 3< /explicit/permitted/guest/directory
direct-peer identity --directory-fd 3
```

Those observed numbers are scoped to that connection and mount. Pass the
directory FD explicitly to the command. The command rejects
unsupported observer interfaces rather than manufacturing an ID. The example
`produce` writes a redirected-file frame, so no readiness exchange occurs in
that one-way mode. A real producer on port 5012 must wait for `R` first.
The `pair` mode uses an anonymous Unix socket pair, a separately implemented
producer, the receiver's semantic consumer, `R` readiness and seven-byte
producer fragments. It opens no network listener or persistent socket path.

For a live harness that has deliberately supplied a full-duplex socket as FD
3, use `direct-peer send NODE INODE NAME <&3 >&3`. The example reads exactly
`R` before writing and checks its flush. FD 3 must be in blocking mode: `send`
does not retry `EAGAIN`, so a nonblocking socket can fail before `R` arrives
or part way through the frame. Duplicated descriptors share that mode, so the
harness must not make its own copy nonblocking while `send` runs. The harness
owns socket selection, connection and I/O deadlines. It must stop a stalled
example. `send` creates no socket. The IDs must come from the same current
guest mount.

The receiver is the only listener on guest port 5012. The separate xetafsd
process for synchronized shares listens only on guest port 5010.

Tests cover every two-fragment split, coalescing, bad tails before submission,
truncation, counts, raw names, loss, failed readiness, rejected peers, stale
session tokens, replacement and reconnect. A clearly marked kernel model
checks unknown/stale identity semantics, without claiming native enforcement.
The poll-turn checks also keep a pending host frame serviceable during
repeated rejected peers, failed greetings and a drained accept queue. A
deadline check supplies its own clock values to show that rejected peers and
late fragments cannot extend an unfinished frame's budget.

## Licenses

Copyright (c) 2026 xetadyne, LLC for xetadyne’s contributions only.

| Material | License |
| --- | --- |
| Stock Linux sources in `upstream/`, `patches/`, `scripts/`, `MODULE.md`, `ORIGIN.md` and both SHA-256 manifests | [GPL-2.0-only](COPYING) |
| Standalone receiver and peer example in `receiver/`, this README, `PROTOCOL.md` and `tests/observation-v1.txt` | [MIT](LICENSE-MIT) |

The modules are based on Linux 7.3.11 and include the work of its authors. Keep
the [module origin record](ORIGIN.md), original file notices and both license
texts with the source. Third-party materials retain their own terms. The
[license manifest](../../LICENSES.md) lists both components and their external
dependencies.
