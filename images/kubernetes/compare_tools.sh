#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# Keep the upstream Linux header overlay inside this one comparison.
set -euo pipefail
test "$#" = 4
test "$(id -u)" -ne 0

# Upstream installs header files into /usr/include for host tools. Copy
# the distribution headers first so existing compiler inputs remain usable.
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
cp -a --no-preserve=ownership /usr/include "$work/include"

# Mount only in a private namespace. Drop privileges before opening the
# source inputs or invoking make, and leave no network for the build.
sudo -n unshare --mount --propagation private --net -- /bin/bash -ec '
    mount --bind "$1" /usr/include
    shift
    exec "$@"
' compare "$work/include" /usr/bin/sudo -n -u "$(id -un)" \
    python3 -IB images/kubernetes/root_config.py "$1" "$2" "$3" --rebuild "$4"
