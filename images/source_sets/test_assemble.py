# SPDX-License-Identifier: GPL-2.0-only
"""Check source set assembly offline with local locks and small fixtures."""

import contextlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import zipfile

# Isolated mode adds no script directory, so locate the tested modules here.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import assemble  # noqa: E402
import plan as plans  # noqa: E402


COMMIT = "a" * 40
# The fake set used for command tests needs an answer to this item.
ITEM = "static-code/1"


class LoosePlan(plans.Plan):
    """Accept absent files, so real locks can be mapped without a cache."""

    def add(self, name, path, expected=None):
        """Record the path that a complete cache would provide."""
        self.files[name] = (path, expected)

    def notices(self, name, accept):
        """Assume that every archive has a notice."""
        return True


class TestCase(unittest.TestCase):
    """Give every test its own directory."""

    def setUp(self):
        """Create the directory and remove it after the test."""
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def plan(self, name="kernel", kind=plans.Plan):
        """Return an empty plan with its own place for generated files."""
        return kind(name, Path(tempfile.mkdtemp(dir=self.root)))

    def write(self, name, content):
        """Create a file with text or JSON below the test directory."""
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content if isinstance(content, str)
                        else json.dumps(content))
        return path


class MappingTests(TestCase):
    """Map the reviewed locks of this tree to the disks that ship them."""

    def mapped(self, name):
        """Run one set without its collectors and return the plan."""
        plan = self.plan(name, LoosePlan)
        plan.commit = COMMIT

        def verify(script, *args):
            """Stand in for the checked pause layer and the other reports."""
            if script.endswith("pause_sources.py"):
                return json.dumps(dict.fromkeys(assemble.CPUS, "sha256:3"))
            return "{}"

        with (patch.object(assemble, "run", side_effect=verify),
              patch.object(assemble.dashboard, "include"),
              patch.object(assemble, "embedded_files", return_value=[])):
            assemble.SETS[name](plan, self.root / "inputs")

        # Every component must lead to a file that the archive would have.
        self.assertTrue(plan.components)
        for _, _, path in plan.components:
            self.assertIn(path, plan.files)
        return plan

    def disks(self, plan, name):
        """Return all disks of a component, across its versions."""
        return set().union(*(images for key, images in plan.components.items()
                             if key[0] == name))

    def test_runtime(self):
        """Map static inputs only to the disks where they are used."""
        tools = json.loads((assemble.HERE / "toolchains.json").read_bytes())
        for name, disks in assemble.DISKS.items():
            if name not in ("alpine", "kubernetes"):
                continue
            plan = self.plan(name, LoosePlan)
            for compiler, pin in tools.items():
                plan.add(f"go/{compiler}.src.tar.gz", None, pin["sha256"])
            with patch.object(assemble, "run", return_value=""):
                assemble.runtime(plan, self.root)
            self.assertEqual(plan.problems, [])
            for shared in ("utmps", "skalibs"):
                self.assertEqual(self.disks(plan, shared),
                                 set(assemble.images(disks)))
            target = ["container"] if name == "alpine" else []
            self.assertEqual(self.disks(plan, "musl"), set(assemble.images(target)))
            if name == "kubernetes":
                self.assertFalse(self.disks(plan, "libseccomp"))
                self.assertIn("runtime/distfiles/v3.24/libseccomp-2.6.1.tar.gz",
                              plan.files)
            for extra in ("rust", "go"):
                expected = assemble.images(["container"]) if name == "alpine" else []
                self.assertEqual(self.disks(plan, extra), set(expected))
            self.assertIn("LICENSES/MIT.txt", plan.files)
            pending = [key for key in plan.open
                       if key.startswith("build-downloads/runtime/main/rust/")]
            self.assertEqual(len(pending), int(name == "alpine"))

    def test_runtime_go_mismatch(self):
        """Never silently substitute a different Go runtime archive."""
        plan = self.plan("alpine", LoosePlan)
        plan.add("go/go1.27.4.src.tar.gz", None, "0" * 64)
        with patch.object(assemble, "run", return_value=""):
            assemble.runtime(plan, self.root)
        self.assertEqual(len(plan.problems), 2)
        self.assertTrue(all("Go runtime" in item for item in plan.problems))

    def test_alpine(self):
        """Follow package groups into disks, including the shared initramfs."""
        plan = self.mapped("alpine")
        self.assertEqual(plan.problems, [])
        self.assertEqual(self.disks(plan, "busybox"),
                         set(assemble.images(assemble.KINDS)))
        self.assertEqual(self.disks(plan, "docker-engine"),
                         set(assemble.images(["container"])))
        self.assertEqual(self.disks(plan, "xfsprogs"),
                         set(assemble.images(["utility"])))

        # The gaps that the lock records must reach a person.
        for start in ("build-downloads/alpine/community/containerd/",
                      "notices/alpine/main/alpine-keys/", "static-code/"):
            self.assertTrue(any(item.startswith(start) for item in plan.open))

    def test_debian(self):
        """Include sources and signed indexes, but no binary packages."""
        plan = self.mapped("debian")
        self.assertEqual(self.disks(plan, "bash"),
                         set(assemble.images(["debian"])))
        self.assertIn("debian/dists/trixie/InRelease", plan.files)
        self.assertIn("LICENSES/arm64/bash/copyright", plan.files)
        self.assertFalse([name for name in plan.files
                          if name.endswith(".deb")])

        # Both retained builds are absent here.
        self.assertTrue(any(problem.startswith("arm64 Debian build:")
                            for problem in plan.problems))

    def test_debian_embedded(self):
        """Require the Debian notices for code compiled into packages."""
        archive = next(source["dsc"].removesuffix(".dsc") + ".debian.tar.xz"
                       for source in json.loads((
                           assemble.ROOT / "images/debian/locks/amd64.json"
                       ).read_bytes())["sources"] if source["name"] == "rustc")

        def check(name, accept):
            """Model an archive whose packaging copyright file is absent."""
            self.assertTrue(accept("debian/copyright"))
            self.assertFalse(accept("example/copyright"))
            return name != archive

        with patch.object(LoosePlan, "notices", side_effect=check):
            plan = self.mapped("debian")
        self.assertEqual(list(plan.open), [f"notices/{archive}"])

    def test_dashboard(self):
        """Map copied scripts too and reject a changed dashboard project."""
        plan = self.plan("kubernetes", LoosePlan)
        dashboard = assemble.dashboard
        with (patch.object(dashboard.sources, "check"),
              patch.object(dashboard, "icons"),
              patch.object(plan, "notices", side_effect=lambda name, accept:
                           "react-remove-scroll-bar/" not in name)):
            dashboard.include(plan, self.root)
        self.assertFalse(plan.open)
        self.assertIn("LICENSES/dashboard/react-remove-scroll-bar.txt", plan.files)
        self.assertEqual(self.disks(plan, "npm/msw"),
                         set(assemble.images(["kubernetes"])))

        # A new project may change the set of copied and bundled files.
        path = self.write("changed.json", {"project": "b" * 64})
        with patch.object(dashboard, "LOCK", path):
            with self.assertRaisesRegex(ValueError, "review the new"):
                dashboard.inventory()

    def test_dashboard_icons(self):
        """Keep the required icon sets, library and notices only."""
        source = self.root / "icons.tgz"
        expected = {"package/LICENSE", "package/lib/base.js"}
        expected.update(f"package/{name}/index.js"
                        for name in ("bs", "fi", "fa6", "lia"))
        with tarfile.open(source, "w:gz") as archive:
            for path in sorted(expected | {"package/other/index.js"}):
                archive.addfile(tarfile.TarInfo(path))

        # Ignore unrelated families and reject a missing required one.
        target = self.root / "icons.tar"
        assemble.dashboard.icons(source, target)
        with tarfile.open(target) as archive:
            self.assertEqual(set(archive.getnames()), expected)
        with patch.object(assemble.dashboard, "FAMILIES", {"new"}):
            with self.assertRaisesRegex(ValueError, "missing dashboard"):
                assemble.dashboard.icons(source, self.root / "new.tar")

    def test_changed_script(self):
        """Reject a source that differs from a script in the guest."""
        self.write("executable-amd64.json", {"archive": {"files": [
            {"path": "bin/check-config", "sha256": "0" * 64}]}})

        # The entry is present but its bytes no longer match.
        def source(path, leaf, accept):
            """Supply one regular file as if read from the pinned archive."""
            name = path.name.removesuffix(".tar.gz") + "/contrib/util/check-config.sh"
            self.assertTrue(accept(name))
            yield name, io.BytesIO(b"changed")

        with (patch.object(assemble, "members", source),
              self.assertRaisesRegex(ValueError, "bin/check-config differs")):
            assemble.embedded_files(self.root, self.root)

    def test_kubernetes(self):
        """Map modules per CPU and expose what the reports cannot identify."""
        pins = json.loads((assemble.ROOT / "images/kubernetes/busybox.json")
                          .read_bytes())["images"]
        busybox = {cpu: f"sha256:{pin['layerSha256']}"
                   for cpu, pin in pins.items()}

        def report(cpu, *dependencies):
            """Write both inventory reports with one Go program."""
            go = {"GoVersion": "go1.25.4", "Deps": list(dependencies)}
            tool = {"path": "bin/tool", "elf": True}
            self.write(f"inputs/reports/executable-{cpu}.json", {
                "launcher": {"GoVersion": "go1.25.4", "Deps": None},
                "pin": {"dataSha256": cpu * 2}, "archive": {"files": [tool]}})
            self.write(f"inputs/reports/k3s-{cpu}.json", {"layers": {
                busybox[cpu]: {"files": [tool]},
                "sha256:3": {"files": [{"path": "pause", "elf": True}]},
                "sha256:1": {"files": [{"path": "app", "elf": True, "go": go}]},
                "sha256:2": {"files": [tool], "packages": [{}]}}})

        # A replacement wins over the module that it replaces.
        module = {"Path": "example.org/Lib", "Version": "v1.0.0", "Sum": "h1:x"}
        report("amd64", module, {"Path": "example.org/old", "Version": "v0.1.0",
                                 "Sum": "h1:y", "Replace": {
                                     "Path": "./local", "Version": ""}})
        report("arm64")
        plan = self.mapped("kubernetes")
        self.assertEqual(plan.problems, [])
        path = "kubernetes/modules/example.org/!lib/@v/v1.0.0.zip"
        self.assertEqual(
            plan.components["example.org/Lib", "v1.0.0", path],
            {"xetaplex-kubernetes-amd64.img.zst"})
        self.assertEqual(self.disks(plan, "example.org/old"), set())
        self.assertEqual(self.disks(plan, "k3s-io/k3s"),
                         set(assemble.images(["kubernetes"])))

        # Retain reference recipes without attributing their commit to a disk.
        self.assertTrue(any(p.startswith("kubernetes/projects/distroless-")
                            for p in plan.files))
        self.assertEqual(self.disks(plan, "GoogleContainerTools/distroless"),
                         set())

        # A layer with a package database does not list its known programs.
        self.assertEqual(plan.open["module-without-sum/./local@"]["details"],
                         ["amd64 app"])
        self.assertIn("go-toolchain/go1.25.4", plan.open)
        self.assertEqual(
            {item for item in plan.open if item.startswith("unknown-")},
            {f"unknown-programs/{cpu}/{layer}" for cpu in assemble.CPUS
             for layer in (cpu * 2, busybox[cpu])})

        # Collected sources change the reason, but never close an item.
        for layer, folder in (("arm64arm64", "kubernetes/buildroot has"),
                              (busybox["arm64"], "busybox has")):
            entry = plan.open[f"unknown-programs/arm64/{layer}"]
            self.assertTrue(entry["reason"].startswith(folder))
            self.assertEqual(entry["details"], ["bin/tool"])
        for start in ("buildroot-inputs/", "busybox-inputs/", "static-code/",
                      "other-files/", "build-inputs/"):
            self.assertTrue(any(item.startswith(start) for item in plan.open))

    def test_embedded_tools(self):
        """Map both BusyBox versions, but not sources that are not shipped."""
        for cpu in assemble.CPUS:
            self.write(f"inputs/reports/k3s-{cpu}.json", {"layers": {
                "sha256:3": {"files": [{"path": "pause", "elf": True}]}}})
            self.write(f"inputs/reports/executable-{cpu}.json", {
                "launcher": {"GoVersion": "go1.25.4", "Deps": []},
                "pin": {"dataSha256": cpu}, "archive": {"files": []}})
        plan = self.mapped("kubernetes")
        self.assertEqual(plan.problems, [])
        self.assertEqual(self.disks(plan, "pause"),
                         set(assemble.images(["kubernetes"])))
        for package in ("gcc-10-cross", "cross-toolchain-base"):
            self.assertEqual(self.disks(plan, package),
                             set(assemble.images(["kubernetes"], ["arm64"])))
        for cpu, version in (("amd64", "2.31-13+deb11u13"), ("arm64", "2.31-9")):
            package = f"glibc_{version}"
            path = f"pause/debian/{package}/{package}.dsc"
            self.assertEqual(plan.components["glibc", version, path],
                             set(assemble.images(["kubernetes"], [cpu])))
        paths = {(name, version): path
                 for name, version, path in plan.components}
        for name, version, path in (
                ("busybox", "1.37.0",
                 "kubernetes/buildroot/busybox/busybox-1.37.0.tar.bz2"),
                ("busybox", "1.38.0", "busybox/busybox-1.38.0.tar.bz2"),
                ("glibc", "2.41-12+deb13u4", "busybox/debian/glibc_2.41-12+"
                 "deb13u4/glibc_2.41-12+deb13u4.dsc"),
                ("libslirp", "v4.8.0",
                 "kubernetes/buildroot/slirp/libslirp-v4.8.0.tar.bz2")):
            self.assertEqual(paths[name, version], path)
        self.assertFalse({"linux", "buildroot", "binutils", "ccache"} &
                         {name for name, _ in paths})
        self.assertIn("kubernetes/buildroot/binutils/binutils-2.44.tar.xz",
                      plan.files)
        self.assertIn("kubernetes/buildroot/linux/linux-6.6.156.tar.xz",
                      plan.files)

    def test_program_versions(self):
        """Read versions from names, or the commit from an archive URL."""
        for name, expected in (
                ("serde_json-1.0.2.crate", ("serde_json", "1.0.2")),
                ("rustc-1.100.1-src.tar.xz", ("rustc", "1.100.1")),
                ("musl-cross-make.tar.gz", ("musl-cross-make", COMMIT))):
            self.assertEqual(assemble.program_version(
                name, f"https://example.org/{COMMIT}"), expected)


