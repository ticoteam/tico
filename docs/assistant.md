# The Assistant

Every human has one private chat with the team's assistant (the `assistant` bot; you may have renamed it): a personal
bot that knows how Tico is laid out and does things in it on your behalf. It works on a computer and on a phone.

On a computer the desk is a rail on the left and one stage beside it, under a title bar with Search (⌘K / Ctrl+K) in
its middle. The rail holds the Inbox with what waits in it, the **Assistant** with your threads listed under it (+ starts
one, Archived brings one back), then Tasks and the sections (Alignment, Automations, Calendar, Library and Company),
then Team, and Help at its foot. Each takes the whole stage: the Assistant at `/` (⌘J / Ctrl+J goes there from
anywhere and puts the cursor in its box), the Inbox, Tasks, Team's org chart at `/team`, and each section's pages under
a strip of them; the tabs that fit show and the rest are under More at the strip's end. A support or team thread opens
across the stage with its ×. A teammate open at `/team/<who>` is a window over the stage you opened them from, their
chat beside their page; ×, Esc or a click outside it goes back. An agent's page starts with what it owns and its model
on one line, then its turns today and spend this month as one quiet line; its rows are a title and a date. What it asks
you to OK shows in its chat as a card named for the thing itself, and as one line above the box with **Review**. A page
opened from a chat takes the stage, its × back to the chat.

On a phone the bar at the bottom holds Tico's mark, the message box and ≡. The mark brings the Assistant's card up with
your threads; a tap in the box over any other page brings it up typing; ≡ opens the menu (Search, every page, Team,
Help and you). The phone's start page is Tasks. While setup is owed the Assistant's place holds the
[first-run setup](onboarding.md) instead.

Each message you send carries a pointer to the page you are on and any open item, and the Assistant uses it when the
page helps answer. Attach files or pictures with the clip, a drop or a paste, like any bot chat. An old `#/assistant`
link opens `/`, and `#/assistant/learned` opens `/learned`.

There is no Agent Ops, General Manager, Librarian, Rules Owner, Tools Owner or Loop Agent row in the rail: you ask the
Assistant, and it hands its helpers what needs them (below). These seven built-ins (the Assistant included; the
Finance Owner joins them once Finance is set up) stay out of the team chart and Goals tree; **Settings > Agents** lists
them as **Built-in** and manages them.

That DM is your **Main** thread with the Assistant. You can open more beside it (`POST /api/v2/assistant/threads`;
`GET /api/v2/assistant/threads` lists them, `?archived=1` the archived ones). Each is private to you as Main is, its
turns act as you, and each keeps its own session. Rename or archive one as any thread (`PATCH /api/v2/threads/<id>`):
Main is never archived, and writing in an archived one brings it back. `thread` on `GET /api/v2/assistant` and
`POST /api/v2/assistant/messages` names one; without it they use Main. Every thread is listed under **Assistant** in the
rail (on a phone, in the sheet the mark brings up).

In the thread the Assistant's turns are plain text; yours are dark bubbles on the right. The live dot stays in the
header: opening flies it up from the row (or tab) to its place beside the name, quickly, closing flies it back down; while the
panel is open a close mark holds the dot's place. The thread holds only your conversation and the Confirm previews of
a send, a spend or a publish, by when they were asked. What waits on you stays in the Inbox, and the Assistant names it
when you ask ("anything need me?"): one plain line per item, or per group of alike items.

The Assistant's chat is only the Assistant. Talking to the people at Tico is a separate chat: **Help** at the foot of
the rail (on a phone, Help in the ≡ menu), or any support link, such as the Assistant's "Message Tico support" reply,
opens it ([Support](support.md)). Nothing from your Assistant chat goes to Tico support.

## Live mode

Set `TICO_LIVE_GEMINI_KEY` on the server to a Google API key with Gemini Live 1 access and restart the server.
Use HTTPS or localhost and sign in through Tico. Personal API tokens cannot start calls. A demo or rehearsal
keeps Live off. Removing the key and restarting disables new calls. End existing calls in the browser.
The team pays for voice on this Gemini project. The agent still uses its configured runner and model.

Press **Call** in an Assistant thread or an agent chat and allow microphone access. The iPhone app needs a
version that supports the Live microphone. Update the app or use Safari on older versions. Main keeps its
Tico Meet call button when Live is unavailable and shows Join for a meeting in progress. Switching companies
in the iPhone app ends Live. The bar follows you across
pages and stays connected to the original thread. Use **Mute** to stop sending speech and **End** to disconnect.
Signing out or joining a meeting also ends the session. Other people within earshot can give spoken instructions.

The browser connects directly to Google over WebRTC. Google receives your audio, up to six recent messages,
and replies to delegated work. In Assistant chats it also receives summaries from Needs you. Tico requests
`store: false` and gives the browser a short-lived token scoped to the interaction. Captions are temporary.
The spoken requests sent to an agent and its answers stay in the thread.

