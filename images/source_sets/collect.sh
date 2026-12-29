#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# Collect and check the source sets of two native disk builds. Run it at the
# repository root. HOSTED.md describes each action and its files.
set -euo pipefail
export LC_ALL=C CGO_ENABLED=0 GOPROXY=off GOTOOLCHAIN=local

# All sources are public, so no command below may see an API token.
unset GH_TOKEN GITHUB_TOKEN

# Source sets in the order that a release requires.
SETS=(kernel alpine debian kubernetes)

# Explain why the action cannot continue.
die() {
    echo "$*" >&2
    exit 1
}

# Show the arguments of every action.
usage() {
    cat >&2 <<'EOF'
usage: collect.sh record CPU CACHE BUILD
       collect.sh unpack INPUTS
       collect.sh fetch INPUTS
       collect.sh stage INPUTS OUT [--local-commit FULL_ID]
       collect.sh build INPUTS OUT [--local-commit FULL_ID]
EOF
    exit 2
}

# Require a file to have the given SHA-256 digest.
check_digest() {
    echo "$1  $2" | sha256sum --check --strict --quiet -
}

# Require records of a tested build for this CPU and the checked-out commit.
check_records() {
    local folder=$1 cpu=$2 commit
    commit=$(git rev-parse --verify 'HEAD^{commit}')
    jq -es --arg cpu "$cpu" --arg commit "$commit" '
        .[0] == (.[1] | del(.checks)) and (.[1].checks | length > 0)
        and .[0].cpu == $cpu and .[0].commit == $commit' \
        "$folder/build-record.json" "$folder/test-record.json" > /dev/null ||
        die "$folder: no $cpu build and test records of commit $commit"
}

