# Setup guide: your first bots

A practical guide to getting real work out of your first bots. The screens themselves are in [Finish setup](onboarding.md); what each of
the role templates does is in [Starter bots](starter-bots.md). Agent Ops and the Librarian can answer questions from this page.

## Pick your first bots

Start from what your team does, not from what a bot could do.

1. **Say what you are building.** The website and one line. Setup drafts your [strategy](strategy.md) from them in the
   background; confirm it on the Strategy page when you are ready.
2. **Start from the default team.** Setup shows it one team at a time, each team's top seat first and the seats under it
   after it. Switch off a team you do not need. A big chart is safe: a role you have not recruited yet is only a
   Recruiting seat. It is not a bot, does nothing on its own and costs nothing. Recruiting it creates a bot parked in
   **Needs setup**. The built-in bots (Assistant, Agent Ops, Librarian and Strategy Owner) are always made.
3. **Change it if you want to.** **Change** opens the team builder: pick the groups you want, answer one short question for
   each ("What kind of sales do you do today?"), and Tico recruits bots for that group: its head is checked, the usual ones
   are checked or shown, and the rest are under **More**. On the finished chart, click a bot to rename it, choose who it
   reports to, or remove it. To sort your personal email and draft replies, connect Google in **Library > Tools > Email** and tell your Assistant
   **"Sort my email"** (it proposes an inbox automation on a Confirm card with instant filter rules and scheduled sweeps;
   shared inboxes such as `support@` use the **Team inbox** template owned by a team bot). The suggestions come from Tico HQ while the **Suggestions from Tico HQ** toggle in the builder is
   on, which it is by default: it sends this answer and your team description, customer type, software answer, group,
   catalog version and, when enabled, install id. See [PRIVACY.md](../PRIVACY.md) for the payload and retention. Switch it
   off to use local suggestions. Nothing exists until **Create team**.
4. **Connect tools when a bot asks.** Finish setup does not ask which tools you use and no bot is held back for a missing one. When you press
   **Set up** on a bot, it tells you what it needs (a mailbox, tickets, a repository, a CRM) and where to connect it.

If your team came from a company file chosen at signup, there is nothing to pick: your first visit shows the team as it
is, what the bots run on and **Start**.

There is no limit on how many bots to create, but set them up one at a time, in the order they are listed.

## Set one up, together

A recruited starter shows **Needs setup**. Press **Set up** on its page (or just say hello): it introduces itself, asks a handful of
questions in one message, and writes a real first draft from your own data so you have something to react to. Starting the setup switches
its routines on; ask it to change or turn off a routine and it does, and it marks itself set up once its setup is done.

- Answer briefly and concretely. "Fine, the default" is a valid answer; so is pasting two examples of something done well.
- Name who reviews its first drafts and who covers when they are away. Ask for review of particular work when needed.
- **Never type a password, API key or token into a thread with a bot.** Connect tools in Tico's own fields (Tools, or
  Credentials). A credential pasted into a thread is treated as leaked: rotate it.

## Write good instructions

Whether it is a first message, a task or a change to what a bot does:

- **Say the outcome, then the reason.** "A digest of new tickets by 9:00, so I can reply before standup", not "look at support".
- **Say what done looks like** and what it must not touch. One line on the format is worth a paragraph of hope.
- **Point at the source.** The mailbox, the folder, the doc, the meeting series. If it is not in Tico, say where it is.
- **Give an example of good.** Two real replies, a past report you liked. Never a customer's private details.
- **Name the limits.** Who may be contacted, which topics are off limits (pay, legal, HR matters), what needs your OK.
- **One request at a time.** Ask for a second thing after the first is right.

If a bot gets it wrong twice, change its instructions, not your message: ask Agent Ops to tailor it, or edit its `AGENTS.md` and playbooks.

## Sending and access

Sending is set in Tico: a person who manages the bot picks **On their own**, **Ask first** or **Never** (Settings → Bots →
<bot> → Email sending, or the company or inbox sending policy). Every send goes through Tico's send queue with an undo
window. Under Ask first a person OKs each one in Tico, from its preview; under On their own the bot sends within the
requested
work, its Instructions and granted Tools, with no OK for each message.
You may explicitly ask it to bring particular drafts to you for review.

A Slack post needs the channel to allow posting, and the QA Engineer needs the corresponding GitHub write access
to comment or label. Calendar events may invite any address by default; `TICO_BLOCK_EXTERNAL_INVITES=1` opts into
roster-only invitations. The list per template is in
[Starter bots](starter-bots.md#what-stops-a-starter-sending-things-outside-the-team).

Spending, publishing, changing records, deleting or archiving bots, adding outside humans and updating Tico
need no separate Confirm step. A bot may ask about an uncertain action: an OK on its task covers only that
exact action and does not turn sending on. See [Permissions](permissions.md).

## What good looks like

Five checks you can apply to any bot's output in ten minutes (the full version, with a worked example, is in
[Starter bots](starter-bots.md#what-a-good-bot-looks-like)):

1. **Answer first.** The first line is the result, not the process.
2. **Short and scannable.** One page, one line per item, decided in two minutes.
3. **Cited.** Every claim names its record and date.
4. **Honest about gaps.** What it could not read is named; a missing fact is a marked gap, never an invented one.
5. **Within the request.** The bot uses its granted Tools for the requested work. Messages to outsiders stay drafts until its outbound send switch is on.

Your first useful output is the milestone that matters: the checklist counts it, not how many bots exist.

## Review a bot's first week

Set aside fifteen minutes at the end of the week for each bot you set up.

- **Read what it produced.** Open its reports and updates. Which lines did you act on? Which did you skip? Skipped lines are the ones to
  cut or to say less about.
- **Check the sources.** Pick three claims and follow them to their records. A claim that does not check out is a bug in the playbook.
- **Look at the gaps it named.** Repeated "could not read X" means a tool to connect or access to grant.
- **Look at what it asked you.** Questions it asked twice belong in its knowledge (`knowledge/`), not in Needs you.
- **Look at the cost of attention.** If reviewing takes longer than doing the work, it is too chatty or too broad: narrow its instructions.
- **Decide.** Keep it, tighten it (edit its instructions or ask Agent Ops), give it one more responsibility, or pause it. Then set up the
  next bot.

A routine that has not earned your trust stays off. Turn a second routine on only after the first has been useful for a week.
