#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Collect pinned projects and Go module source archives without executing them."""

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import re
import tempfile
import urllib.parse
import urllib.request
import zipfile


# Go's module size limit applies to the compressed and expanded archive.
MAX_ZIP = 500 << 20
PROJECTS = Path(__file__).with_name("projects.json")


class SourceRedirect(urllib.request.HTTPRedirectHandler):
    """Only the Go module proxy may redirect, to its own object storage."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        """Reject other locations before making a second request."""
        target = urllib.parse.urlsplit(newurl)
        if (req.host != "proxy.golang.org" or target.scheme != "https"
                or target.netloc != "storage.googleapis.com"
                or not target.path.startswith("/proxy-golang-org-prod/")):
            raise ValueError("unexpected source redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def acquire(url, path, maximum, check, fetch):
    """Verify previously cached files and install only checked downloads."""
    if path.exists() or not fetch:
        check(path)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                        SourceRedirect())
    # A single stalled mirror read should not discard the entire source set.
    # Start again with an empty file. Never retry an integrity failure.
    with tempfile.TemporaryDirectory(dir=path.parent) as directory:
        file = Path(directory) / "download"
        try:
            download(opener, url, file, maximum)
        except TimeoutError:
            file.unlink(missing_ok=True)
            download(opener, url, file, maximum)
        check(file)
        file.replace(path)


def download(opener, url, file, maximum):
    """Stream one bounded response, preserving the reviewed redirect policy."""
    with opener.open(url, timeout=60) as response, file.open("xb") as data:
        if response.status != 200:
            raise ValueError(f"unexpected status {response.status}")
        for chunk in iter(lambda: response.read(1 << 20), b""):
            if data.tell() + len(chunk) > maximum:
                raise ValueError("source exceeds limit")
            data.write(chunk)


def project(path, pin):
    """Authenticate the entire GitHub archive including build instructions."""
    if path.stat().st_size != pin["size"]:
        raise ValueError(f"unexpected project size: {path.name}")
    with path.open("rb") as content:
        if hashlib.file_digest(content, "sha256").hexdigest() != pin["sha256"]:
            raise ValueError(f"unexpected project digest: {path.name}")


def module_hash(path, prefix):
    """Calculate the Go h1 hash over sorted archive names and file contents."""
    if path.stat().st_size > MAX_ZIP:
        raise ValueError("oversize module archive")
    result = hashlib.sha256()
    with zipfile.ZipFile(path) as source:
        records = source.infolist()
        if (not records or sum(r.file_size for r in records) > MAX_ZIP
                or len({r.filename for r in records}) != len(records)):
            raise ValueError("invalid module archive")
        for record in sorted(records, key=lambda item: item.filename):
            name = record.filename
            if not name.startswith(prefix) or "\n" in name:
                raise ValueError("unexpected Go module file name")
            with source.open(record) as data:
                digest = hashlib.file_digest(data, "sha256").hexdigest()
            result.update(f"{digest}  {name}\n".encode())
    return "h1:" + base64.b64encode(result.digest()).decode()


def escape(text):
    """Apply the case escaping used by the Go module proxy."""
    return re.sub("[A-Z]", lambda match: "!" + match[0].lower(), text)


def module(cache, entry, fetch):
    """Use only Go proxy paths derived from a recorded module and version."""
    name, version, expected = entry
    if (not re.fullmatch(r"[a-z0-9.-]+(?:/[a-zA-Z0-9._~-]+)*", name)
            or any(part in (".", "..") for part in name.split("/"))
            or not re.fullmatch(r"v[0-9][0-9A-Za-z.+~-]*", version)
            or not re.fullmatch(r"h1:[A-Za-z0-9+/]{43}=", expected)):
        raise ValueError(f"invalid module reference: {name}@{version}")
    relative = f"{escape(name)}/@v/{escape(version)}.zip"

    def check(path):
        """Use the linked binary's module sum as the authority."""
        if module_hash(path, f"{name}@{version}/") != expected:
            raise ValueError(f"module mismatch: {name}@{version}")

    acquire("https://proxy.golang.org/" + relative, cache / relative,
            MAX_ZIP, check, fetch)
    return relative


def dependencies(reports):
    """Join inventory records across CPUs and retain unverified dependencies."""
    packages = {}
    unresolved = set()
    for cpu in ("amd64", "arm64"):
        airgap = json.loads((reports / f"k3s-{cpu}.json").read_bytes())
        binary = json.loads((reports / f"executable-{cpu}.json").read_bytes())
        if any(report["cpu"] != cpu or report["release"] != "v1.35.11+k3s1"
               for report in (airgap, binary)):
            raise ValueError("unexpected inventory identity")
        binaries = [("launcher", binary["launcher"])]
        for layer in [binary["archive"], *airgap["layers"].values()]:
            binaries.extend((f["path"], f["go"]) for f in layer["files"]
                            if f.get("go"))
        for path, info in binaries:
            for dep in info["Deps"]:
                selected = dep.get("Replace") or dep
                key = (selected["Path"], selected["Version"])
                digest = selected.get("Sum")
                if not digest:
                    unresolved.add((cpu, path, dep["Path"], *key))
                elif packages.setdefault(key, digest) != digest:
                    raise ValueError(f"conflicting sums for {key}")
    return sorted((*k, v) for k, v in packages.items()), sorted(unresolved)


def main():
    """Collect or recheck inputs for review; never attest source completeness."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["fetch", "verify"])
    parser.add_argument("reports", type=Path)
    parser.add_argument("cache", type=Path)
    args = parser.parse_args()
    modules, unresolved = dependencies(args.reports)
    fetch = args.mode == "fetch"
    projects = json.loads(PROJECTS.read_bytes())
    for repo, pin in projects.items():
        path = args.cache / "projects" / f"{repo.split('/')[-1]}-{pin['commit']}.tar.gz"
        acquire(f"https://codeload.github.com/{repo}/tar.gz/{pin['commit']}",
                path, pin["size"], lambda p: project(p, pin), fetch)

    # Limit parallel downloads. Keep every verified result usable on retry.
    def collect(item):
        """Download one checked module or report which input is missing."""
        try:
            return module(args.cache / "modules", item, fetch)
        except (OSError, ValueError, zipfile.BadZipFile) as error:
            raise ValueError(f"cannot verify {item[0]}@{item[1]}: {error}") from error

    with ThreadPoolExecutor(max_workers=3) as pool:
        files = list(pool.map(collect, modules))
    print(json.dumps({"projects": projects, "moduleZips": files,
                      "reviewVendoringAndLocalReplacements": unresolved},
                     indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
