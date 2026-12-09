#!/usr/bin/env bash
# The runner's contract with the real `claude`, `codex` and `agy` CLIs (runner-rs/src/cli_contract.rs, docs/harnesses.md).
# Runs whichever of them are on PATH, in an empty home, up to authentication and never through it.
#
#   scripts/cli_contract.sh            # the CLIs on PATH
#   scripts/cli_contract.sh --latest   # first install the newest of each into a throwaway folder, as a cloud
#                                      # computer's runner does (`[update] policy = "latest"`), and check those
set -euo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
if [ "${1:-}" = --latest ]; then
  tools="$(mktemp -d)"
  trap 'rm -r "$tools"' EXIT
  npm install --silent --no-audit --no-fund --prefix "$tools" @anthropic-ai/claude-code@latest @openai/codex@latest
  # npm can succeed even when it omits the native package the Codex launcher needs.
  codex_version=$(node -p 'require(process.argv[1]).version' "$tools/node_modules/@openai/codex/package.json") || codex_version=unknown
  printf 'cli contract: installed @openai/codex@%s\n' "$codex_version"
  codex_failed=0
  for flag in --version --help; do
    if output=$(timeout --kill-after=2s 10s "$tools/node_modules/.bin/codex" "$flag" </dev/null 2>&1); then
      continue
    else
      status=$?
    fi
    message=$(printf '@openai/codex@%s %s exited %s\n%s' "$codex_version" "$flag" "$status" "$output")
    if [ "${GITHUB_ACTIONS:-}" = true ]; then
      message=${message//%/%25}
      message=${message//$'\r'/%0D}
      message=${message//$'\n'/%0A}
      printf '::error title=Codex startup in the release CLI advisory::%s\n' "$message"
    else
      printf '%s\n' "$message" >&2
    fi
    codex_failed=1
  done
  if [ "$codex_failed" -ne 0 ]; then
    exit 1
  fi
  AGY_PREFIX="$tools/antigravity" "$root/runner-rs/harnesses/antigravity-install-v1.sh"
  export PATH="$tools/antigravity/bin:$tools/node_modules/.bin:$PATH"
fi
for cli in claude codex agy; do
  command -v "$cli" >/dev/null || { echo "cli contract: no \`$cli\` on PATH (try --latest)" >&2; exit 2; }
done
# One test at a time: each starts a real CLI, and two of them wait on the provider's answer.
cargo test --locked --manifest-path "$root/runner-rs/Cargo.toml" cli_contract:: -- --ignored --test-threads 1 --nocapture
