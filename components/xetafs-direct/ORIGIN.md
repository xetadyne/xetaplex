# Origin of the module source

[upstream/fs/fuse/](upstream/fs/fuse/) contains all 31 files from Linux
7.3.11 without edits. The [Direct patches](patches/README.md) modify eight
files and add three. The other 23 files are unchanged.

The rest of the stock kernel is not in this directory. These files use headers
and interfaces from the full kernel source and cannot be built alone.

The Linux authors hold the rights in their work. Every SPDX identifier, copyright
line and author credit from upstream is kept. The [license text](COPYING) and the
[license manifest](../../LICENSES.md) cover the whole directory.

## Changes by xetadyne

Each modified or new file has a xetadyne notice near its top. The notice is dated
2026-12-28, which identifies this source revision and not the first modification.
The 23 unchanged files have no added notice.

| File | Change |
| --- | --- |
| `Makefile` | Builds the new source files into `fuse.ko` |
| `dir.c` | Applies Direct ownership to permission checks, attribute changes and `stat`, and looks up names in the device root afresh |
| `file.c` | Counts open files so that a mount outlives their last use |
| `inode.c` | Sets the presented owner, shows the mount options, limits connection features, and sets up and tears down Direct mounts |
| `ioctl.c` | Handles the observation command in the guest |
| `readdir.c` | Looks up names listed in the device root afresh |
| `req.c` | Sends the canonical owner when a program creates an object |
| `virtio_fs.c` | Adds the Direct mount options and keeps Direct and stock mounts of a device apart |
| `direct.c` | New. Holds the Direct connection, mount and ownership state |
| `direct.h` | New. Declares the shared Direct types and the observation command |
| `direct_notify.c` | New. Checks observations, expires cached names and raises file events |

## Upstream source

| Item | Value |
| --- | --- |
| Linux tag | `v7.3.11` |
| Linux commit | `5e357b17c0c27529e0b1b9f1cf9abac3050b4d6f` |
| Upstream directory | `fs/fuse/` |
| Archive | [linux-7.3.11.tar.xz](https://cdn.kernel.org/pub/linux/kernel/v7.x/linux-7.3.11.tar.xz) |
| Archive bytes | 162726684 |
| Archive SHA-256 | `8113b22d40f3b971283e134e5c666b3ad7f3874d9c1e9bbc0356ca3ff6cfc65e` |

The [kernel builder](../../kernel/build.py) verifies the stable maintainer’s
signature over the uncompressed archive and compares the full upstream
directory with this snapshot. Linux 7.3.11 changed six files here, including
inode cleanup and the root lookup count. The Direct series preserves those
changes.

## Compare the source

The [stock manifest](upstream.sha256) lists the 31 original files and their
SHA-256 digests. The [module manifest](module.sha256) lists the 34 files
after patching. Each name is relative to `fs/fuse/`. Together with the change
summary above, the manifests identify the input and result for every file.

To check the base independently, use a clean Linux checkout at the commit
above. From `components/xetafs-direct`, set `linux` to that checkout:

```sh
git -C "$linux" rev-parse 'HEAD^{commit}'
diff -r "$linux/fs/fuse" upstream/fs/fuse
```

The commit must match and the comparison must be empty. Then use a new
destination to reconstruct the patched source:

```sh
python3 scripts/source.py prepare ../linux-work
diff -ruN upstream/fs/fuse ../linux-work/fs/fuse
```

The second comparison should report the eight modified and three new files
and exit with status 1. See the [patch guide](patches/README.md) for the
order and purpose of each patch. These checks establish source identity.
The [build guide](../xetafs-sync/BUILDING.md) covers module builds.
