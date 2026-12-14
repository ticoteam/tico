#!/bin/sh
# sqlite.sh build DEST | install SRC | tools DEST | use SRC | key | check: the SQLite every image runs, at SQLITE_VERSION
# from docker/versions.env (the images mount it at /tmp/versions.env; CI names it in TICO_VERSIONS_ENV).
#   build    download the amalgamation (refused unless it matches SQLITE_SHA3_256) and compile libsqlite3.so.0 into DEST
#   install  images: put SRC/libsqlite3.so.0 in place of Debian's copy, the one Python's _sqlite3 links, then check
#   tools    CI: put a patchelf in DEST beside the build (the runner's, or apt's), so a cached build needs no apt
#   use      CI (.github/actions/sqlite): point only this Python's _sqlite3 at a copy of SRC/libsqlite3.so.0 beside it,
#            with SRC/patchelf, leaving the runner's own SQLite (and /usr/bin/sqlite3) alone, then check
#   key      the CI cache key of a build: OS release, CPU, this script and the SQLITE_* pin
#   check    fail unless Python's sqlite3 reports SQLITE_VERSION with the features Tico uses
# In the images Debian's library stays diverted (dpkg-divert), so an apt install or upgrade cannot put the old one back.
set -eu
# The pin, read as KEY=VALUE lines (never sourced: this runs as root), and refused unless each value is well formed.
versions=${TICO_VERSIONS_ENV:-/tmp/versions.env}
[ -r "$versions" ] || { echo "sqlite.sh: no pin file $versions" >&2; exit 1; }
pin() { sed -n "s/^$1=//p" "$versions" | head -n 1; }
SQLITE_VERSION=$(pin SQLITE_VERSION)
SQLITE_ID=$(pin SQLITE_ID)
SQLITE_YEAR=$(pin SQLITE_YEAR)
SQLITE_SHA3_256=$(pin SQLITE_SHA3_256)
printf '%s %s %s %s\n' "$SQLITE_VERSION" "$SQLITE_ID" "$SQLITE_YEAR" "$SQLITE_SHA3_256" \
  | grep -Eqx '[0-9]+\.[0-9]+\.[0-9]+ [0-9]{7} 20[0-9]{2} [0-9a-f]{64}' \
  || { echo "sqlite.sh: $versions needs SQLITE_VERSION, SQLITE_ID, SQLITE_YEAR and SQLITE_SHA3_256" >&2; exit 1; }
as_root() { if [ "$(id -u)" = 0 ]; then "$@"; else sudo "$@"; fi; }
case "$1" in
  build)
    dl=$(mktemp -d)
    curl -fsSL --retry 3 -o "$dl/s.zip" "https://www.sqlite.org/$SQLITE_YEAR/sqlite-amalgamation-$SQLITE_ID.zip"
    python3 - "$dl/s.zip" "$SQLITE_SHA3_256" <<'PY'
import hashlib, sys, zipfile
path, want = sys.argv[1:]
with open(path, "rb") as f:
    got = hashlib.sha3_256(f.read()).hexdigest()
if got != want:
    raise SystemExit(f"{path}: sha3-256 {got}, expected {want}")
