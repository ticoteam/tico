# Runner wire contract

What a runner and its server send each other on the core turn path: heartbeat, claim, start-place, started, events,
renew, complete and the `GET runners/me/events` stream. Everything else a runner calls is not contracted yet.

- `contracts/runner/wire.json`: the endpoints, every answer, the error envelope and the stream frames (JSON Schema).
- `contracts/runner/requests.json`: the request bodies, generated from the server's models in `backend/models.py`.
- `contracts/runner/fixtures/`: real exchanges recorded by `backend/tests/test_runner_wire_contract.py`. The Python
  test and the Rust runner (`runner-rs/src/wire.rs`) both read them.
- `runner-contract.json`, an asset of every GitHub release: `wire.json` and `requests.json` as that release shipped
  them, with its `version`.

A runner reports `harness_allocated: true` on `start_place` and `started` only after a process actually launches for
that turn, including a live process acquired from a pool. Host and thread preparation alone do not count. The hub
retains an allocated turn's admission under memory pressure. The `harness_allocation_v1` heartbeat capability
opts into memory rechecks on unallocated grants; without it, the hub preserves existing grants under memory
pressure because the runner cannot report whether it already has a process. A refused capability is dropped by
`lanes::refused_field`.
The allocation signal remains true through fallback within the same turn. Start acknowledgement is tracked
separately: after `/started` succeeds, an unallocated fallback checks memory only locally and keeps its running
place, without calling `/start-place` or acknowledging the same start again.

## Supported skew

For a turn with **Paid by**, the server can send `attempt_credential_required` and `attempt_credential`
when the runner advertises `attempt_credentials_v1`. The runner requires a credential matching the
attempt's provider, revision and runtime and stops the turn if it cannot install that credential. A runner without
it is asked to update before it takes a paid turn. A Codex shell payer is scoped to that agent
and sent in `attempt_credential.shell`. Both server and runner omit its value from durable receipts. When the
credential disappears before use, the job returns to the queue without a failed start.
Heartbeats can carry 48 capabilities. If an older hub, which takes 40, refuses the count, the runner drops `burst_lease_v1` when sent, then `antigravity_acp_v1`
first, then `burst_preparation_v1`, then `model_exit_codex_v1`, then `model_exit_claude_v1`, then `antigravity_plan_v1`, then `model_exit_v1`, then
`attempt_credentials_v1` if needed. Only a runner with `antigravity_acp_v1` gets an Antigravity plan's Connect, install
or turns: 0.6.250 to 0.6.253 report `antigravity_plan_v1` but run agy headless.

