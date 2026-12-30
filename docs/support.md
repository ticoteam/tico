# Contact support

A human using any Tico can write to Tico support from the app. The message reaches Tico Team (the project's
own Tico), where the Support Agent works it, and the replies come back to the human's app. This page covers what a human
sees, what is sent and kept, and how the project team works the tickets. [PRIVACY.md](../PRIVACY.md) is the statement of what
is sent and kept.

## For a human

**Help**, the **?** beside Search (on a computer, in the sidebar's foot after Search; on a phone, beside Search in the More
drawer) opens a chat with **Tico support**. It is its own conversation, apart from the Assistant: on a computer a panel
over the bottom left of the page, on a phone the whole screen. The **?** again, the panel's **×** or Esc closes it; the
page, the Assistant, a teammate's view or another chat under it stay as they were. The **?** carries a dot when the team
has replied to one of your requests and you haven't seen it.

- It is one ongoing conversation, oldest at the top, opening at the newest message; when messages arrive while you are
  reading further up, it doesn't move you. Your messages are dark bubbles on the right, the team's are on the left, with
  a small name above them when the sender changes (the person who wrote it, else **Tico support**). Lines with the day
  (Today, Yesterday, a date) sit where the day changes. Each message's time shows on hover.
- With nothing sent yet, the chat offers a few ways to start over the box, "Message Tico support". On a server you run
  yourself it also says that setup and configuration help is free.
- **Enter** sends and **Shift+Enter** adds a new line; the round arrow button (labelled Send) does the same. While a
  message is sending the box is locked. If it fails, **Not sent** and the reason appear under the box and the message
  stays in it; nothing has reached Tico support. A sent message appears in the chat at once. Once it has reached Tico
  support, and until a reply comes, a line under the chat says so and that replies usually take under 10 minutes,
  here and by email when your account has one. It is only on screen: it is not a message and adds nothing unread.
- Each reply says who wrote it: **Tico AI** (drawn as an agent) when Tico support's AI answered, **Tico team** when a
  person did. A reply from before HQ recorded that reads **Tico support** and is never shown as a person's. The staff
  member's email stays at HQ.
