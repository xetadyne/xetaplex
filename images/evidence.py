#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Record tested native disks and prepare the input of kernel_release."""

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile

# Compiled files would make the checkout dirty. Isolated mode adds no script
# directory, so locate the shared module here.
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent / "source_sets"))
from plan import (CPUS, ERRORS, KINDS, ROOT, digest, encode,  # noqa: E402
                  git, images)


# Records in the output directory of images/native.sh. The second one exists
# only after all native tests of the recorded files have passed.
BUILT = "build-record.json"
TESTED = "test-record.json"
# Name of the tested kernel in both records and in SHA256SUMS.
KERNEL = "native/payload/kernel"
# What images/native.sh test runs for each disk. EVIDENCE.md describes the
# scope of each check, so change both together with the test scripts.
CHECKS = ("kernel-modules-qemu-tcg", "disk-record-verify",
          "disk-direct-boot-qemu-tcg")
# Host interface that the disks are built for, as in the kernel:release task.
GUEST_ABI = 1
# Source sets in the order that kernel_release requires.
SETS = ("kernel", "alpine", "debian", "kubernetes")


def notice(reason):
    """Explain on stderr why a successful step leaves no record."""
    print(f"No evidence recorded: {reason}.", file=sys.stderr)


def head():
    """Return the full local commit ID, or nothing unless the tree is clean."""
    try:
        if git("status", "--porcelain", "--untracked-files=all"):
            return ""
        return git("rev-parse", "--verify", "HEAD^{commit}")
    except subprocess.CalledProcessError:
        # An unpacked source archive can still build and test disks.
        return ""


def check_names(folder, pattern, names):
    """Require exactly the given names among the matching directory entries."""
    found = {path.name for path in folder.glob(pattern)}
    if difference := sorted(found ^ set(names)):
        raise ValueError(
            f"{folder}: missing or unexpected {', '.join(difference)}")


def check_disks(folder, cpu, files):
    """Tie the four disk records to the recorded disks and tested kernel."""
    names = images(KINDS, [cpu])
    check_names(folder, "*.img.zst*",
                [name + suffix for name in names for suffix in ("", ".json")])
    for name in names:
        record = json.loads((folder / f"{name}.json").read_bytes())
        actual = record["name"], record["sha256"], record["kernel"]["sha256"]
        if actual != (name, files[f"images/{name}"], files[KERNEL]):
            raise ValueError(f"{name}.json describes another disk or kernel")


def inventory(out, cpu):
    """Hash the kernel payload and disks under their names in SHA256SUMS."""
    paths = [*sorted((out / "native/payload").iterdir()),
             *(out / "images" / name for name in images(KINDS, [cpu]))]
    files = {path.relative_to(out).as_posix(): digest(path) for path in paths}
    check_disks(out / "images", cpu, files)
    return files


def source():
    """Return the commit to build, or nothing if it cannot be recorded."""
    commit = head()
    if not commit:
        notice("this is not a clean Git checkout")
    return commit


def built(cpu, out, commit):
    """Record the finished files if the checkout stayed at the commit."""
    if not commit or head() != commit:
        notice("the disks were not built from one clean commit")
        return
    (out / BUILT).write_text(encode({
        "cpu": cpu, "commit": commit, "files": inventory(out, cpu)}))


def confirm(cpu, out):
    """Return the build record if it describes this checkout and these files.

    Another checkout only prevents a record, so developers can still run the
    tests. Changed files are an error, because the tests would mislead.
    """
    if not (out / BUILT).exists():
        notice(f"{out} has no {BUILT}")
        return None
    record = json.loads((out / BUILT).read_bytes())
    if head() != record["commit"]:
        notice(f"the checkout is not at clean commit {record['commit']}")
        return None
    if inventory(out, cpu) != record["files"]:
        raise ValueError(f"files in {out} changed after the build")
    return record


def ready(cpu, out):
    """Withdraw an earlier result and return the commit to test, if any."""
    (out / TESTED).unlink(missing_ok=True)
    record = confirm(cpu, out)
    return record["commit"] if record else ""


def tested(cpu, out, commit):
    """Record success if the files and checkout are the same as before."""
    # The first check has already explained why there is no commit.
    if not commit:
        return
    if record := confirm(cpu, out):
        (out / TESTED).write_text(encode({**record, "checks": CHECKS}))


def load_tested(folder, cpu, commit):
    """Read the test record of one CPU and compare the files beside it."""
    record = json.loads((folder / TESTED).read_bytes())
    if (record["cpu"], record["commit"]) != (cpu, commit):
        raise ValueError(f"{folder} has no {cpu} tests of commit {commit}")
    check_disks(folder / "images", cpu, record["files"])
    return record


def load_index(sets, name):
    """Read the index that the assembler wrote beside a finished archive."""
    index = json.loads((sets / f"sources-{name}.json").read_bytes())
    if index["set"]["id"] != name:
        raise ValueError(f"sources-{name}.json describes another set")
    return index


def copy(path, target, expected):
    """Copy a file and check the copied bytes in the same pass."""
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"not a regular file: {path}")
    actual = hashlib.sha256()
    with path.open("rb") as data, target.open("xb") as out:
        while block := data.read(1 << 20):
            actual.update(block)
            out.write(block)
    if actual.hexdigest() != expected:
        raise ValueError(f"wrong SHA-256 digest: {path}")


