#!/usr/bin/env bash
# Type-check Tico's Python code with ty (pinned) against its baseline in baselines/ty/ (one file per module; ty reads
# the .ty/baseline.json generated from them), then run the ratchet in scripts/check_ty_ratchet.py. The baseline only
# shrinks, and every new module must pass ty with zero baselined diagnostics. Takes ~1.5 seconds on a Mac; CI runs it
# inside the static checks job.
#   scripts/check_types.sh                                 check: fails on any new diagnostic or warning
#   scripts/check_types.sh --writebaseline                 rewrite baselines/ty/ after fixes (review the diff)
#   TY_BASE_REF=origin/main scripts/check_types.sh         also fail when the baseline grew or ty.toml loosened
#   scripts/check_types.sh path/to/file.py                 extra arguments go to ty check (a file to check alone)
# Local setup: scripts/dev_setup.sh creates .venv with Python 3.15, backend/requirements-dev.txt, and uv. This script
# looks for .venv (or legacy .venv-pyright) in this worktree, then in the main checkout, then python3 on PATH.
set -euo pipefail
cd "$(dirname "$0")/.."
TY="ty@1.0.0"
main_checkout="$(cd "$(git rev-parse --git-common-dir 2>/dev/null || echo .git)/.." 2>/dev/null && pwd || true)"
PYTHON_BIN=""
for candidate in \
  "$PWD/.venv/bin/python" \
  "$PWD/.venv-pyright/bin/python" \
  "${main_checkout:+$main_checkout/.venv/bin/python}" \
  "${main_checkout:+$main_checkout/.venv-pyright/bin/python}"; do
  if [ -n "$candidate" ] && [ -x "$candidate" ]; then
    PYTHON_BIN="$candidate"
    break
  fi
done
if [ -z "$PYTHON_BIN" ]; then
  PYTHON_BIN="$(command -v python3)"
  if [ -z "${CI:-}" ]; then
    echo "check_types: no .venv here or in ${main_checkout:-the main checkout}; using $PYTHON_BIN (run scripts/dev_setup.sh)" >&2
  fi
fi

# Accept --writebaseline (historical) and --update-baseline (ty's own flag).
write_baseline=0
extra_args=()
for arg in "$@"; do
  case "$arg" in
    --writebaseline | --update-baseline) write_baseline=1 ;;
    *) extra_args+=("$arg") ;;
  esac
done

if [ "$write_baseline" = 1 ]; then
  mkdir -p .ty
  uvx "$TY" check --python "$PYTHON_BIN" --baseline .ty/baseline.json --update-baseline ${extra_args[@]+"${extra_args[@]}"}
  "$PYTHON_BIN" scripts/ty_baseline.py --split
  exit 0
fi

# The pieces in baselines/ty/ are the source; ty reads the single file generated from them (git-ignored).
"$PYTHON_BIN" scripts/ty_baseline.py --generate
uvx "$TY" check --python "$PYTHON_BIN" --baseline .ty/baseline.json ${extra_args[@]+"${extra_args[@]}"}

base_ref="${TY_BASE_REF:-${PYRIGHT_BASE_REF:-}}"
if [ -n "$base_ref" ]; then
  exec "$PYTHON_BIN" scripts/check_ty_ratchet.py --base "$base_ref"
fi
exec "$PYTHON_BIN" scripts/check_ty_ratchet.py
