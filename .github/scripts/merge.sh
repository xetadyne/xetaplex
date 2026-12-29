#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# The workflow authorized an exact /merge comment from a writer. Use the
# installation token only for writes and only against the current repository.
set -euo pipefail
repo="repos/${GITHUB_REPOSITORY:?}"
pr="$repo/pulls/${PR_NUMBER:?}"
comment="$repo/issues/comments/$(jq -er .comment.id "$GITHUB_EVENT_PATH")"

# Write as the App so contributors can distinguish decisions from user posts.
bot() {
    GH_TOKEN="${BOT_TOKEN:?}" gh api "$@"
}

# Replace the acknowledgement with the outcome. A newer push can arrive
# even after the last head check. Report only the commit that landed.
report() {
    local status=$? message reaction current
    if ((status == 0)); then
        reaction=rocket
        message="Fast-forwarded main to \`$head\`."
        if ! current=$(gh api "$pr" --jq .head.sha); then
            message+=" Check the pull request for any newer commits."
        elif [[ $current != "$head" ]]; then
            message+=" The pull request moved. Review its newer commits before requesting /merge again."
        fi
    else
        reaction=confused
        message="$hint [View the run]($GITHUB_SERVER_URL/$GITHUB_REPOSITORY/actions/runs/$GITHUB_RUN_ID)."
    fi
    bot -X DELETE "$comment/reactions/$ack" >/dev/null || true
    bot "$comment/reactions" -f content="$reaction" >/dev/null || true
    bot "$repo/issues/$PR_NUMBER/comments" -f body="$message" >/dev/null
}
ack=$(bot "$comment/reactions" -f content=+1 --jq .id)
[[ $ack =~ ^[0-9]+$ ]] || exit 1
hint="Use an open, ready pull request from a branch in this repository into main."
trap report EXIT

# Fork work must first be brought to a reviewed branch by a maintainer.
ready_head() {
    gh api "$pr" | jq -er --arg repo "$GITHUB_REPOSITORY" '
      select(.state == "open" and .draft == false and .base.ref == "main"
        and .head.repo.full_name == $repo) | .head.sha'
}
head=$(ready_head)
[[ $head =~ ^[0-9a-f]{40}$ ]] || exit 1
hint="Wait for pr-ff-only to pass on this head before requesting /merge again."
gh api "$repo/commits/$head/check-runs?check_name=pr-ff-only&filter=latest" |
    jq -e '.check_runs | max_by(.id) |
      (.app.slug == "github-actions" and .status == "completed" and
        .conclusion == "success") or error("The latest pr-ff-only check must pass.")' >/dev/null

# Repeat the independent history check and never move main by force.
hint="Rebase on main, sign every commit and request /merge after the check passes."
bash .github/scripts/ff-validate.sh "$head"
hint="The pull request changed. Review its current head and request /merge again."
[[ $(ready_head) == "$head" ]] || exit 1
hint="GitHub refused the fast-forward. Check branch rules and whether main moved."
bot -X PATCH "$repo/git/refs/heads/main" -f sha="$head" -F force=false >/dev/null
