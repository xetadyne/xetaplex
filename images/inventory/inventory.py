#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""List the final files of an Alpine root and trace each one to its origin."""

import argparse
import base64
from fnmatch import fnmatchcase
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys


# Files that the build writes, by the program or script that writes them. Only
# the name is known, so code at these paths still needs a review.
GENERATED = {
    "dev/*": "apk",
    "etc/apk/world": "images/alpine/install.py",
    "etc/group*": "package scripts",
    "etc/guest-workload": "images/boot/pack.sh",
    "etc/passwd*": "package scripts",
    "etc/rancher/k3s/config.yaml": "images/alpine/root.sh",
    "etc/shadow*": "package scripts",
    "etc/ssl/certs/*": "update-ca-certificates",
    "etc/xetaplex/workload-runtime": "images/alpine/root.sh",
    "lib/apk/db/*": "apk",
    "lib/modules/*/modules.*": "depmod",
    "var/log/apk.log": "apk",
}
# Shared libraries count as code even if they are not ELF or executable.
LIBRARY = re.compile(r"\.so(\.[0-9]+)*$")


def merged(root):
    """Return a function that maps package paths through a merged /usr."""
    links = {}
    for top in ("bin", "lib", "lib64", "sbin"):
        if (root / top).is_symlink():
            links[top] = os.readlink(root / top).strip("/")

    def place(name):
        """Return the actual path of a file below one of the links."""
        top, slash, rest = name.partition("/")
        return f"{links[top]}/{rest}" if slash and top in links else name

    return place


def database(path, lock, place):
    """Return the locked packages and the owner and checksum of each path."""
    locked = {(entry["package"], entry["version"]): (name, entry)
              for name, entry in lock["files"].items()}
    packages, owners = [], {}
    with path.open(encoding="utf-8", newline="\n") as lines:
        # Case matters: F and R name a folder and file, but a and M are modes.
        for line in lines:
            key, _, value = line.rstrip("\n").partition(":")
            if key == "P":
                package = value
            elif key == "V":
                if (package, value) not in locked:
                    raise ValueError("an installed package is not in the lock")
                name, entry = locked[package, value]
                packages.append({
                    "name": package, "version": value, "file": name,
                    "source": entry["origin"], "commit": entry["commit"]})
            elif key == "F":
                folder = value + "/" if value else ""
            elif key == "R":
                current = place(folder + value)
                owners[current] = (package, None)
            elif key == "Z":
                owners[current] = (package, value)
    if not owners:
        raise ValueError("the package database lists no files")
    return packages, owners


def walk(root, folder=b""):
    """Yield every path except directories, in a fixed order."""
    # Bytes keep the names independent of the builder's locale.
    with os.scandir(os.path.join(root, folder)) as found:
        items = sorted(found, key=lambda item: item.name)
    for item in items:
        name = folder + item.name
        if item.is_dir(follow_symlinks=False):
            yield from walk(root, name + b"/")
        else:
            yield name


def measure(path):
    """Return the size, both digests and the first bytes of a file."""
    size, head = 0, b""
    sha256, sha1 = hashlib.sha256(), hashlib.sha1(usedforsecurity=False)
    with open(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as data:
        while block := data.read(1 << 20):
            head = head or block[:4]
            size += len(block)
            sha256.update(block)
            sha1.update(block)
    return size, sha256.hexdigest(), sha1.digest(), head


def describe(root, name):
    """Return the recorded fields of one path and its checksum for apk."""
    path = os.path.join(root, name)
    mode = os.lstat(path).st_mode
    entry = {"path": name.decode("utf-8"), "type": "special",
             "mode": f"{stat.S_IMODE(mode):04o}"}
    if stat.S_ISLNK(mode):
        # apk records the digest of the target text. Never follow the link.
        target = os.readlink(path)
        entry |= {"type": "link", "target": target.decode("utf-8")}
        sha1 = hashlib.sha1(target, usedforsecurity=False).digest()
    elif stat.S_ISREG(mode):
        size, sha256, sha1, head = measure(path)
        entry |= {"type": "file", "size": size, "sha256": sha256}
        if head == b"\x7fELF":
            entry["elf"] = True
    else:
        return entry, None
    return entry, "Q1" + base64.b64encode(sha1).decode()


def trace(entry, checksum, owners, added):
    """Return where a path came from, without guessing for unknown files."""
    path = entry["path"]
    package, expected = owners.get(path, (None, None))
    if package and expected and checksum == expected:
        return {"origin": "package", "package": package}

    # An added file must have the same content as the input it came from.
    digest, writer = added.get(path, (None, None))
    if digest and digest == entry.get("sha256"):
        return {"origin": "added", "writer": writer}
    if package:
        return {"origin": "changed", "package": package}

    # BusyBox links its commands to itself when it is installed.
    if entry.get("target", "").rpartition("/")[2] == "busybox":
        return {"origin": "generated", "writer": "busybox"}
    return {"origin": "unknown"}


def generated(path, place):
    """Return the known writer of a generated file, if there is one."""
    for pattern, writer in GENERATED.items():
        if fnmatchcase(path, place(pattern)):
            return writer
    return None


def needs_review(entry):
    """Report code that matches neither a package record nor a build input."""
    code = entry["type"] == "file" and (
        "elf" in entry or int(entry["mode"], 8) & 0o111
        or LIBRARY.search(entry["path"]))
    return bool(code) and entry["origin"] not in ("package", "added")


def inventory(name, root, lock_path, additions):
    """Return the complete record of one finished root."""
    data = lock_path.read_bytes()
    lock, place = json.loads(data), merged(root)
    packages, owners = database(root / place("lib/apk/db/installed"), lock,
                                place)
    added = {place(path): (measure(source)[1], writer)
             for path, source, writer in additions}

    files = []
    top = os.fsencode(root)
    for path in walk(top):
        entry, checksum = describe(top, path)
        entry |= trace(entry, checksum, owners, added)
        if entry["origin"] == "unknown":
            if writer := generated(entry["path"], place):
                entry |= {"origin": "generated", "writer": writer}
        files.append(entry)
    return {
        "schema": 1, "root": name, "architecture": lock["arch"],
        "lockSha256": hashlib.sha256(data).hexdigest(), "packages": packages,
        "review": [entry["path"] for entry in files if needs_review(entry)],
        "files": files,
    }


def main(argv=None):
    """Print the record. Messages never contain a path from the root."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("name", help="name of the root in the record")
    parser.add_argument("root", type=Path)
    parser.add_argument("lock", type=Path)
    parser.add_argument("--add", nargs=3, action="append", default=[],
                        metavar=("PATH", "INPUT", "SOURCE"),
                        help="file that the build copied into the root")
    args = parser.parse_args(argv)
    try:
        record = inventory(args.name, args.root, args.lock, args.add)
    except OSError as error:
        raise SystemExit(f"{args.name} inventory: {error.strerror}") from None
    except ValueError as error:
        raise SystemExit(f"{args.name} inventory: {error}") from None
    json.dump(record, sys.stdout, indent=2)
    print()
    print(f"{args.name}: {len(record['files'])} files, "
          f"{len(record['review'])} to review", file=sys.stderr)


if __name__ == "__main__":
    main()
