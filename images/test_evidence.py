# SPDX-License-Identifier: GPL-2.0-only
"""Check native test records and release inputs offline with small files."""

import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

# Isolated mode adds no script directory, so locate the tested module here.
# Importing it also makes the shared source set module available.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import evidence  # noqa: E402
import plan as plans  # noqa: E402


COMMIT = "a" * 40
# Stand-in for a program of images/native.sh. It logs its arguments and fails
# on request. The first evidence step of an action prints a commit.
STUB = """
import os, sys
name = {name!r}
with open(os.environ["LOG"], "a") as log:
    print(name, *sys.argv[1:], file=log)
if sys.argv[1] in ("source", "ready"):
    print("COMMIT")
sys.exit(name == os.environ["FAIL"])
"""


class TestCase(unittest.TestCase):
    """Give every test its own directory and hide expected notices."""

    def setUp(self):
        """Create the directory and remove it after the test."""
        self.root = Path(
            self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(contextlib.redirect_stderr(io.StringIO()))

    def write(self, name, content):
        """Create a file with text or JSON below the test directory."""
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content if isinstance(content, str)
                        else json.dumps(content))
        return path


class HeadTests(TestCase):
    """Accept any clean local commit, whether or not it is published."""

    def git(self, *arguments):
        """Run Git in the test repository without signing commits."""
        subprocess.run(
            ["git", "-C", self.root, "-c", "user.name=Test",
             "-c", "user.email=test@example.org", "-c", "commit.gpgsign=false",
             "-c", "core.hooksPath=/dev/null", *arguments],
            check=True, stdout=subprocess.DEVNULL)

    def test_head(self):
        """Return the full ID only while no file could change the build."""
        self.write("file", "one")
        self.git("init", "-q")
        self.git("add", "file")
        self.git("commit", "-qm", "one")
        with patch.object(plans, "ROOT", self.root):
            self.assertRegex(evidence.head(), "^[0-9a-f]{40}$")
            extra = self.write("extra", "untracked")
            self.assertEqual(evidence.head(), "")
            extra.unlink()
            self.write("file", "changed")
            self.assertEqual(evidence.head(), "")

    def test_failure(self):
        """Allow builds from an unpacked source archive without a record."""
        error = subprocess.CalledProcessError(128, "git")
        with patch.object(evidence, "git", side_effect=error):
            self.assertEqual(evidence.source(), "")


class DiskCase(TestCase):
    """Provide small stand-ins for the output of native builds."""

    def setUp(self):
        """Pretend that the checkout is clean and at a fixed commit."""
        super().setUp()
        self.head = self.enterContext(
            patch.object(evidence, "head", return_value=COMMIT))

    def build(self, cpu):
        """Create the output of a native build with its build record."""
        out = self.root / cpu
        kernel = self.write(f"{cpu}/{evidence.KERNEL}", f"{cpu} kernel")
        self.write(f"{cpu}/native/payload/xetafs.ko", f"{cpu} module")
        for name in plans.images(plans.KINDS, [cpu]):
            disk = self.write(f"{cpu}/images/{name}", name)
            self.write(f"{cpu}/images/{name}.json", {
                "name": name, "sha256": plans.digest(disk),
                "kernel": {"sha256": plans.digest(kernel)}})
        evidence.built(cpu, out, COMMIT)
        return out

    def qualify(self, cpu):
        """Add the record of a successful test run to a build."""
        out = self.build(cpu)
        evidence.tested(cpu, out, evidence.ready(cpu, out))
        return out


