# Alpine package sources

`sources.py` collects the source behind every package in both
[package locks](locks/). For each origin and commit it keeps

- the complete Alpine recipe folder at that commit, with its `APKBUILD`,
  patches, configuration and install scripts
- every other file listed in the recipe's `sha512sums`

It needs Python 3.12 and curl, and runs on Linux or macOS. It connects only to
`gitlab.alpinelinux.org` and `distfiles.alpinelinux.org`, without redirects or
proxies. It never follows a URL from a recipe, runs downloaded code or
extracts an archive to disk.

## Collect and verify

Propose a lock, review it, then use that lock for every later check:

```sh
python3 -I images/alpine/sources.py resolve "$cache" "$new_lock"
python3 -I images/alpine/sources.py fetch "$cache" "$lock"
python3 -I images/alpine/sources.py verify "$cache" "$lock"
```

`resolve` never changes an existing lock. `fetch` fills in missing files.
`verify` works offline. The last two derive the whole record again from the
cached files and package locks, and fail on any difference.

curl retries transient errors a few times. If a source still fails, the
command reports it, continues with the others and exits with an error without
writing a lock. Run it again with the same cache to request only the missing
files. Use a cache that only you can write. A file that fails its check stays
in place for inspection, so remove it before trying again.

Retain the cache with the images. The recipe service creates archives on
request and may later compress the same folder differently. `fetch` rejects
such an archive, so only the retained copy is certain to match the lock.

## Review the lock

| Field | Meaning |
| --- | --- |
| `package_locks` | Digests of the two package locks used |
| `files` | Size, SHA-256 and SHA-512 of each cached file |
| `sources` | One entry per repository, origin and full commit |
| `archive`, `directory` | Recipe archive and the folder inside it |
| `inputs` | Location of each checked input, in the recipe or the cache |
| `packages` | Exact APK paths and digests, CPU or `noarch`, version, declared license |
| `recipe_version` | Version checked against the packages, or `null` if the recipe computes it |
| `notices` | SHA-256 of each license or notice file, by path in its source archive |
| `network_build` | Whether the recipe asks for network access while building |

Declared licenses come from the signed Alpine index through the package locks.
Notices are found by common file names. `null` means that the file is not a
gzip, xz or bzip2 tar and was not searched. An empty result does not mean that
no notice applies. `resolve` lists sources with no notice found.

## Rebuild a package

The recipe is the build script. Its folder also holds the scripts that run
when the package is installed. Rebuilding runs third-party code, so use a
disposable Alpine 3.25 machine with the same CPU and a user in the `abuild`
group. This example rebuilds BusyBox:

```sh
commit=4d62dac8d4f41291a4424ce7bc29773a53d72336
mkdir -p "$HOME/aports" "$HOME/.abuild"
tar -xzf "$cache/recipes/main/busybox-$commit.tar.gz" \
    -C "$HOME/aports" --strip-components=1
echo "SRCDEST=$cache/distfiles/v3.25" >> "$HOME/.abuild/abuild.conf"
abuild-keygen -a -n
cd "$HOME/aports/main/busybox"
abuild -r
```

This needs the `alpine-sdk` package, and `abuild -r` installs the recipe's
build dependencies from the configured Alpine repositories. It also downloads
any source file missing from `SRCDEST`, so run `sources.py verify` on the
cache first. Packages are written under `~/packages/main/`. Install a modified
one with `apk add --allow-untrusted FILE`. Newer build tools can produce
different bytes from the same source.

## What this does not cover

The lock ties each package to its recipe and the inputs that recipe checks. It
is not a full license review. Check these separately before redistribution:

- **Build-time downloads.** Go modules, Rust crates and similar dependencies
  that a recipe downloads while building are not collected. `network_build`
  marks recipes that request network access, but `false` is not proof that
  nothing is missing.
- **Static and bundled code.** A program can contain code from its build
  dependencies, such as the C library in `tini-static` or the Go standard
  library. Their versions and sources are not recorded here. Vendored code is
  inside the collected archives, but its licenses still need review.
- **Everything outside the package locks**, including the kernel and any files
  added to an image.
