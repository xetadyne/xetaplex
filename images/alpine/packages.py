#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Resolve and lock Alpine on native Linux, then replay without the network."""

import argparse
import base64
import hashlib
import io
import json
from pathlib import Path
import platform
import re
import shutil
import subprocess
import tarfile
import tempfile
import zlib


# All binary inputs come directly from the same distribution branch.
BASE = "https://dl-cdn.alpinelinux.org/alpine/v3.25"
HERE = Path(__file__).resolve().parent
REPOS = ("main", "community")
# Use the distribution's native package manager for every dependency decision.
ROOT = "alpine-baselayout alpine-release alpine-keys apk-tools busybox busybox-binsh musl-utils"
PACKAGES = {
    "boot": "busybox busybox-binsh kmod blkid",
    "utility": ("busybox busybox-binsh kmod blkid sfdisk e2fsprogs "
                "e2fsprogs-extra xfsprogs xfsprogs-extra btrfs-progs "
                "btrfs-progs-extra"),
    "container": ROOT + " kmod ca-certificates docker docker-cli-compose",
    "kubernetes": ROOT + " kmod iptables ipset conntrack-tools openssl ca-certificates",
}


def measure(path):
    """Record the complete signed object, including distribution metadata."""
    with path.open("rb") as data:
        return {"size": path.stat().st_size,
                "sha256": hashlib.file_digest(data, "sha256").hexdigest()}


def acquire(cache, name, size, expected=None):
    """Read one reviewed distribution URL into a new or existing cache."""
    path = cache / name
    path.parent.mkdir(exist_ok=True, parents=True)
    if not path.exists():
        with tempfile.TemporaryDirectory(dir=cache) as work:
            staged = Path(work) / "download"
            subprocess.run(["curl", "-qfsS", "--proto", "=https",
                            "--max-time", "180", "--max-filesize", str(size),
                            "-o", staged, BASE + "/" + name], check=True)
            if expected and measure(staged) != expected:
                raise ValueError(f"changed input: {name}")
            staged.replace(path)
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"unexpected cache entry: {name}")
    return measure(path)


def rows(index):
    """Read the signed index after apk has accepted the local repositories."""
    with tarfile.open(index, "r:gz", ignore_zeros=True) as archive:
        member = archive.getmember("APKINDEX")
        if not member.isfile() or member.size > 64 << 20:
            raise ValueError("invalid APKINDEX")
        text = archive.extractfile(member).read().decode()
    result = {}
    for entry in text.strip().split("\n\n"):
        fields = dict(line.split(":", 1) for line in entry.splitlines())
        name = fields["P"] + "-" + fields["V"] + ".apk"
        if name in result:
            raise ValueError(f"ambiguous package: {name}")
        result[name] = fields
    return result


def control(path):
    """Read Alpine v2's signed control member reference without executing it."""
    # v2 has three gzip members. apk verify authenticates the second and the
    # payload digest inside it. Match that same member to the signed index.
    with path.open("rb") as data:
        block = data.read(2 << 20)
    for member in ("signature", "control"):
        decoder = zlib.decompressobj(31)
        content = decoder.decompress(block, 8 << 20)
        if not decoder.eof:
            raise ValueError(f"invalid {member} in {path.name}")
        packed = block[:len(block) - len(decoder.unused_data)]
        block = decoder.unused_data
    digest = "Q1" + base64.b64encode(hashlib.sha1(packed).digest()).decode()

    # Alpine may advertise the native CPU in the index for a noarch APK.
    # Local installation preserves the architecture in the signed control.
    with tarfile.open(fileobj=io.BytesIO(content), mode="r:") as archive:
        info = archive.getmember(".PKGINFO")
        if not info.isfile() or info.size > 1 << 20:
            raise ValueError(f"invalid control metadata: {path.name}")
        fields = archive.extractfile(info).read().decode().splitlines()
    arch, = [field.removeprefix("arch = ") for field in fields
             if field.startswith("arch = ")]
    return digest, arch


def apk(root, *args):
    """Use the verified native apk, without network access or host settings."""
    return subprocess.check_output(
        ["sudo", "-n", "unshare", "--net", "chroot", root, "/sbin/apk",
         "--no-network", "--no-progress", "--repositories-file", "/repositories",
         *args], env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"},
        text=True)


