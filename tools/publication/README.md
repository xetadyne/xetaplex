# Guest image publication

The [publication workflow](../../.github/workflows/publish.yml) signs one
approved [hosted candidate](../../images/EVIDENCE.md#hosted-candidate) and
publishes it as a GitHub release. It never rebuilds or changes a candidate.
`publish.py` holds its steps and is not meant for local use.

| Job | Work | Access |
| --- | --- | --- |
| `inspect` | Checks the run, commit, manifest digest, disks and sources | Read only |
| `sign` | Signs the approved `release.json` with a signer built from `main` | Signing seeds, no release access |
| `publish` | Gets the candidate again, checks both signatures and all files, then publishes | Release access, no seeds |

## Set up the repository

Before the first release, check these settings and keys in GitHub:

- The `main` branch is protected, and changes to it need review.
- The `guest-signing` environment allows deployments only from the branch
  `main`. Administrators cannot bypass its rules. Require a reviewer if a
  second person must approve each signature.
- That environment has the secrets `GUEST_ED25519_SEED` and
  `GUEST_ML_DSA_65_SEED`. Do not create them as repository secrets, because
  workflows on other branches could read those.
- The repository variable `GUEST_RELEASE_ACTOR_ID` has the numeric GitHub ID of
  the only person who can start a publication. `gh api user --jq .id` prints
  your own ID.
- `keys/guest-production.pub` is in `main` and has both public keys.

The workflow cannot check the branch and environment settings. Anyone who can
change `main` or these settings can use the signing keys.

Also turn on immutable releases and protect `kernel-*` tags from updates and
deletion. Do not restrict the creation of these tags, because the workflow
needs it.

Each secret is the standard padded Base64 text of a random 32-byte seed,
without a label or line break. Create the two seeds independently and keep an
offline copy. Never use a development key here. To derive the public key file,
give both seeds to `kernel_release public -out FILE` on stdin:

```text
ed25519:BASE64
ml-dsa-65:BASE64
```

## Publish a candidate

First download and review the candidate as its
[guide](../../images/EVIDENCE.md#hosted-candidate) describes. Set `run` to its
run ID and `dir` to the directory with the reviewed files. The digest of
`release.json` covers all other release files.

```sh
repo=xetadyne/xetaplex
manifest=$(shasum -a 256 "$dir/release/release.json" | cut -d ' ' -f 1)
gh workflow run publish.yml --repo "$repo" --ref main \
    -f run="$run" -f manifest="$manifest"
gh run list --repo "$repo" --workflow publish.yml
```

The release becomes public in one step after GitHub has received every file
with the right digest. Its tag points to the commit that the candidate was
built from. It is not marked as the latest release of the repository.

[Verify](../kernel_release/README.md#verify-a-release) a fresh download with
the public key file from your own checkout afterwards.

## After a failure

Never rerun a job or workflow, because every step accepts only the first
attempt. Fix the cause and start a new publication.

- If the `publish` job failed after it had created a draft, delete the draft
  on the releases page first. The workflow never replaces a draft, tag or file.
- If the last check reports another commit for the tag, the release is already
  public. Withdraw it with the next release.
- GitHub deletes a candidate after 14 days. An expired one needs a new build
  and a new approval.
- GitHub may refuse the tag if workflow files in `main` have changed since the
  candidate was built. Build a new candidate from the current `main`.

A candidate must repeat the withdrawn tags of all published guest releases.
When building a candidate, include those tags and any new withdrawals in
the disk workflow's `withdrawals` input. The publication workflow checks
both signatures on each earlier manifest and its tag before trusting that list.

## Test

```sh
python3 -IB tools/publication/test_publish.py
```

The tests need Python 3.12. They use no network, keys or other programs.
