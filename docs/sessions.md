# Sessions

A **session** is one model conversation a bot resumes: a Claude Code or Codex thread on its computer.
A bot has more than one. Its Home is one session, and every task it owns is another.
This page explains how they fit together. [Tasks](tasks.md#sub-tasks) has the exact rules.

## The main chat and task sessions

- **Home**: the bot's thread on its page. Its session reads only Home messages and the quiet "Started task" lines.
- **Thread session**: every other thread with the bot keeps a session of its own, shared by its sub-threads. A private
  thread's session (a DM, a members-only thread, a meeting, a private task's thread) never serves a public one, and
  the other way round.
- **Task session**: each task the bot owns. It has its own thread (the task's thread), its own git worktree of the
  bot's repository, and a primary session link on the task.

Which session a turn continues depends on the bot's `session` setting:

| `session` | A task's turn | A turn in a public thread | A turn in a private thread |
|---|---|---|---|
| unset (default) | the task's session | that thread's session | that thread's session |
| `task` (Agent Ops) | the task's session | that thread's session | that thread's session |
| `bot` | the bot's shared session; a private task's own session | the bot's one public session | that thread's session |

On `session: bot`, a private task, or a task worked from a private thread, never enters the shared session: that
session serves the Home and public threads, so private work stays out of it. A stateless bot keeps every task in its
own session. A turn from a Tico server before native threads keys as it did before: one shared session on
`session: bot` (a private task still gets its own), and on `session: task` one per conversation.

Task traffic never enters two context windows. What you say in a task stays in that task's session, and what you
say in the Home stays in the main one.

When you ask a bot for something in a thread and it files a task, the work moves to the task's thread. The thread gets one
quiet line, "Started task: <title>". Tap that line, or any task row in the bot's Home, to open the task's thread.
Messages you write there go to that task's session.

## Subtasks

A subtask someone else files for a bot under its task continues the parent's thread and checkpoint by default.
It uses the parent's worktrees when it has none of its own. The bot's turns on the parent and that subtask take turns.
A subtask the bot filed for
itself is new work, so it starts its own session and runs beside the parent. A subtask whose parent belongs to
someone else, or has different readers, also starts its own session.

When a bot needs a person's answer or OK, it asks on the task ([Questions and approvals](tasks.md#asks-and-oks)). When it needs
real work from a person, it files a subtask for that person under its task. When the answer comes or the subtask
ends, the bot wakes on the parent, in the same session, and picks up where it stopped.

Set `subtask_session: own` to give every subtask its own session instead.

## Checkpoints and resume

Each turn on a task leaves a **checkpoint**: the turn's final reply, kept on the task.

A bot's Home and a task each keep one session, however long it runs. The harness compacts it on its own when it nears
the bot's `compact_at` (or the task's own run window, or the fallback's when a fallback runs it), and that is the only size limit: Tico never starts a new session to save tokens. The next turn
resumes the saved session. If the host refuses, Tico asks once more after a short pause.

A turn that starts on another computer advances its session's fence. Returning to an earlier computer starts a fresh
provider session when the saved thread predates that move. This applies to shared bot sessions, task sessions, and their
fallbacks. The new session gets the checkpoint and a bounded page of messages since the previous turn's input, including
the bot's own replies and the parent room when they share a session. A released routine can fork only a current thread
on its computer. An exact continuation waits for the computer that saved it while that computer is registered. If the
computer is retired and the saved thread is lost, the run goes to interrupted-work review.
Every run records how its session began (`attempts.session_kind`, `attempts.session_why`, [hub sql](dev/hub-sql.md)): resumed or new,
with the reason (`none_saved`, `not_found`, `resume_failed`, `compact_failed`, `interrupted`, `fallback_side`). A new
session other than the first also leaves a line in the run's diagnostics and in the task's history ("Started a new
session: the old one wasn't on this computer"), and Health names a bot that lost its session more than twice in a day.

A resumed session is sent only what is new: what was said since its last turn, the current message and this turn's
notices. On a harness that says when it compacts (the `compaction_events` capability: Claude Code and pi), the bot's standing
instructions become one line while they, AGENTS.md and the model are unchanged, and the assigned task one line while it
is unchanged, but only while the session's last turn and the whole prompt come to under 60% of its Compact at. If the
runner cannot safely read and hash AGENTS.md, including when it is a symlink, it sends the full standing instructions
each turn so the bot is told to read the rules again. If the session compacts during a shortened turn anyway, the turn
is given the lines it left out at once. The whole prompt goes
again on a new session, after any compaction (the harness's own or `compact_first`), after a side session or an
interrupted turn, and after a turn that did not complete; the repo rules go again after a compaction or a turn that did
not complete. A resumed session that turns out to be missing starts again with what a replacing session gets: the
repo rules, the checkpoint and the thread since its last turn. Other harnesses get the whole prompt every turn.

A stateless bot (`stateless` in its config; the Rules Owner by its template) keeps no session across tasks. Each task starts its
own session and resumes only that task's, and a message to it starts a new session that is not saved. It gets the
whole prompt every turn and is never told to read `memory/`. A new session for a task still starts from
the task's checkpoint, as above.

A turn that was cut off (a restart's drain, a **Stop**) leaves its session in place. The next turn resumes it and is
told to check what the interrupted turn already did before repeating a step.

When a turn runs on a fallback harness or model, it runs in a side session of its own, started from the checkpoint. It
never replaces the saved session; the next turn on the usual harness resumes that one and is told a side session ran.
A task's side session is kept apart, one per task and model, whether a task-model fallback or a usage-limit hop
(the bot's login held, or its primary out of quota mid-turn) ran it: the task's next fallback turn on the same model
resumes it (so its prompt cache is read, not written again), given the checkpoint and the conversation since its last
turn. One that cannot be resumed is begun again from the checkpoint. A Clear drops it with the conversation's own, and
a turn on another login (profile or subscription) begins its own. A usage-limit hop outside a task (a chat) still
starts a new side session each time.

When a run fails because the session ran out of room, the next claim for it carries `compact_first`: the saved session
is resumed and compacted before the turn (Claude Code `/compact`, Codex `thread/compact/start`, pi's RPC `compact`,
other harnesses with the `compaction` capability their own way). A turn that is stopped, loses its lease or is handed
back meanwhile ends there, and the next claim carries the flag again. A harness that cannot compact, or a compaction that fails, starts a new
session (`compact_failed`). If the compacted run still fails the same way, or an older runner ignores the flag, Tico
clears the session for the next run. `/compact` keeps its session.

Older runners also started a new session once a session passed a size (`rotate_at`, `rotate_after_turns`); those
settings are gone, and a saved config that still carries them is ignored.

**Clear** on a bot's thread starts that thread's session over, its sub-threads' included: the next turn opens a new
provider thread and reads only what was said after the clear. On `session: bot`, a Clear in a thread that uses the
shared session starts that shared session over too; other threads then continue from their own history in Tico. A bot's computer must run
a runner from this release or later; an older runner keeps resuming the old thread.

In a long DM with a bot, when you change subject, Tico may start a fresh session, as if you pressed **Clear**,
and shows a quiet **Topic changed** line above your message. The bot no longer carries the old conversation, which keeps
long DMs cheaper and on topic. An owner or an admin turns this on or off in **Alignment > Rules > Defaults**, **Fresh
topic chats** (off by default). It never happens in task threads or group threads, and there is no undo. If Tico isn't
sure, or the check takes over 1.5 seconds, nothing changes and your message goes to the same session.

Nothing closes on its own. A bot that stops with its task not finished is woken again
([When a bot stops early](tasks.md#when-a-bot-stops-early)).

## Task progress

Every minute the never-stuck check asks, for each open task, what is missing, who has it and whether they are
on it. A bot that stopped early gets 3 tries, then its manager bot; never a person
([When a bot stops early](tasks.md#when-a-bot-stops-early)). A task a timer stage rule catches is Late.

Human messages still wake the bot as before ([details](dev/hub-sql.md#what-woke-each-run-and-what-it-did)).

## Task goals

With `task_goal: on`, a bot works each task it owns as a goal: keep going until the task's title and acceptance
criteria hold, then mark it done. On Claude Code and Codex this is the harness's native goal (`/goal`, Codex goals),
set in the task's thread; other harnesses get it as a line in the prompt. A met goal marks the task done. A paused or
stopped goal leaves the task open, and the never-stuck check wakes the bot again.

A `goal:on` or `goal:off` label on a task overrides the bot's setting. A person who clears or edits the goal in the
task's thread takes it over, and Tico leaves it alone after that. Goals in chat work the same way:
see [Chat goals](chat-goals.md).

## Many tasks at once

A bot works its tasks at the same time, each in its own session and worktree. The computer decides how many turns it
runs at once from its size, 20 at the least (`capacity` in [runner.json](environments.md#runnerjson)). An owner or an admin can set
**Turns at once** on the computer instead (`tico computer turns-at-once`), up to 256; clearing it goes back to the size.
At 2 or more, one of those turns is kept for a person's message, so routine work gets one fewer.
0 pauses the computer: turns already running finish, and nothing new starts there, a person's message included. A runner
that predates `turns_at_once_v1` runs at most the capacity it reports, and Settings says so. Turns on the same task,
and in the Home, still take turns.

Nothing caps a bot below the computer's turns. When a turn frees, it goes to the bot holding the fewest turns
there, then to the work that has waited longest, so bots that share a computer take turns between them. A bot's own
**Turns at once** (set in its editor) caps its turns across every computer together: at its limit its queued work
waits on every computer, and its other bots keep their turns. A person's message to the bot is the one exception: while
none of the bot's turns answers a person, it may start one turn past the limit, so a chat never waits behind the bot's
routines, sweeps and task turns. That is one extra turn at most; a second person's message waits like any other work, a
thread still runs one turn at a time, and a pause, a move, a usage limit or a held plan still holds it. Work held
back this way says "Waiting for a free turn on <computer>" in its thread and on its task. The task shows the same
waiting reason as the thread (a paused bot, an update, a computer being set up) to anyone who can read the task.

Each task session has a git worktree at `sessions/bot-<slug>/<task>` on branch `tico-session/<task>`. A bot holds
up to 30 of these session worktrees on a computer, and a new one is made only while the computer has at least 5 GB
free. This limit is separate from the 100 code worktrees a bot can hold ([Task worktrees](worktrees.md)). At
the limit the longest idle one makes room: its commits and unsaved files stay in the bot's repository on that computer,
all but build output, and the next turn on its task puts them back. One with a file Git cannot read stays, and the
computer's log names the file. A bot already over the limit is brought back to it
the same way, finished tasks first, then the longest idle, up to ten worktrees a minute on each computer. When none is
idle, a task that gets no session worktree waits up to two minutes for one, then its turn runs in the bot's own checkout, one turn at a time, and the
turn's log says why. A computer writes one new session worktree at a time: a turn in line for that takes no start
place, and its two minutes begin when its own copy does. A copy that runs out of time is removed and the turn goes back
to the queue unstarted, to try again after a wait. It never runs in the bot's own checkout for that, and after three
tries that end the same way the run stops and says so. A task that already has its worktree keeps using it at the limit
or on a low disk. A task's
worktree goes when the task is finished: at the end of that bot's turn, or within about 10 minutes for another bot's
copy or one whose files were still uploading. A finished task's worktree with unsaved changes, or commits that are on no
remote, stays until someone saves or discards them, the bot is over the limit or the disk is low. On a low disk, the
computer's own clean-up takes those away, then open tasks' worktrees that their bot has had no turn in for 24 hours,
other bots' tasks first, keeping their work as at the limit ([Low disk](worktrees.md#low-disk)). When a bot moves away from a Linux
computer, the worktrees it leaves go a day after they last changed, oldest first and ten at a time, at the first look
after a start or a wake, hourly, and on a low disk. Their work is kept and put back as at the limit.
Health lists each bot's session worktrees on each computer with their size for administrators, measured about every 30 minutes
and again after a sweep removes some, and warns when one bot holds more than 30 or more than a quarter of the computer's disk; the low-disk warning names the
bot whose worktrees take the most. A worktree whose checkout was stopped before it finished (Git's "initializing" lock) is removed at once, with the
branch that checkout made. One left that way earlier, by an older runner, is never removed or handed to a turn: its
turns run in the bot's checkout and say why, and a person saves or removes it. One whose whole checkout was written,
with only the lock left, is unlocked and used as usual.
Before making or reusing a session folder, the Computer checks its full path against the Tico install. A link
such as `sessions` pointing into the install stops the turn with the path named in the error, before any folder
or Git work. See [Task worktrees](worktrees.md) for code worktrees and cleanup.

## Linked sessions

You can link other sessions to a task to track them: a Bot Desk or Orca thread URL, a `claude --resume <id>` or
`codex resume <id>` command. Use **Sessions +** on the task or `tico task link <task> <value> --session`. Linked
sessions are for tracking only. Task thread and comments always go to the owning bot's primary session.

The task's ⋯ menu has **Copy session ID** for the primary session, to resume it by hand.

## Settings

| Setting | Values | What it does |
|---|---|---|
| `session` | unset (default), `task`, `bot` | Unset and `task`: each task and each thread is its own session. `bot`: one shared session for public threads and non-private tasks; private tasks and private threads keep their own. See [the table above](#the-main-chat-and-task-sessions). |
| `subtask_session` | `parent` (default), `own` | Whether a subtask someone else files continues its parent's session or gets its own; one the bot files for itself always gets its own. |
| `task_goal` | `off` (default), `on` | Work each task as a native goal until it is met. |
| `review_model` | `own` (default), `check` | Run a subtask handed to it under another's task on the company's check model ([Tasks](tasks.md#a-sub-task-on-a-check-model)). |
| `goal:on`, `goal:off` | task labels | Override `task_goal` for one task. |
| `capture_stream` | `off` (default), `on` | Keep each run's raw provider stream, both ways, for a week (owner only; see below). |

Set them with `tico bot update <slug> --session task`, `--subtask-session own`, `--task-goal on` or `--capture-stream on`, or `tico_bot_update`.

### Capturing a run for a replay test

With `capture_stream: on`, the runner records every frame it sends a Claude or Codex harness and every frame it reads
back, with the turn's secrets masked, up to about 5 MB per run (a frame that no longer fits is left out with a `skipped` record). Other harnesses
are not captured yet. Tico keeps each capture for 7 days; turning capture off deletes the bot's captures, and a run that had a secret taken out while it was going keeps none. `tico run export <attempt> --fixture` writes it as a folder of
three files: `input.json` (the message and model settings), `<provider>_transcript.ndjson` (the raw frames) and
`output.json` (the events and result Tico recorded). A raw stream can hold customer text, so only owners turn it on,
and only owners and engineering bots read it, for runs they can already see in the bot's run list. The MCP tool answers only whether a run was captured and its size; the CLI writes the files.

### Why a run stopped or stalled

`tico run list <bot>` includes `end_reason`, `ended_at`, `last_event`, `last_event_at` and
`last_heartbeat_at`. Reasons distinguish a finished run, a model error (with its reported code and message),
a process exit (code or signal), a named timeout limit, cancellation and its actor, a lost heartbeat,
and a runner restart. An explicit runner OOM report is identified as OOM; a kill signal or words in stderr alone do not prove an OOM kill.

Every minute, the server checks attempts for five minutes without either an attempt heartbeat or an event.
It marks them `stalled` in the run list and Health, with their last event and time. This warning does not stop
the attempt or change its lease. Fresh activity clears it.

The runner also keeps up to 200 lines / 64 KiB of scrubbed harness stderr per attempt for seven days,
even with provider stream capture off. Runs that touched an outside conversation are excluded from capture export.
`tico run export <attempt> --fixture` adds `stderr.log` when present,
and works with stderr alone when no provider stream exists. Its access rules remain the same as raw stream
exports. The MCP summary reports the stderr byte count and end reason without returning the log text.
For each tool call that failed (a non-zero exit, an error or a timeout), the runner also keeps what it ran (its
command, or its input) and the last 40 lines / 4 KiB of its output, scrubbed, for the newest 20 failed calls of a
run. The export returns them as `failed_tools`, each with the `item_id` of its `tool` events, and `--fixture`
writes them to `failed_tools.json`; the MCP summary gives only their count. Successful calls keep nothing.
An older runner can report only the failure evidence it has; historical runs are not assigned a guessed cause.

## FAQ

**Why didn't my Home see what I said in a task?**
Each task has its own session. To give the task more to go on, write in the task's thread.

**Can a bot work on two of my tasks at once?**
Yes. Each task runs in its own session and worktree, side by side. Two messages on the same task take turns. On a Codex ChatGPT sign-in, the task lanes run side by side too and share the plan's usage allowance ([how it works](how-it-works.md#one-turn-per-chatgpt-login)).

**What happens when a bot needs something from me?**
It files a subtask for you under its task, which shows in your Needs you. When you finish it, the bot wakes on the
original task and continues in the same session.

**A task's session was lost. Does the bot start over?**
Only if it cannot be found on this computer or the host refuses it twice. The next turn then starts a new session from the task's last checkpoint, and the run says why.

**Where did temporary assignments go?**
They were removed in 0.3.41. Per-task sessions do the same job: give the bot the task, and it gets its own session.


## Relationship turns

A company uses one hidden Relationship Worker. Its owner assigns it to a computer
with a ready harness. The worker needs no checkout. Turns for a single
relationship run in queue order in its `entity:<id>` lane, including when the
oldest turn is waiting to retry. Other relationships can run at the same time
within the computer's turn limit. Every turn starts a fresh provider
session in an attempt-specific scratch directory that is removed after the turn
finishes. On Docker with a turn UID pool, pi and Tico models use a leased UID
and a fresh home. Claude Code, Codex, Gemini and other harnesses without leased
user support run as the shared bot user so they can use the computer's saved
sign-in. These turns have mode-0700 scratch and the same OS trust level as
ordinary bot turns. Without a pool, turns that can run on the computer use its
ordinary bot identity. The worker receives its own granted model keys.
At claim time Tico checks readiness for the selected harness and the current Agent Tools connection or worker key grant when the model requires one. Work stays
queued while those requirements are missing.

The wake names the relationship's readable memory page and up to 25 open tasks
the person who started it can currently read, newest first. It counts up to
100 additional readable open tasks and shows `100+` at that limit. A wake can also name an outside thread from
intake. The server checks the relationship and the sponsor's current access to
both the entity and the source inbox on each read. Revoking the sponsor's inbox
grant blocks further reads in an active run. Suggested changes to shared memory
or status stay in the run's answer for review.

Once the Relationship Worker is assigned to a computer, a matched outside
arrival queues a turn on that relationship with the inbox owner as its sponsor.
Replaying the delivery keeps the original turn.
