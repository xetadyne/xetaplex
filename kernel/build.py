#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Fetch a signed stable kernel or build the matched guest payload offline."""

import argparse
import hashlib
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile


# One upstream source and guest ABI for both native builds.
ROOT = Path(__file__).resolve().parents[1]
DIRECT = ROOT / "components/xetafs-direct"
SYNC = ROOT / "components/xetafs-sync"
VERSION = "7.3.11"
# Increment this revision on every refresh of the same upstream version.
REVISION = 2
LOCALVERSION = f"-xetaplex.{REVISION}"
RELEASE = VERSION + LOCALVERSION
BASE = "https://cdn.kernel.org/pub/linux/kernel/v7.x/linux-" + VERSION
SIGNER = "647F28654894E3BD457199BE38DBBDC86092693E"
# Native machine, Kbuild architecture, image target and output.
TARGETS = {
    "amd64": ("x86_64", "x86_64", "bzImage", "arch/x86/boot/bzImage"),
    "arm64": ("aarch64", "arm64", "Image", "arch/arm64/boot/Image"),
}
# URLs, byte counts and SHA-256 digests checked before using any input.
INPUTS = {
    "linux.tar.xz": (
        BASE + ".tar.xz", 162726684,
        "8113b22d40f3b971283e134e5c666b3ad7f3874d9c1e9bbc0356ca3ff6cfc65e"),
    "linux.tar.sign": (
        BASE + ".tar.sign", 989,
        "b34945d641d202a3242cb44fbef7d4c3177ce7b3a1d4ee44fc0ede65288b2374"),
    "stable.gpg": (
        "https://kernel.org/.well-known/openpgpkey/hu/"
        "e3n9xnm94c5apezqnj1pmrfuaoyfm8cf?l=gregkh", 3576,
        "61b758f0d4a386fc83565b92cfd6c05879573df0e96d44b71a5a3e19e1a8581a"),
}


def check(path, size, digest):
    """Require the exact reviewed file, including on offline cache hits."""
    if path.is_symlink() or not path.is_file() or path.stat().st_size != size:
        raise ValueError(f"wrong input type or size: {path.name}")
    with path.open("rb") as data:
        if hashlib.file_digest(data, "sha256").hexdigest() != digest:
            raise ValueError(f"wrong digest: {path.name}")


def inputs(cache, fetch):
    """Check pins and the upstream signature over the uncompressed tar."""
    for name, (url, size, digest) in INPUTS.items():
        path = cache / digest
        if fetch and not path.exists():
            with tempfile.TemporaryDirectory(dir=cache) as work:
                temp = Path(work) / name
                subprocess.run(["curl", "-qfsS", "--proto", "=https",
                                "--max-time", "600", "--max-filesize",
                                str(size), "-o", temp, url], check=True)
                check(temp, size, digest)
                temp.replace(path)
        check(path, size, digest)

    # Use only the pinned kernel.org keyring. Check both process exits.
    archive, signature, key = [cache / row[2] for row in INPUTS.values()]
    with subprocess.Popen(["xz", "-dc", archive], stdout=subprocess.PIPE) as xz:
        try:
            status = subprocess.check_output(
                ["gpgv", "--keyring", key, "--status-fd", "1", signature, "-"],
                stdin=xz.stdout, text=True)
        finally:
            xz.stdout.close()
        if xz.wait() or not any(line.startswith("[GNUPG:] VALIDSIG " + SIGNER + " ")
                                for line in status.splitlines()):
            raise ValueError("stable kernel signature failed")
    return archive


def prepare(archive, work):
    """Check the pristine tree, then install the exact reviewed patch result."""
    subprocess.run(["tar", "-xf", archive, "-C", work], check=True)
    tree = work / ("linux-" + VERSION)
    subprocess.run(["diff", "-qr", DIRECT / "upstream/fs/fuse",
                    tree / "fs/fuse"], check=True)
    patched = work / "patched"
    subprocess.run([sys.executable, DIRECT / "scripts/source.py", "prepare",
                    patched], check=True)
    shutil.copytree(patched / "fs/fuse", tree / "fs/fuse", dirs_exist_ok=True)
    shutil.copytree(SYNC / "module", work / "xetafs")
    return tree