class CollectorTests(TestCase):
    """Connect the existing collectors without trusting their inputs."""

    def test_start(self):
        """Start every collector that the command runs, with its imports."""
        for script in ("program_sources", "alpine/sources", "source_sets/runtime",
                       "kubernetes/sources", "kubernetes/layer_sources",
                       "kubernetes/pause_sources",
                       "kubernetes/busybox_sources", "kubernetes/root_sources"):
            with self.subTest(script=script):
                self.assertIn("usage:", assemble.run(f"images/{script}.py",
                                                     "--help"))

    def test_reviewed(self):
        """Require the reviewed digest of every single inventory."""
        paths = {(kind, cpu): self.write(f"{kind}-{cpu}.json", kind + cpu)
                 for kind in ("k3s", "executable") for cpu in assemble.CPUS}
        lock = {"reports": {cpu: {"sha256": plans.digest(paths["k3s", cpu])}
                            for cpu in assemble.CPUS}}
        pins = {cpu: plans.digest(paths["executable", cpu])
                for cpu in assemble.CPUS}
        with patch.object(assemble, "EXECUTABLES", pins):
            self.assertTrue(assemble.reviewed(self.plan(), self.root, lock))
            for path in paths.values():
                good = path.read_text()
                path.write_text("changed")
                plan = self.plan()
                self.assertFalse(assemble.reviewed(plan, self.root, lock))
                self.assertIn("wrong SHA-256", plan.problems[0])
                path.write_text(good)

    def test_unreviewed(self):
        """Never pass an unknown inventory to a parser."""
        for cpu in assemble.CPUS:
            self.write(f"inputs/reports/k3s-{cpu}.json", "not JSON")
            self.write(f"inputs/reports/executable-{cpu}.json", "not JSON")
        plan = self.plan("kubernetes")
        with patch.object(assemble, "run", return_value="{}") as run:
            assemble.kubernetes(plan, self.root / "inputs")
        self.assertEqual([call.args[0] for call in run.call_args_list],
                         ["images/kubernetes/root_sources.py"])
        for cpu in assemble.CPUS:
            self.assertTrue(any(
                problem.startswith(f"records/executable-{cpu}.json: ")
                and "wrong SHA-256" in problem for problem in plan.problems))
        self.assertFalse(any("JSONDecodeError" in problem
                             for problem in plan.problems))


