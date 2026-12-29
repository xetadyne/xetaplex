# Relink the Go programs with C support

Three Go programs in K3s are built with C support: `runc`,
`containerd-shim-runc-v2` and the K3s server. `relink.py` builds them offline
from the collected sources. It links them with the rebuilt SQLite and
libseccomp libraries and the static libraries of the compiler environment. It checks the results without running them, writes a report and deletes
them. Nothing that it builds goes into a disk.

[The Go guide](GO.md) explains how to change and use these programs.

## Prepare a builder

Use a disposable native Ubuntu 24.04 runner. Set `cpu` to `amd64` or `arm64`.
From the root of the checked out project, supply a fresh work directory
containing the following verified inputs. The script moves these directories
into the builder, so work with copies.

| Directory | Copy from the Kubernetes source set |
| --- | --- |
| `cache` | `kubernetes/` |
| `reports` | `records/` |
| `runtime` | `runtime/` |

```sh
bash images/kubernetes/relink_root.sh "$cpu" "$work"
```

Before running this command, include the standard license texts in
`runtime/terms` as described in the source set’s `REBUILD.md`. The command
verifies that cache before it prepares the native builder.

This needs sudo. It downloads a pinned Alpine 3.24 build environment and
Go 1.26.11. It installs the compiler and development tools from Alpine's
signed main repository. The `relink` option in the K3s inventory workflow
runs this command on both architectures.

## Run the check

The build runs offline as an ordinary user in that environment.
`relink_libs.sh` builds SQLite and libseccomp from the retained sources.
It uses the Alpine header patch for libseccomp and uses Alpine’s SQLite
feature flags. To check a library change in a disposable checkout,
edit `images/kubernetes/relink_libs.sh` in place to apply your patch after
unpacking the library. The check
requires the original SQLite source ID. The script calls `relink.py`
with an empty output directory.

For each program, the command does this:

1. Prepare the sources with `rebuild_go.py`, which checks every archive again.
2. Compare the recorded build tags, C flags and linker flags with the reviewed
   values in the script. It stops at any difference.
3. Compile and link the program with at most three parallel jobs.
4. Check that the result is a static program for this CPU. `runc` must also be
   position-independent.
5. Compare its Go version, main package and module versions with the record.
6. Find the C libraries that supplied code in the linker's map. `runc` must have
   libseccomp and the server must have SQLite, both with the C library.
7. Check that the server has the source ID of SQLite 3.53.4 and no other.

The version strings come from the record. The commit in `runc` is `relinked`,
because Go did not record the original.

## Read the result

The command writes `relink-CPU.json` only if every check passes for all three
programs. It has every package version in the builder and these fields for each
program:

| Field | Meaning |
| --- | --- |
| `source`, `package` | Project directory with its commit, and main package |
| `goVersion`, `tags`, `buildMode` | Go build settings |
| `externalFlags` | Flags for the C linker, without the option for the map |
| `modules` | Number of linked modules. Their versions match the record |
| `libraries` | Each C archive that supplied code, with its origin and SHA-256 |
| `size`, `sha256` | The rebuilt file |
| `sqliteSourceId` | SQLite release in the server |

`libraries` is empty if Go linked a program without the C linker. That can
happen for `containerd-shim-runc-v2`, which then has no C library to replace.

SQLite and libseccomp records include the SHA-256 of the source archive
before patches. Keep the exact build script and patches with the report.
Other libraries have the package version from the builder. Compare those
versions with the recipes in `images/source_sets/kubernetes/runtime.json`.

## What the result shows

The result shows that the collected Go sources are complete enough to link
these programs again with the indicated static C libraries.

- It does not show that the files equal the shipped ones. Upstream uses another
  C compiler and linker, and Go stores local directories in the programs.
- The original builder did not record every package revision. The relink
  identifies its own inputs, including any newer compiler packages.
- It does not test the programs. A program that links can still fail.
- It does not cover the launcher or the programs without C support.

The builder's packages, Go and the inventory reports are trusted. The cached
sources are not used until they match their pins.