def configure(cpu, work, make):
    """Resolve the fragments and report every difference from requested values."""
    fragments = [ROOT / "kernel/config" / name for name in ("common", cpu)]
    request = work / "request.config"
    request.write_bytes(b"".join(p.read_bytes() for p in fragments))
    make("KCONFIG_ALLCONFIG=" + str(request), "alldefconfig")
    config = work / ("linux-" + VERSION) / ".config"
    actual = set(config.read_text().splitlines())
    requested = {s for s in request.read_text().splitlines()
                 if s.startswith("CONFIG_") and not s.endswith("=n")}
    for line in sorted(requested - actual):
        print("unresolved:", line, flush=True)
    if requested - actual:
        raise ValueError("guest configuration incomplete, see unresolved settings")


def build(cpu, cache, work):
    """Generate matching boot and module bytes, keeping build evidence separate."""
    machine, arch, target, image = TARGETS[cpu]
    if platform.system() != "Linux" or platform.machine() != machine:
        raise ValueError(f"use native {machine} Linux for {cpu}")
    archive = inputs(cache, False)
    work.mkdir()
    tree = prepare(archive, work)
    out = work / "payload"
    out.mkdir()
    jobs = str(min(len(os.sched_getaffinity(0)), 8))
    env = dict(os.environ, ARCH=arch, KBUILD_BUILD_USER="builder",
               KBUILD_BUILD_HOST="linux", KBUILD_BUILD_VERSION="1",
               KBUILD_BUILD_TIMESTAMP="Wed Dec 23 09:47:15 UTC 2026",
               LOCALVERSION=LOCALVERSION,
               KBUILD_ABS_SRCTREE="0", LC_ALL="C")

    def make(*args):
        """Run Kbuild with the same machine, identity and job limit each time."""
        subprocess.run(["make", "-s", "-j" + jobs, *args], cwd=tree,
                       env=env, check=True)

    configure(cpu, work, make)
    make(target, "modules")
    make("M=" + str(work / "xetafs"), "modules")
    release = tree / "include/config/kernel.release"
    if release.read_text().strip() != RELEASE:
        raise ValueError("unexpected kernel release")

    # Staging drops DWARF only. Check the modules after stripping.
    for source, leaf in [(tree / image, "kernel"), (release, "kernel.release"),
                         (tree / ".config", "kernel.config"),
                         (tree / "Module.symvers", "Module.symvers")]:
        shutil.copyfile(source, out / leaf)
    for name in ("fuse", "cuse", "virtiofs", "xetafs"):
        module = work / "xetafs" if name == "xetafs" else tree / "fs/fuse"
        leaf = name + ".ko"
        subprocess.run(["strip", "--strip-debug", "-o", out / leaf,
                        module / leaf], check=True)
    subprocess.run([sys.executable, SYNC / "scripts/check-build.py", "build",
                    machine, RELEASE, out], check=True)
    for path in sorted(out.iterdir()):
        with path.open("rb") as data:
            print(hashlib.file_digest(data, "sha256").hexdigest(), path.name)


def main():
    """Keep network acquisition explicit and out of the build command."""
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(required=True, dest="action")
    actions.add_parser("release", help="print the expected kernel release")
    actions.add_parser("fetch").add_argument("cache", type=Path)
    compile_guest = actions.add_parser("build")
    compile_guest.add_argument("cpu", choices=TARGETS)
    compile_guest.add_argument("cache", type=Path)
    compile_guest.add_argument("work", type=Path)
    args = parser.parse_args()
    if args.action == "release":
        print(RELEASE)
        return
    cache = args.cache.resolve()
    if args.action == "fetch":
        cache.mkdir(parents=True, exist_ok=True)
        inputs(cache, True)
    else:
        build(args.cpu, cache, args.work.resolve())


if __name__ == "__main__":
    main()
