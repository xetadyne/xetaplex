# xetaplex

`{Local | Remote}` `{MicroVMs | Container VMs | Kubernetes VMs}`
for `{Humans | Agents}`

We’re building the first public beta for macOS, Windows and Linux.
Visit [xetaplex.dev](https://xetaplex.dev) for updates.

This is the public home of xetaplex. Use
[GitHub Issues](https://github.com/xetadyne/xetaplex/issues) to report bugs
or request features for any part of the app. The desktop app is proprietary,
and we publish selected open source components here. Please
[report security issues privately](SECURITY.md).

## Open source components

The [guest image builder](images/README.md) makes bootable Container,
Kubernetes, Debian and Utility disks for AMD64 and ARM64. You can build
and boot them with QEMU independently of the desktop app.

Before booting a downloaded image, follow the
[verification guide](tools/kernel_release/README.md#verify-a-release).
Both the Ed25519 and ML-DSA-65 signatures on `release.json` must verify.
The manifest lists the digests of the disks and corresponding source archives.
See [how we publish images](tools/publication/README.md) for the steps from
a candidate build to a signed release.

The xetafs family provides two ways to share directories with a Linux guest.

[**xetafs Synchronized**](components/xetafs-sync/README.md) presents a guest
replica of a host directory. Start with the
[protocol guide](components/xetafs-sync/PROTOCOL.md)
or [run the examples](components/xetafs-sync/examples/README.md) without a VM.

[**xetafs Direct**](components/xetafs-direct/README.md) shares host directories
through a matching pair of FUSE and virtiofs modules. A small guest
receiver reports directory changes from the host. Start with its
[module guide](components/xetafs-direct/MODULE.md) or
[observation protocol](components/xetafs-direct/PROTOCOL.md).
The [patch guide](components/xetafs-direct/patches/README.md) shows exactly
how the Direct modules differ from Linux.

The [architecture overview](ARCHITECTURE.md) shows how the parts connect and
which parts you must supply. The
[build guide](components/xetafs-sync/BUILDING.md)
covers both components on aarch64 and x86_64. The [kernel builder](kernel/build.py)
compiles Linux and the matched modules together from signed upstream source.

## Try the examples

With Rust and [Task](https://taskfile.dev/) installed, run these commands
from the repository root to build the example broker and Direct peer.
Skip the first step if you already have the locked crates cached.

```sh
task fetch
task build
```

Try the [broker](components/xetafs-sync/examples/README.md) or the
[Direct peer](components/xetafs-direct/README.md#receiver) without a VM.
The [build guide](components/xetafs-sync/BUILDING.md#task-shortcuts) also
covers Linux guest programs and kernel modules. All steps have equivalents
without Task.

See [Contributing](CONTRIBUTING.md) for the optional commit hook, code style
and local checks.

## Licenses

The kernel modules, the xetafs guest bridge and the build files are
GPL-2.0-only. The xetafs Direct receiver, examples, protocols and test vectors
are MIT. This overview is also [MIT](components/xetafs-sync/LICENSE-MIT).

The [license manifest](LICENSES.md) lists every path. The kernel modules include
work by other authors, who are credited in the
[xetafs provenance](components/xetafs-sync/module/PROVENANCE) and the
[xetafs Direct origin record](components/xetafs-direct/ORIGIN.md).