class KernelTests(TestCase):
    """Tie the recorded configurations to this tree."""

    def test_build(self):
        """Reject other commits, changed files and missing settings."""
        linux = assemble.load("kernel/build.py")
        config = "".join((assemble.ROOT / "kernel/config" / name).read_text()
                         for name in ("common", "arm64"))
        for commit, text, extra, problem in (
                (COMMIT, config + "CONFIG_EXTRA=y\n", "", None),
                ("b" * 40, config, "", "another commit"),
                (COMMIT, config, "# changed\n", "does not match SHA256SUMS"),
                (COMMIT, config.replace("CONFIG_ARM_GIC_V3=y\n", ""), "",
                 "lacks CONFIG_ARM_GIC_V3=y")):
            # Use the layout of the workflow result.
            self.write("arm64/commit", commit + "\n")
            self.write("arm64/packages.tsv", "gcc\t13\n")
            paths = [self.write(f"arm64/native/payload/{name}", content)
                     for name, content in (("kernel.config", text),
                                           ("kernel.release",
                                            linux.RELEASE + "\n"))]
            self.write("arm64/SHA256SUMS", "".join(
                f"{plans.digest(path)}  native/payload/{path.name}\n"
                for path in paths))
            paths[0].write_text(text + extra)

            plan = self.plan()
            plan.commit = COMMIT
            assemble.kernel_build(plan, linux, self.root / "arm64", "arm64")
            if problem:
                self.assertIn(problem, "".join(plan.problems))
            else:
                self.assertEqual(plan.problems, [])
                self.assertEqual(set(plan.files), {
                    "linux/kernel-arm64.config", "linux/builder-arm64.tsv",
                    "linux/build-arm64.sha256"})


