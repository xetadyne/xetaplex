# Kubernetes source inputs

Run [the inventory](../../tools/k3s_inventory/README.md) for the pinned
K3s executables and air-gap archives on both CPUs. Use the four JSON
reports from that run together, with their original filenames. Keep a
private, writable cache separate from the directory containing the reports.
Use Python 3.12 or newer.

```sh
python3 -I images/kubernetes/sources.py fetch "$reports" "$cache" > inputs.json
python3 -I images/kubernetes/sources.py verify "$reports" "$cache" > offline.json
cmp inputs.json offline.json
```

The collector checks GitHub project archives against `projects.json`.
It also checks Go module archives against the linked programs' recorded
module sums, using the replacement module when applicable. The fetch step
uses GitHub's archive service and the Go module proxy. It never interprets
registry labels as download locations. Verification uses only local files.

See [the Go guide](GO.md) to prepare editable projects and [the relink
check](RELINK.md) to build the programs with C dependencies.

## Embedded charts and scripts

The Kubernetes source set includes the original Traefik Helm chart tree,
the K3s chart patches and the packaged charts. The source assembler checks
both packaged charts against the bytes in each CPU's inner executable.
It also compares the configuration check, netfilter helpers and the
Klipper and Traefik entry scripts, and the Helm plugin manifests and
mapping file to their source trees.
See `records/embedded.json` for the exact archive members and hashes.
The mapping covers only the listed files.

## What still needs review

This is an input inventory. Keep the original reports alongside it.
Resolve entries without sums against the project's vendor tree or local
replacement and check build flags and generated files. For example, use
the K3s download and build scripts to determine how the networking plugins
were combined, and the klipper-helm build recipe for its Helm version,
plugins and dependency overrides.

Before distributing a disk, account for the separate embedded root tools,
the packages in every layer, standalone ELF binaries, scripts, charts,
notices and the remaining inputs needed for a disconnected rebuild.
A successful fetch or verification does not establish that coverage.

## Embedded root utilities

After fetching the projects, run these against the same cache.

```sh
python3 -B images/kubernetes/root_sources.py fetch "$cache" > buildroot-files.json
python3 -B images/kubernetes/root_sources.py verify "$cache" | cmp buildroot-files.json -
```

On an isolated Ubuntu 24.04 AMD64 builder with Python 3.12 or newer, GNU
patch, make and a C compiler, check the package selection for each CPU:

```sh
for cpu in amd64 arm64; do
    python3 -IB images/kubernetes/root_config.py "$cpu" "$cache" "$out"
done
```

Use the populated cache described above. To fetch just the two locked trees
into an empty cache, add `--fetch`. The command applies the package overrides
and patches, builds the configuration helper and runs `olddefconfig` and
`show-info`. Compare `buildroot-CPU.json` and `buildroot-CPU.config` with
the inventory job and the retained sources. The host compiler and installed tools
can affect tool selection. These commands do not build the utilities or retrieve any
packages listed by make.

The K3s executable carries a separate tool archive. Its static programs
include BusyBox, iproute2 and packet filtering utilities. For both CPU
builds retain the pinned k3s-root tree with its CPU settings, BusyBox
configuration, package overrides, scripts and patches. Its `scripts/download`
selects Buildroot 2025.02.18. The lock includes that tree and the target
package inputs selected from `buildroot/config`, including musl and GCC
runtime sources. The Buildroot configuration selects the 6.6 series of
userspace headers. After `olddefconfig`, Buildroot 2025.02.18 selects
Linux 6.6.156 for these headers and GCC 14.4.0. These headers are used
only to build the utilities. The VM boots its own 7.3 kernel.
The collector verifies each file by length and SHA-256.

On an update check the package hash files after applying the k3s-root
overrides. In particular use the replacement conntrack-tools recipe and
the libnftnl and nftables digests in the k3s-root version patch. The two
patched distfiles come from Netfilter. Place the package directories
under Buildroot's download directory, using the original filenames.
Consult the pinned scripts for configuration order and installation.

This step covers the root utility inputs, separate from BusyBox in an
air-gap image. The lock includes all 73 distinct package downloads selected
on the Ubuntu 24.04 inventory runner for both architectures. For each
release, check the filenames from the two reports against the lock and
the SHA-256 or SHA-512 values in the patched Buildroot hash files.
Mark additional downloads used only by the builder with `builderOnly`.
The lock also includes GCC, which supplies target runtime code. Host
prerequisites installed outside Buildroot are separate. This does not
prove that rebuilt utilities match the executable. Check the resolved
configuration, linked libraries and resulting files before distribution.

### Compare the embedded utility files

Choose `rebuild` in the manual inventory workflow or repeat this step on a
disposable Ubuntu 24.04 AMD64 builder. Use the same host tools as the
workflow, a clean cache from the source collector and the reviewed K3s
executable inventory for that CPU. The configuration helper builds a cross
toolchain for the selected target. Allow space for temporary compiler
objects. Keep the working directories private to the builder.

```sh
bash images/kubernetes/compare_tools.sh "$cpu" "$cache" "$out" \
    "$reports/executable-$cpu.json"
```

Run as an ordinary user. The wrapper uses sudo to mount a writable copy of
`/usr/include` inside a private mount namespace. This lets the upstream
header installation supply the host compiler without changing the system
headers. Compilation runs as the caller with the network disconnected.

