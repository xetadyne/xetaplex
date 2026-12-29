# Rebuild the Debian packages

Find the package in `records/components.json`. Its `path` is the `.dsc` file.
On a disposable Debian 13 machine with the same CPU, source entries for apt and
the `dpkg-dev` package, run this from the directory with this file:

```sh
dpkg-source -x "$path" package
cd package
sudo apt-get build-dep .
dpkg-buildpackage -us -uc -b
```

Each source has its own instructions in `debian/rules`. Compilers and other
build tools come from the Debian archive and are not in this set. Install a
changed package in a running guest with `dpkg -i FILE`.

## Root filesystem

`xetaplex.tar` contains the tool that creates the root filesystem and its guide,
`xetaplex/tools/debian_root/README.md`. The records here are its locks. The
tool's `fetch` command downloads the binary packages, which are not in this set.
`xetaplex/images/build.sh` shows every step from there to a disk.

If there is an `additions` directory, `records/review.json` says what its files
are for.
