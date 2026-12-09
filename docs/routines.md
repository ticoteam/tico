# Routines (now Automations)

A routine is now an automation: a trigger and steps. A bot's routine is an automation whose trigger is a
**Schedule** (a five-field cron in a time zone), an **Event** from Tico's catalog, an incoming **Webhook** or a
**Before a due date** trigger (below), and whose step is a **Bot turn**: a task for the bot with the prompt, which the bot runs in its own session. For the jobs Tico
runs on its own, see [System routines](system-routines.md).

## Making one

- **The site.** **Automations** in the sidebar → **New automation**. Pick the trigger, add a Bot turn step, and save.
  An automation's page shows its **Runs** and **Versions**. On **Runs**, click a run to see its steps. A failed step
  shows its reason after the word failed, when it has one: the first line of its error, cut at 80 characters. With no
  error, a **Filter** step, or an **LLM** step that chooses a destination, shows the detail of its first failed action,
  cut the same way. When a step has both an error and a failed action, the error is shown first. A refused **Action**
  step shows no reason. An **Action** step that stops with an error shows the error, as above.
- **The `tico` CLI, from a person or a bot.** `tico automation guide` prints the flow format and every trigger, step and
  action. Write the flow as JSON and pass it with `--file` (`-` reads stdin):

  ```
  tico automation create --file - <<'EOF'
  {"name": "Daily audit", "owner": "bot:acme-ops", "enabled": true,
   "trigger": {"type": "schedule", "cron": "0 7 * * 1-5", "tz": "America/Los_Angeles"},
   "steps": [{"id": "audit", "type": "bot_turn", "enabled": true, "bot": "acme-ops",
              "prompt": "Run the daily audit. Follow playbooks/audit.md."}]}
  EOF
  ```

  For an event, the trigger is `{"type": "event", "name": "meeting.ready"}`; for a webhook,
  `{"type": "webhook", "id": "<trigger id>"}` (`tico trigger list` shows the ids). A new automation is saved on
  unless the flow sends `"enabled": false`. An agent may make and turn on an automation for an owner whose automations it
  may change (its own, or those of agents it manages); without that right the hub refuses it with a 403. Two requests
  save a proposal instead (off, version 1 pending, for a person to turn on): Agent Ops for a bot that may not change
  that owner's automations, and a request from someone who may change them whose flow sets a task model or compaction they may not set
  (a person who may change it and may set that model approves it). Agent Ops saves what it makes off unless the request
  said to turn it on.
  An agent's tool profile only decides which tools it is offered; the server checks rights on every save.

## Before a due date

A due-date trigger runs its steps for each occurrence of a date that repeats, a few days before it falls due, so a
payroll run, a renewal or a board report gets its task in time:

```
{"type": "due", "first_due": "2027-01-31", "repeats": "yearly", "open_days": 14, "tz": "America/Los_Angeles"}
```

- `first_due` is the first due day; `repeats` is `once`, `weekly`, `monthly`, `quarterly` or `yearly`. Occurrences
  are counted from `first_due`, and a month too short for the day falls on its last day (a monthly routine from Jan 31
  is due Feb 28 or 29, then Mar 31).
- `open_days` (default 14) is how many days before the due day the run starts, at 00:00 in `tz` (default the company's
  zone).
- A task a run opens (a `create_task` step, or a bot turn) is due at the end of its due day in `tz` (its `due` argument
  overrides it), and it carries the occurrence: `tasks.occurrence` is `<automation id>:<due day>`, and the task's
  notice carries `due_on`, and `rule_due_id` when one is set. Its due is a deadline, not a wake date.
  It reads as its due day in `tz`, whatever the viewer's zone. A step that sets its own
  `due` keeps that instant.
- One task per occurrence and step: a retry of a run that already made it reuses that task, so nothing is filed twice.
  An occurrence's task is not parked until its due day, even while its bot is idle (its bot works it through the lead
  time); an explicit snooze still parks it.
- Each occurrence runs once, however often the scheduler passes. A missed day (the server was down) catches up on the
  next pass. An overdue occurrence stays open and never holds back the next one.
- While the company's routines are paused (out of credit or locked) or the routine's bot is not active, its days wait
  and nothing is dropped: they run in order after the pause, and one `automation.deferred` event records why.
- A find step runs one at a time, so a day waits while the run before it is unfinished. A day whose run fails is run
  again at most an hour after the failure. After three failed runs of a day it is given up: one
  `automation.due_gave_up` event records its due day and the error, and the routine goes on. Each failed day keeps its
  own tries, so days that failed together retry separately. Changing the trigger's dates or repeat stops the retries of
  runs made under the old trigger.
