# Check health

Check health keeps an install healthy without anyone having to look. It is a maintenance step: plain code, with no
model and no bot. It runs on each [Maintenance](maintenance.md) run, hourly by default in company time. Its switch and
Run now are part of Maintenance; the separate Health scan system routine is removed.

Settings > Status > Health > Details lists what it found.

For a runner update blocked by changed files, Health and Agent Ops say when only flattened Tico links remain.
The runner checks their bytes and targets: these links are repaired on the next update, with no decision about
local work. Other changes still need a commit or stash. See [Updates](updates.md#a-mac-or-linux-checkout).

Settings > Status > Health > Details also lists checks that belong to one feature, documented on that feature's page: the
Tico AI Gateway key (near or at its monthly cap, not recognised, or not ready) is in
[Tico AI Gateway](ai-gateway.md#what-the-card-says).

The **Turns** check shows each computer's running, starting, waiting and queued counts, with each
wait reason and oldest age. See [Turn counts](computers.md#turn-counts) for the start deadline, load brake and older-runner rules.

The **Company turns** check records when the company warning level is crossed.
It shows the company count, warning and stop levels, and when the incident opened or resolved.
See [Company turn levels](computers.md#company-turn-levels) for what counts, defaults, recovery and how an admin changes the levels.
This record does not provide the separate automatic fixer.

Health's **Stuck bots** check and `tico health check` name the bot, its queue split (jobs
that can start, jobs behind an interrupted run awaiting review, jobs held after repeated refusals until cooldown,
jobs held on purpose), the oldest age, why it cannot
start, and a fix or a command to inspect its runs. A bot's `reason` is its main cause and `queued` its whole queue; its
jobs can wait for different things, so count jobs by reason from `queue_reasons`, which has each reason's own count and
oldest age. Work held on purpose never makes a bot stuck. The web Stuck list
and the silent-computer line split the queue the same way. The silent-computer line also says how many jobs moved to other
computers since it went silent, and how many can't move because their bot is pinned or its work is saved only there. Settings > Status > Health > Details
shows the same summaries.

**Tasks** shows the hourly never-stuck reading. It counts broken rules and tasks on a retry, with a manager, at the
ladder's end, unable to run, or waiting on an idle bot with no queued work. It also counts private tasks with no reader
who can move them. Health names affected tasks and rules for readers with task access. Company admins keep the
company-wide counts. See [Rules that hold at all times](dev/pipelines-v3.md#rules-that-hold-at-all-times).

A cloud machine asleep while all its jobs wait on purpose shows those waits as queue information. If any job needs
a fix, such as signing in its check model, Health marks the bot stuck even when an older task waits on purpose.
Ready jobs do not hide that fix, even at the company turn limit. If no job needs a fix, the company hold still shows.
Its last boot's load raises no reporting warning while it rests, even if it just contacted Tico. The queue
cutoff uses the next runnable job's age, including when readiness still needs a fresh report. Spending limits and
other holds still apply while that report is missing. Work that can run but stays asleep past that cutoff still
raises a problem; **Starting** means the machine is starting.

**Pull requests not progressing** names visible bot PRs that have stayed conflicting for more than 12 hours, or
green and mergeable for more than 12 hours. Each names the task, the wait and the move: its owner resolves the conflict,
or merges or says why it waits. These clocks start when GitHub sync first sees the condition, survive repeated
refreshes, and clear when it resolves. Health performs no extra GitHub polling.

## What it checks

Check health runs the plain-code checks below and the Health page's own checks: the queue (Stuck bots), refused queue
work, mail asks, bot history, computers offline, and the rest. Each check is tagged **urgent** or **noisy**:

- **Urgent** checks file on the run that first finds the problem: `push_stuck`, `worktree_error`, the database and
  backup checks, and auth. So does any problem Health calls bad, and every production check.
- **Noisy** checks file only if the problem is still there on the next run, so a blip that clears first files nothing:
  `runner_outdated`, `slow` and `quota`.

Setup checks (each problem is one Agent Ops task): `runner_outdated`, `update_stuck`, `runner_restarting`, `computer_silent`,
`limited_no_fallback`, `default_login_limited`, `check_limited`, `run_hold`, `claim_failed`, `claim_check`,
`new_sessions`, `turn_budget`, `reviewer_holds_tasks`, `responder_has_tasks`, `doer_idle`, `stuck_setup`,
`worktree_error`, `push_stuck`, `cannot_fetch`. While a computer is silent with work queued, its `computer_silent` task is the
one task for that outage. An update that has held new work for 45 minutes, or made no progress for 15, is that computer's one `update_stuck`
task, filed at once. Progress is a change in what the runner reports (its release, update state, target or drain
counts), the hold beginning, or an event written by any of its turns after the hold began, a late write from an
expired turn included; a heartbeat that repeats the same report is not. Past 15 minutes it says "at least 15 min", as
turn events are read for the last 15 minutes only. The task says how to get out (wait for working turns, look at a
stalled run, read a Docker updater or a checkout's update) and hears it again when that changes. These checks read
the computers without it, counts included: `runner_outdated`, `computer_silent`, `runner_restarting`, and the Health
page's computers, waiting, queue, version and cloud lines; an offline aggregate whose last text named it clears.
Every other check, a full disk say, still sees it. The Health page's `computers` and `waiting` checks file only for the computers no silent-computer finding reports: a silent computer's outage is that one task, and those two checks are held (not cleared) while it lasts.

Tico-bug checks (each problem is also reported to Tico support): `queue_idle`, `worktree_fallback`, `event_stream`,
`readiness_403`, `runner_route_latency`, `server_cpu`.

The Health page's refused-queue and runner-latency lines are not filed a second time: `queue_refused` is an Agent Ops
task per bot and `runner_route_latency` a Tico bug report. A task an older version filed from those page lines closes
as cleared on the next run.

Runner checks read the error lines each runner already sends with its heartbeat (`recent_errors`).

**The idle-CPU check runs in the runner**, hourly. Each runner posts its samples to `POST /api/v2/runners/idle-load`
(runner only). A process or Docker container is filed only when it is busy in two samples in a row. The model CLIs
that run turns are left out.

## The Health Monitor

Check health's findings are one list of signals, one per problem however many places have it. The built-in **Health**
Monitor (`GET /api/v2/monitors?on=system:health`; every teammate reads it, it is changed in code) decides which of
them gets an Agent Ops task:

- **Resting**: a bot a person paused, a company pause (for queue, setup and limit problems), a snoozed task, a check
  held until its model's reset, a limit's wait or a usage-limit hold still ahead on a login the bot or computer signs
  in with (Health's plan and turns lines included), or a usage limit whose provider reset is still ahead. It is listed
  and never files or wakes anyone, and a wake waiting for its task waits on. Once the reset passes with no turn
  completing since, or turns keep stopping on the limit after an earlier reset, it is a problem again.
- **Always filed**: a bad problem, a production check and an urgent check, whatever Decide says, even when Decide is
  down.
- **Asked**: any other warning, on its second run, is put to Decide: file it now, or wait for the next run. Decide
  is asked only when that problem changed since it last answered, or a day later; a run where nothing changed asks
  nothing. When Decide is down or unsure, it files. An answer about a problem that changed while Decide was thinking
  is not used: the next run asks about the problem as it is.
- **Closed by a person**: a person who closes a Health task has seen it. The same problem (the same places, severity
  and fix) files no new task, asks Decide nothing and retries no waiting limit while it lasts, even across a pause.
  Only what the task showed counts: a place it never named, or a problem that cleared before the close, files
  again. Reopening the task takes that back. It files again when the problem clears and comes back, when a place, its
  severity or its fix changes, or when it is bad, a production check or an urgent check. A close by Agent Ops or any
  bot, Tico's own close of a cleared task, Done and giving the task to someone else do not count.
- **Limits**: at most one new task a problem a day and ten a day in all (`health.file`). A problem over either waits
  for its next room and files then, even if nothing else changed; Agent Ops's wake says how many wait ("2 more
  findings waiting for tomorrow's limit"). A dead background worker (`worker_died`) files at once, outside these
  limits.

A Health task's title is its problem's fixed meaning; which bot, computer or task has it is in the task's text. The
Health Monitor keeps no history of its signals and has no preview: Settings > Status > Health > Details shows what it
finds. A run that read before another run wrote its findings writes nothing, and the next run reads again.

## Findings and tasks

- Each problem is one Agent Ops task, and never a second one while one is open. A repeat adds to the task's count and
  moves its last-seen time, with no comment. More places, a place swapped for another, a rise to bad, a changed fix or
  a cleared problem coming back say so on the task, naming the places it is on now.
- When the problem clears, Tico closes the task with a "Cleared at" note, waking nobody; its open questions leave
  people's Needs you. A check that could not be read, or an offline computer that is still silent, never clears one.
  A task a person wrote on is theirs to settle: it gets the cleared comment, stays open, and Agent Ops is woken for it.
  A problem that comes back after its task closed opens a new task, the next day at the earliest.
- A finding with no Agent Ops bot is logged on the step result. No person gets a task from a health check.
- Agent Ops gets one grouped wake for changed health tasks, subject to Maintenance's shared wake limits. A refused wake
  waits for the next allowed run.
- A fix only a person can make (OKing mail alerts, restarting their own computer) reaches them only as an ask that
  Agent Ops adds to its task, in their Needs you. Check health never writes to a person.
- A mail ask (the mail alerts setting, `mail_settings.alerts`) becomes an Agent Ops task. Agent Ops asks the owner for an OK
  on it.

Each finding has a **key** (what and where, on this install) and a **signature** (`hm-` and 12 hex digits: what, without
where, the same on every install). Tico bug reports group by signature.

## Tico bugs

A Tico-bug problem files one ticket to Tico support: one per problem, and at most 5 new tickets a day
(`health.report`). A report the owner OK'd takes its room when it is sent, by Maintenance or by `tico support send --ok`
alike, and waits when the day's room is used up; an OK that is not a Health report does not count. The count starts from the upgrade that brings
this limit: tickets sent before it do not count. The message is
written from the check alone (what it means, the fix in fixed words, the signature, the version and how often it
happened), with the redacted [diagnostics bundle](support.md). A finding's own text (which names computers and bots),
task text, message text and people's words are never sent. A busy process is named only when it is one of Tico's own;
anything else is "a process" or "a Tico container". When the problem comes back, a "Seen again" message goes on the
same ticket. The ticket is the owner's: replies show on their Support page.

The team rule `health_monitor_reports` files tickets without asking anyone. It is off by default on a self-hosted server
and on by default where the Tico team runs the server (`TICO_HOSTED` or a Tico Cloud cell); what the owner saved wins over
either. The owner changes it with **Reports to Tico support** in Settings > General, under Agents (one switch for this and
[bots' reports](support.md#a-bots-report)), or `PUT /api/v2/access/rules`. When it is off, each report is an OK asked of the owner on a task, bound to exactly that
message: they read it first, and it is sent with `tico support send --ok <id>` once OK'd. An OK sent back or
withdrawn clears the report, so the next report of that problem asks again. `TICO_SUPPORT=off` turns reporting off with the rest of support.
A copy run from source (version `dev`: a checkout, a test, the never-stuck rig) files nothing unless
`TICO_HQ_URL` is set; Maintenance's run details say `source_copy`.

## On Tico support's side

A ticket starting `[Health Monitor]` carries its signature. HQ keeps the signature with each ticket, so the staff list
groups by it (`GET /v1/staff/tickets?signature=hm-...`). The Support bot groups tickets by signature: one engineering
task per signature, and every other install's ticket or repeat is a comment on it
(`templates/catalog/support-owner/playbooks/tico-hq-tickets.md`). When a release ships the fix, read each ticket with
`hq-tickets show` and record the latest customer message ID before writing the reply file. Use zero for the original
request. Run `software/hq-tickets close-signature hm-... <file> --task <ticket>=<support-task>@<message-id>` with one
`--task` per ticket. The command checks each reviewed ID before queuing replies through Outbound actions. Staff can
close each HQ ticket after its reply is confirmed. Each company reads its reply on its Support page.

## Where it shows

- The account menu and the status dot show only two states: "Can't reach Tico", and "Tico stopped / bots aren't
  running" (which includes no computer online). Health check lines are not in the menu or on the dot; they are listed
  only on Settings > Status > Health > Details, where each finding shows as "seen N times, last ...".
- The "Review" action for uncertain work is on the bot's page.

## Commands

    tico health findings        what Check health found, with each problem's report
    tico health report <key>    report a finding as a Tico bug, one ticket per problem
