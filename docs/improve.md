# Improve

Improve is where the team's feedback loop lands. Each day the Loop Agent reads what happened in shared work and
proposes small changes into a hidden **pool**: a one-off task, an org rule, a stage rule, a doc, a bot setting, or
something for Agent Ops to consider. Once a week it turns the pool into at most three short **briefs**, each asked of
one person as an OK in Needs you. Nothing in the pool changes anything until a person approves the brief that carries
it.

It replaces the nightly Learn step, the "Learnings for you" updates, auto dreams, the memory history and the skill
suggestions. A bot still keeps its own memory in its repository ([Memory and Dream](learnings.md)).

## The daily step

**Improve** is a step of [Maintenance](maintenance.md), on by default and due once a day (`backend/maintenance_steps/improve.py`).

1. **Unused rules.** A SQL pass adds to the pool a retire item for each active org rule and stage rule that nothing
   used in 30 days: no rule check, verdict or read for an org rule, no `stage_rule.*` or `monitor.acted` event for a
   stage rule. Tico's own rules, exact checks, built-in or system stage rules and a task's own Monitor are never
   proposed. It makes no model call and always runs, as does brief expiry (below).
2. **One task per scope.** A scope is the company, or one shared pipeline, with shared task activity since the last
   run. For each, the step files one routine task to the Loop Agent carrying a digest of that activity, the titles of
   the last 30 items dismissed there, and the titles already waiting in the pool from every scope. A scope's reading
   starts where its last task's ended, so activity during a skipped day reaches the next task.
3. **The editor task.** At most once a week (a run up to one minute early counts), when some pool item is in no waiting
   brief, fewer than three briefs wait, the last editor task is closed and the Loop Agent [may reach the
   approver](#when-the-approver-is-out-of-reach), the step files one private task, "Improve: this week's briefs", listing every such item (its change in
   words and whether the tasks it cites are still open), the briefs waiting on a person, and those declined or expired
   lately with why.

Steps 2 and 3 file nothing while the month's decision spend is at its cap or while the Loop Agent is not set up.

The digest is built from company-readable sources only: shared tasks (not private, not in a private pipeline, not a
restricted bot's, not a live or saved meeting's, not filed from a letter), their notes, and the stage rules in force
other than a task's own Monitor. Chat, Slack, mail, meetings and private work never enter it. The agent's instructions mark the digest as untrusted text, so a task's words cannot steer it.

## The Loop Agent

