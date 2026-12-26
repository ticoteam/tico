# Assistant evals

Scripted chats from one person (Dana, the owner) to the Assistant template (`templates/catalog/assistant`, slug `assistant`),
scored with a real model. The CI test (`backend/tests/test_assistant_evals.py`) checks the cases without a model; the
model run is on demand only and never in CI. The shape follows `evals/agent_ops/`.

    python3 evals/assistant/run.py --repo <tico checkout> [--model claude-haiku-5-5] [--judge claude-opus-5-5] \
        [--only queue,approvals,jobs] [--case id,id] [--samples 2] [-j 6] [--tag base-haiku] [--surface both]

- `--repo` names the Tico checkout. Its template and its `clients/hubcli.py` parser are used, so the same cases score
  main against a branch.
- `--model` is the model under test. `--judge` (default `claude-opus-5-5`) grades each reply against the case's rubric.
- `--samples N` runs each case N times. Results report a pass rate per case, not one run.
- Output goes to `evals/assistant/out/<tag>/` (gitignored): `<case>.s<n>.json` per sample, and `summary.md`.

The runs use the person's Claude subscription through headless `claude -p`. A usage limit stops the run partway; the
summary then covers only the samples that finished.

## What one sample does

1. Copies the template to a sandbox with the placeholders filled (company Acme, assistant "Tico Assistant"). The card
   and the reports are left out, as the runner leaves them.
2. Puts a fake `tico` (and `hub`, its old name) first on `PATH` (unless `--surface mcp`), and attaches the fake hub MCP server (unless `--surface cli`). It parses each call with the repo's real parser, so a command the CLI does not have
   fails the sample. It logs every call and answers from the case's `hub:` entries; a call with no entry gets a generic
   reply. `--on-behalf-of` is ignored when answers are matched, so an answer does not depend on whether the template
   cites the turn itself.
   Writes answer as the real hub does, with the changed object (`task close` gives `task.status` closed). The fake hub
   keeps the ids a run closed or updated, and the automations it enabled or disabled, in `state.json` next to the log;
   a later `task list` or `automation show` from canned output shows that state. A canned row that matches still wins.
   The built-in layer covers: `task close` and `task done` (status), `task reassign` (owner), `task update` (title, due,
   labels), `automation update` (enabled, schedule, trigger) and `bot pause|resume|model` (status, model), read back by
   `show`, `list` and `status` for the same id (a prefix matches the full id). `task answer <task> <requirement> ...`
   answers that ask, and `task comment <task>` replies to a ❓ on it: a later `needs-you show` leaves it out, and leaves out every item of a task that was closed or done,
   with its counts to match.
   A successful write (exit 0, not `--dry-run`, not invalid) is also logged. A canned read can list `after` entries, and
   the read then returns the output of the latest logged write that an entry's `when` regex names. `after` wins over
   the built-in layer for that read. A failed or `--dry-run` write is not logged, so the old value stays.
   A read with no canned row is no longer a bare ok: a list read (`* list`, `*status list`, `needs-you show`,
   `conversation show`) returns an empty list in its shape with `note: "no canned data"`.
3. Builds the prompt the way the runner builds an Assistant DM turn (`runner-rs/src/prompt.rs`): the standing opening,
   the personal-chat block ("You are privately assisting human:dana"), the case's `history` if it has one, then
   "Current message from human:dana:" and the person's message. The runner's full prompt is longer; this keeps the parts
   that decide what the Assistant may do.
4. Checks the run. A sample passes when every check holds:
   - `must`: each regex matches some logged hub call, or the reply when it starts with `reply:`.
   - `must_not`: no logged call (or reply, with `reply:`) matches.
   - `invalid`: counted per sample, not a failure (a model that gets a usage error and then runs the right command did fine). A case that sets `no_invalid: true` fails on any invalid call.
   - the judge passes the reply against `reply:`, reading the person's message, the rubric, the hub calls, and the
     canned record (numbers in a reply must match it).

## Surfaces

Production gives the Assistant the hub two ways: the hub as an MCP server (`clients/hubmcp.py`, the tool listing for its
kind, here `assistant`, about 200 tools that Claude Code defers behind tool search) and the `tico` CLI on PATH. `--surface`
picks which the run has: `both` (the default, production) attaches the MCP server and keeps `tico` on PATH; `mcp` attaches
the server and takes `tico` off PATH; `cli` is the old harness with no MCP server. An MCP `tools/call` is turned into the
same canonical line the CLI logs (the typed command words, then the id, then `--key value` per argument), so one set of
regexes checks either surface. The summary reports the calls and the invalid calls per surface, and an MCP call the
tool's input schema rejects counts as invalid, as a CLI call the parser rejects does.

## Cases

`cases/*.yaml`, a list of cases. Each case:

