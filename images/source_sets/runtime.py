#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Collect the Alpine build inputs that do not appear as installed packages."""

import argparse
import json
from pathlib import Path
import sys

# The package collector verifies upstream distfile and recipe digests.
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "alpine"))
import sources  # noqa: E402


# Use the corresponding BusyBox branch for each of the two distributions.
BRANCHES = {"alpine": "v3.25", "kubernetes": "v3.24"}

# Use upstream for the shared Go archives and alternative sources for
# the two older tarballs missing from the distribution mirror.
# Never read destinations from a downloaded recipe.
ORIGINS = {
    "distfiles/v3.25/go1.27.4.src.tar.gz":
        "https://dl.google.com/go/go1.27.4.src.tar.gz",
    "distfiles/v3.25/go1.27.5.src.tar.gz":
        "https://dl.google.com/go/go1.27.5.src.tar.gz",
    "distfiles/v3.24/skalibs-2.14.5.0.tar.gz":
        "https://skarnet.org/software/skalibs/skalibs-2.14.5.0.tar.gz",
    "distfiles/v3.25/musl-1.2.5.tar.gz":
        "https://deb.debian.org/debian/pool/main/m/musl/musl_1.2.5.orig.tar.gz",
}


def collect(name, cache, online):
    """Replay the additional aports inputs at each consumer's source commit."""
    lock = json.loads((HERE / name / "runtime.json").read_bytes())
    files = {}
    for path, url in ORIGINS.items():
        if path in lock["files"]:
            sources.acquire(cache, path, url, sources.DISTFILE_SIZE,
                            online, lock["files"])

    # The shared verifier reads the literal checksums, including those for
    # patches in the recipe itself. No Alpine build script runs here.
    for key, expected in lock["sources"].items():
        record = sources.gather(cache, key.split("/"), {}, online, lock["files"],
                                files, BRANCHES[name])
        # These are build inputs only. The assembler obtains notices from
        # the original archives, without a second list in this lock.
        del record["packages"], record["notices"]
        if record != expected:
            raise ValueError(f"{key}: runtime recipe changed")
    if files != lock["files"]:
        raise ValueError(f"{name}: runtime file list changed")

    # Preserve the source notices and supplement them with standard texts.
    terms = json.loads((HERE / "terms.json").read_bytes())
    for leaf, pin in terms.items():
        sources.acquire(cache / "terms", leaf, pin["url"], pin["size"],
                        online, None, size=pin["size"], sha256=pin["sha256"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("fetch", "verify"))
    parser.add_argument("name", choices=BRANCHES)
    parser.add_argument("cache", type=Path)
    args = parser.parse_args()
    collect(args.name, args.cache, args.mode == "fetch")
