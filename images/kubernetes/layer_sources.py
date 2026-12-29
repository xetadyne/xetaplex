#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Collect the sources of distribution packages in K3s air-gap layers."""

from functools import partial
import hashlib
import json
from pathlib import Path
import re
import sys
from urllib.parse import quote

# Isolated mode adds no script directory, so locate the shared helper here.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "alpine"))
import sources  # noqa: E402


# Debian sources come only from this service. Alpine uses the shared helper.
SNAPSHOT = "https://snapshot.debian.org"
# The layers use this Alpine release, with every package from this repository.
BRANCH, REPO = "v3.24", "main"
# Bound the service's file list and the signed source description.
INDEX_SIZE = 4 << 20
DSC_SIZE = 1 << 20

# Name each CPU as the two package managers do, including portable packages.
CPUS = {
    "amd64": {"apk": ("x86_64", "noarch"), "dpkg": ("amd64", "all")},
    "arm64": {"apk": ("aarch64", "noarch"), "dpkg": ("arm64", "all")},
}
# Debian names a source only if its name or version differs from the package.
DEB_NAME = r"[a-z0-9][a-z0-9+.-]+"
DEB_VERSION = r"(?:[0-9]+:)?[0-9][A-Za-z0-9.+~-]*"
DEB_SOURCE = rf"(?:({DEB_NAME})(?: \(({DEB_VERSION})\))?)?"
# Package records come from image contents. Accept only these exact fields.
FIELDS = {
    "apk": {
        "manager": "apk", "package": sources.NAME, "version": sources.NAME,
        "arch": "[a-z0-9_]+", "source": sources.NAME,
        "commit": "[0-9a-f]{40}", "license": "[ -~]+",
    },
    "dpkg": {
        "manager": "dpkg", "package": DEB_NAME, "version": DEB_VERSION,
        "arch": "[a-z0-9]+", "source": DEB_SOURCE,
    },
}


def identify(cpu, package):
    """Validate one package record and return its exact source revision."""
    manager = package.get("manager")
    fields = FIELDS.get(manager, {})
    for name in sorted(package.keys() | fields.keys() | {"manager"}):
        if (name not in fields
                or not re.fullmatch(fields[name], package.get(name, ""))):
            raise ValueError(f"invalid package {name}: {package!r}")
    if package["arch"] not in CPUS[cpu][manager]:
        raise ValueError(f"wrong package CPU: {package!r}")

    # A rebuilt Debian package has its own version but names its source's.
    if manager == "apk":
        return "alpine", REPO, package["source"], package["commit"]
    name, version = re.fullmatch(DEB_SOURCE, package.get("source", "")).groups()
    return "debian", name or package["package"], version or package["version"]


def survey(reports):
    """Map each layer occurrence and package record to a source revision."""
    digests, layers, chosen = {}, {}, {}
    for cpu, path in reports.items():
        data = path.read_bytes()
        report = json.loads(data)
        if report["cpu"] != cpu:
            raise ValueError(f"wrong architecture: {path}")
        digests[cpu] = {
            "sha256": hashlib.sha256(data).hexdigest(),
            "archive_sha256": report["archiveSha256"],
            "image_list_sha256": report["imageListSha256"],
            "release": report["release"],
        }

        # An image can repeat a layer, and images can share one.
        used = {}
        for image in report["images"]:
            for position, digest in enumerate(image["layers"]):
                used.setdefault(digest, []).append(
                    {"image": image["name"], "position": position})
        if not used or used.keys() != report["layers"].keys():
            raise ValueError(f"unmatched images and layers: {path}")

        # Keep every record in order, even if another one is identical.
        for digest, occurrences in used.items():
            if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
                raise ValueError(f"invalid layer digest: {digest!r}")
            packages = []
            for package in report["layers"][digest].get("packages", []):
                key = identify(cpu, package)
                chosen.setdefault(key, set()).add(package["version"])
                packages.append(package | {"source_record": "/".join(key)})
            layers[f"{cpu}/{digest}"] = {"occurrences": occurrences,
                                         "packages": packages}

    # Both reports must describe the same release and image selection.
    for field in ("release", "image_list_sha256"):
        if len({entry[field] for entry in digests.values()}) != 1:
            raise ValueError(f"reports differ in {field}")
    return digests, layers, chosen


def alpine(cache, key, versions, online, reviewed, files):
    """Collect one Alpine recipe through the shared helper."""
    packages = {version: {"version": version} for version in versions}
    source = sources.gather(cache, key, packages, online, reviewed, files,
                            BRANCH)
    # The layers section already holds the complete package mapping.
    del source["packages"]
    return source


