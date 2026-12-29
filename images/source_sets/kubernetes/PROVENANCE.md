# Origin of the Kubernetes sources

This set belongs to the Kubernetes disks. It covers the K3s program and the
container images that these disks include. The Alpine packages, kernel and
initramfs are covered by the `alpine` and `kernel` source sets.

| Path | Origin |
| --- | --- |
| `go/` | Go source archives for the compiler versions reported by the linked programs |
| `records/toolchains.json` | Sizes and SHA-256 values from the Go download index |
| `xetaplex.tar` | Complete tree of <https://github.com/xetadyne/xetaplex> at the commit in `records/commit` |
| `kubernetes/projects/` | Projects at exact commits from GitHub |
| `dashboard/`, `records/dashboard.json` | Libraries in the Traefik web interface, with their npm versions, checksums and supplemental notices |
| `kubernetes/modules/` | Go modules from `proxy.golang.org` |
| `kubernetes/buildroot/` | Buildroot and its package sources for the static tools inside the K3s program |
| `busybox/` | Source, patch and build instructions of the separate BusyBox image, and the Debian source of its C library |
| `pause/` | Linux pause source, recipe and license, Debian glibc, toolchain and header sources from the exact versions listed in `records/pause.json` |
| `layers/recipes/`, `layers/distfiles/` | Recipes and upstream files of Alpine packages in the images |
| `layers/debian/` | Source files of Debian packages in the images, from `snapshot.debian.org` |
| `records/k3s-CPU.json` | Files, programs and packages in each image layer |
| `records/executable-CPU.json` | The same for the K3s program and the tools inside it |
| `records/embedded.json` | Helm charts, plugin manifests, mapping and scripts matched by digest to their source archive members |
| `records/projects.json`, `records/layers.json` | Reviewed digests of projects and layer packages |
| `records/inputs.json` | Go modules, and dependencies without a recorded sum |
| `records/buildroot.json`, `records/busybox.json` | Digest of each file in the two directories, and its address unless it is below `busybox/debian/`, which comes from `snapshot.debian.org` |
| `runtime/` | Build dependencies from aports and upstream distfiles, identified in `records/runtime.json` |
| `LICENSES/` | Notices copied from source archives and standard texts identified in `records/terms.json` |
| `additions/` | Material that a person added, if present |

When this set was assembled, the four inventory records were checked against
reviewed digests. Projects, layer packages and the Buildroot, BusyBox
and pause files were checked against the digests in the records. Go modules
were checked
against the sums that the Go compiler stored in the shipped programs.

`records/components.json` maps each project, Go module, layer package and
source of the static tools to its place here and to the disks that use it.
Projects have their commit as version. The Distroless archive supplies a
reference recipe for the configuration files. Its revision is absent
from the component index because the layers do not establish it.
The Buildroot packages come from the
configuration of the tools. Some may only be needed to build others.

The `candidateInputs` in `records/runtime.json` identify aports recipes
retained to reconstruct the K3s build. The versions belong to the recipes.
The `k3s/` entries in the component index point to the recipes for libraries
that supplied code in the native relink. They give upstream source versions.
See [the relink comparison](REBUILD.md#static-libraries-in-k3s) for the
evidence and the limits on reconstructing the original build environment.

The Linux pause process was rebuilt separately. AMD64 matched exactly.
Only the GNU build ID differed on ARM64. Assembly checks the source and
layer pins for this comparison. It does not rerun the compiler. See
[the offline procedure](REBUILD.md#linux-pause).

For other static tools, the records alone do not show whether a rebuild
gives the same files. `records/review.json` answers these and other
questions that the records leave open, and explains the additions.