class RecordTests(DiskCase):
    """Record success only for unchanged disks of one clean commit."""

    def test_success(self):
        """Repeat the build record and name the checks that ran."""
        out = self.qualify("arm64")
        built = json.loads((out / evidence.BUILT).read_text())
        self.assertEqual(built["commit"], COMMIT)
        self.assertEqual(len(built["files"]), 6)
        self.assertEqual(json.loads((out / evidence.TESTED).read_text()),
                         {**built, "checks": list(evidence.CHECKS)})

    def test_dirty_build(self):
        """Leave a build usable but unrecorded if the tree was not constant."""
        out = self.build("amd64")
        for before, after in (("", COMMIT), (COMMIT, ""), (COMMIT, "b" * 40)):
            (out / evidence.BUILT).unlink(missing_ok=True)
            self.head.return_value = after
            evidence.built("amd64", out, before)
            self.assertFalse((out / evidence.BUILT).exists())

        # The tests can still run, but they have nothing to record.
        self.assertEqual(evidence.ready("amd64", out), "")
        evidence.tested("amd64", out, "")
        self.assertFalse((out / evidence.TESTED).exists())

    def test_moved_checkout(self):
        """Do not record tests that another tree has run."""
        out = self.build("amd64")
        for other in ("", "b" * 40):
            self.head.return_value = COMMIT
            commit = evidence.ready("amd64", out)
            self.assertEqual(commit, COMMIT)
            self.head.return_value = other
            evidence.tested("amd64", out, commit)
            self.assertFalse((out / evidence.TESTED).exists())
            self.assertEqual(evidence.ready("amd64", out), "")

    def test_withdrawal(self):
        """Remove an earlier success before the tests run again."""
        out = self.qualify("amd64")
        self.assertEqual(evidence.ready("amd64", out), COMMIT)
        self.assertFalse((out / evidence.TESTED).exists())

    def test_changed_files(self):
        """Fail if a tested file changes before or during the tests."""
        for leaf in ("native/payload/xetafs.ko",
                     "images/xetaplex-debian-amd64.img.zst"):
            with self.subTest(leaf=leaf):
                out = self.build("amd64")
                commit = evidence.ready("amd64", out)
                self.write(f"amd64/{leaf}", "changed")
                with self.assertRaises(ValueError):
                    evidence.tested("amd64", out, commit)
                with self.assertRaises(ValueError):
                    evidence.ready("amd64", out)
                self.assertFalse((out / evidence.TESTED).exists())

    def test_names(self):
        """Reject missing disks and disks that the tests do not cover."""
        out = self.build("amd64")
        extra = self.write("amd64/images/xetaplex-other-amd64.img.zst", "x")
        with self.assertRaisesRegex(ValueError, "unexpected xetaplex-other"):
            evidence.built("amd64", out, COMMIT)
        extra.unlink()
        (out / "images/xetaplex-debian-amd64.img.zst.json").unlink()
        with self.assertRaisesRegex(ValueError, "missing .* xetaplex-debian"):
            evidence.built("amd64", out, COMMIT)


