# Guest image releases

`kernel_release` assembles the files of one guest image release, signs its
manifest and verifies an existing release. A release has eight bootable images,
their source archives and one manifest. The tool uses local files only. It does
not build images, create private keys or use the network.

You need Go 1.27 or newer. Assembly and verification also need `zstd` on PATH
and the [`kernel_disk`](../kernel_disk/README.md) program. Build both tools
from the repository root:

```sh
go build -o kernel_disk tools/kernel_disk/main.go tools/kernel_disk/gpt.go \
  tools/kernel_disk/inputs.go tools/kernel_disk/record.go
go build -o kernel_release tools/kernel_release/main.go \
  tools/kernel_release/manifest.go tools/kernel_release/evidence.go \
  tools/kernel_release/files.go tools/kernel_release/signature.go
```

The tests use synthetic images and sign with fixed test seeds. Tests that need
`zstd` are skipped if it is missing.

```sh
go vet ./tools/kernel_release/*.go
go test ./tools/kernel_release/*.go
```

## Assemble a release

```sh
./kernel_release assemble -tag kernel-7.3.11-xetaplex.2 \
  -source-commit 0123456789abcdef0123456789abcdef01234567 \
  -created-at 2026-12-28T12:00:00Z -guest-abi 1 \
  -previous previous/release.json -withdraw kernel-7.3.10-xetaplex.2 \
  -kernel-disk ./kernel_disk -in inputs -out release > inventory.txt
```

| Flag | Value |
| --- | --- |
| `-tag` | Release tag, which determines the kernel version and revision |
| `-source-commit` | Full ID of the commit that the images were built from |
| `-created-at` | Release time in UTC with whole seconds |
| `-guest-abi` | Version of the interface between host and guest |
| `-previous` | `release.json` of the previous release, or `none` for the first one |
| `-withdraw` | Older release that must no longer be used, can be repeated |
| `-kernel-disk` | `kernel_disk` program |
| `-in` | Input directory, described below |
| `-out` | Release directory to create, must not exist |

Every release repeats all earlier withdrawals. The command copies them from
the previous manifest, so verify that release first. A release can withdraw
only tags with a lower kernel version, or with the same version and a lower
revision.

The input directory contains these files. Other files are ignored.

| File | Origin |
| --- | --- |
| `xetaplex-KIND-CPU.img.zst` and its `.json` record | `kernel_disk build`, for all four kinds on `amd64` and `arm64` |
| `sources-ID.tar.zst` | Complete archives for `kernel`, `alpine`, `debian` and `kubernetes` |
| `build.json`, `sources.json`, `qualification.json` | Evidence, described below |

The command checks the records and evidence before it copies anything. It
splits source archives larger than 2000 MiB, writes `release.json` and then
verifies the result like `verify` does. If a step fails, it removes the new
directory. If you interrupt it, delete the directory before you retry.

The images need up to 2 GiB each, and the command copies all inputs.

## Evidence

The three evidence files come from the steps before assembly. They are inputs
from people and systems that you trust. The tool checks that they agree with
the files and with each other. It cannot check that a statement is true.

Each `images` list must have the `name` and compressed `sha256` of all eight
images. A rebuilt image therefore needs new evidence. All fields are required
and unknown fields are errors. The examples below show one entry per list.

### Build identity

`build.json` names the commit of the build. `clean` states that the source
tree had no uncommitted changes and must be `true`.

```json
{
  "schema": 1,
  "sourceCommit": "0123456789abcdef0123456789abcdef01234567",
  "clean": true,
  "images": [
    {"name": "xetaplex-utility-amd64.img.zst", "sha256": "DIGEST"}
  ]
}
```

### Source mapping

`sources.json` maps shipped components to the source archives.