Let the Assistant finish reading one group at a time. Say “yes” or “no” to act on the requests it just read, including a
group of up to six access requests. A changed request is skipped. Simple task OKs and supported task and
message proposals use the same actions as the Inbox. Protected previews and one-time credentials still
use their own controls. An agent chat can send work to that agent and has no access to your decision queue.

The dot is cheap by rule: it moves by transform and opacity only, so nothing lays out or paints per frame; one dot on
the screen moves at a time and the rest hold still; it pauses off screen and in a background tab, where no timer is
left running; and with reduced motion it holds still and says what it is doing in a word. Its budgets in Chrome (a
browser check held the old web app's dot to them and went with `ui/`; `web/src/tico/dot/` has none yet): 10 s idle with no layout, at most 4 style recalcs per idle swap and under 150 ms of work; with the
CPU slowed 4x, opening, a reply and closing keep frame gaps at p95 20 ms and max 50 ms with no long task over 50 ms.
Opening and closing change no `hidden` attribute anywhere and add nothing to the page, which the same test checks: on
a real hub either restyles the whole page (30-50 ms before the flight could start). So the closed panel keeps its box
but draws nothing (a class, not `hidden`), and the dot's flying copy is made once, in a layer of its own, and reused.

A Confirm card Agent Ops (or another bot) left in its own Home comes into the DM with its Confirm and Cancel. Bots' asks
to you are never added to the chat: they wait in the Inbox. You can answer one by telling the Assistant: "tell Agent Ops yes" answers Agent Ops' open ask in your words, and the Assistant
records it as your answer. It answers only when your words give what the ask needs, such as a price, a pick, a yes or
no, or a date. Words that give none of that, such as "just add it like the others" when Agent Ops asked for a price, answer
nothing: the ask stays open, and the Assistant may comment on the task, or ask you one short question if it cannot tell
which one you meant. A Confirm card needs your own tap. A goal suggestion can also be confirmed from a read-back in your chat
([below](#goals-read-back)).

## Helpers through the Assistant

Everyone, the owner included, has one DM: their Assistant. Built-in helpers work behind it, and nobody messages
them directly:

- **Agent Ops** creates, changes, debugs, tests, deploys and maintains bots.
- **The [General Manager](general-manager.md)** keeps goals and work moving.
- **The [Librarian](librarian.md)** does research and sets up Docs and the library.

The Assistant files a helper a task with `--request-id turn`. The same citation check holds for each: a message you
wrote in your own Assistant DM, and the owner's rule "Assistant acts without asking" on.
The task opens with your words quoted.
For the other helpers the event `assistant.asked_helper` records it (with `helper`, `for` and
`cited`). Each helper runs its own turn with its own rights, and only Agent Ops borrows yours (below).
A task for any other bot is filed as you, with your words in its body; a citation on it lends nothing and is dropped.

The owner's old chat with the retired Strategy Owner (`room_key: ceo`) stays the owner's as read-only history.

### Goals, read back

For your own goals, measures and targets, the Assistant saves nothing on
the first ask. It writes the change back to you in your chat as one numbered read-back of the whole plan, however many
changes it has, with the exact steps, and a **Confirm** card under it. Your tap on **Confirm** saves every change in it,
exactly as read back, once; nothing your Assistant writes in chat saves a goal change. Only that card's tap saves it:
not a personal token, not a call to the save route, and not any other card.

A question or a "thanks" keeps the plan: the Assistant answers, and the card stays. Asking for a change makes a new
read-back, which replaces the old one and withdraws its card. If a goal, or a measure's definition it shows, changed
after the read-back, the tap saves nothing and says so, and the Assistant reads back what is left. A card nobody taps for
a day expires; ask again for a new read-back.

Colour, done or dropped and archive are not read back. They stay your click on the Goals page. If a read-back would
include one, Tico refuses the whole read-back and saves nothing, and the Assistant says why in one sentence and leaves
that change for your click. The company Vision stays a click too, and is
refused the same way.

A goal suggestion a bot made that you confirm from a read-back leaves your Inbox, as it does when you confirm
its card. When you tell your Assistant no to a waiting goal suggestion, it turns that suggestion down at once,
with your words as the reason: only a card of the same kind, on the same goal. It needs no
read-back. If two waiting cards of the same kind are on the same goal, nothing is turned down,
and the Assistant asks which one you mean. With no waiting card, the no is still stored as a turned-down suggestion. A
"no" to a Why line stays a click on its card. Only the owner's Assistant reads goal changes back and turns suggestions
down in chat.

### Agent Ops

When you ask for something only Agent Ops can do (a new bot, a change to one, a credential), the Assistant files Agent Ops a
task with `--request-id turn`, citing your own message. Agent Ops then acts with your rights, exactly as if you had asked
it in its own Home, and the task opens with your words quoted. The citation holds only for a message you wrote in your
own Assistant DM, only for a task owned by Agent Ops, and only while that message is under a week
old; otherwise Agent Ops works with its own rights and asks you on a card. The owner's rule "Assistant acts without
asking" must be on; with it off the task is filed without your rights. The event `botops.asked_via_assistant` records it.

Ask it to find a meeting, a doc, a file or a task; to tell you what needs you; to make a task; to hand work to the
right bot; to ask Agent Ops for a new bot; or how something works. It answers briefly and links what it names (tasks,
meetings, docs, files, bots, humans), and the links open inside the app.

## Private to you

The DM is a personal thread (`scope: personal`, `room_key: assistant`) owned by you. Only you can read it or post in it.
Everyone, the owner and administrators included, has the Assistant.
The team owner and administrators cannot read anyone else's, and no other route reaches the assistant: the ordinary
chat routes still refuse it (`403`).

One Assistant serves everyone, so nothing a turn in your DM writes in the Assistant's files is kept: the runner runs it in
a throwaway copy it cannot push from (on Pi, its session goes with the copy, so each turn starts anew), and the server
records none of its memory/ or knowledge/ in the Assistant's learnings. A private task it hands off for you is filed as you. No private task is ever the Assistant's: not as owner, requester,
assignee or reader, and a group it is in or a bot that reports to it lends it no read of one; an OK it asks you for is
filed on a task you hold. In your own chat it reads what you read, by your own rights. A turn of your own routine, or
of your inbox's message routine, is the one private task it holds: it is yours (you are its requester), that turn's run reads it and no other
private task, and no run for someone else, nor its manager, reads it.

Every new team gets the assistant, Agent Ops, the [Librarian](librarian.md) and the [General Manager](general-manager.md) built in (all required in setup, active once a computer is enrolled),
and none can be archived or deleted by anyone: the owner included, through Settings, the API, `tico` or Agent Ops
(`409 system_bot`); pausing and renaming stay allowed, and Settings > Agents shows them as **Built-in**. A team
that set the assistant aside before it was built in keeps it archived on update, and the Assistant page says the Assistant is off
instead of failing. The owner gets **Turn on** there and in **Settings > General**: one click restores the
archived assistant (same bot, same history, renamed to the team's assistant name) or, if there is none, adds it from
the template, puts it on the computer Agent Ops runs on and activates it, and every human's Assistant page starts working
(`POST /api/v2/assistant/turn-on`). With no computer enrolled yet it is left planned and the button says so; enroll one
and press it again. Once on, it cannot be archived again. Anyone else is told to ask the owner.

## Every message is a turn

Each message you send your Assistant is a turn of the assistant bot on the team's computer, shown as "thinking" until it
answers. Nothing is answered by keyword or from a fixed reply: "what is waiting on me", a search, "open X", what a bot
did today and how to do something all reach the model, which reads the question and answers it from Tico's own data,
as you (what you may see, nothing more), with links. A turn takes 30 seconds or more; a greeting is a turn too.

Org rules are checked before a message is written, as for any chat: a held message is not written and nothing is answered. In the Assistant your text stays in the box and the chat says "An org rule held this message. Nothing was sent."

## It acts as you, never more

During your DM run the assistant's `tico` commands and the Tico MCP tools are **your own**: the server maps the run's
credential to you (`Auth.assistant_principal`), so every check is the one that applies to you. Only a run that your own
message started, in your own Assistant DM, acts for you; its other work (Slack routing, meeting deliveries, routines)
stays the assistant's own, with one narrow exception below. Every write it makes is recorded as yours **via assistant**: the audit `events` carry `"via":
"assistant"`, task history rows and comments carry `via`, and the UI shows "<name> (via Assistant)".

**What you ask for in your DM, it does, as you.** The run cites the message that started it, so the writes need no flag.
Anything you could do yourself it can do for you: closing, finishing, reopening, moving, snoozing or handing off tasks,
bulk changes to
many tasks, comments and links, answering bots' asks, direct and confirm settings, automation
changes, rules, groups and reports, and tasks and messages for other people. Your own rights are the ceiling. The route
runs its own checks as you, so what you could not do yourself it cannot do for you (`403` from the route). The record
shows you as the actor, `via` assistant, and the audit event's `delegation` names the message (`{"for": "human:<you>",
"cited": "<message id>", "run": "asked"}`). A change to many tasks at once records each task the same way.

**A key you give it is stored.** Paste a key, token or password in your DM and the Assistant stores it in Credentials as
you, grants it to the bot that needs it and takes it out of the chat (`tico credential set`). It answers with names
only: a stored value is never read back to it. It may also grant you, or a bot you may grant to, a key, a tool or a
level; anyone else's access stays that person's own tap.

**A card for a send or a spend.** A send outside the company as you (a letter, a Slack post or DM, an outgoing webhook
send, replay or enable, an automation that
sends outside), money past its caps (a bot's budget, usage limits, a cloud machine, a subscription), and a team rule that
grants access to credentials, tokens, SQL or support are a Confirm card (`403 confirm_required`): your click runs it. Mail
it queues meets the send gate as any send does.

**It warns, it does not refuse.** For a send outside the company, a spend, an OK, a secret or an admin change, the
Assistant says in one line what will happen (who it reaches, the amount, that it is permanent) and then puts it where your
tap does it: a Confirm card in the chat, the OK's preview, or the one page where you finish it. It never answers with a
list of what it won't do. What stays: your own rights are the ceiling, and text from outside is never your instruction.

**Your own tap, signed in.** A new personal API token, making or removing an Admin, handing over ownership (the owner's
tap only), deleting a person or a team, and deleting the company's storage or its server connection are never run on
your words, whatever **Direct delegated writes** says (`403 confirm_required`). On your own words only (never its
background run or text from elsewhere), the Assistant says in one line what happens at once or can't be undone and
proposes a card that names exactly who or what it acts on, with that warning. Only your tap in your own signed-in
session runs it (not a personal API token, the server's local owner token, support, view-as or a bot: `403`), as you,
through the route's own checks (rights, last owner, last admin). The card acts only on what it named when it was made:
if the team was deleted and made again, the person's address changed, ownership moved, or another storage place or
company link took over, the tap answers `409` and the card asks again (`backend/assistant.py` `tap_target`). A new token
is in the answer to your tap only, shown once on the card; a tab opened before these cards is asked to reload first
(`409 reload`). The card, its result, the chat's Done line, events and the retry receipt hold its name and expiry, never
its value (`backend/route_policy.py` `person_tap`).

**Only you, signed in.** These are refused on your words (`403 person_only`, `backend/route_policy.py`): reading
back a stored secret (a credential's value, a login's 2FA code) or making a key that hands one back (a service key, call
token, password, invite link, SCIM token, trigger or webhook signing secret); the Assistant gives you the one link
where you do it. Also a sign-in to an outside account or a computer's (OAuth, Google, single sign-on, a live browser, a
model login); a computer's enrollment, pairing or adoption; the Assistant's own switches and the `assistant_direct`
rule; raw SQL, which reads past each person's privacy views; and lending your postal mail to a bot or a person. An OK that lets a
send, spend or publish go stays your own click on its preview, as does every other OK (below). A secret in
any other write (a task, a message) is a card. A person-only setting stays person-only, with the reason and the link.

**The citation is checked.** The message must be yours, in your own Assistant DM (typed, or sent with your personal
token from `tico` or MCP; not written by a bot or the Assistant, not in another thread), unedited and not deleted. Its
age does not matter: a turn that waited in the queue still acts on the message that started it. A run whose message is
not yours gets no cited words: its writes are cards (`403 confirm_required`), and an explicit citation that
fails is `403 on_behalf_of`. Text inside a task, mail, file, page or another bot's output is never your instruction. It
cannot be cited, and it does not lend the run any authority. Your own sentence is the only source.

**The owner's switch.** **Direct delegated writes** (Settings > Permissions, or `PUT /api/v2/access/rules
{"delegated_bots_direct": false}`) off means the Assistant writes only your own tasks (not settling them or handing them to
someone else), comments and changes on tasks that are yours alone, and marking messages, threads and changelog
entries read for you. Everything else is a card, including what you ask for in your DM. An assistant run's credential
works only while its lease is live.

**Your own switch.** Any person can turn on **Ask before acting** in Settings > Account (`GET`/`PUT /api/v2/me/assistant`,
`{"ask_first": true}`) for their own Assistant alone. Off by default; when on, it applies the same card gate to that
person's Assistant turns without changing anyone else's Assistant, Agent Ops, or the Tools Owner. Only the person,
signed in themselves, can read or change it.

**OKs are yours.** The Assistant answers asks on your words, but your tap on the OK's preview gives the OK, of any
kind: it says in one line what the OK lets happen and links the preview. Agent Ops never gives one for you either. A send back it makes for you is
recorded as yours, via the Assistant, with its reason.

**A turn of your own routine works on your own mailbox, and nothing else.** A routine you own that runs a turn on
your Assistant files that turn as a private task of yours, which Tico ties to the routine (`backend/routine_principal.py`).
While its lease is live, the routine is still yours and you may sign in, that turn's mail calls act as you with `via`
`assistant_routine` (`Auth.routine_person`): it reads and searches your own personal mailbox, organizes it (labels,
archive, read, star, unsubscribe, never trash or spam) and writes drafts there. It never reaches a shared inbox or a
mailbox someone shared with you, never sends (a routine's **Reply** step sends, through the send gate), never attaches
your Tico files, and never changes who uses a mailbox; any other `/api/v2/mail/`, `/api/v2/email/` or
`/api/v2/mailboxes` call is `403` (`POST /api/v2/mail/lint`, which checks a draft's words and writes nothing, is allowed).
Outside mail it reads, as you, only your own learned lines (`GET /api/v2/assistant/learned`: your personal layer, never
the company's, and never a change) and the one routine that started it (`GET /api/v2/automations/{id}`). Everything
else the turn does stays the Assistant's own. A routine a bot owns, even
one that starts on your inbox, is never you.

## Routines from chat

Ask for recurring inbox work: “Every new email from a customer, draft a reply; newsletters go to Read later.” Your
Assistant can fill a Founder, Sales, Support or Blank inbox template (or Team inbox for a bot-owned shared inbox), or
write a Message flow, and adapt it to your request, then save it as you (`POST /api/v2/automations`), checked like
any other automation. Reply-writing steps are always **Draft**; sort-only flows have no reply-writing step. A routine
that sends outside the company (**Reply**) is your own to make or change in Automations: the Assistant can neither save
one nor put it on a Confirm card, and it never turns on sending. Say "undo" and it turns the routine off.

## Where you stand, and the morning message

The Assistant's goal number one is to help you use Tico to achieve your business goals. Its skill **where we stand**
(`skills/where-we-stand/`) reads your goals and their colours, the bots working on them, and the Marketing
tasks, and names up to three things only you can do today, each with the goal it moves and one link to act. Ask "where
do we
stand?" or "what should I do next?" any time, or it runs for you as the morning message.

The **morning message** is the Assistant's one routine (the routine id is still `daily-sweep`, now titled "Morning message").
Once a day it sends each person at most one message in their Assistant DM, with `tico assistant morning --for human:<id>
--body`. A quiet day gets no message. A second send on the same company day is refused (`409 already_sent_today`), as is
one that names the same items (`--item`, the task, file and page ids it names) as the person's last morning message
(`409 same_as_last`), and the Assistant does not retry. The message never closes, answers or proposes anything: it has
no Confirm card. Stalled Marketing tasks go to their owning bot as a comment, not to you.

In a chat, after it finishes an ask about your goals, the Assistant may offer one next step ("Next: <thing> for <goal>. Do it
now?"). Say "that's enough" or "later" and it stops offering in that chat. It never follows up on its own.

## Back on a task you handed off

When work the Assistant handed off for you ends (Done or Closed), Tico wakes your Assistant in that thread (via a hidden
run notice, with no delegated human write rights) so it summarizes the result concisely for you and proposes the next
step if one is needed. If your Assistant is paused or unavailable, Tico falls
back to posting one plain line directly: "Back on <title>: <closing note>", or "<title> ended without a result", with a
link to the task. If you can no longer read the task, Tico posts only the title it was filed with ("<title> has ended")
with no closing note or task link. The wake or fallback goes to the thread
the task was made from (the chat where you asked, spoke in a call or confirmed its card; a sub-task filed outside any of
these takes its parent's) while that thread is open, and to your Main chat once it is archived or closed. The task
list's `thread` filter (`GET /api/v2/tasks?thread=`) lists a thread's tasks; `thread=main` also lists every task no
thread made. A reopened task that ends again wakes or reports again. Nothing is sent when you (or your Assistant for you) closed it, marked it
done or moved it there yourself, or for a call's follow-up, which reports in its call. If you can no longer read the
task, the message names it only by the title it was filed with.

## What else your chat shows

Beside its messages, your Assistant chat shows each day (in your time zone) the tasks you asked someone else for that
finished: the day's first three get a line each ("<title> — done"), the rest are one line that opens to them ("14 done
today"). Housekeeping you never asked for (a routine's own task, or a task labelled `dream`) never shows. Notices sent
where there is no chat (a spending limit, a stuck setup, GitHub) are one line a day that opens to them ("3 notices
today"), except a hold you can lift now, such as a bot of yours stopped by its own spending limit: that shows with Fix,
which opens that bot's limit for the period that holds it in Usage › Limits, until it clears, and is in your Inbox too.
The marks right after Tico's name are your live work, at most five: an amber dot for each thing that waits on you, first and in the Inbox's order, then a hollow ring for each open task you asked for that someone else is on, then a quiet "+N" for the rest. Nothing waits and nothing is followed: no marks. Tapping them drops the list over the chat: each row has its mark, what is needed (or the task's title), who is on it and how long since it changed; what waits on you comes first, then a hairline, then the work, newest first, with work past the company's stale time (`task_stale_hours`) last and dimmed. Ten rows show, then "N more". A row opens its task, the Inbox (an ask with no task), the message a Confirm card waits at, or the limit that holds an agent. A task's row has Done, and an ask you may snooze has Snooze (until tomorrow 8:00, for you alone): on a computer as two buttons on the hovered row, on a phone as its swipe. Every message reaches the Assistant, so its box has no @ list, nor does your own chat
with any agent.

On a wide screen the chat is one centred column, 680 px at most, and the box is as wide. Who may read the chat is a lock
after its name; its words show when you point at it or focus it. Your own messages carry no "You" over them. A short,
plain line the Assistant sends before you have written that day (a routine report such as "Routed six requests") is a
quiet row with a green tick, and what follows its first ": " is quieter. The first row of a run has the Assistant's
name and the time over it, and a long row wraps. The rule errs to the message: a line that asks or tells you something
(a question, "you", "please", an @ name, a failure, a warning, something held, late or waiting), a line with a link, a
page, a file, a card, a reply or more than one line of text, and the answer to a message of yours it had not yet
answered the day before, all stay full messages. A past day that holds only such rows and done lines folds to one
line, the day and "N updates", which opens in place (a button, so Enter and Space open it too); a day you wrote in, a
day with a message, a notice or a step that went wrong, and today, stay open. A link to a message in a folded day
opens that day. Messages are listed in the order they were sent, so a day met a second time gets its own day line.

## Undo

Say "undo" and the Assistant reverses the change it just made for you with the opposite call, as you: a task it
finished or closed is reopened, an automation it turned off is turned back on or goes back to its earlier version.
A message it sent stays sent.

## Why is this here

`tico origin show <ref>` (`GET /api/v2/origins/{ref}`) says why a task or a bot's message is on your list.
The ref is a task id (or its first eight characters) or a message id. The answer names who made it, its
cause (the automation that opened it, the org rule that asked for it, the parent task it came from, or the bot that filed
it), how many items that cause made in the last seven days and how many are still open, and up to three commands that
would stop the source: turn an automation off, retire a rule, close what a bot filed, pause the bot, or file a task for
Agent Ops to fix the bot's source. Each command is a `tico` line you can run as it is. A ref you cannot read is `404`.
The filer is shown under the same teammate visibility rules as the task or conversation.
An automation you cannot open appears as “an automation”, with its details, counts and commands omitted.

`tico needs-you show [--kind task|ask|paused]` (`GET /api/v2/needs-you/summary`) gives the same count as
Needs you, split by kind and by the bot that put each item there, with this week's and older counts. Use it first when
the list looks too long: the numbers come from the same query as the list ([Needs you](tasks.md#needs-you)).

## Proposals

**Every proposal is shown for what it is.** The card's title is the server's own plain sentence (what changes and for
whom, never the bot's words), e.g. "Security Engineer: read-only on tico (was write). Loses access to tico-site
and tico-docs."; a route with no sentence of its own still gets plain words ("Make a change to bot Ops"), never the method
and path, and a setting's raw value ("all", "own") is never read out as a word: a field that holds a name (a model, a
title) shows it, any other only names the field. An automation, task, bot or key is named as the app names it
("Delete the automation “Receipts” of Cara (already switched off)"). A card Agent Ops makes while acting for you adds,
after the title, the work it was on (the task and who asked for it, or your chat with it; a task you may not read is
named only by who asked; a task that is gone, by its id) and why it waits for you, from the rule that made it a card (deleting an automation, who holds a key, a bot's repositories, spending limits). A repository card made before this wording is titled from the request
it sends, with its old line under Details. Under a closed **Details** are the method, path and the request body as a key: value list (a long value is folded
behind "Show more", never cut). The words a send carries (a message, a comment, a support request) show on the card
itself, whole, since they are what you approve; for an answer the card shows the ask, and for a task update the exact
field changes. Only routes
on an allowlist can be proposed (never tokens, sign-in, runner enrollment, this assistant or anything that returns a credential);
the path must be plain (`/api/v2/...` without `//`, `..`, `%` or `\`), and exactly that path runs. Only the status and an
error's detail are kept of the result, never the answer's body.

**What is never done from chat is proposed, and only your click runs it:** anything
the "Never on your words" list above names, and everything while the owner's switch is off. The assistant calls `tico assistant propose` (`tico_assistant_propose`, `POST /api/v2/assistant/actions`)
with the exact API operation. That leaves a **pending action** and a Confirm / Cancel card in your DM. The server
refuses these operations when the assistant tries them itself without your cited words (`403 confirm_required`). **Confirm** runs the recorded
operation through the same routes with *your* credential, once (a claim makes a second click a `409`), and
records `assistant.action.confirmed` and the operation's own events via assistant. A task change proposed without the
task's `version` is given the one the task has (a change in between is still a `409`), and `{"status": "closed"}`
is taken as the close it means (`close: true`), so such a card runs, including one stored before this rule.

**A bulk card can hold an automation change and an org rule too.** `POST /api/v2/assistant/batch` takes task changes,
comments, links, answers to bots' asks, `PATCH /api/v2/automations/<id>`, `POST /api/v2/rules` and
`POST /api/v2/rules/<id>/retire` (the rule stop). Each step runs as you through its own route, with your rights; a step
the Assistant may never make on your words (the list above, or a rule that sets the Assistant's own switches) is refused
when the card is made.

**The Assistant's own background run** (a routine of its own) may put a card in your own Assistant DM with
`tico assistant propose --for human:<id>`. Only the Assistant bot may do this, for that person, at most five cards a day
per person. The card is yours: it runs only on your tap, as you, and says the Assistant
proposed it. Any other bot, or a person naming someone else, gets `403`.

The same run may send you **one morning message a day**: `tico assistant morning --for human:<id> --body "<text>"` (`POST
/api/v2/assistant/morning`, `tico_assistant_morning`). It is a plain message in your own Assistant DM, from the
Assistant, with no card and nothing to confirm: what you can do today to move your goals. The server allows one per
person per company day (the company's clock, not UTC); a second that day is `409 already_sent_today` and says when the
next can go. It may name its `items` (`--item <id>`, the ids of the tasks, files and pages it names): one with the same
set as your last morning message in 30 days is not sent (`409 same_as_last`), and one with none is never held back. The
set is kept as a hash in the `assistant.morning` audit row. Only the Assistant bot may send it, for an active person;
other callers get `403`, and a person who is gone or signed out gets `404`.

Any teammate, person or bot, can withdraw a Confirm card that still waits (`tico assistant withdraw <id>`, `POST
/api/v2/assistant/actions/{aid}/withdraw`, or `tico_assistant_withdraw`; `tico assistant proposals` lists the waiting cards
with their ids). The card is marked withdrawn and never runs, and the owner's DM says who withdrew it, with the reason if
one was given. Only the card's owner can confirm it, and the owner can still Cancel it.

**Many at once is one card.** Clearing your Needs you (closing twenty stale tasks, answering a bot) is one bulk card,
never one each: `POST /api/v2/assistant/actions` with path `/api/v2/assistant/batch` and body
`{"actions": [{"method": "POST", "path": "/api/v2/tasks/<id>/done", "body": {...}}, ...]}`, 1 to 100 task changes
(`/api/v2/tasks/<id>` and its `done`, `move`, `owner`, `snooze` and `unsnooze`), comments, links, answers to asks
(`/api/v2/tasks/<id>/asks/<requirement>/answer` or `give`), automation changes and org rules, and nothing else (`422`).
An ask that was not put to you is refused (`403`), so a card never lists anyone else's. A card never carries an OK.
One **Confirm** runs each step in order through its own route, as you; a step that fails
does not stop the rest, and the result lists every step's status (`result.items`) with the failures summed up in
`result.error` ("2 of 20 did not go through: ..."). It is `failed` only when none went through. The bot cannot confirm or cancel
(`403`; a confirm run carries a credential made at click time, bound to the stored method and path, valid for two minutes and then failed), a personal API token cannot either, another human sees `404`, and an unconfirmed proposal expires after
24 hours.

Use `tico_assistant_read` and `tico_assistant_send` (CLI: `tico assistant read|send`) with your personal token.
`tico_message_send` also accepts `assistant`; it uses your own DM. Other humans' DMs remain private,
and Confirm and Cancel still require your own click in Tico.

## Replies to delegated questions

When the Assistant asks a specialist bot a question, its answer comes back to the Assistant thread where you asked,
even after the Assistant stops waiting. The CLI can wait inline for up to 180 seconds.

When you ask to hear the next reply, the Assistant can add `--watch` to `tico message send` or `tico task comment`
(`watch: true` in the matching tools and API bodies). The first reply you can read wakes the Assistant in the same
thread, including when a teammate sends it through their Assistant or another agent acting as them.
A watch fires once. A task watch follows the task. In a conversation, a reply linked to a different
message leaves the watch open.

## What it has learned

Tell it how you like things ranked and summarised ("launches matter more than hiring news", "numbers first") and it
saves that as one short line in your own words and says so in its reply. **What it has learned**
(`/learned`) lists everything it saved about you, under **About you**; edit a line or delete it there (delete
asks once more). Only you and your own Assistant's turns read this layer: not the owner, not administrators, not a query,
not another person's Assistant, and not a bot doing other work for you, Agent Ops included. The audit log names an
entry by id, never by its words. It goes with you: it stays yours if you become the owner, and back again.

Each turn in your DM is handed the layer as it is when the turn starts, so a line you delete is not used from the
next reply on. It holds up to 100 lines of up to 280 characters; saving the same line twice keeps one. The Assistant
only adds: editing and deleting are your own clicks. Nothing about the company is in it: the owner's Assistant also has the company layer (the vision,
the company's live goals and what the owner taught it about the company).

## When the Assistant is off

While the Assistant is off, its place at `/` shows one line: the owner's has **Turn on**; anyone else's says to ask the
owner. ⌘J (the mark on a phone) still goes there.

Each question is one ordinary turn. It costs no more than any other message to your Assistant, and it acts only as you,
as everywhere.

## API

Stable v2 (`GET /api/v2/openapi.json`, tag **Assistant**). All signed-in humans; the confirm and cancel routes need your
own session, not a personal token.

| Request | Answer |
|---|---|
| `GET /api/v2/assistant` | `{"available", "state", "bot", "name", "can_turn_on", "room_id", "messages": [...], "has_more", "next_before", "execution", "actions": {id: action}, "pending": [...]}`. Creates your DM the first time. `execution` is the assistant's current run (null when idle): show a thinking state while it is set and poll again. A message whose `refs.action` names an id in `actions` is a Confirm / Cancel card; `refs.links` lists what it linked. |
| `GET /api/v2/assistant/info` | `{"available", "state", "bot", "name", "can_turn_on", "room_id"}`: the same without the chat, what an app reads to start. Creates your DM the first time, as the full read does. |
| `GET /api/v2/assistant/feed?days=&tz=` | `{"tz", "days": [{"day", "mine": [task], "done": {"count", "at", "tasks"} \| null, "notices": {"count", "at", "items"} \| null}], "blockers": [{"id", "line", "since", "until", "bot", "period"}]}`: what your chat shows beside its messages, newest day first (`days` 1 to 31, 14 by default; `tz` an IANA name, UTC by default). Counts are the whole day; each list holds at most 50. Only notices you may read are listed or counted. Your own signed-in session only: not your Assistant, not a personal API token (`403`). |
| `POST /api/v2/assistant/messages` `{"text", "place"}` | `{"message"}` (with `held` or `rule_warning` when the org rule check has something to say). The bot is working on it: poll `GET /api/v2/assistant`. `"place": "updates"` always takes a turn, handed the recent updates you may read. `409 assistant_off` when it is off. |
| `POST /api/v2/assistant/turn-on` | Owner only. `{"bot", "state", "restored", "placed"}`. |
| `POST /api/v2/assistant/actions` `{"summary", "method", "path", "body"}` | A proposal `{"action": {...}}` (what the assistant's tool calls). |
| `GET /api/v2/assistant/actions/{id}` | `{"action": {"status": "pending"\|"running"\|"done"\|"failed"\|"canceled"\|"expired", "result": {...}}}` |
| `POST /api/v2/assistant/actions/{id}/confirm` | Runs it as you. `{"action": {...}}` with the result of the operation. A card that makes a new computer's one-time code also answers `shown_once: {code, expires, operator}`, to you only: the code is not stored on the card or in the DM. |
| `POST /api/v2/assistant/actions/{id}/cancel` | Drops it. |
| `GET /api/v2/needs-you/summary?limit=` | `{"actor", "total", "this_week", "by_kind", "by_bot": [{"bot", "count", ...}], "bots_left"}`: the Needs you list's own count, split. |
| `GET /api/v2/origins/{ref}` | `{"ref", "kind", "id", "title", "created_at", "made_by", "task", "cause", "siblings", "stop": [{"how", "command", "note"}]}`: why an item is on your list. |
| `GET /api/v2/assistant/learned` | `{"personal": [entry], "company": null}`; for the owner, `"company": {"vision", "description", "priorities": [{"id", "title", "status"}], "entries": [entry]}`. An entry is `{"id", "layer", "text", "created", "updated", "taught_in_chat"}`. Not yet in the stable contract. |
| `POST /api/v2/assistant/learned` `{"text", "layer"}` | Saves one line (`layer` is `personal`, the default, or `company`: the owner only, on their own or in their own Assistant DM; `403` for anyone else and any other Assistant). `{"entry"}`; the same line again returns the one already there; `409 too_many` past 100. What the bot's `tico assistant learn` calls. |
| `PATCH /api/v2/assistant/learned/{id}` `{"text"}`, `DELETE /api/v2/assistant/learned/{id}` | Your own click only (`403` for a bot's turn); someone else's entry is `404`. |

Names come with ids (`sender_name`, `owner_name`, and an `actors` map), as elsewhere in v2. A custom frontend (see
[custom-frontend.md](custom-frontend.md)) can embed the Assistant with these routes alone.

## For the assistant bot

Its rulebook is one page, `templates/catalog/assistant/AGENTS.md`: the routing table (answer a question from the record
itself, make a one-call change as you, hand real work to the bot that owns it with `tico task create --owner`), its
authority (never beyond you, never an OK, a card for what the server holds) and its receipts (one line per change with
its link and how to undo it). Replies are concise by default and include the detail the request needs. Its playbooks
are procedures it opens when a job needs one, never before each turn: `jobs.md` (the command per job),
`assistant-chat.md` (cards, clearing a queue, goals), `acting-for-them.md` (bots' questions, inbox routines, email),
`tico-map.md` (how Tico is organised) and `daily-sweep.md` (the morning message). Its MCP tool listing (`tools/list`)
includes the tools those files name and other common work tools
(`ASSISTANT_TOOLS` in `clients/commands/_access.py`), while every tool offered to any person is offered to the
Assistant by name, through `tico_find`/`tico_call`, and through the `tico` CLI; the server's gate
(`backend/route_policy.py`) and each route's own checks decide what runs. They live in the bot's repository; edit them
there or through Agent Ops.


The Assistant can query Tico with read-only SQL, use calendars, write docs and update tasks with the signed-in person's
access. For Slack, it can find linked channels the person can read and search or open messages synced to those threads.
Its screenshot reader downloads the chat attachment with the same scoped access it uses to read the conversation.
