# Source sets

`assemble.py` packs the source code of the guest disks into the archives that a
[release](../../tools/kernel_release/README.md) needs. There is one archive for
each of the sets `kernel`, `alpine`, `debian` and `kubernetes`. It also writes
the part of `sources.json` that describes the archive.

The command uses local files only. It runs the `verify` commands of the existing
collectors and packs only files that they or a reviewed record name. It does not
judge licenses or publish anything.

You need Linux with Python 3.12 or newer, Git and `zstd`. The `kernel` set also
needs `gpgv` and `xz`.

For a normal build, follow the [source collection guide](HOSTED.md).
The steps below describe the individual collectors and review process.

## Prepare the inputs

Use a clean checkout of the commit that the disks were built from. For a
public release, the commit must be in `main` of
`https://github.com/xetadyne/xetaplex`, as last fetched to this clone.
Verify public access separately.

For an unpublished development build, pass `--local-commit <full-commit-id>`
to both `stage` and `build` for each set. Use the ID recorded when you built
the disks. The checkout must be clean and at exactly that commit. These
archives contain the unpublished source. Keep them private. Before publishing,
run the commands without this option at the public commit and verify the
resulting digests.

Keep all inputs in one directory outside the checkout that only you can write.
For the Alpine review, also obtain netbase as described below.

