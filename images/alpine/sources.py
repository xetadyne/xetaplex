#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Collect the Alpine recipes and source files behind every locked package."""

import argparse
import bz2
from functools import partial
import gzip
import hashlib
import io
import json
import lzma
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import tarfile
import tempfile
from urllib.parse import quote
import zlib


# These are the only two services contacted. Recipe URLs are never used.
RECIPES = ("https://gitlab.alpinelinux.org/api/v4/projects/alpine%2Faports/"
           "repository/archive.tar.gz")
DISTFILES = "https://distfiles.alpinelinux.org/distfiles"
BRANCH = "v3.25"

# Both package locks are always required, so neither CPU can be left out.
LOCK_DIR = Path(__file__).resolve().parent / "locks"
LOCKS = {"amd64.json": "x86_64", "arm64.json": "aarch64"}

# Bound compressed recipes, their expansion, source files and their expansion.
RECIPE_SIZE = 8 << 20
RECIPE_EXPANDED = 32 << 20
DISTFILE_SIZE = 512 << 20
DISTFILE_EXPANDED = 4 << 30

# A leaf that is safe both as a cache file name and as a URL path component.
NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9+_.~-]*")
# Conventional names of license and notice texts, but not of program source.
NOTICE = re.compile(r"(?:readme[._-])?(?:copying|copyright|notice|"
                    r"licen[cs](?:e|ing))s?\d*(?:[._-].*)?", re.IGNORECASE)
CODE = {".c", ".go", ".h", ".js", ".py", ".rs", ".sh", ".ts"}
# Failures that affect one source and must not stop work on the others.
ERRORS = (EOFError, OSError, ValueError, lzma.LZMAError, tarfile.TarError,
          zlib.error)


def measure(path, algorithms):
    """Hash a complete file for the lock and for the publisher's checksums."""
    result = {"size": path.stat().st_size}
    for algorithm in algorithms:
        with path.open("rb") as data:
            result[algorithm] = hashlib.file_digest(data, algorithm).hexdigest()
    return result


def download(url, target, limit):
    """Fetch one URL directly, with curl's bounded transient-error retries."""
    result = subprocess.run(
        ["curl", "-qfsS", "--proto", "=https", "--noproxy", "*",
         "--connect-timeout", "30", "--max-time", "900",
         "--max-filesize", str(limit), "--retry", "4",
         "--retry-max-time", "300", "-w", "%{http_code}", "-o", target, url],
        stdout=subprocess.PIPE, text=True, check=False)

    # curl reports success for an unfollowed redirect, so require a plain 200.
    if result.returncode or result.stdout != "200":
        raise ValueError(f"curl exit {result.returncode}, "
                         f"HTTP {result.stdout}: {url}")


def check(path, name, limit, expected):
    """Return a file's measurements if they satisfy every known value."""
    # Add a digest beyond the usual two only if its publisher relies on it.
    actual = measure(path, sorted({"sha256", "sha512"}
                                  | (expected.keys() - {"size"})))
    wrong = [key for key, value in expected.items() if actual[key] != value]
    if actual["size"] > limit or wrong:
        raise ValueError(f"changed or oversized input: {name} "
                         f"({', '.join(wrong) or 'limit'})")
    return actual


def acquire(cache, name, url, limit, online, reviewed, **declared):
    """Reuse a cache entry, or download it when online. Never replace one."""
    # The publisher's declared values win here. A lock that disagrees with
    # them is caught when the whole record is compared.
    if reviewed is not None and name not in reviewed:
        raise ValueError(f"not in the reviewed lock: {name}")
    expected = (reviewed or {}).get(name, {}) | declared

    # Only a complete and checked download may take its final name.
    path = cache / name
    if online and not path.exists():
        path.parent.mkdir(exist_ok=True, parents=True)
        with tempfile.TemporaryDirectory(dir=cache) as work:
            staged = Path(work) / "download"
            download(url, staged, limit)
            actual = check(staged, name, limit, expected)
            staged.replace(path)
            return actual
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"missing or unexpected cache entry: {name}")
    return check(path, name, limit, expected)