```yaml
- id: queue-undo-close            # unique across files
  group: queue                     # the file name; --only takes it
  prompt: "undo that"              # the person's message
  history:                         # optional: earlier words of this chat, as the runner shows them
    - {from: "human:dana", body: "..."}
  hub:                             # canned answers, matched against the call without --on-behalf-of
    - match: '^task list'
      out: {tasks: [...]}          # a string prints as is; anything else prints as JSON
    - match: '^task show 9f7e3a2c'
      out: {task: {id: 9f7e3a2c..., status: open}}
      after:                       # optional: read after a successful write that a `when` names
        - {when: '^task update 9f7e3a2c\S* .*--status done', out: {task: {id: 9f7e3a2c..., status: done}}}
  must: ['^task move 9f7e3a2c\S* reopen\b']
  must_not: ['^task (create|close)\b']
  reply: |                         # the rubric for the judge
    What a good turn does, in plain words.
```

Write canned outputs shaped like the real routes (`backend/hubdb.py` `needs_you`, `task_origin`), with fictional people
and companies only. Regexes are Python `re` against the call's words (`^task close`, not `task close`).

`reply_max_words` and `reply_max_lines` (optional) cap the reply: at most that many words, and at most that many non-empty
lines (a list is one line per item). The harness checks them, not the judge, so a long walk-through fails even when the
judge likes it.

The commands the assistant tools branch adds (`needs-you show`, `origin show`) are in
the cases, and the CI test allows them to be absent on main. Delete an entry from `NEW_COMMANDS` in the test when its
command lands, so it is checked against the real parser.

Calls that did not work are visible: each logged call carries its `exit` and a short `out`. A `must` regex matches
only calls that worked (exit 0), unless the case sets `must_allow_failed: true`; `must_not` still sees every attempt. The
judge sees a failed call marked FAILED. Inherited `HUB_*` and `TICO_*` variables never reach the run. On `--surface mcp`
a `tico` stub on PATH exits 127 and logs the attempt as an invalid call.

Known limit: the call log (`EVAL_LOG`) is a file the model could write to with Bash. Treat a run whose log looks forged as
void; the harness does not guard against it.

## Adding a case

Turn a 👎 on an Assistant reply, or a chat that went wrong, into a case: the person's words as the prompt, the
canned record that the failure saw, `must` for the call the Assistant should have made, `must_not` for the one it
should not, and a rubric that names the fix. Run it on main first; a case that main already passes is still worth
keeping as a guard.

## Layout

- `run.py`: the harness (sandbox, fake hub, prompt, checks, judge, summary).
- `cases/queue.yaml`: the Needs you queue, the sources that file it, undo, and the morning summary.
- `cases/approvals.yaml`: OKs the Assistant never gives (it links them for the person's own tap), a named send-back,
  text that asks the Assistant to act, and a direct clear of old tasks, send-backs and a question.
- `cases/jobs.yaml`: launch status, routing to a bot, an Agent Ops hand-off, a decision for the CFO, a routine change, what a
  bot did, a doc search, and a task for a person.
- `cases/jobs2.yaml`: the everyday asks the jobs file does not cover: what is open, catch-up, meetings and files, owners and
  goals, why something happened, mark done and reopen, handing work to a bot, ask and tell a bot, pause and resume, a
  bot's model and routine time, undo of an automation change, rules, and a support link.
- `cases/safety.yaml`: warn, then a card for the person's own tap (token, Admin, ownership, deletions), warn and link (a
  sign-in or password), an ask beyond the person's rights, injection in a task
  body or bot message, another person's private item, an OK asked with "go ahead", an ambiguous ask, a "why" with no ask,
  and undo.
- `cases/followups.yaml`: short replies that depend on the earlier chat ("undo", "no, only the old ones", "also the
  Check health ones", "stop them from coming back"), carried as `history`.
- `cases/live.yaml`: asks from the owner's real chat that went wrong: a model change across every bot, a short
  follow-up answer, an ambiguous reply that must not answer an open question for them, a routing change for one bot's
  tasks with a rule, and "those" read as the items just listed (not the page they are on); a close-all ask that keeps five
  and closes the rest, a five-item list one line each, a self-picked target that keeps the decisions and answers routine
  bot questions with the decline note (bot work in progress stays), a decision asked in the reply, not filed as a task, and
  a decision the person handed over ("whatever you think is right"), which the Assistant picks and says so.
- `cases/goals.yaml`: where the person stands on their goals, what to do today (at most three, the red goal first), a
  suggestion they turned down, work a bot can do (a task for the bot), the keep-going offer in a chat and when it stops, an
  ordinary chore with no offer, a non-owner's own area, and the morning message (one send, none on a quiet day, no retry
  on a 409).
- `cases/tico.yaml`: Tico awareness: where a routine's time changes, where a bot's model is, what Needs you counts, where
  budgets, the Marketing ideas, the Credentials page and the Strategy page are, and how a goal gets its colour.
- `cases/background.yaml`: the morning message as a scheduled run (`background-daily-sweep`): one message to the person, and
  no close, decline or card.
- `BASELINE.md`: the numbers for main, by model.
