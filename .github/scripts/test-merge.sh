#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# Exercise both scripts without network, Git credentials or repository writes.
set -euo pipefail
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
export GITHUB_REPOSITORY=sample/demo GITHUB_RUN_ID=1 GITHUB_SERVER_URL=https://example.invalid
export PR_NUMBER=2 BOT_TOKEN=fixture GITHUB_EVENT_PATH="$tmp/event"
echo '{"comment":{"id":3}}' >"$GITHUB_EVENT_PATH"

# Provide only the API calls required by the merge flow. Check the exact
# proposed head and require a non-forced update under the App identity.
cat >"$tmp/gh" <<'STUB'
#!/usr/bin/env bash
set -euo pipefail
base=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
head=bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb
case "$*" in
    'api repos/sample/demo/git/ref/heads/main --jq .object.sha') echo "$base" ;;
    "api --paginate repos/sample/demo/compare/$base...$head?per_page=100 "*)
        jq -n --arg h "$head" --arg b "$base" --arg mode "$MODE" '
          {status:"ahead",total_commits:1,commits:[
            {sha:$h, parents:(if $mode=="merge" then [$b,$h] else [$b] end),
            verified:($mode!="unsigned")}]} |
          if $mode=="behind" then .status="behind"
          elif $mode=="partial" then .total_commits=2
          elif $mode=="wrong" then .commits[0].sha=$b else . end'
        ;;
    'api repos/sample/demo/pulls/2')
        repo=sample/demo
        if [[ $MODE == fork ]]; then repo=other/demo; fi
        if [[ $MODE == moved && -f $TMP/read ]]; then head=$base; fi
        touch "$TMP/read"
        jq -n --arg repo "$repo" --arg sha "$head" \
          '{state:"open",draft:false,base:{ref:"main"},head:{sha:$sha,repo:{full_name:$repo}}}'
        ;;
    "api repos/sample/demo/commits/$head/check-runs?"*)
        jq -n --arg mode "$MODE" '{check_runs:[
          {id:2, app:{slug:"github-actions"},
          status:"completed",conclusion:(if $mode=="red" then "failure" else "success" end)},
          {id:1, app:{slug:"github-actions"}, status:"completed", conclusion:"cancelled"}]}'
        ;;
    'api repos/sample/demo/pulls/2 --jq .head.sha')
        if [[ $MODE == late ]]; then echo "$base"; else echo "$head"; fi
        ;;
    'api repos/sample/demo/issues/comments/3/reactions -f content=+1 --jq .id') echo 7 ;;
    'api -X DELETE repos/sample/demo/issues/comments/3/reactions/7') touch "$TMP/ack-removed" ;;
    'api repos/sample/demo/issues/comments/3/reactions -f content='*) touch "$TMP/${*: -1}" ;;
    'api repos/sample/demo/issues/2/comments '*) echo "$*" >"$TMP/report" ;;
    "api -X PATCH repos/sample/demo/git/refs/heads/main -f sha=$head -F force=false")
        [[ $GH_TOKEN == fixture ]] || exit 1
        touch "$TMP/updated"
        ;;
    *) exit 2 ;;
esac
STUB
chmod +x "$tmp/gh"
for mode in pass late unsigned merge behind partial wrong fork moved red; do
    mkdir "$tmp/$mode"
    if PATH="$tmp:$PATH" TMP="$tmp/$mode" MODE="$mode" bash .github/scripts/merge.sh 2>"$tmp/$mode/log"; then
        [[ $mode == pass || $mode == late ]] || exit 1
        [[ -f $tmp/$mode/updated && -f $tmp/$mode/content=rocket ]] || exit 1
        if [[ $mode == late ]]; then grep -q 'newer commits' "$tmp/$mode/report"; fi
    else
        [[ $mode != pass && $mode != late && ! -f $tmp/$mode/updated && -f $tmp/$mode/content=confused ]] || {
            cat "$tmp/$mode/log" >&2
            exit 1
        }
    fi
    [[ -f $tmp/$mode/ack-removed && -s $tmp/$mode/report ]] || exit 1
done
