# SPDX-License-Identifier: GPL-2.0-only
"""Exercise the two whole-file pins and the ARM64 note comparison offline."""

import contextlib
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import rebuild_pause as pause


class PauseTests(unittest.TestCase):
    """Permit exactly one attested pair of nonidentical files."""

    def test_offline(self):
        """A missing or wrong compiler package cannot trigger network repair."""
        packages = json.loads((pause.HERE / "pause-tools.json").read_bytes())
        with (tempfile.TemporaryDirectory() as folder,
              patch("subprocess.run") as run):
            root = Path(folder)
            with self.assertRaises(ValueError):
                pause.prepare(root, (root, root))
            (root / f"{next(iter(packages))}.deb").write_bytes(b"bad")
            with self.assertRaises(ValueError):
                pause.prepare(root, (root, root))
            run.assert_not_called()

    def test_layer(self):
        """Changing the image at a familiar tag requires a new source review."""
        binary = {"path": "pause", "elf": True, "sha256": pause.ORIGINAL["amd64"]}
        report = {"cpu": "amd64", "layers": {"one": {"files": [binary]}},
                  "images": [{"name": "example.invalid/mirrored-pause:3.10.2",
                              "layers": ["one"]}]}
        self.assertEqual(pause.expected(report, "amd64"), binary["sha256"])
        binary["sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "review the new pause digest"):
            pause.expected(report, "amd64")

    def test_difference(self):
        """Neither changing the ELF nor picking a new ID is permitted."""
        header = bytes.fromhex("040000001400000003000000474e5500")
        prefix = b"a" * 400 + header
        original = prefix + pause.ARM_ID + b"tail"
        rebuilt = prefix + pause.ARM_REBUILT_ID + b"tail"
        pin = hashlib.sha256(original).hexdigest()
        with (patch.object(pause, "ORIGINAL", dict.fromkeys(pause.TRIPLES, pin)),
              patch.object(pause, "ARM_BUILD", hashlib.sha256(rebuilt).hexdigest()),
              contextlib.redirect_stdout(io.StringIO())):
            pause.compare("arm64", rebuilt, pin)
            pause.compare("amd64", original, pin)
            with self.assertRaises(SystemExit):
                pause.compare("amd64", rebuilt, pin)
            with self.assertRaises(SystemExit):
                pause.compare("arm64", rebuilt, "0" * 64)

            # Even updating the rebuilt digest cannot authorize changed data.
            for other in (rebuilt[:-1], rebuilt + b"x",
                          prefix + b"b" * 20 + b"tail"):
                with (patch.object(pause, "ARM_BUILD",
                                   hashlib.sha256(other).hexdigest()),
                      self.assertRaises(SystemExit)):
                    pause.compare("arm64", other, pin)


if __name__ == "__main__":
    unittest.main()