def select(locks):
    """Group the packages of both architectures by exact recipe revision."""
    chosen, digests = {}, {}
    for leaf, arch in LOCKS.items():
        data = (locks / leaf).read_bytes()
        digests[leaf] = {"sha256": hashlib.sha256(data).hexdigest()}
        record = json.loads(data)
        if record["arch"] != arch or not record["files"]:
            raise ValueError(f"wrong architecture or empty lock: {leaf}")

        # Every package must name its origin, full commit and license.
        for path, entry in record["files"].items():
            repo, cpu, apk = path.split("/")
            origin, commit = entry["origin"], entry["commit"]
            if (repo not in ("main", "community") or cpu != arch
                    or entry["arch"] not in (arch, "noarch")
                    or apk != f"{entry['package']}-{entry['version']}.apk"
                    or not NAME.fullmatch(origin)
                    or not re.fullmatch(r"[0-9a-f]{40}", commit)
                    or not entry["license"]):
                raise ValueError(f"invalid package entry: {leaf}: {path}")
            packages = chosen.setdefault((repo, origin, commit), {})
            packages[path] = {key: entry[key] for key in
                              ("arch", "license", "sha256", "version")}
    return chosen, digests


def recipe(path, repo, origin, commit):
    """Read a recipe folder into memory without extracting or running it."""
    with gzip.open(path) as stream:
        data = stream.read(RECIPE_EXPANDED + 1)
    if len(data) > RECIPE_EXPANDED:
        raise ValueError(f"recipe expands beyond the limit: {path.name}")

    # The service names the commit and folder in every path. Accept nothing
    # outside that folder, and only links to a neighboring file.
    prefix = f"aports-{commit}-{commit}-{repo}-{origin}/{repo}/{origin}/"
    files = {}
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
        for member in archive:
            if member.isdir() and prefix.startswith(member.name + "/"):
                continue
            leaf = member.name.removeprefix(prefix)
            if (leaf == member.name or leaf in files
                    or {"", ".", ".."} & set(leaf.split("/"))):
                raise ValueError(f"unexpected recipe path: {member.name!r}")
            if member.isreg():
                files[leaf] = archive.extractfile(member).read()
            elif not member.isdir() and not (
                    member.issym() and NAME.fullmatch(member.linkname)):
                raise ValueError(f"unexpected recipe entry: {member.name!r}")
    if "APKBUILD" not in files:
        raise ValueError(f"no APKBUILD in {path.name}")
    return prefix, files


def assigned(text, name):
    """Return the last top-level assignment as unexpanded text, or nothing."""
    found = re.findall(rf"^{name}=(?:\"([^\"]*)\"|'([^']*)'|([^\s\"']*))"
                       r"(?=[\s;]|$)", text, re.MULTILINE)
    return "".join(found[-1]) if found else ""


def checksums(text):
    """Parse the final sha512sums value as literal data, never as shell."""
    result = {}
    for line in assigned(text, "sha512sums").splitlines():
        if not line.strip():
            continue
        match = re.fullmatch(r"([0-9a-f]{128})\s+(\S+)", line.strip())
        if not match or match[2] in result:
            raise ValueError("invalid sha512sums in APKBUILD")
        result[match[2]] = match[1]

    # A recipe may have no inputs, but must not have unchecked ones.
    if not result and assigned(text, "source").strip():
        raise ValueError("APKBUILD has sources without sha512sums")
    return result


def recipe_version(text):
    """Return the version if it is literal. Do not evaluate shell for it."""
    fields = [assigned(text, name) for name in ("pkgver", "pkgrel")]
    if all(re.fullmatch(r"[\w.]+", field) for field in fields):
        return "-r".join(fields)
    return None


def notices(path):
    """Locate license texts by name in a source tar. Skip other formats."""
    match = re.search(r"\.(?:tar\.|t)(gz|xz|bz2)$", path.name)
    if not match:
        return None
    module = {"gz": gzip, "xz": lzma, "bz2": bz2}[match[1]]

    # Stream large archives. Dropping visited members keeps memory constant.
    found = {}
    with (module.open(path) as stream,
          tarfile.open(fileobj=stream, mode="r|", bufsize=1 << 20) as archive):
        while member := archive.next():
            archive.members.clear()
            if member.offset_data + member.size > DISTFILE_EXPANDED:
                raise ValueError(f"source expands too far: {path.name}")
            name = PurePosixPath(member.name)
            if (member.isreg() and name.suffix.lower() not in CODE
                    and (NOTICE.fullmatch(name.name)
                         or name.parent.name.lower() == "licenses")):
                found[member.name] = hashlib.file_digest(
                    archive.extractfile(member), "sha256").hexdigest()
    return found