class ScriptTests(TestCase):
    """Run the real native.sh with stand-ins for everything that it calls."""

    def run_script(self, action, fail=""):
        """Return whether an action succeeded and the commands that it ran."""
        tree = Path(tempfile.mkdtemp(dir=self.root))
        name = tree.relative_to(self.root)
        self.write(f"{name}/images/native.sh", Path(
            evidence.__file__).with_name("native.sh").read_text())
        for leaf in ("images/evidence.py", "kernel/build.py"):
            self.write(f"{name}/{leaf}", STUB.format(name=leaf))

        # The shell scripts start the same stand-in through Python.
        for leaf in ("images/build.sh", "kernel/test.sh"):
            self.write(f"{name}/{leaf}.py", STUB.format(name=leaf))
            self.write(f"{name}/{leaf}", f'python3 -IB {leaf}.py "$@"\n')
        self.write(f"{name}/bin/dpkg", "#!/bin/sh\necho amd64\n").chmod(0o755)
        result = subprocess.run(
            ["bash", "images/native.sh", action, "amd64", "cache", "out"],
            cwd=tree, stderr=subprocess.DEVNULL, check=False,
            env={**os.environ, "LOG": str(tree / "log"), "FAIL": fail,
                 "PATH": f"{tree / 'bin'}{os.pathsep}{os.environ['PATH']}"})
        return result.returncode == 0, (tree / "log").read_text().splitlines()

    def test_order(self):
        """Capture the source first and record a result after every step."""
        self.assertEqual(self.run_script("fetch"), (True, [
            "kernel/build.py fetch cache/linux",
            "images/build.sh fetch cache out/native out/images"]))
        self.assertEqual(self.run_script("build"), (True, [
            "images/evidence.py source",
            "kernel/build.py build amd64 cache/linux out/native",
            "images/build.sh build cache out/native out/images",
            "images/evidence.py built amd64 out COMMIT"]))
        self.assertEqual(self.run_script("test"), (True, [
            "images/evidence.py ready amd64 out",
            "kernel/test.sh out/native/payload",
            "images/build.sh test cache out/native out/images",
            "images/evidence.py tested amd64 out COMMIT"]))

    def test_failure(self):
        """Never record a build or test after any step has failed."""
        for action, step in (("build", "kernel/build.py"),
                             ("build", "images/build.sh"),
                             ("test", "images/evidence.py"),
                             ("test", "kernel/test.sh"),
                             ("test", "images/build.sh")):
            with self.subTest(action=action, step=step):
                passed, log = self.run_script(action, step)
                self.assertFalse(passed)
                self.assertTrue(log[-1].startswith(step))


