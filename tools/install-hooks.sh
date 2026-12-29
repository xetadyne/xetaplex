#!/bin/sh
# SPDX-License-Identifier: MIT
# Opt this clone into the tracked hooks without hiding existing hooks.
set -eu

# A source archive unpacked under another repository must not configure it.
prefix=$(git rev-parse --show-prefix)
if [ -n "$prefix" ] || [ ! -x tools/git_hooks/commit-msg ]; then
    echo 'Run from the root of a Git clone with executable hooks.' >&2
    exit 1
fi
go version

# Respect the effective setting, including inherited and global overrides.
if hooks=$(git config --get core.hooksPath); then
    if [ "$hooks" = tools/git_hooks ]; then
        echo 'The repository hooks are already enabled.'
        exit 0
    fi
    echo 'core.hooksPath is already configured. Leaving it unchanged.' >&2
    exit 1
fi

# Switching directories disables every default hook, even unrelated ones.
hooks=$(git rev-parse --git-path hooks)
for hook in "$hooks"/*; do
    case "$hook" in
        *.sample) continue ;;
    esac
    if [ -f "$hook" ] && [ -x "$hook" ]; then
        echo 'Existing executable hooks found. Leaving them unchanged.' >&2
        exit 1
    fi
done

git config --local core.hooksPath tools/git_hooks
echo 'Enabled the commit message formatter for this clone.'
