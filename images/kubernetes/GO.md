# Rebuild a Go program from the collected sources

`rebuild_go.py` turns the collected archives into a source tree that you can
edit and build without a network. It prepares one program for one CPU. It
runs `go list`, but does not compile anything or run a collected program.

You need Python 3.12 or newer and Go. To compile, use the Go version in the
`goVersion` field of the result. A newer version is enough for the package
list. The [rebuild guide](../source_sets/kubernetes/REBUILD.md#go-runtime-and-standard-library)
describes the collected Go sources.

## Prepare the sources

Check the inputs first. `reports` has the four inventories and `cache` has the
`projects` and `modules` directories. In a release source set, these are the
`records` and `kubernetes` directories. Run all commands in this guide from the
root of this source tree, and use absolute paths.

```sh
python3 -IB images/kubernetes/sources.py verify "$reports" "$cache"
python3 -IB images/kubernetes/rebuild_go.py \
    "$reports" "$cache" "$work" amd64 runc > prepared.json
```

`work` must not exist. The CPU is `amd64` or `arm64`. Use `--go` to select
another Go command.

| Program | Files that the command adds |
| --- | --- |
| `k3s` | The manifests, and the two Traefik charts after a digest check |
| `cni` | The flannel plugin, changed from a program to a package |
| `launcher` | The packed programs from `--data` |
| `traefik` | The compiled web interface from `--webui` |
| `runc`, `containerd-shim-runc-v2` | None |
| `coredns`, `metrics-server`, `local-path-provisioner` | None |
| `helm`, `mapkubeapis`, `helm-set-status` | None |

Without `--data` or `--webui`, the command prints a warning and records it in
`warnings`. The package list then covers only the code. A program built from
that tree is incomplete.

The new directory has the project and one directory per linked module in
`modules`. The source of each module is one of these:

- The archive in the cache that matches the sum in the program
- The project's vendor tree, for a module without a sum
- An archive that another program records with a sum, if the vendor tree has a
  different version. This applies to some `golang.org/x` modules.
- A directory of the project, if the project replaces the module with it

The project's `go.mod` selects exactly the recorded modules and points to the
local directories. The `go.mod` files of the modules lose their requirements,
because Go would otherwise look for modules that were never linked. Each
original is next to the new file as `go.mod.upstream`. The project's `go` line
can increase to the highest one among its modules. The vendor tree is removed
after its modules are copied. Links in project archives are left out.

`prepared.json` has the main package, Go version, build tags and all build
settings that the program recorded. `unusedModules` lists recorded modules
that the package list does not need. Review any entry. A different Go version
can cause one.

See [the relink check](RELINK.md) for a complete native build of the three
programs that use cgo.

## Build a changed program

Edit the project or a directory in `modules`, then compile on Linux. Set `out`
to the absolute path of an existing directory. These settings keep Go offline:

```sh
export GOENV=off GOWORK=off GOFLAGS= GOPROXY=off GOSUMDB=off
export GOTOOLCHAIN=local GOMAXPROCS=2 GOOS=linux GOARCH=amd64
```

The examples below have fixed flags for this K3s release. Compare them with
`settings` in `prepared.json` and the project's build scripts. Linker and C
flags can run other programs, so review any flag before you add it. Do not
pass values from the file to a compiler automatically.

### Programs without C code

`cni`, `launcher` and all programs from the container images use
`CGO_ENABLED=0`. Go links them statically and needs no C compiler. For example,
for `metrics-server`:

```sh
CGO_ENABLED=0 go -C "$work"/metrics-server-*/ build \
    -mod=readonly -buildvcs=false -trimpath \
    -ldflags '-w -s' -o "$out/metrics-server" ./cmd/metrics-server
```

For another program, use its `package` and `tags`. Go does not record linker
flags for a program built with `-trimpath`. The project's `Makefile` or
`scripts` directory names the variables for its version, which you set with
`-X`.

### Programs with C code

`runc`, `containerd-shim-runc-v2` and `k3s` need a C compiler, `pkg-config` and
static C libraries. Upstream builds them on Alpine 3.24 with `gcc`, `musl-dev`,
`linux-headers`, `zlib-static`, `libseccomp-static`, `sqlite-static`,
`libselinux-dev` and `btrfs-progs-static`, and the matching `-dev` packages. The
[rebuild guide](../source_sets/kubernetes/REBUILD.md#alpine-runtime-sources)
describes their collected sources.

To relink with a changed C library, build and install its static library
and headers first. Then run the same command. For `runc`:

```sh
CGO_ENABLED=1 go -C "$work"/runc-*/ build \
    -mod=readonly -buildvcs=false -trimpath \
    -buildmode=pie -tags apparmor,seccomp,selinux,netgo,osusergo \
    -ldflags '-X main.gitCommit=modified -linkmode external
        -extldflags -static-pie -w -s' \
    -o "$out/runc" .
```

For the K3s server:

```sh
sqlite=sqlite_unlock_notify,sqlite_vtable,sqlite_stat4
sqlite=$sqlite,sqlite_preupdate_hook,sqlite_math_functions
sqlite=$sqlite,sqlite_dbstat,sqlite_column_metadata
tags=ctrd,netcgo,osusergo,providerless,urfave_cli_no_docs,$sqlite
tags=$tags,apparmor,seccomp,static_build,libsqlite3,selinux
version=v1.35.11+k3s1

CGO_ENABLED=1 CGO_CFLAGS="$sqlite_cflags" \
    go -C "$work"/k3s-*/ build \
    -mod=readonly -buildvcs=false -tags "$tags" \
    -ldflags "-X github.com/k3s-io/k3s/pkg/version.Version=$version
        -X k8s.io/client-go/pkg/version.gitVersion=$version
        -X k8s.io/component-base/version.gitVersion=$version
        $more_flags -w -s
        -extldflags '-static -lm -ldl -lz -lpthread'" \
    -o "$out/k3s" ./cmd/server
```

Set two variables yourself after reviewing the values:

- `sqlite_cflags` has the definitions in `SQLITE_CGO_CFLAGS` in the project's
  `scripts/build`. The recorded `CGO_CFLAGS` must have the same ones.
- `more_flags` has the other `-X` flags from the recorded `-ldflags`. They set
  versions and the image for Helm jobs (`DefaultJobImage`), so the server can
  behave differently without them.

For `containerd-shim-runc-v2`, use the same tags with `netgo` instead of
`netcgo`, the same `-extldflags`, no `CGO_CFLAGS`, and the package
`./cmd/containerd-shim-runc-v2`. For `cni`, use the same tags and
`CGO_ENABLED=0` with the package `.`.

The results are not byte-identical to the shipped files, because Go records the
local module directories in them. Check a program before you use it.

## Rebuild the launcher

`k3s`, `cni`, `containerd-shim-runc-v2` and `runc` are inside the launcher, in
an archive named for its SHA-256 digest. To replace one, unpack the archive of
the original K3s executable. `pin` in `executable-CPU.json` has its `offset`,
`size` and `dataSha256`. Set the first two as `offset` and `size`, and compare
the printed digest with the third. This needs GNU tools and `zstd`. `tree` is a
new, empty directory.

```sh
tail -c "+$((offset + 1))" "$original" | head -c "$size" > original.tar.zst
sha256sum original.tar.zst
zstd -dc --long=25 original.tar.zst | tar -x -C "$tree"
```

Replace the files in `$tree/bin`, keeping their names and modes. The other
names of `k3s` and `cni` are links to them. Then update the digest list and
pack the tree in the layout of the upstream `scripts/package-cli`:

```sh
(
    cd "$tree/bin"
    find . -type f ! -path '*/.*' -printf '%P\0' | LC_ALL=C sort -z |
        xargs -0 sha256sum > .sha256sums
)
tar --sort=name --mtime=@0 --owner=0 --group=0 -C "$tree" \
    -cf data.tar ./bin ./etc
zstd -16 --long=25 data.tar -o data.tar.zst
```

If you add or remove a link, also update `.links` as that script does. Prepare
the launcher in another new directory and build it:

```sh
python3 -IB images/kubernetes/rebuild_go.py "$reports" "$cache" \
    "$work-launcher" amd64 launcher --data data.tar.zst > launcher.json
CGO_ENABLED=0 go -C "$work-launcher"/k3s-*/ build \
    -mod=readonly -buildvcs=false \
    -tags urfave_cli_no_docs \
    -ldflags "-X github.com/k3s-io/k3s/pkg/version.Version=v1.35.11+k3s1
        -X github.com/k3s-io/k3s/pkg/version.GitCommit=131e6d9a
        -w -s -extldflags '-static'" \
    -o "$out/k3s-launcher" ./cmd/k3s
```

The command names your archive for its digest, but does not check its content.

## Build the Traefik web interface

Use the [dashboard instructions](
../source_sets/kubernetes/REBUILD.md#traefik-dashboard) to build the
Traefik project's `webui` application with Vite. Pass the resulting
`webui/static` directory with `--webui`. It must contain `index.html`
and no links. Check the version yourself before supplying the files.

## Use the result

The launcher replaces the K3s program of the disk. The other programs are in
the container images of the air-gap archive, which these steps do not rebuild.
The disk build accepts only the original files. See
[the disk steps](../source_sets/kubernetes/REBUILD.md#disk) to use your own.
