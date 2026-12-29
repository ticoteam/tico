#!/usr/bin/env bash
# The fast local gate: the checks CI's static job runs, on what you changed, one line per check with its time, and a
# non-zero exit if one fails. The checks run in parallel; each runs only when its inputs changed.
#   scripts/check.sh          what changed since the merge-base with origin/main: committed, uncommitted and new files
#   scripts/check.sh --all    every tracked file, every check (what CI's static job runs on every pull request)
# The baselines (ruff, the pytest ignores) are compared with origin/main, as CI
# compares a pull request with its base, so `git fetch origin main` first; the pre-push hook does. `git config
# core.hooksPath .githooks` runs this, and the branch conflict check, on every push. CONTRIBUTING.md lists where this
# differs from CI.
# Checks: lint.sh (ruff baseline and ruff format), test collection (pytest --collect-only), shell_lint.sh (shellcheck),
# actionlint (workflows), migration order, gates.sh (shared gate scripts and ast-grep rules with fixtures),
# check_node_types.py (the .cts/.mts scripts under scripts/, type-check strictly), the
# OpenAPI document (backend.openapi_v2 --check), the status value table (build_status_docs.py --check),
# check_wire_contract.py (runner wire contract), check_types.sh (ty on Tico's Python code against its baseline), and
# cargo fmt for the Rust crates scripts/rust_checks.sh formats (the merge queue runs that one; the static job does not).
set -uo pipefail
cd "$(dirname "$0")/.." || exit 2
# The .venv scripts/dev_setup.sh makes comes first, so the checks find its Python packages and uv with no venv
# activated (the pre-push hook, a bot's shell); the cargo rustup installs in your home is found too.
if [ -x .venv/bin/python3 ]; then PATH="$PWD/.venv/bin:$PATH"; fi
PATH="$PATH:${CARGO_HOME:-$HOME/.cargo}/bin"
export PATH
# About ten checks run at once: outside CI they yield to the other work on this computer. A caller already at 10 or
# more is left alone: Linux's renice sets the value rather than adding to it, so it could raise the priority.
if [ -z "${CI:-}" ] && [ "$(ps -o ni= -p $$)" -lt 10 ]; then renice -n 10 -p $$ >/dev/null 2>&1 || true; fi

ALL=0
case ${1:-} in
  "") ;;
  --all) ALL=1 ;;
  -h | --help) awk 'NR > 1 && /^#/ { sub(/^# ?/, ""); print; next } NR > 1 { exit }' "$0"; exit 0 ;;
  *) echo "usage: scripts/check.sh [--all]" >&2; exit 2 ;;
esac

now() { python3 -c 'import time; print(time.time())'; }
elapsed() { awk -v s="$1" -v e="$2" 'BEGIN { printf "%.1fs", e - s }'; }
T0=$(now)

# The ratchet base: origin/main, which is what CI compares a pull request with. Local main only when there is no
# origin/main at all.
ratchet=""
for ref in origin/main main; do
  if git rev-parse --verify --quiet "$ref^{commit}" >/dev/null; then ratchet=$ref; break; fi
done
RATCHET_ARGS=()
if [ -n "$ratchet" ]; then RATCHET_ARGS=(--base "$ratchet"); fi
# The merge-base is where this work starts: the changed files are those since it.
base=""
if [ -n "$ratchet" ]; then base=$(git merge-base "$ratchet" HEAD 2>/dev/null) || base=""; fi

# TOUCHED is every path that changed, deleted ones and both sides of a rename included: a deleted module can break a
# check that imports it. CHANGED is the ones that still exist, for the checks that read files.
if [ "$ALL" = 1 ]; then
  listing=$(git ls-files)
  scope="every tracked file"
elif [ -n "$base" ]; then
  listing=$(git diff --no-renames --name-only "$base" --; git ls-files --others --exclude-standard)
  scope="changed since ${base:0:9} (committed, uncommitted and new)"
else
  listing=$(git diff --no-renames --name-only HEAD --; git ls-files --others --exclude-standard)
  scope="uncommitted only (no origin/main to compare with; run git fetch)"