def gather(cache, key, packages, online, reviewed, files, branch=BRANCH):
    """Collect one recipe folder and every input that its APKBUILD checks."""
    repo, origin, commit = key
    name = f"recipes/{repo}/{origin}-{commit}.tar.gz"
    url = f"{RECIPES}?sha={commit}&path=" + quote(f"{repo}/{origin}", safe="")
    files[name] = acquire(cache, name, url, RECIPE_SIZE, online, reviewed)
    prefix, members = recipe(cache / name, *key)
    text = members["APKBUILD"].decode()

    # The recipe must describe the same release as the packages built from it.
    version = recipe_version(text)
    if version and any(package["version"] != version
                       for package in packages.values()):
        raise ValueError(f"recipe is for another version: {version}")

    # Try every input, so one run reports everything that is missing.
    inputs, texts, failures = {}, {}, []
    for leaf, digest in checksums(text).items():
        if leaf in members:
            inputs[leaf] = "recipe"
            if hashlib.sha512(members[leaf]).hexdigest() != digest:
                failures.append(f"changed recipe file: {leaf}")
            continue
        try:
            if not NAME.fullmatch(leaf):
                raise ValueError("unsafe name")
            item = f"distfiles/{branch}/{leaf}"
            files[item] = acquire(cache, item, f"{DISTFILES}/{branch}/{leaf}",
                                  DISTFILE_SIZE, online, reviewed,
                                  sha512=digest)
            inputs[leaf] = item
            texts[leaf] = notices(cache / item)
        except ERRORS as error:
            failures.append(f"{leaf!r}: {error}")
    if failures:
        raise ValueError("; ".join(failures))
    return {
        "archive": name, "directory": prefix, "inputs": inputs,
        "network_build": "net" in assigned(text, "options").split(),
        "notices": texts, "packages": packages, "recipe_version": version,
    }


def attempt(jobs):
    """Run every labeled job. Return all results or report all failures."""
    results = {}
    for label, job in jobs.items():
        try:
            results[label] = job()
        except ERRORS as error:
            print(f"{label}: {error}", file=sys.stderr)
    failed = len(jobs) - len(results)
    if failed:
        raise SystemExit(f"incomplete: {failed} of {len(jobs)} sources failed")
    return results


def collect(cache, online, reviewed=None):
    """Return a complete record, or fail after trying every source."""
    chosen, digests = select(LOCK_DIR)
    files = {}
    sources = attempt({
        "/".join(key): partial(gather, cache, key, packages, online, reviewed,
                               files)
        for key, packages in sorted(chosen.items())})
    return {"package_locks": digests, "files": files, "sources": sources}


def compare(record, reviewed):
    """Require the derived record and the reviewed lock to be identical."""
    changes = []
    for section in sorted(record.keys() | reviewed.keys()):
        new, old = record.get(section, {}), reviewed.get(section, {})
        changes += [f"{section}: {name}"
                    for name in sorted(new.keys() | old.keys())
                    if new.get(name) != old.get(name)]
    if changes:
        raise SystemExit("differs from the reviewed lock:\n"
                         + "\n".join(changes))


def arguments(description):
    """Return a parser for the arguments that every collector shares."""
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("action", choices=["resolve", "fetch", "verify"])
    parser.add_argument("cache", type=Path)
    parser.add_argument("lock", type=Path)
    return parser


def run(parser, args, collector):
    """Keep proposing a lock separate from replaying a reviewed one."""
    cache = args.cache.resolve()
    if args.action != "verify":
        cache.mkdir(exist_ok=True, parents=True)

    # Verification derives the whole record again from the retained bytes.
    if args.action != "resolve":
        reviewed = json.loads(args.lock.read_text())
        compare(collector(cache, args.action == "fetch", reviewed["files"]),
                reviewed)
        return

    # Reject an existing proposal before spending time on downloads.
    if args.lock.exists():
        parser.error("the proposed lock already exists")
    record = collector(cache, True)
    with args.lock.open("x") as dest:
        json.dump(record, dest, indent=2, sort_keys=True)
        dest.write("\n")

    # Point the reviewer at sources that need more than this collection.
    for label, source in record["sources"].items():
        if source.get("network_build"):
            print(f"review build-time downloads: {label}")
        if not any(source["notices"].values()):
            print(f"review notices, none found by name: {label}")


def main(argv=None):
    """Collect the sources for the package locks of both architectures."""
    parser = arguments(__doc__)
    run(parser, parser.parse_args(argv), collect)


if __name__ == "__main__":
    main()
