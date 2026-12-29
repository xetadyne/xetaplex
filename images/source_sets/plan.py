# SPDX-License-Identifier: GPL-2.0-only
"""Track the files, components and open items of one source set."""

from contextlib import contextmanager
import hashlib
from itertools import count
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tarfile
import zipfile

# Isolated mode adds no script directory, so locate the shared helper here.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "alpine"))
import sources  # noqa: E402


ROOT = Path(__file__).resolve().parents[2]
# By default require a commit from the public repository.
REPOSITORY = "https://github.com/xetadyne/xetaplex"
REMOTE = re.compile(r"(?:https://|ssh://git@|git@)github\.com[:/]"
                    r"xetadyne/xetaplex(?:\.git)?")
# Names that are the same in the archive, on disk and in the release index.
NAME = re.compile(r"[A-Za-z0-9!%+@_.~-]+(?:/[A-Za-z0-9!%+@_.~-]+)*")
# The order of kinds and CPUs in a release.
KINDS = ("utility", "container", "kubernetes", "debian")
CPUS = ("amd64", "arm64")
# Failures of one input. Each is reported, and the others are still checked.
ERRORS = (*sources.ERRORS, AttributeError, KeyError, TypeError,
          subprocess.CalledProcessError, zipfile.BadZipFile)


def images(kinds, cpus=CPUS):
    """Return the release file names of the given disks in release order."""
    return [f"xetaplex-{kind}-{cpu}.img.zst" for kind in KINDS if kind in kinds
            for cpu in CPUS if cpu in cpus]


def digest(path):
    """Return the SHA-256 digest of a file."""
    with path.open("rb") as data:
        return hashlib.file_digest(data, "sha256").hexdigest()


def encode(value):
    """Return indented JSON that is easy to review."""
    return json.dumps(value, indent=2) + "\n"


def is_notice(name):
    """Recognize license texts by the names that the Alpine collector uses."""
    path = PurePosixPath(name)
    return path.suffix.lower() not in sources.CODE and (
        sources.NOTICE.fullmatch(path.name) is not None
        or path.parent.name.lower() == "licenses")


def members(path, name, accept):
    """Stream the accepted regular files of a zip or tar archive."""
    if name.endswith(".zip"):
        with zipfile.ZipFile(path) as archive:
            for item in archive.infolist():
                if not item.is_dir() and accept(item.filename):
                    with archive.open(item) as data:
                        yield item.filename, data
        return

    # Dropping visited members keeps memory constant for large archives.
    with tarfile.open(path, "r|*") as archive:
        while member := archive.next():
            archive.members.clear()
            if member.isreg() and accept(member.name):
                yield member.name, archive.extractfile(member)


