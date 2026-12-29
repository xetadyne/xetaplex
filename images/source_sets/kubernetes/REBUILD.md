# Rebuild the Kubernetes components

Run these commands from the directory with this file. They need Python 3.12 or
newer, and check the collected sources without a network:

```sh
tar -xf xetaplex.tar
python3 -IB xetaplex/images/kubernetes/sources.py verify records kubernetes
python3 -IB xetaplex/images/kubernetes/layer_sources.py verify \
    layers xetaplex/images/kubernetes/layers.json \
    records/k3s-amd64.json records/k3s-arm64.json
python3 -B xetaplex/images/kubernetes/root_sources.py verify kubernetes
python3 -IB xetaplex/images/kubernetes/busybox_sources.py verify \
    records busybox
python3 -IB xetaplex/images/kubernetes/pause_sources.py verify records pause
```

## K3s and the other Go programs

`kubernetes/projects` has one archive per project, each with its own build
instructions. Start with `k3s` and its `scripts` directory, which also names the
other components of the K3s program. `k3s-root` builds the tools inside it.

In `records/executable-CPU.json` and `records/k3s-CPU.json`, the `go` field of a
program has its Go version, build settings and exact modules. Each module is in
`kubernetes/modules` as `NAME/@v/VERSION.zip`, with `!` before a letter that is
a capital in the name. The directory has no `.mod` or `.info` files, so Go
cannot use it as a module proxy. Unpack a module and point to it with a
`replace` line in `go.mod` to build a changed version.

Use the offline Go helper in the extracted
tree at `xetaplex/images/kubernetes/GO.md` to prepare a modifiable source tree
for any of the twelve Go programs, including the CNI plugin and the K3s
server. Run the helper for each CPU. It applies the recorded build tags.
Check that `unusedModules` and `warnings` are both empty after supplying
the generated inputs.
Compilation and comparison of the result are separate steps.

### Generated inputs and build settings

- The launcher embeds an archive of programs and configuration named
  for its digest. Use the launcher instructions in `GO.md` to supply
  that archive or to repack a changed program. The server uses the K3s
  manifests and two packaged charts. The corresponding chart tree,
  patches and original packages are in the project archives.
- For CNI the helper follows `scripts/download` in K3s. It replaces
  `plugins/meta/flannel` with the collected flannel plugin, removes its
  separate module files and changes the package and entry point to
  `flannel` and `Main`. Use the recorded plugin versions when
  setting version variables.
- For Helm use the klipper-helm project's build recipe for the version
  variables. Helm derives its default Kubernetes version from the linked
  `k8s.io/client-go` module. The klipper-helm project's
  `go-mod-overrides` file selects `golang.org/x/net` v0.62.0 for Helm and
  both plugins. Both `records/k3s-amd64.json` and `records/k3s-arm64.json`
  confirm the replacement. The helper already selects those sources offline.