zipfile.ZipFile(path).extractall(sys.argv[1] + ".d")
PY
    # Debian's feature set (its libsqlite3-0 pragma compile_options), so nothing Tico relies on changes.
    # ENABLE_UPDATE_DELETE_LIMIT is left out: it needs the full source tree, and Tico has no DELETE/UPDATE ... LIMIT.
    # DEFAULT_MEMSTATUS=0 is not Debian's: memory statistics take one process-wide mutex on every allocation, which
    # the free-threaded server's request threads would all queue for (Tico never reads them).
    mkdir -p "$2"
    gcc -O2 -fPIC -shared -Wl,-soname,libsqlite3.so.0 -o "$2/libsqlite3.so.0" \
      -DSQLITE_THREADSAFE=1 -DSQLITE_USE_URI -DSQLITE_SECURE_DELETE -DSQLITE_SOUNDEX -DSQLITE_LIKE_DOESNT_MATCH_BLOBS \
      -DSQLITE_DEFAULT_RECURSIVE_TRIGGERS -DSQLITE_MAX_SCHEMA_RETRY=25 -DSQLITE_MAX_VARIABLE_NUMBER=250000 \
      -DSQLITE_ENABLE_COLUMN_METADATA -DSQLITE_ENABLE_DBSTAT_VTAB -DSQLITE_ENABLE_MATH_FUNCTIONS \
      -DSQLITE_ENABLE_FTS3 -DSQLITE_ENABLE_FTS3_PARENTHESIS -DSQLITE_ENABLE_FTS3_TOKENIZER \
      -DSQLITE_ENABLE_FTS4 -DSQLITE_ENABLE_FTS5 \
      -DSQLITE_ENABLE_PREUPDATE_HOOK -DSQLITE_ENABLE_RTREE -DSQLITE_ENABLE_SESSION -DSQLITE_ENABLE_STMTVTAB \
      -DSQLITE_ENABLE_UNLOCK_NOTIFY -DSQLITE_DEFAULT_MEMSTATUS=0 \
      "$dl/s.zip.d/sqlite-amalgamation-$SQLITE_ID/sqlite3.c" -lm ;;
  install)
    ext=$(python -c 'import _sqlite3; print(_sqlite3.__file__)')
    lib=$(readlink -f "$(ldd "$ext" | awk '$1 == "libsqlite3.so.0" { print $3 }')")
    [ -f "$lib" ] || { echo "$ext does not link libsqlite3.so.0" >&2; exit 1; }
    # Debian's copy is kept outside every loader directory: beside the new one it has the same SONAME, and
    # ldconfig (which apt's libc-bin trigger reruns) would link libsqlite3.so.0 back to it.
    mkdir -p /usr/lib/tico-sqlite-debian
    dpkg-divert --quiet --local --rename --divert "/usr/lib/tico-sqlite-debian/${lib##*/}" --add "$lib"
    install -m 0644 "$2/libsqlite3.so.0" "$lib"
    ldconfig
    for found in $(ldconfig -p | awk '$1 == "libsqlite3.so.0" { print $NF }'); do
      [ "$(readlink -f "$found")" = "$lib" ] || { echo "the loader still finds $found" >&2; exit 1; }
    done
    exec sh "$0" check ;;
  tools)
    command -v patchelf >/dev/null \
      || { as_root apt-get update -qq && as_root apt-get install -y -qq --no-install-recommends patchelf; }
    mkdir -p "$2"
    install -m 0755 "$(command -v patchelf)" "$2/patchelf" ;;
  use)
    ext=$(python -c 'import _sqlite3; print(_sqlite3.__file__)')
    dir=${ext%/*}
    patchelf=$2/patchelf
    sudo=''
    [ -w "$dir" ] || [ "$(id -u)" = 0 ] || sudo=sudo
    # Its own name, so no other copy of libsqlite3.so.0 (LD_LIBRARY_PATH, the loader cache) can stand in for it.
    $sudo install -m 0644 "$2/libsqlite3.so.0" "$dir/libtico-sqlite3.so.0"
    $sudo "$patchelf" --set-soname libtico-sqlite3.so.0 "$dir/libtico-sqlite3.so.0"
    # $ORIGIN, for the loader: the extension's own folder (once, if a step runs again).
    old=$("$patchelf" --print-rpath "$ext")
    case ":$old:" in
      *":\$ORIGIN:"*) rpath=$old ;;
      *) rpath="\$ORIGIN${old:+:$old}" ;;
    esac
    $sudo "$patchelf" --replace-needed libsqlite3.so.0 libtico-sqlite3.so.0 --set-rpath "$rpath" "$ext"
    needed=$("$patchelf" --print-needed "$ext")
    if ! printf '%s\n' "$needed" | grep -qx libtico-sqlite3.so.0 || printf '%s\n' "$needed" | grep -qx libsqlite3.so.0; then
      echo "sqlite.sh: $ext needs [$needed], not libtico-sqlite3.so.0 alone" >&2
      exit 1
    fi
    exec sh "$0" check ;;
  key)
    os=$(sed -n 's/^ID=//p' /etc/os-release | tr -d '"')$(sed -n 's/^VERSION_ID=//p' /etc/os-release | tr -d '"')
    hash=$({ cat "$0"; grep '^SQLITE_' "$versions"; } | sha256sum | cut -c1-16)
    echo "tico-sqlite-$os-$(uname -m)-$hash" ;;
  check)
    python - "$SQLITE_VERSION" <<'PY'
import sqlite3, sys
want = sys.argv[1]
if sqlite3.sqlite_version != want:
    raise SystemExit(f"Python's sqlite3 is SQLite {sqlite3.sqlite_version}, expected {want}")
c = sqlite3.connect(":memory:")
options = {row[0] for row in c.execute("pragma compile_options")}
missing = {"ENABLE_FTS5", "ENABLE_DBSTAT_VTAB", "ENABLE_MATH_FUNCTIONS", "MAX_VARIABLE_NUMBER=250000", "DEFAULT_MEMSTATUS=0"} - options
if missing:
    raise SystemExit(f"SQLite {want} lacks {sorted(missing)}")
print(f"SQLite {want} ok")
PY
    ;;
  *) echo "usage: sqlite.sh build DEST | install SRC | tools DEST | use SRC | key | check" >&2; exit 1 ;;
esac
