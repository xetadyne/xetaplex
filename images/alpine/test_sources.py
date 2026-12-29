# SPDX-License-Identifier: GPL-2.0-only
"""Exercise source collection offline with small synthetic recipes."""

import contextlib
import hashlib
import io
import json
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
from unittest import mock

import sources


# Two distinct revisions show that each origin keeps its own commit.
DEMO, LOCAL = "a" * 40, "b" * 40
# The patch is a recipe file. The tar is the only external input.
PATCH = b"--- a/main.c\n+++ b/main.c\n"
TARBALL = "demo-1.0.tar.xz"
# Fake service locations, spelled out to pin the exact request format.
DEMO_URL = f"{sources.RECIPES}?sha={DEMO}&path=main%2Fdemo"
LOCAL_URL = f"{sources.RECIPES}?sha={LOCAL}&path=community%2Flocal"
TAR_URL = f"{sources.DISTFILES}/v3.25/{TARBALL}"


def pack(files, mode, links=()):
    """Return a tar with the given regular files and symbolic links."""
    result = io.BytesIO()
    with tarfile.open(fileobj=result, mode=mode) as archive:
        for name, data in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
        for name, target in links:
            member = tarfile.TarInfo(name)
            member.type, member.linkname = tarfile.SYMTYPE, target
            archive.addfile(member)
    return result.getvalue()


def folder(repo, origin, commit, files, links=()):
    """Return a recipe archive with the service's directory prefix."""
    prefix = f"aports-{commit}-{commit}-{repo}-{origin}/{repo}/{origin}/"
    return pack({prefix + name: data for name, data in files.items()}, "w:gz",
                [(prefix + name, target) for name, target in links])


def sums(files):
    """Return a sha512sums assignment for the given contents."""
    rows = [f"{hashlib.sha512(data).hexdigest()}  {name}\n"
            for name, data in files.items()]
    return 'sha512sums="\n' + "".join(rows) + '"\n'