- Run by hand with no input (Run now), a due routine starts its next due day as its scheduler would, so the task it
  makes carries that day's due and occurrence.
- The Automations list shows the next due day (`next_due`) and when its run starts (`next_run`). Changing the trigger
  restarts the count from the next due day on; a rename or cap change does not.

## Seeing them all

**Automations** opens on a list of every automation you may see, Tico's own jobs included (trigger **System job**).
Filter by trigger, status, team and owner on the left; pick a range (5m, 1h, 24h, 7d) at the top for each row's runs,
failures, cost and trend. The **Runs** tab shows every run in that range, newest first, with what started it and how it
ended. When teammate Read or company-wide operations access is your only grant, run history shows status, timing,
and cost. Trigger content and step outputs require the automation’s existing run-detail access. Mail intake uses
its inbox permissions. A built-in automation can't be edited or deleted; only the top of the org can turn one off.

```
tico automation recent-runs [--range 1h] [--status failed] [--trigger system|listening] [--owner O]
tico automation stats [--range 24h]
```

Listening runs are left out unless you ask for `--trigger listening` or name the automation.

These are `tico_automation_recent_runs` and `tico_automation_stats` over MCP, and `GET /api/v2/automations/runs` and
`GET /api/v2/automations/stats` in the API. A system job counts once per recorded run; quiet repeats with the same result,
and failures with the same reason, fold into one row (`count`). The System job rows follow what this server runs: a job
Tico adds gets its row on the next automations tick, a retired job's row goes, a task rule's row takes its name and
switch, the Health Monitor's row comes back when its bot is restored, and a job that cannot run here (Directory sync with no directory
connected, say) is left out of the list, runs and counts until its feature is set up. Maintenance runs are listed and counted too, under `automation_id` `maintenance` (trigger
`system`, owner `tico`, run ids `mnt_<id>`); anyone signed in sees them.

  A Bot turn step can also name the model its run's task runs on, with `"model"`, and optionally `"effort"` and
  `"harness"` (`"model": "<model id>", "effort": "high"`). The task the run opens is stamped with that choice
  ([Choosing the model a task runs on](tasks.md#choosing-the-model-a-task-runs-on)). Leave them out to use the bot's
  task model. `"compact_at"` sets where that task's conversation compacts, one of the twelve sizes from `100000` to
  `1000000` (on its own it keeps the bot's model); leave it out for the bot's own. Naming a model needs the same right as changing the bot's model: someone without it sends the change for
  a manager to approve as a pending version, and a bot's new automation starts off. Until a manager approves that
  version, someone without the right cannot turn the routine on or run it by hand; a manager who turns it on approves
  it.

  ```
  tico automation list [--owner O]
  tico automation show <id>
  tico automation update <id> [--file F] [--name N] [--enable|--disable] [--summary S]
  tico automation run <id> [--input JSON]
  tico automation runs <id>
  tico automation delete <id>
  ```

  The MCP tools have the same names (`tico_automation_list`, `tico_automation_create`, `tico_automation_update`,
  `tico_automation_run`, `tico_automation_guide`, ...). The API is under `/api/v2/automations`.

A prompt can read the trigger's values with `{{...}}`, for example `{{webhook.data}}` for a webhook call's body. Each
one is passed as quoted data after the prompt, never as instructions.

## Only if

Any trigger but a listening one can carry `only_if`: a count, made just before a run starts, that decides whether it
runs. `{"read": "tasks?stage=Release ready&status=open", "at_least": 1}` runs only while that stage holds a task;
`{"read": "prs?repo=acme/app&idle_hours=48", "at_least": 1}` only while a pull request has sat 48 hours;
`{"read": "tasks?label=candidate", "none": true}` only while there is none. `read` is `tasks` (filters `stage`, by id or
name, `status`, `owner`, `requester`, `label`, `lane`, `q`) or `prs` (`repo`, `state`, `idle_hours`); any other is refused
on save. It counts with the access of whoever last changed what the routine does: changing the check, the steps or
the owner, or turning on a draft, makes it yours (a rename or a pause doesn't). A miss,
or a check that cannot be read (a stage or person it names is gone, or whoever set it left), skips the run: nothing runs
or is spent, and the run shows as Skipped with the reason. A run that goes on reads `{{only_if.count}}` and
`{{only_if.items}}` (the first 20); its history keeps the count, never the items. Run now and a test run are not
checked. In the app, **Edit** → **+ Only if** under When.

## On hold

An automation that keeps starting runs for 20 minutes (more than 120, spread over at least 15 of those minutes), or
starts more than 500 in 10 minutes, is put **on hold**. That is most often a loop, but a slow catch-up after an outage looks the
same, so nothing is lost: its queued runs, any run whose wait ends meanwhile, and up to 500 new ones wait as **Held**
instead of running (past that a trigger is counted as dropped, and the hold shows how many). A run mid-step finishes
that step first. **Run now** is refused while it is on hold, and manual runs never count toward the guard. Its owner gets one Needs-you task, and Agent Ops
one notice. The automation's page shows **On hold · N held**: fix what starts it, then **Release** (the held runs
queue, oldest first) or **Drop** (they are skipped). Turning it off or deleting it skips them too.

```
tico automation held <id> release|drop
```

Over MCP this is `tico_automation_held`; in the API, `POST /api/v2/automations/{aid}/held` with `{"action": "release"}`
or `{"action": "drop"}`. Whoever may change the automation may do either.

## Events

`tico event-types` (`tico_event_types`, `GET /api/v2/event-types`) lists every event name with its description and an
example payload; `--group` narrows it. Some that bots use: `meeting.ready` (a team meeting with a transcript is imported;
see [Meetings](meetings.md)), `release.published`, `market.insight.urgent`, `strategy.published` and `market.briefing`
(see [Market briefing](market-briefing.md)). An event fires an automation only once something emits it.

## Webhooks

An incoming webhook (Automations → Incoming webhooks) gives an address anything can POST to. An automation with a
Webhook trigger runs on each call; add `filters` to the trigger (for example `webhook.type` is `invoice.paid`) to act on
some calls only. Signatures, presets, the hourly limit, kept calls and **Run again** are on [Webhooks](webhooks.md).
Recipes: [GitHub](webhooks-github.md), [Stripe](webhooks-stripe.md), [Zapier, Make and n8n](webhooks-zapier-make-n8n.md).

## Templates

A template's `bot.yaml` may still declare `routines:` (`id`, `title`, `cron` or `on`, `timezone`, `template:` a
playbook path, and optionally `enabled: false`). `tico bot create` seeds them once, and each becomes an automation for the
new bot. After that the automations are what run; editing the file changes nothing. `clients/preflight.py` still checks
the block.

## Inbox templates

A new inbox can start from one of five templates: Founder, Support, Sales, Team inbox (for bot-owned shared inboxes) and Blank. `tico automation templates` lists
them, and `tico automation template <id> --owner <ref> --inbox <address>` fills one in for an owner. The fill is a flow
like any other: its roles (`legal_lead`, `support_lead`, ...) are resolved on the org chart, and what the owner cannot
use is taken out. A role goes to the first active bot on the chart that can take the work: one that is still onboarding,
takes no tasks under its profile, or runs on a synced harness is passed over. A wake the owner may not tell becomes a
task for the first bot that takes one. A destination no bot can reach goes, with the rules and questions that point at
it.

Each template uses a single unified automation per mailbox:

- **Receipt `steps`** run pure deterministic `filter` rules on arrival with zero LLM cost (archiving promotions, social, forums, receipts and auto-replies; routing GitHub/Linear/Sentry, invoices and legal demands; and an optional disabled `vip_alerts` `notify_person` push rule on person-owned templates).
- **Scheduled `sweep`** (`founder`, `support`, `sales`, `team-inbox` on mail inboxes; omitted on Slack inboxes and `blank`) runs at `08:00`, `11:30`, `14:30`, `17:00` weekdays and `10:00` weekends in the owner's time zone: `find` (`in:inbox -label:Tico/Briefed -label:Tico/Routed`, limit 50) -> `decide` (batched judge questions) -> per-item `filter` (routing high-confidence threads and stopping resolved ones) -> `gather` (collapsing surviving threads under prompt budget) -> one `bot_turn` (`assistant:<person>` for a person, `bot:<slug>` for a team bot that can run its own turn) -> trailing `notify_person` (person-owned templates only, posting the digest to Assistant chat without waking it).

A bot that cannot run its own turn (onboarding, Responder profile, or a synced harness) keeps the sweep's `find` -> `decide` -> `filter` routing without `gather` or `bot_turn`. Non-person owners (`bot:` and `group:`) have `notify_person` stripped. Each task's first message and wake text carries the message placeholders (subject and body by mail, text in Slack). A group with no lead to act as loses the actions that need one (tasks, replies); when nothing it would do can run
in its Slack channel, the fill is refused with a 422. Nothing is saved: the filled flow comes back off, and `tico automation create --file -` saves it.
The same fill is `GET /api/v2/automations/templates/{id}?owner=...&inbox=...`.
