# SPDX-License-Identifier: GPL-2.0-only
"""Offline checks for early userspace source collection."""

import io
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import program_sources as programs


class ProgramTests(unittest.TestCase):
    """Reject stale or incomplete sources before the notice index is emitted."""

    def test_version(self):
        """Require a runtime source review on a Rust version change."""
        with patch.object(programs, "RUST_VERSION", "0.0.0"):
            with self.assertRaisesRegex(ValueError, "runtime sources"):
                programs.collect(None, False)

    def test_lock(self):
        """Reject dependencies that do not come from the locked registry."""
        lock = '[[package]]\nname="other"\nversion="0.2.0"\nsource="git+file:local"'
        with patch.object(Path, "read_text", return_value=lock):
            with self.assertRaisesRegex(ValueError, "new dependency"):
                programs.crates()

    def test_cache(self):
        """Check both the archive digest and each requested license member."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "crate.tar"
            with tarfile.open(path, "w") as archive:
                member = tarfile.TarInfo("crate/LICENSE-MIT")
                member.size = 1
                archive.addfile(member, io.BytesIO(b"x"))
            with self.assertRaisesRegex(ValueError, "checksum"):
                programs.verify(path, "0" * 64)
            self.assertEqual(programs.notices(path, ["LICENSE-MIT"]),
                             ["crate/LICENSE-MIT"])
            with self.assertRaisesRegex(ValueError, "missing notices"):
                programs.notices(path, ["LICENSE-MIT", "COPYRIGHT"])


if __name__ == "__main__":
    unittest.main()