class SourceTests(unittest.TestCase):
    """Run the real commands against a fake download function."""

    def setUp(self):
        """Create both package locks and the services' synthetic content."""
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.cache, self.lock = self.work / "cache", self.work / "sources.json"
        self.requests = []

        # Include notices, a source file named like one, and unrelated code.
        self.tar = pack({
            "demo-1.0/COPYING3.LIB": b"terms",
            "demo-1.0/LICENSES/MIT": b"more terms",
            "demo-1.0/license.c": b"code",
            "demo-1.0/main.c": b"code",
        }, "w:xz")
        build = ("pkgver=1.0\npkgrel=2\noptions=\"!check net\"\n"
                 "source=\"https://upstream.invalid/demo-$pkgver.tar.xz\n"
                 "\tfix.patch\"\n"
                 + sums({TARBALL: self.tar, "fix.patch": PATCH}))
        self.demo = {"APKBUILD": build.encode(), "fix.patch": PATCH}
        self.remote = {
            DEMO_URL: folder("main", "demo", DEMO, self.demo),
            LOCAL_URL: folder("community", "local", LOCAL,
                              {"APKBUILD": b"pkgver=3\npkgrel=0\n"},
                              [("local.post-upgrade", "local.post-install")]),
            TAR_URL: self.tar,
        }

        # The second package is noarch and exists in both architectures.
        for leaf, arch in sources.LOCKS.items():
            files = {}
            for repo, origin, commit, version, cpu in (
                    ("main", "demo", DEMO, "1.0-r2", arch),
                    ("community", "local", LOCAL, "3-r0", "noarch")):
                files[f"{repo}/{arch}/{origin}-{version}.apk"] = {
                    "arch": cpu, "commit": commit, "license": "MIT",
                    "origin": origin, "package": origin, "sha256": "0" * 64,
                    "version": version}
            (self.work / leaf).write_text(
                json.dumps({"arch": arch, "files": files}))
        for name, value in (("LOCK_DIR", self.work),
                            ("download", self.download)):
            patch = mock.patch.object(sources, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def download(self, url, target, _limit):
        """Serve known URLs and record every request."""
        self.requests.append(url)
        if url not in self.remote:
            raise ValueError(f"HTTP 404: {url}")
        target.write_bytes(self.remote[url])

    def command(self, action, success=True):
        """Run one command and return its diagnostics."""
        output = io.StringIO()
        with (contextlib.redirect_stdout(output),
              contextlib.redirect_stderr(output)):
            if success:
                sources.main([action, str(self.cache), str(self.lock)])
            else:
                with self.assertRaises(SystemExit) as caught:
                    sources.main([action, str(self.cache), str(self.lock)])
                print(caught.exception)
        return output.getvalue()

    def test_round_trip(self):
        """The lock maps both CPUs, and replays offline and in a new cache."""
        notes = self.command("resolve")
        self.assertIn(f"build-time downloads: main/demo/{DEMO}", notes)
        self.assertIn(f"none found by name: community/local/{LOCAL}", notes)
        self.assertCountEqual(self.requests, self.remote)
        record = json.loads(self.lock.read_text())
        demo = record["sources"][f"main/demo/{DEMO}"]
        self.assertEqual(set(demo["packages"]), {
            "main/x86_64/demo-1.0-r2.apk", "main/aarch64/demo-1.0-r2.apk"})
        self.assertEqual(demo["inputs"], {
            TARBALL: f"distfiles/v3.25/{TARBALL}", "fix.patch": "recipe"})
        self.assertEqual(set(demo["notices"][TARBALL]), {
            "demo-1.0/COPYING3.LIB", "demo-1.0/LICENSES/MIT"})

        # A complete cache needs no service, even for another proposal.
        self.requests.clear()
        self.command("verify")
        self.lock.rename(self.work / "first.json")
        self.command("resolve")
        self.assertEqual(self.requests, [])
        self.assertEqual(json.loads(self.lock.read_text()), record)

        # A reviewed lock can also fill an empty cache.
        self.cache = self.work / "second"
        self.command("fetch")
        self.assertCountEqual(self.requests, self.remote)

    def test_missing_input(self):
        """One missing file yields no lock but keeps all other downloads."""
        del self.remote[TAR_URL]
        self.assertIn("1 of 2 sources failed", self.command("resolve", False))
        self.assertFalse(self.lock.exists())
        self.assertIn(LOCAL_URL, self.requests)

        # Retrying requests only what is still missing.
        self.requests.clear()
        self.remote[TAR_URL] = self.tar
        self.command("resolve")
        self.assertEqual(self.requests, [TAR_URL])

    def test_changed_content(self):
        """Reject wrong files from a service, a recipe or the cache."""
        self.remote[TAR_URL] = b"wrong"
        self.assertIn("(sha512)", self.command("resolve", False))
        self.remote[TAR_URL] = self.tar
        good = self.remote[DEMO_URL]
        self.remote[DEMO_URL] = folder("main", "demo", DEMO,
                                       self.demo | {"fix.patch": b"wrong"})
        self.cache = self.work / "clean"
        self.assertIn("changed recipe file", self.command("resolve", False))
        self.remote[DEMO_URL] = good
        self.cache = self.work / "final"
        self.command("resolve")

        # An edited cache fails offline and is never silently replaced.
        path = self.cache / f"distfiles/v3.25/{TARBALL}"
        path.write_bytes(b"wrong")
        self.command("verify", False)
        self.command("fetch", False)
        self.assertEqual(path.read_bytes(), b"wrong")

    def test_changed_mapping(self):
        """A package lock update requires a newly reviewed source lock."""
        self.command("resolve")
        path = self.work / "arm64.json"
        path.write_text(path.read_text().replace('"MIT"', '"ISC"'))
        output = self.command("verify", False)
        self.assertIn("package_locks: arm64.json", output)
        self.assertIn(f"sources: main/demo/{DEMO}", output)

    def test_recipe_paths(self):
        """Reject other revisions, traversal and links out of the folder."""
        path = self.work / "recipe.tar.gz"
        for data in (
                folder("main", "demo", LOCAL, self.demo),
                folder("main", "demo", DEMO, self.demo | {"../x": b""}),
                folder("main", "demo", DEMO, self.demo, [("x", "../y")]),
                folder("main", "demo", DEMO, {"README": b""})):
            path.write_bytes(data)
            with self.assertRaises(ValueError):
                sources.recipe(path, "main", "demo", DEMO)

    def test_checksums(self):
        """Use the last literal block and reject anything needing a shell."""
        final = sums({"new": b"new"})
        self.assertEqual(set(sources.checksums(sums({"old": b""}) + final)),
                         {"new"})
        for text in ('sha512sums="$(cat sums)"\n', 'source="file"\n',
                     'source="file"\nsha512sums="\n'):
            with self.assertRaises(ValueError):
                sources.checksums(text)


class DownloadTests(unittest.TestCase):
    """Check how curl is run without starting it."""

    def test_direct_only(self):
        """Ignore settings and proxies, and reject redirects and errors."""
        for code, status, accepted in ((0, "200", True), (0, "302", False),
                                       (22, "404", False)):
            result = subprocess.CompletedProcess([], code, stdout=status)
            with mock.patch.object(subprocess, "run",
                                   return_value=result) as run:
                if accepted:
                    sources.download(TAR_URL, "target", 1)
                else:
                    with self.assertRaises(ValueError):
                        sources.download(TAR_URL, "target", 1)
            command = run.call_args.args[0]
            self.assertEqual(command[1], "-qfsS")
            self.assertEqual(command[command.index("--noproxy") + 1], "*")
            self.assertNotIn("--location", command)


if __name__ == "__main__":
    unittest.main()
