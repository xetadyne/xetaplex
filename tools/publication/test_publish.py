# SPDX-License-Identifier: MIT
"""Check the publication steps offline with a small stand-in for GitHub."""

import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

# Isolated mode adds no script directory, so locate the tested module here.
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import publish  # noqa: E402


# Commit of the candidate and a later commit of main.
COMMIT, MAIN = "a" * 40, "b" * 40
# Run that built the candidate.
RUN = 1234
# Tag of the candidate and an older tag.
TAG, OLD = "kernel-7.3.11-xetaplex.1", "kernel-7.3.10-xetaplex.1"
# Release files in the order of the inventory.
FILES = ("xetaplex-utility-amd64.img.zst", "sources-kernel.tar.zst",
         "release.json", "release.json.sig")


def digest(data):
    """Return the SHA-256 digest of some bytes."""
    return hashlib.sha256(data).hexdigest()


class GitHub:
    """Answer all program calls of the steps and record them in order."""

    def __init__(self):
        """Start with one good candidate and no release."""
        self.commands = []
        self.options = []
        self.run = {
            "id": RUN, "workflow_id": 5, "event": "workflow_dispatch",
            "head_branch": "main", "run_attempt": 1, "status": "completed",
            "conclusion": "success", "head_sha": COMMIT,
            "head_repository": {"full_name": publish.REPOSITORY}}
        self.history = "ahead"
        self.artifacts = [{
            "name": "candidate", "expired": False,
            "workflow_run": {"id": RUN, "head_sha": COMMIT}}]
        self.refs = []
        self.releases = []
        self.manifests = {}
        self.assets = []
        self.tagged = COMMIT

    def __call__(self, command, **options):
        """Take the place of publish.run."""
        command = [str(part) for part in command]
        self.commands.append(command)
        self.options.append(options)

        # The release tool lists the files that it has checked.
        if command[0].endswith("kernel_release"):
            if command[1] == "sign":
                return b""
            folder = Path(command[command.index("-dir") + 1])
            if command[1] == "verify-manifest":
                return (folder / "release.json").read_bytes()
            return "".join(f"{digest((folder / name).read_bytes())}  {name}\n"
                           for name in FILES).encode()

        # An upload stores the digest of the received bytes.
        if command[:3] == ["gh", "release", "upload"]:
            for path in map(Path, command[6:]):
                self.assets.append({
                    "name": path.name, "state": "uploaded",
                    "digest": f"sha256:{digest(path.read_bytes())}"})
            return b""
        return json.dumps(self.reply(command)).encode()

    def reply(self, command):
        """Return the API reply for the path at the end of a command."""
        path = command[-1].removeprefix(f"{publish.API}/").split("?")[0]
        if path.startswith("releases/assets/"):
            return self.manifests[int(path.rsplit("/", 1)[1])]
        if path == "releases" and "POST" not in command:
            return [self.releases]
        return {
            "actions/workflows/images.yml": {"id": 5},
            f"actions/runs/{RUN}": self.run,
            f"compare/{COMMIT}...{MAIN}": {"status": self.history},
            f"actions/runs/{RUN}/artifacts": {
                "total_count": len(self.artifacts),
                "artifacts": self.artifacts},
            f"git/matching-refs/tags/{TAG}": self.refs,
            "releases": {"id": 7},
            "releases/7/assets": self.assets,
            "releases/7": {"html_url": "https://github.com/release"},
            f"git/ref/tags/{TAG}": {
                "object": {"type": "commit", "sha": self.tagged}},
        }[path]

    def sent(self, method):
        """Return whether the steps sent a request with the given method."""
        return any(method in command for command in self.commands)


class TestCase(unittest.TestCase):
    """Give every test a candidate, a public key and the GitHub stand-in."""

    def setUp(self):
        """Create the files and replace every external program."""
        self.root = Path(
            self.enterContext(tempfile.TemporaryDirectory())).resolve()
        key = self.root / "guest.pub"
        key.write_text("public")
        self.enterContext(patch.multiple(publish, ROOT=self.root, KEY=key))
        self.github = GitHub()
        self.enterContext(patch.object(publish, "run", self.github))
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))

        # The tools directory is never read, because no program really runs.
        self.tools = self.root / "tools"
        self.release = self.root / "release"
        self.release.mkdir()
        for name in FILES:
            (self.release / name).write_text(name)
        self.approve({"tag": TAG, "sourceCommit": COMMIT, "withdrawnTags": []})

    def approve(self, manifest):
        """Write a manifest and approve its digest."""
        data = json.dumps(manifest).encode()
        (self.release / "release.json").write_bytes(data)
        self.request = publish.Request(RUN, digest(data), MAIN)

    def publish(self):
        """Run the last step."""
        publish.publish(self.tools, self.release, self.request)


