#!/bin/sh
# SPDX-License-Identifier: MPL-2.0
# CLEANSWEEP: fetch everything the build needs into the repo (after ESTAMPIE's tools/setup_toolchain.sh, same author),
# so nothing is installed in $HOME and nothing runs that isn't pinned. Every download is checked against
# tools/toolchain.lock (SHA-256 for files, the commit for git) before it is unpacked; a mismatch stops the script.
#   .toolchain/bin         osv-scanner (tools/osv_scan.sh)
#   .toolchain/uv          uv, where none is installed (a fresh CI runner): it makes .venv
#   .venv                  Python 3.14 with the packages in uv.lock (uv sync --frozen)
# A step is skipped when its folder already holds the pinned version; change a pin and run it again to update. The
# compiler and the SDK's package files are in the build image (tools/toolchain.lock build-image), which Docker pulls
# by digest when tools/build.py first runs: nothing here comes from JieLi or Gitee.
# --only takes a comma-separated list of steps (uv, python, osv-scanner): CI fetches just what a job
# needs through the same checks.
#   tools/setup_toolchain.sh [--only STEP,...]
set -eu
STEPS=python,osv-scanner
USAGE="usage: tools/setup_toolchain.sh [--only STEP,...]"
while [ $# -gt 0 ]; do
    case "$1" in
        --only) [ $# -ge 2 ] || { echo "$USAGE"; exit 2; }; STEPS=$2; shift ;;
        *) echo "$USAGE"; exit 2 ;;
    esac
    shift
done
want() { case ",$STEPS," in *",$1,"*) true ;; *) false ;; esac; }
cd "$(dirname "$0")/.."
ROOT=$PWD
TC=.toolchain
DL=$TC/downloads
mkdir -p "$DL"

case "$(uname -s)-$(uname -m)" in
    Darwin-arm64) PLATFORM=darwin-arm64 ;;
    Linux-x86_64) PLATFORM=linux-x64 ;;
    *) echo "setup_toolchain: no pins for $(uname -s) $(uname -m) (tools/toolchain.lock)"; exit 1 ;;
esac

die() { echo "setup_toolchain: $*" >&2; exit 1; }

# The lock line for NAME on this platform ("any" and "git" lines match every platform): version, hash, url.
pin() {
    awk -v n="$1" -v p="$PLATFORM" '$1 == n && ($2 == p || $2 == "any" || $2 == "git") \
        { print $3, $4, $5; found = 1; exit } END { if (!found) exit 1 }' tools/toolchain.lock \
        || die "no $1 for $PLATFORM in tools/toolchain.lock"
}

sha256() { if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1"; else shasum -a 256 "$1"; fi | cut -d' ' -f1; }

# Download URL to $DL once, over HTTPS only, and check it against the pinned hash (also when cached). Prints the
# file's path; callers stop when it fails (file=$(fetch ...) || exit 1).
fetch() {
    url=$1 want=$2 file=$DL/$(basename "$1")
    if [ ! -f "$file" ]; then
        curl --proto '=https' --tlsv1.2 -fL --retry 3 -o "$file.part" "$url"
        mv "$file.part" "$file"
    fi
    got=$(sha256 "$file")
    [ "$got" = "$want" ] || { rm -f "$file"; die "$(basename "$file"): SHA-256 $got, pinned $want (removed; not unpacked)"; }
    echo "$file"
}

# A folder is current when its .pin holds the lock's hash.
current() { [ -f "$1/.pin" ] && [ "$(cat "$1/.pin")" = "$2" ]; }

# Unpack a verified archive into a fresh folder, then swap it in for DEST.
unpack() {
    archive=$1 dest=$2 hash=$3
    rm -rf "$dest.new" && mkdir -p "$dest.new"
    tar -xf "$archive" -C "$dest.new"
    echo "$hash" > "$dest.new/.pin"
    rm -rf "$dest" && mv "$dest.new" "$dest"
}

# uv, the pinned release (only asked for where none is installed: CI). Its archive holds uv and uvx in one folder.
if want uv; then
    set -- $(pin uv)
    if ! current $TC/uv "$2"; then
        file=$(fetch "$3" "$2") || exit 1
        unpack "$file" $TC/uv "$2"
        for d in $TC/uv/uv-*/*; do mv "$d" $TC/uv/; done
        rmdir $TC/uv/uv-*
    fi
    [ "$($TC/uv/uv --version | cut -d' ' -f2)" = "$1" ] || die "$TC/uv: uv doesn't run, or isn't $1"
fi

# Python 3.14 and the packages in uv.lock (hash-pinned; pyproject.toml says why these versions).
if want python; then
    UV=$TC/uv/uv
    [ -x $UV ] || UV=$(command -v uv) || die "needs uv (https://docs.astral.sh/uv/, or --only uv)"
    "$UV" sync --frozen ${UV_SYNC_ARGS:-}              # (UV_SYNC_ARGS: other groups, as CI wants)
fi

# osv-scanner.
if want osv-scanner; then
    set -- $(pin osv-scanner)
    if [ "$(cat $TC/bin/osv-scanner.pin 2>/dev/null)" != "$2" ]; then
        mkdir -p $TC/bin
        file=$(fetch "$3" "$2") || exit 1
        cp "$file" $TC/bin/osv-scanner
        chmod 755 $TC/bin/osv-scanner
        echo "$2" > $TC/bin/osv-scanner.pin
    fi
fi

echo "setup_toolchain: done in $ROOT (uv run tools/build.py, tests/run_tests.sh, tools/osv_scan.sh)"
