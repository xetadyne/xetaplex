#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Install a locked Alpine group in an empty directory on a disposable runner."""

import argparse
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import tempfile

from packages import HERE, PACKAGES, measure


def installed(root):
    """Read the exact installed set, including implicit dependencies."""
    data = (root / "lib/apk/db/installed").read_text()
    result = {}
    for stanza in data.strip().split("\n\n"):
        fields = dict(line.split(":", 1) for line in stanza.splitlines()
                      if line.startswith(("P:", "V:", "A:", "C:")))
        name = fields["P"]
        if name in result:
            raise ValueError(f"duplicate installed package: {name}")
        result[name] = (fields["V"], fields["A"], fields["C"])
    return result


def install(cache, record, group, out):
    """Use native apk on signed local files, never configured repositories."""
    expected = {}
    with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
        root = Path(tmp)
        archive = cache / f"alpine-minirootfs-3.25.1-{record['arch']}.tar.gz"
        subprocess.run(["tar", "--numeric-owner", "-xzf", archive, "-C", root],
                       check=True)
        target = root / "system"
        target.mkdir()
        (root / "repo").mkdir()
        paths = []
        group_files = sorted(record["groups"][group], key=lambda p: Path(p).name)
        for index, name in enumerate(group_files):
            entry = record["files"][name]
            path = root / "repo" / f"{index}.apk"
            shutil.copyfile(cache / name, path)
            if measure(path) != {k: entry[k] for k in ("size", "sha256")}:
                raise ValueError(f"changed package: {name}")
            paths.append(str(path))
            expected[entry["package"]] = (entry["version"], entry["arch"],
                                          entry["checksum"])

        # The keys belong to the authenticated bootstrap. Keep them outside
        # the target filesystem. The new root starts without a package DB.
        # Run apk through the bootstrap loader. apk sets up the package
        # script chroot itself and needs the builder's proc and dev for it.
        loader = root / "lib" / f"ld-musl-{record['arch']}.so.1"
        libs = os.pathsep.join(str(root / path) for path in ("lib", "usr/lib"))
        subprocess.run([loader, "--library-path", libs, root / "sbin/apk",
                        "--no-network", "--no-cache", "--no-progress",
                        "--root", target, "--keys-dir", root / "etc/apk/keys",
                        "--initdb", "add", *paths],
                       env={"PATH": "/sbin:/usr/sbin:/bin:/usr/bin"}, check=True)
        actual = installed(target)
        if expected != actual:
            changed = sorted(k for k in expected.keys() | actual.keys()
                             if expected.get(k) != actual.get(k))
            raise ValueError(f"installed set differs for {group}: {changed}")
        print(f"{group}: {len(actual)} verified packages", flush=True)
        # Keep only the requested top-level names as explicit dependencies.
        world = target / "etc/apk/world"
        world.write_text("".join(name + "\n" for name in PACKAGES[group].split()))
        target.rename(out)


def main():
    """Require isolation before running distribution package scripts."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cache", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("groups", nargs="+", choices=PACKAGES)
    args = parser.parse_args()
    if os.geteuid() or os.readlink("/proc/self/ns/net") == os.readlink("/proc/1/ns/net"):
        parser.error("run with sudo unshare --net on a disposable Linux builder")
    arch = platform.machine()
    cpu = {"aarch64": "arm64", "x86_64": "amd64"}[arch]
    cache = args.cache.resolve(strict=True)
    lock = HERE / "locks" / (cpu + ".json")
    subprocess.run(["python3", "-B", HERE / "packages.py", "verify", cache,
                    lock], check=True)
    record = json.loads(lock.read_text())
    out = args.out.resolve()
    out.mkdir()
    for group in args.groups:
        install(cache, record, group, out / group)


if __name__ == "__main__":
    main()