# Compare the K3s reports of one CPU with the digests reviewed in this tree.
# This must pass before any collector parses them.
check_reports() {
    local folder=$1 cpu=$2 pin
    pin=$(jq -er --arg cpu "$cpu" '.reports[$cpu].sha256' \
        images/kubernetes/layers.json)
    check_digest "$pin" "$folder/k3s-$cpu.json"
    pin=$(python3 -IB -c 'import sys
sys.path.insert(0, sys.argv[1])
from assemble import EXECUTABLES
print(EXECUTABLES[sys.argv[2]])' images/source_sets "$cpu")
    check_digest "$pin" "$folder/executable-$cpu.json"
}

# Add the files that source collection needs to a tested native build.
record() {
    local cpu=$1 cache=$2 build=$3 program=k3s
    if [ "$cpu" = arm64 ]; then program=k3s-arm64; fi
    check_records "$build" "$cpu"

    # The disk build has already inspected the air-gap archive. Inspect the
    # cached executable in the same way, without running it.
    cp "$build/images/airgap.json" "$build/k3s-$cpu.json"
    go run tools/k3s_inventory/main.go --binary "$cpu" \
        "$cache/k3s/$program" > "$build/executable-$cpu.json"
    check_reports "$build" "$cpu"

    # Root wrote the Debian sources. They contain no binary packages.
    cd "$build"
    jq -er .commit test-record.json > commit
    dpkg-query -W > packages.tsv
    # Keep the output file owned by the caller. Only the reader needs root.
    # shellcheck disable=SC2024
    sudo -n tar -C images/debian/sources -cf - . > debian-sources.tar
    sha256sum native/payload/* images/*.img.zst debian-sources.tar \
        build-record.json test-record.json "k3s-$cpu.json" \
        "executable-$cpu.json" > SHA256SUMS
}

# Check one result of the record action before unpacking anything from it.
check_result() {
    local folder=$1 cpu=$2 leaf missing
    check_records "$folder" "$cpu"
    jq -er .commit "$folder/test-record.json" | cmp - "$folder/commit"

    # The disks are absent, but their tested digests must be in the list.
    missing=$(jq -r '.files | to_entries[] | "\(.value)  \(.key)"' \
        "$folder/test-record.json" | sort |
        comm -23 - <(sort "$folder/SHA256SUMS"))
    [ -z "$missing" ] || die "$folder: SHA256SUMS lacks tested files: $missing"

    # Require an entry for every file that a later step reads. sha256sum fails
    # if it gets no entry.
    for leaf in build-record.json test-record.json debian-sources.tar \
        "k3s-$cpu.json" "executable-$cpu.json" \
        native/payload/kernel.config native/payload/kernel.release; do
        (
            cd "$folder"
            awk -v name="$leaf" '$2 == name' SHA256SUMS |
                sha256sum --check --strict --quiet -
        )
    done
    check_reports "$folder" "$cpu"

    # The Debian sources have only regular files and directories. A link or
    # device could affect other paths.
    tar -tvf "$folder/debian-sources.tar" | awk '
        !/^[-d]/ { print "unexpected archive member: " $0; bad = 1 }
        END { exit bad }' >&2
}

# Lay out both checked results as the collectors and the assembler expect.
unpack() {
    local cpu folder
    for cpu in amd64 arm64; do
        check_result "$inputs/disks-$cpu" "$cpu"
    done

    # Refuse existing directories, so files of two builds never mix. GNU tar
    # rejects names that lead out of the target directory.
    mkdir "$inputs/debian" "$inputs/reports"
    for cpu in amd64 arm64; do
        folder="$inputs/disks-$cpu"
        mkdir "$inputs/debian/$cpu"
        tar --no-same-owner --no-same-permissions \
            -C "$inputs/debian/$cpu" -xf "$folder/debian-sources.tar"
        cp "$folder/k3s-$cpu.json" "$folder/executable-$cpu.json" \
            "$inputs/reports"
    done
}

# Fill the caches from the pinned public sources. Every collector keeps its
# verified files, so this action can be repeated after a network failure.
fetch() {
    local reports="$inputs/reports" kubernetes=images/kubernetes cpu set
    for cpu in amd64 arm64; do
        check_reports "$reports" "$cpu"
    done

    # These sources do not depend on the K3s reports.
    python3 -IB kernel/build.py fetch "$inputs/linux"
    python3 -IB images/source_sets/go_sources.py fetch "$inputs/go" > /dev/null
    python3 -IB images/program_sources.py fetch "$inputs/programs" > /dev/null
    python3 -IB images/alpine/sources.py fetch \
        "$inputs/alpine" images/alpine/sources.json
    for set in alpine kubernetes; do
        python3 -IB images/source_sets/runtime.py fetch \
            "$set" "$inputs/runtime/$set"
    done

    # root_sources.py needs the projects beside its own directory, and its
    # sibling module, so it does not run in isolated mode.
    python3 -IB "$kubernetes/sources.py" fetch \
        "$reports" "$inputs/kubernetes" > /dev/null
    python3 -IB images/source_sets/dashboard.py fetch "$inputs/dashboard"
    ln -sfn kubernetes/projects "$inputs/projects"
    python3 -B "$kubernetes/root_sources.py" fetch "$inputs" > /dev/null
    python3 -IB "$kubernetes/layer_sources.py" fetch \
        "$inputs/layers" "$kubernetes/layers.json" \
        "$reports/k3s-amd64.json" "$reports/k3s-arm64.json"
    python3 -IB "$kubernetes/busybox_sources.py" fetch \
        "$reports" "$inputs/busybox" > /dev/null
    python3 -IB "$kubernetes/pause_sources.py" fetch \
        "$reports" "$inputs/pause" > /dev/null
}

# Copy the checked-in review of a set, if any, and the files that it needs.
prepare_review() {
    local set=$1 pin additions archive notice
    local source="images/source_sets/$set/review.json"
    local target="$inputs/review/$set/review.json"
    [ -e "$source" ] || return 0

    # Never replace a review that someone is still editing.
    additions="$inputs/review/$set/additions"
    mkdir -p "$additions"
    if [ ! -e "$target" ]; then
        cp "$source" "$target"
    fi
    cmp "$source" "$target" ||
        die "move or delete $target to use the review in this checkout"
    [ "$set" = alpine ] || return 0

    # The review reuses a Debian source that the layer collector has fetched.
    # Check the archive before reading it, then its copyright file.
    archive="$additions/netbase_6.4.tar.xz"
    notice="$additions/netbase-copyright.txt"
    cp "$inputs/layers/debian/netbase_6.4/netbase_6.4.tar.xz" "$archive"
    pin=$(jq -er '.files["additions/netbase_6.4.tar.xz"]' "$source")
    check_digest "$pin" "$archive"
    tar -xJOf "$archive" netbase/debian/copyright > "$notice"
    pin=$(jq -er '.files["additions/netbase-copyright.txt"]' "$source")
    check_digest "$pin" "$notice"
}

# Run one offline action of the assembler for every set.
assemble() {
    local action=$1 set
    for set in "${SETS[@]}"; do
        prepare_review "$set"
        python3 -IB images/source_sets/assemble.py "$action" "$set" \
            "$inputs" "$out" "${options[@]}"
    done
}

# Write the four drafts. Open items are normal, but problems are failures.
stage() {
    local set drafts=()
    assemble stage
    for set in "${SETS[@]}"; do
        drafts+=("$out/draft-$set.json")
    done
    jq -r '.set as $set | .problems[] | "\($set): \(.)"' "${drafts[@]}" >&2
    jq -es 'all(.[]; .problems == [])' "${drafts[@]}" > /dev/null ||
        die "the inputs have problems"
}

# Write the archives to a new directory, so they all come from one run.
build() {
    mkdir "$out"
    assemble build
}

# Resolve paths once, because the record action changes its directory.
case "${1-}:$#" in
    record:4)
        record "$2" "$(realpath -m "$3")" "$(realpath -m "$4")"
        ;;
    unpack:2|fetch:2)
        inputs=$(realpath -m "$2")
        "$1"
        ;;
    stage:3|build:3|stage:5|build:5)
        inputs=$(realpath -m "$2")
        out=$(realpath -m "$3")
        options=("${@:4}")
        [ "$#" = 3 ] || [ "$4" = --local-commit ] || usage
        "$1"
        ;;
    *) usage ;;
esac
