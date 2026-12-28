# Goals

A goal says what a human, a bot or the team is going for. Its colour is worked out from its owner's check-ins and the
tasks that name it. Tico keeps the colours current, and the bot that owns the Goals page (the
[General Manager](general-manager.md) unless an Admin picks another) runs the status pass. A human can always override a
colour.

This page is the model, the colours, the override rule and the API.

## The model

**Goal.** A title, an owner (Team, a human or a bot; payload values are `company`, `human:x` or `bot:x`), an optional goal it supports,
a colour and a note. Team goals are visible to everyone; a bot's own goals are visible to whoever may Read the bot
([permissions](permissions.md)).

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

The automatic colour is worked out again whenever a check-in changes, whenever the status pass runs,
and once an hour, because check-ins and tasks age as time passes.

A sub-goal, a goal that supports another goal, is coloured in exactly the same way as a goal with no parent: from its own
check-ins and tasks. Its parent does not decide or hold back its colour. A sub-goal with data gets its colour on the
next status pass, including one that had no colour before; a sub-goal with no data stays uncoloured. A colour a person set
stays, and the status pass only suggests a different one.

### A human can override

A colour a human sets (`tico goal status`, or the colour control on the Goals page) is theirs. It carries their name and
their one-sentence note ("set by Ana"), and it **stays until a human hands it back**
(`tico goal status <id> auto`, `POST /api/v2/goals/{id}/status/auto`) ends the override and the colour is worked out at once.

While a goal is overridden the status pass may *suggest* a different colour. The suggestion is shown on the goal and never
applied. Done and dropped are always set by a human.

Every colour is stored with who set it: `status_by`, and `status_source` (`auto` or `person`), in the goal and in every
`status` row of its history (`history_events.data`).

## The Company section