def locate(cache, folder, name, version, reviewed):
    """Return the SHA-1 names under which the service stores source files."""
    # A reviewed lock holds these names, so replay never needs the listing.
    if reviewed is not None:
        prefix = folder + "/"
        found = [(path.removeprefix(prefix), entry.get("sha1", ""))
                 for path, entry in reviewed.items() if path.startswith(prefix)]
    else:
        listing = f"listings/{folder}.json"
        url = (f"{SNAPSHOT}/mr/package/{quote(name)}/{quote(version, safe='')}"
               "/srcfiles?fileinfo=1")
        sources.acquire(cache, listing, url, INDEX_SIZE, True, None)
        try:
            found = [(entry["name"], digest) for digest, entries in
                     json.loads((cache / listing).read_bytes())
                     ["fileinfo"].items() for entry in entries]
        except (AttributeError, KeyError, TypeError) as error:
            raise ValueError(f"unexpected listing: {listing}") from error

    # A file can be in several archives, but its name must be unambiguous.
    result = {}
    for leaf, digest in found:
        if (not sources.NAME.fullmatch(leaf)
                or not re.fullmatch(r"[0-9a-f]{40}", digest)
                or result.setdefault(leaf, digest) != digest):
            raise ValueError(f"invalid or ambiguous source file: {leaf!r}")
    return result


def describe(text, name, version):
    """Return the size and SHA-256 of each file in a source description."""
    # Read the signed text without judging the signature around it.
    match = re.fullmatch(
        r"(?:-----BEGIN PGP SIGNED MESSAGE-----\n(?:Hash: [^\n]*\n)*\n)?"
        r"(.*?)\n*(?:-----BEGIN PGP SIGNATURE-----\n.*)?", text, re.DOTALL)
    fields, current = {}, None
    for line in match[1].split("\n"):
        if line.startswith((" ", "\t")) and current:
            fields[current].append(line.strip())
            continue
        current, colon, value = line.partition(":")
        if not colon or current in fields:
            raise ValueError("invalid source description")
        fields[current] = [value.strip()]
    if fields.get("Source") != [name] or fields.get("Version") != [version]:
        raise ValueError("source description is for another version")

    # The first line of this field is empty. Each other line names one file.
    result = {}
    for line in fields.get("Checksums-Sha256", [""])[1:]:
        match = re.fullmatch(r"([0-9a-f]{64}) +([0-9]+) +(\S+)", line)
        if not match or match[3] in result:
            raise ValueError("invalid Checksums-Sha256")
        result[match[3]] = {"sha256": match[1], "size": int(match[2])}
    if not result:
        raise ValueError("source description names no files")
    return result


def debian(cache, name, version, online, reviewed, files):
    """Collect one Debian source description and every file that it names."""
    folder = f"debian/{name}_{quote(version, safe='+')}"
    stored = locate(cache, folder, name, version, reviewed)

    def fetch(leaf, limit, **declared):
        """Acquire one source file by its SHA-1 name and record it."""
        if leaf not in stored:
            raise ValueError("no known location")
        path = f"{folder}/{leaf}"
        files[path] = sources.acquire(
            cache, path, f"{SNAPSHOT}/file/{stored[leaf]}", limit, online,
            reviewed, sha1=stored[leaf], **declared)
        return path

    # The description, not the service's listing, decides what is complete.
    descriptions = [leaf for leaf in stored if leaf.endswith(".dsc")]
    if len(descriptions) != 1:
        raise ValueError(f"expected one .dsc file, found {len(descriptions)}")
    dsc = fetch(descriptions[0], DSC_SIZE)
    text = (cache / dsc).read_text(encoding="utf-8")

    # Try every input, so one run reports everything that is missing.
    inputs, texts, failures = {}, {}, []
    for leaf, declared in describe(text, name, version).items():
        try:
            inputs[leaf] = fetch(leaf, sources.DISTFILE_SIZE, **declared)
            texts[leaf] = sources.notices(cache / inputs[leaf])
        except sources.ERRORS as error:
            failures.append(f"{leaf!r}: {error}")
    if failures:
        raise ValueError("; ".join(failures))
    return {"dsc": dsc, "inputs": inputs, "notices": texts}


def collect(reports, cache, online, reviewed=None):
    """Return a complete record, or fail after trying every source."""
    digests, layers, chosen = survey(reports)
    files, jobs = {}, {}
    for key, versions in sorted(chosen.items()):
        if key[0] == "alpine":
            job = partial(alpine, cache, key[1:], versions)
        else:
            job = partial(debian, cache, *key[1:])
        jobs["/".join(key)] = partial(job, online, reviewed, files)
    return {"reports": digests, "layers": layers,
            "sources": sources.attempt(jobs), "files": files}


def main(argv=None):
    """Collect the sources for the inventory reports of both CPUs."""
    parser = sources.arguments(__doc__)
    for cpu in CPUS:
        parser.add_argument(cpu, type=Path, help=f"{cpu} inventory report")
    args = parser.parse_args(argv)
    reports = {cpu: getattr(args, cpu) for cpu in CPUS}
    sources.run(parser, args, partial(collect, reports))


if __name__ == "__main__":
    main()