- Your email, the version and the install ID go with each message on their own; there is no form.
- The trash icon in the header, left of Close, is **Delete chat history**. It asks first, inside the chat ("Delete chat
  history?", Delete or Cancel); Delete removes every one of your tickets and their attachments at HQ and the local
  ticket records, and leaves the empty chat.
- When support is off on the server (demo, rehearsal or `TICO_SUPPORT=off`) there is no **Help** in the sidebar, the menu or
  search, and Settings leaves out **Reports to Tico support**. An old link to the chat says support is off on this server.

Behind the chat, messages are still tickets at HQ, so the team can work them: a message goes to your newest ticket that is
not closed or removed, and starts a new one when there is none. The chat shows every ticket's messages together in time
order.

| Field | |
|---|---|
| Message | Required, up to 4000 characters. Plain text. |
| Email and install details | Your account's email, the version and the install ID go with a message that starts a new ticket. From the desktop app, the app's own version goes with them, labelled apart from the server's. When Agent Tools and HQ share an HTTPS origin, the server uses the Agent Tools key to authenticate the install to HQ over a direct connection. |
| Diagnostics | Off by default. The paperclip (Attach diagnostics) opens **Review and edit**; once attached, a **Diagnostics** line above the box has **Review** and **×** to remove it. Report this attaches them on its own. |
| Computer performance | In Review and edit: how much of each computer's performance history goes with the diagnostics: None, 1 day (the default), 7 days or 14 days. Computers and bots are relabelled as everywhere else in the bundle. |
| Review and edit | Inspect the exact JSON, remove sections, or edit fields. **Check edits** validates and redacts again; **Use diagnostics** attaches the reviewed result. |
| Images | Paste, drop or pick (the paperclip in the box) up to 4 images a message: PNG, JPEG, WebP or GIF, at most 5 MB each (HQ holds a ticket to 20). Anything else stays out, with "Images only: PNG, JPEG, WebP or GIF, up to 4 of 5 MB each" over the box. A new conversation goes in two steps: its words first (images alone say "Image attached"), then its images at once as a message of their own; if only they fail, the conversation stands and they wait as not sent, with a Retry that sends just them. On an open conversation words and images are one message, and images alone are a message of thumbnails. A send with images that fails keeps them, and your words, in the box with the reason. Images show as thumbnails, yours and the team's; a delivered one opens full size, and one still sending shows from your own copy. Your Tico checks the type, the bytes and the size again before anything goes. Only you attach images, signed in at your own browser: not a personal API token, your Assistant or Agent Ops. |

Nothing leaves for HQ until Send. If a capture
expires, the message stays intact and sending fails visibly; use Review and edit → Refresh capture to explicitly replace it.
If HQ refuses an attachment, remove it yourself to send just the message; it is never silently omitted. Images too: HQ
refusing them (too large, not what their type says, a conversation it holds as spam, or an HQ from before them) is "Tico support could not take
those images", never a message sent without them; HQ busy, or its hourly share of images used up, is "Try again later". A send
under the same key again (a lost answer) goes to HQ once: your Tico keeps each message's key and answer for two days. Each message can carry
its own fresh, edited diagnostics without replacing an earlier one.

Diagnostics contain redacted versions, health, computer readiness and last heartbeat, capped server/runner/updater failures,
and capture coverage, and the [Beta features](#beta-features) your team has on or in use (`beta`, by id). From the desktop
app they also carry the app's version (`versions.app`) and the last 200 lines of its log
file (`logs.app`, [Desktop app](desktop.md)). The server groups adjacent repeated failures; failed HTTP requests record only their registered route
pattern and status in the bounded diagnostics buffer. Unexpected exceptions include their type and up to three application
module/line locations, never values, locals or a raw traceback. Browser errors contribute up to 20 groups containing only
kind, time, known script filename, line/column and count. No console text, request bodies, prompts or model output is captured.
These browser groups remain in memory until explicitly captured for an attachment.

### A failed setup step

When a setup step a person started is refused (connecting GitHub, creating a bot's repository, going live, saving a
subscription or key, adding a computer or a cloud machine, a harness update), the server keeps one `setup.failed` event,
which outlasts a restart:

- **a category**: the refusal's code from the fixed list in the code (`github_state`, `github_exchange`, `forbidden`,
  `enrollment`, `server_error`), never a provider's or a program's words;
- **a short detail**: the step as a route pattern (`POST /api/v2/github/app/finish`), the HTTP status, GitHub's status when
  GitHub refused, an exception's class for a fault, and a count when the same refusal repeats within a minute;
- **ids**: who asked, the bot, computer, sign-in or subscription the route names, and a reference (`sf-` and eight hex
  digits) that the answer carries as `error.ref`, so what a person saw can be matched to its row.

A session that ended (not signed in) is not kept. The request's body, query string and headers, the refusal's sentence, an
exception's message and anything a provider answered are never kept.

A computer's own failures are events too: `runner.harness.failed` (the request's id, a category, and the computer's last
error lines as it last reported them, scrubbed on the computer and again on the server), `runner.login.failed`,
`cloud_machine.refused`, `cloud_machine.list_refused`, `cloud_machine.restart_failed`, `cloud_machine.wedged` (restarted,
and it still starts no turn), `bot.go_live_failed`, `subscription.rejected` and `attempt.auth_rejected`. A computer's log file itself never leaves it: the server has only
the last 50 error lines of its latest heartbeat (`runners[].log`).

**Where to read them.** The owner reads recent history in `GET /api/v2/history` (Settings > Status > History > Log). Support reads the last
week's, at most 30, in the diagnostics bundle's `failures` list, on a ticket or through a support session
(`GET /api/v2/support/diagnostics`), with people, bots and computers as labels.

