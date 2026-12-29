# Rebuild the kernel and guest programs

Use Ubuntu 24.04 with the same CPU as the disk. `linux/builder-CPU.tsv` lists
the packages of the original build machine. The kernel needs these:

```sh
sudo apt-get install --no-install-recommends build-essential \
    bc bison flex libelf-dev \
    libssl-dev dwarves cpio zstd gcc-13-plugin-dev gpgv xz-utils
```

Run all commands from the directory with this file.

## Kernel and modules

The build script finds its inputs by their SHA-256 digests. Set `cpu` to
`amd64` or `arm64`:

```sh
tar -xf xetaplex.tar
mkdir inputs
for file in linux/linux-*.tar.* linux/stable.gpg; do
    cp "$file" "inputs/$(sha256sum "$file" | cut -d ' ' -f 1)"
done
python3 xetaplex/kernel/build.py build "$cpu" inputs native
diff native/payload/kernel.config "linux/kernel-$cpu.config"
sha256sum --check --ignore-missing "linux/build-$cpu.sha256"
```

`native/payload` then has the kernel, its configuration and all modules. The
build needs no network. The last command compares the result with the original
build. The latent entropy plugin can vary the generated code even
when the tools are identical. Compare `Module.symvers`, `kernel.release`
and `kernel.config` first, and inspect any mismatches. To change the kernel, edit
`xetaplex/kernel/config`, the patches in
`xetaplex/components/xetafs-direct/patches` or the module in
`xetaplex/components/xetafs-sync/module` first.

## Guest programs

Install the Rust version named in `xetaplex/images/programs.sh`, with the
`x86_64-unknown-linux-musl` or `aarch64-unknown-linux-musl` target. Its source,
including build instructions, is in `programs/`. Let Cargo use the crates in
this set instead of the network:

```sh
mkdir vendor
for crate in programs/*.crate; do
    name=$(basename "$crate" .crate)
    tar -xzf "$crate" -C vendor
    printf '{"files":{},"package":"%s"}' \
        "$(sha256sum "$crate" | cut -d ' ' -f 1)" \
        > "vendor/$name/.cargo-checksum.json"
done
mkdir -p xetaplex/.cargo
cat > xetaplex/.cargo/config.toml <<EOF
[source.crates-io]
replace-with = "vendor"
[source.vendor]
directory = "$PWD/vendor"
EOF
(cd xetaplex && bash images/programs.sh build ../programs-out)
```

## Disk

`xetaplex/images/boot/pack.sh` packs the modules and programs into an
initramfs. `xetaplex/images/build.sh` shows every step from there to a disk.
These steps also need the Alpine packages, whose sources are in the `alpine`
source set.

If there is an `additions` directory, `records/review.json` says what its files
are for.