```json
{
  "schema": 1,
  "images": [
    {"name": "xetaplex-utility-amd64.img.zst", "sha256": "DIGEST"}
  ],
  "sets": [
    {
      "id": "kernel",
      "sha256": "DIGEST",
      "licenses": "LICENSES",
      "provenance": "PROVENANCE.md",
      "rebuild": "REBUILD.md"
    }
  ],
  "components": [
    {
      "name": "linux",
      "version": "7.3.11",
      "set": "kernel",
      "path": "linux/linux-7.3.11.tar.xz",
      "images": ["xetaplex-utility-amd64.img.zst"]
    }
  ]
}
```

`sets` has the order `kernel`, `alpine`, `debian`, `kubernetes`. The digest is
that of the complete archive. List a shared component once with all images
that contain it. Every image needs at least one component in each of its
source sets.

Each kind requires these source sets, which `kernel_disk` writes to the image
record. Debian images need `alpine` because they boot with the shared Alpine
initramfs.

| Kind | Required source sets |
| --- | --- |
| `utility`, `container` | `kernel`, `alpine` |
| `kubernetes` | `kernel`, `alpine`, `kubernetes` |
| `debian` | `kernel`, `alpine`, `debian` |

If an image contains components from another set, add that set to `sourceSets`
in its record before assembly. Keep the order of `sets`. Direct use of
`kernel_disk verify` rejects the changed record, but `assemble` accepts it.

A path names a regular file in the archive or a directory that contains one.
The command reads each archive and requires every path to exist. It does not
find components that are missing from the list. Only zero padding can follow
the end of the tar archive.

### Qualification

`qualification.json` holds the test results for the images and the guest ABI
that the host used.

```json
{
  "schema": 1,
  "guestAbi": 1,
  "images": [
    {
      "name": "xetaplex-utility-amd64.img.zst",
      "sha256": "DIGEST",
      "checks": [
        {"name": "boot", "result": "passed"}
      ]
    }
  ]
}
```

Every image needs at least one check, and every result must be `passed`. The
tool does not know which checks a release needs. Whoever approves the release
must review the list.

## Approve and sign

`assemble` and `verify` print the digest and name of each release file on
stdout. To compare a directory with an approved inventory, use `sha256sum` or:

```sh
cd release && shasum -a 256 -c ../inventory.txt
```

Keep the evidence files with the approval, because they are not published.

Every release has an Ed25519 and an ML-DSA-65 signature, and both must be
valid. Sign on the system that holds the private keys. It needs only the
`kernel_release` program, `release.json` and the public key file:

```sh
./kernel_release sign -dir release -public-key trusted.pub \
  -sha256 APPROVED_DIGEST < private-seeds
```