class Plan:
    """Collect everything that is known about a set before writing it."""

    def __init__(self, name, work):
        """Name the set and use an existing directory for generated files."""
        self.name, self.work = name, work
        self.numbers = count()
        # Archive path to local path and SHA-256, which is None if the caller
        # has no reviewed digest.
        self.files = {}
        # Name, version and archive path to the images with the component.
        self.components = {}
        # Item name to the reason and details of what a person must resolve.
        self.open = {}
        # Missing or wrong inputs, which no review can waive.
        self.problems = []
        # Identity and time of the source commit.
        self.commit, self.time = None, None

    @contextmanager
    def step(self, label):
        """Record a failure and let the remaining steps continue."""
        try:
            yield
        except ERRORS as error:
            self.problems.append(f"{label}: {type(error).__name__}: {error}")

    def scratch(self):
        """Return an unused path for a generated file."""
        return self.work / str(next(self.numbers))

    def add(self, name, path, expected=None):
        """Add one regular file after checking it against a known digest."""
        with self.step(name):
            if not NAME.fullmatch(name) or {".", ".."} & set(name.split("/")):
                raise ValueError("unsupported archive path")

            # Inputs for the two CPUs can share a file, but not just its name.
            if name in self.files:
                if expected is None or self.files[name][1] != expected:
                    raise ValueError("two different files have this path")
                return
            if path.is_symlink() or not path.is_file():
                raise ValueError(f"missing or not a regular file: {path}")
            if expected is not None and digest(path) != expected:
                raise ValueError(f"wrong SHA-256 digest: {path}")
            self.files[name] = (path, expected)

    def text(self, name, content):
        """Add a generated text file."""
        path = self.scratch()
        path.write_text(content, encoding="utf-8")
        self.add(name, path)

    def has(self, path):
        """Report whether a path is a file or a directory with files."""
        return path in self.files or any(
            name.startswith(path + "/") for name in self.files)

    def component(self, name, version, path, names):
        """Map a component to its source and the images that contain it."""
        self.components.setdefault((name, version, path), set()).update(names)

    def index(self):
        """Return the components in the form that sources.json needs."""
        order = images(KINDS)
        return [{"name": name, "version": version, "set": self.name,
                 "path": path, "images": sorted(names, key=order.index)}
                for (name, version, path), names
                in sorted(self.components.items())]

    def ask(self, item, reason, details=()):
        """Leave an item that no collector covers for a person to resolve."""
        entry = self.open.setdefault(item, {"reason": reason, "details": []})
        entry["details"] += [detail for detail in details
                             if detail not in entry["details"]]

    def notices(self, name, accept):
        """Copy the accepted texts of an archive in this set into LICENSES.

        Return False only if the archive was read and has no such text. A
        missing or damaged archive is already recorded as a problem.
        """
        target = f"LICENSES/{name}.txt"
        if name not in self.files or target in self.files:
            return True
        with self.step(f"notices in {name}"):
            source = self.files[name][0]
            if name.endswith(".tar.zst"):
                # Python 3.12 needs an external decoder for the Rust vendor tar.
                # Finish decoding before scanning so a bad frame cannot pass.
                decoded = self.scratch()
                with decoded.open("xb") as stream:
                    subprocess.run(["zstd", "-qdc", "--", source],
                                   stdout=stream, check=True)
                source = decoded
            path, found = self.scratch(), False
            with path.open("xb") as out:
                # One file per archive needs no upstream name as a path.
                for member, data in members(source, name, accept):
                    found = True
                    out.write(f"===== {ascii(member)[1:-1]} =====\n\n".encode())
                    shutil.copyfileobj(data, out)
                    out.write(b"\n\n")
            if found:
                self.add(target, path)
            return found
        return True


def git(*arguments):
    """Run a local Git command in this checkout and return its output."""
    return subprocess.check_output(["git", "-C", str(ROOT), *arguments],
                                   text=True).strip()


def published(commit):
    """Check the last fetched main branch of the public repository."""
    for remote in git("remote").split():
        if REMOTE.fullmatch(git("remote", "get-url", remote)):
            result = subprocess.run(
                ["git", "-C", str(ROOT), "merge-base", "--is-ancestor", commit,
                 f"refs/remotes/{remote}/main"], check=False)
            if result.returncode == 0:
                return True
    return False


def checkout(plan, local_commit=None):
    """Archive a clean public commit or the named local development commit."""
    with plan.step("source checkout"):
        plan.commit = git("rev-parse", "--verify", "HEAD^{commit}")
        plan.time = int(git("show", "-s", "--format=%ct", plan.commit))
        if git("status", "--porcelain", "--untracked-files=all"):
            raise ValueError("the checkout has uncommitted changes")
        if local_commit is not None:
            if local_commit != plan.commit:
                raise ValueError("local commit must equal the full HEAD ID")
        elif not published(plan.commit):
            raise ValueError(f"HEAD is not in a fetched main of {REPOSITORY}")

        # A nested tar keeps the links of the tree out of the outer archive.
        path = plan.scratch()
        git("archive", "--format=tar", "--prefix=xetaplex/", "-o", str(path),
            plan.commit)
        plan.add("xetaplex.tar", path)
        plan.text("records/commit", plan.commit + "\n")
        plan.notices("xetaplex.tar", is_notice)


def write_archive(files, time, target):
    """Stream regular files through zstd in an order that never varies."""
    with (target.open("xb") as out,
          subprocess.Popen(["zstd", "-q", "-3", "-T0", "-c"],
                           stdin=subprocess.PIPE, stdout=out) as zstd):
        # The default owner and mode of a member do not depend on the host.
        with tarfile.open(fileobj=zstd.stdin, mode="w|",
                          format=tarfile.PAX_FORMAT) as archive:
            for name, (path, _) in sorted(files.items()):
                with path.open("rb") as data:
                    member = tarfile.TarInfo(name)
                    member.size = os.fstat(data.fileno()).st_size
                    member.mtime = time
                    archive.addfile(member, data)
    if zstd.returncode:
        raise ValueError(f"zstd failed with status {zstd.returncode}")
