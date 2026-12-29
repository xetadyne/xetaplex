#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-only
# Build the two static libraries as the same unprivileged user as the Go code.
set -euo pipefail
cd /output
prefix=/output/local
inputs=/src/runtime/distfiles/v3.24
mkdir -p "$prefix"/{lib,include}

# Use the distribution's header fix and the released configure script.
# The other patches affect only the Python binding and the test harness.
tar -xzf "$inputs/libseccomp-2.6.1.tar.gz"
tar -xzf /src/runtime/recipes/main/libseccomp-*.tar.gz \
    --wildcards --strip-components=3 '*/main/libseccomp/remove-redefinition-prctl.patch'
(
    cd libseccomp-2.6.1
    patch -p1 < ../remove-redefinition-prctl.patch
    CFLAGS='-O2 -fPIC' ./configure --prefix="$prefix" --enable-static --disable-shared
    make -j2
    make install
)
test "$(pkg-config --modversion libseccomp)" = 2.6.1

# Build the amalgamation with the distribution's database features. Skip
# the interactive shell and its dependencies. Only the library is linked.
tar -xzf "$inputs/sqlite-autoconf-3530400.tar.gz"
(
    cd sqlite-autoconf-3530400
    gcc -O2 -fPIC -DSQLITE_THREADSAFE=1 -DSQLITE_ENABLE_MATH_FUNCTIONS \
        -DSQLITE_ENABLE_FTS3 -DSQLITE_ENABLE_FTS4 -DSQLITE_ENABLE_FTS5 \
        -DSQLITE_ENABLE_SESSION -DSQLITE_ENABLE_PREUPDATE_HOOK \
        -DSQLITE_ENABLE_FTS3_PARENTHESIS -DSQLITE_ENABLE_COLUMN_METADATA \
        -DSQLITE_SECURE_DELETE -DSQLITE_ENABLE_UNLOCK_NOTIFY \
        -DSQLITE_ENABLE_RTREE -DSQLITE_ENABLE_GEOPOLY -DSQLITE_USE_URI \
        -DSQLITE_ENABLE_DBSTAT_VTAB -DSQLITE_SOUNDEX \
        -DSQLITE_MAX_VARIABLE_NUMBER=250000 -c sqlite3.c
    ar rcs "$prefix/lib/libsqlite3.a" sqlite3.o
    cp sqlite3.h "$prefix/include/"
)
mkdir /output/result
exec python3 -IB /src/images/kubernetes/relink.py "$1" /src/reports /src/cache /output/result