class PlanTests(TestCase):
    """Check files before they can enter an archive."""

    def test_files(self):
        """Reject unsafe names, links, wrong digests and conflicting files."""
        path = self.write("file", "one")
        link = self.root / "link"
        link.symlink_to(path)
        plan = self.plan()
        good = plans.digest(path)
        plan.add("a/file", path, good)
        plan.add("a/file", self.root / "absent", good)
        self.assertEqual((plan.problems, list(plan.files)), ([], ["a/file"]))
        for name, source, expected in (
                ("../file", path, good), ("/file", path, good),
                ("a b", path, good), ("link", link, good),
                ("missing", self.root / "absent", None),
                ("wrong", path, "0" * 64), ("a/file", path, "0" * 64)):
            before = len(plan.problems)
            plan.add(name, source, expected)
            self.assertEqual(len(plan.problems), before + 1, name)
        self.assertEqual(list(plan.files), ["a/file"])

    @unittest.skipUnless(shutil.which("zstd"), "zstd is not installed")
    def test_vendor_notices(self):
        """Copy vendor terms from a pinned tar and reject damaged frames."""
        source = self.root / "vendor.tar"
        with tarfile.open(source, "w") as archive:
            entry = tarfile.TarInfo("vendor/lib/LICENSE")
            entry.size = 5
            archive.addfile(entry, io.BytesIO(b"terms"))
        name = "vendor.tar.zst"
        path = self.root / name
        subprocess.run(["zstd", "-q", "-o", path, source], check=True)
        lock = {"files": {name: {"sha256": plans.digest(path)}},
                "sources": {"lib": {"inputs": {name: name},
                                    "notices": {name: None}}}}
        plan = self.plan()
        assemble.locked(plan, "lib", self.root, lock)
        self.assertEqual((plan.problems, plan.open), ([], {}))
        text = plan.files[f"LICENSES/lib/{name}.txt"][0].read_text()
        self.assertIn("terms", text)

        # A valid archive without terms still needs manual review.
        with tarfile.open(source, "w"):
            pass
        path.unlink()
        subprocess.run(["zstd", "-q", "-o", path, source], check=True)
        lock["files"][name]["sha256"] = plans.digest(path)
        empty = self.plan()
        assemble.locked(empty, "lib", self.root, lock)
        self.assertEqual(empty.problems, [])
        self.assertIn("notices/lib/lib", empty.open)

        # Give the collector an authentic digest for an incomplete frame.
        path.write_bytes(path.read_bytes()[:-1])
        lock["files"][name]["sha256"] = plans.digest(path)
        broken = self.plan()
        assemble.locked(broken, "lib", self.root, lock)
        self.assertTrue(broken.problems)
        self.assertNotIn(f"LICENSES/lib/{name}.txt", broken.files)

    def test_notices(self):
        """Copy texts from tar and zip files without using member paths."""
        tar, archive = self.root / "x.tar.gz", self.root / "x.zip"
        with tarfile.open(tar, "w:gz") as out:
            for name, data in (("../x/COPYING", b"terms"), ("x/a.c", b"code")):
                member = tarfile.TarInfo(name)
                member.size = len(data)
                out.addfile(member, io.BytesIO(data))
        with zipfile.ZipFile(archive, "w") as out:
            out.writestr("x@v1/LICENSE", "terms")
            out.writestr("x@v1/license.go", "code")

        for path in (tar, archive):
            plan = self.plan()
            plan.add(path.name, path)
            self.assertTrue(plan.notices(path.name, plans.is_notice))
            text = plan.files[f"LICENSES/{path.name}.txt"][0].read_text()
            self.assertIn("terms", text)
            self.assertNotIn("code", text)
            self.assertEqual(plan.problems, [])

        # An archive without a text is different from an unreadable one.
        plan = self.plan()
        plan.add("x.zip", archive)
        self.assertFalse(plan.notices("x.zip", lambda name: False))
        plan.add("bad.zip", self.write("bad.zip", "not a zip"))
        self.assertTrue(plan.notices("bad.zip", plans.is_notice))
        self.assertEqual(len(plan.problems), 1)

    @unittest.skipUnless(shutil.which("zstd"), "zstd is not installed")
    def test_archive(self):
        """Write the same bytes for any input order and support long paths."""
        one, two = self.write("one", "1"), self.write("two", "2")
        long = "/".join(["directory" * 12] * 3)
        files = {long: (one, None), "a": (two, None)}
        results = []
        for name, order in (("x", files), ("y", dict(reversed(files.items())))):
            plans.write_archive(order, 1000, self.root / name)
            results.append((self.root / name).read_bytes())
        self.assertEqual(*results)

        data = subprocess.check_output(["zstd", "-dc", self.root / "x"])
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            self.assertEqual(
                [(m.name, m.isreg(), m.mtime, m.uid, m.mode)
                 for m in archive],
                [(name, True, 1000, 0, 0o644) for name in ("a", long)])


