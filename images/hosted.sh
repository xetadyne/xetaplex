#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# Run the steps that the disk workflow adds for an unsigned candidate. Run it
# at the repository root. EVIDENCE.md describes the candidate.
set -euo pipefail
export LC_ALL=C CGO_ENABLED=0 GOPROXY=off GOTOOLCHAIN=local

# Explain why the action cannot continue.
die() {
    echo "$*" >&2
    exit 1
}

# Show the arguments of every action.
usage() {
    cat >&2 <<'EOF'
usage: hosted.sh check
       hosted.sh wait ARTIFACT...
       hosted.sh disks CPU BUILD
       hosted.sh assemble INPUTS OUT
EOF
    exit 2
}

# Print one list of this workflow run. Try again after a failure, because it
# would otherwise waste hours of builds. gh also prints error responses, so
# hold back the reply until the request has succeeded.
request() {
    local reply path="repos/$GITHUB_REPOSITORY/actions/runs/$GITHUB_RUN_ID"
    for _ in 1 2 3 4 5; do
        if reply=$(gh api "$path/$1?per_page=100"); then
            printf '%s\n' "$reply"
            return
        fi
        sleep 30
    done
    die "cannot read the $1 of this run"
}

# Wait until this run has all named artifacts. The workflow sets the time
# limit of the step.
wait_for() {
    local failed found
    while true; do
        # A candidate needs every job, so one failure ends all of them.
        failed=$(request jobs | jq -r '.jobs[]
            | select(.conclusion // "success"
                | IN("success", "skipped") | not)
            | "\(.name): \(.conclusion)"')
        [ -z "$failed" ] || die "another job did not succeed: $failed"

        # Artifact names are unique within a run.
        found=$(request artifacts | jq --arg commit "$GITHUB_SHA" '
            [.artifacts[] | select(.workflow_run.head_sha == $commit
                and (.name | IN($ARGS.positional[])))] | length' --args "$@")
        [ "$found" != "$#" ] || return 0
        sleep 30
    done
}

# Require the four disks to be the exact files that passed the native tests.
disks() {
    local cpu=$1 build=$2 kind name pin
    for kind in utility container kubernetes debian; do
        name="images/xetaplex-$kind-$cpu.img.zst"
        pin=$(jq -er --arg name "$name" '.files[$name]' \
            "$build/test-record.json")
        echo "$pin  $build/$name" | sha256sum --check --strict -
    done
}

# Assemble the unsigned release files from all artifacts of this run.
assemble() {
    local inputs=$1 out=$2 staged="$1/staged" cpu tag

    # Put the disks beside their records, as the native builds had them.
    for cpu in amd64 arm64; do
        mv "$inputs/images-$cpu"/*.img.zst "$inputs/disks-$cpu/images/"
    done
    python3 -IB images/evidence.py stage "$inputs/disks-amd64" \
        "$inputs/disks-arm64" "$inputs/source-sets" "$staged"

    # The copies have the right digests. A runner lacks space for a third set.
    rm "$inputs"/disks-*/images/*.img.zst "$inputs"/source-sets/*.tar.zst

    # Supply the complete withdrawal list. Publication checks it against
    # earlier signed manifests independently of this build.
    local tag_to_drop
    local -a tags=() flags=()
    [[ ${WITHDRAWALS-} != *$'\n'* ]] || die "withdrawals must be one line"
    read -r -a tags <<<"${WITHDRAWALS-}"
    for tag_to_drop in "${tags[@]}"; do
        flags+=("-withdraw=$tag_to_drop")
    done
    mkdir "$out" "$out/evidence"
    tag="kernel-$(cat "$inputs/disks-amd64/native/payload/kernel.release")"
    go build -o "$inputs/kernel_disk" \
        tools/kernel_disk/{main,gpt,inputs,record}.go
    go run tools/kernel_release/{main,manifest,evidence,files,signature}.go \
        assemble -kernel-disk "$inputs/kernel_disk" \
        -source-commit "$(git rev-parse --verify HEAD)" -guest-abi 1 \
        -created-at "$(date -u +%Y-%m-%dT%H:%M:%SZ)" -tag "$tag" \
        -previous none "${flags[@]}" -in "$staged" -out "$out/release" \
        > "$out/evidence/SHA256SUMS"

    # The release directory may contain only release files, so keep the
    # evidence beside it. The log then has a second copy of the digests.
    mv "$staged"/{build,sources,qualification}.json "$out/evidence/"
    rm -r "$staged"
    cat "$out/evidence/SHA256SUMS"
}

# A rerun keeps the artifacts of earlier attempts and could mix two builds.
# The source sets accept only commits in the public main branch.
[ "${GITHUB_REF-}:${GITHUB_RUN_ATTEMPT-}" = refs/heads/main:1 ] ||
    die "a candidate needs the first attempt of a workflow run on main"

case "${1-}:$#" in
    check:1) ;;
    wait:[2-9]) wait_for "${@:2}" ;;
    disks:3) disks "$2" "$3" ;;
    assemble:3) assemble "$(realpath -m "$2")" "$(realpath -m "$3")" ;;
    *) usage ;;
esac
