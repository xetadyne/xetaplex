# Direct module guide

The Direct `fuse.ko` and `virtiofs.ko` add ownership views and directory
observations to the stock Linux 7.3.11 modules. File operations stay on the
ordinary virtiofs path. A mount that uses none of the options below behaves like
a stock virtiofs mount.

The [build guide](../xetafs-sync/BUILDING.md) explains how to build, check and
stage the modules. [ORIGIN.md](ORIGIN.md) lists the changed source files.

## Mount options

A Direct mount takes one role and always the canonical owner:

| Option | Meaning |
| --- | --- |
| `xeta_base` | The private base mount of a device |
| `xeta_owner=dynamic` | A view that shows files as owned by the calling process |
| `xeta_owner=fixed:UID:GID` | A view that shows files as owned by one user and group |
| `xeta_canonical=UID:GID` | The user and group sent to the host when a program creates a file |

Give exactly one of `xeta_base` and `xeta_owner`, together with
`xeta_canonical`. Any other combination fails. IDs are decimal numbers, and
4294967295 is refused.

Mounting needs `CAP_SYS_ADMIN` in the initial user namespace. Leave `dax` unset
or set it to `never`.

For example, for a virtiofs device with the tag `project`:

```sh
mount -t virtiofs -o xeta_base,xeta_canonical=1000:1000 project /run/direct/base
mount -t virtiofs -o xeta_owner=fixed:501:20,xeta_canonical=1000:1000 \
    project /work
```

Keep the base mount private to the guest administrator. Give applications only
the views. The base mount can return before the host finishes setting up the
connection. If mounting a view returns `EAGAIN`, wait briefly and retry the
view mount with a timeout.

## Lifetime

- Mount the base first. Every later view uses the base's connection.
- All mounts of a device use the same `xeta_canonical` value.
- A device has either stock mounts or Direct mounts, not both.
- A view keeps the connection in use after the base is unmounted.
- After a lost connection, unmount everything and start again with a new base.

| Error | Cause |
| --- | --- |
| `EPERM` | The caller lacks `CAP_SYS_ADMIN` in the initial user namespace |
| `ENODEV` | Unknown device tag, or a view without a live base |
| `EINVAL` | Invalid or incomplete options, or a different canonical owner |
| `EBUSY` | The device has a stock mount, or a mount is starting or stopping |
| `EOPNOTSUPP` | DAX was requested |
| `EAGAIN` | The connection is still starting |
| `ENOTCONN` | The connection was lost |

## Sharing files between views

Views with different ownership policies share a connection but have separate
inodes and caches. A change through one view may take time to appear in
another. Cache timeouts and invalidations affect when it becomes visible.

If the host does not negotiate support for a lock type (`flock` or POSIX
record locks), Linux keeps those locks on the guest inode. Two processes
opening the same file through different ownership policies can then both
acquire an exclusive lock. Run tools that rely on these locks through the
same view.

## Permission bits

Use a Fixed view if the host negotiates POSIX access control lists
(`FUSE_POSIX_ACL`). On such a connection, Dynamic permission checks return
`EOPNOTSUPP` before checking the mode bits.

In a Dynamic view, `stat` shows the caller as the owner. The module checks
read, write and execute access against the owner bits, even for guest root.
The inode still carries the canonical owner. Linux operations that check
inode ownership directly can therefore behave differently from what
`stat` suggests. Use a Fixed view with the intended owner when tools depend
on those checks.

In either view, an ownership-only `chown` can succeed without changing the
owner on the host or in the view. Choose the owner when mounting the view.

In a Dynamic view, `chmod` can change the ordinary read, write and execute bits
if the host allows it. A `chmod` that would set or clear the set-user-ID,
set-group-ID or sticky bit fails with `EOPNOTSUPP`. For example, on a team
directory that has the set-group-ID bit, the module accepts `chmod g+w` but
refuses `chmod g-s`. Change these three bits on the host instead.

A Fixed view does not have this restriction. Linux checks the caller against the
owner and group that the view shows, and the host then applies its own rules.

The `nosuid` mount option is separate. It stops a program from gaining another
user or group ID through these bits when it runs. It does not change which
`chmod` requests are accepted.

## Start the receiver

The receiver passes directory observations from the host to the module, so that
file watchers in the guest notice host changes. The guest administrator opens
the root of the base mount and gives the open descriptor to the receiver:

```sh
/usr/sbin/xetafs-direct-receiver --admin-fd 3 3< /run/direct/base
```

The descriptor number must be 3 or higher. The receiver first sends an empty
command to the module, then listens on guest port 5012 and prints `READY`.
Supervise it as a normal service, and start a new process after a remount.

Port 5012 belongs to this receiver only. Port 5010 belongs to `xetafsd`, which
serves synchronized shares and is not needed for Direct mounts.

Observations are hints. They give no access and can be lost, so a program that
needs a complete listing must read the directory again.

## Compatibility

Use `fuse.ko`, `cuse.ko` and `virtiofs.ko` from the same kernel build on
both architectures. The Direct patch adds nine `fuse_direct_` exports for
virtiofs. The module checker verifies the imports against the kernel's
symbol versions, including the dependencies of CUSE and virtiofs.

## Tests

[tests/observation-v1.txt](tests/observation-v1.txt) holds 20 byte vectors for
the [observation protocol](PROTOCOL.md): six accepted streams with the exact
local command for each, and 14 rejected streams. The values are examples, not
real file identities. To check them against an independent decoder:

```sh
python3 ../xetafs-sync/scripts/check-build.py vectors tests/observation-v1.txt
```

`cargo test` in `receiver/` tests the receiver's own decoder, sessions and
limits. It does not read these vectors yet. Neither check exercises the kernel
module.