A runner that advertises `compute_jobs_v1` gets `compute_jobs` on every heartbeat reply: each Pool command it should
be running, and whether to stop it ([Pools](computers.md#run-a-command-on-a-pool)). It reads a job with
`GET runners/compute/{id}` and reports the start, the log and the end with `POST` to the same path. HTTP 404 from
either means the job is no longer that computer's.

Each listed job carries `assigned_at`, which names one assignment, and `docker`, `disk_gb`, `restartable`, `repo` and
`ref`. The runner repeats `assigned_at` in its reports; one about another assignment gets 404 and changes nothing. It
keeps the end of a job on disk until the server took it, and sends the same one again after a restart. `failure_kind`
says why the runner itself ended a job: `disk_quota`, `host_disk_pressure` or `runner_restart`. A job with a `repo` gets
its token from `POST runners/compute/{id}/repo-token`.

Once config says `readiness_compute_jobs`, a heartbeat reports `readiness.compute` (what the computer proved about its
jobs, and whether it is about to restart) and `compute_running` (the assignments it holds). `compute_jobs_v2` says a job
without Docker stays in the computer's memory slice and cannot reach Docker. `docker: true` with `docker_bytes: null` is
a Tico cloud machine that takes Docker jobs while its image sets no memory limit for Docker.

Managed Burst workers receive `burst_lease` on heartbeat and claim replies. The runner anchors `run_seconds`
to the request's monotonic send time. It keeps the later deadline after renewal and retains it if a reply is lost. The hub reserves the
final 60 seconds of confirmed HQ lease time for publishing and settlement. The `draining` flag closes new
starts. When the hub's drain fence wins the race with `/started`, it answers `burst_draining` and the runner
reports a planned hand-back. The hub requires `burst_lease_v1` before it assigns a managed Burst worker a turn.

When the company enables plan exit routing, a routed Claude or Codex claim carries `delivery: "model_exit"`
and `exit_generation` in its payer metadata. Both computers report `model_exit_v1` and the turn
computer also reports `model_exit_claude_v1` for Claude, or `model_exit_codex_v1` for Codex. With routing enabled, the hub sends `model_exit: true` only
to a runner advertising `model_exit_v1` and supervising a selected plan. Claude setup tokens
qualify on any platform. Full Claude logins qualify where they can be refreshed from a file outside the
Mac keychain. A Codex exit also needs `model_exit_codex_v1` and Codex 0.170.0 or newer.
The runner holds its model link open while the flag is true.
It connects on the browser-exit WebSocket route with `X-Tico-Exit-Kind: model`.
The turn computer requests a tunnel with `kind: "model"`, its attempt ID and the bound exit generation,
and receives an attach ticket. The exit redeems its one-use ticket with its runner token at
`runners/me/browser-exit/tunnels/redeem` to receive the credential. The hub returns HTTP 409 with
`model_exit_offline` for a missing link or `model_exit_stale` for a stale binding.

A runner and a server work together, in either direction, when the runner is at or above the server's floor:
`MIN_RUNNER_RELEASE` (0.6.458) and at most `MAX_RUNNER_LAG` (15) patch releases behind the server's own release on its
minor line (below). The server pauses any runner below it, which can still read the update feed to update.
`scripts/check_wire_contract.py` checks the current contract, both ways, against the `runner-contract.json` of each
published release inside that window and fails on any break. The window hangs off the newest release of the line main
is on (`LINE` in `scripts/release_train.py`). Until that line's first release it is empty, and the check passes with
`window empty — bootstrap`. From then on, a release in the window whose contract cannot be fetched fails the check.
CI runs it; `scripts/check.sh` runs it with `--offline`, which only checks that `requests.json` is current.

When a field or enum value goes from the server, the contract lists it under `retired` in `wire.json`, with what in
the released runner shows it never sends or reads it. The check takes each release's contract without those entries,
and reports an entry that names nothing in the window any more: delete it when you next edit `wire.json`.

## Compatibility rules

Answers are read leniently: a runner ignores fields it does not know. Requests are read strictly: the server's models
forbid unknown fields (a 422 `validation` error naming the field).

Claim attempts may include `session_fence`, an integer for the bot's session key. It advances when a turn
starts on a different computer and makes saved primary and fallback threads from before that move ineligible
to resume. Older runners ignore the field. Newer runners use their existing resume rules when it is absent.

Claim attempts may include `task_context`: up to ten pages and ten meetings as ids, titles, versions and dates.
It contains no source content. An older server omits it; the runner then renders no context block. The bot pulls
content with its normal read commands and its own permissions, the same during task work as in any other turn.
Claim retries rebuild the reference list using current access ([Pages](pages.md#publishing)).

Claim attempts may include `pipeline_notes`: the task's pipeline Goal (`pipeline`) and its stage's (`stage`), each the
Goal's text, then any note still in force with why, since when and its evidence. The runner sends each text in the
turn's message the first time a session meets it, and again when its text changes or the session is new; a resumed
turn that already holds it leaves it out, and a compaction during that turn gives it back. An older server omits it
and an older runner ignores it.
Once the server's features say `run_notes`, the turn's result carries `notes`: for each list the claim offered (or
the session had and is now told no longer applies), `given`, `held` or `retracted`. The server keeps it on the run
(`attempt_notes.sent`), beside the lists the claim offered (`attempt_notes.offered`); a run's record reads them as
`notes_sent` and `notes_offered`.

Claim attempts may include `run_header`: at most 2,000 characters on where the turn's card stands now (stage, time in
it, version, whose turn, what is met and missing, what others changed since the bot's last run there, the stage's rules
and the org rules the bot follows) and, in a person's own Assistant turn, their Needs you count, its first five items
and the open tasks their Assistant filed for them. The Assistant's voice session in a private call in that person's own
chat gets the same snapshot; the runner puts it in the call's opening primer, before its last line. A Make page turn's card is the task it makes the page for. The server
reads it just after the claim's write, as whoever the turn acts for and as the task's own read shows it to them, and
leaves it out when it is not ready within 300 ms. The runner puts it at the tail of the turn's own part of the prompt,
after the room and the current message, never in the standing part, so a resumed session's cached prefix stays the same.

Every saved runner receipt for a Make-page attempt uses the person stored on that attempt, including after it
finishes. Replays require that person's current task access and the same computer assignment and generation;
they do not require a live execution lease.

- **New answer field**: add it as optional. A new required field breaks the old server for a new runner.
- **Removing or retyping an answer field**: not inside the window. Stop reading it first, and drop it once no
  runner in the window reads it, listing it under `retired` while a release in the window still names it.
- **Nullability**: making a field nullable is a retype. Readers that do not expect `null` break.
- **New enum value in an answer**: only for a string marked `x-open-enum`, whose readers handle values they do not know
  (an unknown event-stream kind makes the runner read everything again). Any other enum is closed.
- **New request field, value or endpoint**: the runner sends it only once the server says it takes it, either through
  a heartbeat answer flag (as with `start_places`) or by dropping it when a 422 names it (`runner-rs/src/lanes.rs`
  `refused_field`). List it under `gated` in `wire.json`. The check then allows it in the new-runner, old-server
  direction. A new `Event.kind` counts as a new value: the server refuses the whole batch.
- **New required request field**: not inside the window. Add it as optional with a default.
- **Errors**: every refusal is `{"error": {"code", "detail", "retryable"}}`. `code` is an open set. A runner acts on
  the codes it knows (`stale_lease`, `start_wait`, `already_started`, `event_gap`, ...) and treats others by HTTP
  status. It retries 429 and 5xx with the same idempotency key (`runner-rs/src/client.rs`).
- An object with `additionalProperties: true` is not contracted below that level, for example the attempt's `message`
  or `config`. Readers keep it as opaque JSON.

The Rust runner reads each answer into a struct with only the fields it acts on. A required contract field is a plain
field. A field the runner has always done without, such as a heartbeat feature flag or renew's 60-second default, stays
an `Option` with that fallback. An answer it cannot read at all is a `protocol` error.

`GET runners/desired` advertises `planned_drain` for updates that wait for running turns to finish.
A pre-start hand-back sends a status event with `planned_drain: true` alongside `yielded`.
Older servers accept the open payload and use their existing yield handling. If a server answers
422 naming `planned_drain`, the runner retries the event batch without that field.

A claim may carry `moved_history` for fresh threads after a computer move, including task-model fallback threads.
It holds a bounded page since the previous turn's inputs, with readable parent-room messages for a shared task session.
Older runners ignore the field. Newer runners can use the ordinary history page when the hub omits it.

## A runner older than the server takes

The oldest runner release the server gives work to (`floor` in `backend/runner_versions.py`) is the later of two:

- `MIN_RUNNER_RELEASE` (0.6.458), a fixed floor, its release candidates below it. Raise it in the release that breaks
  the contract.
- The standing window: at most `MAX_RUNNER_LAG` (15) patch releases behind the server's own release, on the server's
  minor line. While that line is younger than the window, it counts on into the line before it from the release named
  in `LAST_OF_LINE_BEFORE`: v0.7.0 takes v0.6.604 to v0.6.618, and v0.7.15 takes no v0.6 runner. A line with no entry
  there pauses every runner of an older line. The v0.6 releases published no `runner-contract.json`, so
  `scripts/check_wire_contract.py` does not compare with them: do not break the contract before v0.7.15. The window
  compares release numbers only, so a release candidate server takes a runner on its own candidate.

A runner below the floor is paused: its claims answer `{"attempt": null, "paused": "<why>"}`, it logs the reason, and
Computers shows it as incompatible. It is not refused outright, and `GET runners/desired` still gives it the release to
update to. A runner that does not report a release (a development checkout) is never paused, and a development
server, which has no release, applies `MIN_RUNNER_RELEASE` alone. A runner exactly `MAX_RUNNER_LAG` releases
behind still gets work, so a path kept only for older runners can go once the server is more than `MAX_RUNNER_LAG`
releases (16 or more) past the last release whose runner needs it.

## Changing the contract

1. Change the server models or handlers, then run `python3 scripts/check_wire_contract.py --write-requests`.
2. Edit `wire.json` for answer changes and bump its `version`: the minor version for an additive change, the major
   version for a break, which also needs `MIN_RUNNER_RELEASE` raised.
3. Re-record the fixtures:
   `TICO_WRITE_WIRE_FIXTURES=1 python3 -m pytest -q backend/tests/test_runner_wire_contract.py`.
4. Run `python3 scripts/check_wire_contract.py` and `cargo test --locked wire::` in `runner-rs`.

Nothing is kept by hand at a release: `release.yml` publishes `runner-contract.json` with it. To compare with releases
of your own making, put each one's file at `DIR/<version>/runner-contract.json` and pass `--baselines-dir DIR`.

Make-page requests are claimed only by runners advertising `make_page`. The optional `attempt.make_page.task`
names the target task; `task_context` remains references only. The runner uses a fresh session and disposable scratch,
skips automatic file publication, and discards scratch after the turn. Later chat inputs and queued work stay queued.
Older servers negotiate the flag away through the heartbeat 422 fallback.


A runner advertises `voice_sessions_v1` to take a call's resident model job. A harness can require an additional
runner capability in `voice_session_runner`. Codex requires `voice_session_resume_v1` for resident sessions and
keeps a warm thread across a computer restart. An interrupted question is settled without replay.
The claim's
`message.refs.live_meeting.voice_call` names that call. The same attempt's `inputs` reply has a `call_voice` field
with `closed` and, when a question is ready, its turn ID, text and notes. The runner sends that turn's ID as
`voice_turn` on its delta and final message events. The lease and the attachment must still belong to that attempt
when the server accepts output. The optional `voice=busy` query parameter checks the current utterance without
claiming another. `voice=restart` returns a fresh primer and notes stamp with a bounded transcript recap.
The Assistant's resident job in a call in a person's own Assistant chat, while nobody else reads the chat or is in
the call, is claimed with `personal: true` (backend/rooms.py call_person, pinned to that person for the lease's life):
it runs as the person's own chat with the Assistant does, in a throwaway checkout with no Git credential.
After a call closes, the runner can acknowledge discarded output and settle the stopped lease with usage counts.
Older hubs negotiate the capability away through the heartbeat 422 fallback.

With `relay_hints_v1`, the server tells the computer on its stream when its meeting importers change (`importers`, to the
computer an importer left and the one it moved to) and when Agent Tools connects or disconnects (`config`, to every
computer, as for a change of the providers). While the server takes the capability and the stream is up and heard
within 55 seconds, the runner reads `GET config` (harness relay) and `GET runners/importers` (side jobs) on those hints
and every 5 minutes; otherwise every minute, as before. A server that refuses the capability sends no `importers` hint.

With `renew_hints_v1`, the server sends `renew` with the bot's id when a Stop is recorded on one of its turns, or when it
or its work is quarantined, to each computer running a turn of that bot. The runner then renews those turns' leases at
once and acts on the answers as on any renewal: the hint is never the order to stop. The renewal every 10 seconds covers
a lost hint, a stream that is down and a server that refuses the capability.

With `voice_inputs_v1`, the runner stream's `voice_inputs` hint carries only `attempt_id` and `call_id`, and goes only to the computer still holding that attempt. It is sent for a new turn and when the active turn is skipped (its deadline passed). The runner fetches inputs on hints and reconnects, with a 3-second backup poll; while the server refuses the capability, or the stream is down or quiet past 25 seconds, it keeps the 400 ms poll.

With `antigravity_usage_v1`, the runner can read an Antigravity plan's weekly and 5-hour usage windows via `agy usage --json` in response to `GET /api/v2/runner-subscription-refreshes` (both on-demand Refresh and periodic 3-hour / 30-minute blocked / post-reset reads). Older hubs drop the capability on a 422 heartbeat refusal and keep turn-based usage readings.
