# Origin of the kernel sources

This set belongs to every guest disk. It covers the Linux kernel and modules,
the boot script and the two guest programs in the initramfs.

| Path | Origin |
| --- | --- |
| `xetaplex.tar` | Complete tree of <https://github.com/xetadyne/xetaplex> at the commit in `records/commit` |
| `linux/linux-VERSION.tar.xz`, `.tar.sign` | Linux release and its signature from `cdn.kernel.org` |
| `linux/stable.gpg` | Key of the stable kernel maintainer from `kernel.org` |
| `linux/kernel-CPU.config` | Complete configuration of each shipped kernel |
| `linux/builder-CPU.tsv` | Packages and versions on each build machine |
| `linux/build-CPU.sha256` | Digests of the kernel, modules and disks from that build |
| `programs/*.crate` | Rust crates from `static.crates.io` |
| `programs/rustc-*`, `programs/musl*` | Sources of the Rust standard library and C library in the programs |
| `LICENSES/` | License texts copied from the archive that each file name gives |
| `additions/` | Material that a person added, if present |

`kernel/build.py` in the source tree has the address and digest of each Linux
file. The Linux signature was checked with the key above when this set was
assembled. `records/programs.json` has the address and digest of each program
source, and says which of the two programs uses it. Some crates are only used
while compiling. The Rust musl targets provide self-contained linker inputs,
including startup objects. Use the pinned toolchain to obtain these objects
when relinking. The archive does not include the full toolchain used to
build Rust itself.

`records/components.json` maps each component to its source here and to the
disks that contain it. `records/review.json`, if present, explains the
additions.
