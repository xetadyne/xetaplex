#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Run one step of the workflow that signs and publishes a guest candidate."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import NamedTuple


# Root of the checkout that holds this script.
ROOT = Path(__file__).resolve().parents[2]
# The only repository that can hold candidates and releases.
REPOSITORY = "xetadyne/xetaplex"
# Prefix of all GitHub API paths.
API = f"repos/{REPOSITORY}"
# File name of the workflow that builds candidates.
WORKFLOW = "images.yml"
# Public halves of both production keys. Nothing works without this file.
KEY = ROOT / "keys/guest-production.pub"
# Exact toolchain. The go command checks its download against the public
# checksum database.
GO = "go1.27.5"
# Source files of the trusted programs, which use only the standard library.
PROGRAMS = {
    "kernel_disk": ("main", "gpt", "inputs", "record"),
    "kernel_release": ("main", "manifest", "evidence", "files", "signature"),
}
# Labels that the signer expects, in order, and the secrets with the seeds.
SEEDS = (("ed25519", "GUEST_ED25519_SEED"),
         ("ml-dsa-65", "GUEST_ML_DSA_65_SEED"))
# File name and largest valid size of the manifest.
MANIFEST = "release.json"
MANIFEST_LIMIT = 1 << 20
# Pattern of a positive GitHub ID.
ID = "[1-9][0-9]{0,17}"
# Failures that need an explanation but no stack trace.
ERRORS = (ValueError, KeyError, OSError, subprocess.CalledProcessError)


class Request(NamedTuple):
    """Hold the checked inputs of one workflow dispatch."""

    # ID of the workflow run that built the candidate.
    run: int
    # Approved SHA-256 digest of the candidate's release.json.
    manifest: str
    # Commit of the protected main branch that this workflow runs from.
    main: str


def run(command, **options):
    """Run a program and return its standard output."""
    return subprocess.run(command, check=True, stdout=subprocess.PIPE,
                          **options).stdout


def api(path, method="GET", body=None):
    """Send one request to the GitHub API and return the parsed reply."""
    if body is None:
        return json.loads(run(["gh", "api", "--method", method, path]))
    return json.loads(run(["gh", "api", "--method", method, "--input", "-",
                           path], input=json.dumps(body).encode()))


def check(what, actual, expected):
    """Require some fields of a record. Quoting keeps log lines intact."""
    for name, value in expected.items():
        if actual.get(name) != value:
            raise ValueError(f"{what}: {name} is {actual.get(name)!r}, "
                             f"expected {value!r}")


def check_dispatch(environment):
    """Accept only the first attempt of a dispatch on main by the releaser.

    A changed copy of the workflow on another branch would not run this. The
    environment settings on GitHub must keep the keys from such a branch.
    """
    check("workflow run", environment, {
        "GITHUB_REPOSITORY": REPOSITORY,
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_RUN_ATTEMPT": "1",
    })

    # The pattern also rejects an unset repository variable.
    for name, pattern in (("RELEASE_ACTOR_ID", ID), ("CANDIDATE_RUN_ID", ID),
                          ("MANIFEST_SHA256", "[0-9a-f]{64}"),
                          ("GITHUB_SHA", "[0-9a-f]{40}")):
        if not re.fullmatch(pattern, environment.get(name, "")):
            raise ValueError(f"{name} is missing or invalid")
    check("workflow run", environment,
          {"GITHUB_ACTOR_ID": environment["RELEASE_ACTOR_ID"]})

    # Stop before any long step while the production keys do not exist.
    if not KEY.is_file():
        raise ValueError(f"{KEY.relative_to(ROOT)} does not exist")
    return Request(int(environment["CANDIDATE_RUN_ID"]),
                   environment["MANIFEST_SHA256"], environment["GITHUB_SHA"])


def build(tools):
    """Build the trusted programs from this checkout in a new directory."""
    environment = {**os.environ, "CGO_ENABLED": "0", "GOTOOLCHAIN": GO}
    tools.mkdir()
    for name, leaves in PROGRAMS.items():
        run(["go", "build", "-trimpath", "-o", tools / name,
             *(f"tools/{name}/{leaf}.go" for leaf in leaves)],
            cwd=ROOT, env=environment)


