#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Collect the source inputs of the two programs in the early userspace."""

import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tarfile
import tempfile
import tomllib


ROOT = Path(__file__).resolve().parents[1]
PROGRAMS = {
    "xetafsd": "components/xetafs-sync/bins/xetafsd",
    "xetafs-direct-receiver": "components/xetafs-direct/receiver",
}
# Rust's full distribution includes its standard library, vendored crates,
# LLVM libunwind, and the musl build script and security patches. The latter
# apply on top of the patch directory in this exact cross-toolchain tree.
CROSS = "3635262e4524c991552789af6f36211a335a77b3"
RUST_VERSION = "1.100.1"
# Include the licenses of the statically linked standard library, even
# for crates also compiled at a different version by the guest packages.
RUST_NOTICES = [
    "LICENSE-MIT",
    "COPYRIGHT",
    "library/backtrace/LICENSE-MIT",
    "library/compiler-builtins/LICENSE.txt",
    "library/compiler-builtins/libm/LICENSE.txt",
    "library/stdarch/LICENSE-MIT",
    "library/vendor/addr2line-0.27.1/LICENSE-MIT",
    "library/vendor/adler2-2.0.1/LICENSE-MIT",
    "library/vendor/cfg-if-1.0.4/LICENSE-MIT",
    "library/vendor/gimli-0.34.0/LICENSE-MIT",
    "library/vendor/hashbrown-0.17.1/LICENSE-MIT",
    "library/vendor/libc-0.2.189/LICENSE-MIT",
    "library/vendor/memchr-2.8.3/LICENSE-MIT",
    "library/vendor/miniz_oxide-0.9.1/LICENSE-MIT.md",
    "library/vendor/object-0.39.1/LICENSE-MIT",
    "library/vendor/rustc-demangle-0.1.28/LICENSE-MIT",
    "src/llvm-project/compiler-rt/LICENSE.TXT",
    "src/llvm-project/libunwind/LICENSE.TXT",
]
RUNTIME = {
    f"rustc-{RUST_VERSION}-src.tar.xz": (
        f"https://static.rust-lang.org/dist/2026-11-27/rustc-{RUST_VERSION}-src.tar.xz",
        "0478d9d8c0e462dfc51bc277c77dab80de8f93d83a39ad8f258bf92e6678a5ad",
        RUST_NOTICES,
    ),
    "musl-cross-make.tar.gz": (
        f"https://codeload.github.com/richfelker/musl-cross-make/tar.gz/{CROSS}",
        "60bed670d689d5c2164020960df36b80189dc5617e9763e023672f98a99d567e",
        ["COPYRIGHT"],
    ),
    "musl-1.2.5.tar.gz": (
        "https://deb.debian.org/debian/pool/main/m/musl/musl_1.2.5.orig.tar.gz",
        "a9a118bbe84d8764da0ea0d28b3ab3fae8477fc7e4085d90102b8596fc7c75e4",
        ["COPYRIGHT"],
    ),
}


def verify(path, expected):
    """Check every archive before reading members, even for an existing cache."""
    with path.open("rb") as source:
        if hashlib.file_digest(source, "sha256").hexdigest() != expected:
            raise ValueError(f"wrong source checksum: {path.name}")


def source(cache, name, url, digest, online):
    """Use one pinned origin and never execute downloaded code."""
    target = cache / name
    if not target.exists() and online:
        cache.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=cache) as directory:
            part = Path(directory) / "source"
            subprocess.run([
                "curl", "-qfsS", "--proto", "=https", "--noproxy", "*",
                "--retry", "2", "--connect-timeout", "15", "--max-time", "900",
                "--max-filesize", str(300 << 20), "-o", str(part), url,
            ], check=True)
            verify(part, digest)
            part.replace(target)
    verify(target, digest)
    return {"sha256": digest, "size": target.stat().st_size, "url": url}


def notices(path, required):
    """Locate the notices relative to the single top-level archive directory."""
    found = {}
    with tarfile.open(path, "r|*") as archive:
        for member in archive:
            relative = member.name.partition("/")[2]
            if relative in required and member.isfile() and member.size:
                found[relative] = member.name
                if len(found) == len(required):
                    return [found[name] for name in required]
    raise ValueError(f"missing notices in {path.name}: {set(required) - found.keys()}")


def crates():
    """Associate each exact registry archive with the programs that use it."""
    records = {}
    for program, folder in PROGRAMS.items():
        lock = tomllib.loads((ROOT / folder / "Cargo.lock").read_text())
        for package in lock["package"]:
            name, version = package["name"], package["version"]
            if name == program and "source" not in package:
                continue
            if (package.get("source") != "registry+https://github.com/rust-lang/crates.io-index"
                    or not re.fullmatch(r"[A-Za-z0-9_-]+", name)
                    or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version)):
                raise ValueError(f"review new dependency: {name}")
            file = f"{name}-{version}.crate"
            users, checksum = records.setdefault(file, ([], package["checksum"]))
            if checksum != package["checksum"]:
                raise ValueError(f"conflicting locks for {file}")
            users.append(program)
    return records


def collect(cache, online):
    """Index locked source archives and the notices that accompany them."""
    script = (ROOT / "images/programs.sh").read_text()
    versions = re.findall(r"^export RUSTUP_TOOLCHAIN=(.*)$", script, re.M)
    if versions != [RUST_VERSION]:
        raise ValueError("review runtime sources for the new Rust toolchain")

    files = {}
    for name, (url, digest, texts) in RUNTIME.items():
        record = source(cache, name, url, digest, online)
        record["programs"] = list(PROGRAMS)
        record["notices"] = notices(cache / name, texts)
        files[name] = record

    for file, (users, digest) in crates().items():
        name = file.rsplit("-", 1)[0]
        url = f"https://static.crates.io/crates/{name}/{file}"
        record = source(cache, file, url, digest, online)
        record["programs"] = users
        texts = ["LICENSE-MIT"]
        if name == "unicode-ident":
            texts.append("LICENSE-UNICODE")
        record["notices"] = notices(cache / file, texts)
        files[file] = record
    return files


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("fetch", "verify"))
    parser.add_argument("cache", type=Path)
    args = parser.parse_args()
    print(json.dumps(collect(args.cache, args.action == "fetch"), indent=2,
                     sort_keys=True))
