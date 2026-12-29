#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Resolve the K3s utility configuration without downloading any packages."""

import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile

# Isolated Python does not search the directory of this script.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import root_compare  # noqa: E402
import root_sources  # noqa: E402
import sources  # noqa: E402


def config_filter(member, folder):
    """Omit the absolute OpenRC target link, unused during configuration."""
    path = member.name.partition("/")[2]
    if member.issym() and path == (
            "package/skeleton-init-openrc/skeleton/etc/runlevels/default/sysv-rcs"):
        return None
    return tarfile.data_filter(member, folder)


def unpack(archive, folder, pin):
    """Verify one pinned archive and extract its single top-level tree."""
    sources.project(archive, pin)
    with tarfile.open(archive) as data:
        data.extractall(folder, filter=config_filter)
    tree, = folder.iterdir()
    return tree


def resolve(cpu, cache, output, online, report=None):
    """Apply the K3s overrides, then record the resolved Buildroot inputs."""
    lock = json.loads(root_sources.LOCK.read_bytes())
    recipe = json.loads(sources.PROJECTS.read_bytes())["k3s-io/k3s-root"]
    if recipe["sha256"] != lock["k3sRoot"]:
        raise ValueError("unreviewed k3s-root tree")

    # Use the same two files as the full collector. No package URL from
    # the resulting make report is ever used to acquire sources.
    name = f"buildroot-{root_sources.BUILDROOT}.tar.gz"
    pin = lock["files"][name]
    base = cache / "buildroot" / name
    revision = recipe["commit"]
    root = cache / "projects" / f"k3s-root-{revision}.tar.gz"
    if online:
        sources.acquire(root_sources.origin(name), base, pin["size"],
                        lambda p: sources.project(p, pin), True)
        url = f"https://codeload.github.com/k3s-io/k3s-root/tar.gz/{revision}"
        sources.acquire(url, root, recipe["size"],
                        lambda p: sources.project(p, recipe), True)

    # A rebuild reads only the locked cache. The usual report needs no
    # package sources and does not enter this path.
    if report:
        root_sources.collect(cache, False)

    # Follow scripts/patch in an isolated tree instead of writing under
    # /usr/src. Both the package overrides and the patch order matter.
    with tempfile.TemporaryDirectory() as tmp:
        tree = unpack(base, Path(tmp) / "base", pin)
        overlay = unpack(root, Path(tmp) / "overlay", recipe)
        shutil.copytree(overlay / "package", tree / "package", dirs_exist_ok=True)
        for patch in sorted((overlay / "patches").glob("*.patch")):
            subprocess.run(["patch", "--batch", "--forward", "-p1", "-i", patch],
                           check=True, cwd=tree)
        config = tree / ".config"
        defaults = overlay / "buildroot"
        config.write_bytes((defaults / f"{cpu}config").read_bytes()
                           + (defaults / "config").read_bytes())

        # Configuration compiles only a local helper. Distinguish
        # the target packages from tools used on the build machine.
        subprocess.run(["make", "-s", "olddefconfig"], cwd=tree, check=True)
        info = json.loads(subprocess.check_output(
            ["make", "-s", "show-info"], cwd=tree))
        packages = {}
        for package, fields in sorted(info.items()):
            if fields.get("virtual") or fields["type"] == "rootfs":
                continue
            packages[package] = {
                "type": fields["type"],
                "version": fields["version"],
                "licenses": fields["licenses"],
                "files": [entry["source"] for entry in fields["downloads"]],
            }
        if not {"busybox", "iproute2", "nftables"} <= packages.keys():
            raise ValueError("missing K3s utilities")
        output.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(config, output / f"buildroot-{cpu}.config")
        (output / f"buildroot-{cpu}.json").write_text(
            json.dumps(packages, indent=2) + "\n", encoding="utf-8")

        if report:
            root_compare.rebuild(tree, overlay, cache, info, lock["files"],
                                 report, cpu, output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cpu", choices=("amd64", "arm64"))
    parser.add_argument("cache", type=Path)
    parser.add_argument("out", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--fetch", action="store_true")
    mode.add_argument("--rebuild", type=Path, metavar="EXECUTABLE_REPORT")
    args = parser.parse_args()
    resolve(args.cpu, args.cache, args.out, args.fetch, args.rebuild)