def select(request):
    """Return the commit of the run if it has exactly one usable candidate."""
    # The workflow ID excludes any other workflow with an equal artifact name.
    workflow = api(f"{API}/actions/workflows/{WORKFLOW}")
    found = api(f"{API}/actions/runs/{request.run}")
    check("candidate run", found, {
        "id": request.run,
        "workflow_id": workflow["id"],
        "event": "workflow_dispatch",
        "head_branch": "main",
        "run_attempt": 1,
        "status": "completed",
        "conclusion": "success",
    })
    check("candidate run", found["head_repository"],
          {"full_name": REPOSITORY})

    # A tag can also have the name main, so check the history itself.
    commit = found["head_sha"]
    history = api(f"{API}/compare/{commit}...{request.main}?per_page=1")
    if history["status"] not in ("ahead", "identical"):
        raise ValueError(f"candidate commit {commit} is not in main")

    # The workflow downloads the artifact by run ID and name.
    listing = api(f"{API}/actions/runs/{request.run}/artifacts"
                  "?name=candidate&per_page=100")
    check("candidate artifacts", listing, {"total_count": 1})
    artifact = listing["artifacts"][0]
    check("candidate artifact", artifact,
          {"name": "candidate", "expired": False})
    check("candidate artifact", artifact["workflow_run"],
          {"id": request.run, "head_sha": commit})
    return commit


def verify(tools, release, request, commit, *options):
    """Check all release files and return the manifest and their digests."""
    # Compare the approved digest before anything parses the manifest. One
    # byte above the limit is enough to make the digest of a larger file wrong.
    with (release / MANIFEST).open("rb") as file:
        data = file.read(MANIFEST_LIMIT + 1)
    actual = hashlib.sha256(data).hexdigest()
    if actual != request.manifest:
        raise ValueError(f"{MANIFEST} has digest {actual}, "
                         f"but {request.manifest} was approved")

    # This checks the exact file list, every digest, all disks and all sources.
    inventory = run([tools / "kernel_release", "verify", "-dir", release,
                     "-kernel-disk", tools / "kernel_disk", *options])
    manifest = json.loads(data)
    check(MANIFEST, manifest, {"sourceCommit": commit})
    rows = (row.split("  ", 1) for row in inventory.decode().splitlines())
    return manifest, {name: digest for digest, name in rows}


def withdrawn_by(tools, release):
    """Authenticate historical withdrawals with the pinned production keys."""
    with tempfile.TemporaryDirectory() as tmp:
        for name, limit in ((MANIFEST, MANIFEST_LIMIT), (MANIFEST + ".sig", 8192)):
            files = [item for item in release["assets"] if item["name"] == name]
            if len(files) != 1 or not 0 < files[0]["size"] <= limit:
                raise ValueError(f"release {release['tag_name']!r} has no {name}"
                                 " of the expected size")
            data = run(["gh", "api", "--header", "Accept: application/octet-stream",
                        f"{API}/releases/assets/{files[0]['id']}"])
            (Path(tmp) / name).write_bytes(data)

        # Bind each authenticated document to the release that supplied it.
        document = json.loads(run([tools / "kernel_release", "verify-manifest",
                                   "-dir", tmp, "-public-key", KEY]))
        check(MANIFEST, document, {"tag": release["tag_name"]})
        return document["withdrawnTags"]


def check_available(tools, manifest):
    """Require an unused tag and all withdrawals of published releases."""
    tag = manifest["tag"]
    refs = api(f"{API}/git/matching-refs/tags/{tag}?per_page=100")
    if any(ref["ref"] == f"refs/tags/{tag}" for ref in refs):
        raise ValueError(f"tag {tag} already exists")

    # GitHub shows drafts only to a token that can write releases.
    pages = json.loads(run(["gh", "api", "--paginate", "--slurp",
                            f"{API}/releases?per_page=100"]))
    releases = [release for page in pages for release in page]
    if any(release["tag_name"] == tag for release in releases):
        raise ValueError(f"a release or draft for {tag} already exists")

    # Every release must repeat all earlier withdrawals.
    withdrawn = {old for release in releases
                 if not release["draft"]
                 and release["tag_name"].startswith("kernel-")
                 for old in withdrawn_by(tools, release)}
    if missing := sorted(withdrawn - set(manifest["withdrawnTags"])):
        raise ValueError(f"{MANIFEST} does not repeat withdrawals {missing!r}")


