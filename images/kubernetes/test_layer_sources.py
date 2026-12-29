# SPDX-License-Identifier: GPL-2.0-only
"""Exercise layer source collection offline with synthetic reports."""

import contextlib
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import layer_sources
import sources
from test_sources import folder, pack, sums


# One Alpine recipe and one Debian source with an epoch in its version.
COMMIT = "a" * 40
VERSION = "1:2.0-1"
ALPINE, DEBIAN = f"alpine/main/demo/{COMMIT}", f"debian/zone-src/{VERSION}"
# The first layer has Alpine packages, the second Debian, the third none.
LAYERS = ["sha256:" + digit * 64 for digit in "123"]
# Fake service locations, spelled out to pin the exact request format.
RECIPE_URL = f"{sources.RECIPES}?sha={COMMIT}&path=main%2Fdemo"
DISTFILE_URL = f"{sources.DISTFILES}/v3.24/demo-1.0.tar.xz"
LISTING_URL = ("https://snapshot.debian.org/mr/package/zone-src/1%3A2.0-1"
               "/srcfiles?fileinfo=1")


def stored(data):
    """Return the snapshot location of the given contents."""
    return ("https://snapshot.debian.org/file/"
            + hashlib.sha1(data).hexdigest())


def listing(files):
    """Return a file list in which each file is in two archives."""
    return json.dumps({"fileinfo": {
        hashlib.sha1(data).hexdigest(): [{"name": name}, {"name": name}]
        for name, data in files.items()}}).encode()