- Supply the compiled [Traefik dashboard](#traefik-dashboard) separately.
  Remove the generated license report before embedding the directory.

For a program built with `-trimpath`, recover missing version settings from
the project build recipe. The inventories record what the executable
discloses. They cannot reconstruct unrecorded build dates or local edits.

`records/review.json` says how to build the parts that the other records do not
describe, and where their sources are.

## Static tools and BusyBox

"Embedded root utilities" in `xetaplex/images/kubernetes/README.md` describes
the build of the tools inside K3s. The scripts and configuration are in the
`k3s-root` project. Buildroot itself is in `kubernetes/buildroot`, together with
one directory per package. Copy these directories to Buildroot's download
directory.

"BusyBox for local storage" in the same guide describes the separate BusyBox
image. Follow `xetaplex/images/kubernetes/BUSYBOX.md` with the `records` and
`busybox` directories in this set. The verifier checks the upstream
`.builder` files as text. It needs no container images.

For the embedded utilities, run the configuration command in the same guide
with `kubernetes` as the cache. The `builderOnly` files in
`records/buildroot.json` supply the extra Buildroot downloads selected on
Ubuntu 24.04. The system compiler and other operating system prerequisites
come from the builder. The standalone BusyBox builder uses Debian 13.

The December 2026 utility rebuild
used both target configurations, each with 73 distinct downloads for host
and target packages. Compare their names with the lock and their digests
with the SHA-256 or SHA-512 entries in the patched Buildroot hash files.

The only differing file in either comparison was `bin/busybox` (1.37.0).
See `libbb/messages.c` and `scripts/kconfig/confdata.c` in the BusyBox
sources. The banner contains the configuration time.

| CPU | Original banner time (UTC) | Rebuild time (UTC) | SHA-256 of rebuilt BusyBox |
| --- | --- | --- | --- |
| AMD64 | 2026-10-21 18:46:27 | 2026-12-28 22:06:15 | `d2e439e99a7d504ef00ab78341c2827778635747a4bed61330d0971eaded7738` |
| ARM64 | 2026-10-21 18:50:09 | 2026-12-28 22:06:49 | `e168903424465f85f6d957edc69485f4af7ef9cd6423f8281666904dab3a92d0` |

To check that difference, verify the original file against the executable
inventory. In memory, replace its single occurrence of the original date
and time with the rebuild time in the table above.
On both CPUs the SHA-256 of those bytes matched the entire rebuilt file.
Keep the original file and its original digest on the disk.

## Linux pause

Use an isolated Ubuntu 24.04 AMD64 builder with Python, curl, dpkg and
the compiler support libraries described in
`xetaplex/images/kubernetes/README.md`. For an offline rebuild, first prepare
a directory of the Debian compiler packages listed in
`xetaplex/images/kubernetes/pause-tools.json`. Use the Debian snapshot
object IDs and name each file after its package key with a `.deb` suffix.
The script checks their sizes and SHA-256 hashes before unpacking them in
a temporary directory. Set `tools` to an empty private directory's absolute
path. On a connected machine with jq, save the tool packages there:

```sh
jq -r 'to_entries[] | [.key,.value.object] | @tsv' \
    xetaplex/images/kubernetes/pause-tools.json |
while read -r name object; do
    curl -qfsS --proto '=https' --noproxy '*' --max-time 300 \
        "https://snapshot.debian.org/file/$object" -o "$tools/$name.deb" || exit 1
done
```

With the tools and sources present, run the comparison without a network:

```sh
for cpu in amd64 arm64; do
    python3 -IB xetaplex/images/kubernetes/rebuild_pause.py "$cpu" \
        "records/k3s-$cpu.json" --offline "$tools" pause
done
```

The native AMD64 build uses glibc 2.31-13+deb11u13. The ARM64 cross build
uses glibc 2.31-9 from cross-toolchain-base 53. Both use GCC 10.2.1-6.
See `pause/debian/` for the source descriptions and their inputs. The
ARM64 comparison reports the known GNU build ID difference. Never substitute
a rebuild for the original air-gap payload.

## Packages in image layers

Find the package in `records/components.json`. Its `path` is an Alpine recipe
or a Debian `.dsc` file below `layers`. Then follow "Rebuild a package" in
`xetaplex/images/kubernetes/LAYER_SOURCES.md`. The `layers` directory here is the
cache in that guide.

## Disk

`xetaplex/images/alpine/root.sh` adds the K3s program and image archive to the
root filesystem. It accepts only the original files, so put the digests of your
own files there first. `xetaplex/images/build.sh` shows every other step.

## Go runtime and standard library

Match each program's compiler version to the source archive in `go/`.
Verify its SHA-256 against `records/toolchains.json`. Extract it into a new
directory and follow `go/doc` and `go/src/make.bash` with a compatible
bootstrap compiler. Apply the distribution changes listed in the review
record where applicable. The module archives cover linked dependencies.
They do not form a complete offline build proxy.

## Alpine runtime sources

Use `records/runtime.json` to find the additional aports recipes for the
programs with statically linked libraries. After unpacking `xetaplex.tar`
as above, copy the standard texts into the verifier's input layout.

```sh
mkdir -p runtime/terms
cp LICENSES/*.txt runtime/terms/
python3 -IB xetaplex/images/source_sets/runtime.py verify kubernetes runtime
```

Use the BusyBox build's utmps and skalibs development and static library
packages. Keep the patches and package flags from each recipe.

The launcher and its inner programs have separate build records. For the
inner C dependencies, see the package list in the K3s tree's Dockerfile
and the build settings in each executable inventory. Use the Alpine 3.24
recipes at aports commit `ef6414a7c503e2caa8afb933bc598b7861aea1db`
as a reconstruction of that branch on December 2, 2026. The retained
inputs include GCC 15.2.0 and SQLite 3.53.4, matching the versions
observed in the payload. The set includes development headers and
candidate libraries as well as runtime code. Inclusion alone does not
establish which objects were linked or the exact package revisions
installed by the upstream builder.

See `xetaplex/images/kubernetes/RELINK.md` for the native builder and
its offline relink check using the collected library sources.

## Static libraries in K3s

The December 2026 native rebuild
linked all three programs on each CPU offline. Follow the relink guide above
to repeat it or change a library. The report's `libraries` field lists
archives whose members supplied code according to the link map. A library
named on the command line can be unused.

| Program | Both CPUs | ARM64 also |
| --- | --- | --- |
| K3s server | musl 1.2.6, SQLite 3.53.4 | libgcc 15.2.0 |
| runc | musl 1.2.6, libseccomp 2.6.1 | libgcc 15.2.0 |
| containerd shim | Go link only | |

The relink built SQLite and libseccomp from source. Alpine supplied
`musl-dev` 1.2.6-r3 and `libgcc-static` 15.2.0-r5. The table covers
archives only. GCC can also supply startup objects to external links
on both CPUs, so both disks reference the GCC sources.

The server includes Zstandard code from the DataDog Go module v1.5.7.
None of the link maps showed a contribution from the separate zlib archive.
Keep the Linux headers and all the other build inputs with the source.

Check these observations against the original programs inside the K3s
archive identified in each executable record, without running them.

- The server contains the same SQLite source ID as the retained
  `sqlite3.h`, dated 2026-07-24 with commit prefix `bf7c7f30031888f4`.
- The Alpine recipe and the runc build tags agree with the libseccomp
  build. In libseccomp, see `struct scmp_version` in `include/seccomp.h.in`
  and its initializer in `src/api.c`. Three little-endian 32-bit integers
  2, 6, 1 occur together once in runc's `.rodata` on each CPU, at byte
  offset 247632 on AMD64 and 233336 on ARM64. This corroborates the
  version but cannot identify the exact original package.
- Both programs have the Alpine GCC 15.2.0 compiler string. The build
  recipe calls for musl. The retained Alpine snapshot and the native
  relink both use musl 1.2.6-r3.

These are comparisons of source and linkage. The upstream build did not
record its complete package list. The table describes the reconstruction,
without claiming identical program bytes or exact original package revisions.

## Local storage helper's certificate bundle

The helper's `package/Dockerfile` copies a generated Alpine certificate
bundle. Use `runtime/distfiles/v3.24/ca-certificates-20260611.tar.bz2`
and its recipe under `runtime/recipes/main`. Use the date of the Alpine
recipe commit (June 13, 2026) for the expiry filter in
`mk-ca-bundle.pl`. In a working copy of that script, replace
`time()` in `$t->epoch - time()` with `1781308800` (midnight UTC on
that date). Generate the certificates from the included
`certdata.txt` with `-n -w 64`, split the PEM file with
`split-ca-bundle.sh` and concatenate the resulting files in C locale
filename order, adding a newline after each as in the recipe. Compare
the result to the certificate bundle in the first layer of
`local-path-provisioner` in both inventories.

## Layer and embedded file checks

Use the inventories in `records` to compare SHA-256 digests on each CPU.
Inspect each layer separately so that a later deletion or replacement
doesn't hide an input.

- `embedded.json` locates the charts, configuration check, shell scripts
  and Helm plugin files in their project trees. The remaining script,
  `bin/aux/iptables-apply`, matches `iptables/iptables-apply` under the
  root of the iptables 1.8.11 archive in `kubernetes/buildroot`.
  K3s generates `.links` and `.sha256sums` in `scripts/package-cli`. Both
  lists can be reproduced from the executable inventory. Under `bin/`,
  sort link names followed by one space and their targets. For regular
  files other than the lists, sort by name and write the digest, two
  spaces and the name. Use relative names, C ordering and a final newline.
- For the BusyBox layer, use the group and password files under
  `system/skeleton/etc` in Buildroot 2026.08. In its shadow file replace
  the leading `root::` with `root:*:` as in the retained build recipe.
  The name service configuration matches `debian/local/etc/nsswitch.conf`
  in the Debian glibc packaging. The local time file matches the 114-byte
  `Etc/UTC` file of the Debian time zone data in the layer inventories.
- For CoreDNS and metrics-server, use the Distroless tree in
  `kubernetes/projects`. Its `static/config.bzl` lists the Debian 12 and 13
  base packages. Use the package versions in the respective layer records.
  The account entries and OS identification fields match
  `common/BUILD.bazel` and `common/variables.bzl`. Both use
  `static/nsswitch.conf` unchanged. To check the generated certificate
  bundles, decode each PEM certificate and compare its DER bytes to the
  certificate values in `mozilla/certdata.txt` in the corresponding
  Debian ca-certificates source. All 150 certificates for Debian 12
  and 148 for Debian 13 were present. The separate local storage helper
  uses the Alpine procedure above.
- In each Debian layer, compare regular files with the entries in
  `var/lib/dpkg/status.d/PACKAGE.md5sums` as a check for changes. The
  reviewed inventory digests identify the inputs. All files
  present with an entry matched. For files without an entry, compare the
  configuration files of base-files, netbase and media-types directly
  with their sources. Substitute `GNU/Linux` for `#OSNAME#` in `issue`
  and `issue.net` as in base-files' `debian/rules`. The generated
  certificate bundle is covered above. A later layer replaces
  `usr/lib/os-release` from base-files with the Distroless fields.
- For Alpine layers, compare the regular files with their checksum entries
  in `lib/apk/db/installed` in the same layer. The base changes
  `etc/shadow`. The Helm layer changes `etc/group`, `etc/passwd`,
  `etc/shadow` and `etc/shells`. See the user setup in the klipper-helm
  recipe. Account backups, package manager state, cached package indexes,
  logs and layer deletion markers are additional generated files.

## Traefik dashboard

The Traefik project archive includes the dashboard in `webui`. The library
versions and exact upstream tarball digests are in `records/dashboard.json`.
The `dashboard` directory holds their contents. The package paths follow
the npm registry layout. For react-icons only, the archive is an uncompressed
tar with the shared code, top-level files and the four icon sets imported
by this version of the dashboard. Its original npm digest identifies the
input before selection.

We tested Node.js 24.22.1 with the Yarn version and checksum in `package.json`.
Prepare the development tools separately. On a connected builder, start
from the extracted Traefik project's `webui` directory, with no local
environment files. Use the project's lock file without changes:

```sh
export YARN_ENABLE_SCRIPTS=0 YARN_ENABLE_GLOBAL_CACHE=0
export YARN_NPM_REGISTRY_SERVER=https://registry.npmjs.org
yarn install --immutable --mode=skip-build
```

Keep the Yarn executable and the entire `.yarn/cache` for a disconnected
build on the same platform. This includes development tools such as the
bundler, which are not included in the disk or the library collection.
With those prerequisites, run offline:

```sh
export YARN_ENABLE_NETWORK=0 YARN_ENABLE_SCRIPTS=0 YARN_ENABLE_GLOBAL_CACHE=0
unset VITE_APP_BASE_URL VITE_APP_BASE_API_URL
yarn install --immutable --immutable-cache --mode=skip-build
node --input-type=module <<'JS'
import { build } from 'vite'
await build({ build: { license: { fileName: 'licenses.json' } } })
JS
mv static/licenses.json ../dashboard-licenses.json
```

Pass `webui/static` to `rebuild_go.py --webui` from the project root.
The two JavaScript files in `static/assets` and `static/mockServiceWorker.js`
matched the corresponding bytes in both Traefik executables. Compare
these files to the SHA-256 digests in
`records/dashboard.json`. The library list includes the packages in the
Vite license output and the worker's imports of `@noble/ed25519` and
`@noble/hashes`. Vite also copies `public/` directly. Its service worker
matches `lib/mockServiceWorker.js` from MSW 2.15.0. Review that directory
for other dependencies when updating. Compare the files of each npm
tarball with the unpacked files from the checked Yarn cache entry. Review
the imports of the worker and the icon sets separately.

The licenses accompany the archives under `LICENSES/dashboard`. That
directory also contains the upstream MIT notices for Stitches React and
react-remove-scroll-bar. React Icons adapts the SVGs to React components.
The dashboard uses Bootstrap Icons by the Bootstrap Authors, Feather by
Cole Bemis and Line Awesome by Icons8 under MIT. Its right-pointing long
arrow is from [Font Awesome Free 6](https://fontawesome.com/icons/arrow-right-long)
by Fonticons, Inc., used under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).
See `Font-Awesome.txt` for the original attribution and license details.
