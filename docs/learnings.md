# Memory and Dream

A bot keeps what it learns in its repository: `memory/` (including `memory/learnings.md` and `memory/decisions.md`)
and `knowledge/`. Every change there is a git commit, so the repository's history is the record of what it learned and
when. What the team learns about how it works, its rules, stage rules, docs and settings, is proposed by the Loop Agent
and decided by a person in [Improve](improve.md).

## One memory, in the repository

What a bot remembers between turns is its repository's `memory/`, which you read here and can edit. A bot may
read `memory/learnings.md` and `memory/decisions.md` when its work needs them; it saves a working rule it is given at
the top of `memory/learnings.md` and other learnings at the top of the log. Nothing steers a bot from outside its repository: Claude Code's
auto memory is kept in the repository's `memory/claude/` (`autoMemoryDirectory`, set by the runner; a stateless bot or
a turn in a disposable checkout keeps none, `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`). The runner turns off Codex's memories
(`features.memories = false` on every thread) and the Gemini CLI's `save_memory` tool; a GEMINI.md the CLI saved
before is set aside before each turn, so no turn loads it.

Before 0.6.0-rc.1 a bot's AI tool kept its memory on the computer: Claude's auto memory under the bot's home (`.claude/projects/<checkout>/memory/`) and the Gemini CLI's saved memory (`.gemini/GEMINI.md`). The 0.6.0-rc.1 runner copied those into `memory/learnings.md` until each bot had it in its pushed history. The runner no longer copies them; the files stay where they are, unread (Gemini's are set aside as `GEMINI.unread.md`; `runner-rs/src/bot_files.rs`).

Several checkouts and turns of one bot write the same repository, so its commits often land behind what another
pushed. The runner rebases them onto the remote and pushes again; where both sides added lines to the same spot of
a `memory/` note, it keeps both sides' lines (git's union merge,
`safegit::MERGE_ATTRIBUTES`) instead of stopping. Only a conflict it cannot settle that way, in AGENTS.md say, leaves
the commits unpushed, and the health check files it once for Agent Ops (`push_stuck`, docs/health-monitor.md).

A stateless bot keeps no memory at all: the Rules Owner and the Loop Agent, by their template (`hubdb.STATELESS_BY_TEMPLATE`), or any bot whose config
says `stateless: true`. Nothing is copied into its checkout, its prompt says not to read or write `memory/` or `knowledge/`,
and its memory folders are not committed for it. Each task is judged from
its own text (see [sessions](sessions.md)).

## Memory reports from older computers

