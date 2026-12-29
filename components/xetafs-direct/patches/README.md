# Maintaining the Direct kernel patches

Start with the [origin record](../ORIGIN.md). It identifies the Linux tag,
commit and archive digest of the [stock files](../upstream/fs/fuse/).
Keep one stock snapshot here. Use release tags to find older snapshots.

## Read the changes

The [series](series) lists the patches in application order. Each applies
from the root of a Linux source tree, with the usual `a/fs/fuse/` and
`b/fs/fuse/` paths.

1. [Direct mounts and ownership](0001-direct-mounts.patch) adds mount views,
   presents an owner to the guest and preserves the canonical owner on the
   device. Start with `direct.h` and `direct.c`, then see `virtio_fs.c` for
   mount setup and `dir.c` for permission checks.
2. [Directory notifications](0002-directory-notifications.patch) adds the
   observation command on the base mount. Follow `ioctl.c` into
   `direct_notify.c` for validation, cache expiry and file events.

The patches include the original notices in context where relevant. Keep
the stock files and their notices with the patches.

## Prepare an editable copy

Run these examples from `components/xetafs-direct` on a host with Python
3.9 or later and Git. No checkout metadata, network or root access is needed.
Choose a new directory under an existing writable parent.

```sh
python3 scripts/source.py prepare ../linux-work
```

The command checks [upstream.sha256](../upstream.sha256), applies the series
in a temporary directory and checks [module.sha256](../module.sha256).
Only a verified tree appears at the destination. Compare it with the stock
files using `diff -ruN upstream/fs/fuse ../linux-work/fs/fuse`. Exit status 1
means there are differences.

## Change a patch

Edit only the source files under `../linux-work/fs/fuse/`. Keep build products
and editor backups outside that directory. Preserve existing notices and
identify the changes and dates in the files you modify. For example, after
editing the observation handler, run:

```sh
python3 scripts/source.py refresh ../linux-work 0002-directory-notifications.patch
```

Use the exact filename from `series` to replace a patch. To append a separate
fix, supply a new name such as `0003-fix-lookup.patch`. Refresh includes **all**
edits in the supplied tree. Start from a fresh copy for an unrelated change.

Refresh reconstructs the selected patch by applying earlier patches to stock
and undoing later ones on a copy of your edited tree. It replays the result
and compares every file before updating the patch, `series` and
`module.sha256`. If a later patch overlaps the edit, append a focused fix
or reconcile the overlap in a disposable tree. Keep the edited copy until
you have reviewed the diff and checked a fresh preparation.

Update this guide and the [change summary](../ORIGIN.md#changes-by-xetadyne)
as needed. Follow the [build guide](../../xetafs-sync/BUILDING.md) for both
target CPUs and test the affected guest operation.

Run `python3 scripts/test_source.py` after changing the preparation or
refresh commands. It exercises the series in a temporary copy.

## Update Linux

1. Authenticate the new upstream kernel and check the tag, commit and
   signature against the pinned inputs in `kernel/build.py`.
2. Replace `upstream/fs/fuse/` with the complete pristine directory from the
   new revision. Record the revision, archive hashes and any changed file
   counts in [ORIGIN.md](../ORIGIN.md). Set the locale
   before the shell expands the filenames so they sort in byte order.

   ```sh
   (export LC_ALL=C && cd upstream/fs/fuse && sha256sum *) > upstream.sha256
   ```

3. If the stock files did not change, run `prepare` normally. Otherwise copy
   the new `upstream/` to a fresh directory outside any Git checkout. From
   that directory apply the patches in series order using `git apply` and
   the absolute path to each patch. Resolve conflicts there, never
   in the pristine directory. Review the result against the old version,
   including the base versions and dates in the modification notices.
4. Refresh each affected patch against the new base. For overlapping changes,
   adapt the patches in order in a disposable copy, then verify the complete
   series. If no patch edits were needed, regenerate `module.sha256` from
   the reviewed result. Set `work` to the directory containing the patched
   `fs/fuse/` and run this from `components/xetafs-direct`:

   ```sh
   (export LC_ALL=C && cd "${work:?}/fs/fuse" && sha256sum *) > module.sha256
   ```

5. Prepare a fresh tree. Check the release, file inventory, headers, ABI and
   tool inputs in the build scripts and both CPU configurations. Rebuild and test
   the matched set before tagging a release. Record the source tag with the
   distributed artifacts. An older release can be checked out by tag if a
   backport ever becomes necessary.
