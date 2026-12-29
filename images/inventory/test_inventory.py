# SPDX-License-Identifier: GPL-2.0-only
"""Offline checks of the Alpine inventory with a small synthetic root."""

import base64
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest

import inventory


# Enough content to be recognized as a compiled program.
ELF = b"\x7fELF program"
# A lock with the one package that the synthetic database lists.
LOCK = {"arch": "x86_64", "files": {"main/x86_64/tool-1-r0.apk": {
    "package": "tool", "version": "1-r0", "origin": "tools", "commit": "c0"}}}


def checksum(content):
    """Return a digest in the form that the apk database uses."""
    return "Q1" + base64.b64encode(hashlib.sha1(content).digest()).decode()


class InventoryTests(unittest.TestCase):
    """Check that no file gets an origin that its content does not support."""

    def setUp(self):
        """Create a root with a merged /usr and the inputs of its files."""
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.work = Path(work.name)
        self.root, self.lock = self.work / "root", self.work / "lock.json"
        self.lock.write_text(json.dumps(LOCK))
        (self.root / "usr/bin").mkdir(parents=True)
        (self.root / "bin").symlink_to("usr/bin")
        self.write("lib/apk/db/installed", "\n".join([
            "C:Q1", "P:tool", "V:1-r0", "A:x86_64", "F:", "R:notes",
            "F:bin", "M:0:0:755", "R:tool", "a:0:0:4755",
            "Z:" + checksum(ELF), "R:link", "Z:" + checksum(b"tool"),
            "F:etc", "R:edited", "Z:" + checksum(b"original"), "", ""]).encode())
        self.write("notes", b"no checksum")
        self.write("usr/bin/tool", ELF, 0o4755)
        (self.root / "usr/bin/link").symlink_to("tool")
        self.write("etc/edited", b"edited")

    def write(self, name, content, mode=0o644):
        """Create a file in the root with an exact mode."""
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        path.chmod(mode)

    def run_main(self, *arguments):
        """Return the parsed record and the messages of the command."""
        out, messages = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(messages):
            inventory.main(["test", str(self.root), str(self.lock), *arguments])
        return json.loads(out.getvalue()), messages.getvalue()

    def origins(self, record):
        """Return the origin and its detail for every path."""
        return {entry["path"]: (entry["origin"], entry.get(
            "package", entry.get("writer"))) for entry in record["files"]}

    def test_packages(self):
        """Trace files through a merged /usr, but not after a change."""
        record, _ = self.run_main()
        self.assertEqual(record["packages"], [{
            "name": "tool", "version": "1-r0", "source": "tools",
            "commit": "c0", "file": "main/x86_64/tool-1-r0.apk"}])
        self.assertEqual(self.origins(record), {
            "bin": ("unknown", None),
            "etc/edited": ("changed", "tool"),
            "lib/apk/db/installed": ("generated", "apk"),
            "notes": ("changed", "tool"),
            "usr/bin/link": ("package", "tool"),
            "usr/bin/tool": ("package", "tool"),
        })
        self.assertEqual(record["review"], [])

        # The measured fields describe the file and never a link's target.
        entries = {entry["path"]: entry for entry in record["files"]}
        self.assertEqual(entries["usr/bin/tool"], {
            "path": "usr/bin/tool", "type": "file", "mode": "4755",
            "size": len(ELF), "sha256": hashlib.sha256(ELF).hexdigest(),
            "elf": True, "origin": "package", "package": "tool"})
        self.assertEqual(entries["usr/bin/link"]["target"], "tool")
        self.assertNotIn("sha256", entries["usr/bin/link"])

    def test_additions(self):
        """Accept an added program only if it equals the named input."""
        source = self.work / "input"
        source.write_bytes(ELF)
        self.write("usr/bin/good", ELF, 0o755)
        self.write("usr/bin/bad", ELF + b"changed", 0o755)
        record, _ = self.run_main("--add", "bin/good", str(source), "crate",
                                  "--add", "bin/bad", str(source), "crate")
        found = self.origins(record)
        self.assertEqual(found["usr/bin/good"], ("added", "crate"))
        self.assertEqual(found["usr/bin/bad"], ("unknown", None))
        self.assertEqual(record["review"], ["usr/bin/bad"])

    def test_review(self):
        """List all code without a source, even among generated files."""
        self.write("etc/passwd", b"root")
        self.write("lib/modules/1/modules.dep", ELF)
        self.write("opt/data", b"data")
        self.write("opt/lib.so.1.2", b"text")
        self.write("opt/script", b"#!/bin/sh\n", 0o755)
        os.mkfifo(self.root / "opt/pipe")
        (self.root / "usr/bin/sh").symlink_to("/bin/busybox")
        (self.root / "opt/outside").symlink_to(self.work)
        record, messages = self.run_main()
        found = self.origins(record)
        self.assertEqual(found["etc/passwd"], ("generated", "package scripts"))
        self.assertEqual(found["lib/modules/1/modules.dep"],
                         ("generated", "depmod"))
        self.assertEqual(found["usr/bin/sh"], ("generated", "busybox"))
        self.assertEqual(found["opt/data"], ("unknown", None))
        self.assertEqual(record["review"], [
            "lib/modules/1/modules.dep", "opt/lib.so.1.2", "opt/script"])

        # Special files and linked directories are listed, but never opened.
        types = {entry["path"]: entry["type"] for entry in record["files"]}
        self.assertEqual(types["opt/pipe"], "special")
        self.assertEqual(types["opt/outside"], "link")
        self.assertEqual(messages, "test: 14 files, 3 to review\n")

    def test_failures(self):
        """Stop on a package without a source, and keep paths out of logs."""
        self.lock.write_text(json.dumps(LOCK | {"files": {}}))
        with self.assertRaisesRegex(SystemExit, "not in the lock"):
            self.run_main()
        self.lock.write_text(json.dumps(LOCK))
        (self.root / "lib/apk/db/installed").unlink()
        with self.assertRaises(SystemExit) as caught:
            self.run_main()
        self.assertNotIn("apk", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
