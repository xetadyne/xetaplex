# SPDX-License-Identifier: GPL-2.0-only
"""Rebuild and compare the Buildroot programs in the upstream K3s payload."""

import hashlib
import json
import os
from pathlib import Path
import subprocess


# Follow k3s-root scripts/package. Commands copied as links are not separate
# binaries. The netfilter programs move into bin/aux alongside the scripts.
TOOLS = {
    "bin": ("busybox",),
    "sbin": ("blkid", "ip", "losetup"),
    "usr/bin": ("coreutils", "find", "fuse-overlayfs", "nsenter", "pigz",
                "slirp4netns", "xargs"),
    "usr/sbin": ("conntrack", "ethtool", "ipset"),
}
AUX = ("ebtables-legacy", "ebtablesd", "ebtablesu", "iptables-apply",
       "nft", "xtables-legacy-multi", "xtables-nft-multi")


def programs(target, overlay):
    """Map the packaged names to the files in the finalized target tree."""
    for folder, names in TOOLS.items():
        for name in names:
            yield f"bin/{name}", target / folder / name
    for name in AUX:
        yield f"bin/aux/{name}", target / "usr/sbin" / name
    for name in ("iptables-detect.sh", "xtables-set-mode.sh"):
        yield f"bin/aux/{name}", overlay / "iptables-detect" / name


def measurement(path):
    """Describe the original bytes, without stripping or executing them."""
    with path.open("rb") as source:
        return {"size": os.fstat(source.fileno()).st_size,
                "sha256": hashlib.file_digest(source, "sha256").hexdigest()}


def compare(target, overlay, inventory):
    """Report differences separately from missing inputs or failed builds."""
    expected = {item["path"]: item for item in inventory["archive"]["files"]}
    results = {}
    for name, path in programs(target, overlay):
        original = {key: expected[name][key] for key in ("size", "sha256")}
        try:
            actual = measurement(path)
        except FileNotFoundError:
            actual = None
        results[name] = {"original": original, "rebuilt": actual,
                         "identical": original == actual}
    return results


def rebuild(tree, overlay, cache, info, files, report, cpu, output):
    """Use only already verified inputs in a disposable offline builder."""
    inventory = json.loads(report.read_bytes())
    if inventory["cpu"] != cpu:
        raise ValueError("wrong executable inventory for the rebuild")

    # Fail before compiling the toolchain if the selected packages do not
    # match the available sources. No URI from show-info is followed.
    downloads = (cache / "buildroot").resolve()
    for package in info.values():
        for entry in package.get("downloads", []):
            key = package["dl_dir"] + "/" + entry["source"]
            if key not in files:
                raise ValueError(f"unreviewed Buildroot input: {key}")

    # The two shell scripts come straight from the overlay.
    for name, path in programs(tree / 'output/target', overlay):
        if name.endswith('.sh') and not path.is_file():
            raise FileNotFoundError(path)

    # The upstream hook copies headers to /usr/include. The wrapper
    # mounts a private copy there. Target it directly so rsync does not
    # also try to set the modification time on the parent /usr.
    rule = tree / "package/linux-headers/linux-headers.mk"
    source = rule.read_text(encoding="utf-8")
    old = "rsync -am --relative $(STAGING_DIR)/./usr/include /\n"
    new = "rsync -am $(STAGING_DIR)/usr/include/ /usr/include/\n"
    if source.count(old) != 1 or not any(
            row.split()[4] == b"/usr/include"
            for row in Path("/proc/self/mountinfo").read_bytes().splitlines()):
        raise ValueError("use the header mount and reviewed install rule")
    rule.write_text(source.replace(old, new), encoding="utf-8")

    # Use a private compiler cache and disable network mirrors even inside
    # the isolated network namespace. Run as an ordinary user on Linux.
    env = dict(os.environ, BR2_DL_DIR=str(downloads),
               BR2_CCACHE_DIR=str(tree.parent / "ccache"))
    subprocess.run(["make", "-s", "BR2_PRIMARY_SITE_ONLY=y", "target-finalize"],
                   check=True, cwd=tree, env=env)

    # Keep the report only. Nothing from the rebuild goes into the disks.
    results = compare(tree / "output/target", overlay, inventory)
    matched = sum(item["identical"] for item in results.values())
    print(f"{cpu}: {matched} of {len(results)} identical files")
    (output / f"compare-{cpu}.json").write_text(
        json.dumps(results, indent=2) + "\n", encoding="utf-8")
    if any(item["rebuilt"] is None for item in results.values()):
        raise ValueError("missing utility in the finalized target tree")
