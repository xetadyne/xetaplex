# K3s layer package sources

`layer_sources.py` collects the source of every Alpine and Debian package
recorded in the layers of the K3s air-gap images. It reads the reports of the
[K3s inventory tool](../../CONTRIBUTING.md#inspect-k3s-air-gap-contents) and
needs the reports of both CPUs.

- For Alpine, it collects the recipe folder at the recorded commit and the
  recipe's checked inputs, as the [Alpine collector](../alpine/SOURCES.md)
  does. The layers use Alpine 3.24 and packages from its `main` repository.
- For Debian, it collects the `.dsc` file of the exact source version and
  every file named in its `Checksums-Sha256`.

It needs Python 3.12 and curl. It connects only to
`gitlab.alpinelinux.org`, `distfiles.alpinelinux.org` and
`snapshot.debian.org`, without redirects or proxies. Image names, links and
source labels in a report are never used as download locations. It doesn't run
downloaded code or extract archives to disk.

## Collect and verify

Use the checked-in `layers.json` for the current reports. To update it,

propose a lock, review it, then use that lock for every later check. Keep the
cache outside the repository.

```sh
python3 -IB images/kubernetes/layer_sources.py resolve \
    "$cache" "$new_lock" k3s-amd64.json k3s-arm64.json
python3 -IB images/kubernetes/layer_sources.py fetch \
    "$cache" "$lock" k3s-amd64.json k3s-arm64.json
python3 -IB images/kubernetes/layer_sources.py verify \
    "$cache" "$lock" k3s-amd64.json k3s-arm64.json
```

The commands behave like those of the Alpine collector. `resolve` never
changes an existing lock and writes nothing if any source fails. Run it again
with the same cache to request only the missing files. `fetch` fills in
missing files. `verify` works offline. The last two require the same reports
and derive the whole record again.

Retain the cache and both reports with the images. See the Alpine guide for
[why a new download can differ](../alpine/SOURCES.md#collect-and-verify).

## Review the lock

| Field | Meaning |
| --- | --- |
| `reports` | Digest of each report, K3s release and upstream file digests |
| `layers` | Each layer by CPU and digest |
| `occurrences` | Every image and position that uses the layer |
| `packages` | Every package record in order, including repeats |
| `source_record` | The entry in `sources` for that package |
| `sources` | Alpine recipes by commit and Debian sources by version |
| `dsc`, `inputs` | Debian description and the files it names |
| `files` | Size and digests of each cached file |

Alpine entries and `notices` have the fields described in the
[Alpine guide](../alpine/SOURCES.md#review-the-lock). A layer with an empty
`packages` list has no package records, so nothing was collected for it.

The snapshot service locates each Debian file by its SHA-1. The collector
checks that value and then checks every other file against the size and
SHA-256 in the `.dsc` file. It does not check the signature in the `.dsc` file
or Debian's archive signature. Until you check one of them, trust in a `.dsc`
file rests on the HTTPS connection and your review of the proposed digests.

## Rebuild a package

For Alpine, follow the
[Alpine guide](../alpine/SOURCES.md#rebuild-a-package) on Alpine 3.24 and use
`distfiles/v3.24` as the source directory.

For Debian, use a disposable machine with the matching Debian release and CPU,
source entries for apt and the `dpkg-dev` package. Take the path of the
description from the `dsc` field:

```sh
dpkg-source -x "$cache/$dsc" package
cd package
sudo apt-get build-dep .
dpkg-buildpackage -us -uc -b
```

## What this does not cover

The lock covers only software that a package database in a layer records. Check
the rest separately before redistribution:

- K3s components and other programs copied into an image without a package
  record, including their Go modules and the Go standard library
- files that an image build changed after installing a package
- build-time downloads and statically linked code, as the
  [Alpine guide](../alpine/SOURCES.md#what-this-does-not-cover) explains
- the K3s program itself, and license terms and notices as a whole