def bootstrap(cache, root, arch):
    """Extract the signed bootstrap into a disposable working directory."""
    subprocess.run(["bash", HERE / "bootstrap.sh", "verify", cache], check=True)
    archive = cache / f"alpine-minirootfs-3.25.1-{arch}.tar.gz"
    subprocess.run(["tar", "--no-same-owner", "-xf", archive, "-C", root],
                   check=True)
    (root / "repositories").write_text("".join(f"/repo/{r}\n" for r in REPOS))
    for repo in REPOS:
        name = f"{repo}/{arch}/APKINDEX.tar.gz"
        target = root / "repo" / name
        target.parent.mkdir(parents=True)
        shutil.copyfile(cache / name, target)


def resolve(cache, arch):
    """Return a proposed lock. Only this command consults current indexes."""
    subprocess.run(["bash", HERE / "bootstrap.sh", "fetch", cache], check=True)
    indexes = {}
    for repo in REPOS:
        name = f"{repo}/{arch}/APKINDEX.tar.gz"
        indexes[name] = acquire(cache, name, 6 << 20)

    # Confirm both indexes against the bootstrap's native signing keys.
    with tempfile.TemporaryDirectory(dir=cache) as work:
        root = Path(work)
        bootstrap(cache, root, arch)
        apk(root, "update")
        tables = {repo: rows(cache / repo / arch / "APKINDEX.tar.gz")
                  for repo in REPOS}
        files, groups = {}, {}
        for kind, requested in PACKAGES.items():
            urls = apk(root, "fetch", "--simulate", "--url", "--recursive",
                       *requested.split())
            group = []
            for url in sorted(urls.splitlines()):
                match = re.fullmatch(
                    rf"(?:file://)?/repo/(main|community)/{arch}/"
                    r"([a-zA-Z0-9+_.~-]+\.apk)", url)
                if not match:
                    raise ValueError(f"unexpected solver output: {url!r}")
                repo, leaf = match.groups()
                name = f"{repo}/{arch}/{leaf}"
                group.append(name)
                if name in files:
                    continue
                row = tables[repo][leaf]
                if row["A"] not in (arch, "noarch"):
                    raise ValueError(f"wrong CPU: {name}")
                size = int(row["S"])
                info = acquire(cache, name, size)
                checksum, package_arch = control(cache / name)
                if (info["size"] != size or checksum != row["C"]
                        or package_arch not in (arch, "noarch")):
                    raise ValueError(f"package differs from signed index: {name}")
                shutil.copyfile(cache / name, root / "repo" / name)
                files[name] = info | {
                    "package": row["P"], "version": row["V"],
                    "arch": package_arch, "origin": row.get("o", row["P"]),
                    "commit": row["c"], "license": row["L"],
                    "checksum": row["C"],
                }
            if not group or len(group) != len(set(group)):
                raise ValueError(f"invalid closure for {kind}")
            apk(root, "verify", *["/repo/" + item for item in group])
            groups[kind] = group
    return {"arch": arch, "indexes": indexes, "files": files, "groups": groups}


def main():
    """Never update reviewed selections as a side effect of a build."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["resolve", "fetch", "verify"])
    parser.add_argument("cache", type=Path)
    parser.add_argument("lock", type=Path)
    args = parser.parse_args()
    arch = platform.machine()
    if platform.system() != "Linux" or arch not in ("aarch64", "x86_64"):
        parser.error("use native 64-bit x86 or ARM Linux")
    cache = args.cache.resolve()
    if args.action == "resolve":
        cache.mkdir(parents=True)
        record = resolve(cache, arch)
        with args.lock.open("x") as dest:
            json.dump(record, dest, indent=2, sort_keys=True)
            dest.write("\n")
        return

    # Replay a reviewed selection. An expired CDN input needs a retained copy.
    record = json.loads(args.lock.read_text())
    if record["arch"] != arch or set(record["groups"]) != set(PACKAGES):
        parser.error("wrong lock for architecture or image set")
    subprocess.run(["bash", HERE / "bootstrap.sh", args.action, cache], check=True)
    # Indexes describe the original solve. Install the exact signed package
    # files by path so replay never needs a moving distribution index.
    for name, entry in record["files"].items():
        if not re.fullmatch(rf"(main|community)/{arch}/"
                            r"[a-zA-Z0-9+_.~-]+\.apk", name):
            parser.error("invalid input name")
        expected = {key: entry[key] for key in ("size", "sha256")}
        if args.action == "fetch":
            acquire(cache, name, entry["size"], expected)
        if measure(cache / name) != expected:
            raise ValueError(f"changed input: {name}")


if __name__ == "__main__":
    main()
