# Debian root filesystem

`debian_root` builds a bootable Debian 13 (trixie) root filesystem for `amd64`
or `arm64`. The result is a raw ext4 file with all packages installed and
configured. The guest installs nothing when it boots. The tool also collects
the source code of every package.

The kernel, initramfs and disk image are separate. Pass `root.ext4` to
[`kernel_disk`](../kernel_disk/README.md) with `-kind debian`.

| Step | Network | Root | Runs on | Result |
| --- | --- | --- | --- | --- |
| `lock` | Yes | No | Ubuntu 24.04 or Debian 13, any CPU | A list of exact inputs to review |
| `fetch` | Yes | No | Any system | The locked files |
| `build` | No | Yes | Ubuntu 24.04 or Debian 13 with the target CPU | Filesystem and sources |

## Prepare a builder

Use a disposable virtual machine. `build` runs package scripts as
root in a chroot, which does not isolate them from the machine. Do not give the
machine credentials, host directories or other devices. Delete it afterward.

Install the programs that `lock` and `build` use. On Ubuntu, `mmdebstrap` and
the keyring are in the `universe` component:

```sh
sudo apt-get install --no-install-recommends mmdebstrap gpgv xz-utils \
  e2fsprogs debian-archive-keyring
```

`lock` and `build` trust the keys in
`/usr/share/keyrings/debian-archive-keyring.gpg`. `lock` needs the key of every
signature on the three suites. The Ubuntu package can be too old to have the
Debian 13 keys. In that case, copy the same file from a Debian 13 system that
you trust and pass it to both commands with `-keyring FILE`. The path may
contain only letters, digits and `._/+-`. The tool never downloads keys.

Build the tool from the repository root with Go 1.25 or newer. The program
has no other dependencies, so you can build it elsewhere and copy it. For an
arm64 builder:

```sh
CGO_ENABLED=0 GOOS=linux GOARCH=arm64 go build -o debian_root \
  tools/debian_root/main.go tools/debian_root/control.go \
  tools/debian_root/fetch.go tools/debian_root/lock.go \
  tools/debian_root/build.go tools/debian_root/filesystem.go
```

## Create or update a lock

```sh
./debian_root lock -cpu arm64 -snapshot 20261220T000000Z -out arm64.json
```

This is the only step that selects package versions. It reads `trixie`,
`trixie-updates` and `trixie-security` as they were at the given UTC time.
Choose a time that is at least a day old, so that the archive has finished
importing it. Use the same time for both CPUs.

The command checks the signature of each `InRelease` file with `gpgv`. Signed
digests then cover the package and source indexes. `apt-get` selects the
essential packages, the `include` list in [`lock.go`](lock.go) and their
dependencies. Recommended packages are not added.

The command replaces the output file. Review the changes and commit the lock.
It has these fields:

| Field | Meaning |
| --- | --- |
| `architecture`, `snapshot` | As given to `lock` |
| `packages` | Each binary package with its exact source name and version |
| `sources` | Each source version and its `.dsc` file |
| `files` | Path, size and SHA-256 digest of every input |

The sources include every version named in a `Built-Using` or
`Static-Built-Using` field. These fields list code from other packages, such as
the libraries in a Rust program. The command fails and names all missing
versions if the source indexes of the three suites lack any of them.

## Fetch the inputs

```sh
./debian_root fetch -lock arm64.json -inputs inputs-arm64
```

The command downloads packages, sources and signed indexes. It accepts only the
locked bytes. If it is interrupted, run it again to get the remaining files.
Use a new directory for a new lock. Keep the directory if you want to repeat
the build without the network.

`lock` and `fetch` contact only `https://snapshot.debian.org`, the official
archive of old Debian versions. They refuse redirects to any other host. The
regular mirrors delete replaced packages, which would break older locks. The
snapshot service limits busy clients, so a complete fetch can take a while.

## Build

Copy the program, lock and inputs to the builder and disconnect its network.
Then run as root:

```sh
sudo ./debian_root build -lock arm64.json -inputs inputs-arm64 -out out-arm64
```

Root access is needed to give files their owners and device nodes, and to run
package scripts in a chroot. The output directory must not exist. Its path may
contain only letters, digits and `._/+-`. `-size` sets the filesystem size in
MiB (default 4096). The file is sparse.

The command:

1. copies the inputs and checks every byte against the lock
2. checks that each `.dsc` file agrees with the lock
3. runs `mmdebstrap` without network devices, where `apt` checks the original
   Debian signatures again
4. requires the installed packages to match the lock exactly and all sources
   that they name to be locked
5. writes the initial configuration
6. creates the filesystem from the unpacked directory with `mkfs.ext4 -d`,
   replaces build times with `debugfs` and checks the result

| Output | Content |
| --- | --- |
| `root.ext4` | Root filesystem |
| `inventory.json` | The origin of each file in the root |
| `root.json` | Its size, digest, Debian version, lock digest and builder versions |
| `sources/` | Source set |

`root.json` is written last. If it is missing, the build is incomplete. Delete
the directory before you try again.

Files keep their owners, modes and package modification times. The snapshot
time replaces access, change and creation times, and any later modification
time. The build sets `E2FSPROGS_FAKE_TIME` for this and fails if the finished
filesystem has another time. The UUID comes from the lock.

The same lock, tool, size and builder versions should give the same
`root.ext4`. `mkfs.ext4` may add files in the order that the builder's
filesystem lists them. Compare the digests of two builds before you rely on
this.

## Root contents

The image includes systemd, udev, D-Bus, apt, Bash, CA certificates, curl,
iproute2, jq, kmod, procps and basic file tools. It has no kernel, firmware or
SSH server.

- `/etc/machine-id` is empty. systemd creates an ID on the first boot.
- `/etc/fstab` mounts the root by UUID as writable. Copies of an image share
  the UUID.
- The host name is `debian`.
- apt uses the regular Debian mirrors. The apt timers are masked, so packages
  change only when you update them.
- No account has a password. The program that starts the guest must provide
  access.
- Network interfaces and DNS are not configured. `/etc/resolv.conf` is absent.

## Source set

`sources/` contains the complete corresponding source for the packages. Publish
all of it with the image.

| Path | Content |
| --- | --- |
| `debian/pool/`, `debian-security/pool/` | Original source, Debian changes and `.dsc` files |
| `debian/dists/`, `debian-security/dists/` | Signed indexes that authenticate them |
| `licenses/` | Copyright file of each package and the common license texts |
| `lock.json` | Lock that maps each package to its source |
| `tool/` | Source of this tool and this guide |

To rebuild a package, find its source in `lock.json`. On Debian 13 with source
entries for apt and `dpkg-dev`, unpack and build it:

```sh
dpkg-source -x bash_VERSION.dsc bash
cd bash
apt-get build-dep .
dpkg-buildpackage -us -uc -b
```

Each source contains its own build instructions in `debian/rules`. Build tools
such as compilers are not in the set.

The archive signature authenticates every `.dsc` file through the indexes. The
tool does not check the separate signature of the Debian maintainer.

## Test the tool

```sh
go vet ./tools/debian_root/*.go
go test ./tools/debian_root/*.go
```

The tests need no network or root access. Two are skipped if `xz` or the
e2fsprogs commands are not on PATH. Run them on the builder at least once to
check its version of e2fsprogs. The tests do not run `mmdebstrap` or boot the
image. Test both with a real lock for each CPU.
