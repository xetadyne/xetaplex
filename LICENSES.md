# License manifest

This manifest lists the license of each part of the source tree. The notices in
the files and the linked license texts are authoritative. This page is a guide
to them and is not legal advice.

Copyright (c) 2026 xetadyne, LLC for xetadyne's contributions only. Other
copyright holders keep their rights in their work.

## License texts

| License | Text |
| --- | --- |
| GPL-2.0-only | [xetafs COPYING](components/xetafs-sync/COPYING), [xetafs-direct COPYING](components/xetafs-direct/COPYING) |
| MIT | [xetafs LICENSE-MIT](components/xetafs-sync/LICENSE-MIT), [xetafs-direct LICENSE-MIT](components/xetafs-direct/LICENSE-MIT) |

## Repository overview

| Path | License |
| --- | --- |
| [README.md](README.md), [ARCHITECTURE.md](ARCHITECTURE.md), `LICENSES.md`, `.gitignore` | MIT |
| [CONTRIBUTING.md](CONTRIBUTING.md), [AGENTS.md](AGENTS.md), `CLAUDE.md` (link to `AGENTS.md`) | MIT |
| `.editorconfig`, `.gitattributes` | MIT |
| [Taskfile.yml](Taskfile.yml), [tools/](tools/) (hook, installer, Go tools and tests), [workflows](.github/workflows/) | MIT |
| [Kernel scripts and configuration](kernel/) | GPL-2.0-only |
| [Image scripts, locks and instructions](images/) | GPL-2.0-only |

## xetafs Synchronized

Paths are relative to `components/xetafs-sync/`.

| Path | License | Origin |
| --- | --- | --- |
| [`module/xetafs.c`](components/xetafs-sync/module/xetafs.c) | GPL-2.0-only | Ubuntu shiftfs, modified by xetadyne |
| [`module/Makefile`](components/xetafs-sync/module/Makefile), [`module/PROVENANCE`](components/xetafs-sync/module/PROVENANCE) | GPL-2.0-only | xetadyne |
| [`bins/xetafsd/`](components/xetafs-sync/bins/xetafsd/BUILD.md) | GPL-2.0-only | xetadyne |
| [`README.md`](components/xetafs-sync/README.md), [`BUILDING.md`](components/xetafs-sync/BUILDING.md) | GPL-2.0-only | xetadyne |
| `scripts/` | GPL-2.0-only | xetadyne |
| [`PROTOCOL.md`](components/xetafs-sync/PROTOCOL.md), [`protocols/`](components/xetafs-sync/protocols/arbitration.md) | MIT | xetadyne |
| [`examples/`](components/xetafs-sync/examples/README.md) | MIT | xetadyne |
| [`tests/guest-link-v1.jsonl`](components/xetafs-sync/tests/guest-link-v1.jsonl) | MIT | xetadyne |

The [provenance record](components/xetafs-sync/module/PROVENANCE) names the
original shiftfs authors, the exact base source and the modification dates.

## xetafs Direct

Paths are relative to `components/xetafs-direct/`.

| Path | License | Origin |
| --- | --- | --- |
| [`upstream/fs/fuse/`](components/xetafs-direct/upstream/fs/fuse/), 31 unmodified files | As marked in each file | Linux 7.3.11 `fs/fuse/` |
| [`patches/`](components/xetafs-direct/patches/README.md), including the series and maintenance guide | GPL-2.0-only | Linux context and xetadyne changes to eight files, plus three new files by xetadyne |
| [`MODULE.md`](components/xetafs-direct/MODULE.md), [`ORIGIN.md`](components/xetafs-direct/ORIGIN.md), `upstream.sha256`, `module.sha256`, `scripts/` | GPL-2.0-only | xetadyne |
| [`README.md`](components/xetafs-direct/README.md), [`PROTOCOL.md`](components/xetafs-direct/PROTOCOL.md) | MIT | xetadyne |
| `receiver/` | MIT | xetadyne |
| [`tests/observation-v1.txt`](components/xetafs-direct/tests/observation-v1.txt) | MIT | xetadyne |

The upstream files carry the SPDX identifier `GPL-2.0` or `GPL-2.0-only`, as
Linux 7.3.11 wrote it. xetadyne did not change any identifier or remove any
notice. The [origin record](components/xetafs-direct/ORIGIN.md) lists the
changes and links both file manifests.

The upstream files name these copyright holders:

- Miklos Szeredi
- Canonical Ltd.
- CTERA Networks
- DataDirect Networks
- Oracle
- Red Hat, Inc.
- SUSE Linux Products GmbH
- Tejun Heo

Each file states which of them apply and for which years. Some upstream files
have no copyright line. The Linux source history records their authors.

## Material that is not included

The tree refers to these materials but does not contain them. Each one keeps its
own license.

| Material | Where it is identified |
| --- | --- |
| Linux kernel, headers and BTF table | [Origin record](components/xetafs-direct/ORIGIN.md), [build guide](components/xetafs-sync/BUILDING.md) |
| Rust toolchain and standard library | [Build guide](components/xetafs-sync/BUILDING.md) |
| K3s executables, air-gap archives and image list | [Verified input hashes](tools/k3s_inventory/main.go) |
| Rust crates | The three lock files below |

| Program | Lock file | Direct dependencies |
| --- | --- | --- |
| `xetafsd` | [Cargo.lock](components/xetafs-sync/bins/xetafsd/Cargo.lock) | libc, serde, serde_json |
| Example broker | [Cargo.lock](components/xetafs-sync/examples/Cargo.lock) | serde, serde_json |
| `xetafs-direct-receiver`, `direct-peer` | [Cargo.lock](components/xetafs-direct/receiver/Cargo.lock) | libc |

The lock files also list indirect dependencies. A built program contains code
from its crates and from the Rust standard library. Their license files come
with those packages, not with this tree.

An input record contains names, sizes and digests of external files. It does not
change the license of the files that it describes.