class DispatchTests(TestCase):
    """Reject every dispatch that the releaser did not start on main."""

    def setUp(self):
        """Describe a valid dispatch."""
        super().setUp()
        self.environment = {
            "GITHUB_REPOSITORY": publish.REPOSITORY,
            "GITHUB_EVENT_NAME": "workflow_dispatch",
            "GITHUB_REF": "refs/heads/main", "GITHUB_RUN_ATTEMPT": "1",
            "GITHUB_SHA": MAIN, "GITHUB_ACTOR_ID": "42",
            "RELEASE_ACTOR_ID": "42", "CANDIDATE_RUN_ID": str(RUN),
            "MANIFEST_SHA256": "c" * 64}

    def test_valid(self):
        """Return the checked inputs."""
        self.assertEqual(publish.check_dispatch(self.environment),
                         publish.Request(RUN, "c" * 64, MAIN))

    def test_invalid(self):
        """Reject reruns, other people and inputs with unexpected text."""
        for name, value in (
                ("GITHUB_REPOSITORY", "someone/fork"),
                ("GITHUB_EVENT_NAME", "push"),
                ("GITHUB_REF", "refs/tags/main"),
                ("GITHUB_RUN_ATTEMPT", "2"),
                ("GITHUB_ACTOR_ID", "43"),
                ("RELEASE_ACTOR_ID", ""),
                ("CANDIDATE_RUN_ID", "1/artifacts"),
                ("CANDIDATE_RUN_ID", "1\n"),
                ("MANIFEST_SHA256", "C" * 64)):
            with self.subTest(name=name, value=value):
                with self.assertRaises(ValueError):
                    publish.check_dispatch({**self.environment, name: value})

    def test_unset_actor(self):
        """Reject everyone while the repository variable is not set."""
        self.environment.update(RELEASE_ACTOR_ID="", GITHUB_ACTOR_ID="")
        with self.assertRaises(ValueError):
            publish.check_dispatch(self.environment)

    def test_missing_key(self):
        """Stop while the production public keys are not checked in."""
        publish.KEY.unlink()
        with self.assertRaisesRegex(ValueError, "does not exist"):
            publish.check_dispatch(self.environment)


class SelectTests(TestCase):
    """Accept only the one candidate of a successful run on main."""

    def test_valid(self):
        """Return the commit of an older or the current main."""
        for self.github.history in ("ahead", "identical"):
            self.assertEqual(publish.select(self.request), COMMIT)

    def test_run(self):
        """Reject other workflows, events, branches, attempts and results."""
        for name, value in (
                ("workflow_id", 6), ("event", "pull_request"),
                ("head_branch", "topic"), ("run_attempt", 2),
                ("status", "in_progress"), ("conclusion", "failure"),
                ("head_repository", {"full_name": "someone/fork"})):
            with self.subTest(name=name):
                with patch.dict(self.github.run, {name: value}):
                    with self.assertRaises(ValueError):
                        publish.select(self.request)

    def test_history(self):
        """Reject a commit that main does not contain."""
        self.github.history = "diverged"
        with self.assertRaisesRegex(ValueError, "not in main"):
            publish.select(self.request)

    def test_artifacts(self):
        """Reject a missing, ambiguous, expired or foreign artifact."""
        good = self.github.artifacts[0]
        foreign = {"id": RUN, "head_sha": MAIN}
        for artifacts in ([], [good, good], [{**good, "expired": True}],
                          [{**good, "workflow_run": foreign}]):
            with self.subTest(artifacts=artifacts):
                self.github.artifacts = artifacts
                with self.assertRaises(ValueError):
                    publish.select(self.request)


