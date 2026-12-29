# Collect the sources of a disk build

[`collect.sh`](collect.sh) prepares the inputs of the [source sets](README.md)
from one tested disk build per CPU, then checks all four sets. The manual
[disk workflow](../../.github/workflows/images.yml) and local builds use the
same script. Run it at the root of a clean checkout of the commit that the
disks were built from.

| Action | Network | Result |
| --- | --- | --- |
| `record CPU CACHE BUILD` | No | Adds the reports, Debian sources and digests to a tested build. Runs on its native builder |
| `unpack INPUTS` | No | Checks `disks-amd64/` and `disks-arm64/` in `INPUTS`, then creates `debian/` and `reports/` there |
| `fetch INPUTS` | Yes | Downloads the pinned sources. Repeat it after a network failure |
| `stage INPUTS OUT` | No | Writes `draft-SET.json` for each set. Fails if any draft has problems |
| `build INPUTS OUT` | No | Writes the four archives and their indexes to a new directory |

## Hosted run

Start the workflow on `main`. Each native job builds and tests its disks, then
saves a `disks-CPU` artifact with the records, reports and Debian sources. It
fails if the build or test record is missing or names another commit. The disks
themselves are not saved, except in a [candidate run](#candidate-run).

The `sources` job downloads both artifacts, fetches the other sources and runs
`stage` without a network. It is skipped on other branches, because the
source sets accept only commits in the public `main`.

The `source-reports` artifact has the four drafts, also if `stage` found
problems. It does not contain the collected sources. The log shows the number of
files, problems and open items of each set. Open items are normal until someone
has [reviewed](README.md#review-open-items) them, and do not fail the job.

### Candidate run

The `candidate` option also saves the source archives and the tested disks.
Read [what must happen before](../EVIDENCE.md#hosted-candidate) you use it. The
jobs save their artifacts in this order:

| Job | Waits for | Saves |
| --- | --- | --- |
| `guest`, one per CPU | Nothing | `disks-CPU`, as in a normal run |
| `candidate-sources` | Both `disks-CPU` artifacts | `source-reports`, then `source-sets` with the four archives and indexes |
| `guest`, same runners | `source-sets` | `images-CPU` with the four disks that it tested |
| `candidate` | All jobs above | `candidate` with the unsigned release files and evidence |

`candidate-sources` replaces the `sources` job. It runs the same checks, then
`build` without a network. An open item fails `build`, so no disk is saved
without complete sources. The guest runners keep their disks while they wait,
because a second build would not have been tested. [`hosted.sh`](../hosted.sh)
checks the run every 30 seconds and stops if another job failed.

`images-CPU` only passes the disks to the last job and expires after one day.
The other artifacts expire after 14 days.

### Rebuild a candidate kernel

Use [Rebuild from the kernel source set](../../.github/workflows/rebuild.yml)
on `main`. Enter the successful candidate run number from the URL and the
SHA-256 of `sources-kernel.tar.zst` from the independently checked candidate.
Use only a reviewed run. The job executes the build scripts from that archive.

Both native jobs install the build tools, then disconnect the network. They
build and test the guest programs, rebuild the kernel and modules, boot them
in QEMU and compare all kernel payload digests. A change to the file list,
configuration, release string or exported symbol table fails the job. A
difference in executable bytes produces a warning. Review the diff and the
tool versions. The kernel's latent entropy plugin can vary generated code
between builds. These checks produce no replacement release files.

For the equivalent local procedure see the [recipient instructions](kernel/REBUILD.md).

## Local run

Use a native Linux builder for each CPU, as for the [disk build](../README.md).
After `images/native.sh test`, add the source inputs on each builder:

```sh
bash images/source_sets/collect.sh record "$cpu" "$cache" "$out"
```

This needs noninteractive `sudo` to read the Debian sources that root wrote.
Pack the deliverables as the ordinary user on each builder. Leave the
root-owned build directories and uncompressed filesystems in place.

```sh
(cd "$out" && tar -cf "../disks-$cpu.tar" \
    commit packages.tsv SHA256SUMS build-record.json test-record.json \
    debian-sources.tar "k3s-$cpu.json" "executable-$cpu.json" \
    native/payload images/*.img.zst images/*.img.zst.json)
```

Transfer both archives to the source builder and verify their digests
against the originals. Extract them into a new input directory outside
the checkout that only you can write:

```sh
for cpu in amd64 arm64; do
    mkdir "$inputs/disks-$cpu"
    tar -xf "disks-$cpu.tar" -C "$inputs/disks-$cpu"
done
```

For source checks alone, the two hosted artifacts under these names also
work. They omit the disks required by `kernel:evidence`.

The next steps need Python 3.12 or newer, Git, `curl`, `gpgv`, `jq`, `xz` and
`zstd`, but no root access or GitHub login:

```sh
bash images/source_sets/collect.sh unpack "$inputs"
bash images/source_sets/collect.sh fetch "$inputs"
bash images/source_sets/collect.sh stage "$inputs" "$drafts"
```

`unpack` refuses to replace `debian/` or `reports/`. For another build, use a
new input directory. You can copy the other caches to it.

When no draft has open items, build the archives. `$sets` must not exist:

```sh
bash images/source_sets/collect.sh build "$inputs" "$sets"
```

By default, the commit must be in the last fetched `main` of the public
repository. For an unpublished commit, add `--local-commit` and the full commit
ID to both `stage` and `build`. Keep those archives private.

## Checked-in reviews

If `images/source_sets/SET/review.json` exists, `stage` and `build` copy it to
`review/SET/` in the input directory. They stop if a different review is
already there. Move or delete that file to use the one in the checkout.

The Alpine review also needs two files from Debian's netbase source. The script
takes the archive from the layer cache and extracts its copyright file:

| File in `review/alpine/additions/` | Origin |
| --- | --- |
| `netbase_6.4.tar.xz` | `layers/debian/netbase_6.4/netbase_6.4.tar.xz` |
| `netbase-copyright.txt` | `netbase/debian/copyright` in that archive |

`review.json` must list both with their digests. Put any other additions there
yourself. Without a checked-in review, the script leaves `review/` unchanged.

## What the checks cover

`unpack` compares each result with its own `SHA256SUMS` and test record. This
finds damaged or mixed results, but both come from the builder, so you must
trust it. The digests of the K3s reports and of all downloaded sources come
from the checkout. The Debian archive may contain only regular files and
directories, and is unpacked as an ordinary user. No downloaded program runs.