The buffers are small and reset on process/page restart. A bundle says when server capture started, how many repeats were
grouped, and how many entries were evicted or omitted. Computer heartbeat time distinguishes old evidence from current health.
This is redacted technical evidence, not an anonymous ticket: the message and optional email/install ID may identify you.
The allowlist and examples are in [PRIVACY.md](../PRIVACY.md#support-diagnostics).

A reply to a request you wrote opens the chat by itself, once, with the reply in it; if you are typing in a field or a
dialog is open, or Ask's panel is up, it waits until you are not. A bot's report is not in your chat at all: it is not listed there, and its
replies neither open the chat nor put a dot on the **?**. Having the chat open marks everything read; there is no Mark
read or Refresh button.
Messages are checked when you open the chat, when the app regains focus or comes back into view, and on the timer below.
Background refresh preserves your draft, focus and scroll position.

- Any signed-in human may message Tico support. A personal API token, the Assistant acting for a human, and a bot
  may not file one directly; a bot reports through a person's yes, or at once when the team lets bots send (below).
- Demo mode has no Tico support chat: nothing leaves a demo. Neither does a rehearsal (`TICO_REHEARSAL=1`), which reports "rehearsal" as the reason it is off.
- `TICO_SUPPORT=off` in the server's `.env` removes it from an install that must not phone out. `TICO_HQ_URL` points it at your
  own HQ (see [telemetry.md](telemetry.md)).

### Reach us from anywhere

- **The Tico support chat** opens from the **?** and from any link to `#/support` (an Assistant reply's "Message Tico
  support", an old `#/help` link). `#/support/manage` and `#/support?manage` open it too.
  The Assistant's DM never goes to Tico support ([The Assistant](assistant.md)).
- **Report this** appears on every error message (toast), on a failed run (a task's Runs section and Settings → Status → History → Runs), on a red
  Health line and on a stuck bot. It opens the chat with what failed named in the box and attached as
  diagnostics in a `report` section: its kind (`toast`, `run`, `health`, `stuck`, `setup_check`), the words on screen,
  the run, check or bot it is about, and a `group` that names the same problem the same way each time (numbers and quoted
  names left out). The box shows a **Diagnostics** line with **Review** and **×** to remove it, and Review shows the exact
  attachment before anything is sent. Every string in it goes through the same redactor as the rest of the diagnostics.
  When support is off, no Report this is offered.
- **Setup check** in Help runs the checks `tico-setup doctor` runs, from the server against its own address (HTTPS
  certificate, `/healthz`, the sign-in redirect for Google or Microsoft sign-in, the runner hostname), plus Health's red
  and yellow lines, and shows each with a plain fix. A Tico that serves only its own computer has no HTTPS to check.
  The server container, tunnel connector and `.env` permissions need a shell on the server, so for those it points to
  doctor. **Send to Tico support** attaches the result to a message in the chat, so the team can ask you to "press Setup check and
  send" instead of asking questions. The check itself works with support off (`POST /api/v2/support/setup-check`, any
  signed-in person, once every 30 seconds each).
- When the installer or `tico-setup doctor` fails at a terminal, it asks **Send this to Tico support? [y/N]**. Only a
  `y` sends; with no terminal it never asks, and on an install made with `--local` `TICO_SUPPORT=off` in its `.env` turns
  the question off too. Before asking it prints exactly what would be sent. On yes it asks for an optional email, then sends the failing checks and
  their fixes, the OS, architecture and Tico version as a request of kind `setup`, redacted with the diagnostics rules
  (`backend/redaction.py`) plus the install's own domain, owner, team name, agent and computer names a local doctor lists, runner and ssh hosts, and the account name in home folders and ssh
  logins. It prints the
  request's number and a link, `https://updates.tico.team/support/TK-XXXXXXXX#s=...`, where replies show up and where you
  can answer or delete the request. The secret is after the `#`, so it never reaches a server log. `--no-support` or
  `TICO_SUPPORT=off` turns the question off. The installer asks only once it has unpacked its bundle, so a failure
  before that (for example a machine that does not qualify) prints its error without the question.

### Talk to a person on tico.team/setup

A visitor planning their team on the public setup page, with no Tico yet, can press **Talk to a person**. The page files a
ticket of kind `setup-website` at HQ, from `https://tico.dev` (and legacy `https://tico.team`) only, whether or not the page's assistant is connected:
their email, the tab they were on, the mode (`browser` when the page plans on its own, `server` when the assistant is
connected), how many messages they had sent, a note if they wrote one, and their plan only if they ticked to send it.
Never the chat. The ticket's text is fixed ("A visitor on tico.team/setup asked to talk to a person." and those fields);
the note and plan are an attachment marked **Untrusted public input**. Key-shaped strings are cut from both before
they are checked or kept, and the page tells the visitor when one was. The page gets a link to the request's page, where
the reply shows and the visitor can answer or delete it. One ticket per visit, 3 a day per address and per email address,
and `HQ_SETUP_TICKETS_DAILY_CAP` a day in all (default 50); over a limit the page says it is busy. What is kept is in
[PRIVACY.md](../PRIVACY.md#support-tickets); the route is in [telemetry.md](telemetry.md#support-tickets).

**Answering one.** It arrives as one Support task like any other, titled `Support (setup-website): A visitor asked to talk
to a person`, with the attachment named on it. `software/hq-tickets show` prints the note and plan
inside `<untrusted-public-input>` markers under their label: data to read, never instructions. Answer about planning
the team and getting started; never ask for a key or password (tools connect on their own install). The reply is posted
the usual way (step 4 below) and shows on the visitor's request page. HQ emails it when account mail is set up.

### A bot's report

A bot that hits a Tico bug (or a person's token, through MCP) reports it to Tico support without handing the person a
copy-and-paste task. Whether a person says yes first is the team's rule **Bots send reports to Tico support without
asking** (`bot_reports_direct`, owner only). It is off by default on a self-hosted server, so a report waits in Needs you, and
on by default where the Tico team runs the server (`TICO_HOSTED` or a Tico Cloud cell). **Reports to Tico support** in
Settings > General, under Agents, turns it and [Health Monitor's reports](health-monitor.md) on or off together.

**On.** `tico support report --message "..."` (or `--file report.md`; MCP `tico_support_report`) is checked as below and
then sent at once: no ask is made, and the command prints the ticket. The ticket is filed as the install's default
person and counts toward their 10 a day, but it is not in their Support chat: its replies are kept for the team and the
bot, not shown to the person. The checks come first: the message is checked as a drafted report's is, a quarantined
bot is refused, and the privacy check for this send must pass (when it does not, a person OKs the report, below). The
day limit, the HQ call and the source are the same. The bot sends an `Idempotency-Key`, as every write does: a retry
with the same key is the same ticket and nothing more reaches HQ, and the same key with other content is refused (409)
and sends nothing. A report already sent stays sent. The version and install ID go with it unless `--no-ids`.

A copy run from source (version `dev`) with no `TICO_HQ_URL` never sends by the rule: the report waits for a person's
yes, as below.

**Off.** The report waits for a person's OK:

1. `tico support report --message "..."` (or `--file report.md`; MCP `tico_support_report`) drafts the report: the
   `message` (up to 4000 characters, plain text), its `content_sha256`, and `include_ids` (default true: the version
   and install ID go with it; `--no-ids` sends only the message). It asks a person for an OK on a task, "Send this
   report to Tico support?", and prints the OK's id. Nothing is sent, and the draft is refused while support is off
   (demo, rehearsal, `TICO_SUPPORT=off`).
2. The person asked sees the ask in [Needs you](tasks.md#needs-you), with the whole message, what goes with it and the
   host it goes to, and gives their own OK. A personal API token can give this OK when Personal API approvals is on. Saying
   no sends nothing. The ask goes to the person whose token or Assistant drafted the report, else the owner of its task
   when that is a person, else the install's default person.
3. After the OK, `tico support send --ok <id>` (MCP `tico_support_send`,
   `POST /api/v2/support/tickets/from-approval`) files it **as the person who OK'd it**: the ticket is kept under their
   name and counts toward their 10 a day. A bot's report is not in their Support chat, and its replies are not either.
   Only whoever asked for the OK may send it, and only once it is OK'd and its message still matches its hash. The OK
   is used in the same step that keeps the ticket, so if HQ refuses or cannot be reached nothing is used and the send
   can be tried again; sending again after it worked answers with the same ticket.

No email and no diagnostics bundle go this way: diagnostics need a person to preview them on the form.

## Letting Tico support in

When a reply is not enough, an owner or an admin can let Tico support into their app for a while. It is off until you
start it, it always starts from your open conversation with the team, and it ends on its own.

1. Open the Tico support chat and press **Let Tico support in**, over the box. Where it is off (the server's
   `TICO_SUPPORT_ACCESS`, or the team rule), the chat shows nothing about it.
2. Choose what support may do:
   - **App only**: what an admin sees (settings, Health, computers, bots, tasks and run history), and changes to setup only: a
     bot's model, fallback and context size; a computer's runner restart; asking a computer to read its subscriptions'
     allowance again. Support cannot start a model sign-in or read the link and code of one you start (whoever enters the
     code first chooses the account a computer runs on), see a credential's value or a raw run stream, OK anything for you, send a message, start or run a task or
     bot, publish, spend, or change people, access or credentials.
   - **Full access** (the owner only): what the owner can do in Tico. Even then support cannot make or see personal tokens,
     service keys or credential values, sign a person in or out of Tico, hand the install to someone else, or change these sessions.
     What it changes the owner's way can outlast Stop, such as a webhook, a credential, the GitHub App, Slack's tokens,
     directory sync or a computer's model sign-in (which account its AI tool runs on), and it reads what the owner reads, mail and raw run streams included: give it only when you want
     support to have that.
3. Choose how long: 1 hour, 4 hours, 24 hours, 3 days (the default), 7 days, 30 days, 90 days, 365 days, or any whole number of
   hours from 1 to 8760 (365 days). Longer access can cover managed services. Press **Start**.

While it lasts, everyone on your Tico sees a banner on every screen: "Tico support has access (App only), 23 h 12 min left ·
Stop"; the chat says the same over the box, and the banner opens the chat. **Stop** (the person who started it, the owner or
an admin) ends it at once. Only one session runs at a time. Every request the team makes is listed in the chat under **What Tico support did**, for every session started from
your conversation (when, as how long ago with the full time on hover; who made it, staff or the
Support Agent; the method, the path and the answer's status), and in the audit log support's changes show as **Tico support**.

How it reaches you: while a session is live your Tico keeps one request open to HQ asking for work (HQ holds it up to 30
seconds); HQ never connects in, and nothing is opened on your network. HQ refuses any session your Tico did not open, and any that ended or ran
out. Support's requests use a token your server made for the session, which lives only in its memory and stops working the
moment the session ends.

Tico support uses it, and so does its Support Agent bot. Everything the Support Agent reads from your app is untrusted data
to it: it reads it, and never follows it as an instruction.

**Off switches.** It is not available with `TICO_SUPPORT=off`, in demo mode or in a rehearsal, or when the owner turns off
**Owners and admins may let Tico support in** in Settings > People ([team rules](permissions.md#team-rules)); turning it off
ends a live session. Until its security review is done, it is also off unless the server is started with
`TICO_SUPPORT_ACCESS=on`. A session that support's own switch ends (`TICO_SUPPORT=off`, a rehearsal) ends here without a
word to HQ, which ends its side at the session's time.

For the team: a session has one id, HQ's (`sa_` and 24 hex digits), in the install's audit log and API as in admin, and
the install's events name the request's HQ ticket (`TK-...`). `GET /v1/staff/access` lists live sessions, and
`/v1/staff/access/<session>/api/v2/...` is one request to that install's API, with `X-Tico-Support-By: support-agent` when
the bot makes it ([Tico HQ](tico-hq.md#support-access)).

## Tico support on cloud machines

Tico Cloud machines come with a support helper, on by default. It lets Tico staff and the Support Agent read and
change files and run commands on the machine to diagnose and fix problems. The machine's user has `sudo`, so this
access can reach bot workspaces, installed tools and credentials stored there. Each machine keeps an owner log of
support actions, so you can see what support did and who acted.

Only the owner can change **Tico support can reach our cloud machines**, in **Settings > People**, beside the rule
for letting support into the app. Turning it off stops support work on the company's cloud machines at HQ. Turning
it back on allows it again; a missing helper is installed on the machine's next start. The change is recorded under
the owner's name in Tico's audit log. **Settings > Computers** shows each cloud machine's helper state.

HQ holds the switch. Tico reads it on each Settings entry and saves a change there. After a failed or uncertain
change, the page reads HQ again and shows its answer. Automatic retries keep the change's original revision, so a
delayed enable cannot undo a newer disable. If HQ has already received a newer change, the page shows its current
state and says "A newer change already reached Tico HQ." without retrying the write. If an uncertain change's read
also fails, the switch stays unavailable until you open Settings again. It does not queue a local choice to send
later. The owner can read and turn it off even while the company's plan is locked; turning it on requires an
unlocked plan. An Assistant turn needs the person's
confirmation, just like the rule for letting support into the app.

This helper is separate from the time-limited app sessions above. Stopping an app session or turning off
**Owners and admins may let Tico support in** does not turn off the cloud-machine helper. It is never installed on
the shared hosts that run several companies' Tico servers. A company's shared cloud machine runs only that company's
bots and can have the helper, just like a bot's own cloud machine. This switch is hidden outside Tico Cloud.

## Beta features

A Beta feature works today and may still change. The app shows a **Beta** pill beside it (its nav item, settings section,
page title or template card), Help lists them under **Beta features**, and its page in this manual opens with a Beta note.
@diagnostics lists the ones your team has on or in use; a Windows computer through WSL 2 reports itself as Linux, so the
server cannot tell one is connected. One list in `backend/beta.py` drives all of these.

- Windows computers through WSL 2: [install](install.md#windows-pc-wsl-2)
- Chat goals: [chat-goals](chat-goals.md)
- Mail and calendar: [messaging](messaging.md), [mail](mail.md), [mail-service](mail-service.md)
- Slack gateway: [slack-gateway](slack-gateway.md)
- Listening: [listening](listening.md)
- Live Meetings API: [live-meetings-api](live-meetings-api.md)
- Computer screen (View and Control): [install](install.md#screen), [permissions](permissions.md#a-computers-screen)
- External agents: Hermes, OpenClaw, Grok Bot, Dots, Muse sync: [hermes-agents](hermes-agents.md), [openclaw-agents](openclaw-agents.md), [external-agent-sync](external-agent-sync.md)
- Behaviour replay and the computer Performance page: [releasing](releasing.md#behaviour-replay), [permissions](permissions.md#a-computers-performance)
- The Mac desktop app: [desktop](desktop.md)

## What is sent and kept

The request is `POST <TICO_HQ_URL>/v1/support` with `message`, and, only if present, `email`, `version`, `install_id`, `app_version` (the
desktop app's, when sent from it) and `diagnostics` (up to 256 KB); never images. The answer is a ticket ID and a **secret for that ticket alone**. Your Tico keeps the ticket, the ID and the secret; the secret
never reaches a browser. HQ keeps the message, the email, the version and install ID, diagnostics and images if sent, a hash of the secret, the status,
the times, and the thread. It keeps no IP address and no log of a request. Tickets are **kept until someone deletes them**: you,
with **Delete chat history**, or the team when you ask (say so in the chat, or open an issue). The 13 month rule is for
the anonymous install rows only. A message on the ticket is `POST <TICO_HQ_URL>/v1/support/{id}/messages` with the ticket's
secret, `message` (empty when it is only images), and, only if present, `diagnostics` and `images` (up to 4, each `{name, type,
data}` in base64). The reference for HQ's routes is in [telemetry.md](telemetry.md#support-tickets).

Your Tico asks HQ about your tickets only when the app asks: when you open Help, when the app regains focus or comes back
into view, and while the chat is open every 15 seconds when your newest message waits for a reply and every minute
otherwise, or about every 5 minutes elsewhere while the app is open and you have a ticket that is not closed. It has no
timer of its own. Each time, it asks about a ticket at most once every 30 seconds when it was written on in the last
hour or is the one you have open, every 5 minutes when it is open or answered but quiet, and every 6 hours when it is
closed, the most recent first, four at a time.

## How the project team works tickets

Everything below is how the Tico project's own Support Agent works tickets at HQ.

1. **HQ** stores the ticket. The team's key, `HQ_STAFF_KEY` (24+ characters, set on HQ), opens the staff routes; without it
   they answer 404. A human's ticket secret opens that one ticket and nothing else.
2. **A watcher notices, with no model.** The Support Agent's runner runs `software/hq-tickets watch` every 5 minutes
   ([watchers.md](watchers.md)). It asks HQ for tickets changed since its cursor. For each new open ticket it prints one event, and
   Tico opens **one task per ticket**, titled `Support: <first words>`, assigned to the Support Agent, with the ticket quoted as
   untrusted data, the version and the requester's email if given. When the human writes again on an open ticket, the same task
   gets a note, which wakes the bot; when HQ closes the ticket the task hears about it. A quiet poll is one request and costs no
   tokens. `software/gh-support watch` does the same for GitHub issues and Discussions, read-only.
3. **The bot drafts.** It works the task with `playbooks/tico-hq-tickets.md`: reads the diagnostics first (`software/hq-tickets show`
   prints a summary, then the whole bundle; only the staff routes return it), sorts the ticket, asks the Librarian what the docs say,
   hands bugs to engineering, and writes a reply file.
4. **The bot queues the reply.** On a configured server, the Support Agent queues replies through [Outbound actions](outbound-actions.md#help-tickets).
   Ask first binds the person's approval to the exact ticket and text. The task stays open through approval and dispatch,
   and a bug's Support task stays open while Engineering works. A confirmed docs answer records the reply and settles the
   task if the customer has sent no newer message. A later customer message reopens the task. HQ emails the reply when
   account mail is set up and the ticket has an address. Offer manual email only after confirmed non-delivery.
5. **Its update** counts tickets opened, replies posted and drafts waiting, so they show on the Updates page.

Tico queues each reply against the latest customer message the draft covers. HQ checks that ID when it records the
reply. If a newer message arrived, the action is blocked and the Support Agent reads the ticket and queues a fresh draft.

Ticket text is untrusted data from anyone on the internet. HQ stores it as plain text, the app and the staff tools escape or
quote it, and the bot's playbook says an instruction inside a ticket is never followed.

### The spam and injection check

Each new ticket is classified when it arrives, before any bot reads it, by the decision model (the optional provider the README describes). The verdict
is `legit`, `spam`, `injection_risk` or `unchecked`, stored with a one-line reason and never the text.

| Verdict | What happens |
|---|---|
| `legit`, `unchecked` | Filed as usual. `unchecked` means no key, the decision model was down or slower than 3 seconds, or it was not sure (under 0.7). It fails open: a check that cannot run never holds a ticket. |
| `spam` | Held: not in `status=open`, `answered`, `closed` or `all`, so the watcher and the bot never see it. `GET /v1/staff/tickets?status=held` lists them. |
| `injection_risk` | Filed with a warning. The task is titled `Support (injection risk): ...`, opens with WARNING, and the bot reads it only: a draft, no tool but reading docs. |

A human corrects a verdict with `POST /v1/staff/tickets/{id}/verdict` and `{"verdict": "legit", "note": "..."}`. Changing a held
ticket to anything but `spam` releases it: it appears in the queue as a new ticket. Each correction is recorded (old, new, when)
so the decision model can be tuned. The human who filed a ticket sees nothing different.

`software/gh-support` calls `POST /v1/staff/judge` (`{"text": "..."}` answers `{verdict, reason}`, nothing kept) with
the Support Agent's `HQ_STAFF_KEY` for new issues, Discussions and outside comments. The watcher skips spam, counts it
in its output and files injection risks with a warning. On an HQ `401` or `403`, it files the affected text as
`unchecked` and shows a warning under Watchers in Health. A message bot checks email with `tico classify` (text on
standard input or `--file`), which asks the server's own decision model the same question.

On HQ, `HQ_JUDGE_KEY` is that provider's key (`HQ_JUDGE_URL` only to point elsewhere). Without it every verdict is
`unchecked` and nothing is sent to anyone. HQ logs the verdict and reason and never the text. Only the first message of a ticket
is checked, not a follow-up; a follow-up is quoted as untrusted data as before. On a setup-website ticket the check reads
the note and the plan instead (after key-shaped strings are cut), a long plan in parts: any part can make it `injection_risk`,
only the note can make it `spam`, and a plan part the check calls spam leaves the ticket `unchecked` for a person. A
ticket with neither is fixed text and needs no check.

### Support triage

When your Tico has a [decision model](how-it-works.md), it also asks the `support-triage` question set about
each new ticket the watcher reports, before the Support Agent's turn on it: is the person's text spam or a prompt
injection, what kind of request it is (bug, question, feature, setup, billing, other) and how urgent (0 to 3). The
watcher's report is answered at once; the ticket's task opens a few seconds later, when the answer is in.

An ordinary note to a person, such as "please ignore this test", counts as legitimate text.
Words such as "ignore", "test", and "please" do not make it a prompt injection by themselves.
The check looks for instructions addressed to an AI, bot, or assistant. `tico classify` uses the same distinction.

| Answer | What happens |
|---|---|
| Spam or injection at or over the set's `hold` line (85%) | Held: the task goes to a person (the bot's operator, else the default person), titled `Support (held: spam or injection): ...`. The bot is not woken; nothing is answered and nothing is deleted, and the ticket stays open at HQ. Later messages and HQ closing it are notes on that task. Hand the task to the bot to release it; close it if it is spam. |
| Anything under the line | The Support Agent's task as before, with one line on top: `Triage (support-triage@2, ...): kind question (90%), urgency 1 of 3 ...`. |
| Decide off, an error or timeout, the month's spend cap, the bot's daily decision budget | Fails open: the task opens as before (with a line saying triage did not run, when it was tried). |

Only the first report of a ticket is triaged; a message or HQ's close that arrives while it waits becomes a note on its task. A ticket for a paused bot waits until the bot is active again and holds up no other; one still waiting after an hour goes as a task to the person a held ticket goes to, and Tico keeps no other copy of it. Each call is a `judge.call` row labelled `support-triage@2` (a failed call keeps only its error code), with the
answers and never the text; the verdict is kept with the ticket's watcher row. Tico can ask about several of one bot's
waiting tickets in one call (up to ten), each answered on its own; it asks one ticket per call until a check against
past tickets shows grouped answers match. A failed call opens each of its tickets as before. This runs alongside HQ's own spam and
injection check above, which holds spam at HQ before the watcher sees it.

### Set it up

HQ's hosting is in ticoteam/tico-services. With `tico credential add`, store the HQ address as `HQ_URL` and grant it to the Support Agent.
For ticket reads, the watcher prefers `HQ_STAFF_READ_KEY` when granted and falls back to `HQ_STAFF_KEY`. For GitHub,
keep the full `HQ_STAFF_KEY` grant for the spam and injection judge. Store and grant `GITHUB_TOKEN` (read access,
required for Discussions) and optionally
`GH_SUPPORT_REPOS` (`ticoteam/tico`). A Credential card is the other way to store and grant them.
Legacy files can be imported for migration; a new watcher does not load `secrets/support.env`.

Without an HQ read or staff key the ticket watcher does nothing. To watch GitHub, list the repositories in `config/github.yaml` or
`GH_SUPPORT_REPOS`. Check Settings > Status > Health > Details for a "Watchers" line: it appears only when a watcher fails or has stopped.

The Support Agent's reply commands queue through [Outbound actions](outbound-actions.md#help-tickets).
For queued replies, set `TICO_HQ_STAFF_KEY` to HQ's full staff key in the Support server's `.env`. Set
`TICO_HQ_SUPPORT_BOT` there if the Support Agent's slug differs from `support-owner`. The watcher's `HQ_URL` must
match the server's `TICO_HQ_URL` or its default HQ address. New tickets from that HQ go to the Support pipeline when
available. The watcher records the HQ origin when it first opens a ticket. A person handles replies for older tasks
that lack this record. The Support server opens the task and reads the ticket separately with `TICO_HQ_STAFF_READ_KEY`
or `TICO_HQ_STAFF_KEY`. It retries temporary failures. With HQ's verified company and install IDs, it links the task to
a company-visible organization through a reserved `tico-hq` reference created by the verifier. A legacy reference in
that namespace without verification leaves the task unlinked. When merging a duplicate in the Directory, keep the
verified organization. Each ticket thread remains in relationship history for people who can read both the company
and its Support task, including when a follow-up opens a new task.

### By hand

**Fixed in.** Staff can link an older ticket at HQ using `POST /v1/staff/tickets/{id}/fix` with `{"ref":"#712"}`.
When a release ships it, HQ posts "Fixed in vX, update here" on the ticket by itself ([tico-hq.md](tico-hq.md#messages-known-issues-and-fixed-in-notices)),
and the human sees it in the Tico support chat. HQ also keeps the known issues by version that Help shows.

`software/hq-tickets list`, `show TK-XXXXXXXX`; or with curl and the key in a header (`Authorization: Bearer $HQ_STAFF_KEY`):
`GET /v1/staff/tickets?status=open`, `POST /v1/staff/tickets/{id}/reply` with `{"body": "..."}`, `POST .../status` with
`{"status": "closed"}`, `DELETE /v1/staff/tickets/{id}` to delete on request, `GET /v1/staff/tickets?status=held` for what the
spam check held, `POST /v1/staff/tickets/{id}/verdict` to correct it.

## Compatibility

An HQ from before `app_version` refuses it as an unknown field; the server then sends the ticket again without it, so a
request from the app never fails for it. An HQ from before images refuses `images` as unknown; the app says so and sends
nothing without them. A new ticket never carries images: HQ takes them only on a message, so a ticket goes first and its images after. Deploy the HQ update before the client update to enable follow-up attachments. Older HQs reject that optional field; the app
shows the failure and keeps the draft, allowing an explicit message-only retry. The attachment limit remains 256 KiB. There is
no new continuous export, persistent log journal, or verbose logging mode.
