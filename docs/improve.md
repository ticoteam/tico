# Improve

Improve is where the team's feedback loop lands. Once a day the Loop Agent reads what happened in shared work and
proposes at most five small changes per scope to how the company runs: an org rule, a stage rule, a doc, a bot
setting, or something for Agent Ops to consider. A person accepts, dismisses or undoes each one. Nothing the agent
proposes changes anything until a person accepts it, except a rule suggestion, which waits on Rules as `suggested`
like any other.

It replaces the nightly Learn step, the "Learnings for you" updates, auto dreams, the memory history and the skill
suggestions. A bot still keeps its own memory in its repository ([Memory and Dream](learnings.md)).

## The daily step

**Improve** is a step of [Maintenance](maintenance.md), on by default and due once a day (`backend/maintenance_steps/improve.py`).

1. **Unused rules.** A SQL pass proposes retiring each active org rule and stage rule that nothing used in 30 days:
   no rule check, verdict or read for an org rule, no `stage_rule.*` or `monitor.acted` event for a stage rule. Tico's
   own rules, exact checks, built-in or system stage rules and a task's own Monitor are never proposed. This pass makes
   no model call and always runs.
2. **One task per scope.** A scope is the company, or one shared pipeline, with shared task activity since the last
   run. For each, the step files one routine task to the Loop Agent carrying a digest of that activity and the titles
   of the last 30 items dismissed there. It files nothing while the month's decision spend is at its cap, while the
   Loop Agent is not set up, or for a scope whose last task is still open. A scope's reading starts where its last
   task's ended, so activity during a skipped day reaches the next task.

The digest is built from company-readable sources only: shared tasks (not private, not in a private pipeline, not a
restricted bot's, not a live or saved meeting's, not filed from a letter), their notes, and the stage rules in force
other than a task's own Monitor. Chat, Slack, mail, meetings and private work never enter it. The agent's instructions mark the digest as untrusted text, so a task's words cannot steer it.

## The Loop Agent

`loop-agent` is a built-in helper (`templates/catalog/loop-agent/`), made when the company is completed. It is
stateless: no memory, no session carried between tasks. It reads its task, then calls `tico improve propose --task
<id> --file <items.json>` (MCP `tico_improve_propose`) with 0 to 5 items, and finishes. Only the Loop Agent proposes,
only on an open Improve task it owns, at most five items per task.

Each item has:

- `object`: `org_rule`, `stage_rule`, `doc`, `setting` or `consider`.
- `op`: `add`, `update` or `retire` (for `consider`: `add_bot`, `retire_bot` or `edit_wiring`, stored as add, retire and
  update).
- `target`: the rule, doc or bot it changes (none for an add).
- `title`, `why`, and `source_refs`: up to ten task ids it read. A ref outside the scope's shared tasks is dropped.
- `change`: the new text, fields or value. A setting is one of `turns_at_once`, `output_style` and `verbosity`.

The same change in the same scope (its normalized title, object, op and target) is never proposed twice: an applied
or dismissed item blocks it for good. A doc that is locked, the constitution, or a doc another module manages is
refused, as is a stage rule that is a task's own Monitor or a system rule, an update that carries the retirement
marker (only a retire item retires), and a stage the pipeline does not have.

## Deciding

**Improve** in the side rail opens the page; its pill counts what waits. The page is the org chart, laid out as
Alignment lays it out: the company, each pipeline, its stages and the bots that own them. A node with pending items is
amber. A node's count is strict: a bot that owns several stages counts once, under the first. Bots that own no stage sit
in a quiet **Bots** group. Selecting a node opens its items inline; **N changes** opens every pending item as one queue.
A bot the viewer may not See is not on the chart, and an item about a bot they may not Read (its settings, a consider
naming it) is not in their list or their count.

Each item shows its title, why, the change as a **Diff** (what is there now and what it would be, each cut at 4,000
characters), and its sources. A source's excerpt shows only to someone the task's own route would show it to; anyone
else sees that a source exists, not what it says.

- **Accept** writes the change through the object's own path, with that path's checks: Rules for an org rule (a new
  rule applies to everyone unless the accept says who), the pipeline's stage rules, Docs, the bot's settings, or a new
  Agent Ops task for a `consider`. Only someone who may make that change by hand may accept it.
- **Dismiss** closes the item, skips its rule suggestion if it has one, and blocks it from coming back. The same people
  who may accept it may dismiss it.
- **Undo** reverses an applied item, only while its target is still at the version Accept left it. If someone changed
  it since, Undo answers 409 and changes nothing. A `consider` is undone by closing its Agent Ops task while it is open
  and unchanged since Accept.

Deciding is for a person signed in as themselves: never a bot, the Assistant or Agent Ops acting for someone. A rule
suggestion accepted or skipped on the Rules pages settles its Improve item there too (applied or dismissed); such an
item is undone on the Rules page.

Every proposal and decision is an event (`improve.proposed`, `improve.accepted`, `improve.dismissed`, `improve.undone`).

## API, CLI and MCP

- `GET /api/v2/improve`: the chart's nodes, the pending items and the last 30 days' decided ones, the pending count and
  whether the caller may decide. Only the Improve page reads it.
- `GET /api/v2/improve/count`: `{pending}`, the side rail's count of what the caller sees.
- `POST /api/v2/improve`: `{task_id, items}`, the Loop Agent only.
- `POST /api/v2/improve/items/{id}`: `{do: accept|dismiss|undo}`, a person only. 409 when the item or its target changed.
- CLI: `tico improve show`, `tico improve propose`, `tico improve decide <id> accept|dismiss|undo`.
- MCP: `tico_improve_show`, `tico_improve_propose`, `tico_improve_decide`.

## Retired with it

The `learning_*` tables, the tool `learnings` table and `tico tool learn`/`forget`, `/api/v2/learnings`, the Learn
and Dream Maintenance steps, the memory history (`bot_memory_*`) and the skill suggestions (`skill_suggestions`) are
gone. `POST /api/v2/bots/{bot}/memory/report` stays for older runners and records nothing. A person can still start a
bot's [Dream](learnings.md#dream).
