#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Compare the pause process in a K3s inventory with a clean static build."""

import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import layer_sources  # noqa: E402


# Use the Linux recipe at the last change to build/pause before the images.
REVISION = "e6bea155c582846cfc43bf77ebc342b4cb83c637"
SOURCE = ("https://raw.githubusercontent.com/kubernetes/kubernetes/"
          f"{REVISION}/build/pause/linux/pause.c")
PIN = {"size": 1826, "sha256": "14a3fe21ab5f8e62937a2b453e76f3b94b0d3c7c04c3d09bc37195f54c1695ea"}
TRIPLES = {"amd64": "x86_64-linux-gnu", "arm64": "aarch64-linux-gnu"}


# The layer files are the only originals accepted for this source revision.
ORIGINAL = {
    "amd64": "9a3558acb1f59be1f72aadb1a1825e6f20867d740279fbaad94d2740a115bd1f",
    "arm64": "b53710c82e371d11ed73c234bc762195a5b601aaf2beedbebeb5da382066dd64",
}
# Two clean ARM64 cross builds produced this same file. Its sole difference
# from the original is the 20-byte descriptor of the first ELF note.
ARM_BUILD = "7728abaf7037a7b1eda1edb4dc35885bb25803ec4928b2834e27987e16f6af84"
ARM_ID = bytes.fromhex("38b0cbadf69af93e5ccc5d32ea1ba606154524c9")
ARM_REBUILT_ID = bytes.fromhex("63d97105aa80430f04f85dbc99d1c04da925b326")


def expected(report, cpu):
    """Use the only regular executable of the pinned pause image."""
    image, = [item for item in report["images"]
              if item["name"].endswith("/mirrored-pause:3.10.2")]
    layer, = image["layers"]
    binary, = [item for item in report["layers"][layer]["files"]
               if item.get("elf")]
    if report["cpu"] != cpu or binary["path"] != "pause":
        raise ValueError("review the pause layer")
    if binary["sha256"] != ORIGINAL[cpu]:
        raise ValueError("review the new pause digest")
    return binary["sha256"]


def prepare(work, offline):
    """Unpack the pinned Debian packages without installing them."""
    root = work / "sysroot"
    tools = json.loads((HERE / "pause-tools.json").read_bytes())
    for name, package in tools.items():
        pin = {"size": int(package["Size"]), "sha256": package["SHA256"]}
        url = "https://snapshot.debian.org/file/" + package["object"]
        folder = offline[0] if offline else work
        leaf = f"{name}.deb"
        layer_sources.sources.acquire(folder, leaf, url, pin["size"],
                                      not offline, None, **pin)
        subprocess.run(["dpkg-deb", "--extract", folder / leaf, root],
                       check=True)

    # Only compile the pinned Linux source. Never run the resulting program.
    folder = offline[1] if offline else work
    leaf = "build/pause/linux/pause.c"
    layer_sources.sources.acquire(folder, leaf, SOURCE, PIN["size"],
                                  not offline, None, **PIN)
    (work / "linux").mkdir()
    (work / "linux/pause.c").write_bytes((folder / leaf).read_bytes())
    return root


def rebuild(work, cpu, digest, offline):
    """Repeat the upstream Linux compiler and strip commands in isolation."""
    triple = TRIPLES[cpu]
    root = prepare(work, offline)
    tools = root / "usr/bin"
    lib = root / "usr/lib/x86_64-linux-gnu"
    env = {"PATH": str(tools), "LD_LIBRARY_PATH": str(lib),
           "LC_ALL": "C"}
    # The cross packages use usr/TRIPLE instead of the native lib directory.
    prefix = root / ("usr/" + triple if cpu == "arm64" else "usr")
    flags = [f"--sysroot={root}", f"-B{tools}/{triple}-",
             f"-B{prefix}/lib/", f"-L{prefix}/lib"]
    if cpu == "arm64":
        flags.append(f"-I{prefix}/include")
    # Keep the original relative names as well as the upstream flags.
    (work / "bin").mkdir()
    output = f"bin/pause-linux-{cpu}"
    subprocess.run([tools / f"{triple}-gcc-10", *flags, "-Os", "-Wall",
                    "-Werror", "-static", "-DVERSION=v3.10.2-", "-o", output,
                    "linux/pause.c"], cwd=work, env=env, check=True)
    subprocess.run([tools / f"{triple}-strip", output], cwd=work,
                   env=env, check=True)
    compare(cpu, (work / output).read_bytes(), digest)


def compare(cpu, data, digest):
    """Prove exact equality or the one reviewed build ID difference."""
    actual = hashlib.sha256(data).hexdigest()
    print(f"{cpu} pause: expected {digest}, rebuilt {actual}", flush=True)
    if actual == digest == ORIGINAL[cpu]:
        print("byte-identical")
        return

    # Check both whole-file pins before comparing the only known difference.
    # Hash a view with the upstream ID. Do not patch or ship the rebuilt file.
    if (cpu == "arm64" and digest == ORIGINAL[cpu] and actual == ARM_BUILD
            and data[400:416] == bytes.fromhex("040000001400000003000000474e5500")
            and data[416:436] == ARM_REBUILT_ID
            and hashlib.sha256(data[:416] + ARM_ID + data[436:]).hexdigest()
            == digest):
        print("different: only the reviewed ARM64 GNU build ID at 416..435")
        return
    raise SystemExit("pause differs from the image")


def main():
    """Fail on unreviewed drift between the rebuilt program and the layer."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cpu", choices=TRIPLES)
    parser.add_argument("inventory", type=Path)
    parser.add_argument("--offline", nargs=2, type=Path,
                        metavar=("DEB_DIR", "SOURCE_DIR"),
                        help="use only local tools and collected source")
    args = parser.parse_args()
    digest = expected(json.loads(args.inventory.read_bytes()), args.cpu)
    with tempfile.TemporaryDirectory() as folder:
        rebuild(Path(folder), args.cpu, digest, args.offline)


if __name__ == "__main__":
    main()
