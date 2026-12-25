#!/bin/bash
# Run a heavy local command (a full test suite, the browser tests, a release validation, a cargo build) in one of a
# few box-wide slots, at low priority, so the bots on one computer don't all run them at once.
#
#   scripts/heavy.sh <command> [args...]
#
# A slot is a lock file in TICO_HEAVY_LOCK_DIR (default ~/.cache/tico-heavy: the bots' sandboxes on one box share
# the home folder, not /tmp, which is each sandbox's own), taken with flock by this script, so it is let go however
# the job ends: exit, kill or timeout. A sandbox that may only read that folder (Codex's default) takes the same locks,
# once an ordinary run or scripts/dev_setup.sh has made the slot files. TICO_HEAVY_SLOTS (default 2) is how many run
# at once. With no slot free, the command waits for one and says so once: "waiting for heavy-job slot (n holders)".
# The wait has no limit: a job that gave up waiting would run on a full box, and one killed while it waits has started
# nothing and holds nothing. Start a wrapped job detached when a turn must not wait.
# The command runs under nice -n 10, in its own process group, and keeps its exit code.
# A TERM, INT or HUP stops that whole group (TERM, then KILL after 10 s) before the slot goes, so a suite's workers
# never outlive their slot; a KILL of this script does the same. A Mac has no flock command, so perl (part of macOS)
# takes the same lock there. With neither, or a lock folder that cannot be locked, it runs unlocked with a warning. On
# hosted CI (CI set), or inside a job that already holds a slot (TICO_HEAVY_HELD), it runs as it is.
# With TICO_HEAVY_REMOTE=1 the command runs on a fresh VM instead (scripts/remote.py), on the pushed HEAD.
set -u

if [ "$#" -eq 0 ]; then
  echo "usage: scripts/heavy.sh <command> [args...]" >&2
  exit 2
fi
if [ -n "${CI:-}" ] || [ -n "${TICO_HEAVY_HELD:-}" ]; then
  exec "$@"
fi
if [ "${TICO_HEAVY_REMOTE:-}" = 1 ]; then
  exec python3 "$(dirname "$0")/remote.py" -- "$@"
fi
export TICO_HEAVY_HELD=1

# The budget never stops work: without a working lock the command runs anyway, niced, and the log says why.
unlocked() {
  echo "heavy.sh: $1; running without a slot" >&2
  shift
  exec nice -n 10 "$@"
}

# Locks fd 9 without waiting: 0 when taken, 1 when another job holds it, anything else when it cannot be locked. The
# lock belongs to the open file this shell keeps, so it outlives the command that took it.
if command -v flock >/dev/null 2>&1; then
  take() { flock -n 9; }
elif command -v perl >/dev/null 2>&1; then
  take() {
    perl -MErrno=EWOULDBLOCK -MFcntl=:flock -e \
      'open(my $f, "<&=", 9) or exit 71; exit 0 if flock($f, LOCK_EX | LOCK_NB); exit($! == EWOULDBLOCK ? 1 : 71)'
  }
else
  unlocked "flock not found" "$@"
fi

slots=${TICO_HEAVY_SLOTS:-2}
case $slots in '' | *[!0-9]* | 0) slots=2 ;; esac
dir=${TICO_HEAVY_LOCK_DIR:-${HOME:-/tmp}/.cache/tico-heavy}
mkdir -p "$dir" 2>/dev/null ||
  unlocked "cannot create the lock folder $dir (run scripts/dev_setup.sh outside the sandbox, or set TICO_HEAVY_LOCK_DIR)" "$@"
# Every slot file, not only the one this run takes, for the runs that can read this folder and not write it.
i=0
while [ "$i" -lt "$slots" ]; do
  { : >>"$dir/slot.$i"; } 2>/dev/null
  i=$((i + 1))
done

# This shell holds the slot (fd 9) and the command does not inherit it, so the slot goes when this shell ends,
# however it ends. Job control puts the command in its own process group, which a stop ends as a whole: the
# coordinator and the workers it started, never the caller's group.
run() {
  # Only this shell holds the pipe's write end (fd 8), so its read end (fd 7) closes when this shell ends. The slot
  # is ours, so its pipe's name is too. A lock folder this run cannot write has the pipe in the temporary folder
  # instead, and where that takes none either there is no watcher.
  pipe="$dir/pipe.$i"
  watcher=""
  rm -f "$pipe" 2>/dev/null
  if ! mkfifo "$pipe" 2>/dev/null; then
    pipe="${TMPDIR:-/tmp}/tico-heavy-pipe.$$"
    mkfifo "$pipe" 2>/dev/null || pipe=""
  fi
  # shellcheck disable=SC2094  # two ends of one pipe
  if [ -n "$pipe" ] && { exec 8<>"$pipe" 7<"$pipe"; } 2>/dev/null; then watcher=wanted; fi
  [ -z "$pipe" ] || rm -f "$pipe"
  set -m
  nice -n 10 "$@" 7<&- 8>&- 9>&- &
  child=$!
  # A KILL cannot be trapped, and a caller that kills this script's group misses the command's. This watcher, in a
  # group of its own, then ends the command, and keeps the slot (fd 9) until it has.
  if [ -n "$watcher" ]; then
    (
      exec 8>&-
      read -r _ <&7
      end_command
    ) </dev/null >/dev/null 2>&1 &
    watcher=$!
    exec 7<&-
  fi
  set +m
  trap stop TERM INT HUP
  wait "$child"
  finish $?
}

finish() {
  trap '' TERM INT HUP
  if [ -n "$watcher" ]; then
    kill -TERM -- "-$watcher" 2>/dev/null
    wait "$watcher" 2>/dev/null
  fi
  exit "$1"
}

stop() {
  trap '' TERM INT HUP
  end_command
  wait "$child"
  finish $?
}

end_command() {
  kill -TERM -- "-$child" 2>/dev/null
  n=0
  while kill -0 -- "-$child" 2>/dev/null; do
    n=$((n + 1))
    [ "$n" -eq 100 ] && kill -KILL -- "-$child" 2>/dev/null
    sleep 0.1
  done
}

said=""
while :; do
  holders=0
  i=0
  while [ "$i" -lt "$slots" ]; do
    # A lock needs no write: a sandbox that can only read the folder opens the same file for reading.
    { exec 9>>"$dir/slot.$i"; } 2>/dev/null || { exec 9<"$dir/slot.$i"; } 2>/dev/null ||
      unlocked "cannot open $dir/slot.$i (run scripts/dev_setup.sh outside the sandbox, or set TICO_HEAVY_LOCK_DIR)" "$@"
    take
    case $? in
      0) run "$@" ;;
      1) holders=$((holders + 1)) ;;   # another job holds this slot
      *)
        exec 9>&-
        unlocked "cannot lock $dir/slot.$i (set TICO_HEAVY_LOCK_DIR to a local folder)" "$@"
        ;;
    esac
    exec 9>&-
    i=$((i + 1))
  done
  if [ -z "$said" ]; then
    echo "waiting for heavy-job slot ($holders holders)" >&2
    echo "heavy.sh: the command has not started; if yours has a time limit, run it in the background" >&2
    said=1
  fi
  sleep 2
done