The command applies the same patches and configuration as above. It
adjusts the destination of the header copy to address the mounted
directory directly. This copies the same files without also asking rsync
to change the timestamps of the parent `/usr` directory. It checks
the selected source downloads against the lock and runs Buildroot through
`target-finalize`. It compares the programs and scripts listed in
`root_compare.py` before discarding the build tree. It does not run any of
those programs. Inspect `compare-CPU.json` for byte differences. A completed
job records the comparison even when some files differ. Do not replace an
upstream file with a rebuilt one or infer a cause from sizes or digests.

## BusyBox for local storage

This is a separate image in the air-gap archive. Run the following after
creating the inventory reports. Use a dedicated cache.

```sh
python3 -IB images/kubernetes/busybox_sources.py fetch "$reports" "$cache/busybox" > busybox.json
python3 -IB images/kubernetes/busybox_sources.py verify "$reports" "$cache/busybox" | cmp busybox.json -
```

Read `index.json` directly from the pinned air-gap archive. Follow the
BusyBox entry's digest to `blobs/sha256/HEX` in the same archive. For each
CPU the glibc variant's manifest descriptor carries the source revision
in `annotations["org.opencontainers.image.revision"]`. Do not query a registry.

The corresponding Git tree has the same layer digest under
`latest/glibc/ARCH/blobs/sha256` (`amd64` or `arm64v8`). The collector
fetches sources from GitHub, BusyBox and Debian. Keep the build instructions
as plain text. Do not execute them or resolve the base image references.

The two builders differ in the architecture of the build environment.
The common patch, build script and license are identical. Keep
`no-cbq.patch` under `.patches/` and each CPU's `.builder` file as
`latest/glibc/Dockerfile.builder` in its own tree. The builder defines
the configuration edits, native compilation and the installation steps
for the BusyBox 1.38.0 source archive. The Buildroot 2026.08 archive
provides the referenced skeleton files and device table.

For each CPU, compare the loader, libraries and `getconf` in the inventory
with the contents of Debian's `libc6` and `libc-bin`. All ten files on each
CPU match Debian 13 version `2.41-12+deb13u4`. The collector retains the
corresponding glibc source description and every input it specifies.
The builder also copies `/etc/nsswitch.conf` and UTC zone data from its
Debian environment. These data files are outside the glibc comparison.
Review this mapping on any change to a layer, even for a rebuild of the
same tag. The pinned sources do not by themselves prove a rebuild.

## Check the pause binary

On an isolated Ubuntu 24.04 AMD64 builder with Python 3.12, curl and dpkg, run
the following for each CPU after verifying the inventory. The command
builds both architectures from the same Linux source, one per invocation.
The compiler uses the builder's libgmp10, libisl23, libmpc3, libmpfr6,
libzstd1 and zlib1g. The lock covers target inputs and tools, not these
host libraries.

```sh
python3 -IB images/kubernetes/rebuild_pause.py "$cpu" "$reports/k3s-$cpu.json"
```

The compiler flags and source come from the [Kubernetes pause
recipe](https://github.com/kubernetes/kubernetes/tree/e6bea155c582846cfc43bf77ebc342b4cb83c637/build/pause).
The binary reports `v3.10.2-`, with no revision suffix. A matching version
does not prove a matching build. The check compares the whole stripped file
with the SHA-256 from the layer. It never runs the program.

The AMD64 rebuild is byte-identical. The ARM64 cross build differs only in
the 20 bytes of the GNU build ID at file offset 416. Both whole-file digests
and both note values are pinned in `rebuild_pause.py`. Hashing the rebuilt
bytes with just the original ID in memory must reproduce the layer digest.
The reason the linker generated a different ID is unknown. This comparison
neither rewrites a file nor replaces the binary in the image. Any new
difference or layer digest needs review.

The build unpacks the packages in `pause-tools.json` into a temporary
directory. These are the Bullseye AMD64 packages in the Debian snapshot at
`20260210T000000Z`. To update the pins, verify the signed
`dists/bullseye/InRelease` against the Debian archive keyring and verify its
SHA-256 for `main/binary-amd64/Packages.xz`. Repeat for
`debian-security/dists/bullseye-security` at the same time. The security
index supplies the newer libc6-dev and linux-libc-dev on AMD64. The ARM64
cross packages come from the base suite. Use the package versions,
source names, paths, lengths and SHA-256 hashes from that index. The
snapshot object identifiers locate the bytes only. For the corresponding
source packages, verify `main/source/Sources.xz` from both signed releases
and compare the SHA-256 entries for each Debian file in `pause.json`.
Keep the matching
libc and compiler runtime sources with the program's source. Collect the
pinned recipe, code and Debian source packages, then verify them locally:

```sh
python3 -IB images/kubernetes/pause_sources.py fetch "$reports" "$cache"
python3 -IB images/kubernetes/pause_sources.py verify "$reports" "$cache"
```

See the [offline rebuild instructions](../source_sets/kubernetes/REBUILD.md#linux-pause)
for the compiler package names and the `--offline` comparison.

### Compare the separate BusyBox image

Choose `busybox` in the manual inventory workflow. For each CPU the job
prepares a native Debian 13 build root from the signed archive snapshot
of November 1, 2026. The historical snapshot supplies the glibc version
in the layer. The job rebuilds BusyBox with networking disabled, compares
the ELF files and retains the configuration and report. See
[the rebuild instructions](BUSYBOX.md) to run this comparison locally.
