#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Collect the libraries in the Traefik dashboard from a reviewed Vite build."""

import argparse
import json
from pathlib import Path
import sys
import tarfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from plan import ROOT, images, is_notice, sources  # noqa: E402


# The upstream package combines many independent icon collections. Retain
# the shared React code, documentation and just the four sets in this build.
FAMILIES = {"bs", "fi", "fa6", "lia"}
LOCK = HERE / "kubernetes/dashboard.json"


def inventory():
    """Require a new dashboard review when the upstream project changes."""
    projects = json.loads((ROOT / "images/kubernetes/projects.json").read_bytes())
    lock = json.loads(LOCK.read_bytes())
    if lock["project"] != projects["traefik/traefik"]["sha256"]:
        raise ValueError("review the new Traefik dashboard")
    return lock


def package_path(package):
    """Return the npm tarball path under the registry root."""
    name = package["name"]
    return f"{name}/-/{name.split('/')[-1]}-{package['version']}.tgz"


def collect(cache, online):
    """Retain authenticated npm inputs and supplemental copyright notices."""
    lock = inventory()
    for leaf, pin in lock["terms"].items():
        sources.acquire(cache / "terms", leaf, pin["url"], pin["size"],
                        online, None, size=pin["size"], sha256=pin["sha256"])
    for package in lock["packages"]:
        leaf = package_path(package)
        sources.acquire(cache, leaf, f"https://registry.npmjs.org/{leaf}",
                        package["size"], online, None, size=package["size"],
                        sha256=package["sha256"])


def icons(source, target):
    """Select the dashboard icons without extracting package paths."""
    found = set()
    with (tarfile.open(source, "r|gz") as archive,
          tarfile.open(target, "x:") as out):
        for item in archive:
            parts = item.name.split("/")
            if not item.isfile() or parts[0] != "package" or ".." in parts:
                raise ValueError("unexpected react-icons archive entry")
            if len(parts) > 2 and parts[1] != "lib":
                if parts[1] not in FAMILIES:
                    continue
                found.add(parts[1])
            out.addfile(item, archive.extractfile(item))
    if found != FAMILIES:
        raise ValueError("missing dashboard icon family")


def include(plan, cache):
    """Map each dashboard dependency to the two Kubernetes disks."""
    lock = inventory()
    plan.add("records/dashboard.json", LOCK)
    for leaf, pin in lock["terms"].items():
        plan.add(f"LICENSES/dashboard/{leaf}", cache / "terms" / leaf,
                 pin["sha256"])
    for package in lock["packages"]:
        relative = package_path(package)
        name = f"dashboard/{relative}"
        target = cache / relative
        if package["name"] == "react-icons":
            # Check the complete input before reading its archive members.
            sources.check(target, relative, package["size"],
                          {"sha256": package["sha256"]})
            target = plan.scratch()
            icons(cache / relative, target)
            name = name.removesuffix(".tgz") + ".tar"
            plan.add(name, target)
        else:
            plan.add(name, target, package["sha256"])
        plan.component("npm/" + package["name"], package["version"], name,
                       images(["kubernetes"]))
        if not plan.notices(name, is_notice):
            if package.get("notice") not in lock["terms"]:
                plan.ask(f"notices/{name}", "missing dashboard license")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("fetch", "verify"))
    parser.add_argument("cache", type=Path)
    args = parser.parse_args()
    collect(args.cache, args.mode == "fetch")
