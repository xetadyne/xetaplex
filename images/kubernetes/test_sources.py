# SPDX-License-Identifier: GPL-2.0-only
"""Check source identities and proxy policy using local fixtures."""

import base64
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
import urllib.request
from unittest.mock import patch
import zipfile

import root_sources
import sources


class SourceTests(unittest.TestCase):
    """Ensure report values cannot change destinations or waive digests."""

    def test_read_timeout(self):
        """Discard incomplete bytes and stop after a second timeout."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "source"
            pin = {"sha256": hashlib.sha256(b"ok").hexdigest(), "size": 2}

            def check(file):
                """Verify the replacement against the original pin."""
                sources.project(file, pin)

            with patch("urllib.request.build_opener") as build:
                request = build.return_value.open
                response = request.return_value.__enter__.return_value
                response.status = 200
                response.read.side_effect = [b"x", TimeoutError, b"ok", b""]
                sources.acquire("https://example.invalid", path, 2, check, True)
                self.assertEqual(path.read_bytes(), b"ok")
                self.assertEqual(request.call_count, 2)

                # A persistent outage or bad digest leaves no cached file.
                path.unlink()
                response.read.side_effect = TimeoutError
                with self.assertRaises(TimeoutError):
                    sources.acquire("https://example.invalid", path, 2, check, True)
                self.assertEqual(request.call_count, 4)
                response.read.side_effect = [b"no", b""]
                with self.assertRaisesRegex(ValueError, "digest"):
                    sources.acquire("https://example.invalid", path, 2, check, True)
                self.assertEqual(request.call_count, 5)
                self.assertFalse(path.exists())

    def test_root_sources(self):
        """Keep embedded utility inputs on the reviewed origins."""
        for name in ("../secret", "/x", "a/../b", "x/y?z", "x/.."):
            with self.assertRaises(ValueError):
                root_sources.origin(name)
        for name, host in [
                ("buildroot-2025.02.18.tar.gz", "codeload.github.com"),
                ("libnftnl/libnftnl-1.2.8.tar.xz", "www.netfilter.org"),
                ("busybox/busybox-1.37.0.tar.bz2", "sources.buildroot.net")]:
            self.assertTrue(root_sources.origin(name).startswith(f"https://{host}/"))

    def test_root_cache(self):
        """Check files offline and refuse to reuse them after a recipe change."""
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp)
            (cache / "projects").mkdir()
            (cache / "buildroot").mkdir()
            root = cache / "projects/k3s-root-example.tar.gz"
            root.write_bytes(b"root")
            digest = hashlib.sha256(b"root").hexdigest()
            pin = {"sha256": digest, "size": 4}
            projects = cache / "projects.json"
            projects.write_text(json.dumps({
                "k3s-io/k3s-root": dict(pin, commit="example")}))
            lock = cache / "lock.json"
            name = "linux/linux-6.6.156.tar.xz"
            entry = cache / "buildroot" / name
            entry.parent.mkdir()
            entry.write_bytes(b"root")
            lock.write_text(json.dumps({"k3sRoot": digest, "files": {name: pin}}))
            with (patch.object(sources, "PROJECTS", projects),
                  patch.object(root_sources, "LOCK", lock)):
                result = root_sources.collect(cache, False)
                self.assertEqual(result["files"][name]["url"],
                                 "https://cdn.kernel.org/pub/linux/kernel/v6.x/linux-6.6.156.tar.xz")
                entry.write_bytes(b"oops")
                with self.assertRaisesRegex(ValueError, "cannot verify linux/"):
                    root_sources.collect(cache, False)
                lock.write_text(json.dumps({"k3sRoot": "other"}))
                with self.assertRaisesRegex(ValueError, "review Buildroot"):
                    root_sources.collect(cache, False)

    def test_module(self):
        """Verify a case-sensitive module tree independently of ZIP order."""
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp)
            file = cache / "example.org/!demo/@v/v1.2.3.zip"
            file.parent.mkdir(parents=True)
            prefix = "example.org/Demo@v1.2.3/"
            with zipfile.ZipFile(file, "w") as archive:
                archive.writestr(prefix + "z", b"two")
                archive.writestr(prefix + "a", b"one")
            lines = "".join(
                f"{hashlib.sha256(body).hexdigest()}  {prefix}{name}\n"
                for name, body in (("a", b"one"), ("z", b"two")))
            digest = hashlib.sha256(lines.encode()).digest()
            pin = "h1:" + base64.b64encode(digest).decode()
            item = ("example.org/Demo", "v1.2.3", pin)
            self.assertEqual(sources.module(cache, item, False),
                             file.relative_to(cache).as_posix())
            with zipfile.ZipFile(file, "a") as archive:
                archive.writestr(prefix + "another", b"extra")
            with self.assertRaises(ValueError):
                sources.module(cache, item, False)

    def test_paths(self):
        """Reject unsafe paths before looking in the cache."""
        for name in ("..", "../bad", "example.org/../bad", "https://example.org"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                item = (name, "v1.0.0", "h1:" + "a" * 43 + "=")
                sources.module(Path("."), item, False)

    def test_redirect(self):
        """Reject downgrade, wrong storage and redirect chains offline."""
        handler = sources.SourceRedirect()
        request = urllib.request.Request("https://proxy.golang.org/example")
        approved = "https://storage.googleapis.com/proxy-golang-org-prod/a"
        next_request = handler.redirect_request(request, None, 302, "", {}, approved)
        self.assertEqual(next_request.full_url, approved)
        for target in (approved.replace("https:", "http:"),
                       approved.replace("storage.", "other."),
                       approved.replace("-prod", "-other")):
            with self.subTest(target=target), self.assertRaises(ValueError):
                handler.redirect_request(request, None, 302, "", {}, target)
        with self.assertRaises(ValueError):
            handler.redirect_request(next_request, None, 302, "", {}, approved)


if __name__ == "__main__":
    unittest.main()
