# Rebuild the air-gap BusyBox

`busybox_compare.py` rebuilds BusyBox 1.38.0 from the locked sources. It
compares the result and the builder's glibc files with the programs in the
air-gap layer. It is a check on the source mapping. Nothing that it builds
goes into a disk.

## Prepare a builder

Use a disposable Debian 13 (trixie) system for the native CPU, AMD64 or
ARM64. There is no cross build. Install these packages from Debian's package
archive while the builder still has a network:

```text
build-essential bzip2 libc-bin patch python3
```

The layer has glibc files from Debian version `2.41-12+deb13u4`. Install that
version of `libc6` and `libc-bin` to match them. The manual workflow
uses the [November 1 snapshot](https://snapshot.debian.org/archive/debian/20261101T000000Z/)
of trixie main on both architectures.

On a connected machine, collect the inputs as described in "BusyBox for local
storage" in [the guide](README.md#busybox-for-local-storage). Give the builder
this source tree, the directory with both `k3s-CPU.json` reports and the
BusyBox cache. All three can be read-only.

## Run the comparison

Disconnect the builder from the network. Then run this as an ordinary user:

```sh
python3 -IB images/kubernetes/busybox_compare.py "$reports" "$cache/busybox" "$out"
```

The command first checks every cached source against `busybox.json` and the
layer digests in both reports. It then repeats these upstream steps in a
temporary directory:

1. Unpack the source and take the build time from the archive's top directory.
2. Apply `no-cbq.patch`.
3. Run `make defconfig`, change the six settings listed in the script, run
   `make oldconfig` and check that the settings remain.
4. Run `make busybox` with `ARCH` set for the CPU. BusyBox's makefiles supply
   the compiler flags and strip the program.

The steps are part of the script. It does not read commands from the
`.builder` files. On a change to those files, review the steps and settings
again.

## Read the result

`busybox-CPU.config` is the resolved configuration.
`busybox-compare-CPU.json` has the build time, the version of every package
in the builder, and the size and SHA-256 of each original and rebuilt file.
`bin/[` is the BusyBox program, since the layer stores its other names as hard
links to that one. The loader, libraries and `getconf` are the builder's
installed files, not a rebuild of glibc.

The command succeeds when files differ, and prints each difference. It fails
if an input does not match its pin, a build step fails or a file is missing.
The reports have no file contents, so they cannot show where two files differ.
Compare the package versions first. The layer does not record the compiler
version that produced it. Do not infer a cause from sizes or digests alone.

## What the result relies on

The builder's installed packages, the pins in this tree and the inventory
reports are trusted. The cached sources are not used until they match their
pins. The build runs BusyBox's own configuration and generator programs, but
never the finished BusyBox program. The command makes no network requests.
Disconnecting the builder enforces that for the build steps too.

The comparison covers only the ELF programs. It leaves out the applet links,
account files, `nsswitch.conf` and time zone data in the layer.
