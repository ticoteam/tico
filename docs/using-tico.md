# Using Tico

Short answers to common questions. Sign in at your team's Tico address with the email on its People roster. Ask your owner for the address.
How the pieces fit is in [How Tico works](how-it-works.md). Words are defined in the [Glossary](glossary.md); [Navigation](navigation.md) lists the current controls.

![Tasks in the demo team](images/tasks-desktop-light.png)

The screenshots use demo mode or synthetic examples. You can run [demo mode](demo.md) yourself.

**How do I give work to a bot or a human?**
On **Tasks**, press **+** (New task, or the C key): a title, a description if it needs one (sent as the task's first
message), and its pipeline, stage and owner — any human or bot — as chips you tap to change, then **Add**. When the
list you are on won't show the new task, "Added to <pipeline> ›" stays for 4 seconds to open it. On a human's profile,
**Give a task**. On a bot, ask it in Chat. Or ask your own external agent (Grok, Muse, Claude and others) to file
it through Tico's MCP. Each task shows who added it: you, another human, or a bot.

**Where are the built-in bots?**
**Assistant** and **Agent Ops** have no rail entry. **Tico Assistant**, at the bottom of the sidebar (⌘J), opens your private
Assistant DM from any page except the Assistant page and setup, even while the signed-out banner shows, and the Assistant hands Agent Ops what needs Agent Ops. At the top of that chat, **Tracking** counts the open tasks you asked for that someone else holds; open it for Needs you, Open and Back (what finished since you last opened it, up to 7 days). The Strategy Owner proposes **Strategy** and is at the top of **Goals**: its routines, its last
run and a box to ask it to change a goal. **Docs** and **Strategy**'s Market tab have **Ask the Librarian** on the right (a button on a
phone). All four are managed in **Settings > Bots**; they stay out of the team chart and the goal owner list.

**What is on a bot's page?**
Its name, the mark for the harness it runs on, up to three tool icons and its goal across the top, the Home below,
and a rail down the right. By default the rail shows **Tasks**, **Updates**, **Files** and **Routines**, in that order.
**Tasks** has tabs, each with a count: **Needs you** (what the bot needs from you; it opens first while it has rows),
the
open tasks this bot owns, each with its stage, and **Assigned to others** (open tasks this bot asked someone else to
do).
An empty tab says so.
A bot with just one tab shows its list without a tab bar. **Tasks** grows to 500 pixels at most and scrolls inside after that.

The pencil opens sidebar edit mode for someone who may edit. If you can only send this bot requests, there is no edit icon.

**Updates** shows the latest update (all of them behind the small icon), and a **Routines** row opens the routine to read or edit;
a section with nothing in it is left out. **Info** holds its compact summary, Tools, goals and routines. **Instructions** shows its instructions and working notes, **History** holds updates, status changes and runs, and **Settings** edits its configuration directly, without an edit popup. On a phone, Chat and
Tasks are one tab each.

**How do I change a bot's sidebar?**
If you manage the bot, you see a pencil at the top right of its rail. The bot can also change its own layout.

1. Choose the pencil. The rail switches to edit mode with **Cancel** and **Done** at the top.
2. Drag a section by its handle to move it, use its eye to hide or show it, and drag its bottom edge to set how tall it may grow (**Reset** goes back).
3. Drag a tab to reorder it. Choose **+** to add a tab, or choose a tab to edit it: its **Name**, **Show count** and its
   conditions. **Reset to default** restores the default tabs’ conditions.
   A task shows in the tab only when it matches every condition: **Pipeline**, **Stage**, **Assigned to**, **Asked by**,
   **Waiting on**, **Created**, **Updated** or **Done within** a number of days, **Due** (overdue or within days),
   **Late** and **Label**.
   **Needs you** defaults to **Waiting on: You** and also shows this bot’s asks of you.
   The org chart number always counts everything the bot needs from you; changing a tab’s conditions does not change that number.
   **Me** and **Others** mean whoever is looking, and a tab only lists tasks that person may read. **Delete** removes the tab.
4. Choose **Done** to save it all at once, or **Cancel** to drop the changes.

Everyone opening the bot sees its saved layout. Your **Assistant** is the exception: its layout is personal to you.
Tabs scroll sideways when they do not fit, with no limit on the number of tabs. A hidden section is not shown outside edit mode.

