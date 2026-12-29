#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# Build a matched kernel and disk set in a single native Linux checkout.
set -euo pipefail
test "$#" = 4
action=$1
cpu=$2
cache=$3
out=$4
case "$cpu:$(dpkg --print-architecture)" in
    amd64:amd64|arm64:arm64) ;;
    *) echo "Use a native Linux builder for $cpu" >&2; exit 2 ;;
esac
test -n "$cache" && test -n "$out" || exit 2

# Run one evidence step. EVIDENCE.md describes the records.
evidence() { python3 -IB images/evidence.py "$@"; }

# A build uses the same cache populated by fetch. Nothing in test requires
# a network connection or privileges on the builder. The commit is empty if
# the result cannot be recorded, which does not stop a development build.
case "$action" in
    fetch) python3 -B kernel/build.py fetch "$cache/linux" ;;
    build)
        mkdir "$out"
        commit=$(evidence source)
        python3 -Bu kernel/build.py build "$cpu" "$cache/linux" "$out/native"
        ;;
    test)
        commit=$(evidence ready "$cpu" "$out")
        sh kernel/test.sh "$out/native/payload"
        ;;
    *) exit 2 ;;
esac
bash images/build.sh "$action" "$cache" "$out/native" "$out/images"

# Any failure above ends the script, so a record means that all steps passed.
case "$action" in
    build) evidence built "$cpu" "$out" "$commit" ;;
    test) evidence tested "$cpu" "$out" "$commit" ;;
esac
