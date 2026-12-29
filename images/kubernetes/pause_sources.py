#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Collect sources for the static Linux pause process in both K3s images."""

import argparse
import json
from pathlib import Path
import sys

# Import the shared Debian source verifier from an isolated invocation.
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import layer_sources  # noqa: E402
import rebuild_pause  # noqa: E402


def collect(reports, cache, online):
    """Verify the layer identities, original recipe and Debian inputs."""
    layers = {}
    for cpu in rebuild_pause.TRIPLES:
        report = json.loads((reports / f"k3s-{cpu}.json").read_bytes())
        rebuild_pause.expected(report, cpu)
        layer, = [item["layers"][0] for item in report["images"]
                  if item["name"].endswith("/mirrored-pause:3.10.2")]
        layers[cpu] = layer

    pins = json.loads((HERE / "pause.json").read_bytes())
    files, sources = {}, {}
    base = ("https://raw.githubusercontent.com/kubernetes/kubernetes/"
            f"{rebuild_pause.REVISION}/")
    for leaf in ("LICENSE", "build/pause/Makefile", "build/pause/linux/pause.c",
                 "build/build-image/cross/VERSION"):
        files[leaf] = layer_sources.sources.acquire(
            cache, leaf, base + leaf, 65536, online, pins["files"])
    program = files["build/pause/linux/pause.c"]
    if any(program[key] != value for key, value in rebuild_pause.PIN.items()):
        raise ValueError("pause source does not match the rebuild")

    # The Debian cross toolchain packages refer to earlier glibc and UAPI
    # source releases than the native AMD64 packages.
    for package in pins["sources"]:
        name, version = package.split("_")
        sources[package] = layer_sources.debian(
            cache, name, version, online, pins["files"], files)
    if pins != {"files": files, "sources": sources}:
        raise ValueError("pause sources differ from the lock")
    return layers


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("fetch", "verify"))
    parser.add_argument("reports", type=Path)
    parser.add_argument("cache", type=Path)
    args = parser.parse_args()
    print(json.dumps(collect(args.reports, args.cache, args.mode == "fetch"),
                     indent=2))