| Path | Set | Content |
| --- | --- | --- |
| `linux/` | `kernel` | Cache of `kernel/build.py`, shared by both CPUs |
| `disks-amd64/`, `disks-arm64/` | `kernel` | Unpacked results of the [disk workflow](../../.github/workflows/images.yml) for the same commit |
| `programs/` | `kernel` | Cache of `images/program_sources.py` |
| `alpine/` | `alpine` | Cache of `images/alpine/sources.py` |
| `debian/amd64/`, `debian/arm64/` | `debian` | `images/debian/sources` from the output of `images/native.sh` on each CPU |
| `go/` | Alpine, Kubernetes | Go sources and module archives from `go_sources.py` |
| `reports/` | `kubernetes` | The four reports of the [K3s inventory](../../tools/k3s_inventory/README.md) with their original names |
| `kubernetes/` | `kubernetes` | Cache of `images/kubernetes/sources.py` |
| `layers/` | `kubernetes` | Cache of `images/kubernetes/layer_sources.py` |
| `buildroot/` | `kubernetes` | Files of `images/kubernetes/root_sources.py`, such as `buildroot/gcc/gcc-14.4.0.tar.xz` |
| `busybox/` | `kubernetes` | Cache of `images/kubernetes/busybox_sources.py` |
| `dashboard/` | `kubernetes` | Library archives and notices from `python3 -IB images/source_sets/dashboard.py fetch "$inputs/dashboard"` |
| `pause/` | `kubernetes` | Cache of `images/kubernetes/pause_sources.py` |
| `runtime/SET/` | Alpine, Kubernetes | Extra Alpine build inputs from `runtime.py` |
| `review/SET/` | Any | Your [review](#review-open-items) of a set |

From each disk result, the command reads `commit`, `packages.tsv`,
`SHA256SUMS`, `native/payload/kernel.config` and
`native/payload/kernel.release`. After a local build, `native.sh` leaves the
last two in its output directory. Create the others there as the workflow does.
The hosted build retains the Debian source inputs in `debian-sources.tar`.

All four inventory reports must have a reviewed digest before anything reads
them. `images/kubernetes/layers.json` has the digests of the `k3s` reports, and
`EXECUTABLES` in `assemble.py` those of the `executable` reports. Review a new
report before you change its digest.

These commands fill the caches from the network. `root_sources.py` needs the
fetched projects beside its own directory, which the link provides. It does not
run with `-I`:

```sh
python3 -IB kernel/build.py fetch "$inputs/linux"
python3 -IB images/source_sets/dashboard.py fetch "$inputs/dashboard"
python3 -IB images/source_sets/go_sources.py fetch "$inputs/go" > /dev/null
python3 -IB images/program_sources.py fetch "$inputs/programs" > /dev/null
python3 -IB images/alpine/sources.py fetch \
    "$inputs/alpine" images/alpine/sources.json
python3 -IB images/kubernetes/sources.py fetch \
    "$inputs/reports" "$inputs/kubernetes" > /dev/null
python3 -IB images/kubernetes/layer_sources.py fetch \
    "$inputs/layers" images/kubernetes/layers.json \
    "$inputs/reports/k3s-amd64.json" "$inputs/reports/k3s-arm64.json"
ln -s kubernetes/projects "$inputs/projects"
python3 -B images/kubernetes/root_sources.py fetch "$inputs" > /dev/null
python3 -IB images/kubernetes/busybox_sources.py fetch \
    "$inputs/reports" "$inputs/busybox" > /dev/null
python3 -IB images/kubernetes/pause_sources.py fetch "$inputs/reports" "$inputs/pause"
for set in alpine kubernetes; do
    python3 -IB images/source_sets/runtime.py fetch "$set" "$inputs/runtime/$set"
done
```

The hosted disk workflow includes `debian-sources.tar` in each result. Verify
its digest against `SHA256SUMS`, then unpack it into `debian/CPU/` under the
input directory as an ordinary user. Compare each [file inventory](../inventory/README.md)
against its component list before approving a release.

## Use the recorded reviews

The two `review.json` files describe the pinned versions in this checkout.
Read the answers and check the underlying inputs again before using them,
especially when updating a package or its build tools. A review can be
partial. Staging still lists all unanswered items.

For the Alpine set, the protocols and services tables come from Debian
netbase 6.4. Keep its source and copyright file even when building the
Alpine set without the Kubernetes set. The layer collector above obtains
the archive. For an Alpine-only run, download the same file from the
[Debian snapshot](https://snapshot.debian.org/file/b0eab45df5c3f31b1e454957f21beba3d3d93d61)
and place it at the path the copy step expects. Check its SHA-256 against
the Alpine review before extraction. The review pins both additions.

```sh
for set in alpine kubernetes; do
    mkdir -p "$inputs/review/$set"
    cp "images/source_sets/$set/review.json" "$inputs/review/$set/"
done
extra="$inputs/review/alpine/additions"
mkdir -p "$extra"
cp "$inputs/layers/debian/netbase_6.4/netbase_6.4.tar.xz" "$extra/"
tar -xOf "$extra/netbase_6.4.tar.xz" netbase/debian/copyright \
    > "$extra/netbase-copyright.txt"
```

## Check, then build

```sh
python3 -IB images/source_sets/assemble.py stage kernel "$inputs" "$out"
python3 -IB images/source_sets/assemble.py build kernel "$inputs" "$out"
```

`stage` accepts partial inputs. It never writes an archive. It replaces
`draft-SET.json`, which has these fields:

| Field | Meaning |
| --- | --- |
| `commit` | Commit of the checkout |
| `problems` | Missing, changed or unreviewed files, to fix before `build` |
| `open` | Items that the collectors do not cover, with the reason and details |
| `components` | Each component with its source path and disks |
| `files` | Every accepted file with its reviewed digest, or `null` if it has none |

`build` makes the same checks. It fails if there is any problem or open item.
Otherwise it writes `sources-SET.tar.zst` and then `sources-SET.json`. It never
replaces either file. The same commit, inputs and `zstd` version give the same
archive.

## Review open items

The collectors record what they cannot cover. The command turns that into open
items, which you must answer before `build` succeeds:

| Item | What to find out |
| --- | --- |
| `notices/...` | License texts for a source where none was found by name, or that has files the collector could not search |
| `build-downloads/...` | Sources that an Alpine recipe downloads while building |
| `static-code/...` | Code linked in from build dependencies |
| `vendor/...` | Modules in the upstream vendor tree or programs with no dependency list |
| `go-toolchain/...` | Source and license of the Go standard library in the listed programs |
| `module-without-sum/...` | Vendored or local source of a Go dependency |
| `unknown-programs/...` | Which source each listed program comes from. It has no package record or Go module list |
| `buildroot-inputs/...` | Host tools and resolved configuration of the tools inside K3s, and whether a rebuild matches |
| `busybox-inputs/...` | Compiler and build packages of the BusyBox image, and whether a rebuild matches |
| `other-files/...` | Scripts, charts and other files in the image layers |
| `build-inputs/...` | Other inputs needed to build K3s and its images |

Item names contain a version, commit or digest where possible, so most answers
stop matching when their subject changes. The `kernel` and `debian` sets
normally have no open items and then need no review.

For the tools inside K3s and the BusyBox image, the set includes locked sources.
The collector opens `unknown-programs` items for these binaries. The
review maps them to sources. For the separate BusyBox image it records a
matching BusyBox rebuild and compares the glibc files with Debian packages.
The K3s tools have a separate build comparison.

These items are not a full license review. The command cannot find gaps that no
collector records.

Put additional sources, license texts and instructions in
`review/SET/additions/`. Then write `review/SET/review.json`:

```json
{
  "schema": 1,
  "files": {
    "additions/go1.25.4.src.tar.gz": "SHA256",
    "additions/go-LICENSE.txt": "SHA256"
  },
  "components": [
    {
      "name": "go",
      "version": "1.25.4",
      "path": "additions/go1.25.4.src.tar.gz",
      "images": ["xetaplex-kubernetes-amd64.img.zst"]
    }
  ],
  "resolved": [
    {
      "items": ["go-toolchain/go1.25.4"],
      "note": "Complete source release. Build it with src/make.bash.",
      "paths": ["additions/go1.25.4.src.tar.gz", "additions/go-LICENSE.txt"]
    }
  ]
}
```

All fields are required, but the lists can be empty.

- `files` lists every file in `additions/` with its digest. The `problems` in
  the draft give the digest of an unlisted file. Add it only after you have
  reviewed the file.
- `components` adds components that no collector maps. Name only disks that
  need this set.
- `resolved` answers open items. Each answer needs a note and at least one path
  in the archive as evidence, in `additions/` or among the collected files.

Paths are those in the archive. They can contain letters, digits and
`!%+@_.~-`. The archive includes the record and additions, so write the notes
for the people who receive it. Do not add anything that you may not
redistribute.

## Archive contents

| Path | Content |
| --- | --- |
| `PROVENANCE.md`, `REBUILD.md` | Origin of the files and rebuild instructions |
| `LICENSES/` | Original license texts from archives and Debian packages, plus the terms in `records/terms.json` where present |
| `xetaplex.tar` | This repository at the source commit |
| `records/` | Locks, reports, the component list and your review |
| `additions/` | Your additional files |

`PROVENANCE.md` in the folder of each set describes the other directories. An
archive contains only regular files with the time of the source commit.

## Use the results in a release

Copy the four archives to the release input directory. When it has the records
of all eight disks, create `sources.json` there with `jq`:

```sh
jq -s 'map({name, sha256})' xetaplex-*.img.zst.json > images.json
jq -s --slurpfile images images.json '{schema: 1, images: $images[0],
    sets: map(.set), components: map(.components[])}' \
    "$out"/sources-{kernel,alpine,debian,kubernetes}.json > sources.json
```

Keep the sets in this order. `kernel_release assemble` then checks the result
against the archives and splits large ones.

## Test

```sh
python3 -IB images/source_sets/test_assemble.py
```

The tests need Git but no network. Compression tests are skipped if
`zstd` is missing.

## Go programs

Read the compiler version from each program. Check the distribution recipe for changes to linked code before resolving
the static-code item. Keep the matching Go source
release from the Go project's download index, including the standard library,
runtime and license. Review the names, lengths and SHA-256 values in
`toolchains.json` against that index when changing the inputs.

For Alpine, put both CPUs' authenticated packages under a single cache as in
`images/alpine/locks/`. Compare the build information with the checked-in
inventory using Go 1.27. The command treats the ELF files as data.

```sh
python3 -IB images/source_sets/go_sources.py inventory "$packages" > new.json
cmp images/source_sets/alpine-go.json new.json
```

The `modules` field identifies dependencies with Go checksums. The collector
verifies the corresponding source archives. Check `vendor` entries against
the upstream source archive of the package, including `vendor/modules.txt`.
A build in GOPATH mode may record no dependencies at all. Inspect its build
recipe and vendor directory too. Check for new programs and other languages
in the disk inventory before resolving the static-code review item.

## Alpine runtime inputs

The APK lists omit libraries compiled into programs. `runtime.py` uses
`alpine/runtime.json` for the native images and `kubernetes/runtime.json`
for the Alpine layers of the K3s air-gap collection, the local storage
helper's certificate bundle and the K3s C build inputs. The recipes for
utmps and skalibs come from the same aports commit as each BusyBox recipe. For
the container image, also retain the musl tree at the tini commit, the
Rust tree at the libpathrs commit and the distribution patches for each
Go version in the executable inventory.

To refresh these locks, inspect the new package metadata on both CPUs.
Use the repository and aports commit from the consuming package. For K3s
itself, match the builder distribution in the upstream build instructions
and inspect the aports branch at the build date. List unconfirmed keys in
`candidateInputs` to retain the sources and notices without claiming the
versions as shipped. Resolve actual linkage in the static code review.
Check the upstream release against the compiler metadata where available.
Collect each build dependency with `images/alpine/sources.py`'s `gather`
function at that commit. Store the returned record without `packages` and
`notices`, keyed by repository, dependency and commit, plus the measured
`files` dictionary. Check that every upstream SHA-512 matches the recipe.
A build dependency's snapshot is evidence of the available source. A
snapshot alone cannot identify all flags or establish byte reproducibility.

`runtime.py` uses Go’s distribution server for the shared archives and
alternate locations for two missing distfiles.
The same SHA-512 checks apply. `terms.json` pins supplementary standard
license texts and curl's notice from GitHub. Preserve original notices
in source, including those in code, data and scripts. The standard texts
do not replace or assign copyright.
