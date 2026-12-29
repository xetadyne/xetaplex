# Release evidence

`evidence.py` connects tested guest disks and their [source sets](source_sets/README.md)
to the input of the [release tool](../tools/kernel_release/README.md#evidence).
It uses local files only. It does not sign, publish or approve anything.

You need two native Linux builders, one for each CPU, and Python 3.12, Git, `jq`
and `zstd`. Use a clean checkout of the same commit for both builds, the source
sets and the release. The commit does not have to be public. Keep all outputs
outside the checkout. The command trusts your checkout, tools and builders. The
records show mistakes, such as mixed builds, but not deliberate changes.

## Build and test

Run the [normal build](README.md) on each builder. `images/native.sh` adds two
records to its output directory:

| File | Written | Content |
| --- | --- | --- |
| `build-record.json` | After a complete build | CPU, commit, and digests of the kernel payload and four disks |
| `test-record.json` | After all native tests passed | The same fields and the names of the checks |

The build checks that the checkout is clean and at the same commit at the start
and the end. The test compares the commit and all digests before and after it
runs. If the checkout differs or has changes, both commands still work but
print a notice and write no record. If a file changed after the build, the test
fails.

Each test run first removes the earlier `test-record.json`. Before you repeat
the tests, delete the `images/KIND-test` directories.

## Collect both builds

Follow [source collection](source_sets/HOSTED.md#local-run). On each
builder, use the cache and output directories of the tested build:

```sh
bash images/source_sets/collect.sh record "$cpu" "$cache" "$out"
```

Follow that guide to pack and transfer both archives with the tested disks.
Use the remaining steps to check and unpack the records, fetch the
sources and build all four sets. Keep the local copies of the complete
builds. The `disks-CPU` artifacts of a hosted run do not contain the disks.

## Prepare the release input

```sh
task kernel:evidence AMD64="$inputs/disks-amd64" ARM64="$inputs/disks-arm64" \
    SETS="$sets" OUT=/build/inputs
```

`AMD64` and `ARM64` can also be the original output directories. `OUT` must not
exist. The command requires:

- a clean checkout at the commit in both test records
- exactly the eight tested disks, whose records name the tested kernel
- exactly four source sets, whose archives match their indexes
- the same commit in every source archive
- the digests of both builds in the `kernel` source archive

It copies the disks, their records and the source archives, and writes
`build.json`, `sources.json` and `qualification.json`. The originals do not
change. `OUT` needs as much space as all copied files. If a step fails, the
command removes `OUT`. If it is killed, delete `OUT` before you retry.

Use the result as `INPUT` from the same checkout. This step needs Go 1.27 or
newer:

```sh
task kernel:release TAG=kernel-7.3.11-xetaplex.2 INPUT=/build/inputs \
    CREATED_AT=2026-12-28T12:00:00Z PREVIOUS=none OUT=/build/candidate
```

The release tool checks the disks, archives and component list in full. You can
delete `/build/inputs` afterwards, but keep the three evidence files with the
approval. Keep a candidate from an unpublished commit private. Only sign it with
the separate [development keys](../tools/kernel_release/README.md#keys) for local
testing.

## Hosted candidate

The [disk workflow](../.github/workflows/images.yml) can run all steps above on
GitHub's native runners. Its `candidate` option is off by default. It makes the
unsigned files for a release. In `withdrawals`, enter all withdrawn tags,
old and new, separated by spaces. Leave it empty if none have been withdrawn.
Publication checks earlier signed manifests for omissions.

Anyone with a GitHub account can download the artifacts of a public repository.
Finish all approvals and the license and source reviews of this exact commit
before you start. The workflow cannot check them. A source set with open items
stops the run before it saves any disk.

```sh
repo=xetadyne/xetaplex
gh workflow run images.yml --repo "$repo" --ref main -f candidate=true
gh run list --repo "$repo" --workflow images.yml --event workflow_dispatch
```

The run must use `main`. Start a new run after a failure, because a candidate
accepts only the first attempt. The [source guide](source_sets/HOSTED.md#candidate-run)
describes the order of the jobs. The result is one `candidate` artifact:

| Path | Content |
| --- | --- |
| `release/` | The eight disks, all source archives and `release.json`, ready to sign |
| `evidence/SHA256SUMS` | Digest of every file in `release/` |
| `evidence/build.json`, `sources.json`, `qualification.json` | The evidence described above |

Set `run` to the ID from the list and `dir` to a new directory. Download the
files and check that they belong to the commit that you approved:

```sh
gh run view "$run" --repo "$repo" --json headSha,headBranch,attempt,conclusion
gh run download "$run" --repo "$repo" --name candidate --dir "$dir"
jq -r .sourceCommit "$dir/evidence/build.json"
(cd "$dir/release" && shasum -a 256 -c ../evidence/SHA256SUMS)
```

`headSha` and `sourceCommit` must both be that commit. The log of the
`candidate` job shows the same digests. For the complete offline check, build
[both release tools](../tools/kernel_release/README.md) in a checkout of the
commit and compare their inventory. Without a signature, `verify` prints a
warning:

```sh
./kernel_release verify -dir "$dir/release" -kernel-disk ./kernel_disk \
    > inventory.txt
cmp inventory.txt "$dir/evidence/SHA256SUMS"
```

For private testing, [sign a copy](../tools/kernel_release/README.md#approve-and-sign)
with development keys. For distribution, [publish the approved candidate](../tools/publication/README.md)
by run ID and manifest digest. Another build produces different files.
The build workflow has no signing key and creates no tag or release. Keep
the files and evidence independently. The hosted artifact expires in 14 days.

## What the checks cover

`qualification.json` lists these checks for every disk:

| Check | Scope |
| --- | --- |
| `kernel-modules-qemu-tcg` | [`kernel/test.sh`](../kernel/test.sh) boots the same kernel once per CPU in a separate RAM-only guest, then loads and unloads the `fuse`, `cuse`, `virtiofs` and `xetafs` modules |
| `disk-record-verify` | `kernel_disk verify` compares the disk and its boot files with the disk record |
| `disk-direct-boot-qemu-tcg` | [`images/boot/test.sh`](boot/test.sh) starts the kernel and initramfs from the disk directly in QEMU, loads modules and runs the self-test. The utility disk runs its disk tools. The other disks mount their root and read `/etc/os-release` |

QEMU emulates the CPU without hardware virtualization and has no network
device. The checks do not cover firmware boot, networking, shared directories,
login, the container engine, K3s or any host application.

`guestAbi` is the interface version that the disks are built for, and matches
the value in `task kernel:release`. No check here uses that interface. Whoever
approves the release must decide which other tests it needs. Add their results
to `qualification.json` only after they passed for the same disk digests.

## Test

```sh
python3 -IB images/test_evidence.py
```

The tests use small files and need Git and Bash, but no network, QEMU or root
access. Tests that need `zstd` are skipped if it is missing.