fi
TOUCHED=$(printf '%s\n' "$listing" | sort -u)
CHANGED=$(printf '%s\n' "$TOUCHED" | while IFS= read -r path; do
  if [ -n "$path" ] && [ -f "$path" ]; then printf '%s\n' "$path"; fi
done)
echo "check: $(grep -c . <<< "$CHANGED" || true) file(s), $scope; baselines against ${ratchet:-nothing}"

# Here-strings, not pipes into grep -q: under pipefail an early exit from grep would fail a long list.
touched() { [ "$ALL" = 1 ] || grep -qE "$1" <<< "$TOUCHED"; }

# Each check is started in the background and its line is printed in the order the checks are listed, so the output
# reads the same as a sequential run.
JOB_DIR=$(mktemp -d "${TMPDIR:-/tmp}/tico-check.XXXXXX")
trap 'rm -rf "$JOB_DIR"' EXIT
ENTRIES=()  # "S|name|reason" for a skipped check, "J|n" for job n
NAMES=()
PIDS=()

skip() {  # NAME REASON
  ENTRIES+=("S|$1|$2")
}

job() {  # NAME COMMAND...: starts it in the background; its result is printed once it has finished
  local n=${#NAMES[@]}
  NAMES+=("$1")
  shift
  (
    start=$(now)
    "$@" > "$JOB_DIR/$n.out" 2>&1
    status=$?
    printf '%s %s %s\n' "$status" "$start" "$(now)" > "$JOB_DIR/$n.status"
  ) &
  PIDS+=("$!")
  ENTRIES+=("J|$n")
}

# shellcheck disable=SC2329  # job calls it by name
after() {  # JOB COMMAND...: waits for job number JOB to finish, then runs the command (it reads what that job writes)
  local n=$1
  shift
  while [ ! -f "$JOB_DIR/$n.status" ]; do sleep 0.2; done
  "$@"
}

# The Rust crates rust_checks.sh formats, and its toolchain. A crate listed as pending reports but does not fail.
RUST_CRATES=$(sed -n 's/^CRATES="\(.*\)"$/\1/p' scripts/rust_checks.sh)
# shellcheck disable=SC2016  # the sed pattern matches the literal ${RUST_TOOLCHAIN:-...} in rust_checks.sh
RUST_TOOLCHAIN=$(sed -n 's/^TOOLCHAIN="${RUST_TOOLCHAIN:-\(.*\)}"$/\1/p' scripts/rust_checks.sh)
RUST_TOOLCHAIN=${RUST_TOOLCHAIN:-1.99.1}
# shellcheck disable=SC2329  # job calls it by name
rust_fmt() {  # CRATE: cargo fmt --check as rust_checks.sh runs it
  local crate=$1 pending=0 status=0 out
  if ! command -v cargo >/dev/null 2>&1; then echo "cargo is not installed: run scripts/dev_setup.sh --rust"; return 1; fi
  if grep -qx "$crate" scripts/rust-fmt-pending.txt; then pending=1; fi
  out=$(cd "$crate" && if printf '%s\n' "$(rustup toolchain list 2>/dev/null)" | grep -q "^$RUST_TOOLCHAIN"; then
          cargo +"$RUST_TOOLCHAIN" fmt --check; else cargo fmt --check; fi 2>&1) || status=$?
  if [ "$status" -ne 0 ] && ! grep -q '^Diff in' <<< "$out"; then
    printf '%s\n' "$out"
    return 1
  fi
  if [ "$pending" = 1 ]; then
    if [ "$status" -eq 0 ]; then
      echo "$crate is formatted: remove it from scripts/rust-fmt-pending.txt"
      return 1
    fi
    return 0
  fi
  if [ "$status" -ne 0 ]; then printf '%s\n' "$out"; return 1; fi
  return 0
}

# 1. Python lint, as lint.sh runs it in CI: the ruff baseline (counts only go down, against origin/main), the pytest
# ignore count, and ruff format over the whole repository. The ruff settings and the pytest config are inputs too.
# lint.sh also runs pr_checks.py smoke-check, which reads the smoke set and the browser runner's core scripts.
lint_inputs='\.pyi?$|^runner_support/|^ruff\.toml$|^baselines/ruff/|^pytest\.ini$|^baselines/landmines/|^skills/honest-code/|^scripts/(lint|lint_baseline|landmines|pytest_warning_ignores|baseline_files)\.(sh|py)$|^scripts/queue-smoke\.json$'
if touched "$lint_inputs"; then
  job "lint (ruff baseline, format)" env LINT_BASE_REF="$ratchet" bash scripts/lint.sh
else
  skip "lint (ruff baseline, format)" "no Python, ruff or pytest config changed"
fi

# 1, continued. Some landmine rules read more than Python: no-flight-in-hub reads SQL files; no-tauri reads Markdown,
# workflows, Cargo.toml, package.json, app/, desktop/, web/, scripts/ and files named for Tauri; relay-single-header-get
# reads relay-rs/src/ and live-timer-reassigned-uncleared web/src/live/. lint.sh runs landmines.py only when the lint
# job above runs, so a change to those files alone is checked here.
if ! touched "$lint_inputs" \
  && touched '\.(sql|md)$|^\.github/workflows/|(^|/)(Cargo\.toml|package\.json)$|^(app|desktop|web|scripts|relay-rs/src|runner-rs/src)/|(^|[^a-zA-Z])[Tt][Aa][Uu][Rr][Ii]'; then
  job "landmines (SQL, docs and build files)" python3 scripts/landmines.py --check --base "$ratchet"
else
  skip "landmines (SQL, docs and build files)" "the lint job runs it, or no file its bans read changed"
fi

# 1a. No Python file imports a test module (scripts/check_test_imports.py): shared names live in the tests' helpers/.
if touched '\.py$|^scripts/test-imports-allowed\.txt$'; then
  job "test imports (no test module imported)" python3 scripts/check_test_imports.py
else
  skip "test imports (no test module imported)" "no Python file changed"
fi

# 1b. Every test file collects. A test that imports a module that is gone, or a name it lost, fails here instead of in
# CI's test job. Removing a module breaks the tests that import it, not the files that changed, so every test file is
# collected: about 5 s in one process, nothing run. Warnings stay warnings here (-p no:warnings); the test run itself
# makes them errors.
# shellcheck disable=SC2329  # job calls it by name
collect_tests() {
  local out status=0
  out=$(python3 -m pytest --collect-only -qq -n 0 -p no:cacheprovider -p no:warnings \
    backend/tests setup/tests scripts/tests 2>&1) || status=$?
  if [ "$status" -ne 0 ]; then
    grep -E '^_+ ERROR collecting |^E   |^(ERROR|INTERNALERROR) ' <<< "$out" || printf '%s\n' "$out" | tail -n 40
  fi
  return "$status"
}
if touched '\.py$|^pytest\.ini$'; then
  job "tests collect (pytest --collect-only)" collect_tests
else
  skip "tests collect (pytest --collect-only)" "no Python file or pytest config changed"
fi

# 1c. The TLA+ models under formal/ (docs/dev/formal-verification.md): each fixed model passes, each model of main before
# its fix fails, and fresh runs of web/src/data/held.ts, web/src/live/stream.ts, web/src/features/calls/session.ts, of
# the backend's execution and call code and of the runner (runner-rs fv_trace tests, when cargo is here) conform to
# their models. Offline: it uses an everystate already installed and never downloads one.
formal_inputs='^formal/|^scripts/check_formal\.py$|^web/src/(data/held|live/stream|features/calls/session)(\.trace\.test)?\.ts$|^web/src/live/fake-stream\.ts$|^backend/tests/(test_formal_[a-z_]+_trace|helpers/formal_trace)\.py$|^backend/execution(_[a-z]+)?\.py$|^backend/modules/channels/calls/calls\.py$|^runner-rs/src/(fv_trace|follow|keeper|hosts/codex)(\.rs$|/)'
if ! touched "$formal_inputs"; then
  skip "formal models (everystate)" "no file under formal/, a traced web module (held.ts, stream.ts, session.ts) or the traced backend or runner code changed"
elif ! command -v everystate >/dev/null 2>&1 && [ ! -x node_modules/.bin/everystate ] && [ ! -x web/node_modules/.bin/everystate ]; then
  job "formal layout (configs)" python3 scripts/check_formal.py --lint
  skip "formal models (everystate)" "everystate is not installed (npm install -g everystate@0.4.3); CI does not run it either"
else
  # Each live run needs its own tools (the web runs web/node_modules, the backend runs pytest, the runner runs cargo): one that is missing
  # is a SKIP line printed under the job, never a failure, and never takes the other runs with it.
  job "formal models (everystate)" python3 scripts/check_formal.py --offline --skip-missing
fi

# 2. Migration names and timestamps against origin/main's history, as CI checks a pull request. Only additions matter.
if touched '^backend/migrations/|^scripts/check_migration_order\.py$'; then
  if [ -n "$ratchet" ]; then
    job "migration order" python3 scripts/check_migration_order.py --base "$ratchet" --head HEAD --base-name main
  else
    skip "migration order" "no origin/main to compare with"
  fi
else
  skip "migration order" "no migration changed"
fi

# 3. Shell scripts: shellcheck on the changed ones, leaving out vendored code as CI does. Every tracked one when the
# checker or its pinned tool changed.
shell_files=()
if [ "$ALL" != 1 ]; then
  while IFS= read -r path; do
    [ -n "$path" ] || continue
    case $path in */vendor/* | vendor/*) continue ;; esac
    case $path in
      *.sh) shell_files+=("$path") ;;
      *) if head -n 1 -- "$path" | grep -qE '^#!/.*[/ ](ba)?sh( |$)'; then shell_files+=("$path"); fi ;;
    esac
  done <<< "$CHANGED"
fi
if [ "$ALL" = 1 ] || touched '^scripts/(shell_lint|pinned_tool)\.sh$'; then
  job "shellcheck (all tracked)" bash scripts/shell_lint.sh
elif [ "${#shell_files[@]}" -gt 0 ]; then
  job "shellcheck (${#shell_files[@]} changed)" bash scripts/shell_lint.sh ${shell_files[@]+"${shell_files[@]}"}
else
  skip "shellcheck" "no shell script changed"
fi

# 4. Workflows: actionlint over every workflow, as CI runs it, when anything under .github changed (a workflow can call
# another one, and the lint config lives there).
if [ "$ALL" = 1 ] || touched '^\.github/|^scripts/pinned_tool\.sh$'; then
  job "actionlint (all workflows)" bash scripts/pinned_tool.sh actionlint
else
  skip "actionlint" "no workflow changed"
fi

# 5. Rust formatting for the crates rust_checks.sh checks.
rust_any=0
for crate in $RUST_CRATES; do
  if [ "$ALL" = 1 ] || touched "^$crate/"; then
    rust_any=1
    job "rust fmt $crate" rust_fmt "$crate"
  fi
done
if [ "$rust_any" = 0 ]; then skip "rust fmt" "no Rust crate changed"; fi

# 6b. The API spec is generated from the app's routes and never committed: it must generate, and the same bytes twice.
#     The API guide's operation table (docs/api.md) follows the same tags.
if touched '^backend/.*\.pyi?$|^docs/api\.md$|^scripts/build_api_docs\.py$'; then
  job "openapi spec (generates the same bytes twice)" python3 -m backend.openapi_v2 --check
  job "API guide tags (docs/api.md)" python3 scripts/build_api_docs.py --check
else
  skip "openapi spec (generates the same bytes twice)" "no backend Python or API guide changed"
fi

# 6b'. The value table in docs/status-and-state.md is generated from backend/status_values.py.
if touched '^backend/status_values\.py$|^docs/status-and-state\.md$|^scripts/build_status_docs\.py$'; then
  job "status value lists (docs/status-and-state.md)" python3 scripts/build_status_docs.py --check
else
  skip "status value lists (docs/status-and-state.md)" "no status list or its page changed"
fi

# 6b''. Documentation links, anchors, docs/README.md index completeness, and retired UI/CLI wording.
if touched '^docs/|^README\.md$|^scripts/check_docs\.py$|^backend/markdown_outline\.py$'; then
  job "docs drift (links, index, wording)" python3 scripts/check_docs.py
else
  skip "docs drift (links, index, wording)" "no docs or docs checker changed"
fi

# 6c. The TypeScript Node runs (scripts/ and bench/ .cts, .mts and .d.ts files) type-checks strictly, with no baseline
# (scripts/check_node_types.py). Any TypeScript file is an input: it must sit in a project. The base config and the
# npm packages whose types the scripts read are inputs too.
if touched '\.([cm]?ts|tsx)$|(^|/)tsconfig(\.node)?\.json$|^package(-lock)?\.json$|^scripts/check_node_types\.py$'; then
  job "node types (scripts/ TypeScript)" python3 scripts/check_node_types.py
else
  skip "node types (scripts/ TypeScript)" "no TypeScript changed"
fi

# 9. The runner wire contract. It reads the contract and backend/models.py and takes a fraction of a second, so it runs
# on every change rather than tracking its inputs. CI also compares it, and the public API, with published releases.
job "runner wire contract (offline)" python3 scripts/check_wire_contract.py --offline

# Gates may inspect any path. New gates and rules need no input list here; uncommitted and new files count too.
if touched '.'; then
  job "verification gates" bash scripts/gates.sh ${RATCHET_ARGS[@]+"${RATCHET_ARGS[@]}"}
else
  skip "verification gates" "no file changed"
fi

# 10. Python types: ty on ty.toml's include list, against its baseline and ratchet. ty follows imports, so a change to
# any Python file, or to the packages the venv installs, can change it.
if touched '\.pyi?$|^ty\.toml$|^scripts/(check_types\.sh|check_ty_ratchet\.py|ty_baseline\.py|baseline_files\.py)$|^baselines/ty/|^backend/requirements[^/]*\.(txt|in)$'; then
  job "types (ty baseline)" env TY_BASE_REF="$ratchet" bash scripts/check_types.sh
else
  skip "types (ty baseline)" "no Python or type config changed"
fi

# Wait for each check in order and print its line; a failure shows its output.
passed=0 failed=0 skipped=0
for entry in ${ENTRIES[@]+"${ENTRIES[@]}"}; do
  kind=${entry%%|*}
  rest=${entry#*|}
  if [ "$kind" = S ]; then
    skipped=$((skipped + 1))
    printf '  SKIP  %-38s %s\n' "${rest%%|*}" "${rest#*|}"
    continue
  fi
  n=$rest
  wait "${PIDS[$n]}" 2>/dev/null || true
  status=1 start=0 end=0
  if [ -f "$JOB_DIR/$n.status" ]; then read -r status start end < "$JOB_DIR/$n.status"; fi
  word=PASS
  if [ "$status" -eq 0 ]; then passed=$((passed + 1)); else word=FAIL; failed=$((failed + 1)); fi
  printf '  %-4s  %-38s %7s\n' "$word" "${NAMES[$n]}" "$(elapsed "$start" "$end")"
  if [ "$status" -ne 0 ] && [ -s "$JOB_DIR/$n.out" ]; then sed 's/^/        /' "$JOB_DIR/$n.out"; fi
  # A missing local rules tool passes with a warning; keep it visible through this wrapper.
  if [ "$status" -eq 0 ] && [ "${NAMES[$n]}" = "verification gates" ]; then
    grep '^gates: WARNING:' "$JOB_DIR/$n.out" || true
  fi
  # A formal run left out for a missing tool passes, with its SKIP line shown.
  if [ "$status" -eq 0 ] && [ "${NAMES[$n]}" = "formal models (everystate)" ]; then
    grep '^SKIP ' "$JOB_DIR/$n.out" | sed 's/^/        /' || true
  fi
done

echo "check: $passed passed, $failed failed, $skipped skipped in $(elapsed "$T0" "$(now)")"
if [ "$(git config --get core.hooksPath 2>/dev/null || true)" != .githooks ]; then
  echo "hint: the pre-push hook is off in this clone. Turn it on once: git config core.hooksPath .githooks"
fi
if [ "$failed" -gt 0 ]; then exit 1; fi
exit 0