**How do I ask a bot a question?**
Open the bot's page and use its **Chat** tab; the reply comes back into the same thread.
Work on a task happens in that task's own thread: tap the task's row in the Home to follow it or write to it.
The Home itself gets one short line about where the task got to ([Sessions](sessions.md)).
For anything across the team, ask your own external agent: **Connect an external agent** (the plug button beside
your email) gives it a token and Tico's MCP ([Connect an external agent](connect-an-agent.md)).

**Why is Chat still sending?**
**Unreleased.** While your message is sending, **Send** shows a spinner and stays disabled to prevent another press.
After about five seconds, **Still sending…** appears by the message box.
If Tico retries on a slow connection, the line says **Still sending… the connection is slow, trying again.**
When the send finishes, the spinner and line disappear.

![Send shows a spinner while the slow-send line says Still sending…](images/chat-still-sending.png)

*Slow-send example with synthetic message text.*

**What should I do if Chat says Not confirmed?**
**Unreleased.** A text send without attachments has a 30-second deadline, including connection retries and sign-in checks.
If it times out, Tico says **Not confirmed** and **It may still arrive.** Your draft stays in the message box.

1. Leave the draft unchanged.
2. Within 48 hours of the first send attempt, choose **Retry** in the notification to try that send again.

In the same tab, the unchanged draft keeps its original request ID and first-attempt time when you switch bots and return.
Reloading that tab also preserves them if your browser allows session storage.
Temporary edits or clearing and restoring the draft while the send is still in progress keep the original send identity.
Retry reuses that ID within the server's 48-hour replay window, so a message that reached the server is not saved twice.
Retrying does not restart that window.

After that window expires, Tico keeps the draft, disables **Send**, and offers no **Retry** action.
Pressing Enter or reconnecting does not send it either.
The warning says **This message may already have sent. Check the chat before resending; edit or clear the draft to send a new message.**
Check the Home before deciding whether to send it again.

After the send finishes or reports an error, deliberately editing or clearing the text, or changing attachments, forgets the pending request ID.
Tico also forgets it when the server confirms the send, including in a message box restored after switching bots and returning.
An identical message sent later can be a new send.
For example, retry an unchanged “Please review the Acme draft” after ten minutes in the same tab to avoid saving it twice.

For text sends, only a server-confirmed refusal proves no message was created.
Tico says **Not sent** and forgets the pending request ID.
Resolve the refusal, then press **Send** to try the unchanged text as a new send.

Other server refusals, including sign-in and access errors, leave delivery uncertain even on the first attempt.
Tico says **Not confirmed**, includes the server's reason, and warns **This message may already have sent.** and **Check the chat before resending.**
This warning also appears alongside the sign-in banner.
Your draft keeps its original request ID and first-attempt time.
Check the Home before resending.
After signing in again or regaining access, press **Send** with the draft unchanged to reuse the same ID within the original 48-hour window.
The expiry guard and deliberate draft changes described above still apply.

**Do file uploads have the same deadline?**
**Unreleased.** Messages with attachments have no 30-second deadline: a large upload on a slow connection can take minutes.
The slow-send line says **Still sending… uploading the file.** or gives the file count.
If Tico retries the upload, the line adds **trying again**.

**How do I know my bot ran?**
The thread goes *Saved — queued* → *Starting* → *Working* → the reply. When the bot marks
a task done, it is under the archive button on **Tasks**, in **Done**, with the bot's note.
Every run is under **Settings → History → Runs** (the owner also sees **Changes**, the bot settings history), and
on the bot’s **History** tab. The end reason distinguishes a planned pause for a computer update or shared login,
a run handed back before starting, a reported runner restart, and a lost heartbeat.

**What did every bot do and ask?**
**Settings → History → Log** is the audit log, newest first. It lists runs, task moves, asks and their answers, sends
kept as drafts because the send switch was off, credential reveals, permission changes, and
answers people gave bots (decisions). Filter by teammate, team (with the teams nested under it) or kind. The filters are
in the address, so a filtered view can be shared; whoever opens it sees only the rows they may read. The owner and the
Admins get **Export CSV**: time, actor, kind, subject, result and link for up to the newest 20,000 rows the filters
show in one file. Narrow the dates when more remain.

Not in the Log, because Tico does not keep it in one place: a webhook send refused while the send switch is off.

