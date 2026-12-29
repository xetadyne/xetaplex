#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Rebuild the air-gap BusyBox offline and compare the programs in its layer."""

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

# Isolated Python does not search the directory of this script.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import busybox_sources  # noqa: E402
import root_compare  # noqa: E402


# Debian's library directory and dynamic loader for each native builder.
CPUS = {
    "amd64": ("x86_64-linux-gnu", "ld-linux-x86-64.so.2"),
    "arm64": ("aarch64-linux-gnu", "ld-linux-aarch64.so.1"),
}
# The upstream builder copies these glibc files next to the loader.
LIBRARIES = ("libc.so.6", "libm.so.6", "libnss_compat.so.2",
             "libnss_dns.so.2", "libnss_files.so.2", "libnss_hesiod.so.2",
             "libpthread.so.0", "libresolv.so.2")

# These are all of the changes that both pinned builders make to defconfig.
SETTINGS = (
    "# CONFIG_FEATURE_SYNC_FANCY is not set",
    "CONFIG_AR=y",
    "CONFIG_FEATURE_AR_CREATE=y",
    "CONFIG_FEATURE_AR_LONG_FILENAMES=y",
    "CONFIG_LAST_SUPPORTED_WCHAR=0",
    "CONFIG_INOTIFYD=y",
)

# Compiler flags come from the BusyBox makefiles, so inherit none from the
# caller. Use only the tools that Debian packages install.
ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C", "TZ": "UTC"}


def run(tree, *command, **variables):
    """Run one build step in the source tree without any interactive input."""
    subprocess.run(command, cwd=tree, check=True, stdin=subprocess.DEVNULL,
                   env=ENV | variables)


def edit(config):
    """Apply each setting in place, or append one that defconfig omits."""
    for setting in SETTINGS:
        name = re.search(r"CONFIG_\w+", setting)[0]
        config, count = re.subn(rf"^(?:{name}=.*|# {name} is not set)$",
                                setting, config, flags=re.MULTILINE)
        if not count:
            config += setting + "\n"
    return config


def build(cache, work, cpu):
    """Compile the verified source and return its tree and timestamp."""
    # GNU tar restores the directory time stored in the archive. Read it
    # before patching, because upstream embeds it as the build time.
    run(work, "tar", "-xf", cache / "busybox-1.38.0.tar.bz2")
    tree = work / "busybox-1.38.0"
    epoch = int(tree.stat().st_mtime)
    run(tree, "patch", "--batch", "--forward", "-p1", "-i",
        cache / "no-cbq.patch")

    # Kconfig can drop a setting, so check the resolved file as upstream does.
    # The end of input selects the default answer for any new question.
    config = tree / ".config"
    run(tree, "make", "defconfig", SOURCE_DATE_EPOCH=str(epoch))
    config.write_text(edit(config.read_text(encoding="utf-8")),
                      encoding="utf-8")
    run(tree, "make", "oldconfig", SOURCE_DATE_EPOCH=str(epoch))
    lost = set(SETTINGS) - set(config.read_text(encoding="utf-8").splitlines())
    if lost:
        raise ValueError(f"settings not applied: {sorted(lost)}")

    # Upstream sets ARCH but not the timestamp here. This target also strips
    # the program. It does not run it.
    machine = CPUS[cpu][0].partition("-")[0]
    run(tree, "make", "-j", str(len(os.sched_getaffinity(0))), "busybox",
        ARCH=machine)
    return tree, epoch


def programs(cpu, busybox):
    """Map each program in the layer to the rebuilt or installed file."""
    triple, loader = CPUS[cpu]
    # Every applet is a hard link, and the archive stores this name first.
    result = {"bin/[": busybox, "bin/getconf": Path("/usr/bin/getconf")}
    for name in (loader, *LIBRARIES):
        result[f"lib/{name}"] = Path("/usr/lib", triple, name)
    return result


def compare(files, paths):
    """Report differences separately from files that are missing."""
    expected = {item["path"]: item for item in files if item.get("elf")}
    if expected.keys() != paths.keys():
        raise ValueError("review the programs in the BusyBox layer")
    results = {}
    for name, path in paths.items():
        original = {key: expected[name][key] for key in ("size", "sha256")}
        try:
            actual = root_compare.measurement(path)
        except FileNotFoundError:
            actual = None
        results[name] = {"original": original, "rebuilt": actual,
                         "identical": original == actual}
    return results


def packages():
    """Record every installed package instead of guessing which ones matter."""
    text = subprocess.check_output(
        ["dpkg-query", "-W", "-f",
         "${db:Status-Status} ${binary:Package} ${Version}\n"],
        env=ENV, text=True)
    entries = (line.split(" ") for line in text.splitlines())
    return {name: version for status, name, version in entries
            if status == "installed"}


def rebuild(reports, cache, output):
    """Verify the inputs, build natively and write the comparison."""
    cpu = subprocess.check_output(["dpkg", "--print-architecture"],
                                  env=ENV, text=True).strip()
    if cpu not in CPUS:
        raise ValueError(f"unsupported builder: {cpu}")

    # This checks every source and both layer pins without a network.
    pin = busybox_sources.collect(cache, reports, False)["images"][cpu]
    report = json.loads((reports / f"k3s-{cpu}.json").read_bytes())
    files = report["layers"]["sha256:" + pin["layerSha256"]]["files"]

    # Keep the resolved configuration and the report, but no program.
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as work:
        tree, epoch = build(cache, Path(work), cpu)
        shutil.copyfile(tree / ".config", output / f"busybox-{cpu}.config")
        results = compare(files, programs(cpu, tree / "busybox"))
    (output / f"busybox-compare-{cpu}.json").write_text(json.dumps({
        "cpu": cpu, "revision": pin["revision"], "sourceDateEpoch": epoch,
        "packages": packages(), "files": results,
    }, indent=2) + "\n", encoding="utf-8")

    # A difference is a result to review. A missing file is a failure.
    matched = sum(item["identical"] for item in results.values())
    print(f"{cpu}: {matched} of {len(results)} identical files")
    for name, item in results.items():
        if not item["identical"]:
            print(f"{name}: expected {item['original']}, "
                  f"found {item['rebuilt']}")
    if any(item["rebuilt"] is None for item in results.values()):
        raise ValueError("missing program in the builder")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reports", type=Path)
    parser.add_argument("cache", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    # Build steps run in another directory, so relative paths must not remain.
    rebuild(args.reports.resolve(), args.cache.resolve(), args.out.resolve())
