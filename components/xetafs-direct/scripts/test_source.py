# SPDX-License-Identifier: GPL-2.0-only
"""Exercise the Direct source workflow in an isolated copy of the inputs."""

from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


class SourceTests(unittest.TestCase):
    """Run the contributor commands on real sources without changing the checkout."""

    def setUp(self):
        """Copy just the patch inputs, as in an unpacked source archive."""
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name) / "source test"
        self.work.mkdir()
        self.root = self.work / "component"
        component = Path(__file__).resolve().parents[1]
        for name in ("scripts", "patches", "upstream"):
            shutil.copytree(component / name, self.root / name)
        for name in ("upstream.sha256", "module.sha256"):
            shutil.copyfile(component / name, self.root / name)
        self.series = self.root / "patches/series"
        self.names = self.series.read_text().splitlines()

    def command(self, *args, success=True):
        """Check the actual CLI result and preserve diagnostics on failure."""
        result = subprocess.run(
            [sys.executable, "-B", self.root / "scripts/source.py", *args],
            cwd=self.work, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode == 0, success, result.stderr)

    def test_refresh(self):
        """An early edit must preserve later changes when replayed."""
        self.command("prepare", "edited")
        source = self.work / "edited/fs/fuse/direct.c"
        original = source.read_bytes()
        source.write_bytes(original + b"/* Maintenance test. */\n")
        later = self.root / "patches" / self.names[-1]
        preserved = later.read_bytes()
        self.command("refresh", "edited", self.names[0])
        self.assertEqual(later.read_bytes(), preserved)
        self.command("prepare", "result")
        self.assertEqual((self.work / "result/fs/fuse/direct.c").read_bytes(),
                         source.read_bytes())

        # Appending a fix can restore a file without rewriting the older patch.
        source.write_bytes(original)
        self.command("refresh", "edited", "9999-test.patch")
        self.assertEqual(self.series.read_text().splitlines(),
                         self.names + ["9999-test.patch"])
        self.command("prepare", "restored")
        self.assertEqual((self.work / "restored/fs/fuse/direct.c").read_bytes(),
                         original)

    def test_reject_incomplete_series(self):
        """A patch left out of the series cannot silently disappear."""
        self.series.write_text(self.names[0] + "\n")
        self.command("prepare", "missing", success=False)
        self.assertFalse((self.work / "missing").exists())

    def test_reject_offset(self):
        """The correct result alone must not hide stale hunk locations."""
        patch = self.root / "patches" / self.names[0]
        patch.write_text(patch.read_text().replace("@@ -2,6 +2,11 @@",
                                                   "@@ -3,6 +3,11 @@", 1))
        self.command("prepare", "shifted", success=False)
        self.assertFalse((self.work / "shifted").exists())

    def test_reject_drift(self):
        """Neither a wrong output digest nor a changed base produces a tree."""
        for name in ("module.sha256", "upstream.sha256"):
            record = self.root / name
            saved = record.read_bytes()
            record.write_bytes(b"")
            self.command("prepare", "wrong", success=False)
            self.assertFalse((self.work / "wrong").exists())
            record.write_bytes(saved)

    def test_keep_edits(self):
        """Preparing twice must leave the first copy and any edits alone."""
        self.command("prepare", "edited")
        marker = self.work / "edited/notes"
        marker.write_text("keep")
        self.command("prepare", "edited", success=False)
        self.assertEqual(marker.read_text(), "keep")


if __name__ == "__main__":
    unittest.main()