The top of Goals is the team's **Vision** (up to 400 characters) and **Description**. The vision is what a goal's
[Why](#a-goals-why) ties to. Only the owner writes them, and each save is live; an admin cannot, and no bot writes them.
`GET /api/v2/company` answers both, with whether you may edit, and `POST /api/v2/company` saves them (the owner only).

A [hub SQL](dev/hub-sql.md) read of `company_profile.vision` returns the same team-visible vision.

### A goal's Why

Each goal in its owner's panel has a **Why** line: one sentence, up to 1,000 characters, on
how the goal serves the vision. Hover a goal in the tree to see its Why in the tooltip.

A bot may propose a Why. It shows under the goal as "<bot> proposes" with the line and its reason. A person
who may change the goal (see [Permissions](#permissions)) then chooses:

- **Accept**: the line becomes the goal's Why.
- **Edit**: change the words, then **Save** to accept your version.
- **Reject**: the proposal closes and the goal keeps the Why it had.

They can also write one themselves with **Write a Why**, or change an accepted one with **Edit**. Saving an empty
line clears it. Each change is in the goal's history.

A goal has one waiting Why at a time. When a bot proposes a new line, it replaces the one waiting. If you
accept a line that was replaced while you read it, Tico refuses and shows the new one. Setting a Why closes any
other Why still waiting on that goal.

A goal with no accepted Why shows "Not tied to the vision". That is a note, not an error.

Bots only propose a Why. They can never accept one or write one directly. A waiting Why
shows on its goal, and all the Why lines waiting on one person are one item under **Needs you** on the Goals page,
"These goals need a Why line", never one per goal. No task is filed for it.

### Proposals

A proposal is what a caller makes when they may not make the change themselves. The owner confirms it or rejects it on
its card. For a goal's wording, a flag or a Why line, the owner can
also confirm it from their [Assistant](assistant.md#goals-read-back) chat: it is read back with a Confirm card, and the
tap confirms it.
Only a human can; confirming makes the change as that human.

| Kind | Payload | Confirmed by |
|---|---|---|
| `goal_wording` | `title`, `body` | the goal's owner |
| `flag` | `issue`: `vague` or `duplicate`, and a `note` | the goal's owner |
| `goal_why` | `why`: one line, up to 1,000 characters ([A goal's Why](#a-goals-why)) | whoever may change the goal |

Pending proposals appear under **Needs you** on the Goals page for the human who decides them, except a Why, which
waits on its goal. To confirm a Why with your own words, send `why` with the decision:
`{"decision": "confirm", "why": "..."}`.

After **No, leave it**, the card offers one optional line on why: the bot that proposed it reads it before it suggests
again, and it is shown only to people who may read the goal's bot.

## The Goals page

[Home](org-chart.md#home) is another way to see how goals are going, by teammate or by goal.

The goals tree is the main column. Nobody chats with a goals bot directly. To change one of your goals, ask your
[Assistant](assistant.md#goals-read-back): it writes the change back to you in your chat and saves only on your tap on its Confirm card. Colour, done or dropped and archive stay clicks on this page, not read back. A bot's
suggestions come to you as proposals under **Needs you**. You confirm or reject each one on its card. For a wording, flag or Why suggestion, you can also confirm it from a read-back in your [Assistant](assistant.md#goals-read-back) chat, and it leaves **Needs you**. A no in that chat turns it down, unless it is a Why line. The tree is drawn again when a change is saved.

One tree, built like the team chart: the team on top, then each group and every human and every bot that is not archived.
A group sits under whoever runs it, and each person or bot under whoever they report to, whether or not they have a goal. Each is one line: the avatar and name, then the goal's
colour dot and its title (cut short; the whole title is in the tooltip). More goals follow on lines of their own under the first. The built-in bots (the
Assistant, Agent Ops and the Librarian) stay out of this tree and its goal owner choices.
New teams get no default goals for built-in bots. Existing built-in goals are hidden here and kept in storage.
Message bots stay off the tree, as on the Org tab; one with goals shows at the end.

Tapping a goal opens it on its own (a sheet at the bottom on a phone, a side panel on a computer): its title, owner,
what it supports, its colour, and **Remove**. Handing it to
another owner is for the owner of the goal it supports or someone above its owner. **+ Goal** at the top adds one; under a
pointer each line has a **+** for that owner (a group's line: its lead), and on a phone a long press on a line does the
same. A member sets goals for themselves and anyone below them; the owner sets them for anyone, the company included.

Tapping a name opens that owner's panel (a sheet at the bottom on a phone). It lists their goals: tap one to edit its
words, what it supports and its colour (or hand the colour back). Under each goal are its latest check-in and
**Post update**. **Post update** (a check-in) is there for whoever may colour the goal: say in a sentence what is going
on and, if you like, how it is going (on track, at risk or off track). That answer sets its colour for 35 days; a colour
a person set stays, and the update is kept as your words. **Add goal** is at the bottom, owned by whoever was tapped.
Someone with no goal opens on a new one; the team line opens the team goal. Each goal in a panel shows its
[Why](#a-goals-why). **Needs you** is one quiet line at the
top, shown only when something waits: bot suggestions and waiting Why lines. **Review** opens them in a
sheet, where each is answered as it would be in the Ask panel or the Needs you queue. Initial page load makes two
requests, the tree and Needs you.

## Permissions

- Everyone signed in reads the Vision and Description. Only the owner writes them, and each save is live.
- Team goals are visible to everyone signed in. A bot's goals are visible to whoever may Read the bot.
- A goal's owner, the owner of the goal it supports and anyone above the owner on the team chart set its colour and edit
  it. The team owner may do all of it.
- The bot that owns the Goals page runs the status pass, which writes the automatic colours. A bot proposes a change to a
  goal it may not change itself.

## `tico` and the API

```
tico goal list [--owner X] [--all]
tico goal show <id>
tico goal create / update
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
| `POST /api/v2/goals`, `/goals/{id}` | create, edit |
| `POST /api/v2/goals/{id}/status` | set the colour by hand: an override with a note |
| `POST /api/v2/goals/{id}/status/auto` | hand the colour back to its check-ins and tasks |
| `POST /api/v2/goals/refresh` | the status pass (the owner, or the Goals page's owner bot) |
| `GET/POST /api/v2/goals/{id}/checkins` | the owner's words on how it is going |
| `GET /api/v2/goals/needs-you` | proposals that need the caller |
| `GET/POST /api/v2/proposals`, `POST .../{id}/decide` | list, propose, confirm or reject |
| `POST /api/v2/proposals/{id}/note` | after a reject, its decider adds one line (up to 1,000 characters) on why, once |
| `GET/POST /api/v2/company` | read the Vision and Description (with whether you may edit); save them (owner) |
| `GET /api/v2/company/history` | every change to the Vision and Description, newest first, with who and when |
| `POST /api/v2/goals/{id}/why` | set a goal's Why (`{"why": "..."}`; empty clears it); a person who may change the goal |
