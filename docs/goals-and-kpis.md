# Goals

A goal says what a human, a bot or the team is going for. Its colour is worked out from its owner's check-ins and the
tasks that name it. A built-in bot, the **Strategy Owner**, keeps the colours current. A human can always override a
colour.

This page is the model, the colours, the override rule, the Strategy Owner and the API.

## The model

**Goal.** A title, an owner (Team, a human or a bot; payload values are `company`, `human:x` or `bot:x`), an optional goal it supports, an
optional strategy bet it serves (`bet_id`, shown as **Bet** in the goal editor next to the parent picker;
[Strategy](strategy.md)), a colour and a note. Team goals are visible to everyone; a bot's own goals are visible to whoever may Read the bot
([permissions](permissions.md)). A goal with no bet is shown as "not tied to a bet", a filter on the Strategy page, never a nag; a
retired bet keeps its goals. A bet's health is the worst colour of its live goals, gray when none has one.

When the **Bet** picker shows **Retired**, the goal's linked bet is not visible to you.
Saving another field keeps that link. Choose **None** to remove it, or choose an active bet to replace it.

**Check-in.** The owner's own words on how a goal is going, with an optional signal: `on_track`, `at_risk` or
`off_track`.

## The colours

A goal's colour is set automatically:

1. **From its owner's latest check-in** that carries a signal, within 35 days: on track is green, at risk yellow, off
   track red.
