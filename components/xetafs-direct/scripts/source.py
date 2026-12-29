#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Prepare the Direct sources offline or refresh a patch from an edited tree."""

import argparse
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile


# Resolve the inputs next to the script, including in a source archive.
ROOT = Path(__file__).resolve().parents[1]
PATCHES = ROOT / "patches"
UPSTREAM = ROOT / "upstream"
FUSE = Path("fs/fuse")
PATCH_NAME = re.compile(r"[0-9]{4}-[a-z0-9-]+\.patch")


def manifest(tree):
    """Hash the flat source directory in the order expected by sha256sum."""
    directory = tree / FUSE
    if (tree.is_symlink() or (tree / "fs").is_symlink() or directory.is_symlink()
            or set(tree.iterdir()) != {tree / "fs"}
            or set((tree / "fs").iterdir()) != {directory}):
        raise ValueError(f"expected only fs/fuse under {tree}")
    rows = []
    for path in sorted(directory.iterdir()):
        if path.is_symlink() or not path.is_file() or not re.fullmatch(
            r"Kconfig|Makefile|[a-zA-Z0-9_]+\.[ch]", path.name
        ):
            raise ValueError(f"unexpected source entry: {path}")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        rows.append(f"{digest}  {path.name}\n")
    if not rows:
        raise ValueError(f"empty source directory: {directory}")
    return "".join(rows).encode("ascii")


def series():
    """Reject omitted, repeated or missing patches before applying any."""
    names = (PATCHES / "series").read_text(encoding="ascii").splitlines()
    files = {p.name for p in PATCHES.glob("*.patch")}
    if (not names or any(not PATCH_NAME.fullmatch(n) for n in names)
            or len(set(names)) != len(names) or set(names) != files
            or any((PATCHES / n).is_symlink() for n in names)):
        raise ValueError("patches/series must list each patch exactly once")
    return names


def git(tree, *args):
    """Run Git on temporary files without discovering an enclosing checkout."""
    env = dict(os.environ, LC_ALL="C", GIT_CEILING_DIRECTORIES=str(tree.parent))
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"):
        env.pop(key, None)
    return subprocess.run(["git", *args], cwd=tree, env=env,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def apply(tree, patch, reverse=False):
    """Apply one Linux-rooted diff or stop on the first conflict."""
    flags = ["--reverse"] if reverse else []
    flags += ["--verbose"]
    result = git(tree, "apply", "--whitespace=error-all", *flags, str(patch))
    if result.returncode:
        sys.stderr.buffer.write(result.stderr)
    result.check_returncode()
    if b"offset " in result.stderr:
        raise ValueError(f"refresh shifted hunks in {patch.name}")


def prepare(work, destination, names):
    """Publish a fresh tree only after all files match the build manifest."""
    if destination.exists() or destination.is_symlink():
        raise ValueError(f"destination already exists: {destination}")
    tree = work / "source"
    shutil.copytree(UPSTREAM, tree)
    for name in names:
        apply(tree, PATCHES / name)
    if manifest(tree) != (ROOT / "module.sha256").read_bytes():
        raise ValueError("patched source differs from module.sha256")
    tree.rename(destination)


def refresh(work, edited, names, name):
    """Regenerate one patch, leaving the other patches byte-for-byte intact."""
    if edited.samefile(UPSTREAM):
        raise ValueError("refresh requires an edited copy, not the stock tree")
    if not PATCH_NAME.fullmatch(name):
        raise ValueError("use a patch name such as 0003-fix-lookup.patch")
    if name not in names:
        names.append(name)
    index = names.index(name)
    expected = manifest(edited)
    stock = {p.name for p in (UPSTREAM / FUSE).iterdir()}
    if stock - {p.name for p in (edited / FUSE).iterdir()}:
        raise ValueError("edited tree is missing upstream files")

    # Reconstruct the two sides of the chosen patch around the user's edits.
    before, after = work / "a", work / "b"
    shutil.copytree(UPSTREAM, before)
    shutil.copytree(edited, after)
    for earlier in names[:index]:
        apply(before, PATCHES / earlier)
    for later in reversed(names[index + 1:]):
        apply(after, PATCHES / later, reverse=True)

    # Use normal Linux paths so that git apply also works in a kernel tree.
    result = git(work, "diff", "--no-index", "--no-prefix", "--no-renames",
                 "--no-color", "--no-ext-diff", "--no-textconv", "--full-index",
                 "--diff-algorithm=myers", "--unified=3", "a/fs/fuse", "b/fs/fuse")
    if result.returncode != 1 or not result.stdout:
        raise ValueError("expected a nonempty source diff")
    patch = work / name
    # With --no-prefix Git prints b/ on both sides of a new file header.
    diff = re.sub(rb"^diff --git b/(fs/fuse/[^ \n]+) b/\1$",
                  rb"diff --git a/\1 b/\1", result.stdout, flags=re.MULTILINE)
    patch.write_bytes(diff)

    # Replay before writing anything tracked. A later patch may overlap an edit.
    apply(before, patch)
    for later in names[index + 1:]:
        apply(before, PATCHES / later)
    if manifest(before) != expected:
        raise ValueError("refreshed series does not reproduce the edited tree")
    (PATCHES / name).write_bytes(diff)
    (PATCHES / "series").write_bytes("".join(n + "\n" for n in names).encode())
    (ROOT / "module.sha256").write_bytes(expected)


def main():
    """Use a temporary sibling so that a verified tree can be moved in place."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("prepare", help="create a new Linux source subset")
    build.add_argument("tree", type=Path)
    update = commands.add_parser("refresh", help="replace or append one patch")
    update.add_argument("tree", type=Path, help="edited tree from prepare")
    update.add_argument("patch", help="filename in patches/series or a new name")
    args = parser.parse_args()

    # Both modes need the original, unmodified Linux sources.
    if manifest(UPSTREAM) != (ROOT / "upstream.sha256").read_bytes():
        raise ValueError("stock source differs from upstream.sha256")
    names = series()
    parent = args.tree.absolute().parent.resolve()
    with tempfile.TemporaryDirectory(dir=parent) as tmp:
        if args.command == "prepare":
            prepare(Path(tmp), args.tree, names)
        else:
            refresh(Path(tmp), args.tree, names, args.patch)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        sys.exit(f"source: {error}")
