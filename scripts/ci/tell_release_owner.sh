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
# workflow on this branch created before this one, and `green_at` the time it finished: every red run of one break names
# the same green run, the first included (before its alarm exists), and the first red run after main recovers names the
# run that recovered it. An open alarm older than that green run belongs to the break the green run ended (main-red.yml
# closes it in its own job, later or not at all when a newer run finished first), so it is not sent. Tico keeps a
# break's task by its green run or alarm even after the task ends, and never matches a task filed before `green_at`.
# A lookup that fails leaves its fields empty; the alarm and then the release decide, the release for open tasks only.
set -uo pipefail

kind="${1:?usage: tell_release_owner.sh KIND [DETAIL]}"
detail="${2:-}"
if [ -z "${TICO_RELEASE_OWNER_HOOK:-}" ] || [ -z "${TICO_RELEASE_OWNER_HOOK_SECRET:-}" ]; then
  echo "No Release Owner hook is set up; nothing sent."
  exit 0
fi
run="${GITHUB_SERVER_URL:-https://github.com}/${GITHUB_REPOSITORY:-}/actions/runs/${GITHUB_RUN_ID:-}"
attempt="$run/attempts/${GITHUB_RUN_ATTEMPT:-1}"

get() {  # one GitHub API read, with this job's token when it has one
  local path="$1" repo="${2:-${GITHUB_REPOSITORY:-}}" token="${3-${GH_TOKEN:-${GITHUB_TOKEN:-}}}" auth=()
  [ -n "$token" ] && auth=(-H "Authorization: Bearer $token")
  curl -fsS --max-time 10 --retry 2 --retry-all-errors "${auth[@]}" -H 'Accept: application/vnd.github+json' \
    "${GITHUB_API_URL:-https://api.github.com}/repos/$repo/$path"
}

trim() {
  local s="$1"
  s="${s#"${s%%[![:space:]]*}"}"
  s="${s%"${s##*[![:space:]]}"}"
  printf '%s' "$s"
}

open_alarm() {  # the open main-red issue's number and when it was opened, or nothing
  local ops_repo ops_token repo="${GITHUB_REPOSITORY:-}" token="${GH_TOKEN:-${GITHUB_TOKEN:-}}"
  ops_repo="$(trim "${OPS_ISSUES_REPO:-}")"
  ops_token="$(trim "${OPS_ISSUES_TOKEN:-}")"
  if [ -n "$ops_repo" ] && [ "$ops_repo" != "$repo" ]; then
    repo="$ops_repo"
    [ -n "$ops_token" ] && token="$ops_token"
  fi
  [ -n "$repo" ] || return 0
  get "issues?labels=main-red&state=open&per_page=20" "$repo" "$token" |
    jq -r '[.[] | select(.pull_request == null)] | min_by(.number) | select(.) | "\(.number) \(.created_at // "")"' 2>/dev/null
}

last_green() {  # the newest green run of this workflow on this branch created before this run: its link and end, or nothing
  local own workflow created
  own="$(get "actions/runs/${GITHUB_RUN_ID:-}")" || return 0
  workflow="$(jq -r '.workflow_id // empty' <<<"$own")" created="$(jq -r '.created_at // empty' <<<"$own")"
  [ -n "$workflow" ] && [ -n "$created" ] || return 0
  # `created=<...` (URL-encoded) pages from before this run, so newer green runs cannot fill the page.
  get "actions/workflows/$workflow/runs?branch=${GITHUB_REF#refs/heads/}&status=success&created=%3C$created&per_page=30" |
    jq -r --arg created "$created" --argjson own "${GITHUB_RUN_ID:-0}" \
      '[.workflow_runs[] | select(.id != $own and .created_at < $created)] | max_by(.created_at) | select(.)
        | "\(.html_url) \(.updated_at)"' 2>/dev/null
}

alarm="" version="" release="" green="" green_at=""
if [ "$kind" = validation-red ]; then
  if [[ "$detail" =~ \ as\ ([^ ]+)\ from\  ]]; then
    version="${BASH_REMATCH[1]}"
    release="${GITHUB_REPOSITORY:-}@${GITHUB_REF:-}@$version"
  fi
  if [ -n "${GITHUB_REPOSITORY:-}" ]; then
    read -r alarm opened <<<"$(open_alarm || true)"
    [ -n "${GITHUB_RUN_ID:-}" ] && read -r green green_at <<<"$(last_green || true)"
    if [ -n "${alarm:-}" ] && [ -n "${opened:-}" ] && [ -n "$green_at" ] && [[ "$opened" < "$green_at" ]]; then
      alarm=""  # opened before the last green run ended: the previous break's, not yet closed
    fi
  fi
fi
body="$(jq -cn --arg kind "$kind" --arg run "$run" --arg sha "${GITHUB_SHA:-}" --arg ref "${GITHUB_REF:-}" \
  --arg event "${GITHUB_EVENT_NAME:-}" --arg detail "${detail:0:1500}" --arg attempt "$attempt" --arg alarm "$alarm" \
  --arg version "$version" --arg release "$release" --arg green "$green" --arg green_at "$green_at" \
  '{kind: $kind, run: $run, sha: $sha, ref: $ref, event: $event, detail: $detail, attempt: $attempt, alarm: $alarm,
    version: $version, release: $release, green: $green, green_at: $green_at}')"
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