Take the digest of `release.json` from the approved inventory. The command
checks the digest and the manifest, reads both private seeds from stdin and
requires them to match both public keys. It then creates `release.json.sig` in
the same directory. It never replaces a signature. If a write fails, delete the
incomplete file before you retry. Copy the signature to the release directory
if you signed elsewhere, and [verify the release](#verify-a-release).

### Keys

Use one pair of keys for production and an unrelated pair for local
development. Each private key is a seed of 32 bytes from a cryptographically
secure random generator. Use a separate seed for each algorithm. The tool does
not create or store seeds. It reads them only from stdin, so they never appear
in the process list. Protect the file or secret store that supplies them.

Create the public key file from the same input. The file must not exist:

```sh
./kernel_release public -out trusted.pub < private-seeds
```

### Key and signature format

Private seeds, public key files and `release.json.sig` share one format of
exactly two ASCII lines:

```text
ed25519:BASE64
ml-dsa-65:BASE64
```

| Content | Ed25519 | ML-DSA-65 |
| --- | --- | --- |
| Private seed | 32 bytes | 32 bytes |
| Public key | 32 bytes | 1952 bytes |
| Signature | 64 bytes | 3309 bytes |

The values are standard Base64 with padding and zero unused bits. Each line
ends with one LF. Spaces, CR, comments, other records and any other order are
invalid. Both algorithms sign the exact bytes of `release.json` without hashing
them first. This is pure Ed25519, and pure ML-DSA-65 with an empty context.

## Verify a release

To check just the manifest before fetching selected sources or images, put
`release.json` and `release.json.sig` together in a directory. Obtain the
production public keys from an independently trusted checkout. Copy
[guest-production.pub](../../keys/guest-production.pub) to `trusted.pub`.
Never use a key supplied with the download.
This command returns the authenticated manifest. Check each downloaded
file against its size and digest there.

```sh
./kernel_release verify-manifest -dir release -public-key trusted.pub
```

```sh
./kernel_release verify -dir release -kernel-disk ./kernel_disk \
  -public-key trusted.pub > signed-inventory.txt
```

The full check verifies both signatures before parsing the manifest. It requires
exactly the listed files, checks all digests, reads the source archives to the
end and runs `kernel_disk verify` on each image.

Without `-public-key`, the command makes the other checks and prints a
warning. That finds damage but does not show who made the release. An empty
`-public-key` value is an error.

To unpack a split source archive, join its parts in order and compare the
result with the `sha256` of the source set in `release.json`:

```sh
cat sources-kubernetes.tar.zst.part* > sources-kubernetes.tar.zst
shasum -a 256 sources-kubernetes.tar.zst
```

## Manifest

[`release.schema.json`](release.schema.json) defines the fields of
`release.json`. [`testdata/release.json`](testdata/release.json) is a valid
example with made-up digests. The manifest is UTF-8 JSON in the exact field
order of the example, with two-space indentation, LF line endings and a final
newline. Any other form is invalid, including duplicate or unknown fields.

The manifest is limited to 1 MiB. These rules go beyond the JSON schema:

- `kernelVersion`, `revision` and each `kernelRelease` match `tag`.
- `images` has the order `utility`, `container`, `kubernetes`, `debian`, each
  with `amd64` before `arm64`. File names follow from the kind and CPU.
- `sources` has the order `kernel`, `alpine`, `debian`, `kubernetes`.
- The kind determines the distribution and root partition. Only `container` and
  `kubernetes` have a `runtimeVersion`. Only `utility` has no `rootPartition`.
- `sourceSets` contains at least the
  [required sets of the kind](#source-mapping) in the order of `sources`.
- All images for one CPU have the same kernel.
- Boot files have the positions in the
  [disk format](../kernel_disk/README.md#disk-format).
- A source archive in one file has no name suffix. Otherwise its parts end in
  `.part001`, `.part002` and so on. The part sizes add up to the archive size.
- Equal digests have equal sizes.
- `withdrawnTags` is in ascending byte order and has no duplicates. Every entry
  is numerically older than `tag`. The list is empty but present if nothing is
  withdrawn.

The JSON schema also sets the size limits. An uncompressed disk has at most
64 GiB, a kernel 256 MiB and a compressed initramfs 1 GiB. Each published file
is smaller than 2 GiB.

`guestAbi` can be any positive 32-bit signed integer. A reader that does not
support its value must still honor `withdrawnTags`, but must not boot the
images.

[`testdata/invalid.json`](testdata/invalid.json) lists invalid changes for
testing other verifiers. For each entry, replace the first occurrence of
`find` in the valid example with `replace`.

## Task commands

From the clean checkout used for both architecture builds, keep the input
and output directories outside the checkout. Use a new output directory.
For the first release only set `PREVIOUS=none`. For subsequent releases
use the verified previous manifest and pass any additional withdrawn tags
as a space-separated list in `WITHDRAW`.

```sh
task kernel:release TAG=kernel-7.3.11-xetaplex.2 INPUT=/build/inputs \
  CREATED_AT=2026-12-28T12:00:00Z PREVIOUS=none OUT=/build/candidate
```

After [signing the exact manifest](#approve-and-sign) separately, check the
entire directory with a trusted public key file obtained independently of the
release.

```sh
task kernel:verify INPUT=/build/candidate PUBLIC_KEY=/keys/guest.pub
```
