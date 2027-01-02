# Tasks

Every task sits in a pipeline, at one stage, with one owner, and always says whose turn it is. One function moves
tasks, one read says what a task waits on, and a check every 10 seconds makes sure someone is on it. The full design
is the spec, [Pipelines v3](dev/pipelines-v3.md). This page is the short version and the commands.

## Pipelines and stages

A pipeline is a line of stages with a name, a one-line goal and a **Manager**, a person or an agent who makes sure work
flows. It ends in two built-in stages, Done and Closed. A stage has a name, who works it, what a task needs to leave it
and an optional limit. A stage's **Worked by** is the task's assignee, a specific person or agent, a group (Tico picks
one of several agents as a task arrives), or **Manager assigns** (the pipeline's Manager picks who works it).

A new company has one pipeline, **General**, managed by the General Manager bot:

- **To do.** Worked by: the task's assignee. To leave: the owner says done. No limit. Expected time: 1 day for a bot.
- **Done.** When the owner says done, it is Done. Nobody checks it. It can be reopened with a note.

A task with no assignee wakes the General Manager to pick one. Other pipelines come later
([Software factory](software-factory.md)).

A task's status is `open`, `done` or `closed`. Nothing else is stored about where it is: its pipeline, its stage and
its owner, all changed only by the engine. Every change raises the task's `version`. A bot's command carries the version
it was last shown, and a move made against an old one is refused: "changed since you looked".

Details shows the stage's **Owner** and adds a **Developer** row when the task's assignee is someone else.

An open task's head is its title, with ⋯ and ✕; on a phone the crumb "General › To do ⌄" sits over the title, which
wraps to two lines, and Comments | Details are tabs under it. Details lists one fact a row: Owner, Requester, Stage (its
⌄ opens the stage sheet, which moves the task), Due, Sessions and Opened. **Done when** is what the task needs to leave
its stage: a checklist with a thin progress bar and its count ("0 of 1"), each row a circle (checked once met) and the
face of who must do it. The foot is the task's number and **Facts ›**.
A stage move keeps the task's rank. The owner changes at each stage; the assignee (who the task is for) does not, so
"my tasks" is `GET /api/v2/tasks?assignee=me` (`tico task list --assignee me`, `tico_task_list` with `assignee`), not
`owner=me`. An assignee that names nobody, or an empty one, answers 422.

The moves ([The moves](dev/pipelines-v3.md#the-moves)):

- **Forward.** The engine moves the task the moment everything is met.
- **Push past.** Forward with something unmet, with a reason. Anyone may, bots included.
- **Back.** To an earlier stage. Never refused.
- **Side.** Move a task into or out of a side stage by hand. Entry rules still apply.
- **Close.** From any stage. Never refused. Its open sub-tasks close with it. A bot gives a reason.
- **Reopen.** From Done or Closed back to a stage, with a note.
- **Reassign.** A new owner for this visit to the stage.
- **Move to another pipeline.** The same task, with its number, label, history, comments, files and links, into a
  stage of another pipeline (the first by default). See below.

A bot closes its own tasks, even one a person asked for; the person can reopen it. Another bot cannot close a task a
person asked for: it asks that person instead.

The stage panel says what a stage does, top to bottom:

- **When a task arrives**: the stage's **Share goal** (its Goal, below), then a line for each thing its **+** adds:
  **Skip if…** (a task skips the stage when the decision model says this is so; not on the first stage, nor on one
  something below keeps from being skipped), **Always skip** (a side stage, below), and at most one action as a task
  enters, **Queue PRs** (the linked PRs go to the merge queue) or **File into…** (a linked task is filed into another
  pipeline, and the stage waits on it). No line means the stage is never skipped.
- **When stuck**: below.
- **Move on when** (**Done when** on the last stage): one plain-English text the decision model judges before a task
  leaves. A stage has one; a save with a second is refused. Stages that had extra checks were upgraded with each one
  appended as a `- ` line of the first, unless that took the text past 1000 characters: then the stage keeps them
  and its panel asks for them to be folded in by hand.
- Under that text, a line for each thing its **+** adds: **Human approval** (a person OKs each task: a card in Needs
  you of the person the task falls to, who approves it or sends it back with notes; the panel names them when the
  stage's owner is a person), **PR merged** and **In a release**. A stage before one that queues PRs shows **No merge
  conflict**, locked. A stage tasks leave by hand shows **Moves on by hand**: nobody is woken there, no stall rule
  fires, and a task waits until someone moves it.

The pipeline panel's stage list shows each stage's worker as their face when one person or agent works it.

A side stage such as **Rejected** sits beside a main stage. Automatic moves skip it. Move a task there or back
without giving a reason. In a side stage, **Send back** returns the task to the last main stage it visited.
Reopening a task that ended in a side stage returns it there.

### Pipeline and stage Goal
A pipeline and each of its stages has a **Goal**: what it is for and what the agent should know there, up to 4000
characters, edited in the pipeline editor. A bot's first turn after its task enters a pipeline reads that pipeline's
Goal, and its first turn after the task enters a stage reads the stage's, in the turn's own message (never its
instructions, so a resumed session keeps its cached start). A later turn in the same session does not repeat them; a
fresh session, an edit to a Goal, or a compaction during the turn sends them again. When a Goal the session was given
becomes empty (or the task moves to a stage with none), the next turn says so in one line; a session never given one is
told nothing. A fallback's side session keeps its own record of what it holds, as the primary session does.

To check that a turn got them, read its run (`tico run list <bot>`): `notes_offered` names what Tico handed the turn
(`pipeline`, `stage`), and `notes_sent` what its prompt did with each (`given` in full, `held` because the session
already had it, `retracted`; held, then given back after a compaction during the turn, reads `given`). A goal control
or a typed command is offered none. A run export does not show them: it keeps only the message the turn answered, not
the prompt built around it.

Whoever may change the pipeline (the company's owner and Admins and the pipeline's Manager, a bot as well as a person,
and the person above a manager agent on the org chart) changes its Goal directly, with no approval step: in the stage
panel, or by adding a line to it as a note,
with why, since when and its evidence (`tico pipeline note add`, or its MCP tool), appended as a `- ` line at once and
kept, retired with the line "merged into Goal". Anyone else, bot or person, is refused the same way. Each note's history
names who changed it and why, so an agent's edit shows like a person's. Notes from before Goals took them were merged
the same way on upgrade; a Goal with no room for its notes kept them in force, read after the Goal, until someone edits
or retires them. Notes a bot had proposed were retired with the line "proposals removed".

### Moving a task to another pipeline

Task ⋯ › **Move to…** lists every pipeline's stages ("Backlog › On ice"); typing finds by each word ("back ice"). The
why is optional for a person; a bot always gives one. On a board, ⋯ › **Select** (or a shift-, ⌘- or Ctrl-click on a
card) picks tasks; **All in <stage>** picks a stage's, and **Move to…** moves them in one write, then says what moved
and what stayed and why ("Moved 214. 3 didn't move: 2 are in a bot's running turn, 1 you can't read"). Those that
stayed stay picked.

A stage's own ⋯, at the right of its column's header, works on the tasks the column shows (the search and filter
applied): **Move all to…** (this pipeline's stages, Done, then other pipelines'), **Close all** (Undo reopens them),
**Assign all to…**, **Snooze all…** and, for whoever may change the pipeline, **Edit stage**. Move all and Close all ask
first with the count ("Close 22 tasks?"). Each is one write that makes the single change on every task with the
caller's rights; a task that can't change stays, and the board says how many and why.

- It is a re-file, not a forward move: the old stage's unmet requirements don't hold it. Entering the new stage is a
  normal entry: its owner rule, stage rules and wake apply (a by-hand stage wakes nobody).
- The task keeps its label: D18450 stays D18450 on the Backlog board, and `D18450` still finds it. The prefix is the
  task's own, from the pipeline it was made in.
- Numbers are one sequence for the whole team. A task gets the next one when it is made in a pipeline with a prefix
  (General's is G). A new pipeline takes its prefix from its name (its first letter, else that letter and another, so
  no two live pipelines share one) unless its maker gives one; **Change prefix** in the pipeline's ⋯ menu changes it. A pipeline that gets a prefix later numbers the tasks it already holds, open, done and closed,
  oldest first, each with one history line ("Numbered when General got the prefix G"); a number never changes.
- The old stage's open asks are withdrawn, a snooze ends, and what the old stage did on entering is undone as a back
  move undoes it. Sub-tasks stay in their own pipelines, linked as they were.
- A Done or Closed task keeps its status by default. To reopen it, name a destination work stage and use an account
  with permission to reopen the task.
- A bot's move of a task another bot is working returns `task_turn_running`. A person can move the task while the turn runs.
  There is no undo: move it back the same way.
- Anyone who can read the task may move it, into any pipeline. A bot never lands a task past a person's OK, and only a
  person moves a task into a private pipeline (entering one makes it private and adds the pipeline's readers).
- The history reads "Ben moved it from Dev › Ideas to Backlog › On ice — why". The event is `task.moved` (from and
  to pipeline and stage, who, and the bulk move's id); the old stage's leaves and the new stage's enters fire on
  `task.step_changed`.

Removing a stage that holds open tasks asks where they go, in any pipeline: the save answers 409 `stage_has_tasks`
(the stages, and a suggested `move_to`) until it carries `move_tasks_to: {pipeline, stage}`. The tasks move first, then
the stage goes. Retiring a pipeline that holds open tasks takes the same `move_tasks_to` (a stage of another
pipeline) on `POST /api/v2/pipelines/{id}/retire`.

## Whose turn it is

What a task waits on is worked out, never stored. The first match is the line under the title; the task lists all of
them ([the ten states](dev/pipelines-v3.md#whose-turn-it-is-the-ten-states-of-an-open-task)):

1. Snoozed
2. A person's turn: an ask names them, or the task is theirs
3. Paused: it is a bot's turn but the bot can't run (paused, out of credit, quarantined, no computer, a sign-in or a
   worktree missing)
4. A bot's turn
5. Jev is checking
6. GitHub
7. Other tasks: it filed tasks that are still open
8. A full stage
9. A by-hand stage

An open task is never waiting on nothing. **Late** sits on top of any state once a timer stage rule on its stage
catches it (a company adds one; a stage has no expected time of its own). A person's own task is Late only after its due date.

<a id="asks-and-oks"></a>

## Questions, blocking work and approvals

For a question, @mention the person in the task thread. Their reply reaches you. A mention does not block work.
If the task cannot continue until someone acts, use **Add → Subtask**, choose its owner and describe what you need.
The parent waits until the subtasks finish. Check the outcome before continuing. Closing a subtask does not grant approval.

```sh
tico task comment <id> "@<person> Does Friday work?"
tico task file --parent <id> --owner <person> "Choose a launch date"
```

Existing asks stay open until resolved. Answer them in the Inbox or withdraw your own with
`tico task ask <id> --withdraw -m "why"`. Older clients can still use the legacy HTTP endpoint.

Something that leaves the company or spends money (send this email, publish this, spend this) waits on an OK bound to
exactly what the person was shown. The person OKs it from its preview, by their own click; an Assistant or a token
acting for them does not count. The OK is used once, for that content only. A change after the OK needs a new one. If
there is no task, Tico files one in General.

### Human approval

A stage's Human approval (the people-only OK the stage panel adds, with no words of its own) is not a Needs you card.
Once the rest of the stage is met (a Move on when… check is judged after it), the task's bot posts one comment on the
task's chat: "@<person> ready for your approval", with the stage's Move on when… text. The person is the one the OK
falls to. They answer with a normal comment. The decision model reads it once:

- Approve counts as their OK and the task moves on. The next stage's wake says who approved.
- Send back is their "no", with the reply as its notes, and the work goes back to the owner.
- Unsure or a failed call changes nothing, and the reply shows "Not counted as approval yet".

Only that person's posts after the ask, or a reply to the ask by someone who could answer the OK, are read. No other
comment is. A counted reply shows "Counted as approval" or "Sent back", with Undo for whoever wrote it. Undo opens the
OK again while the task is still in that stage. Once it has moved on, Undo moves nothing back and says so. A stage OK
with its own question, an ask added to one task, and an OK bound to what is spent, sent or published stay as they are.
An OK that was open before this has its comment posted on the next never-stuck pass. That pass skips a stage moved
by hand, so a ready Human approval left open there stays a Needs you card. Until a comment is posted (no bot
could write it), the OK stays in Needs you.

### Questions

A bot that needs one person's reply asks in a comment on the task's chat that @mentions them
(`tico task comment <id> "@<person> <question>"`). It reaches them in their Inbox, under Threads, until they reply or
mark it Done, and their Reply to it wakes the bot. A question is not an ask: the task does not wait on it, it is not in
Needs you, and the never-stuck ladder still chases the bot. A bot puts every question to a person in one comment,
numbered when there are several. Work that blocks it is a sub-task for that person
(`tico task file --parent <id> --owner <person> "<title>"`), not a question.

## Snooze

Snooze is the only hold. It sets a task aside until a date, or with no end. While snoozed, nothing wakes
or chases it, it is not Late, and it leaves Needs you.

```sh
tico task snooze <id> --until 2026-11-14 -m "vendor replies by Nov 14" --version N
tico task unsnooze <id>
```

A bare date is the start of that day, Pacific. A bot gives a reason and should give a date. A bot's snooze with no
date defaults to 7 days. A bot's snoozes are bounded by the `task.snooze` rate limit (20 a day, 60 a week) and a 30-day
maximum. For a reminder more than 30 days out, use the calendar. If another task must finish first, record the
dependency with `tico task relate <id> depends_on #N`. If you need a person's input, ask them in a comment. When a
snooze ends, the owner is woken once. Finishing or closing a task ends its snooze. `tico task list --snoozed only|all`
lists snoozed tasks.

On a pipeline's board a stage's snoozed tasks fold at the bottom of its column as **Snoozed N**; opened, each is a
quiet row with the day it wakes. On a phone a row swipes to Unsnooze.

### Product's Ideas

Product's Ideas is an ordinary stage. An idea that is not snoozed moves on to Spec by itself, oldest
first. A duplicate is merged by hand ([Merge](#merge)).

A bot filing a person's ask files it for them, from the message they asked in; the task is then the person's, and its history names the bot:

```sh
tico task create --pipeline product --owner bot:pm --title "Export to CSV" --for human:ana --from-message <message id>
```

It is refused unless that person sent the message and the bot can read its conversation.

## Finding a task by its number

Type a task's number in the Tasks search (`556`, `#556` or its label, `P556`) and that task is the first row, from any
pipeline and whether it is open, snoozed, done or closed, if you may read it. Enter opens it. A search with words in it
looks in the view on screen only. Bots and the CLI take `#556` wherever they take a task.

Search (⌘K) opens on All. On a computer, All puts the kinds that found something side by side: People first when a
teammate is found (an agent ahead of a person who matches as well), then the other kinds by their best match, and past
three kinds the rest stack in the third column. On a phone, All is one list, best match first, each row saying its
kind; a teammate found by name comes high and a finished task after an open one. A pill (People, Tasks, Comments,
Files, and any other kind found) shows that kind alone, open tasks then done and closed ones under a line; pressed again
it goes back to All. Enter opens the best match when the words are its whole title or its number, or a row picked with
the arrows; any other words open New task with them as its title. Ask Tico, at the foot, is the one way the words go to
Tico.

## Done, closed and reopen

`tico task done <id> -m "what was done"` says the work of this stage is finished. In General that makes the task Done.
Done never pushes past anything: if something is still missing, it is refused with what is missing and what you can do
next. Add `--dry-run` to check `task done`, `task move`, `task close`, `task snooze`, `task comment`, `thread post`,
or `message send`. It checks one text-only request with the words you plan to send. It leaves tasks and conversations as
they were, even when sending would open a new chat. Company rules can still run their usual metered checks.

Close takes a task out of the pipeline from any stage, with a reason from a bot. "Declined" is Closed with a reason.
Closing stops work still running on the task, with any command a finished turn on it left running, and closes its open sub-tasks. Done does not finish sub-tasks.

```sh
tico task done <id> -m "Sent the invoices" --version N
tico task close <id> -m "Not needed this quarter" --version N
tico task move <id> reopen -m "The export is wrong again" --version N
```

A reopen is a new visit to the stage: what the stage needs starts over and its owner is told. The **Undo** on an
approval card's Close is not: it gives back the visit the close ended, with the page attached and the OK still waiting
on the same person, and nobody is woken (`POST /api/v2/tasks/{id}/move` with `{"to": "reopen", "undo": true}`, no
why needed). The sub-tasks and hand-offs the close closed with it come back the same way, except one reopened
since. It works for whoever closed the task, within two minutes, while the close is still its newest move; otherwise
it is a plain reopen. A stage that queues PRs is entered again instead: the close took its PRs out of the queue.

The Undo of a Done works the same way, with the `version` the Done's move answered (`moved` and `version`: a move a
company rule held answers `held`, and one that changed nothing `moved: false`; neither has anything to undo). The task
gets back the visit, who held it and a snooze whose time has not come; what the Done pushed past is asked again, the
"Done:" line its requesters were told stays, and no webhook or automation hears the Undo. Anything else is
refused, never a plain reopen: someone else's Done, any other version (an edit since included), past two minutes, a
Done that also gave your OK, or one that reached past the task, then or since (the task that filed it moved on or was
woken, a dependent went on, a webhook or automation heard it, a Jira close-out or a Help
reply queued, a stage that queues PRs). A close's Undo needs no why either: a task it closed with it that can't get its
visit back is reopened with "Undid the close".

Done and Closed tasks are a pipeline's Done and Closed columns (and its Archived view). Nothing closes by itself.

A duplicate is closed by merging it into the task that stays ([Merge](#merge)):
its details move there first, and it is closed with "Archiving this one as a duplicate of #N; its details were added
there." Reopening it brings it back; what moved stays on the other task.

## When a bot stops early

A bot's run must leave its task done with the stage, asking a person, waiting on a task it filed, snoozed, closed, or
blocked on another task (depends_on; never a snooze). While its own pull request's checks run, the turn is GitHub's.
Anything else is "stopped early". The never-stuck check then wakes the bot again after 2 minutes, 15 minutes and 50
minutes (inside the hour its session stays cached); then its manager bot, three tries more. Then the ladder rests: the
task stays with its bot and nobody more is woken for it. A quiet timer rule that covers its stage (Support's reply-time
alerts, or a company's own) tells the pipeline's manager (one batched wake per manager). After three quiet days the
Quiet floor wakes a manager bot once (its own manager bot, else the pipeline's, else General Manager; a bot no manager
can take, General Manager included, is woken itself); then the task stays where it is. A stall never asks a person. Any
change to the task starts the count again. See
[The never-stuck check](dev/pipelines-v3.md#the-never-stuck-check).

Stall detection lives on each stage: its **When stuck** rules, one line each ("After 2 h quiet → Wake owner"), with a
rule's tag filter and question in its edit view. A rule watches stages: the panel adds one to its own stage, the
Rules page's form asks for a pipeline and a stage, and a new rule on a whole pipeline or the company is refused
(`POST /api/v2/monitors/{on}`, `POST /api/v2/stage-rules` and Improve's proposals), as is an edit that takes a rule off
its stages. One made before on a whole pipeline or the company is still read and applies to every stage it covers (the
stage's preview asks it after the stage's own rules, 20 in all, and the stage's list does not show it); it can still
be edited or retired. A new company or pipeline has none, except Support's reply-time alerts (made on each Support stage tasks don't leave by hand). Older default Stuck check copies are retired; any other whole-pipeline or company rules copied onto stages during upgrade remain editable and removable there, and a stage added later gets none of them.

A person hands a task back to its owner with **Try again**. Personal API tokens and Agent Ops acting for a person can
use `POST /api/v2/tasks/{id}/try-again`.

## Needs you

Needs you is the one list a person checks, and it holds only what someone asks of them: every open OK with their
name (a stage's Human approval is asked in the task's chat instead, above), and two things only they can fix before a task can move:
every Paused cause they can fix (one row per cause, not per task) and a private task that waits on someone being let
in. A task they own with nothing asked of them is in Tasks, not Needs you, and so is a task the never-stuck ladder could
take no further. An @ is not on Needs you, a bot's question included: it is in the Inbox's Threads until they reply. No chat, email or push goes to a person about a task.

So whatever needs a person to act asks them, and only bots write questions, never Tico. A bot that files a task for a
person (`tico task create --owner <person>`) assigns it to them and asks them the title as its question. Tico's own
notices to a person (an automation on hold, legal mail, a held webhook, a rule that asks for a person, a stopped bot)
are the person's task with Agent Ops' question on it. A reply reaches the bot and answers the question; the task stays
assigned, and in their Inbox, until it is done or reassigned.

`GET /api/v2/needs-you` returns the list, one row per task: a task with more than one wait on the person (two OKs,
say) is one row with each wait in `children`, each keeping its own id. With `?count=true`, `count` is the number of
rows and `flow_count` counts each task row once, plus each request. The count response gives `snooze_refresh_in_ms` for the next snoozed ask in server time, or null. The shell refreshes
the count and any open Needs you lists at that deadline and at least every five minutes.

The **Inbox** (`/inbox`) includes every open task and subtask assigned to you, even when someone else works the
current stage or the pipeline source is off. Inbox rules rank assignments alongside other items but cannot hide them.
A pending approval on the same task can stand in for its assignment card. After you resolve it, the task stays in
your Inbox while it remains open and assigned to you. You can snooze an assigned task until a time you pick, or archive
it: it stays open and yours on its board, and returns to your Inbox if it is given to you again or reopened. A new
message on its thread still reaches you.

The Inbox also shows Needs you, threads and mail. The next page loads as you near the end (a page that fails says
**Couldn't load more · Retry**). The head says where you are (**‹ 1 of N ›**); **Sources** lists what feeds it (Tasks &
Approvals, Team DMs & Threads, Email with the mailboxes connected), each with its count and a switch that leaves its
cards out on this computer (**Filtered by Sources · Show all** while one is off), and **Add source** opens Library ›
Tools. The sheet has no box of its own and its text is capped at chat's width (720px). A card's quiet top line says what
it is (a chip: Task, Email or Thread), where it stands (a task's stage, a mailbox) and when; under it the title, and on a
task a small ↗ beside the title opens the task. What a task asks is one block with the ask's amber line at its left:
who asks (their face and name, which opens their view), then the ask; the task's request shows once under it. The
sheet's foot is one row: what puts the card aside at its start, the card's own answers at its end; on a phone the row
sits at the thumb above the reply box, Snooze, Push back and Close as icons. An approval shows what it approves (an
email's subject and words, a rule, an action) with **Snooze**, **Push back** (changes asked in set words: not enough
context to act), **Request changes** (a note with optional files) and **Approve**. A document's approval is given where the document is read, so its card opens the task's tab
with the ask (**Review the document ↗**). A held write shows what was held and the rule it broke, with **Keep blocked**
and **Send anyway** (**Review** where it waits when its review task is not there); a request (access, a key, a key
proposal, a paused agent) is its own card; a task waiting on you to share it has **Snooze** and **Open task ↗**, where
its sharing is decided. Push back and a reply on an ask answer the version of
the page you were shown. Once the server takes an answer the card leaves and the next one shows; a refused one stays,
saying why. The box under any card replies: on an ask your words are the changes asked, on any other task a comment
(the task stays, and the next card shows; one a company rule holds says **Held**), on a thread a reply that reads the
thread up to it, on a letter a reply that marks it read; Undo brings a read card back, never takes the reply back. The
head's **⋯** opens **Snoozed** (each card with **Unsnooze**), **Hidden** and **All threads** (every thread, newest
first, the deck's keys off while it shows); a narrowed view says so, with **Back to Inbox**.

**Tasks** (`/tasks`) opens the pipeline opened last, else General, else the first pipeline; All tasks only when you
see no pipeline. The crumb switches lists: **All tasks** (`/tasks/all`: every open task you may read, grouped by pipeline in
the pipelines' order, a page at a time), each pipeline, and **Roadmap**. A pipeline's head is its name (the switcher),
**Find**, **Filter** (its first choice **For you**: what waits on you), **+** and **⋯**; on a phone Find is an icon that
brings the field up. There are no tabs: the columns are the board. A card is one line (title, face, date), its title
wrapping only when long; its state is a mark, never words: the amber dot where it waits on you, the pause sign where it
is paused or stopped, a ring on the owner's face while an agent works on it now. Queued shows nothing. Under a pointer
a card shows **Snooze** (until tomorrow 8:00) and **Done**, each busy until the server answers; a touch screen swipes
and long-presses instead. A column shows its first cards, then a quiet **N more**. An empty stage stays a thin column
in lighter type. Each stage's snoozed tasks fold under its cards (**Snoozed N**). **Done** and **Closed** (Closed only
while it holds one) are thin quiet columns at the far right, after a rule, each with its count; each opens like a
stage, and each stays when the pipeline has nothing open. On a phone the stages stack as rows that open on tap, the open one showing its cards then its Snoozed, with
Done and Closed last. The list view has the same order: stages, each with its Snoozed, then Done and Closed. Old
addresses `?pill=snoozed|done|closed` and `?stage=<id>` open what they named (every stage's Snoozed, that column, that
stage unfolded), then leave the address. A task opened from the Inbox has the Inbox (Needs you's rows, title only, in the same order) as the list
beside it; once you approve and nothing else on it waits on you, the next task in that order opens, whatever its
pipeline. One opened from a board, a search or a link stays open once answered.

Old addresses still open: `/tasks?pill=for-you`, `/needs-you` and `/flow` open the Inbox, `/tasks?pill=snoozed` its
Snoozed, `?pill=thread` the last list, `/threads` the Inbox's **All threads**, `/inbox?lane=tasks|threads|mail` the
feed narrowed to one kind, and
`/flow/<n>` the task. A snooze or Unsnooze is your Inbox mark (`PUT /api/v2/inbox/marks`); an ask returns when its
snooze ends, or sooner if you choose Unsnooze. Task changes follow the usual permissions.

The Dot means one thing everywhere: Needs you names the task. A board's cards and column counts, the list beside a
task, a task's own status line, Roadmap, Tags, a teammate's tasks, the Company floor's stage and Tico's tracker all read
the same set (a paused agent's row names each of its tasks). A task that is your turn with nothing asked of you has no
Dot.

Your team's open work that anyone may pick up (public Support tasks with no assignee, or one who is off) is available via `GET /api/v2/tasks?status=open&claimable=true`, `tico task list --status open
--claimable`, or `tico_task_list` with `claimable: true` and `status: ["open"]`.
Needs you reads group names separately from Contacts for the entity IDs on its pages. Use `POST /api/v2/entities/names`
with up to 100 IDs in `ids`, `tico contacts names <id>...`, or `tico_contacts_names` with `ids`.
Each call checks the caller's current access. Changes to availability refresh open claimable lists.

Flow no longer suggests rules at All done. Rules people added there before keep binding their page check: Jev still
asks each of the next page judged at that check, as one more yes/no part beside the check's own. To add a rule now,
edit the stage. A bot that has been corrected on the same thing several times asks you whether to make it a standing
rule (`skills/add-to-flow/SKILL.md`).

**Questions from your bots.** A bot that follows `skills/add-to-flow/SKILL.md` reads what is written down first and
asks only what would change what it does next: at most three, each its own task with one question to you in a comment
that @mentions you, so they arrive in your Inbox as they are filed. Asking nothing is a good result. A new bot's setup
asks its owner this way ([Onboarding](onboarding.md)), and for a day it may ask the person it was set up for even when
they are not its manager ([Reach](reach.md)); a bot that uses the skill unprompted asks its own supervisor. A
supervisor bot answers only from a recorded rule or decision, citing it, and otherwise passes the question up as asked.
When the answer comes, the bot updates what it owns first, then remembers it (`memory/decisions.md` or its learnings), and closes the question's task.

## Sub-tasks

A task waits on the tasks it files. File one with `tico task file --parent <id> "title"` (yours unless `--owner`), or
`tico task create --parent <id> ...`. The parent is set when the task is filed; a person can also put a task under
another afterwards, from its "Part of" field. Sub-tasks nest at
most 5 deep. When the last one ends, the parent's owner is woken once with how each ended. Closing a parent closes its
open sub-tasks. A deleted sub-task counts as Closed for whatever waits on it.

```sh
tico task file --parent <id> --owner engineer "Build the service"
tico task tree <id>
```

`GET /api/v2/tasks/{id}/tree` returns the nested sub-tasks.

### A sub-task on a check model

A bot can have another model look at its work without a second bot:

```sh
tico task child <parent-id> --check-model antigravity --role review --title "Review PR 655" --body "https://github.com/..."
tico task child <parent-id> --check-model codex:gpt-6.2-sol --title "Check the migration plan" --body "..."
```

`--check-model` takes a runtime or `runtime:model`. With no value it takes the company's check model (Settings >
Providers), from a provider other than the parent's authors when one can run it. The sub-task is the filing bot's own.
Only the runtime, model, harness and effort change: the bot's repository, tools and credentials stay its own. The API
takes `check_model` and `check_role` on task create.

## Merge

Merging folds one task into another; the app has no Merge yet, so it is done through the API below. On the Tasks
board, dragging a card only moves it between stages. Only a person who can change both tasks can merge them; bots
cannot. The task merged into stays. In one change (if any part is refused, nothing changes):

| Part of the merged task | After the merge |
|---|---|
| First message, files and pages | Added to the kept task under "From #N", with its title. Files and pages are linked, not copied |
| Open sub-tasks | Move under the kept task, before the close, so they stay open |
| Comments | Stay on the merged task. The kept task's note says how many |
| Open asks and OKs | End with it. The kept task's note lists each one, so its owner can ask again |
| Requesters | Added to the kept task, so they hear when it is done |
| Labels and related links | Added to the kept task. Its own stage, due date and pipeline stay; the other's due date is in the note |
| The task itself | Closed with "Archiving this one as a duplicate of #N; its details were added there.", related as `duplicate_of` |

A note on the kept task lists what came in. When its owner is a bot, the bot is woken once to fold in what is relevant;
a person is not woken. When the two owners differ, Merge asks who keeps the task; by default its own owner does, and
choosing the other is a reassign with the usual checks. A merge or a new parent is refused, saying why, when it would
make a loop, nest past 5 levels, or (for a merge) join a private task with a company one, lose an open pull request
or cross pipelines. A new parent may be private when the task is not, or the other way round: privacy does not spread.

`GET /api/v2/tasks/{id}/merge?into=<other id>` returns both tasks, why each choice cannot be done (null when it can)
and what a merge would move. `POST /api/v2/tasks/{id}/merge` takes `{"into": "<other id>", "owner": "<optional>"}`;
`POST /api/v2/tasks/{id}/parent` takes `{"parent": "<other id>"}`. Both are for people only.

## Related tasks

A relation is a note between two tasks. A task never waits on one, except an order in Merge.
Anyone who can read both tasks, an agent too, can add `related`, `duplicate_of` or `follow_up`, and take off one they
added. An order is set by whoever can change the later task. Taking off someone else's link needs the right to change
both tasks.

| Kind | Means |
|---|---|
| `related` | they belong together |
| `duplicate_of` | the task duplicates the other |
| `follow_up` | the task was split off or followed up from the other |
| `after` | the task merges after the other: in Merge its PRs are not queued until the other has merged |

```sh
tico task relate <id> <other-id>                     # related
tico task relate <id> <other-id> --kind duplicate_of
tico task relate <id> <other-id> --remove
tico task after <id> <other-id>                      # merges after it; --remove takes it off
tico task file "title" --parent <id> --after <other-id>
```

An order is for two tasks that change the same lines: they build and are reviewed side by side, and Merge queues the
later one only once the earlier one has merged ([Pipelines](dev/pipelines-v3.md), "GitHub", Merge). Both pages show it,
"After #40 · Merge" and "Before #42", read-only.

The API is `POST /api/v2/tasks/{id}/relations` with `{"task": "<other id>", "kind": "...", "remove": false}`. In SQL
they are the `task_relations` table ([Hub SQL](dev/hub-sql.md)).

## Links and pull requests

Attach PRs, issues and documents with `tico task link <id> <url>`, or `GET/POST /api/v2/tasks/{id}/links` and
`DELETE /api/v2/tasks/{id}/links/{link_id}`. A PR link shows its checks, mergeability and review state. In General a
linked PR is information: opening, merging or closing it does not move the task. `--wake-once` on a PR link wakes the
task once when the PR's checks finish, a review approves or asks for changes, or a release ships it.

## Conversation

Every task has its own thread, and its comments are a log: a plain comment wakes and notifies nobody, not even the
agent holding the task. A question is answered by a Reply to its own comment. A comment reaches only whom it addresses:

- **@someone**: a person is notified; an agent is woken in its own session, and its answer shows as a reply under the
  comment.
- **Reply** (`in_reply_to` in `POST /api/v2/tasks/{id}/comments`, `tico task comment <id> "..." --reply-to <comment>`):
  a person's Reply reaches the comment's author as an @mention would, with nothing added to the text. In the app every
  message has ↩ beside its time, and a reply shows in time order with a one-line quote of what it answers. A bot's
  reply to a bot waits for that bot's next turn unless what it answers asked for an answer (needs-action, or a wait).
- **A session message** (`to: <agent>`, `--to <agent>`): a message in that agent's session, which wakes it. Only
  someone who may direct the task sends one (`can_direct` on the task read); `to` must be an active agent you may see
  that can read the task, and goes without `public`, `goal` or `in_reply_to`. The app’s session composer can attach
  files with or without text. API clients can send the same message as multipart to
  `POST /api/v2/uploads/tasks/{id}/comments` with `to`, `files`, and optional `text`.

Each agent on a task has its own **session view**: its messages in the task's one thread (its runs' replies, its stage
wakes and the messages written to it, stamped `session_agent_id`) and those that @mention it. The task read lists them
in `sessions` (`[{agent, last_seq}]`, the holder first); `GET /api/v2/threads/{thread}/timeline?session=<agent>` and
`GET /api/v2/tasks/{id}/comments?session=<agent>` read one, `comments=true` reads the comments (unstamped messages, with
each agent's answer to one), and `GET /api/v2/tasks/{id}/execution?agent=<agent>` is that agent's run. An agent's turn
reads the comments and its own session, never another agent's. Old messages are comments.

The app's **Comments** tab reads the whole thread (no view): the comments and every agent's session as one
conversation, each message through the same per-message check as any read, so one the reader may not read is a quiet
hidden row. What waits on you shows where it was asked: each approval, email to send or rule's hold as a row of its
own. The comment box shows whom it writes to as a chip, removed with ×: the newest comment that asks you, while you
have not posted since ("↩ QA: Which DSN should…", sent as a Reply to it), else @ the task's owner, else its assignee,
never you, else nothing. ↩ on a message aims the box there, and Request changes on an approval opens a box of its own
for the note (the comment's words and files wait under it). To show what needs fixing, use the paperclip or paste a
screenshot. Remove a file with × before sending. The files appear with the feedback in Comments and are visible to
people and agents who can read the task. A file with the same name as the one under review leaves that original alone.
With the chip removed the comment is plain. Where the box
was aimed is kept with its draft. The
task's history shows as quiet lines among the messages (a stage move from where to where and by whom, "by Tico" when it
moved on by itself; done, closed, reopened, a handoff, an approval given) and an agent's files, links and sub-tasks
between two messages as one bundle that opens in place, only for the time the loaded messages cover. Under a move, why:
its note, the stages it skipped and the rule that let it, and what the stage asked that was met. Snoozes and edits stay
silent. The head shows who is on the task as small faces (requester, owner, assignee, whom it waits on), each once, its
roles on hover. A link with `?ask=<id>` lands on that ask while it waits,
and `#msg-<id>` on that message.

How a comment reaches the agents it addresses says how it arrives
([Steer, queue or defer](using-tico.md#steer-queue-or-defer)):

```sh
tico task comment <id> "@build use the August numbers." --steer
tico task comment <id> "For later." --to build --defer 4h
```

[Reach someone](connect-an-agent.md#reach-someone-mentions-replies-and-sessions) shows each way in the API, MCP and CLI.

When an agent finishes its stage, its done note is one comment on the task. If the run already posted in the
conversation that started it, Tico keeps the final text on the run and skips the automatic reply in that conversation.
When the task is done or closed, each person who asked for it and can still read it gets one line saying so, once per
completion.

A comment is talk. It is not progress: a bot that only comments has still stopped early.

## Choosing the model a task runs on

A bot's task runs on the bot's task model. A task can name its own model, effort and harness instead: **Runs on** in
the task window, `tico task create --model <id> --effort <effort> --harness <harness>`, `tico task model <id> <model>`,
or `tico task model <id> --clear`. `POST /api/v2/tasks/{id}/model` does the same (`{"model": null}` clears it). Whoever
may change the bot's model may change a task's model; a bot never does. A task that changes owner loses its own model.

A task can also keep its own **Compact** window, where its conversation compacts: one of the twelve sizes from 100K to
1M, offered only up to what its model holds, or **Same as bot**. It goes with the model as `compact_at` (in
`POST /api/v2/tasks` and `POST /api/v2/tasks/{id}/model`), or alone, which keeps the bot's model and resumes the task's
session; `{"compact_at": null}` puts it back to the bot's. A bot's fallback keeps one the same way; on Same as bot it
takes the bot's window, lowered to fit the fallback model.

## Changing many tasks at once

Select tasks in a list to move, reassign, tag or close them at once. The change goes to the server once, as
`POST /api/v2/task-bulk` with a `filter` (the filters of `GET /api/v2/tasks`, or `ids`, up to 100), an `action`
(`move` with `to`, `owner` with `owner`, `tags` with `add` and `remove`, or `close`), an optional `why` and `dry_run`.
People only. Each task is changed by the same call a single change makes, with the caller's own rights; a task the
caller may not change is skipped with the reason. One call changes at most 200 tasks.

## People on a task by role

Besides its owner, a task can list people or bots under a **role**, a short name the team chooses (`developer`,
`reviewer`). A role has no meaning or rights in Tico and reaches nobody. Task create and update take
`"roles": {"reviewer": ["human:charlie"]}` (each role named replaces its people, `[]` clears one).
`tico task list --member me [--role reviewer]` lists the tasks you are on. In SQL they are the `task_roles` table.

## Who a task falls to

When no agent can take a task further, or an OK or a page names nobody, it falls to a person: the one the never-stuck
ladder already brought it to, else its holder when that is a person, else its **assignee** when that is a person (who
it is for, whoever holds this stage), else its pipeline's Manager when a person, else the first person above its
Manager on the org chart, else the company's owner. Anyone who left, cannot sign in or cannot read a private task is
passed over. So a review stage a person holds asks that person, and a stage an agent holds asks the person assignee;
the agent's wake names them, and it may ask them on the task (a comment that @mentions them, or a stage ask) unless an agent named them assignee
(or, with no change of assignee on record, an agent filed the task).
A change of assignee moves both people's Needs you.

A task used to name a **Human** for this; the assignee does that now. Each task's Human became its assignee where it
was a company task with none, and otherwise its `human` role (a label, see above). Until the upgrade floor passes this
release, `"human"` on task create and update (the API and the MCP tools) sets only that role, a person who can
already read the task; `""` or null takes it off. Sent with `roles.human` too, both must name the same people (else
422). A task deleted before the upgrade gets the same move when it is restored. The task no longer carries `human_id`.

## Files

Attach a file to the task so anyone who can read the task can open it. Uploading the same name on the same task adds a
new version; `--replaces <file id>` (MCP `replaces`) makes an upload the next version of that file whatever its name, and
brings it back if it was archived. It keeps the file's type, never takes a page (`tico page publish` versions pages), and
leaves an attachment that other tasks share. Each version records who uploaded it, when, its size and type, and an optional note;
older versions stay behind the file's version menu.

```sh
tico task attach <id> report.md --note "Revised introduction"
tico task attach <id> letter-final.md --replaces <file id>
tico task comment <id> "Choose a draft" --attach draft-a.md --attach draft-b.md
tico task comment <id> "The export" --file <file-id>@1
```

`POST /api/v2/tasks/{id}/files` takes `name`, `text` or `content_base64`, `note` and `replaces`. `GET /api/v2/tasks/{id}/files`
lists them with their versions. The task's **Files** strip shows each file at its newest version; a comment's pictures
and pages show under it ([Visuals](visuals.md#in-a-chat-or-task-conversation)). Archived files and pages leave the
task's tabs for the **Archive (N)** menu at the end of the tab row, where each still opens.

### Attach a page to a page requirement

```sh
tico task attach <id> page:<file id>[@<version>] --req "Spec page" --version N \
  --changed "Sources on every evidence row" --changed "Cut the repeated second section" \
  --answered "Sources on the evidence table: done, each row links its query" \
  --answered "Phone picture: not done, it needs a person's phone"
```

`POST /api/v2/tasks/{id}/pages` takes `requirement`, `page`, `version`, and three optional fields:
`note` (up to 2,000 characters), `changed` (up to 15 bullets of 500 characters each, with newlines converted to
spaces), and `answered` (up to 12 entries of 1,000 characters each). Describe what you did about each review point. The optional
`"<point>: done|not done, <why>"` format records a status for that point. The MCP tool
`tico_task_attach` takes the same fields. The decision view shows them on the next OK of the page.

`GET /api/v2/tasks/{id}/asks/{requirement id}/rounds` lists every version attached to that page requirement, oldest
first: when and by whom, the note, `changed` and `answered` given with it, Jev's verdict and reason (no p-value), and
each OK or send back given while it counted.

## Followers

Nobody follows a task: its comments are a log (see [Conversation](#conversation)). Until the upgrade floor passes the
release that made it so, older clients keep working: `follow` on create is accepted and ignored, `GET
/api/v2/tasks/{id}/followers` lists nobody, and following or unfollowing answers and changes nothing.

## Company and private tasks

A new task is readable by the company's people and bots. Reading does not give the right to change it.

Turn on **Private** to limit reads to the requester, the owner, a person assignee, its readers and the managers of any
bot on it (not of an agent assignee). Access through the org chart is only for people acting directly, signed in as
themselves: a bot that manages another bot does not read its private tasks, nor does an agent acting for a person gain
them this way. The human requester can make it company-visible again. For a bot's request,
a company Owner or Admin who can already read the task can do this directly. Tasks in private pipelines stay private.
Reassigning a private task takes access from the old owner unless they still read it through another role or the reader
list. When the assigner can manage readers, the assigned bot goes on that list at creation or handoff. Bots that hold
a stage temporarily, such as a reviewer, can read the task for the duration of that stage.

### Who can see a private task

A private task is seen by its requester, its owner, its assignee when that is a person, and its **readers**: people,
bots and groups listed on it. A group names everyone in it, read at each check. Someone who loses read (another
assignee or owner, a reader taken off) no longer reaches it or is reached on it.

- The task's **Who can see** row shows them; × takes a reader off and + adds one.
- Anyone who may change the task changes its readers. A bot adds only people and bots within its reach. Only a person
  adds a group.
- `tico task create --private --share-with X` (or `--reader X`); `tico task readers list|add|remove <id> [X ...]`.
- API: `GET /api/v2/tasks/{id}/readers`; `POST` with `{"add": [...], "remove": [...]}`; `PUT` with
  `{"readers": [...]}`. A task lists at most 50 readers. `shared_with` is the same list by its newer name: the task's
  read and the `/readers` answers carry both, and create and `PUT` take either (both, naming different people, is
  refused). Adding or replacing readers on a company task succeeds with the note `company task: visible to all` and
  leaves the reader list empty.
- A reader reads that task only: not the task above it or its other sub-tasks.
- A private task stuck because the next stage's owner or someone it asks can't see it says so on its person's Needs
  you card, naming everyone shut out ("Stuck in Build: Reviewer 1 can't see this task"), with **Let Reviewer 1 see
  it**: one press adds exactly them as readers and moves the task on (`POST /api/v2/tasks/{id}/move` with
  `{"to": "next", "let_see": ["<actor>", ...]}`, the list the task's `turn.share` gives; refused, adding nobody, when
  it now waits on someone else). A bot is never told how to share it: its refusal names the person to ask.

### Work on a private task

A run on a private task can do everything a run on a public task can: use the browser, draft and send mail, publish
pages, post in other threads, write rules and file tasks. Privacy stays on the reading side: the private task, its
chat and files are seen only by its readers, wherever they are listed. A mail send that needs an OK still asks it, on
a private task of its own, of the inbox's approver alone.

- Privacy does not spread. Whoever files a task, a person or a bot, chooses: `--private` (`"private": true`) or
  `--public` (`"private": false`). A task filed with no choice is not private, even when a private task's run files
  it or it is a sub-task of a private task; the private parent stays hidden. It is private with no choice only when
  the filer's or its owner's template keeps tasks private (a General Counsel's, the Rules Owner's), when it goes in a
  private pipeline, or when it comes from a narrower audience (a DM or a thread that isn't company-wide, a meeting
  that isn't the team's). A bot's `--public` never publishes past its template's private default. A copy of private
  words stays private: a stage's handoff from a private task, and Agent Ops' task quoting a private task's comment,
  are private. So is a task the Assistant hands a helper, which quotes your own Assistant chat. Edits don't spread either: making a task private, or giving it to a bot that keeps its tasks private,
  leaves the tasks under it as they are, and a sub-task of a private task can be published.
- A private sub-task for a person under a private task with no person on it, filed by its owning bot, makes the first
  such person a reader of that task only. Anyone after that gets the sub-task alone. A company-visible sub-task makes
  nobody a reader.

`POST /api/v2/tasks/dry-run` makes the same checks as a create and writes nothing.

## Editing and deleting comments

Whoever wrote a comment, a person or a bot, can change its text or delete it, signed in as themselves. Nobody else
can. Only plain comments change; an ask, an answer or a notice does not. Neither an edit nor a delete wakes anyone.
A deleted comment leaves a tombstone with its text cleared.

```sh
tico task comment-edit <id> <comment-id> "Use the August numbers."
tico task comment-delete <id> <comment-id>
```

When an @ you wrote was answered somewhere else, such as a reply on the pull request, withdraw it instead of deleting
the comment. The comment stays, marked withdrawn, and leaves the Inbox of everyone it named. Only its author can. A new
@ or message raises the thread again as usual. The chat offers the same on your own message as **Withdraw @**.

```sh
tico task comment-withdraw <id> <comment-id>
```

## Deleting tasks made by mistake

Closing keeps a task as history. A task made by mistake, such as a duplicate, can be deleted instead: by its human
requester, or by anyone who may move any task. Bots close tasks; they never delete one.

```sh
tico task delete <id>
tico task deleted              # deleted tasks you may restore, newest first
tico task restore <id>
```

`POST /api/v2/tasks/{id}/delete`, `GET /api/v2/deleted-tasks` and `POST /api/v2/tasks/{id}/restore` do the same.
Deleting moves the task to the trash with its thread, links, labels and relations; it leaves every list and every
bot's context at once, and keeps its number. A restore puts it back open on a new visit to the stage it was in (the
first stage if that one is gone), or Done or Closed as it ended. Its old asks and wakes are not replayed. A task
that had no number gets the next one if its pipeline has a prefix.

To delete many at once, such as a bulk import run twice, the owner runs the offline command on the server after a
snapshot:

```sh
python -m backend.manage delete-tasks /data/hub.sqlite --ids-file ids.txt          # lists what would go
python -m backend.manage delete-tasks /data/hub.sqlite --ids-file ids.txt --apply  # moves them to the trash
python -m backend.manage restore-tasks /data/hub.sqlite --ids-file ids.txt         # puts them back
python -m backend.manage purge-deleted-tasks /data/hub.sqlite --older-than-days 30 --apply  # removes for good
```

## Requesters

A task's requesters are who asked for it, teammates and outside contacts. They show in its Facts panel and are
internal: `GET`/`POST /api/v2/tasks/{id}/requesters`, `POST .../requesters/{requester_id}` (partial update: omitted
fields keep their current values, and an empty update is rejected) and `POST .../requesters/{requester_id}/delete`,
and `tico task requesters`, `tico task requester-save`, `tico task requester-remove`. Lists are paged and never return
tokens. Teammate status comes from a verified actor, never from an email claim.

The public roadmap, its pages under `/public/roadmaps/{label}`, its settings and its visitor routes, is removed, but
for one: `DELETE /public/roadmaps/{label}/tasks/{id}/requesters/{token}` still removes an outside requester's details
with no sign-in, so the token handed back when they were recorded always takes them back, from a task in the trash
too. Tokens are bound to one task; an unknown or spent token gets 404. The old `/roadmap` address opens Tasks.

## CLI and MCP

MCP tools mirror the commands one for one (`tico task move` is `tico_task_move`). `--version` is the version you were
last shown: `tico task show`, a list row and every wake print it. Without one a bot's command is refused: "Run `tico task
show <id>` first."

```text
tico task show <id>
tico task done <id> -m "what was done" --version N
tico task move <id> next|<stage>|done|closed|reopen -m "why" --version N
tico task move <id> --to "Backlog/On ice" -m "why" --version N    # another pipeline (its first stage without /Stage)
tico task move --from "Dev/Ideas" --to "Backlog/On ice" -m "why"  # every open task in a stage
tico task move --from "Dev/Ideas" closed -m "why"                 # close (or move inside its pipeline) a stage's tasks
tico task reassign --from "Dev/Ideas" <owner>                      # a person's: every open task in a stage
tico task snooze --from "Dev/Ideas" [--until date]                 # a person's: every open task in a stage
tico task close <id> -m "why" --version N
tico task reassign <id> <owner> -m "why" --version N
tico task ask <id> --to <person> "line" --for <kind>:<id> --content '<json>' --version N
tico task ask <id> --withdraw                   # your open OK
tico task comment <id> "@<person> <question>"   # a question: their Reply wakes you
tico task answer <id> <requirement> ok|no [-m "note"] --version N
tico task give <id> <requirement> --to <person> --version N
tico task file --parent <id> [--pipeline general] [--owner X] "title"
tico task snooze <id> [--until date] -m "why" --version N
tico task create --owner X --title "..." [--pipeline general] [--parent <id>]
tico task update <id> [--title] [--due] [--label] [--goal] [--entity REF] --version N
tico task list [--status open|done|closed] [--owner X] [--assignee X|me] [--snoozed only|all] [--entity REF]
```

A task may name the Contacts entity it is for (`entity`: an id, email or domain you can see; `""` takes it off). It shows
as `entity_id`, `GET /api/v2/tasks?entity=` lists a relationship's tasks (one you cannot see lists none), and a merge of
the entity moves its tasks to the kept one until unmerge.

`tico task show` prints the version; pipeline, stage and owner; whose turn it is; what the stage needs to leave, met or
not; the next stage; and the task that filed it. A refusal prints what is missing and the commands allowed next. A
refusal never counts toward a bot's quarantine.

## API

| Route | Body | Does |
|---|---|---|
| `POST /api/v2/tasks` | `title, message, owner, pipeline?, parent?, due?, labels?, private?, entity?` | create |
| `GET /api/v2/tasks/{id}` | | the task, full |
| `GET /api/v2/tasks` | | brief rows |
| `POST /api/v2/tasks/{id}` | `version` + fields | field edits only |
| `POST /api/v2/tasks/{id}/done` | `note?, version` | the work of this stage is finished |
| `POST /api/v2/tasks/{id}/move` | `to, why?, version` | forward, push past, back, done, close, reopen |
| `POST /api/v2/tasks/{id}/move` | `to_pipeline, to?, why?, version` | to another pipeline |
| `POST /api/v2/tasks/move` | `ids` or `from: {pipeline, stage}`, `to_pipeline?, to?, why?, undo?` | many: to another pipeline, or (`to` alone) each in its own: `{batch_id, moved, skipped: [{id?, code, reason}]}`, at most 500 |
| `POST /api/v2/tasks/owner` | `ids` or `from`, `owner, why?` | reassign many; a person's: `{batch_id, changed, unchanged, skipped}` |
| `POST /api/v2/tasks/snooze` | `ids` or `from`, `until?, why?` | snooze many; a person's: as above |
| `POST /api/v2/tasks/{id}/owner` | `owner, why?, version` | reassign |
| `POST /api/v2/tasks/{id}/snooze` | `until?, why?, version` | snooze |
| `POST /api/v2/tasks/{id}/unsnooze` | `why?` | unsnooze |
| `POST /api/v2/tasks/{id}/try-again` | `why?` | a person hands a task back to its owner |
| `POST /api/v2/tasks/{id}/asks` | `to, line, kind?, show?, version` | ask a person |
| `DELETE /api/v2/tasks/{id}/asks/{requirement_id}` | `why?` | withdraw |
| `POST /api/v2/tasks/{id}/asks/{requirement_id}/answer` | `value, note?, version` | ok or no |
| `POST /api/v2/uploads/tasks/{id}/asks/{requirement_id}/answer` | multipart `value=no`, `note`, repeated `files`, `page_version?`, `visit_id?` | a person requests changes with files |
| `POST /api/v2/tasks/{id}/asks/{requirement_id}/give` | `to, version` | give it to another person |
| `POST /api/v2/answers/{id}/undo` | | take an answer back |
| `POST /api/v2/task-bulk` | `filter, action, ...` | people only |
| `GET /api/v2/needs-you` | | Needs you |
| `GET /api/v2/pipelines`, `GET/POST /api/v2/pipelines/{id}`, `POST /api/v2/pipelines/{id}/retire` | | settings |

`to` is `next`, `done`, `closed`, `reopen`, or a stage's id or name. A refusal is 409 with `{"error": <rule>,
"detail": <one line>, "missing": [...], "next": [...], "version": <current>}`.

An OK bound to what was shown has its own routes: `GET /api/v2/oks/{requirement_id}` (the preview, with the
`shown_hash` to send back), `POST /api/v2/tasks/{id}/asks/{requirement_id}/ok` (`shown_hash`; the person's own click, or their
personal token: `tico task review`, then `tico task approve --shown`),
`POST /api/v2/tasks/{id}/oks` (a bot asks: `to, line, subject, content, show?, version`) and
`POST /api/v2/oks/{requirement_id}/use` (`subject, content, note?`; once, just before the act).

The task as JSON, field by field, is in [the cut-over plan](dev/pipelines-v3-cutover.md#the-task-as-json).
