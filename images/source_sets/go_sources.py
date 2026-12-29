#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Collect the Go sources linked into Alpine and Kubernetes programs."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zlib


HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from assemble import load  # noqa: E402


def data_member(file):
    """Skip the signature and control gzip members of a locked v2 APK."""
    for _ in range(2):
        decoder = zlib.decompressobj(31)
        decoder.decompress(file.read(2 << 20), 8 << 20)
        if not decoder.eof:
            raise ValueError("invalid APK header")
        file.seek(-len(decoder.unused_data), 1)


def programs(path, pin, name, temporary):
    """Inspect executable metadata without running or installing the package."""
    with path.open("rb") as source:
        if hashlib.file_digest(source, "sha256").hexdigest() != pin["sha256"]:
            raise ValueError(f"APK digest mismatch: {name}")
        source.seek(0)
        data_member(source)
        with tarfile.open(fileobj=source, mode="r|gz") as archive:
            for item in archive:
                if not item.isfile():
                    continue
                stream = archive.extractfile(item)
                if stream.read(4) != b"\x7fELF":
                    continue

                # Read only the ELF payload. Never use archive paths locally.
                with temporary.open("wb") as out:
                    out.write(b"\x7fELF")
                    shutil.copyfileobj(stream, out)
                info = json.loads(subprocess.check_output(
                    ["go", "version", "-m", "-json", str(temporary)],
                    env=dict(os.environ, GOPROXY="off", GOTOOLCHAIN="local")))
                yield item.name, info


def alpine(cache):
    """Bind the Go component list to the reviewed native package selections."""
    records = {}
    with tempfile.TemporaryDirectory() as directory:
        for cpu in ("amd64", "arm64"):
            path = HERE.parent / "alpine/locks" / f"{cpu}.json"
            lock = json.loads(path.read_bytes())
            for name in lock["groups"]["container"]:
                pin = lock["files"][name]
                if pin["origin"] not in ("containerd", "docker", "runc",
                                         "docker-cli-buildx", "docker-cli-compose"):
                    continue
                for leaf, info in programs(cache / name, pin, name,
                                           Path(directory) / "program"):
                    modules, vendor = [], []
                    for dep in info.get("Deps") or []:
                        selected = dep.get("Replace") or dep
                        pair = [selected["Path"], selected["Version"]]
                        if selected.get("Sum"):
                            modules.append([*pair, selected["Sum"]])
                        else:
                            vendor.append(pair)
                    records[f"{cpu}/{leaf}"] = {
                        "package": name, "sha256": pin["sha256"],
                        "go": info["GoVersion"], "modules": modules,
                        "vendor": vendor,
                    }
    return records


def linked(records):
    """Deduplicate the source archives and reject inconsistent module sums."""
    modules = {}
    for program in records.values():
        for name, version, value in program["modules"]:
            if modules.setdefault((name, version), value) != value:
                raise ValueError(f"conflicting module sums for {name}@{version}")
    return sorted((*pair, value) for pair, value in modules.items())


def collect(cache, fetch):
    """Use the Go project's source releases and content-checked module proxy."""
    helper = load("images/kubernetes/sources.py")
    tools = json.loads((HERE / "toolchains.json").read_bytes())
    for version, pin in tools.items():
        name = f"{version}.src.tar.gz"
        helper.acquire("https://dl.google.com/go/" + name, cache / name,
                       pin["size"], lambda p: helper.project(p, pin), fetch)

    # Reuse the same Go h1 verifier as the K3s collector.
    records = json.loads((HERE / "alpine-go.json").read_bytes())
    with ThreadPoolExecutor(max_workers=3) as pool:
        return list(pool.map(lambda item: helper.module(
            cache / "modules", item, fetch), linked(records)))


def main():
    """Keep new inventories separate from routine acquisition and verification."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("inventory", "fetch", "verify"))
    parser.add_argument("cache", type=Path)
    args = parser.parse_args()
    if args.action == "inventory":
        output = alpine(args.cache)
    else:
        output = collect(args.cache, args.action == "fetch")
    print(json.dumps(output, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