@unittest.skipUnless(shutil.which("zstd"), "zstd is not installed")
class StageTests(DiskCase):
    """Combine two tested builds and four source sets into a release input."""

    def setUp(self):
        """Prepare one complete set of inputs."""
        super().setUp()
        self.base = self.root
        self.prepare()

    def prepare(self):
        """Create complete inputs in a new directory."""
        self.root = Path(tempfile.mkdtemp(dir=self.base))
        self.head.return_value = COMMIT
        self.folders = {cpu: self.qualify(cpu) for cpu in plans.CPUS}
        for name in evidence.SETS:
            self.sources(name)

    def sources(self, name, changes=None):
        """Write a source set, with None for a file that it lacks."""
        files = {"PROVENANCE.md": "origin", "records/commit": COMMIT + "\n"}
        if name == "kernel":
            for cpu, folder in self.folders.items():
                record = json.loads((folder / evidence.TESTED).read_text())
                files[f"linux/build-{cpu}.sha256"] = "".join(
                    f"{value}  {leaf}\n" for leaf, value in
                    [*record["files"].items(), ("debian-sources.tar", "0")])
        files |= changes or {}
        paths = {leaf: (self.write(f"work/{name}/{leaf}", text), None)
                 for leaf, text in files.items() if text is not None}

        # The index has the same form as the output of the assembler.
        archive = self.write(f"sets/sources-{name}.tar.zst", "")
        archive.unlink()
        plans.write_archive(paths, 1000, archive)
        self.write(f"sets/sources-{name}.json", {
            "set": {"id": name, "sha256": plans.digest(archive),
                    "licenses": "LICENSES", "provenance": "PROVENANCE.md",
                    "rebuild": "REBUILD.md"},
            "components": [{"name": name, "version": "1", "set": name,
                            "path": "records/commit",
                            "images": ["xetaplex-debian-amd64.img.zst"]}]})

    def stage(self, amd64="amd64", out="input"):
        """Run the command on the prepared inputs."""
        evidence.main(["stage", *(str(self.root / leaf) for leaf in
                                  (amd64, "arm64", "sets", out))])

    def digests(self):
        """Return the digest of every prepared input."""
        return {path: plans.digest(path)
                for leaf in ("amd64", "arm64", "sets")
                for path in (self.root / leaf).rglob("*") if path.is_file()}

    def test_input(self):
        """Create exactly the files and fields that kernel_release reads."""
        before = self.digests()
        self.stage()
        self.assertEqual(self.digests(), before)
        out, disks = self.root / "input", plans.images(plans.KINDS)
        proofs = {leaf: json.loads((out / leaf).read_text()) for leaf in
                  ("build.json", "sources.json", "qualification.json")}
        self.assertEqual({path.name for path in out.iterdir()}, {
            *proofs, *disks, *(f"{name}.json" for name in disks),
            *(f"sources-{name}.tar.zst" for name in evidence.SETS)})

        # All three files must describe the same copied disks.
        subjects = proofs["build.json"]["images"]
        self.assertCountEqual(subjects, [
            {"name": name, "sha256": plans.digest(out / name)}
            for name in disks])
        self.assertEqual(proofs["build.json"], {
            "schema": 1, "sourceCommit": COMMIT, "clean": True,
            "images": subjects})
        self.assertEqual(proofs["qualification.json"], {
            "schema": 1, "guestAbi": 1, "images": [
                {**subject, "checks": [{"name": name, "result": "passed"}
                                       for name in evidence.CHECKS]}
                for subject in subjects]})
        mapping = proofs["sources.json"]
        self.assertEqual(set(mapping),
                         {"schema", "images", "sets", "components"})
        self.assertEqual(mapping["images"], subjects)
        self.assertEqual([(entry["id"], entry["sha256"])
                          for entry in mapping["sets"]],
                         [(name, plans.digest(out / f"sources-{name}.tar.zst"))
                          for name in evidence.SETS])
        self.assertEqual([entry["set"] for entry in mapping["components"]],
                         list(evidence.SETS))

    def test_output(self):
        """Refuse an existing directory and one inside the checkout."""
        path = self.write("input/keep", "x")
        with self.assertRaisesRegex(SystemExit, "FileExistsError"):
            self.stage()
        self.assertTrue(path.exists())
        with self.assertRaisesRegex(SystemExit, "outside the checkout"):
            self.stage(out=evidence.ROOT / "unused-evidence-test")

    def test_mismatch(self):
        """Reject inputs that do not belong together and remove the output."""
        disk = "images/xetaplex-debian-amd64.img.zst"
        for problem, change in (
                ("clean Git checkout",
                 lambda: self.head.configure_mock(return_value="")),
                ("no amd64 tests of commit b",
                 lambda: self.head.configure_mock(return_value="b" * 40)),
                ("test-record.json",
                 lambda: (self.root / "amd64/test-record.json").unlink()),
                ("wrong SHA-256",
                 lambda: self.write(f"amd64/{disk}", "changed")),
                ("another disk or kernel", lambda: self.write(
                    f"amd64/{disk}.json",
                    {"name": "x", "sha256": "x", "kernel": {"sha256": "x"}})),
                ("unexpected xetaplex-x.img.zst",
                 lambda: self.write("arm64/images/xetaplex-x.img.zst", "")),
                ("unexpected sources-x.json",
                 lambda: self.write("sets/sources-x.json", "")),
                ("missing .* sources-debian.json",
                 lambda: (self.root / "sets/sources-debian.json").unlink()),
                ("wrong SHA-256",
                 lambda: self.write("sets/sources-debian.tar.zst", "changed")),
                ("describes another set", lambda: shutil.copyfile(
                    self.root / "sets/sources-alpine.json",
                    self.root / "sets/sources-debian.json")),
                ("another commit", lambda: self.sources(
                    "debian", {"records/commit": "b" * 40})),
                ("lacks records/commit", lambda: self.sources(
                    "alpine", {"records/commit": None})),
                ("other arm64 disks", lambda: self.sources(
                    "kernel", {"linux/build-arm64.sha256": ""}))):
            with self.subTest(problem=problem):
                self.prepare()
                change()
                with self.assertRaisesRegex(SystemExit, problem):
                    self.stage()
                self.assertFalse((self.root / "input").exists())

        # The outputs of the two CPUs are easy to exchange by mistake.
        self.prepare()
        with self.assertRaisesRegex(SystemExit, "no amd64 tests"):
            self.stage(amd64="arm64")


if __name__ == "__main__":
    unittest.main()