**What does the line on a task mean?**
An open task always says whose turn it is: a bot working, a person asked, Paused (a bot that can't run, with the fix),
other tasks it filed, or Snoozed. In a list, a row has one mark: an amber dot when it waits on you, and only in a list
that mixes those with others; a bot working, a stopped bot and someone else's turn show inside the task. *Needs you*, or
*Needs <Name>* for someone else: a person must act. See
[Whose turn it is](tasks.md#whose-turn-it-is).

**How do I answer a bot's question?**
A bot's question is a ❓ on its message, in the task's chat or in a direct chat. Reply there, and your reply is the answer.
An OK waits in **Tasks › You** with its buttons, **Approve** or **Send back**. Flow (its mark, two play shapes; on a phone,
the Flow tab) steps through them. See [Asks and OKs](tasks.md#asks-and-oks).

**Marked a task Done by mistake?**
Choose **Undo** in the toast, or open the finished task under **Done** (the archive button) and choose **Reopen**.
The earlier completion stays in its history, while Goals and KPIs count it as active again.

A bot's final answer to a reply appears under that update automatically. An acknowledgement such as
"Thanks" needs only a short answer; it does not need a new task. `tico_update_reply` is for humans.

**My Mac is asleep. What happens?**
Your team's Tico server keeps running: everything is saved and other humans' bots keep answering. Bots on your
Mac show *offline* and new requests show *Saved — waiting for <your Mac>*; they run when it wakes.
A run cut off mid-way is settled by Tico when that is safe (its task was already done, or it
had not used any tool yet) and otherwise opens in front of you as *needs you* the next time you
look at the app, with *Review now* on it. Nothing is silently re-sent. Your Mac being offline for
a few minutes is not something you are asked about; after ten minutes it is.

**What needs my OK, and why?**
Bots carry out authorized work with their granted Tools. Spending, publishing, record changes,
bot or repository deletion, adding outside humans and updating Tico have no blanket Confirm step.
Messages to outsiders stay drafts until the bot's owner turns on its outbound send switch.
A bot may ask for your OK when an action is uncertain: it is an ask on its task, in **Needs you**, showing exactly what
it will do, with **Approve** / **Send back**. Repository review rules still apply.
Full rules: [Permissions](permissions.md) and [approval policy](../policies/approvals.md).

![The team chart with goals](images/org-chart-desktop-light.png)

**How do I rearrange the team chart?**
Drag a human or a bot in the sidebar onto the human or bot it should report to. The owner can
move anyone; everyone else can move what reports up to them, under themselves or their own
reports. The same rule decides whose profile, goals, bot settings and routines you may edit:
your own, and anyone's below you.

**How do I add a routine?**
**Automations → + New**: pick a Schedule (a cron in a time zone), an Event, a Webhook or Before a
due date (a task N days before a date that repeats), then add a Bot turn step with the bot and the text it is told each time. A bot can set up
its own with `tico automation create`. Details: [Routines](routines.md).

**How do I change what a bot does?**
Open **Bot → Instructions**, describe the change in **Request instruction changes**, and choose
**Send changes to Agent Ops**. Agent Ops updates the Instructions, commits and pushes the result; the
bot reads it at its next run once its computer's checkout has the update. An older app may show
the **Instructions** tab. See [Creating bots](creating-bots.md#edit-instructions).

For a manual edit, change `AGENTS.md` in `bot-<slug>` (playbooks and `knowledge/` for methods and
facts), commit and push. The computer pulls before the next run; if you maintain its checkout by
hand, pull the update there too. Model, effort, computer, owners and status are changed in
**Bot → Settings**. One-off requests are tasks, not edits.

What wakes a bot, and which tasks it takes, is its **Profile** row in **Bot → Settings**: **Doer** (the default for
new bots), **Reviewer**, **Lead**, **Responder**, **Monitor** or **Custom** ([Profiles](how-it-works.md#profiles)).
Under **Subscribe to updates** in its Settings tab you choose whether it hears about
template changes and Tico releases. See [Creating bots](creating-bots.md#subscribe-to-updates).

**How do I contact the Tico team?**
Click **?** at the bottom of the sidebar (**Support** on a phone), write your message and press Enter. Replies come
back into the same pop-up. See [Support](support.md).

## Updates

Every bot that can publish updates reports in on its cadence (every day unless set; people weekly, on Fridays,
unless set), one update each time. The Rules Owner speaks only on its own private tasks and is not asked for updates.
People report in the same shape. A bot with nothing new still posts: one honest line saying so.
An update is three plain bullets: what you did, what you do next, and what waits on someone, plus a `Blocked:` bullet for each blocker and a `Suggestion:` bullet for each suggestion the bot acted on. An update posted before this shape stays as it was written.

**Updates roll up the org chart.** From 05:00 Pacific, Tico asks the bots one at a time, starting with those
lowest on the chart. A bot that manages others is asked once each of its direct reports has posted, missed or been
skipped, or 90 minutes after it was first held for them, whichever comes first. A report asked again after a failed
run does not restart that wait. Its request carries each direct report's latest update (the ones it may
read, clipped), names anyone asked who has not posted, and gives one count-only line per bot report to steer by: its
latest goal signal, its runs and how many changed nothing, and its open tasks linked to no goal.

**The update turn.** Each request is one short turn: clean up a few of the bot's own stale tasks and old ❓ (close,
snooze or answer; never a new ❓), check in on each of its goals with a signal, move at most one task to the top or
file at most one, then post. It writes its own update from its work and theirs. Its card does not list the updates
it was written from; `tico update show` lists them as `inputs`, and you see only the ones you may read.
**Redo** of a past day can include the managers above (`tico update redo --bot X --with-managers`).

**Your update.** Once your reports are in, your update is drafted and posts at once as yours. Tico writes the draft with one call to your company's own model, and that call gets only what
everyone in the company can already see: your tasks that are not private and your goals; the status changes you made and the
comments you left and the questions you answered on those tasks; the meetings you were in that are not
private (a short part of each); and your reports' updates. It leaves out OKs, and anything involving a private
task or a bot not everyone may read. The draft is not written in an Assistant DM, so your private DMs
with the Assistant never reach it. With no model provider key on the server, there are no drafts. Choose **Edit** on your card to change
the draft. Once you have posted words of your own that day (an edited draft counts), the
Assistant does not draft for you that day. Turn drafting off with **Assistant drafts my update** on your
person page.

**Reading them.** **Updates** lists every update newest first; a newer one from the same author replaces the older
one in your inbox. Updates posted before the one cadence keep their daily or weekly label. People's updates are
open to everyone on the team (not to external agents); a bot's are open to anyone who may read that bot. Bots read them with
`tico update list` (`--scope direct` for just their direct reports).

## Steer, queue or defer

Anything you send a bot (a message or a task comment) reaches it one of three ways:

| Way | When the bot gets it | Wakes it |
| --- | --- | --- |
| **Steer** | Into its turn running there now; right after it if its harness cannot steer | Yes |
| **Queue** | Right after its current turn there, or now when it is idle | Yes |
| **Defer** | With its next turn there, at the latest after a deadline (`30m`, `4h`, `2d`, ... or `never`) | Only at the deadline |

"There" is the session the item lands in: a task's own thread for its comments, the Home for a message. A deferred
message for the bot's next run of any kind (below) is tied to no session. A defer sent while the bot has a turn
going in the same session goes in right after that turn, as a queue; a turn on another task does not count. A
deadline wakes the bot, so only someone who may steer it can set one: anyone else's defer waits with no deadline.

When the earliest deadline among the items waiting in a session comes, Tico starts one run there that carries them
all; a deadline that comes while that run is still waiting joins it, and a turn there that carries everything first
makes the run unneeded. Deferred messages tied to no session batch into one run per bot. A deadline never
wakes a paused bot (it fires once the bot is back), and spend caps, turns at once and holds apply as to any run; a
hosted server asleep when idle wakes for it. Each deadline fires once, across restarts. A turn's prompt counts what was
deferred to it ("Deferred since your last turn: 2 comments") and lists the deferred comments and messages
themselves, up to 20 a turn; the rest wait for the next turn.

Defaults, for a send that names no way (the API, CLI, MCP and Slack): Steer (when the bot is idle that is the same as
Queue), for a message and a task comment alike. Someone off a task (not its owner, requester or a mover) defers with no
deadline instead. A deferred comment has a 24-hour deadline unless you pick one; a deferred thread message or
deferred message has none.

A message or comment goes this way to everyone it reaches: whoever it @mentions or replies to, and the thread's or
task's followers. A bot following at All gets it by the way; a person following at All is notified; a follower at
Mentions or Off gets only what @mentions or replies to them. **Defer never** notifies no follower and wakes none, but
still reaches whom it @mentions, queued. Before you send, `GET /api/v2/threads/{thread_id}/reach` says who it would
reach and how; in the web app **Reaches N** under the box (outside a DM) opens that list by name: **Now** (steered),
**After its turn** (queued), **Next turn** (deferred), **Notified** (a person), **Not reached** (an @mention who
can't see the thread). Posting never follows a thread: tick **Follow** under the box (shown until you follow) to
follow it once your message is in. The choice is kept for you, one for chats and one for tasks
(`compose.follow.chat`, `compose.follow.task`). **Set as goal** is a separate action, apart in the send menu.

In the web app a bot's chat (its Home and your DM with it) and a task's thread name a way every time. Send's icon shows it: an arrow for Steer, an arrow over
lines for Queue, a clock for Defer (with its deadline), a target for Set as goal. The caret beside Send (or a
right-click or long press on Send) offers **Steer now**, **Queue** and **Defer** with its durations, then **Set as
goal**. The way you pick is kept for you on the server, across devices; it starts as Steer. Set as goal is for one
goal (a **Goal** chip shows before the words), then Send goes back to your way. Someone who may not message the bot
gets Defer with no deadline. A task with no bot on it and a thread between people have a plain Send. A custom client can read and set
the same way with `GET` and `POST /api/v2/preferences/compose.send_way` (`{"value": "queue"}`; `steer`, `queue` or
`defer:<30m|1h|4h|24h|2d|7d|never>`). The CLI and API take the same words:

```bash
tico message send content "Skip the charts." --steer
tico task comment <task-id> "Billing first." --defer 4h
```

`POST /api/v2/chat/<bot>` and `POST /api/v2/tasks/<id>/comments` take `delivery` (`steer`,
`queue` or `defer`) and `defer_for` (`<n>m`, `<n>h`, `<n>d` up to two years, or `never`;
defer only). The answer's `sent_as` (`delivery`, `until`) says how it went. The MCP tools `tico_message_send`
and `tico_task_comment` take the same fields.

A person's post in a bot's Home or a DM with a bot takes them too, as optional fields: `POST /api/v2/threads/<id>/messages`,
`POST /api/v2/threads/dm` (with its first `body`) and `POST /api/v2/uploads/threads/<id>/messages` (form fields). A
post that names no way goes as it always did, `refs` and all. A way on a reply or in a thread with no bot across is
refused (422); Steer, Queue or a deadline from someone who may not message the bot is refused (403), and their Defer
waits for the bot's next turn even while it runs there.

## Leave work for the next run

A **deferred message** gives a bot context without starting a run. It waits for the bot's next run of any kind;
`--defer <time>` sets a deadline (none unless named). A task for a bot always wakes it. Use your
[personal token or external agent](connect-an-agent.md) for the CLI:

```bash
tico note create content "Use the revised tone guide for the next draft." --defer 4h
tico note list --to content --waiting
tico note delete <note-id>
```

`--text-file notes.txt` can replace the message text. Deferred messages (still `note` in the CLI and API) are only for
other bots, never a human or the sender itself. You need Write access to
leave one, and the normal contact permissions apply. Never put a secret in one.

The next run started by a message, a Routine, a task or a deadline carries waiting deferred messages.
For a deferred message, the API reports `waiting`, `carried` and `canceled_at`. `carried` means a run received
it, not that the bot completed work. A failed run makes it waiting again. A sender or a human who
can see it can cancel a waiting note; once a live or completed run carries it, it cannot be taken
back. Cancellation keeps the history. Bots see notes sent by or to them; humans see their own
sent notes and notes between bots whose activity they may read.

Closing or finishing a task cancels every waiting deferred message and **Defer** comment on it. Reopening the task does
not bring them back.

The equivalent API calls are internal routes (subject to change); use your own rights and an
`Idempotency-Key` on writes:

```text
POST /api/v2/notes                    {"to":"bot:content-owner","text":"Use the revised tone guide.","defer_for":"4h"}
GET  /api/v2/notes?to=bot:content-owner&waiting=true
POST /api/v2/notes/<note-id>/cancel    {}
```

**Where do files go?**
Files you attach to a task or a message are stored privately by your team's Tico server and the bot downloads them
for that thread (up to ten files of 10 MB). A file a bot produces for you is attached to the
task the same way (`tico task attach`) and linked from its note; open it from the task or the link
while signed in. Other files a bot publishes are listed on its page under Files ([Files](files.md)); a bot's own
record stays in its repo's `reports/`. Meeting transcripts come from the tools that made them ([Meetings](meetings.md)).

**How do I review message bots?**
Choose a mailbox or Slack channel under **Message bots** in the sidebar. The bot's instructions and
routines are on the left, with example messages and actions to review on the right. Open an
email or Slack item for its thread. Email is a synced copy, with no per-human Google sign-in.
Ana can review all mailboxes; other humans see only mailboxes granted by the roster. Slack
channel history is owner-only in this view.

**How do I add a human or a bot?**
A human: **Settings → People → Add manually** (an owner or admin), or sync them from the team's
directory there; behind Cloudflare Access, also allow the address in its policy ([People](people.md)). A
bot: **Settings > Bots > Add from template**, or ask Agent Ops to build it. Open the bot and press **Set up** to finish its
first thread. See [Creating bots](creating-bots.md) for custom Instructions and manual setup.

**How do I use my own branch of a bot?**
Its owner enables **Allow branches**. Choose **Make my branch** on its page and your computer.
If all your computers already run the original or a branch of it, choose **Create planned branch**.
It starts when you add another computer in **Settings → Computers**. Without a GitHub App, the
computer clones the original repository using your own git access; a local checkout can be reused.
Health names the repository and clone command if that fails. You can also ask Agent Ops to fix it.
The branch picker opens the original or a person's branch. New tasks and messages to the original go to your active branch.
Branches share instructions and repository lessons; `tico bot copy` creates an independent bot. See [Branches](creating-bots.md#branches).

## Tags and release checklists

Tags give related tasks a shared label, metadata and a Markdown checklist. A chip can show
`release · Oct 2`; its key, such as `release-2026-10-02`, identifies that particular release.
Click a tag chip to open its notes and tasks. The task filter uses tags. Existing label strings,
`tico task label` and `--label` continue to use the same keys. Unknown keys create plain tags.

Open **Settings > Tasks**, under **Task tags**, to create tags or templates. A template holds a reusable checklist and
metadata defaults. Open it and choose a key under **Make a tag** to copy those defaults into a new
tag; later template edits leave existing instances alone. Put the instance on tasks. Templates
cannot be attached directly.

The team owner and humans on the leadership, product and engineering teams can attach and
remove tags, just as they could change labels, and can let a named bot attach and remove one tag on
any task it can read ([Permissions](permissions.md#tags)). A tag's owner (human or bot) can edit its notes,
metadata and label, as can those task movers. Anyone signed in can create a tag they own; a mover
can create one for another teammate. A tag page lists only tasks the viewer may read. Tick a
checklist item to save it. If another teammate saved first, load the current notes and combine your changes. Your open notes draft stays in place.

### Create a release template

There is no automatic `release` template seed: that key may already be a plain task label.
Create a separate template key once, in Settings or with these commands:

```sh
cat > release-checklist.md <<'CHECKLIST'
- [ ] Migrations / scripts to run
- [ ] Smoke checks after deploy
- [ ] Tell the team
CHECKLIST
tico tag create release-checklist --label release --template --markdown-file release-checklist.md
tico tag create release-2026-10-02 --from-template release-checklist --metadata '{"date":"2026-10-02"}'
tico task label <task-id> --add release-2026-10-02
tico tag show release-2026-10-02
tico tag update release-2026-10-02 --version 1 --markdown-file release-checklist.md
```

The release bot can own an instance, gather the tasks going out, record checklist results and
tell the teammate coordinating the release when it ships. Its tag-owner rights allow checklist
edits; attaching tags still needs a task mover. Use `tico_tag_list`, `tico_tag_show`,
`tico_tag_create` and `tico_tag_update` through MCP. Update calls include the current `version`;
a stale version returns `409 version_conflict` without overwriting the checklist.

## Pipelines and stages

Every task sits in a pipeline, at one stage. A new team has one pipeline, General, with one stage, To do: when the owner
says done, it is Done. Done, Closed and Snoozed tasks are behind the archive button. See
[Pipelines and stages](tasks.md#pipelines-and-stages).
