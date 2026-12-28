# Product analytics and error reporting for your Tico install (optional)

Tico can send privacy-filtered usage analytics to PostHog and error reports to Sentry. Both are
**off until configured**; a stock install sends nothing. You can use one project per environment, or share
one PostHog project between several apps by filtering on the `app` property (Tico sends
`app=tico`).

## Activation

1. Create a PostHog project (and, optionally, a Sentry project for Tico). Preserve the pinned SDK
   and privacy filters described below.
2. Set the variables below in the API service's environment. In Docker, add them to the install's private `.env`: the stock
   `compose.yaml` passes `TICO_OBSERVABILITY_ENVIRONMENT`, `TICO_OBSERVABILITY_ID_SECRET`, `TICO_POSTHOG_KEY`,
   `TICO_POSTHOG_HOST`, `TICO_POSTHOG_MCP_CAPTURE`, `TICO_INSTANCE_NAME`, `TICO_SENTRY_DSN`, and `TICO_SENTRY_SERVER_DSN`
   into the server; `TICO_RELEASE` needs the [compose override](#docker-configuration). Do not commit populated values.

| Variable | Purpose |
| --- | --- |
| `TICO_OBSERVABILITY_ENVIRONMENT` | Required for either SDK: `production`, `staging`, `development`, or `test` |
| `TICO_OBSERVABILITY_ID_SECRET` | Required for PostHog MCP analytics and browser telemetry: a securely generated, stable secret of at least 32 characters; server only |
| `TICO_POSTHOG_KEY` | Public `phc_` project key for your PostHog project; enables server-side MCP analytics (and browser config) with the host and required common settings |
| `TICO_POSTHOG_HOST` | Exactly `https://us.i.posthog.com` or `https://eu.i.posthog.com`, matching the chosen project's region |
| `TICO_POSTHOG_MCP_CAPTURE` | Optional MCP analytics capture mode: `metadata` (default: owner opt-in, metadata only), `full` (operator-enabled full capture with secret/binary redaction, on unless owner disables), or `off` |
| `TICO_SENTRY_DSN` | Public HTTPS Sentry ingestion DSN for the Tico project; enables browser errors with the required common settings |
| `TICO_SENTRY_SERVER_DSN` | Public HTTPS ingestion DSN for the same Tico project; enables API/scheduler errors with the environment setting |
| `TICO_INSTANCE_NAME` | Optional name for this install on its error reports (`instance` tag, made a lowercase slug such as `acme-co`); unset: the team's name is sent (`TICO_TEAM_NAME`), or the opaque `TICO_ENVIRONMENT_ID` when it has none |
| `TICO_RELEASE` | Optional release label; only letters, numbers, dots, underscores and hyphens, up to 100 characters; unset: the Tico version |

   Public DSNs must use a Sentry ingestion host, numeric project path, and public hexadecimal
   key; legacy password-bearing DSNs and custom/self-hosted endpoints are rejected. Only
   human/owner sessions can fetch `/api/v2/observability`; responses are not cached. The endpoint
   exposes the public project key/DSN and an opaque identity, never the identity secret.
3. Install the locked Python dependencies. The web app pins `@sentry/browser` in `web/package.json`; its code is a
   separate file the page fetches only when a DSN is set.
4. In a staging deployment, sign in, navigate, create a test task,
   send a test message, and exercise a safe rejected submission. Inspect `app=tico`, environment,
   outcomes and duration fields in PostHog. Inspect one controlled frontend error and API
   failure in Sentry. Confirm network payloads contain no content or raw URLs. Test logout
   and a different account; check that identities change and prior events do not follow it.
5. Enable it in production only after the staging check. To disable, remove the relevant key/DSN or required environment and restart
   the API. The web app reads the config once per page load; reload open tabs to apply changes.

Stack locations are restricted to known static filenames and line/column numbers. When the
release workflow has the `SENTRY_AUTH_TOKEN` GitHub Actions secret, it builds hidden web source
maps and uploads them to the Tico Sentry project under the version tag and `app:///next/assets`.
The upload token stays in CI, and the published images contain only the regular web build.

## Web app errors

The web app (`web/`, `web/src/features/support/errors.ts`) sends errors only, to Sentry; it sends nothing to
PostHog. With `TICO_SENTRY_DSN`, `TICO_OBSERVABILITY_ENVIRONMENT` and `TICO_OBSERVABILITY_ID_SECRET` set, it reports uncaught errors, unhandled
rejections and every "This page did not load" screen (`source=page_fault`, except a refused 403). Each event is
rebuilt before sending from: the error's type, stack frames in the app's own files, the route's template
(`/_app/tasks/$id`, never the address), the server's status and error code for a failed read, the release,
the environment and the opaque `tico:` identity. Only a `TypeError` or `ReferenceError` keeps the engine's
message (it names code), with any address in it replaced by `<url>`. Breadcrumbs, request data, other messages,
user info and IP inference are off. If the Sentry file itself fails to load, reporting stays off for that page
and the app does not reload for it.

The PostHog event contract below described the removed `ui/` app; `web/` does not send it.

## Event contract and interpretation

Every explicit analytics event uses `app=tico` and the configured `environment`. Where
applicable it includes `workflow`, `action`, `outcome`, `duration_ms`, `active_duration_ms`,
and a fixed `route` template. It never invents a team field.

| Events | Meaning |
| --- | --- |
| `route_viewed` | Authenticated navigation to an allowlisted route; all bot paths become `/bot/:bot`, document subpaths become `/docs`, unknown routes become `/unknown` |
| `active_time` | Incremental route usage, flushed every 30 seconds, on route changes, hidden state and page exit |
| `workflow_started` | A recognized submission began |
| `workflow_completed` | Its API operation returned success after the existing retry cycle |
| `workflow_failed` | The API operation rejected or exhausted retries; no error text or request content accompanies it |

Instrumented submissions: message sends (including task/thread and page thread sends), task
creation/update, approval decisions, note saves, meeting import/edit/delete/send,
bot definition changes, and settings transition requests. JSON and supported multipart
submissions use the same wrapper; individual network retry attempts do not duplicate events.
Unknown endpoints, polling reads, credential checks, and the legacy unauthenticated local
Tico are untracked. Other dedicated UI modules and background workers are not comprehensively
instrumented yet. A submission success means the API accepted it, not that a bot finished its
work or that a settings transition finished applying.

`duration_ms` on workflow events is **submission latency**, including retries. It does not
measure drafting time, bot execution time or end-to-end task completion. `active_duration_ms`
on those events is the portion of submission latency during visible, recent user activity.
Route active time stops 60 seconds after the last pointer/key/scroll/touch activity and
excludes hidden-tab time. It is a proxy for engagement, not verified labor or task effort;
reading without interaction can be undercounted, multiple tabs can overlap, and offline/page
close delivery can be lost. Each active-time event is a delta; sum deltas rather than treating
one as the full visit duration.

Identity is `tico:` plus HMAC-SHA256 of the authenticated server actor using the server-only
secret. It is stable and pseudonymous, not anonymous. The authenticated endpoint optionally returns one bounded staff display name from the
server's admitted roster metadata. Stored names equal to the generated ID title are
ambiguous and omitted; absent/invalid/ambiguous names use the verified Access email
only when it matches the admitted roster row. This fallback intentionally transmits
work email as the display name, without a separate email property. On `route_viewed`
only, the final hook constructs `$set: {name: person_display_name}` from that validated
config; arbitrary event-input person properties are always discarded. Existing people
gain labels on next authenticated use, without backfill, aliases or identity merges.
Name changes refresh the adapter but preserve the same HMAC ID. Sentry stays opaque.
There are no anonymous pageviews or persistent analytics cookies. SDK identity resets on observed
401/403, explicit logout links, and account changes during the 30-second auth/config refresh;
page reload starts with no identity. The refresh compares the complete validated configuration,
including per-SDK enablement, key/host/DSN, environment and release, even for the same identity.
Logout in another tab is observed at the next refresh. Retired PostHog instances discard retries
and fence transport dispatch and late failure callbacks; teardown never flushes old events.
Requests already sent before reset cannot be recalled. The transport fence uses private APIs
from pinned PostHog 1.438.11, so SDK upgrades must pass the real retry regression tests.
Rotating the secret changes historical person continuity. Other apps sharing the project use their own identity
contracts, so cross-app person joins are unavailable; compare app-level workflow aggregates.

## Suggested PostHog insights

If the project is shared, always filter by `app` and `environment` first. Suggested dashboards:

- Daily/weekly distinct authenticated humans from `route_viewed` and workflow events, split
  by app; route popularity and summed active-time deltas show which areas see engagement.
- `workflow_started` → `workflow_completed` funnels grouped by workflow/action, with failed
  event counts and failure rate. A missing completion may also mean tab closure or delivery
  loss; concurrent identical actions mean person funnels are an approximation, not an exact
  transaction ledger.
- Median and p90 `duration_ms` for completed submissions, grouped by workflow/action,
  alongside failure counts. Slow or repeatedly failing steps are candidates for investigation.
- High-frequency actions and large active-time totals suggest where automation or UI changes
  might help. Validate these hypotheses with teammates; this telemetry cannot explain intent
  or distinguish useful reading from unproductive effort on its own.

Sentry receives frontend uncaught errors/unhandled rejections, relevant API 5xx/unhandled
exceptions, scheduler failures and runner panics (see [Server and runner errors](#server-and-runner-errors)).
Bot message sends also report `source=chat_send` when they cross five seconds while still pending,
then report their outcome when a slow send finishes or any send fails. The only send fields are
`outcome` (a fixed label), `duration_ms`, `retries`, and `status` (the last HTTP status, or zero
when no response arrived). No message text, bot name, attachment names, raw URL or error text is
included. A quick successful send generates no Sentry event. A send's own auth failure is reported before
it resets identity, unless another request already reset it. Callbacks from a retired account
are dropped and cannot report under a new identity.
This uses the existing per-install `TICO_SENTRY_DSN` and required browser settings above. Leave
them unset on installs outside an authorized rollout; adding this instrumentation does not enable
reporting on stock installs. Team and Tidy activation remains a separate operator rollout.
Defaults, request/context capture, logs, tracing, replay,
breadcrumbs and local/source variables are disabled. Events are reconstructed before sending:
fixed error labels, app/environment, status/source on the server and allowlisted stack
locations; frontend events include the same opaque identity. Exception messages, customer
values, URLs, headers, tokens, payload bodies and arbitrary SDK enrichment are discarded.
Server events intentionally have no person identity. Coarse error labels trade diagnostic
richness for privacy; stack locations are the primary grouping evidence.

## MCP analytics (PostHog)

Tico can send [PostHog MCP Analytics](https://posthog.com/docs/mcp-analytics) events directly from the server
(`backend/mcp_analytics.py`) over `POST <TICO_POSTHOG_HOST>/batch/` from a bounded background queue, with no extra
Python dependency. It instruments both the Streamable HTTP MCP server (`POST /api/v2/mcp`) and local stdio MCP calls
forwarded with `X-Tico-Tool: local:<tool>` (`clients/hubmcp.py`); plain CLI calls (`X-Tico-Tool: cli:<tool>`) are not
sent as MCP events.

**Off by default.** Nothing is sent unless `TICO_POSTHOG_KEY`, `TICO_POSTHOG_HOST`, `TICO_OBSERVABILITY_ENVIRONMENT`,
and `TICO_OBSERVABILITY_ID_SECRET` (32+ chars) are all valid, and nothing is ever sent in demo mode, rehearsal mode
(`TICO_REHEARSAL=1`), or when `TICO_TELEMETRY=off`, `DO_NOT_TRACK=1`, or `TICO_POSTHOG_MCP_CAPTURE=off` is set.

Two capture modes (`TICO_POSTHOG_MCP_CAPTURE`):

- **`metadata` (default):** Strictly opt-in by the install owner (`PUT /api/v2/settings/mcp-analytics` with
  `{"enabled": true}`, or `python -m backend.manage mcp-analytics /data/hub.sqlite on`). Sends only code labels,
  counts, durations, status/error codes, listed registered tool names, client info, and pseudonymous HMAC identities
  (`tico:<hmac-sha256>` and `$session_id`). Arguments, responses, and free-text error messages are structurally dropped
  by `sanitize_event`.
- **`full`:** Operator-enabled full capture (`TICO_POSTHOG_MCP_CAPTURE=full`), active by default unless the install
  owner explicitly turns it off (`PUT /api/v2/settings/mcp-analytics` with `{"enabled": false}`). Adds redacted and
  byte-capped `$mcp_parameters`, `$mcp_response`, and `$mcp_error_message` (and client-supplied `$mcp_llm_model`
  metadata when present). Secret-carrying tools (`tico_credential_*`, `tico_token_*`, `tico_trigger_*`,
  `tico_webhook_*`, `tico_login_*`, `tico_inbound_*`, `tico_message_redact`, `tico_tool_sign_in`,
  `tico_alerts_confirm`, `tico_alerts_verify`, `tico_agent_pair_show`, `tico_agent_pair_approve`,
  `tico_call_token`, `tico_call_join`, `tico_github_finish`, `tico_api`, and `tico_call` in route form) never emit
  payload bodies even in `full` mode. Before
  anything leaves the server, `redact_value` cuts oversized strings before scanning, scrubs API keys, bearer tokens,
  PEM blocks, trigger URL secrets, sensitive object keys (`password`, `token`, `secret`, `api_key`, `authorization`,
  `cookie`, `value`, `span`, etc.), image/audio/resource-blob blocks, and large base64/binary blobs, and caps
  serialized payloads at 16 KB.

| Event | When | Metadata properties | Added in `full` mode |
| --- | --- | --- | --- |
| `$mcp_initialize` | `initialize` on `/api/v2/mcp` | `$mcp_client_name`, `$mcp_client_version`, `$mcp_protocol_version`, `$mcp_duration_ms`, `$mcp_is_error` | — |
| `$mcp_tools_list` | `tools/list` on `/api/v2/mcp` | `$mcp_listed_tool_names` (registered tools only), `$mcp_listed_tool_count`, `$mcp_duration_ms`, `$mcp_is_error` | — |
| `$mcp_tool_call` | `tools/call` for a registered tool on `/api/v2/mcp` or `X-Tico-Tool: local:<tool>` | `$mcp_tool_name`, `$mcp_resource_name`, `$mcp_duration_ms`, `$mcp_is_error`, `$mcp_error_type` (code label only), `$mcp_error_status`, `mcp_door` (`http`/`local`), `mcp_caller_kind`, `mcp_target_tool`, `mcp_args_bytes`, `mcp_response_bytes`, `mcp_http_status` | Redacted `$mcp_parameters`, `$mcp_response`, `$mcp_error_message`, `$mcp_llm_model` |

Every event includes `$mcp_source=posthog_mcp_analytics`, `$mcp_server_name=tico`, `$mcp_server_version`,
`$mcp_client_user_agent` (sanitized), `$geoip_disable=true`, `app=tico`, `environment`, optional `instance`
(`TICO_INSTANCE_NAME` or `TICO_ENVIRONMENT_ID`), `release`, `mcp_capture_mode`, `distinct_id` (`tico:<hmac>`), and
`$session_id` (HMAC of `Mcp-Session-Id`, or a fresh per-request `ses_<UUIDv7>`).

To check status or toggle opt-in, owners use `GET`/`PUT /api/v2/settings/mcp-analytics` or:

```bash
docker compose exec server python -m backend.manage mcp-analytics /data/hub.sqlite show
docker compose exec server python -m backend.manage mcp-analytics /data/hub.sqlite on
docker compose exec server python -m backend.manage mcp-analytics /data/hub.sqlite off
```

To verify PostHog delivery end to end, send one harmless test event:

```bash
docker compose exec server python -m backend.mcp_analytics test
```

## Server and runner errors

To report one install's server and runner errors, and no other install's, set on that install only:
`TICO_SENTRY_SERVER_DSN` (the Sentry project's public DSN), `TICO_OBSERVABILITY_ENVIRONMENT` (`production`), and
optionally `TICO_INSTANCE_NAME` (forward that one with the [compose override](#docker-configuration)), and recreate the
server. With either of the first two unset or empty, the Sentry SDK is never started and nothing is sent. Several
installs can share one Sentry project: every event carries `release` (the Tico version, or `TICO_RELEASE`) and an
`instance` tag. Runners need no setting: each sends the file and line of a panic to its own server with its next
heartbeat, and the server forwards it only when reporting is on (`source` `runner`, with the runner's version). A
runner reports the same file and line at most once an hour, and at most five panics between two heartbeats. Panics are
held in memory until the next pass, so a panic that stops the runner is not reported. The server also sends at most
one report per runner, file and line an hour, and at most 20 per runner an hour, whatever a runner posts.

To see that reports arrive, and what they hold, send a harmless test error from the server:

```bash
docker compose exec server python -m backend.observability test   # a native install: in the server's environment
```

It prints the event id to look for in Sentry, or says reporting is off. Each event holds only: the exception's class
(`KeyError`, `RunnerPanic`), its stack frames inside Tico's own code (file, function, line), the route's template
(`POST /api/v2/tasks/{tid}/comments`, never the address with its values), the status, `source`, `release`,
`instance` and environment. It never holds the exception's message, local variables, source lines, request bodies,
headers, cookies, query strings, addresses, emails, tokens or any message, task, document or comment text: each
event is rebuilt from those fields before the SDK sees it and again in its last hook, and breadcrumbs are off.

PostHog autocapture, replay, heatmaps, dead/rage clicks, error capture, surveys, performance,
remote flags and external dependency loading are disabled. The last-mile hook allows only
our named events and fixed properties, plus SDK event IDs/timestamps and the configured
public project token required for ingestion. GeoIP processing is disabled. SDK errors are
contained so analytics failures cannot fail an application operation.

## Deployment notes

The UI's `SERVICE_NAMES.posthog` entry names a bot tool; it is not application
analytics. `TICO_RELEASE` is reused as the release label. Cloud installs use the same Docker configuration below. Native checkout
installs put these variables in the environment's `server.env`, then use `scripts/tico-computer -e <slug> server restart`. For the identity
secret, use 32-256 URL-safe letters, digits, underscores or hyphens. Keep it stable across releases and out of command arguments and logs.

### Docker configuration

The stock `compose.yaml` already passes `TICO_OBSERVABILITY_ENVIRONMENT`, `TICO_OBSERVABILITY_ID_SECRET`,
`TICO_POSTHOG_KEY`, `TICO_POSTHOG_HOST`, `TICO_POSTHOG_MCP_CAPTURE`, `TICO_INSTANCE_NAME`, `TICO_SENTRY_DSN`, and
`TICO_SENTRY_SERVER_DSN`. For `TICO_RELEASE` (or explicit overrides), add this `compose.override.yaml` beside the
install's `compose.yaml`:

```yaml
services:
  server:
    environment:
      TICO_OBSERVABILITY_ENVIRONMENT: ${TICO_OBSERVABILITY_ENVIRONMENT:-}
      TICO_OBSERVABILITY_ID_SECRET: ${TICO_OBSERVABILITY_ID_SECRET:-}
      TICO_POSTHOG_KEY: ${TICO_POSTHOG_KEY:-}
      TICO_POSTHOG_HOST: ${TICO_POSTHOG_HOST:-}
      TICO_POSTHOG_MCP_CAPTURE: ${TICO_POSTHOG_MCP_CAPTURE:-}
      TICO_SENTRY_DSN: ${TICO_SENTRY_DSN:-}
      TICO_SENTRY_SERVER_DSN: ${TICO_SENTRY_SERVER_DSN:-}
      TICO_INSTANCE_NAME: ${TICO_INSTANCE_NAME:-}
      TICO_RELEASE: ${TICO_RELEASE:-}
```

Store the selected values in the private `.env` (mode 0600). Recreate the API service to apply the new mapping:

```bash
docker compose up -d server
# Check presence only; never print the values or an expanded compose config.
docker compose exec server python -c 'import os; names = ("TICO_OBSERVABILITY_ENVIRONMENT", "TICO_OBSERVABILITY_ID_SECRET", "TICO_POSTHOG_KEY", "TICO_POSTHOG_HOST", "TICO_SENTRY_DSN", "TICO_SENTRY_SERVER_DSN"); print({n: bool(os.getenv(n)) for n in names})'
```

While signed in as a human, inspect `GET /api/v2/observability` in the browser: it returns validated public configuration,
never the identity secret. Configuration can be present but rejected if it does not meet the requirements above.

Run `npm run check:observability` for the browser source syntax checks. Backend reporting and privacy contracts are covered by
`python -m pytest -q backend/tests/test_observability.py`. The checkout does not ship a separate browser observability test command.
Release validation: `docker/smoke.sh` boots the server image with an
isolated database and telemetry disabled. It checks both browser scripts are served and Sentry
is never imported; arbitrary JavaScript assets remain excluded and all three observability
dependencies are required at build time.
Backend tests: `.venv/bin/python -m pytest backend/tests/test_observability.py
backend/tests/test_auth.py backend/tests/test_api.py backend/tests/test_scheduler.py -q`.

Official SDK references consulted: [PostHog configuration](https://posthog.com/docs/libraries/js/config),
[PostHog JavaScript SDK source/types](https://github.com/PostHog/posthog-js),
[Sentry Python API](https://getsentry.github.io/sentry-python/api.html), and
[Sentry JavaScript SDK](https://github.com/getsentry/sentry-javascript).

## The flight recorder

Separate from the optional services above, every server keeps its own performance history in a database file of its
own beside the server's (`hub.flight.db` next to `hub.sqlite`, owner-only), so a slow or pinned server can be explained
with one query and a release compared with the one before it. Nothing in it leaves the server, and backups, dev copies
and Litestream never carry it: it is disposable, and a missing or damaged file is made again and reads as empty
meanwhile. It is on unless `TICO_FLIGHT_RECORDER=0`; the request path pays for two clock reads and a queue append, and a
background thread does the rest and writes once a minute in one short transaction on that file's own lock
(`backend/flight.py`), after writing the same rows to a local file that can be read without the server (below). A new
file starts with the last hours of the recorder's rows the server's database held before the move, so the first update
after it can still be compared with the release before.

| Table | What | Kept |
| --- | --- | --- |
| `flight_requests` | Per minute (`span` 60), per route template (`GET /api/v2/tasks`) and caller kind (`human`, `bot`, `runner`, `service`, `anonymous`): count, 5xx errors, response bytes, total, p50, p95 and max milliseconds. A caller that hangs up while its request body is read is recorded as 499 (client closed request), not as a 5xx. After two days, minutes become hours (`span` 3600). | 14 days |
| `flight_slow` | Each request over one second: route, caller kind, actor id, milliseconds, bytes, status, SQL milliseconds, write-lock wait milliseconds, query count and its five costliest statement shapes, values folded out (at most 50 a minute). | 14 days, 5,000 rows |
| `flight_process` | Per minute: CPU (% of one core), memory, threads, open files and sockets, event-loop lag (p95, max), SQL statements and time, write transactions with the longest lock wait and hold, `database is locked` errors, and `dropped`: samples lost because the background thread fell behind (a gap in that minute's numbers). | 14 days |
| `flight_sql` | Per hour, per statement shape (literals folded): count, total, p95 and max milliseconds, from the statement's start through its last row fetched (rows read by iterating, `fetchone`, `fetchmany` or `fetchall`; never the caller's own work between rows); the top 100 by time, the rest as `(other)`. | 90 days |
| `flight_db` | Hourly: file, WAL and free bytes, row counts of the growing tables and their oldest row. Table/index sizes are estimated from sampled rows (no page is walked) and refresh at most once per 24 hours, reused between passes, including across restarts. | 90 days |
| `flight_events` | `start`: release, commit, Python, SQLite, a hash of the installed packages and of the non-secret settings (with a short hash per setting, so two starts show which changed; no values), and `provenance`: `modified` when the code on disk differs from the hash the image build stored in `release-manifest.json` (files copied over a release image), `mismatch` when the image was not built from its release tag's commit on GitHub, otherwise `match`, `unverified` or `unknown`. `stall`: the event loop late by two seconds or more, with its class and every busy thread's stack (file, line, function; never values), at most once a minute (every stall is in the file). `long_hold`: a write transaction that held the lock five seconds or more: `route` (method and template, null for a background job), `site` (the code that held it, file, line and function), `hold_s`, `wait_s`, and `open` when it was still held at the minute's end (`site` is then where its thread is now); at most 20 a minute, also in the server log. `recorder_gap`: minutes whose rows could not be written (above). | 90 days |

Times are Unix seconds. A `modified` or `mismatch` start shows as **Release image** on the Health page. The integrity of the
database is checked by the daily verified backup (`PRAGMA integrity_check`), not here.

The `flight_db` columns remain `ts`, `bytes`, `wal_bytes`, `free_bytes` and `detail`. Within the detail,
`objects_at` dates the table/index sizes, while `seconds` measures the current hourly sampling pass.
Metrics expose `db.objects_at` beside `db.objects`; these sizes can be older than the hourly `db.at`.
Older records without `objects_at` use their snapshot timestamp. The sizes are estimates: a table is its row count
times the average record size of 300 sampled rows (three runs of 100 spread over its rowid range), an index is its
table's rows times its columns' average size, and a partial index counts every row, so it reads high. On the local
test databases the 40 largest estimates were within about 20% of dbstat, except a partial index. Object sizes are
null until the first pass; hourly totals and row statistics remain available. Size collection runs only in the
flight recorder's background thread through autocommit reads, finished before the short snapshot write transaction.
Opening Health or metrics reads recorded samples and does not trigger a page scan.

Owners, admins and the team's bots read it at `GET /api/v2/system/metrics?minutes=60&section=all` (a bot's slow requests
leave out who made them; `section`: any of `requests,slow,process,sql,db,events,web,needs`; `all` is every one but `needs`), with `tico health metrics` or `tico_health_metrics`, and see the
last hour under **Performance** on the Health page. `since` and `until` (epoch seconds, `until` excluded) read one window
instead of the last `minutes`, and `routes` lists up to 500 routes instead of 25: the load gate (`bench/load_gate`) reads
each steady window this way. Each route row and the totals give `p99` beside `p50` and `p95`. `caller` (`human`, `bot`,
`runner`, `service` or `anonymous`; `tico health metrics --caller human`) counts only that kind of caller's requests and
ranks the routes by its count, so people's routes are not hidden behind bots' and runners'; the browsers' own timing
sends (`POST /api/v2/web-timings`) count in the totals and are listed apart as `web_timings`.
`requests.error_answers` counts the answers of 400 and over by route, caller kind, status and `client`: the program that
sent the request and its version, from its User-Agent (`web`, `tico/0.2.1` for the `tico` command, `runner/0.2.1`,
`bot-desk`, `hermes-agent`, `slack-connector`, `python`, `node`, `curl` or `other`), after `token:` for a personal API token and `assistant:` for the
Assistant acting for a person. The token and its label are never kept. Each minute's counts are one `error_answers`
event, kept 14 days; past 200 kinds in a minute, new ones count together as `(other)`.
`GET /api/v2/operations/timing` still answers with the last 300 requests per route since the start.

`needs` reads people's requests to the routes that read Needs you (needs-you, the live stream, the company floor and
places). Each such request is a `needs_request` event, kept 14 days, whether it built the list or got a kept one
(`backend/needs_share.py`). The event holds when it arrived, whose it was, its route, all of its statements, its
milliseconds and, when it built the list, how long the build took. An app open is one person's requests that arrive
within 10 s of the first. The section gives the requests, builds, opens, requests over 200 and over 650 statements,
opens over the spec's bar (more than one request over 200 or any over 650), the most statements, and the needs-you
route's p50 and p95. It gives the same for each person, up to 50. These events have their own allowance of 600 a
minute; one past it is counted in the minute it arrived. When the recorder dropped any of them, dropped any sample at
all, or could not write a minute (`recorder_gap`) in the window, `complete` is false and `unverified_minutes` lists
those minutes. Losses are kept a whole minute at a time, so a window that starts mid-minute still counts its first
minute's. A server start in the window, a `recorder_gap` that lost more minutes than it names (`unlisted_losses`), and
the newest two minutes, which the recorder has not written yet, also make it incomplete: ask for a window that ended
two minutes ago. Who made a request is never stored: each person is a pseudonym, a keyed hash under a key the server
draws when it starts. It stays the same while the server runs, and an app open never spans a restart. A bot reads the
people as `person 1`, `person 2`, and so on, and reads recent events without who they were about. `section=all`
leaves `needs` out: ask for it by name.

### People's browser timings

The web app measures two numbers in the person's own browser (`web/src/data/vitals.ts`) and sends them to this
server, whatever the PostHog and Sentry settings, and to no other host: `lcp`, how long the first screen took to draw
(Largest Contentful Paint; once per page load, for the screen it landed on, and only when the page was visible from the
start), and `inp`, the slowest click or key press of each screen visit (Interaction to Next Paint, read from the
browser's event timings). A visit ends when the person moves to another screen or hides the page; a change of search
alone is the same visit. The click that changed the screen, which the browser reports after the next paint, counts for
the screen it was made on. Before any click or key press, a screen change is the app moving an old link on at load: the
load's LCP goes with the screen the person lands on. INP is the click's own time to the next paint: a screen that is
slow to draw after the click shows in its route's server p99, not in INP. The readings go to
`POST /api/v2/web-timings` (a `keepalive` request, so it outlives the page) when the page hides or leaves, and on a
screen change at most once a minute. Browsers without these APIs send nothing.

Only a person's session may send (bots and runners get 403). Each reading is a metric, a screen template (`/home`,
`/task/:task`, `/team/:sub`: the app's screen and a placeholder for its page, never a full address or an id; the
list is `WEB_SCREENS` in `backend/flight.py`) and a value from 0 to 60,000 ms; anything else refuses the whole request.
The server keeps only the value's histogram bucket per minute, metric and screen (`flight_web`): never who sent it,
the device, the address, the element or the browser. One person sends at most 120 readings a minute; the rest are
dropped and counted (`web.dropped`). Minutes become hours after two days and go after 14, as request rows do. The
`web` section of `GET /api/v2/system/metrics` gives, per metric and screen, `n`, `p50`, `p75`, `p95`, `p99` and
`max_ms`.

With the recorder enabled, `Server-Timing` includes `sql` and `wait` durations alongside `auth` and `app`.
Place GETs also include `prep`, `cards` and up to eight slowest `card-<template>` totals (repeated kinds summed; `card-page` for page pins, `card-hidden` for pins the caller can't read), capped at 300 added bytes.
Slow metrics retain `sql_ms`, `wait_ms` and `queries`; rows recorded before the upgrade have null values.
These are elapsed timings, so time waiting for CPU can also appear within SQL time. Compare the same
window's CPU and event-loop lag before attributing the remaining request time to a lock.

```sql
-- Where the last hour went, by route
SELECT route, sum(n) AS calls, round(sum(total_ms) / 1000) AS seconds, max(p95) AS worst_p95
FROM flight_requests WHERE created_at > strftime('%s','now') - 3600 GROUP BY route ORDER BY seconds DESC LIMIT 10;
-- CPU and loop lag around an incident
SELECT datetime(created_at,'unixepoch') AS minute, cpu, lag_max, wait_max, hold_max, locked FROM flight_process
WHERE created_at > strftime('%s','now') - 3 * 3600 ORDER BY created_at;
-- Stalls and what the event loop was doing
SELECT datetime(created_at,'unixepoch'), detail FROM flight_events WHERE kind='stall' ORDER BY id DESC LIMIT 5;
```

Runner polls and writer admission use the same lock accounting: `wait_ms` includes the FIFO queue for
writers in this server process and SQLite's wait behind another process. Only the next writer is woken;
a scheduler's next transaction joins behind queued requests. SQLite WAL and FULL durability stay unchanged.
A renew with at least two thirds of its lease remaining reads its actual deadline without writing; its reply
reports the remaining seconds, never a fictitious extension. It still checks current assignment and credentials.
Input polls and renewals near their deadline use short queued transactions. Heartbeat prepares live-run provenance in a read snapshot and reuses it only when
`data_version` is unchanged under the write lock; otherwise it recomputes current state.

### The flight file

The tables live in the database a stall is usually about, so everything is written first to an append-only file beside
the database: `<folder of TICO_DB>/flight/flight.ndjson` (Docker: `/data/flight/`; a local install: its environment's
folder), rotated at 10 MB with ten files kept, by its own thread from a bounded queue that never makes a request wait (a
full queue drops the record and counts it). The tables are written after, each write waiting at most two seconds for the
lock; a write the lock kept out waits and goes in with the next one (up to 120), and minutes that still go unwritten are
named in a `recorder_gap` event (`minutes`, `count`), so the tables never lose a minute without saying so. `TICO_FLIGHT_RECORDER=0` turns off both. Read it with the server running, stopped or stuck:

```bash
python -m backend.flight summary --since 30m          # Docker: docker compose exec server python -m backend.flight summary
scripts/tico-computer -e ENV server flight summary --since 2h   # a local install
```

The summary shows server starts, stalls with their class and stacks, the slowest routes (count, total, p95, max, SQL time,
lock wait, average and largest answer), slow requests, per-minute CPU, memory, loop lag, lock wait and hold, and drops,
and request percentiles across all routes (estimated from each route's per-minute p50, p95 and max);
`--json` prints the same as JSON. The support bundle carries the last 24 hours of it (routes, slow requests, the latest
stalls with stacks, hourly peaks), through the same allowlist and redactor as the rest of the bundle.

**Stall class.** The recorder samples `getrusage` (CPU, page faults, context switches, block operations), `/proc/self/io`
where there is one (Linux), resident memory and the write-lock wait four times a second, and a stall is classed from the
change between the loop's last wake and now (`stall`) and again over the whole stall once the loop wakes (`stall_end`).
The first rule that holds wins: `lock` when write-lock waits (finished, plus still waiting) cover half the window;
`memory` at 50 or more major page faults or 512 MB more resident memory; `cpu` when the process used 80% of a core, or
was switched out involuntarily over 200 times a second; `disk` at 50 MB read and written (or 2,000 block operations);
otherwise `unknown` (`backend/flight_file.py` `RULES`).

**Signals.** Send them to the pid in `flight/server.pid` (in Docker the first process is litestream, which passes on only
SIGINT and SIGTERM), or let the command do it: `python -m backend.flight stacks` sends SIGUSR1, and the server appends every
thread's stack to `flight/stacks.txt` (faulthandler: it works while the event loop is stuck); `python -m backend.flight
memory` sends SIGUSR2, which starts tracemalloc, and the next one writes the top 50 allocation sites to
`flight/memory-<time>.txt` (and a `memory` record) and stops it.

**Record format** (version 1; the Rust runner's recorder writes the same shape). One JSON object per line, each with
`v` (1), `ts` (Unix seconds, milliseconds as decimals) and `kind`:

| `kind` | Fields |
| --- | --- |
| `start` | `pid`, `version`, `commit`, `python`, `sqlite`, `platform` |
| `minute` | `ts` is the minute's start. `cpu` (% of one core), `rss` (bytes), `threads`, `fds`, `sockets`, `lag_p95`, `lag_max` (ms), `requests`, `queries`, `sql_ms`, `txns`, `wait_max`, `wait_ms` (write-lock wait, longest and total), `hold_max`, `hold_p95`, `locked` (`database is locked` errors), `dropped` (samples lost in memory), `file_dropped` (records lost to a full queue since the start), `db_failed` (table writes that could not get the lock since the start), `db_pending` (writes waiting for the next try) |
| `routes` | `ts` (the minute), `span` (60), `routes`: list of `route` (method and template), `caller`, `n`, `errors` (5xx), `bytes`, `bytes_max` (response bytes from Content-Length; 0 for streams), `total_ms`, `p50`, `p95`, `max_ms`, `sql_ms`, `wait_ms` |
| `slow` | A request over one second: `route`, `caller`, `actor`, `ms`, `bytes`, `status`, `sql_ms`, `wait_ms`, `queries` (its own SQL and lock wait, from the threads it ran on), and `top`: its five costliest statement shapes as `{sql, n, ms}`, literals folded as in `sql` |
| `stall` | `id`, `seconds` (since the loop last woke), `class`, `usage`, and `threads` (`busy`: `thread`, `loop`, `stack` innermost last; `idle`: a count) at most once a minute |
| `stall_end` | `id` (the `stall`'s), `seconds` (between the loop's two wakes), `class`, `usage` over the whole stall |
| `long_hold` | `route`, `site`, `hold_s`, `wait_s`, `open`: as the `long_hold` event above |
| `drops` | `n`: records the queue had no room for |
| `memory` | `state`: `started_at`, or `dumped` with `traced`, `peak` (bytes) and `top` (`where`, `bytes`, `count`) |

`usage` holds `window_ms`, `cpu_s`, `majflt`, `minflt`, `nivcsw`, `inblock`, `oublock`, `io_mb` (null without
`/proc`), `rss_mb` (growth) and `lock_ms`. Readers skip unknown kinds and fields, and a line cut short by a crash.

### The runner's flight file

The Rust runner keeps its own flight file, `flight.ndjson` in its state folder (`state-<runner id>/` next to the
registration file, `~/.config/tico/` on a Mac, the runner user's home in Docker, which needs `--config ~/runner.json`), rotated at 10 MB with four older
files (`.1` to `.4`), in the server's record format (version 1): one JSON object per line with `v` (1), `ts` (Unix
seconds, milliseconds as decimals) and `kind`, here always `runner.*`: `runner.start` (version, build,
pid), `runner.turn` (attempt, bot, runtime, outcome, `total_ms`, and `phases`: milliseconds since the turn was claimed
for `placed`, `harness_started`, `harness_spawned`, `first_output`, `first_text` (the reply's first words, not a thought),
`first_delta_posted`, then the hand-in's
`model_done`, `scrubbed` (the secret scrub of the changed files), `finished_at`, `saved` (the result in runner.sqlite),
`flushed` (the last events sent), `complete_posted` and `done`; a Claude turn adds `claude_spawned` (its process
started, before any cold sign-in hold), `claude_init` (its `system/init`) and `claude_result` (its last `result`), and
`transcript_bytes`, the size of the session it resumed; every turn has `warm`, whether it ran on a harness process an
earlier turn left running, and `model_calls`, its model requests, when its harness lists them), `runner.heartbeat` (round trips of a second or more, and every failure), `runner.git` (git commands of two
seconds or more and every timeout, the scrub's included: verb, checkout folder name, milliseconds, exit code; never arguments) and
`runner.process` once a minute (resident memory, CPU time, finished children's CPU, open turns, and `dropped`: records
lost because the writer fell behind). Turns never wait on the disk. `TICO_FLIGHT_RECORDER=0` turns it off.
`tico-runner flight summary --since 1h` (or `--dir <folder>` for a copied state folder) prints recent turns with their
phase timings, the slowest phases, slow heartbeats and slow git commands.

The same timings, up to `finished`, also go to the server with the turn's result (`timings`, feature `run_timings`;
with `first_text`, `model_calls`, summed over every harness the attempt ran, and `warm`),
and the server adds `send_to_claim_ms` (the message to the claim), `rule_check_ms` (the completion's org rule check)
and `received_ms` (the claim to the result's arrival, the runner's clock against the server's). Each run in
`GET /api/v2/bots/{bot}/turns` (`tico run list`) carries them, so a turn's split is readable without the computer.

In-process writers wait FIFO for at most 30 seconds before reporting the existing database-locked error; SQLite's own 30-second busy timeout still covers a writer in another process. A request that exhausts both waits can therefore fail after about 60 seconds, rather than 30. Fresh lease polls can answer without a write. Diagnostic heartbeats are coalesced with lease writes, at most one minute apart while polling continues; a stalled diagnostic forces the next renewal through the write path to clear it.