class LayerSourceTests(unittest.TestCase):
    """Run the real commands against a fake download function."""

    def setUp(self):
        """Create both reports and the services' synthetic content."""
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.cache, self.lock = self.work / "cache", self.work / "lock.json"
        self.requests, self.remote = [], {}

        # Serve an Alpine recipe with one external input.
        tar = pack({"demo-1.0/COPYING": b"terms"}, "w:xz")
        build = ("pkgver=1.0\npkgrel=2\nsource=\"demo-1.0.tar.xz\"\n"
                 + sums({"demo-1.0.tar.xz": tar}))
        self.remote[RECIPE_URL] = folder("main", "demo", COMMIT,
                                         {"APKBUILD": build.encode()})
        self.remote[DISTFILE_URL] = tar

        # Serve a signed Debian description and the two files it names.
        self.files = {
            "zone-src_2.0.orig.tar.xz": pack({"zone/main.c": b"code"}, "w:xz"),
            "zone-src_2.0-1.debian.tar.xz": pack(
                {"debian/copyright": b"terms"}, "w:xz"),
        }
        self.publish(self.describe())

        for cpu in layer_sources.CPUS:
            self.write(cpu, self.report(cpu))
        patch = mock.patch.object(sources, "download", self.download)
        patch.start()
        self.addCleanup(patch.stop)

    def describe(self, version=VERSION):
        """Return a description in the form of a signed Debian .dsc file."""
        rows = "".join(
            f" {hashlib.sha256(data).hexdigest()} {len(data)} {name}\n"
            for name, data in self.files.items())
        return ("-----BEGIN PGP SIGNED MESSAGE-----\nHash: SHA512\n\n"
                f"Source: zone-src\nVersion: {version}\n"
                f"Checksums-Sha256:\n{rows}\n"
                "-----BEGIN PGP SIGNATURE-----\n\nnot checked\n"
                "-----END PGP SIGNATURE-----\n").encode()

    def publish(self, dsc):
        """Serve the given description with the current Debian files."""
        files = self.files | {"zone-src_2.0-1.dsc": dsc}
        self.remote[LISTING_URL] = listing(files)
        self.remote |= {stored(data): data for data in files.values()}

    def report(self, cpu):
        """Return a report with shared layers and repeated records."""
        apk, deb = (names[0] for names in layer_sources.CPUS[cpu].values())
        tool = {"manager": "apk", "package": "demo", "version": "1.0-r2",
                "arch": apk, "source": "demo", "commit": COMMIT,
                "license": "MIT"}
        zone = {"manager": "dpkg", "package": "zonedata", "arch": "all",
                "version": VERSION + "+b1", "source": f"zone-src ({VERSION})"}
        source = {"manager": "dpkg", "package": "zone-src", "arch": deb,
                  "version": VERSION}
        packages = [[tool, tool | {"package": "demo-doc", "arch": "noarch"}],
                    [zone, source, zone], None]
        return {
            "release": "v1", "cpu": cpu, "archiveSha256": "0" * 64,
            "imageListSha256": "1" * 64,
            "images": [{"name": "one", "layers": [LAYERS[0], LAYERS[2]]},
                       {"name": "two", "layers": [LAYERS[2], LAYERS[1],
                                                  LAYERS[2]]}],
            "layers": {digest: {"diffID": digest, "files": []}
                       | ({"packages": items} if items else {})
                       for digest, items in zip(LAYERS, packages)},
        }

    def write(self, cpu, report):
        """Save one report where the command expects it."""
        (self.work / f"{cpu}.json").write_text(json.dumps(report))

    def download(self, url, target, _limit):
        """Serve known URLs and record every request."""
        self.requests.append(url)
        if url not in self.remote:
            raise ValueError(f"HTTP 404: {url}")
        target.write_bytes(self.remote[url])

    def command(self, action, success=True):
        """Run one command and return its diagnostics."""
        argv = [action, str(self.cache), str(self.lock),
                str(self.work / "amd64.json"), str(self.work / "arm64.json")]
        output = io.StringIO()
        with (contextlib.redirect_stdout(output),
              contextlib.redirect_stderr(output)):
            if success:
                layer_sources.main(argv)
            else:
                with self.assertRaises(SystemExit) as caught:
                    layer_sources.main(argv)
                print(caught.exception)
        return output.getvalue()

    def test_round_trip(self):
        """Map every occurrence, then replay offline and in a new cache."""
        self.command("resolve")
        self.assertCountEqual(self.requests, self.remote)
        record = json.loads(self.lock.read_text())
        self.assertEqual(set(record["sources"]), {ALPINE, DEBIAN})
        for cpu in layer_sources.CPUS:
            layers = [record["layers"][f"{cpu}/{digest}"] for digest in LAYERS]
            self.assertEqual(
                [[item["source_record"] for item in layer["packages"]]
                 for layer in layers], [[ALPINE] * 2, [DEBIAN] * 3, []])
            self.assertEqual(layers[2]["occurrences"], [
                {"image": "one", "position": 1},
                {"image": "two", "position": 0},
                {"image": "two", "position": 2}])

        # Only the service that names files by SHA-1 adds it to the lock.
        for path, entry in record["files"].items():
            self.assertEqual("sha1" in entry, path.startswith("debian/"))

        # A complete cache needs no service, even for another proposal.
        self.requests.clear()
        self.command("verify")
        self.lock.rename(self.work / "first.json")
        self.command("resolve")
        self.assertEqual(self.requests, [])
        self.assertEqual(json.loads(self.lock.read_text()), record)

        # A reviewed lock fills an empty cache without the file listing.
        self.cache = self.work / "second"
        self.command("fetch")
        self.assertCountEqual(self.requests, self.remote.keys() - {LISTING_URL})

    def test_missing_file(self):
        """One missing Debian file yields no lock but keeps other work."""
        url = stored(self.files["zone-src_2.0.orig.tar.xz"])
        data = self.remote.pop(url)
        self.assertIn("1 of 2 sources failed", self.command("resolve", False))
        self.assertFalse(self.lock.exists())
        self.requests.clear()
        self.remote[url] = data
        self.command("resolve")
        self.assertEqual(self.requests, [url])

    def test_changed_content(self):
        """Reject content that disagrees with its name or description."""
        # The service returns other bytes than the SHA-1 name promises.
        url = stored(self.files["zone-src_2.0.orig.tar.xz"])
        good = self.remote[url]
        self.remote[url] = b"wrong"
        self.assertIn("sha1", self.command("resolve", False))
        self.remote[url] = good

        # The listing names a consistent file that the description rejects.
        dsc = self.describe()
        self.files["zone-src_2.0.orig.tar.xz"] = b"wrong"
        self.publish(dsc)
        self.cache = self.work / "listing"
        self.assertIn("sha256", self.command("resolve", False))

        # The description belongs to another version.
        self.publish(self.describe("1:2.0-2"))
        self.cache = self.work / "version"
        self.assertIn("another version", self.command("resolve", False))

        # An unsafe file name never becomes a cache path.
        self.remote[LISTING_URL] = listing({"../x.dsc": b""})
        self.cache = self.work / "unsafe"
        self.assertIn("invalid or ambiguous", self.command("resolve", False))

    def test_changed_report(self):
        """A new report requires a newly reviewed lock."""
        self.command("resolve")
        report = self.report("arm64")
        report["images"][0]["name"] = "renamed"
        self.write("arm64", report)
        output = self.command("verify", False)
        self.assertIn("reports: arm64", output)
        self.assertIn(f"layers: arm64/{LAYERS[0]}", output)
        self.assertNotIn("layers: amd64/", output)

    def test_invalid_reports(self):
        """Reject incomplete or inconsistent reports before any request."""
        def package(**changes):
            """Return a report whose first package record is changed."""
            report = self.report("arm64")
            report["layers"][LAYERS[0]]["packages"][0].update(changes)
            return report

        orphan = self.report("arm64")
        orphan["layers"]["sha256:" + "4" * 64] = {}
        for report in (
                self.report("amd64"), orphan,
                self.report("arm64") | {"release": "v2"},
                package(commit="abc"), package(arch="x86_64"),
                package(source="../demo"), package(license=""),
                package(manager="rpm"), package(url="https://example.invalid")):
            self.write("arm64", report)
            with self.assertRaises(ValueError):
                self.command("resolve")
        self.assertEqual(self.requests, [])


if __name__ == "__main__":
    unittest.main()
