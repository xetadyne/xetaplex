#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# Accept one signed chain from the current main tip to the proposed commit.
# Both CI and the merge bot run this without reading the proposed files.
set -euo pipefail

head=${1:?expected a pull request commit}
[[ $head =~ ^[0-9a-f]{40}$ ]] || exit 1
repo="repos/${GITHUB_REPOSITORY:?}"
base=$(gh api "$repo/git/ref/heads/main" --jq .object.sha)
[[ $base =~ ^[0-9a-f]{40}$ ]] || exit 1

# Pin both endpoints while paging. Request only commit metadata from gh.
# Require a complete chain so an incomplete comparison cannot pass.
gh api --paginate "$repo/compare/$base...$head?per_page=100" \
  --jq '{status,total_commits,commits:[.commits[] |
    {sha,parents:[.parents[].sha],verified:.commit.verification.verified}]}' |
  jq --slurp --exit-status --arg base "$base" --arg head "$head" '
    .[0].total_commits as $count |
    [.[].commits[]] as $chain |
    (.[0].status == "ahead" and $count > 0 and ($chain | length) == $count
      and $chain[-1].sha == $head
      and all(range(0; $count); . as $i |
        $chain[$i].verified == true and
        $chain[$i].parents == [if $i == 0 then $base else $chain[$i - 1].sha end]))
    or error("Rebase on main and sign each commit before merging.")
  ' >/dev/null
