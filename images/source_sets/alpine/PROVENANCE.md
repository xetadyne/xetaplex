# Origin of the Alpine sources

This set belongs to every guest disk. It covers the Alpine packages in the
initramfs and in the Alpine root filesystems.

| Path | Origin |
| --- | --- |
| `go/` | Go source archives for the compiler versions reported by the linked programs |
| `records/toolchains.json` | Sizes and SHA-256 values from the Go download index |
| `modules/` | Source archives verified against the linked Go module sums |
| `records/alpine-go.json` | Go versions, package digests and dependencies read from Alpine programs |
| `xetaplex.tar` | Complete tree of <https://github.com/xetadyne/xetaplex> at the commit in `records/commit` |
| `alpine/recipes/` | Package recipes at exact commits from `gitlab.alpinelinux.org` |
| `alpine/distfiles/` | Upstream files that the recipes name, from `distfiles.alpinelinux.org` |
| `records/amd64.json`, `records/arm64.json` | Exact packages for each CPU |
| `records/sources.json` | Recipe, files, digests and notices for each package |
| `runtime/` | Build dependencies from aports and upstream distfiles, identified in `records/runtime.json` |
| `LICENSES/` | Notices copied from source archives and standard texts identified in `records/terms.json` |
| `additions/` | Material that a person added, if present |

`records/components.json` maps each package to its recipe here and to the disks
that contain it. In `records/sources.json`, the `inputs` of that recipe name
its upstream files. All files were checked against the digests in that record
when this set was assembled.

`records/review.json` explains the additions, and answers questions that the
records leave open, such as code that a recipe downloads while building.
