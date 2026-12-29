# Build both guest components

This guide rebuilds the guest files of both components from named inputs, on
`aarch64` and `x86_64`:

| Component | Kernel modules | Guest program |
| --- | --- | --- |
| Synchronized (`components/xetafs-sync`) | `xetafs.ko` | `xetafsd` |
| Direct (`components/xetafs-direct`) | `fuse.ko`, `virtiofs.ko` | `xetafs-direct-receiver` |

The native Linux build produces the kernel, CUSE and both sets of sharing
modules from the same tree. Kernel compilation and the application-independent
Rust builds can both run offline after fetching their inputs.

## Task shortcuts

The [Taskfile](../../Taskfile.yml) offers shortcuts for the preparation host.
The rest of this guide gives the individual commands. Run the shortcuts
from the repository root with [Task](https://taskfile.dev/) 3.55 or later.
The Rust builds use the locked crates and development profile.

```sh
# Optionally populate the Cargo cache first. This step uses the network.
task fetch

# Build the two example programs for this computer.
task build

# With the corresponding Rust musl targets installed, build the guest programs.
task build:guest CPU=aarch64
task build:guest CPU=x86_64
```

With Cargo's default output directories, look under `components/` for:

| Program | Path |
| --- | --- |
| Broker | `xetafs-sync/examples/target/debug/broker` |
| Direct peer | `xetafs-direct/receiver/target/debug/direct-peer` |
| Synchronized bridge | `xetafs-sync/bins/xetafsd/target/TARGET/debug/xetafsd` |
| Direct receiver | `xetafs-direct/receiver/target/TARGET/debug/xetafs-direct-receiver` |

Replace `TARGET` with `aarch64-unknown-linux-musl` or
`x86_64-unknown-linux-musl`. If you set `CARGO_TARGET_DIR`, it replaces the
path through `target/` in each row. The guest programs need the matching
modules to run in Linux.

## Build the modules

Use an ordinary user on a native Linux host. The [workflow](../../.github/workflows/kernel.yml)
uses Ubuntu 24.04 with GCC 13 and its plugin headers, binutils, GNU make,
libelf and OpenSSL development headers, pahole, flex, bison, bc, xz, zstd,
Python 3.11 or newer, Git, curl and gpgv. For the boot test supply QEMU for
the native CPU, GNU cpio, gzip, timeout and static BusyBox.

| Published CPU | Machine | Linux ARCH | Boot target | Rust target prefix |
| --- | --- | --- | --- | --- |
| amd64 | x86_64 | x86_64 | bzImage | x86_64 |
| arm64 | aarch64 | arm64 | Image | aarch64 |

From the repository root, use a private writable cache and a fresh output
directory outside the checkout. Replace `amd64` with `arm64` on ARM.

```sh
task kernel:linux:fetch CACHE="$cache"
task kernel:linux:build CPU=amd64 CACHE="$cache" OUT="$out"
task kernel:linux:test OUT="$out"
```

Equivalent commands without Task:

```sh
python3 kernel/build.py fetch "$cache"
python3 kernel/build.py build amd64 "$cache" "$out"
sh kernel/test.sh "$out/payload"
```

The first command downloads the [stable archive](../xetafs-direct/ORIGIN.md),
signature and key to files named by SHA-256. Compare the pinned fingerprint
with [kernel.org](https://www.kernel.org/signature.html) when updating.
Both fetch and build verify all three digests and the signature on the
uncompressed tar. Keep the cache with the source tree for offline builds.

The build checks the upstream FUSE snapshot, applies the ordered patches
and resolves the common and CPU configuration over Linux defaults.
It builds the external module against the same generated headers, symbol
versions and kernel BTF. Never substitute modules from a second build.
Compiler instrumentation can vary between runs. Compare the final
`kernel.config`, `Module.symvers`, compiler versions and payload digests
when investigating a difference.

The `payload` directory contains the boot kernel, kernel release, build
records and four modules. The checker verifies the stripped modules'
identity, dependencies, symbol CRCs and type information. Install
`fuse.ko`, `virtiofs.ko` and optionally `cuse.ko` under
`/lib/modules/7.3.11-xetaplex.2/kernel/fs/fuse/` and `xetafs.ko` under
`/lib/modules/7.3.11-xetaplex.2/extra/` in the matching Linux guest.
Load FUSE before its peers. Run the test on the build machine to exercise
loading and unloading inside an isolated VM. It has no network or disk.
The test initramfs is disposable and is excluded from the build artifact.

The Actions artifact includes the cache as `inputs/`, the exact repository
sources in `xetaplex.tar.gz`, compiler package inventory, commit, checksums
and payload. Verify with `sha256sum -c SHA256SUMS` from the extracted
directory. To rebuild, unpack the repository archive and use its scripts
with the retained inputs and matching native build tools.

## Test the source without a guest

Run the patch checks, module checker fixtures and protocol vectors from
the repository root.

```sh
python3 components/xetafs-direct/scripts/test_source.py
python3 components/xetafs-sync/scripts/check-build.py self-test
python3 components/xetafs-sync/scripts/check-build.py vectors components/xetafs-direct/tests/observation-v1.txt
```