def read_members(path, names):
    """Return small files of a checked source archive without unpacking it."""
    found = {}
    with (subprocess.Popen(["zstd", "-qdc", "--", path],
                           stdout=subprocess.PIPE) as zstd,
          tarfile.open(fileobj=zstd.stdout, mode="r|") as archive):
        # Dropping visited members keeps memory constant. Leaving the block
        # early closes the pipe, which stops zstd.
        while len(found) < len(names) and (member := archive.next()):
            archive.members.clear()
            if member.name in names:
                found[member.name] = archive.extractfile(member).read().decode()
    if missing := sorted(names - found.keys()):
        raise ValueError(f"{path.name} lacks {', '.join(missing)}")
    return found


def check_sources(path, name, commit, records):
    """Tie a source archive to the commit and the kernel set to the disks."""
    sums = {}
    if name == "kernel":
        sums = {cpu: f"linux/build-{cpu}.sha256" for cpu in records}
    members = read_members(path, {"records/commit", *sums.values()})
    if members["records/commit"].strip() != commit:
        raise ValueError(f"{path.name} was assembled from another commit")

    # The list can have more files, such as the archive of Debian sources.
    for cpu, leaf in sums.items():
        rows = members[leaf].splitlines()
        listed = {file: value for value, file in
                  (row.split("  ", 1) for row in rows)}
        if not records[cpu]["files"].items() <= listed.items():
            raise ValueError(f"{path.name} describes other {cpu} disks")


def fill(out, commit, folders, sets, records, indexes):
    """Copy the inputs and write the three evidence files last."""
    for name, index in indexes.items():
        leaf = f"sources-{name}.tar.zst"
        copy(sets / leaf, out / leaf, index["set"]["sha256"])
        check_sources(out / leaf, name, commit, records)

    # Statements about a disk always use the digest that was tested.
    subjects, results = [], []
    for cpu, record in records.items():
        for name in images(KINDS, [cpu]):
            path = folders[cpu] / "images" / name
            expected = record["files"][f"images/{name}"]
            shutil.copyfile(f"{path}.json", out / f"{name}.json")
            copy(path, out / name, expected)
            subject = {"name": name, "sha256": expected}
            subjects.append(subject)
            results.append({**subject, "checks": [
                {"name": check, "result": "passed"}
                for check in record["checks"]]})

    # An interrupted copy lacks these files, so it cannot look complete.
    for leaf, content in (
            ("build.json", {"sourceCommit": commit, "clean": True,
                            "images": subjects}),
            ("sources.json", {
                "images": subjects,
                "sets": [index["set"] for index in indexes.values()],
                "components": [component for index in indexes.values()
                               for component in index["components"]]}),
            ("qualification.json", {"guestAbi": GUEST_ABI,
                                    "images": results})):
        (out / leaf).write_text(encode({"schema": 1, **content}),
                                encoding="utf-8")


def stage(folders, sets, out):
    """Create a new input directory from two tested builds and their sources."""
    # The release task takes the commit from its checkout, so use the same one.
    commit = head()
    if not commit:
        raise ValueError("use a clean Git checkout of the tested commit")
    out = out.resolve()
    if out.is_relative_to(ROOT):
        raise ValueError("the output directory must be outside the checkout")

    # Finish all checks of small files before copying large ones.
    records = {cpu: load_tested(folder, cpu, commit)
               for cpu, folder in folders.items()}
    check_names(sets, "sources-*", [f"sources-{name}.{suffix}" for name in SETS
                                    for suffix in ("tar.zst", "json")])
    indexes = {name: load_index(sets, name) for name in SETS}

    # Creation fails if the directory exists, so cleanup removes only new files.
    out.mkdir()
    try:
        fill(out, commit, folders, sets, records, indexes)
    except BaseException:
        shutil.rmtree(out)
        raise


def main(argv=None):
    """Run one step of images/native.sh or prepare a release input."""
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(required=True, dest="action")
    actions.add_parser("source", help="print the clean commit to build")
    for name, text in (("built", "record finished disks"),
                       ("ready", "print the commit of unchanged disks"),
                       ("tested", "record that all native tests passed")):
        action = actions.add_parser(name, help=text)
        action.add_argument("cpu", choices=CPUS)
        action.add_argument("out", type=Path)
        if name != "ready":
            action.add_argument("commit", help="output of the first step")
    action = actions.add_parser("stage", help="prepare a release input")
    for name in (*CPUS, "sets", "out"):
        action.add_argument(name, type=Path)
    args = parser.parse_args(argv)

    # Standard output has only the commit, because native.sh captures it.
    try:
        if args.action == "source":
            print(source())
        elif args.action == "built":
            built(args.cpu, args.out, args.commit)
        elif args.action == "ready":
            print(ready(args.cpu, args.out))
        elif args.action == "tested":
            tested(args.cpu, args.out, args.commit)
        else:
            stage({cpu: getattr(args, cpu) for cpu in CPUS}, args.sets,
                  args.out)
    except ERRORS as error:
        sys.exit(f"{type(error).__name__}: {error}")


if __name__ == "__main__":
    main()