class CheckoutTests(TestCase):
    """Require clean public commits or an exact local development commit."""

    def git(self, *arguments):
        """Run Git in the test repository without signing commits."""
        subprocess.run(
            ["git", "-C", self.repo, "-c", "user.name=Test",
             "-c", "user.email=test@example.org", "-c", "commit.gpgsign=false",
             "-c", "core.hooksPath=/dev/null", *arguments],
            check=True, stdout=subprocess.DEVNULL)

    def problems(self, local_commit=None):
        """Return a plan of the current repository state and its problems."""
        plan = self.plan()
        with patch.object(plans, "ROOT", self.repo):
            plans.checkout(plan, local_commit)
        return plan, "".join(plan.problems)

    def test_source(self):
        """Refuse local changes, unpublished commits and other remotes."""
        self.repo = self.root / "repo"
        self.write("repo/COPYING", "terms")
        self.git("init", "-q")
        self.git("add", "COPYING")
        self.git("commit", "-qm", "one")
        self.git("remote", "add", "origin", plans.REPOSITORY + ".git")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        plan, problems = self.problems()
        self.assertEqual(problems, "")
        self.assertIn("LICENSES/xetaplex.tar.txt", plan.files)
        with tarfile.open(plan.files["xetaplex.tar"][0]) as archive:
            self.assertIn("xetaplex/COPYING", archive.getnames())

        # An untracked file could have changed the images.
        extra = self.write("repo/extra", "x")
        self.assertIn("uncommitted changes", self.problems()[1])
        extra.unlink()
        self.git("remote", "set-url", "origin", "https://example.org/x.git")
        self.assertIn("not in a fetched main", self.problems()[1])
        self.git("remote", "set-url", "origin", plans.REPOSITORY)
        self.git("commit", "-qm", "two", "--allow-empty")
        plan, problems = self.problems()
        self.assertIn("not in a fetched main", problems)
        self.assertNotIn("xetaplex.tar", plan.files)

        # A private build still requires an exact, clean committed tree.
        head = plan.commit
        local, problems = self.problems(head)
        self.assertEqual(problems, "")
        self.assertEqual(local.files["records/commit"][0].read_text(), head + "\n")
        self.assertIn("xetaplex.tar", local.files)
        for other in (head[:12], "0" * 40, ""):
            self.assertIn("full HEAD", self.problems(other)[1])
        self.write("repo/extra", "uncommitted")
        self.assertIn("uncommitted", self.problems(head)[1])