Runners up to v0.6.584 report memory commits after each run and every five minutes
(`POST /api/v2/bots/{bot}/memory/report`); newer ones send nothing. The server keeps no memory history: the route
answers `{"recorded": 0}` to the computer the bot is assigned to, so an older runner never logs a failed report, and
403 to anyone else. It can go once every runner the server gives work to is newer
([Runner wire contract](runner-wire-contract.md#a-runner-older-than-the-server-takes)).

## API

- `GET /api/v2/bots/{bot}/dream`, `POST /api/v2/bots/{bot}/dream`: see Dream below.
- `POST /api/v2/bots/{bot}/memory/report`: kept for older runners; it records nothing.

## Dream

**Dream**, in the More menu on the bot's page, asks the bot to tidy its own instructions and memory, as Claude Code's
`/dream` does: orient, gather what happened in its chats and tasks since its last dream (two weeks back the first
time), consolidate, then prune and index, keeping the working rules short. It may change any of those files, AGENTS.md
included, without asking. Midway it may ask the person who started it up to three questions in one message, about the
business only (what to do, for whom, by which rule or priority), never for permission or about the dream itself, and
waits for the answer. A stateless bot keeps no memory and has nothing
to dream about (409).

A dream is an ordinary task (`backend/dream.py`): the bot owns it, the person who clicked asked for it, it carries the
label `dream`, and its instructions reach the bot through its run (like a routine's), never as a chat message. Starting one takes the rights to give the bot a task and goes through
the same checks as any task create; while one is open, starting again returns it (or 409 `busy`, without its
questions, to someone who may not read the bot). Starting one also records a `dream.start` event on the task; that
event, not the label, is what makes a task a dream, since anyone can label a task `dream`. It runs as a task turn with the
bot's own model, and its session resumes after the question. The question is one comment on the task that @mentions the person; ask
ingest never judges it, since the person started the dream to be asked. They answer it on the bot's page, where it shows until they reply, or with a Reply on the task; the reply wakes the bot. While it works, the bot keeps
the task note at one short line on what it is doing now, and the bot's page shows that line and how long the dream has run
under "Dreaming…". The bot ends with
one commit of everything it changed, `Dream: ...`, and marks the task done with a short summary. The page then shows that summary, and **Wake up**
puts it away. **Stop** closes the task.

`GET` answers `{dream: {task, status, state, questions, summary, doing, closed_at, started_at, auto, reason}}` for the bot's open dream
(on a shared bot, the caller's own branch, where POST files it), or else the newest one finished in the last day, or `{dream: null}`. `state` is `starting`, `dreaming`, `asking`
(an open question to the requester: `questions` is `{message_id, text, mine}`), `done` or `stopped`.

Auto dreams are retired. A dream an older release started on its own is still read as one (its `dream.auto`
event under the system actor, shown by `auto` and `reason`), and the never-stuck pass closes one left open with no turn
for three days (`dream.close_stale_auto`).

## Suggest

Suggest is a free Maintenance step: no billing or model calls. The owner opts in with **Share stats for suggestions**
under Settings > General > Privacy. It starts off and cannot be enabled on a plain open-source install; a hosted
install or Agent Tools connection is required, and fetching also needs the install's Agent Tools key. Demo and rehearsal
installs send nothing. This consent is separate from the anonymous usage count.

At most once every 24 hours, Suggest posts `snapshot_version: 1`, active bot counts (total and by Agent Ops, the retired Strategy Owner,
Engineering Lead and Finance template), the open task count and enabled custom automation count to Agent Tools'
`/v1/suggestions`. Spend is never sent: when a company monthly usage pool cap is set, its spend and cap are read only by the
local condition check at delivery.
The `/v1/gateway` suffix of the saved Agent Tools address is removed to reach this service route. Unknown facts are omitted.
Names, messages, task text and credentials are never in the JSON; the install key authenticates
the request. A timeout or invalid response fails the step without storing suggestions.

Suggestions wait in a hidden install-owned table. Update resolves each role to an active bot by its template and checks
the condition against fresh counts immediately before sending. A missing operand makes a comparison false, including
`ne`; a stale suggestion becomes `condition_false`. A missing role stays pending. Finance uses the existing Finance bot
template priority. `person_money_cap` uses spend alerts' company-owner lookup and notice path; it waits if that
person cannot be resolved or fresh local monthly spend is unknown or does not exceed the company pool's monthly cap.
A zero-work bot gets a delivery-only turn, and redos consume nothing. Retries re-check conditions and role ownership.

Each bot delivery carries at most ten suggestions and binds to the `update_queue` request id and original delivery
message id. A bot posts acted-on ids as `suggestions_seen`, with
`delivery_batch_id`; another bot or batch cannot acknowledge them. A completed turn without acted-on ids counts as
`delivered` only for the original delivery message; a redo's turn cannot settle it. An unsettled receipt past its
cooldown becomes `expired`. Fingerprints cannot repeat during cooldown;
unreported outcomes are retained before renewing a fingerprint while reporting is on.

**Report suggestion outcomes** starts on. Both privacy switches must remain on for either Agent Tools call. The step reports
at most 100 receipts to `/v1/suggestions/outcomes`, containing only `suggestion_id` and `outcome` (`delivered`, `acted`, `dismissed`,
`expired` or `condition_false`). Failed reporting keeps receipts unacknowledged for a later run. Both Agent Tools calls run
outside write transactions. Privacy settings are owner-only at `GET/PUT /api/v2/system/suggestions` and discoverable
through the existing `tico settings` and MCP settings catalogue.
