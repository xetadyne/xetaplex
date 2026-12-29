# SPDX-License-Identifier: GPL-2.0-only
"""Fetch and verify source inputs for the static utilities embedded in K3s."""

import argparse
import json
from pathlib import Path
import re

import sources


LOCK = Path(__file__).with_name("buildroot.json")
BUILDROOT = "2025.02.18"


def origin(name):
    """Use the exact Buildroot tag, its mirror and the two updated versions."""
    if name == f"buildroot-{BUILDROOT}.tar.gz":
        return ("https://codeload.github.com/buildroot/buildroot/tar.gz/"
                f"refs/tags/{BUILDROOT}")
    if not re.fullmatch(r"[a-z0-9_-]+/[A-Za-z0-9][A-Za-z0-9._-]*", name):
        raise ValueError(f"invalid Buildroot source name: {name}")
    package, file = name.split("/")
    if package == "linux":
        return f"https://cdn.kernel.org/pub/linux/kernel/v6.x/{file}"
    if package in ("libnftnl", "nftables"):
        return f"https://www.netfilter.org/projects/{package}/files/{file}"
    return f"https://sources.buildroot.net/{name}"


def collect(cache, fetch):
    """Bind the utility sources to the recipe, patches and CPU configurations."""
    lock = json.loads(LOCK.read_bytes())
    root = json.loads(sources.PROJECTS.read_bytes())["k3s-io/k3s-root"]
    if root["sha256"] != lock["k3sRoot"]:
        raise ValueError("review Buildroot inputs for the new k3s-root")
    name = f"k3s-root-{root['commit']}.tar.gz"
    sources.project(cache / "projects" / name, root)
    for name, pin in lock["files"].items():
        url = origin(name)
        try:
            sources.acquire(url, cache / "buildroot" / name, pin["size"],
                            lambda path: sources.project(path, pin), fetch)
        except (OSError, ValueError) as error:
            raise ValueError(f"cannot verify {name}: {error}") from error
        pin["url"] = url
    return lock


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("fetch", "verify"))
    parser.add_argument("cache", type=Path)
    args = parser.parse_args()
    print(json.dumps(collect(args.cache, args.mode == "fetch"),
                     indent=2, sort_keys=True))