class CommandTests(TestCase):
    """Run both commands with a small set in place of the real one."""

    def setUp(self):
        """Provide one upstream file and leave one item open."""
        super().setUp()
        self.write("inputs/demo.tar", "source")

        def fake(plan, inputs):
            """Add the file, a component and an item like a real set."""
            plan.add("upstream/demo.tar", inputs / "demo.tar")
            plan.component("demo", "1", "upstream/demo.tar",
                           assemble.images(["debian"]))
            plan.ask(ITEM, "not collected")

        def checkout(plan, local_commit):
            """Use a fixed commit without requiring a public checkout."""
            self.requested = local_commit
            plan.commit, plan.time = COMMIT, 1000

        for name, value in (("SETS", {"debian": fake}),
                            ("checkout", checkout)):
            change = patch.object(assemble, name, value)
            change.start()
            self.addCleanup(change.stop)

    def command(self, action, *options):
        """Run a command and return its failure text, if any."""
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            try:
                assemble.main([action, "debian", str(self.root / "inputs"),
                               str(self.root / "out"), *options])
            except SystemExit as error:
                return str(error)
        return ""

    def answer(self, **changes):
        """Write a complete review record with optional changes."""
        path = self.write("inputs/review/debian/additions/notes.txt", "terms")
        self.write("inputs/review/debian/review.json", {
            "schema": 1,
            "files": {"additions/notes.txt": plans.digest(path)},
            "components": [{
                "name": "static", "version": "2", "path": "additions/notes.txt",
                "images": ["xetaplex-debian-arm64.img.zst"]}],
            "resolved": [{"items": [ITEM], "note": "Has its own source.",
                          "paths": ["additions/notes.txt"]}],
        } | changes)

    def test_candidate(self):
        """Forward the developer's exact commit only on explicit request."""
        self.assertEqual(self.command("stage", "--local-commit", COMMIT), "")
        self.assertEqual(self.requested, COMMIT)
        self.assertEqual(self.command("stage"), "")
        self.assertIsNone(self.requested)

    def test_partial(self):
        """Describe partial inputs, but never write an archive for them."""
        self.write("inputs/review/debian/additions/new.txt", "x")
        self.assertEqual(self.command("stage"), "")
        draft = json.loads((self.root / "out/draft-debian.json").read_text())
        self.assertEqual(list(draft["open"]), [ITEM])
        self.assertIn("additions/new.txt: not in review.json",
                      draft["problems"][0])
        self.assertIn("open item " + ITEM, self.command("build"))
        self.assertEqual([path.name for path in (self.root / "out").iterdir()],
                         ["draft-debian.json"])

    def test_review(self):
        """Refuse records that are wrong, stale or without evidence."""
        good = {"items": [ITEM], "note": "x", "paths": ["additions"]}
        part = {"name": "x", "version": "1", "path": "upstream",
                "images": ["xetaplex-debian-amd64.img.zst"]}
        for changes, problem in (
                ({"files": {"additions/notes.txt": "0" * 64}}, "wrong SHA-256"),
                ({"files": {"additions/notes.txt": ""}}, "invalid file entry"),
                ({"files": {"other": "0" * 64}}, "invalid file entry"),
                ({"extra": 1}, "unexpected schema or fields"),
                ({"resolved": []}, "open item"),
                ({"resolved": [good, good]}, "no such open item"),
                ({"resolved": [good | {"note": ""}]}, "no note or paths"),
                ({"resolved": [good | {"paths": ["none"]}]}, "no file at none"),
                ({"components": [part | {"images": [
                    "xetaplex-utility-amd64.img.zst"]}]}, "not an image"),
                ({"components": [part | {"path": "none"}]}, "no source at")):
            with self.subTest(problem=problem):
                self.answer(**changes)
                self.assertIn(problem, self.command("build"))
        self.assertEqual(list((self.root / "out").iterdir()), [])

    @unittest.skipUnless(shutil.which("zstd"), "zstd is not installed")
    def test_build(self):
        """Write an index whose paths and digest match the archive."""
        self.answer()
        self.assertEqual(self.command("build"), "")
        path = self.root / "out/sources-debian.tar.zst"
        index = json.loads((self.root / "out/sources-debian.json").read_text())
        self.assertEqual(index["set"]["sha256"], plans.digest(path))
        self.assertEqual(index["components"], [
            {"name": "demo", "version": "1", "set": "debian",
             "path": "upstream/demo.tar", "images": [
                 "xetaplex-debian-amd64.img.zst",
                 "xetaplex-debian-arm64.img.zst"]},
            {"name": "static", "version": "2", "set": "debian",
             "path": "additions/notes.txt",
             "images": ["xetaplex-debian-arm64.img.zst"]}])
        data = subprocess.check_output(["zstd", "-dc", path])
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            names = archive.getnames()
        self.assertEqual(names, sorted(names))
        for name in ("PROVENANCE.md", "REBUILD.md", "records/review.json",
                     "records/components.json", "additions/notes.txt"):
            self.assertIn(name, names)

        # A finished archive is never replaced.
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.command("build"), "2")


class DocumentTests(unittest.TestCase):
    """Keep the published documents of every set in place."""

    def test_documents(self):
        """Require both documents that each archive index names."""
        for name in assemble.SETS:
            for leaf in ("PROVENANCE.md", "REBUILD.md"):
                self.assertTrue((assemble.HERE / name / leaf).is_file())


if __name__ == "__main__":
    unittest.main()
