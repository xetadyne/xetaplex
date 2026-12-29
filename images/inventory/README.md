# File inventories

`images/native.sh build` records every file of each finished root filesystem.
Use the records to find the source of each shipped file, and the files that
have no known source.

| Record in `$out/images` | Root |
| --- | --- |
| `boot.inventory.json` | Initramfs of the container, Kubernetes and Debian disks |
| `utility.inventory.json` | Initramfs of the utility disk |
| `container.inventory.json`, `kubernetes.inventory.json` | Alpine roots |
| `debian/inventory.json` | Debian root, also written by a separate run of [`debian_root`](../../tools/debian_root/README.md) |

[`inventory.py`](inventory.py) lists the Alpine roots. `debian_root` has its own
code for this, because it must also run on a builder without Python. Both read
the unpacked root after its last change. They do not follow links, run programs
from the root or use the network. The build log shows only the number of files.

## Read a record

| Field | Meaning |
| --- | --- |
| `schema` | Format version, `1` |
| `root`, `architecture` | Name of the root, and the CPU as its lock writes it |
| `lockSha256` | Digest of the package lock in `images/alpine/locks/` or `images/debian/locks/` |
| `packages` | Installed packages with version and `source` |
| `review` | Paths of code without a proven origin |
| `files` | Every path except directories |

An Alpine package also has the `commit` of its recipe and its `file` in the
lock. [`sources.json`](../alpine/sources.json) lists the same file under
`packages` of its source. A Debian package has the `sourceVersion` to look up
under `sources` in its lock.

Each entry in `files` has a `path`, a `type` (`file`, `link` or `special`) and
an octal `mode`. Regular files have a `size`, `sha256` and, for compiled code,
`elf`. Links have their `target`. `origin` is one of these values:

| Origin | Meaning |
| --- | --- |
| `package` | The named `package` lists the path, and the content matches its checksum |
| `changed` | The `package` lists the path, but the content differs or has no checksum |
| `control` | dpkg stored this script or list from the `package`. There is no checksum |
| `added` | Identical to a build input from the source in `writer` |
| `generated` | A path that the program or script in `writer` is known to write |
| `unknown` | None of these |

Package checksums are the SHA-1 or MD5 values in the package database of the
root. They show changes made by the build, not tampering. dpkg has no checksums
for links, so a listed Debian link always counts as `package`.

## Review code without an origin

`review` lists each regular file that is ELF, executable or named like a shared
library, unless its origin is `package` or `added`. Scripts with the origin
`control` are left out too. A known path is not enough, so a program among
generated files is listed. Find the source of every listed file before
distribution:

```sh
jq -r '.review[]' "$out/images/kubernetes.inventory.json"
```

An entry does not stop the build. Also check other `unknown` and `changed`
files:

```sh
jq '.files[] | select(.origin == "unknown" or .origin == "changed")' \
    "$out/images/debian/inventory.json"
```

The K3s executable and air-gap archive are single files here. The
[K3s inventory](../../tools/k3s_inventory/README.md) covers their contents. A
record cannot show code that is linked into a program. See the limits of the
[Alpine sources](../alpine/SOURCES.md#what-this-does-not-cover).

## Test

```sh
python3 -B images/inventory/test_inventory.py
go test ./tools/debian_root/*.go
```

The tests use small synthetic roots and need no root access or network.
