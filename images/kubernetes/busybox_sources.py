#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Retain the glibc BusyBox helper sources for both air-gap collections."""

import argparse
import json
from pathlib import Path
import re
import sys

# Use the Debian collector and its checked archive cache, including in -I mode.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import layer_sources  # noqa: E402


LOCK = Path(__file__).with_name("busybox.json")
GIT = "https://raw.githubusercontent.com/docker-library/busybox"


def revisions(reports, images):
    """Match the single-layer helper in each report to its build instructions."""
    result = {}
    for cpu in ("amd64", "arm64"):
        report = json.loads((reports / f"k3s-{cpu}.json").read_bytes())
        pin = images[cpu]
        digest = "sha256:" + pin["layerSha256"]
        layers = [i["layers"] for i in report["images"]
                  if i["name"].endswith("/mirrored-library-busybox:1.38.0")]
        if (report["cpu"] != cpu or layers != [[digest]]
                or digest not in report["layers"]):
            raise ValueError(f"review the BusyBox layer for {cpu}")
        revision = pin["revision"]
        if not re.fullmatch(r"[a-f0-9]{40}", revision):
            raise ValueError("invalid source revision")
        result[cpu] = revision
    return result


def collect(cache, reports, online):
    """Use only text recipes, source archives and the Debian source record."""
    pins = json.loads(LOCK.read_bytes())
    commit = revisions(reports, pins["images"])
    # Both commits have identical patch, license and build script blobs.
    common = f"{GIT}/{commit['amd64']}"
    urls = {
        "LICENSE": f"{common}/LICENSE",
        "no-cbq.patch": f"{common}/.patches/no-cbq.patch",
        "build.sh": f"{common}/build.sh",
        "2026.08": "https://codeload.github.com/buildroot/buildroot/tar.gz/refs/tags/2026.08",
        "busybox-1.38.0.tar.bz2": "https://busybox.net/downloads/busybox-1.38.0.tar.bz2",
    }
    for rev in commit.values():
        urls[f"{rev}.builder"] = f"{GIT}/{rev}/latest/glibc/Dockerfile.builder"

    files = {}
    for name, url in urls.items():
        files[name] = layer_sources.sources.acquire(
            cache, name, url, 16 << 20, online, pins["files"])
    libc = layer_sources.debian(cache, "glibc", "2.41-12+deb13u4",
                                online, pins["files"], files)
    if files != pins["files"]:
        raise ValueError("BusyBox sources differ from the reviewed selection")
    return dict(pins, glibc=libc, urls=urls)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("fetch", "verify"))
    parser.add_argument("reports", type=Path)
    parser.add_argument("cache", type=Path)
    args = parser.parse_args()
    print(json.dumps(collect(args.cache, args.reports, args.mode == "fetch"),
                     sort_keys=True, indent=2))