class InspectTests(TestCase):
    """Reject a candidate that is not approved or cannot be published."""

    def inspect(self):
        """Run the step on the current candidate."""
        publish.inspect(self.tools, self.release, self.request)

    def test_valid(self):
        """Accept a good candidate without sending any change to GitHub."""
        self.inspect()
        self.assertFalse(self.github.sent("POST"))

    def test_digest(self):
        """Stop before the release tool reads an unapproved manifest."""
        self.request = self.request._replace(manifest="d" * 64)
        with self.assertRaisesRegex(ValueError, "approved"):
            self.inspect()
        self.assertTrue(all(command[0] == "gh"
                            for command in self.github.commands))

    def test_commit(self):
        """Reject a manifest that names another commit than its run."""
        self.approve({"tag": TAG, "sourceCommit": MAIN, "withdrawnTags": []})
        with self.assertRaisesRegex(ValueError, "sourceCommit"):
            self.inspect()

    def test_tag(self):
        """Reject an existing tag but not one that only starts the same."""
        self.github.refs = [{"ref": f"refs/tags/{TAG}0"}]
        self.inspect()
        self.github.refs.append({"ref": f"refs/tags/{TAG}"})
        with self.assertRaisesRegex(ValueError, "already exists"):
            self.inspect()

    def test_draft(self):
        """Reject the draft that a failed publication left behind."""
        self.github.releases = [{"tag_name": TAG, "draft": True, "assets": []}]
        with self.assertRaisesRegex(ValueError, "already exists"):
            self.inspect()

    def test_withdrawals(self):
        """Require the withdrawals of every published guest release."""
        self.github.releases = [
            {"tag_name": "kernel-7.3.10-xetaplex.2", "draft": False,
             "assets": [{"id": 9, "name": "release.json", "size": 99},
                        {"id": 10, "name": "release.json.sig", "size": 4520}]},
            {"tag_name": "v1.0.0", "draft": False, "assets": []}]
        self.github.manifests[9] = {"tag": "kernel-7.3.10-xetaplex.2",
                                    "withdrawnTags": [OLD]}
        self.github.manifests[10] = "signature"
        with self.assertRaisesRegex(ValueError, "withdrawals"):
            self.inspect()

        # A manifest that repeats them is acceptable.
        self.approve(
            {"tag": TAG, "sourceCommit": COMMIT, "withdrawnTags": [OLD]})
        self.inspect()

    def test_incomplete_release(self):
        """Stop if the withdrawals of a published release are unknown."""
        self.github.releases = [{"tag_name": OLD, "draft": False,
                                 "assets": []}]
        with self.assertRaisesRegex(ValueError, "has no release.json"):
            self.inspect()


class SignTests(TestCase):
    """Give the seeds to the signer without exposing them elsewhere."""

    def test_seeds(self):
        """Pass labeled seeds on stdin, not in arguments or variables."""
        secrets = {"GUEST_ED25519_SEED": "first",
                   "GUEST_ML_DSA_65_SEED": "second"}
        with patch.dict(os.environ, secrets):
            publish.sign(self.tools, self.release, self.request)
        self.assertEqual(self.github.commands, [[
            str(self.tools / "kernel_release"), "sign",
            "-dir", str(self.release), "-public-key", str(publish.KEY),
            "-sha256", self.request.manifest]])
        options = self.github.options[0]
        self.assertEqual(options["input"],
                         b"ed25519:first\nml-dsa-65:second\n")
        self.assertFalse(secrets.keys() & options["env"].keys())


class PublishTests(TestCase):
    """Make a release public only if GitHub has all exact files."""

    def test_order(self):
        """Verify signatures, upload sources first and publish at the end."""
        self.publish()
        verified = next(command for command in self.github.commands
                        if command[0].endswith("kernel_release"))
        self.assertEqual(verified[-2:], ["-public-key", str(publish.KEY)])
        self.assertEqual(
            [asset["name"] for asset in self.github.assets],
            ["sources-kernel.tar.zst", "xetaplex-utility-amd64.img.zst",
             "release.json", "release.json.sig"])

        # The draft names the commit of the candidate, not the current main.
        bodies = [json.loads(options["input"])
                  for options in self.github.options if "input" in options]
        self.assertEqual(len(bodies), 2)
        self.assertTrue(bodies[0]["draft"])
        self.assertEqual(bodies[0]["target_commitish"], COMMIT)
        self.assertEqual(bodies[1], {"draft": False, "make_latest": "false"})

    def test_used_tag(self):
        """Create no draft for a tag that exists."""
        self.github.refs = [{"ref": f"refs/tags/{TAG}"}]
        with self.assertRaises(ValueError):
            self.publish()
        self.assertFalse(self.github.sent("POST"))

    def test_damaged_upload(self):
        """Leave a draft with a wrong or additional file unpublished."""
        self.github.assets = [{"name": "other", "state": "uploaded",
                               "digest": f"sha256:{'0' * 64}"}]
        with self.assertRaisesRegex(ValueError, "exactly the release files"):
            self.publish()
        self.assertFalse(self.github.sent("PATCH"))

    def test_moved_tag(self):
        """Report a public tag that names another commit."""
        self.github.tagged = MAIN
        with self.assertRaisesRegex(ValueError, "tag of the public release"):
            self.publish()


if __name__ == "__main__":
    unittest.main()