def inspect(tools, release, request):
    """Check an unsigned candidate and whether it can be published."""
    manifest, _ = verify(tools, release, request, select(request))
    check_available(tools, manifest)


def sign(tools, folder, request):
    """Sign the approved manifest. Only the signer's stdin has the seeds."""
    environment = dict(os.environ)
    seeds = "".join(f"{label}:{environment.pop(secret)}\n"
                    for label, secret in SEEDS)
    run([tools / "kernel_release", "sign", "-dir", folder,
         "-public-key", KEY, "-sha256", request.manifest],
        input=seeds.encode(), env=environment)


def upload(tag, release, inventory):
    """Add all files to the draft, with the sources before the disks."""
    sources = [name for name in inventory if name.startswith("sources-")]
    images = [name for name in inventory if name.endswith(".img.zst")]
    documents = [name for name in inventory if name.startswith(MANIFEST)]

    # The command fails if a file already exists in the release.
    for names in (sources, images, documents):
        run(["gh", "release", "upload", tag, "--repo", REPOSITORY,
             *(release / name for name in names)])


def publish(tools, release, request):
    """Publish the signed candidate after GitHub has every exact file.

    A failure before the last request leaves only a draft, which stops later
    attempts until the releaser has deleted it.
    """
    commit = select(request)
    manifest, inventory = verify(tools, release, request, commit,
                                 "-public-key", KEY)
    check_available(tools, manifest)

    # GitHub creates the tag at this commit when the draft becomes public.
    tag = manifest["tag"]
    draft = api(f"{API}/releases", "POST", {
        "tag_name": tag,
        "target_commitish": commit,
        "name": tag,
        "body": "Guest images for xetaplex with their complete sources. "
                f"`{MANIFEST}` lists every file.",
        "draft": True,
    })
    upload(tag, release, inventory)

    # GitHub calculates these digests from the bytes that it received.
    assets = api(f"{API}/releases/{draft['id']}/assets?per_page=100")
    actual = sorted((asset["name"], asset["state"], asset["digest"])
                    for asset in assets)
    if actual != sorted((name, "uploaded", f"sha256:{digest}")
                        for name, digest in inventory.items()):
        raise ValueError("the draft does not have exactly the release files")

    # Guest images must not replace an application as the latest release.
    public = api(f"{API}/releases/{draft['id']}", "PATCH",
                 {"draft": False, "make_latest": "false"})
    print(public["html_url"])
    reference = api(f"{API}/git/ref/tags/{tag}")
    check("tag of the public release", reference["object"],
          {"type": "commit", "sha": commit})


def main(argv=None):
    """Check the dispatch again before every step, then run the step."""
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(required=True, dest="action")
    actions.add_parser("build", help="build the trusted programs")
    actions.add_parser("select", help="check the candidate run")
    actions.add_parser("inspect", help="check the unsigned candidate")
    actions.add_parser("sign", help="sign the approved manifest")
    actions.add_parser("publish", help="publish the signed candidate")
    for name, action in actions.choices.items():
        if name != "select":
            action.add_argument("tools", type=Path)
        if name in ("inspect", "sign", "publish"):
            action.add_argument("folder", type=Path)
    args = parser.parse_args(argv)

    # Explain expected failures in one line.
    try:
        request = check_dispatch(os.environ)
        if args.action == "build":
            build(args.tools.resolve())
        elif args.action == "select":
            select(request)
        else:
            step = {"inspect": inspect, "sign": sign, "publish": publish}
            step[args.action](args.tools.resolve(), args.folder.resolve(),
                              request)
    except ERRORS as error:
        sys.exit(f"{type(error).__name__}: {error}")


if __name__ == "__main__":
    main()