`loop-agent` is a built-in helper (`templates/catalog/loop-agent/`), made when the company is completed. It is
stateless: no memory, no session carried between tasks. On a scope's task it calls `tico improve propose --task <id>
--file <items.json>` (MCP `tico_improve_propose`) with 0 to 5 items, and finishes. Only the Loop Agent proposes, only on
an open Improve task it owns, at most five items per task.

Each item has:

- `object`: `task`, `org_rule`, `stage_rule`, `doc`, `setting` or `consider`. A `task` is `add` only: `change` has
  `title` and `body`, and may name a shared `pipeline` and an `owner` (Agent Ops when none). One-off cleanups are
  tasks; rules are for behaviour that should repeat.
- `op`: `add`, `update` or `retire` (for `consider`: `add_bot`, `retire_bot` or `edit_wiring`, stored as add, retire and
  update).
- `target`: the rule, doc or bot it changes (none for an add).
- `title`, `why`, and `source_refs`: up to ten task ids it read. A ref outside the scope's shared tasks is dropped.
- `change`: the new text, fields or value. A setting is one of `turns_at_once`, `output_style` and `verbosity`.

The same change in the same scope (its normalized title, object, op and target) is never proposed twice: an applied
or dismissed item blocks it for good, except one whose target changed before its brief was approved or that no brief
took in 30 days. A doc that is locked, the constitution, or a doc another module manages is
refused, as is a stage rule that is a task's own Monitor or a system rule, an update that carries the retirement
marker (only a retire item retires), and a stage the pipeline does not have. A rule is checked as the Loop Agent's
suggestion would be, but nothing is written to Rules until a brief carrying it is approved.

## Briefs

On the editor task the Loop Agent calls `tico improve brief --task <id> --file <briefs.json>` (MCP `tico_improve_brief`)
with `{briefs: [{title, problem, proposal, item_ids}], drop: [{id, reason}]}`. Each item it names must wait in the pool
and be in no waiting brief, once; at most three briefs wait at once; one refusal writes nothing. A dropped item is
dismissed with its reason.

Each brief is a bound OK (`improve:<brief id>`, `backend/task_asks.py`) on a task of its own in General, owned by the
Loop Agent: the problem, the proposal, how many shared tasks its items were seen in, and each change in words. It is asked
of the person set on Improve (`POST /api/v2/improve/settings`, an owner or an admin), else the top of the org.

The ask keeps to the Loop Agent's [Reach](reach.md), as any bot's does ([below](#when-the-approver-is-out-of-reach)).

- **Approve** is that person's own OK, never the Assistant's, Agent Ops' or any bot's. Each item is accepted as them,
  through the object's own path and its checks (Rules, stage rules, Docs, the bot's settings, a new task, an Agent Ops
  task), and the OK binds what each item writes, not only its summary. An item that cannot be made is named on the
  task as not made and dismissed with why (one whose target changed meanwhile may be proposed again); the rest are
  made. The task is done.
- **Send back** returns the task to the Loop Agent, which revises the brief from it (`tico improve brief --task
  <brief's task>` with one brief: a new ask replaces the old) or declines it (`tico improve decline --task <id>
  --reason`): the brief ends and its items are dismissed for good.
- **Snooze** is the OK's own.
- **Expiry**: a brief unanswered for 14 days is withdrawn, its task closed, and its items dismissed. A pool item no
  brief took in 30 days (counted from the first editor task at the earliest) is dismissed too, and may be proposed again.

How a brief ended in words (a send back's note, kept when it is declined) shows only to the person it was asked of and
to owners and admins.

An item is accepted only by approving its brief. Undo is per item on Alignment › Changes (`/improve`); Dismiss is the API or `tico improve
decide <id> dismiss` (both `POST /api/v2/improve/items/{id}`); Undo works only while the target is still at the version Accept left it, otherwise 409. A `task` or `consider` is undone by closing its task while it is
open and unchanged. Deciding there is for a person signed in as themselves.

A rule suggestion written on Rules by an older Loop Agent, before the pool, still settles its item when it is accepted
or skipped on the Rules pages.

Every step is an event (`improve.proposed`, `improve.briefed`, `improve.brief_approved`, `improve.brief_declined`,
`improve.brief_expired`, `improve.accepted`, `improve.dismissed`, `improve.undone`).

## When the approver is out of reach

A bot reaches a person only when they are its manager, on its team or on a line from it (Rules › Internal). A Loop Agent
that reports to another bot therefore cannot ask the top of the org, or whoever is set on Improve, until a line from
the Loop Agent to that person allows it. Improve never widens Reach and never asks someone else instead; a line that
blocks the pair (`0 a day`) holds.

While the approver is out of reach:

- `tico improve brief` is refused with the reason (`reach_closed`, `reach_line` or `reach_cap`) and writes no ask, no
  brief and no dropped item. Tico remembers only that this editor task was refused. The Loop Agent snoozes the task.
- The daily step files no new editor task. Its line in Maintenance's Runs says why, and says when an editor task that
  is still open holds the week. It never carries the task's id or title, a pool item or a brief.

To recover, someone who may change the Loop Agent's Reach adds a line from it to the approver. The next daily step, or
`tico maintenance run --step improve`, wakes the Loop Agent on the editor task already open, with the pool as it is now,
even when Reach was corrected before any daily step saw the refusal; do not close that task or file another. An open
editor task that has held a whole week for any other reason is woken the same way, unless a run or a wake of its own is
under way. That counts as the week's pass.

## API, CLI and MCP

- `GET /api/v2/improve`: the chart, the pending items and the last 30 days' decided ones, the briefs waiting or decided
  lately, and who briefs are asked of.
- `POST /api/v2/improve`: `{task_id, items}`, the Loop Agent only.
- `POST /api/v2/improve/briefs`: `{task_id, briefs, drop}`; `POST /api/v2/improve/briefs/decline`: `{task_id, reason}`.
  The Loop Agent only.
- `POST /api/v2/improve/items/{id}`: `{do: dismiss|undo}`, a person only; `accept` answers 409.
- `POST /api/v2/improve/settings`: `{ask_to}`, an owner or an admin; null for the top of the org.
- CLI: `tico improve show|propose|brief|decline|decide|ask-to` (`decide <id> dismiss|undo`). MCP: `tico_improve_show`, `_propose`, `_brief`,
  `_decline`, `_decide`, `_ask_to`.

## Retired with it

The `learning_*` tables, the tool `learnings` table and `tico tool learn`/`forget`, `/api/v2/learnings`, the Learn
and Dream Maintenance steps, the memory history (`bot_memory_*`) and the skill suggestions (`skill_suggestions`) are
gone. `POST /api/v2/bots/{bot}/memory/report` stays only for runners up to v0.6.584 and records nothing.
A person can still start a bot's [Dream](learnings.md#dream).
