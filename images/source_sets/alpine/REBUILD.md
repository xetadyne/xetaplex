# Rebuild the Alpine packages

Run these commands from the directory with this file. They need Python 3.12 or
newer. The second one checks all recipes and upstream files without a network:

```sh
tar -xf xetaplex.tar
python3 -IB xetaplex/images/alpine/sources.py verify \
    alpine xetaplex/images/alpine/sources.json
```

Find the package in `records/components.json`. Its `path` is the recipe. Then
follow "Rebuild a package" in `xetaplex/images/alpine/SOURCES.md` on a
disposable Alpine machine. The `alpine` directory here is the cache in that
guide. The build tools come from the Alpine repositories and are not in this
set.

Some recipes download more source while building. `records/review.json` lists
them and says where that source is.

## Disk

Install a changed package in a running guest with
`apk add --allow-untrusted FILE`.

`xetaplex/images/alpine/install.py` creates the original root directories from
the packages in `records/amd64.json` or `records/arm64.json`.
`xetaplex/images/build.sh` shows every step from there to a disk. The kernel
and guest programs come from the `kernel` source set.

## Go runtime and standard library

Match each program's compiler version to the source archive in `go/`.
Verify its SHA-256 against `records/toolchains.json`. Extract it into a new
directory and follow `go/doc` and `go/src/make.bash` with a compatible
bootstrap compiler. Apply the distribution changes listed in the review
record where applicable. The module archives cover linked dependencies.
They do not form a complete offline build proxy.

Look up the program in `records/alpine-go.json`. The `modules` entries
give the module name, version and Go checksum. Extract the corresponding
`modules/NAME/@v/VERSION.zip` and point a local Go module replacement at
the extracted tree. Each capital in a module path is written as `!` and
the lowercase letter. For `vendor` entries, use the package's own source
tree and the recipe's vendor build instructions.

## Alpine runtime sources

Use `records/runtime.json` to find the additional aports recipes for the
programs with statically linked libraries. After unpacking `xetaplex.tar`
as above, copy the standard texts into the verifier's input layout.
The Go source files are stored once in `go/`. Copy those files too.

```sh
mkdir -p runtime/terms
cp LICENSES/*.txt runtime/terms/
cp go/go1.*.src.tar.gz runtime/distfiles/v3.25/
python3 -IB xetaplex/images/source_sets/runtime.py verify alpine runtime
```

Use the BusyBox build's utmps and skalibs development and static library
packages. For `tini-static`, use the musl sources from the build snapshot.
For `libpathrs`, use the Rust standard library from the Rust source release.
The Go recipes supply the distribution patches for each compiler version.
Keep the patches and package flags from each recipe.
