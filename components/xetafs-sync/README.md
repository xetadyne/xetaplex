# xetafs Synchronized

xetafs Synchronized presents replica directories and local data volumes
through a Linux stacking filesystem. The kernel module implements fixed
or dynamic ownership and exclusive-create arbitration. The separate
xetafsd executable configures the mounts and exchanges arbitration
messages with a host broker. See [PROTOCOL.md](PROTOCOL.md) for the
interfaces and [the frame corpus](tests/guest-link-v1.jsonl) for examples.
The [architecture overview](../../ARCHITECTURE.md) shows how the parts
connect.

## Scope

The [kernel build](BUILDING.md) produces Linux 7.3.11-xetaplex.2 and the
matching xetafs module on each supported CPU.

The lower directory is local guest storage, such as an ext4 replica or
data volume. Both fixed and dynamic ownership use the same lower I/O
path. File access is checked through the presentation, while the guest
mount administrator supplies the credentials used for backing I/O.
The host broker must validate its own grants. Guest names and IDs do not
authorize a host operation.

Obtain the Rust toolchain, target libraries, locked
crates and index separately. Cargo.lock pins the bridge dependencies.
The [build guide](bins/xetafsd/BUILD.md) describes its tool requirements.
A working guest, matching kernel, initramfs, mounted
lower storage and guest administration privileges are separate inputs.

## Module

Keep [module/PROVENANCE](module/PROVENANCE) with the Ubuntu shiftfs-derived
source. It records the origin, credits, modification dates and changes.
A mount's ownership, canonical storage owner, lock root and lock patterns
are fixed for its lifetime.

Build the module with the matching [kernel](BUILDING.md). Install the
resulting `xetafs.ko` under `/lib/modules/$(uname -r)/extra/` in the guest.
The bridge loads the selected module if needed. Never force a mismatched
module to load.

## Guest bridge

Use the standalone [crate instructions](bins/xetafsd/BUILD.md) and its
Cargo.lock. Keep tests/guest-link-v1.jsonl in its relative position.
From bins/xetafsd, `cargo test --locked` on Linux covers the full guest
suite. Other development hosts cover only the platform-independent
subset. The host can use the same corpus for its own implementation.

Only lock-enabled presentations register with the device and start a
listener on guest port 5010. A presentation is lock-enabled when its
options contain both `lockroot` and `lockpaths`. `lockroot` names one
directory directly below the mount root, and names outside it stay local.
The bridge serializes no lower file I/O. It forwards a reservation,
delivers a verdict and later reports the actual lower create outcome.
Matching O_EXCL opens and explicit VFS create operations consult the
broker. An ordinary O_CREAT open without
O_EXCL stays local, including a lock-pattern name. A lost connection or
local deadline permits local creation as described in
[arbitration](protocols/arbitration.md).

## Minimal guest check

Use a disposable guest with the matching kernel and required
drivers. Prepare a fresh writable lower directory on tmpfs at
/run/lower and an empty presentation directory at /run/view outside it.
As the guest administrator, save /run/mount.json:

```json
{
  "version": 1,
  "module": "/lib/modules/7.3.11-xetaplex.2/extra/xetafs.ko",
  "mounts": [
    {
      "lower": "/run/lower",
      "mountpoint": "/run/view",
      "readOnly": false,
      "options": "own=fixed:1000:1000,canonical=1000:1000"
    }
  ]
}
```

Check the presentation before writing. This case exercises local stacking
without arbitration:

```sh
set -eu
test "$(uname -r)" = 7.3.11-xetaplex.2
/usr/sbin/xetafsd guest --config /run/mount.json
grep -q ' /run/view xetafs ' /proc/mounts
printf '%s\n' sample > /run/view/example
mv /run/view/example /run/view/renamed
test "$(cat /run/lower/renamed)" = sample
umount /run/view
```

### Required descriptor and workflow checks

Run each case as an ordinary guest user on fresh paths, first on the
lower storage and then through fixed and dynamic presentations. Include
an ext4 synchronized replica and a data volume. Results on tmpfs alone do
not establish their behavior.

- Create a file with O_CREAT | O_EXCL | O_RDWR and mode 0444. Write through
  the creating descriptor, including its duplicate and after unlink or
  replacement. A separate writable open must still fail. Check both
  exclusive and nonexclusive collisions without truncating a winner.
- Run developer Git and editor create, rename and replacement workflows
  on each ownership presentation. Existing descriptors retain the same
  object when its name changes.
- Open a file containing ABC for writing with O_APPEND. Clear append via
  F_SETFL on a duplicate, preserving other flags, seek the original to
  zero and write X. Expect XBC and position 1. With append left enabled,
  expect ABCX and position 4.
- Duplicate an owned directory descriptor opened O_RDONLY | O_DIRECTORY.
  Add O_NONBLOCK on either descriptor and fsync both successfully.
- Duplicate an owned regular file containing abc. Add O_NOATIME and
  O_NONBLOCK together and separately, sync both descriptors, pread abc,
  and pwrite X at zero through the duplicate. Expect Xbc. Restore the
  flags and sync again.

Exercise the broker with matching exclusive lock names, both successful
and failed lower creates, reconnect and local fallback. An outcome
reports lower creation and presentation attachment, not a successful
backing open or completed write.

## Example and data

Run the [standalone broker](examples/README.md) as an ordinary user with
standard input and output. It needs no VM. One mode keeps reserved names in
memory, and another reserves them as files in a dedicated directory.
The arbitration corpus is in tests/guest-link-v1.jsonl.

A source hash identifies bytes, not the location of an archive. A rebuild
also needs retained packages, indexes and tools. Changing the kernel or
compiler requires a new record and fresh verification.

## Licenses

Copyright (c) 2026 xetadyne, LLC for xetadyne’s contributions only.

| Material | License |
| --- | --- |
| Linux module and guest bridge (`module/` and `bins/xetafsd/`), component build instructions including this README, scripts in `scripts/` | [GPL-2.0-only](COPYING) |
| Repository overview, `PROTOCOL.md`, specifications in `protocols/`, independent examples in `examples/` and arbitration vectors in `tests/guest-link-v1.jsonl` | [MIT](LICENSE-MIT) |

Keep the module's [provenance and modification dates](module/PROVENANCE)
with the source. Include both license texts and the arbitration vectors
when copying the complete source tree. Third-party materials retain their
own terms and notices. An input record identifies external packages and
does not change their licenses. The [license manifest](../../LICENSES.md)
lists both components and their external dependencies.
