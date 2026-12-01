#!/usr/bin/env bash
# Hand something on the release path to its owner, the Release Owner bot on Tico Team: a merge queue group that failed,
# a test that passed only on its retry, or a release validation of main that went red. The bot decides what it is and
# fixes it the same day: the test at its cause, or deletes it (docs/releasing.md#who-fixes-a-red-or-flaky-test).
#
#   scripts/ci/tell_release_owner.sh KIND [DETAIL]
#
# KIND is queue-failed, queue-flaky or validation-red; DETAIL is a short line (the flaky tests, say). It posts a small
# JSON body to TICO_RELEASE_OWNER_HOOK, an incoming webhook on Tico Team, signed with TICO_RELEASE_OWNER_HOOK_SECRET
# (HMAC-SHA256 hex in X-Hub-Signature-256). Without both (a fork, a copy of the repository) it does nothing. It never
# fails its job: a hand-off that cannot be sent is a warning.
#
# `attempt` is this run attempt's link (the value for `reuse.event`; `event` stays GitHub's event name). A
# validation-red also names its break, so Tico keeps one open task per break and comments there for each later
# failure (the automation's create_task `reuse`):
# `alarm` is the open main-red issue (the main-red alarm keeps one per break; none yet on a break's first failure,
# since main-red.yml opens it after this run), and `release` is the repository, ref and version being validated, read
# from DETAIL ("Validate <sha> as <version> from <previous>"). `green` is the link of the newest green run of this
# workflow on this branch created before this one: every red run of one break names the same green run, the first
# included (before its alarm exists), and the first red run after main recovers names the run that recovered it. Tico
# keeps a break's task by its alarm or its green run even after the task ends. A lookup that fails leaves its field
# empty; the release then decides, for open tasks only.
set -uo pipefail

kind="${1:?usage: tell_release_owner.sh KIND [DETAIL]}"
detail="${2:-}"
if [ -z "${TICO_RELEASE_OWNER_HOOK:-}" ] || [ -z "${TICO_RELEASE_OWNER_HOOK_SECRET:-}" ]; then
  echo "No Release Owner hook is set up; nothing sent."
  exit 0
fi
run="${GITHUB_SERVER_URL:-https://github.com}/${GITHUB_REPOSITORY:-}/actions/runs/${GITHUB_RUN_ID:-}"
attempt="$run/attempts/${GITHUB_RUN_ATTEMPT:-1}"

open_alarm() {  # the open main-red issue's number, or nothing
  local token="${GH_TOKEN:-${GITHUB_TOKEN:-}}" auth=()
  [ -n "$token" ] && auth=(-H "Authorization: Bearer $token")
  curl -fsS --max-time 10 "${auth[@]}" -H 'Accept: application/vnd.github+json' \
    "${GITHUB_API_URL:-https://api.github.com}/repos/${GITHUB_REPOSITORY:-}/issues?labels=main-red&state=open&per_page=20" |
    jq -r '[.[] | select(.pull_request == null) | .number] | min // empty' 2>/dev/null
}

last_green() {  # the link of the newest green run of this workflow on this branch created before this run, or nothing
  local token="${GH_TOKEN:-${GITHUB_TOKEN:-}}" auth=() api="${GITHUB_API_URL:-https://api.github.com}/repos/${GITHUB_REPOSITORY:-}"
  local own workflow created
  [ -n "$token" ] && auth=(-H "Authorization: Bearer $token")
  own="$(curl -fsS --max-time 10 "${auth[@]}" -H 'Accept: application/vnd.github+json' \
    "$api/actions/runs/${GITHUB_RUN_ID:-}")" || return 0
  workflow="$(jq -r '.workflow_id // empty' <<<"$own")" created="$(jq -r '.created_at // empty' <<<"$own")"
  [ -n "$workflow" ] && [ -n "$created" ] || return 0
  curl -fsS --max-time 10 "${auth[@]}" -H 'Accept: application/vnd.github+json' \
    "$api/actions/workflows/$workflow/runs?branch=${GITHUB_REF#refs/heads/}&status=success&per_page=30" |
    jq -r --arg created "$created" --argjson own "${GITHUB_RUN_ID:-0}" \
      '[.workflow_runs[] | select(.id != $own and .created_at < $created)] | max_by(.created_at) | .html_url // empty' \
      2>/dev/null
}

alarm="" version="" release="" green=""
if [ "$kind" = validation-red ]; then
  if [[ "$detail" =~ \ as\ ([^ ]+)\ from\  ]]; then
    version="${BASH_REMATCH[1]}"
    release="${GITHUB_REPOSITORY:-}@${GITHUB_REF:-}@$version"
  fi
  [ -n "${GITHUB_REPOSITORY:-}" ] && alarm="$(open_alarm || true)"
  [ -n "${GITHUB_REPOSITORY:-}" ] && [ -n "${GITHUB_RUN_ID:-}" ] && green="$(last_green || true)"
fi
body="$(jq -cn --arg kind "$kind" --arg run "$run" --arg sha "${GITHUB_SHA:-}" --arg ref "${GITHUB_REF:-}" \
  --arg event "${GITHUB_EVENT_NAME:-}" --arg detail "${detail:0:1500}" --arg attempt "$attempt" --arg alarm "$alarm" \
  --arg version "$version" --arg release "$release" --arg green "$green" \
  '{kind: $kind, run: $run, sha: $sha, ref: $ref, event: $event, detail: $detail, attempt: $attempt, alarm: $alarm,
    version: $version, release: $release, green: $green}')"
signature="$(printf '%s' "$body" | openssl dgst -sha256 -hmac "$TICO_RELEASE_OWNER_HOOK_SECRET" -r | cut -d' ' -f1)"
# One hand-off per run attempt and kind: a retried delivery is the same call to Tico, which drops the repeat.
if ! curl -fsS --max-time 20 --retry 3 --retry-all-errors -o /dev/null \
  -H 'Content-Type: application/json' \
  -H "X-Hub-Signature-256: sha256=$signature" \
  -H "Idempotency-Key: ${GITHUB_RUN_ID:-0}-${GITHUB_RUN_ATTEMPT:-1}-$kind" \
  --data "$body" "$TICO_RELEASE_OWNER_HOOK"; then
  echo "::warning title=Release Owner not told::The $kind hand-off to Tico Team could not be sent; see $run"
fi
exit 0
