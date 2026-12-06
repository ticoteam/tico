# Tasks

Every task sits in a pipeline, at one stage, with one owner, and always says whose turn it is. One function moves
tasks, one read says what a task waits on, and a check every 10 seconds makes sure someone is on it. The full design
is the spec, [Pipelines v3](dev/pipelines-v3.md). This page is the short version and the commands.

## Pipelines and stages

A pipeline is a line of stages with a name, a one-line goal and a manager bot. It ends in two built-in stages, Done
and Closed. A stage has a name, an owner, what a task needs to leave it and an optional limit.

A new company has one pipeline, **General**, managed by the General Manager bot:

- **To do.** Owner: the task's assignee. To leave: the owner says done. No limit. Expected time: 1 day for a bot.
- **Done.** When the owner says done, it is Done. Nobody checks it. It can be reopened with a note.

A task with no assignee wakes the General Manager to pick one. Other pipelines come later
([Software factory](software-factory.md)).

A task's status is `open`, `done` or `closed`. Nothing else is stored about where it is: its pipeline, its stage and
its owner, all changed only by the engine. Every change raises the task's `version`. A bot's command carries the version
it was last shown, and a move made against an old one is refused: "changed since you looked".

Details shows the stage's **Owner** and adds a **Developer** row when the task's assignee is someone else.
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

- **When a task arrives**: at most one action as a task enters, **Queue PRs** (the linked PRs go to the merge queue)
  or **File into…** (a linked task is filed into another pipeline, and the stage waits on it).
- **Move on when…** (**Done when…** on the last stage): one plain-English text the decision model judges before a task
  leaves. A stage has one; a save with a second is refused. Stages that had extra checks were upgraded with each one
  appended as a `- ` line of the first, unless that took the text past 1000 characters: then the stage keeps them
  and its panel asks for them to be folded in by hand.