2. **From its tasks** otherwise. Tasks can warn but never make a goal green: nothing done in two weeks on a goal at least
   that old is yellow, nothing moved in thirty days is red, and tasks all done or one done in the last two weeks leave it
   gray, "No check-in yet: 2 of 4 tasks done, latest today" (or, all done, "1 task done", "both tasks done", "all 3 tasks
   done"), until an on-track check-in says it is being met.
3. **Gray, "no data"**, when there is not enough to go on. A goal nothing has scored yet has no colour at all.

The automatic colour is worked out again whenever a check-in changes, whenever the Strategy Owner runs its status pass,
and once an hour, because check-ins and tasks age as time passes.

A sub-goal, a goal that supports another goal, is coloured in exactly the same way as a goal with no parent: from its own
check-ins and tasks. Its parent does not decide or hold back its colour. A sub-goal with data gets its colour on the
next status pass, including one that had no colour before; a sub-goal with no data stays uncoloured. A colour a person set
stays, and the Strategy Owner only suggests a different one.

### A human can override

A colour a human sets (`tico goal status`, or the colour control on the Goals page) is theirs. It carries their name and
their one-sentence note ("set by Ana"), and it **stays until a human hands it back**: **Let Strategy Owner set it**
(`tico goal status <id> auto`, `POST /api/v2/goals/{id}/status/auto`) ends the override and the colour is worked out at once.

While a goal is overridden the Strategy Owner may *suggest* a different colour. The suggestion is shown on the goal and never
applied. Done and dropped are always set by a human.

Every colour is stored with who set it: `status_by`, and `status_source` (`auto` or `person`), in the goal and in every
`status` row of its history (`history_events.data`).

## The Strategy Owner

The Strategy Owner (`strategy-owner`) is a built-in bot, created for every team like the Librarian, and on every install. Its slug is `strategy-owner`, which keeps its goal history and old messages its own.
It appears in **Settings** as **Built-in** and in its panel beside the Strategy tabs, Goals among them; like the other
built-ins it is not on the [team chart](org-chart.md); nobody archives it, and only the team owner edits it. A team from before it existed gets it on update once a
computer and a model exist. Its template is `templates/catalog/strategy-owner/`; its playbooks are the product.

There is no On/Off switch. Its first job is the team's [strategy](strategy.md): it proposes the Strategy page to the owner and, when a
bet is no longer right, puts one proposal in front of them; the owner writes it, never the bot.
On goals it does four things:

1. **Goals make sense.** It flags vague or duplicate goals and may suggest clearer wording, as proposals on the goal. It
   prefers goals that serve a strategy bet, and suggests one or two per active bet that no goal serves.
2. **Status.** Its status pass sets the automatic colours and never overwrites a human's.
3. **Check-ins.** When a goal slips it asks the goal's owner what is happening and records the answer as a check-in on
   the goal, in their words.
4. **Guardrails.** A change to a goal is a *proposal* that the goal's owner confirms. It cannot change a target it is
   judged against: the API answers `403`. Once the owner starts it in Routines, a short weekly goals review (the Monday
   note) goes to the team owner (and the Chief of Staff, if there is one), and runs the status pass first.

Its routines start paused, like a starter bot's first routine.

### The Strategy Owner on the chart

On the chart and in the Goals tree it sits under the owner, with the Heads (in their departments' groups) and the bots
that report to no one under it ([Team chart](org-chart.md)). Only the picture moves. Nobody's `reports_to` changes and the
Strategy Owner gets no new access: it does the four things above and proposes each goal's [Why](#a-goals-why), nothing more.

Its name is **Strategy Owner** unless the owner gives it another in **Settings > Bots**. `GET /api/v2/strategy-bot` shows the name. Each goal gets a [Why line](#a-goals-why).

### What stays yours

Only the owner changes the Strategy Owner's name and the strategy's vision. An admin cannot. Its routines are paused or
started in Routines like any bot's. What it may never do, whoever asks, is on [Your Strategy Owner](strategy-bot.md).

### The Company section

The top of Goals used to be a **Company** section with two fields, a **Vision** (400 characters) and a **Description**
(2000 characters). Both now live on the [Strategy](strategy.md) page: the vision is the strategy's `vision`, and the
description became the *What we sell* section of the first draft. The top of Goals is one line, "Strategy v3 ·
<summary…>", linking to the Strategy page; while there is no strategy it says so and links the owner to the page.
The vision is still what a goal's [Why](#a-goals-why) ties to.

Only the owner writes the vision and the strategy; each save is live. An admin cannot. No bot writes them on its own
reading, the Strategy Owner included: it proposes ([Strategy](strategy.md#who-may-do-what)).
One exception: while the team has no vision, the Strategy Owner asks the owner "What is this team for?" as a question
in their Needs you, on a task it holds. When they reply with a vision, it saves their words as the
vision (`tico strategy vision`, which refuses any text they did not write there, and any write once there is a vision)
and the question closes; when they reply with a question, it answers and the question stays open.
`GET /api/v2/company` answers the strategy's vision, and `POST /api/v2/company` with a vision writes it into the
strategy draft (the owner only), so there is one source. `/company/history` still answers for older clients.

A [hub SQL](hub-sql.md) read of `company_profile.vision` returns the same team-visible vision.
It is the live version's vision. Each save and server startup bring the SQL value into line on upgraded installs too.

### A goal's Why

Each goal in its owner's panel has a **Why** line: one sentence, up to 1,000 characters, on
how the goal serves the vision. Hover a goal in the tree to see its Why in the tooltip.

The Strategy Owner proposes a Why when you ask it, and without being asked. It shows under the goal as "Strategy Owner proposes" with the line and its reason. A person
who may change the goal (see [Permissions](#permissions)) then chooses:

- **Accept**: the line becomes the goal's Why.
- **Edit**: change the words, then **Save** to accept your version.
- **Reject**: the proposal closes and the goal keeps the Why it had.

They can also write one themselves with **Write a Why**, or change an accepted one with **Edit**. Saving an empty
line clears it. Each change is in the goal's history.

A goal has one waiting Why at a time. When the Strategy Owner proposes a new line, it replaces the one waiting. If you
accept a line that was replaced while you read it, Tico refuses and shows the new one. Setting a Why closes any
other Why still waiting on that goal.

A goal with no accepted Why shows "Not tied to the vision". That is a note, not an error. A goal tied to a
[bet](strategy.md) needs no Why: the bet is its why, so it shows no such note and the Strategy Owner proposes no Why for it.

Bots, the Strategy Owner included, only propose a Why. They can never accept one or write one directly. A waiting Why
shows on its goal, and all the Why lines waiting on one person are one item under **Needs you** on the Goals page,
"These goals need a Why line", never one per goal. No task is filed for it.

### Proposals

A proposal is what a caller makes when they may not make the change themselves. The owner confirms it or rejects it on
its card. For a goal's wording, a flag or a Why line, the owner can
also confirm it from their [Assistant](assistant.md#goals-read-back) chat: it is read back with a Confirm card, and the
tap confirms it. A strategy draft is decided only on its card.
Only a human can; confirming makes the change as that human.

| Kind | Payload | Confirmed by |
|---|---|---|
| `goal_wording` | `title`, `body`, `bet_id` | the goal's owner |
| `flag` | `issue`: `vague` or `duplicate`, and a `note` | the goal's owner |
| `goal_why` | `why`: one line, up to 1,000 characters ([A goal's Why](#a-goals-why)); never for a goal tied to a bet | whoever may change the goal |
| `strategy_draft` | partial `summary`, `vision`, `sections`, `bets` ([Strategy](strategy.md#who-may-do-what)); confirming writes it, live at once as one version | the team owner |

Pending proposals appear under **Needs you** on the Goals page for the human who decides them, except a Why, which
waits on its goal. To confirm a Why with your own words, send `why` with the decision:
`{"decision": "confirm", "why": "..."}`.

After **No, leave it**, the card offers one optional line, "Tell the Strategy Owner why?": the Strategy Owner reads it before it suggests
again, and it is shown only to people who may read the goal's bot.

### What needs a person's decision is a task

Each decision under **Needs you** is a task the Strategy Owner asks of the person who must act, so it also shows in
Tasks and Decide (backend/goal_asks.py):

| Kind | Asked of | Closes by itself when |
|---|---|---|
| `vision`: what the team is for, while the vision is empty | the owner of the environment | a vision is saved |
| `proposal`: a change to confirm or reject | the goal's owner | it is decided |

The proposed Why lines are listed under **Needs you** on the Goals page only: no task is filed for them, and one an
older release filed closes by itself.

A company goal is asked of the owner of the environment; a proposal about a bot's goal goes to the
nearest person above the bot on the org chart. There is one task per proposal, kind and person, never two. Tico brings
them up to date after every goals write and once an hour. When what it was about becomes someone else's, the
first task closes and the new owner gets one. A task the person closes or declines while its cause stands is
not asked again until the cause clears and comes back; one they mark done while it stands is accepted and asked
again. When the Strategy Owner marks a proposal task done, the proposal stays in **Needs you** without a new task
or notification. A proposal still shows on the Goals page to everyone who may decide it; the task is only the asker's. Nothing is filed while the Strategy Owner is not set up;
the Goals page still lists what waits.

## The Goals page

The goals tree is the main column; the Strategy Owner has the right rail (below the tree on narrow windows): one line on what it does (keeps each goal green, yellow or red; humans set
the goals), its routines as the server has them (when each runs and when it next does, or paused), and its
last run with the first line of its result. Nobody chats with the Strategy Owner directly, the owner included. To change one of your goals, ask your
[Assistant](assistant.md#goals-read-back): it writes the change back to you in your chat and saves only on your tap on its Confirm card. Colour, done or dropped and archive stay clicks on this page, not read back. The Strategy Owner's own
suggestions come to you as proposals under **Needs you**. You confirm or reject each one on its card. For a wording, flag or Why suggestion, you can also confirm it from a read-back in your [Assistant](assistant.md#goals-read-back) chat, and it leaves **Needs you**. A no in that chat turns it down, unless it is a Why line. The tree is drawn again when a change is saved. **Open bot** goes to its page. With no computer or model yet, the panel says so.

One tree, built like the team chart: the team on top, then each group and every human and every bot that is not archived.
A group sits under whoever runs it, and each person or bot under whoever they report to, whether or not they have a goal. Each is one line: the avatar and name, then the goal's
colour dot and its title (cut short; the whole title is in the tooltip). More goals follow on lines of their own under the first. The built-in bots (the
Assistant, Agent Ops and the Librarian) stay out of this tree and its goal owner choices; the Strategy Owner is in the tree, under the owner.
New teams get no default goals for built-in bots. Existing built-in goals are hidden here and kept in storage.
Message bots stay off the tree, as on the Org tab; one with goals shows at the end.

Tapping a goal opens it on its own (a sheet at the bottom on a phone, a side panel on a computer): its title, owner,
what it supports, its bet, its colour, and **Remove**. Handing it to
another owner is for the owner of the goal it supports or someone above its owner. **+ Goal** at the top adds one; under a
pointer each line has a **+** for that owner (a group's line: its lead), and on a phone a long press on a line does the
same. A member sets goals for themselves and anyone below them; the owner sets them for anyone, the company included.

Tapping a name opens that owner's panel (a sheet at the bottom on a phone). It lists their goals: tap one to edit its
words, what it supports and its colour (or **Let Strategy Owner set it**). Under each goal are its latest check-in and
**Post update**. **Post update** (a check-in) is there for whoever may colour the goal: say in a sentence what is going
on and, if you like, how it is going (on track, at risk or off track). That answer sets its colour for 35 days; a colour
a person set stays, and the update is kept as your words. **Add goal** is at the bottom, owned by whoever was tapped.
Someone with no goal opens on a new one; the team line opens the team goal. Each goal in a panel shows its
[Why](#a-goals-why), and the goal editor's **Bet** picker links it to a strategy bet. **Needs you** is one quiet line at the
top, shown only when something waits: Strategy Owner suggestions and waiting Why lines. **Review** opens them in a
sheet, where each is answered as it would be in the Ask panel or the Needs you queue. Initial page load makes two
requests, the tree and Needs you; the Strategy Owner panel loads only when opened.

## Permissions

- Everyone signed in reads the strategy and its versions. Only the owner writes it, and each save is live
  ([Strategy](strategy.md#who-may-do-what)).
- Team goals are visible to everyone signed in. A bot's goals are visible to whoever may Read the bot.
- A goal's owner, the owner of the goal it supports and anyone above the owner on the team chart set its colour and edit
  it. The team owner may do all of it.
- The Strategy Owner reads every goal, writes the automatic colours, records check-ins, and proposes. It cannot set a
  colour by hand or edit a goal.

## `tico` and the API

```
tico goal list [--owner X] [--all]
tico goal show <id>
tico goal create / update [--bet ID]
tico goal status <id> <colour> "<why>"
tico goal status <id> auto
tico goal refresh
tico goal checkin <id> "<words>" [--signal on_track|at_risk|off_track]
tico goal checkin-list <id>
tico goal needs-you
tico proposal create | list | decide
```

Every command has an MCP tool of the same meaning (`tico_goal_*`, `tico_proposal_*`).

The stable v2 routes are in [the v2 spec](api.md#the-contract):

| Route | What it does |
|---|---|
| `GET /api/v2/goals`, `/goals/tree`, `/goals/{id}` | list (mine, or `all=1`), the whole tree, one goal with its check-ins, tasks and history |
| `POST /api/v2/goals`, `/goals/{id}` | create, edit; `bet_id` links the goal to a strategy bet ([Strategy](strategy.md)) and is returned in the list and the tree |
| `POST /api/v2/goals/{id}/status` | set the colour by hand: an override with a note |
| `POST /api/v2/goals/{id}/status/auto` | hand the colour back to the Strategy Owner |
| `POST /api/v2/goals/refresh` | the status pass (the Strategy Owner or the owner) |
| `GET/POST /api/v2/goals/{id}/checkins` | the owner's words on how it is going |
| `GET /api/v2/goals/needs-you` | proposals that need the caller |
| `GET/POST /api/v2/proposals`, `POST .../{id}/decide` | list, propose, confirm or reject |
| `POST /api/v2/proposals/{id}/note` | after a reject, its decider adds one line (up to 1,000 characters) on why, once |
| `GET/POST /api/v2/company` | read the Vision and Description (with whether you may edit); save them (owner). Kept for older clients: the vision now lives on the [Strategy](strategy.md) page |
| `GET /api/v2/company/history` | every change to the Vision and Description, newest first, with who and when |
| `POST /api/v2/goals/{id}/why` | set a goal's Why (`{"why": "..."}`; empty clears it); a person who may change the goal |