- Its gates, from **Add gate**: **Human approval** (a person OKs each task: a card in Needs you of the person the task
  falls to, who approves it or sends it back with notes; the panel names them when the stage's owner is a person),
  **PR merged** and **In a release**. A stage tasks leave by hand shows **Moves on by hand**: nobody is woken there,
  no stall rule fires, and a task waits until someone moves it.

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

Whoever may change the pipeline (the company's owner and Admins, the pipeline's owner and its manager, a bot as well
as a person) changes its Goal directly, with no approval step: in the stage panel, or by adding a line to it as a note,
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
- A Done or Closed task lands in the new pipeline's Done or Closed, never reopened.
- Refused, and listed in a move of many: a task whose bot is mid-turn (`task_turn_running`), or one the mover can't read.
  There is no undo: move it back the same way.
- Anyone who can read the task may move it, into any pipeline. A bot never lands a task past a person's OK, and only a
  person moves a task into a private pipeline (entering one makes it private and adds the pipeline's readers).
- The history reads "Steven moved it from Dev › Ideas to Backlog › On ice — why". The event is `task.moved` (from and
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

## Asks and OKs

An ask is an OK: a requirement with a person's name on it, added to one task for this visit to its stage. The task does
not leave the stage until it is answered, withdrawn or pushed past. The person approves, or sends it back with notes,
and the notes go to the bot word for word. A question is not an ask: a bot asks it in chat, with a ❓ (below).

```sh
tico task ask <id> --to <person> --kind ok "Approve the launch post" --show page:12 --version N
tico task ask <id> --withdraw -m "why"
```

A bot has one ask of its own open on a task at a time: asking again replaces it. An ask never expires. A person
answers it from Needs you. A bot named on one answers with `tico task answer <id> <requirement> ok|no`, or gives it to
someone else with `tico task give <id> <requirement> --to <person>`.

Something that leaves the company or spends money (send this email, publish this, spend this) waits on an OK bound to
exactly what the person was shown. The person OKs it from its preview, by their own click; an Assistant or a token
acting for them does not count. The OK is used once, for that content only. A change after the OK needs a new one. If
there is no task, Tico files one in General.

Work a person has to go and do is a sub-task for them, not an ask. An @ in the conversation never makes a task wait.

### ❓ on a bot's message

A bot that needs one person's reply marks its own chat message ❓ for them. Nothing is sent: the message shows a small,
muted "?" at its top right and is in that person's Needs you, under its task's title. A ❓ in a direct chat of just the two of them waits on a
private task of the two that the message names, held by the bot when the person may read its work, else by the person;
asking again on a retry finds the same task. The task is titled "A question for" the person and holds none of the
question's words, which stay in the chat for whoever may read it there. It ends with its question: done when the person
replies, closed when the bot asks a newer one in that chat or takes it back. A ❓ from before with no task is still listed under the bot's
name and cleared by a reply. In the task's chat, or the person's own 1:1 chat with the bot, it is a Question card: the
question, up to three answers the bot offers as buttons, and a reply box. A tap sends that answer as their reply; a reply
in that chat clears it too (in a shared chat, a plain reply is the only way).

```sh
tico task ask <id> --to <person> "Ship the launch note Friday?" --choice "Yes, Friday" --choice "Next week" \
  --context "QA signed off today."                                           # on the task's chat
tico chat ask --to <person> "Ship the launch note Friday?" --choice "Yes"  # in a direct chat
tico task ask <id> --take-back                                             # take it back
tico chat take-back <question id>
```

- One question, its line short. `--choice` up to 3 times (60 characters each, plain words: no @mention, no leading
  /), your pick first. `--context` is what they need to decide; it shows in the chat under the question. The rules
  read the choices with the question.

- Only a bot marks, only its own message, and only for a person who can read that chat. The message follows the "Asks
  to a person" rule like any ask.
- A bot has one open ❓ per chat: a new one replaces it, and the bot is told so. It puts every question to a person in
  one ❓, numbered when there are several.
- A bot can't say done, move its task on or close it while its own ❓ there is open: it waits for the reply, or takes
  the question back first (`tico task ask <id> --take-back`).
- A bot takes a ❓ back as soon as it no longer needs the answer: it leaves Needs you at once, and the message stays.
  Saying so in words does not clear it.
- It clears when that person replies in the chat (or their Assistant does, on their word), when the bot takes it back,
  when the task is done, closed, merged or deleted, or when the message is deleted. A tap on a card that was answered
  already sends nothing.
- While it is open the never-stuck ladder does not chase the bot. Once the person replies, the reply is progress and
  the task is back on the ladder; a bot's snooze of the task ends.
- Give to… hands it to another person; Snooze hides it from you until then, and a new ❓ is a new item.

## Snooze

Snooze is the only hold. It sets a task aside until a date, or with no end. While snoozed, nothing wakes
or chases it, it is not Late, and it leaves Needs you.

```sh
tico task snooze <id> --until 2026-11-14 -m "vendor replies by Nov 14" --version N
tico task unsnooze <id>
```

A bare date is the start of that day, Pacific. A bot gives a reason and should give a date. A bot's snooze with no
date defaults to 7 days. A bot's snoozes are bounded by the `task.snooze` rate limit (6 a day, 15 a week) and a 30-day
maximum horizon: a bot's snooze past either is refused, never shortened, and says what to do instead
(`tico task relate <id> depends_on #N`, or a ❓ to a person). When a
snooze ends, the owner is woken once. Finishing or closing a task ends its snooze. `tico task list --snoozed only|all`
lists snoozed tasks.

On a pipeline's board a snoozed task is grayed at the bottom of its stage, with the day it wakes (or "Snoozed"); its
moon is its one button, Unsnooze.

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

Search (⌘K) shows Tasks first among its pills: open tasks, then done and closed ones under a line. Enter opens the top
row when the words are its whole title or its number, or a row picked with the arrows; any other words open New task
with them as its title. Ask Tico, at the foot, is the one way the words go to Tico.

## Done, closed and reopen

`tico task done <id> -m "what was done"` says the work of this stage is finished. In General that makes the task Done.
Done never pushes past anything: if something is still missing, it is refused with what is missing and what you can do
next.

Close takes a task out of the pipeline from any stage, with a reason from a bot. "Declined" is Closed with a reason.
Closing stops work still running on the task and closes its open sub-tasks. Done does not finish sub-tasks.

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

Done and Closed tasks are a pipeline's Done and Closed pills (and its Archived view). Nothing closes by itself.

A duplicate is closed by merging it into the task that stays ([Merge](#merge)):
its details move there first, and it is closed with "Archiving this one as a duplicate of #N; its details were added
there." Reopening it brings it back; what moved stays on the other task.

## When a bot stops early

A bot's run must leave its task done with the stage, asking a person, waiting on a task it filed, snoozed, closed, or
blocked on another task (depends_on; never a snooze). While its own pull request's checks run, the turn is GitHub's.
Anything else is "stopped early". The never-stuck check then wakes the bot again after 2 minutes, 15 minutes and 50
minutes (inside the hour its session stays cached); then its manager bot, three tries more. Then the ladder rests: the
task stays with its bot and nobody more is woken for it. A quiet timer rule that covers its stage (Support's reply-time
alerts, or a company's own) tells the pipeline's manager (one batched wake per manager). Otherwise (no such rule, no
manager, the manager owns it or may not read it, it was Late already, a person owns it, or it waits only on a release a
person cuts), the bot that stalled asks a person who reads it, in its own words, once ("I'm stuck on Build: ... Can you help
or tell me what to do?"), and Agent Ops asks for it when it cannot run; the question goes when the task moves on. Any change to the task starts the count again. See
[The never-stuck check](dev/pipelines-v3.md#the-never-stuck-check).

Stall detection lives on each stage: its **When stuck** rules, one line each ("After 2 h quiet → Wake owner"), with a
rule's tag filter and question in its edit view. A rule watches stages: the panel adds one to its own stage, the
Rules page's form asks for a pipeline and a stage, and a new rule on a whole pipeline or the company is refused
(`POST /api/v2/monitors/{on}`, `POST /api/v2/stage-rules` and Improve's proposals), as is an edit that takes a rule off
its stages. One made before on a whole pipeline or the company is still read and applies to every stage it covers (the
stage's preview asks it after the stage's own rules, 20 in all, and the stage's list does not show it); it can still
be edited or retired. A new
company or pipeline has none, but Support's reply-time alerts, made on each Support stage tasks don't leave by hand. A
company upgraded from a release with the company-wide Stuck check has it copied onto each stage a bot works (2 h quiet,
the decision model asks whether the task stalled, it wakes the owner and then the pipeline's manager), and each rule it
had on a whole pipeline or the company onto each stage that rule watched (a timer rule onto the stages its timer read),
editable and removable there. A stage added later gets none of them.

A person hands a task back to its owner with **Try again** (`POST /api/v2/tasks/{id}/try-again`).

## Needs you

Needs you is the one list a person checks, and it holds only what someone asks of them: every open ❓ and OK
with their name, and two things only they can fix before a task can move:
every Paused cause they can fix (one row per cause, not per task) and a private task that waits on someone being let
in. A task they own with nothing asked of them is in Tasks, not Needs you, and so is a task the never-stuck ladder could
take no further. An @ is not on Needs you: a person's @ is in the threads sidebar's Needs attention until they reply,
and an agent's @ only marks the task unread. No chat, email or push goes to a person about a task.

So whatever needs a person to act asks them, and only bots write questions, never Tico. A bot that files a task for a
person (`tico task create --owner <person>`) files its own task, with the title as its question to them; Tico's own
notices to a person (an automation on hold, legal mail, a held webhook, a rule that asks for a person, a stopped bot)
are the person's task with Agent Ops' question on it; the Strategy Owner's asks are its own tasks with its question, which
Agent Ops asks for it while it cannot run. The question goes when the task moves on.

`GET /api/v2/needs-you` returns the list, one row per task: a task with more than one wait on the person (an OK and a
❓, say) is one row with each wait in `children`, each keeping its own id. With `?count=true`, `count` is the number of
rows and `flow_count` counts each task row once, plus each request. The menu's **Tasks** row counts one per item, as For you draws them: For
you's own rows once the list is read, else `count`.
The count response gives `snooze_refresh_in_ms` for the next snoozed ask in server time, or null. The shell refreshes
the count and any open Needs you lists at that deadline and at least every five minutes.

**Tasks** (`/tasks`) is a row of pills over one list: **For you** (Needs you), **Snoozed** while you have snoozed asks,
then one pill per pipeline, each opening it. There are no section heads: each pill counts the rows of its own list. For
you is one list, oldest first, requests' cards and one card for each task that waits on you, with each of its waits
on it, each answered on its own. A row says what it asks (what it is about, else its line), else the task's title; a ❓'s row says
its question, and the card under it holds the rest: its numbered lines, its answers and a reply box. Each row carries
its task's relationship's name. The ⓘ at a row's end (**Why here**) opens its origin. A row opens the task at its own address, with Needs
you as the list beside it (title only, in the same order). Once you approve and nothing else on it waits on you
(another approval, or a ❓ to you), the next task in that order opens, whatever its pipeline; after the last, Tasks
again. Only a task opened from Needs you goes on like this: one opened from a board, a search or a link stays open
once answered. A new order that lands while you are on a row, or have a task from the list open, moves only the rows below it.
The order holds on a phone, with the list tucked away, and past the list's cap.

Each open ❓ to you has its card right under its row, so you answer it without leaving the list: the agent's whole
question (its first line and any numbered questions after it), up to three answers to tap and a reply box. Answered,
its row leaves For you at once; the task's other items keep theirs. An approval stays a row that opens the task, where what it approves is shown and Approve opens the next
one. Requests (access, keys, key proposals) are cards of their own. The row's title always opens the task. The ❓'s
lines after its first come in the Needs you read as `detail` (up to 2,000 characters, whole lines, then "…"), and its
answers as `choices`, only when the request itself may read its message (an Assistant's run included).

The Dot means one thing everywhere: Needs you names the task. A board's cards and column counts, the list beside a
task, a task's own status line, Roadmap, Tags, a teammate's tasks, the Company floor's stage and Tico's tracker all read
the same set (a paused agent's row names each of its tasks). A task that is your turn with nothing asked of you has no
Dot.

Tasks' **Snoozed** pill (`/tasks?pill=snoozed`) lists the asks you snoozed (`GET /api/v2/needs-you/snoozed`). An ask
returns when its snooze ends, or sooner if you choose Unsnooze. Tasks has no Done pill: done work is each pipeline's
**Done** pill, and Search's. A pipeline's pills are **All** (its stages, as the board or the list) · **For you** (your
rows on that pipeline) · each stage that has tasks · **Snoozed** (its snoozed tasks, only while it has one) · **Done** ·
**Closed** (only while it has one), kept in the address (`?pill=for-you|snoozed|done|closed`, `?stage=<id>`) with the
filters. Needs you's old views still open at their addresses (`/needs-you?view=all|snoozed|done`): **All** shows your
team's open work and public Support tasks with no assignee or an assignee who is off; **Snoozed** and **Done** show your
own tasks. Plain `/needs-you` and old `/flow` links open Tasks (`/flow?view=all` opens All), and `/flow/<n>` the task.
Task changes follow the usual permissions.

The same All scope is available via `GET /api/v2/tasks?status=open&claimable=true`, `tico task list --status open
--claimable`, or `tico_task_list` with `claimable: true` and `status: ["open"]`.
Needs you reads group names separately from Contacts for the entity IDs on its pages. Use `POST /api/v2/entities/names`
with up to 100 IDs in `ids`, `tico contacts names <id>...`, or `tico_contacts_names` with `ids`.
Each call checks the caller's current access. Changes to availability refresh open claimable lists.

Flow no longer suggests rules at All done. Rules people added there before keep binding their page check: Jev still
asks each of the next page judged at that check, as one more yes/no part beside the check's own. To add a rule now,
edit the stage. A bot that has been corrected on the same thing several times asks you whether to make it a standing
rule (`skills/add-to-flow/SKILL.md`).

**Want more? Ping your bots.** All done offers this button: each bot you manage gets one message from you pointing
at Tico's `skills/add-to-flow/SKILL.md`, and the screen says "Asking your bots" while their questions come in. A bot
reads what is written down first and asks only what would change what it does next: at most three, each its own task
with one question to you (a ❓ on the task's chat), so they arrive in Flow as they are filed. Asking nothing is a good result.
The Flow mark on a bot's page, or a team's, opens Flow on that bot's (or team's bots') items only, and its ping goes to
them, whoever manages them. A pinged bot asks the person who pinged it, for a day, even when they are not its manager
([Reach](reach.md)); a bot that uses the skill unprompted asks its own supervisor. A supervisor bot answers only from a
recorded rule or decision, citing it, and otherwise passes the question up as asked. When the answer comes, the bot
updates what it owns first, in the section the answer belongs to (the Strategy Owner, the strategy's sections), then
remembers it (`memory/decisions.md` or its learnings), and closes the question's task. A setup-made bot that reports to
the owner ends its own "Set yourself up" task with the skill, once, for them ([Onboarding](onboarding.md)); no ping is
ever automatic after that. `POST /api/v2/flow/ping` takes `scope` (`reports`, `bot` or `group`) and `id`, and
reaches only bots you may read, never Agent Ops or the Assistant; a bot you pinged in the last 10 minutes is listed as
`recent` and not messaged again. There is no CLI or MCP command for it yet.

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
Models), from a provider other than the parent's authors when one can run it. The sub-task is the filing bot's own.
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
| Open asks, OKs and ❓ | End with it. The kept task's note lists each one, so its owner can ask again |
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
they are the `task_relations` table ([Hub SQL](hub-sql.md)).

## Links and pull requests

Attach PRs, issues and documents with `tico task link <id> <url>`, or `GET/POST /api/v2/tasks/{id}/links` and
`DELETE /api/v2/tasks/{id}/links/{link_id}`. A PR link shows its checks, mergeability and review state. In General a
linked PR is information: opening, merging or closing it does not move the task. `--wake-once` on a PR link wakes the
task once when the PR's checks finish, a review approves or asks for changes, or a release ships it.

## Conversation

Every task has its own thread, and its comments are a log: a plain comment wakes and notifies nobody, not even the
agent holding the task, and answers none of your open ❓s there: a comment answers only the ❓ it names (`ask`, or a
Reply to the ❓'s own message). It reaches only whom it addresses:

- **@someone**: a person is notified; an agent is woken in its own session, and its answer shows as a reply under the
  comment.
- **Reply** (`in_reply_to` in `POST /api/v2/tasks/{id}/comments`, `tico task comment <id> "..." --reply-to <comment>`):
  a person's Reply reaches the comment's author as an @mention would, with nothing added to the text. In the app every
  message has ↩ beside its time, and a reply shows in time order with a one-line quote of what it answers. A bot's
  reply to a bot waits for that bot's next turn unless what it answers asked for an answer (needs-action, or a wait).
- **A session message** (`to: <agent>`, `--to <agent>`): a message in that agent's session, which wakes it. Only
  someone who may direct the task sends one (`can_direct` on the task read); `to` must be an active agent you may see
  that can read the task, and goes without `public`, `ask`, `goal` or `in_reply_to`.

Each agent on a task has its own **session view**: its messages in the task's one thread (its runs' replies, its stage
wakes and the messages written to it, stamped `session_agent_id`) and those that @mention it. The task read lists them
in `sessions` (`[{agent, last_seq}]`, the holder first); `GET /api/v2/threads/{thread}/timeline?session=<agent>` and
`GET /api/v2/tasks/{id}/comments?session=<agent>` read one, `comments=true` reads the comments (unstamped messages, with
each agent's answer to one), and `GET /api/v2/tasks/{id}/execution?agent=<agent>` is that agent's run. An agent's turn
reads the comments and its own session, never another agent's. Old messages are comments.

The app's **Comments** tab reads the whole thread (no view): the comments and every agent's session as one
conversation, each message through the same per-message check as any read, so one the reader may not read is a quiet
hidden row. What waits on you shows where it was asked: a ❓ under the message that asks it (its offered answers as
buttons; one with none is answered from the comment box), each approval, email to send or rule's hold as a row of its
own; an older ❓ asking word for word what a newer one asks, with the same answers, folds to "Asked again below". The
comment box shows whom it writes to as a chip, removed with ×: the newest ❓ to you with no buttons ("↩ QA: Which DSN
should…", sent as a Reply to its message, naming it), else @ the task's owner, else its assignee, never you, else
nothing. ↩ on a message aims the box there (answering that message's ❓ when it waits on you), and Request changes on
an approval opens a box of its own for the note (the comment's words and files wait under it). With the chip removed
the comment is plain and answers nothing. Where the box was aimed is kept with its draft. A ❓ answered
elsewhere while you typed takes your words as a Reply that answers nothing (`no_answer`). The
task's history shows as quiet lines among the messages (done, closed, reopened, a handoff, an approval given) and an
agent's files, links and sub-tasks between two messages as one bundle that opens in place, only for the time the loaded
messages cover. Stage moves, snoozes and edits stay silent. A link with `?ask=<id>` lands on that ask while it waits,
and `#msg-<id>` on that message.

How a comment reaches the agents it addresses says how it arrives
([Steer, queue or defer](using-tico.md#steer-queue-or-defer)):

```sh
tico task comment <id> "@build use the August numbers." --steer
tico task comment <id> "For later." --to build --defer 4h
```

[Reach someone](connect-an-agent.md#reach-someone-mentions-replies-and-sessions) shows each way in the API, MCP and CLI.

When an agent finishes its stage, its done note is one comment on the task. When the task is done or closed, each
person who asked for it and can still read it gets one line saying so, once per completion.

A comment that names a bot's open ❓ on the task (`ask` in `POST /api/v2/tasks/{id}/comments`, `--ask` in the CLI:
the pinned answer)
settles exactly that ❓ and wakes the bot that asked. Any other comment of yours on the task clears your open ❓s there
(a message in one agent's session, only that agent's), and every agent whose ❓ it clears gets it.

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
it is for, whoever holds this stage), else its pipeline's owner or manager when a person, else the first person above
its manager agent on the chart, else the company's owner. Anyone who left, cannot sign in or cannot read a private task is
passed over. So a review stage a person holds asks that person, and a stage an agent holds asks the person assignee;
the agent's wake names them, and it may ask them on the task (a ❓ or a stage ask) unless an agent named them assignee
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

`POST /api/v2/tasks/{id}/pages` takes `requirement`, `page`, `version`, and, all optional, `note` (500 characters),
`changed` (up to 5 one-line bullets of 120 characters: what changed in this version) and `answered` (up to 12 entries
`"<point>: done|not done, <why>"`, one per point of the person's last send back; the bot splits their note into points).
An entry not in that form is refused with the form. A note or line that repeats 12 or more words in a row from the
person's last send back is refused: "Don't quote their note back; say what you did with each point (--answered)". The
MCP tool `tico_task_attach` takes the same fields. The decision view shows them on the next OK of the page.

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
bot on it (not of an agent assignee). Only
the person who asked for it can make it company-visible again; a bot never can. Reassigning a private task gives the
new owner access and takes it from the old one, unless they are still the requester, a reader or a manager.

### Who can see a private task

A private task is seen by its requester, its owner, its assignee when that is a person, and its **readers**: people,
bots and groups listed on it. A group names everyone in it, read at each check. Someone who loses read (another
assignee or owner, a reader taken off) has their open ❓ on it cleared, and the agent that asked is told at once.

- The task's **Who can see** row shows them; × takes a reader off and + adds one.
- Anyone who may change the task changes its readers. A bot adds only people and bots within its reach. Only a person
  adds a group.
- `tico task create --private --share-with X` (or `--reader X`); `tico task readers list|add|remove <id> [X ...]`.
- API: `GET /api/v2/tasks/{id}/readers`; `POST` with `{"add": [...], "remove": [...]}`; `PUT` with
  `{"readers": [...]}`. A task lists at most 50 readers. `shared_with` is the same list by its newer name: the task's
  read and the `/readers` answers carry both, and create and `PUT` take either (both, naming different people, is
  refused).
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
tico task ask <id> --to <person> "line" [--kind ok] [--show page:12] --version N
tico task ask <id> --withdraw                   # your open OK
tico task ask <id> --take-back                  # your open ❓ here
tico task ask <id> --to <person> "line" [--choice "answer"]... [--context "why"]   # a ❓ on the task's chat
tico chat ask --to <person> "line" [--choice "answer"]... [--context "why"] [--conversation <id>]
tico chat take-back <question id>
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
| `POST /api/v2/tasks/move` | `ids` or `from: {pipeline, stage}`, `to_pipeline?, to?, why?` | many: to another pipeline, or (`to` alone) each in its own: `{batch_id, moved, skipped: [{id?, code, reason}]}`, at most 500 |
| `POST /api/v2/tasks/owner` | `ids` or `from`, `owner, why?` | reassign many; a person's: `{batch_id, changed, unchanged, skipped}` |
| `POST /api/v2/tasks/snooze` | `ids` or `from`, `until?, why?` | snooze many; a person's: as above |
| `POST /api/v2/tasks/{id}/owner` | `owner, why?, version` | reassign |
| `POST /api/v2/tasks/{id}/snooze` | `until?, why?, version` | snooze |
| `POST /api/v2/tasks/{id}/unsnooze` | `why?` | unsnooze |
| `POST /api/v2/tasks/{id}/try-again` | `why?` | a person hands a task back to its owner |
| `POST /api/v2/tasks/{id}/asks` | `to, line, kind?, show?, version` | ask a person |
| `DELETE /api/v2/tasks/{id}/asks/{requirement_id}` | `why?` | withdraw |
| `POST /api/v2/tasks/{id}/asks/{requirement_id}/answer` | `value, note?, version` | ok or no |
| `POST /api/v2/tasks/{id}/asks/{requirement_id}/give` | `to, version` | give it to another person |
| `POST /api/v2/answers/{id}/undo` | | take an answer back |
| `POST /api/v2/task-bulk` | `filter, action, ...` | people only |
| `POST /api/v2/tasks/{id}/questions` | `to, text, choices?` | a bot's ❓ on the task's chat |
| `DELETE /api/v2/tasks/{id}/questions` | | the bot takes back its open ❓ there |
| `POST /api/v2/questions` | `to, text, choices?, conversation_id?` | a bot's ❓ in a direct chat, on a private task of the two of them (`task_id`) |
| `DELETE /api/v2/questions/{id}` | | the bot that asked takes a ❓ back |
| `POST /api/v2/questions/{id}/give` | `to` | give a ❓ to another person |
| `POST /api/v2/tasks/{id}/comments` | `text, ask` | the person a ❓ waits on answers it by name (`qmark:<id>`): that ❓ alone, its bot woken; 409 `answered` once it is |
| `POST /api/v2/threads/{id}/messages` | `text, ask` | the same, in the person's 1:1 chat with the bot that asked, in the ❓'s own thread (422 anywhere else) |
| `GET /api/v2/needs-you` | | Needs you |
| `GET /api/v2/pipelines`, `GET/POST /api/v2/pipelines/{id}`, `POST /api/v2/pipelines/{id}/retire` | | settings |

`to` is `next`, `done`, `closed`, `reopen`, or a stage's id or name. A refusal is 409 with `{"error": <rule>,
"detail": <one line>, "missing": [...], "next": [...], "version": <current>}`.

An OK bound to what was shown has its own routes: `GET /api/v2/oks/{requirement_id}` (the preview, with the
`shown_hash` to send back), `POST /api/v2/tasks/{id}/asks/{requirement_id}/ok` (`shown_hash`; the person's own click),
`POST /api/v2/tasks/{id}/oks` (a bot asks: `to, line, subject, content, show?, version`) and
`POST /api/v2/oks/{requirement_id}/use` (`subject, content, note?`; once, just before the act).

The task as JSON, field by field, is in [the cut-over plan](dev/pipelines-v3-cutover.md#the-task-as-json).
