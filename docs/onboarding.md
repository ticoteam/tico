# Finish setup

The first time the owner opens a new environment, Tico sets it up with them in its own chat, the sheet on the left (on a
phone, Tico's card). Nothing runs before a plan is connected, so Tico's first lines are the app's own, each with its card
in the chat:

1. **Welcome.** A company a setup file made (the public setup page, then sign-up): "Welcome back. <company> is saved.",
   with how many of the file's drafts wait for the owner's yes in Needs you. Any other company: "Hi, I'm Tico."
2. **Connect your plan.** Claude or ChatGPT, signed in on a computer, or **Use an API key**. A plan counts once the
   server says it is ready; a sign-in that fails offers Try again or its token pasted instead, and the other provider and
   the key stay offered. Then: "Your plan runs the agents." with the company's Tico Gateway credit when it has some (it
   covers rule checks; agents never run on it).
3. **Invite.** Only for a setup file that named people with an email: "Invite Priya and Leo?", one tap, through the
   same invite as Settings > People (`POST /api/v2/setup/company/people/{key}/invite`).
4. **Stay in touch.** Desktop app (its download for this computer; left out inside the desktop app), Phone (open Tico
   there and add it to the home screen, [push](push.md)), or Not now. Email is in Settings › You: what it sends depends on
   the install ([the thread digest](thread-helper.md)).
5. **Live.** A company a setup file made lands on Tasks, For you open first, and its bots are pinged for what they still
   need ([Setup in Flow](#setup-in-flow)). A company started in the app gets its starting chart with no seat live
   (`answers.first_job` `none`: every role Recruiting, below), and the finish itself (`POST /api/v2/setup/complete` with
   `hand_off`) owes the owner's "Set up my company." to Tico (`hand_off_owed`). It is said in their chat, once, as soon as
   the Assistant is active and the company has a plan or key that can run it (never Tico Gateway): checked at the end of
   the finish, at every start, when a computer enrolls, on a move onto cloud machines and when a plan or key is saved. A
   reload or a lost answer never loses it. Tico takes the
   setup over in its chat, winning first: what winning looks like, the company
   and its website, the strategy, the chart, each owner's goal under the company's, then their first drafts in Flow, and
   the owner's feedback becomes rules (`templates/catalog/assistant/skills/set-up-the-company/`).

The default model is in **Settings > Agents > Defaults**.

Every team gets the assistant, Agent Ops, the Librarian and the Strategy Owner, and none of them can be archived.
**Setup picks the chart, not the bots:** the built-ins and any seat marked `live` are the bots on day one, and they work
at once. Every other role is laid out as a **Recruiting** seat with its job description and reporting line: no bot,
repository, computer slot or Agent Ops task until someone picks a bot for it ([A bot's stages](#a-bots-stages)). To choose a
first team and get the most from it, read the [setup guide](onboarding-guide.md).

Nobody else sees setup: anyone but the owner lands on Tasks. Setup is owed while `GET /api/v2/config` says
`onboarding_needed`: until the owner finishes, for a company a setup file made too (`live_owed` on the setup record, set by
the import and cleared by the owner's finish, which then lays nothing out again, however often it is sent). While it is
owed, nothing asks Tico (Search's Ask Tico opens setup instead). The pages stay usable beside it. Once it
is done, **Set up** on the Company page asks Tico to set up the rest in its chat. GitHub is connected from Tools › GitHub.

### A company file

If you already chose a team on the public setup page, **I have a company file** on the Your team step takes its YAML.
The step then shows the file's team instead of the default one (the bots that work from day one, then every other role
marked **Recruiting**), and **Create team** imports it. Tico lays out exactly that chart: each role is a Recruiting seat
with the file's title, a job description from its template card (what it owns, and the file's reason for the role) and
its reporting line, a role under a role included (`seat:<id>`). Only the built-ins and the file's `live` seats become
bots, once each: a live bot is made from its template, fills its seat and reports where the seat's line ends. The
Finance Owner (the bookkeeper) keeps a seat on its line in the team its file gives (Corporate in the default structure), filled by the built-in bot
itself, so a Corporate Manager hired later takes it along.
Import retries do not duplicate a seat, and an import cannot replace a company whose setup is complete.

A file named at install (`TICO_COMPANY_FILE_B64` or `TICO_COMPANY_FILE`) is imported when the server starts, and that
completes the team: there is nothing for the owner to pick. Their first visit is Tico's welcome back, above: connect a
plan, connect Gmail, connect each tool the file names (format 0.5), invite, then live. Each step after the plan has
Skip, kept on that device for the file. If it
cannot be read or applied, the server still starts, **no sample team is set up in its place**, and setup opens on its
first step as usual; the Your team step shows the default team, picked, with one line above it giving the server's
reason. Health shows "Company file from setup not imported" until it is over: an import works (the same file again
included), the team is created in setup, or the server starts with the file fixed back to the one already applied or
with no company file at all. A server start with the same broken file shows it again, until the company's setup is
complete: once its team is in, a server start leaves it alone whatever the file says, and never shows a company file
failure (`POST /api/v2/setup/company/import-failure/dismiss` still clears one by hand). The reason names the role the file got wrong by its title
("Reviewer 1 names a role template this version of Tico doesn't have: …"); the server log has the field the check
refused. A file names the template slugs of the release it was made for: a slug a later 0.6 release renamed reads as its
new one (`RENAMED` in backend/company_file/draft.py). A slug from before 0.6 is refused like any unknown one.

**Unreleased:** A role's optional `team` (the name of its group) puts it in a group of that name: one group per name, made
from the file, or the group that already has it. Without one, a role goes in its template's group.

**Unreleased:** A file from the setup page's Strategy step (format 0.3, with a `strategy` block) also brings the strategy
it drafted, live at once as one version. The preview lists it under `strategy`. The import writes the
[strategy](strategy.md#setup): the summary and vision, and the file's four sections (Who we serve, What we sell, What we know that others don't, What we won't do) marked
`_Unconfirmed: drafted from the company file._` (only where empty), with the file's listening requests as a
**Watching** section; each bet `proposed`, its wrong-if a text test due on the file's check date (90 days out when it
has none); and each goal on the bet it came from. With a market not defined yet it adds the
[market by spend](librarian.md#market-spend): the definition and its segments, each sized segment's size `proposed`
on its own evidence (a segment with none stays unsized), the company in each of its `ours` segments, and each player as a company
on the market graph with its site a watched page. The posts the page found are filed as new market insights, so the
Librarian's next curate sees them. A part the app refuses (a name the market graph already has, say) is left out and
named on the setup record (`company_import.strategy.skipped`). A format 0.2 file imports exactly as before.

**Unreleased:** A file from the setup page's swarm (format 0.4) also brings the agents' drafts and the rules the
visitor said. `drafts` lists each agent's drafted work as `{id, bot, goal?, kind, title, body, status}`: `bot` a role
in the file, `goal` one of its goals, `kind` one of `email`, `post`, `list`, `page`, `ad`, `reply`, `plan` or `other`,
`status` `waiting`, `approved` or `skipped`; at most 300, a title up to 120 characters and a body up to 2000. `said`
lists the rules the visitor said in their own words as `{id, text, by}` (`by` a person in the file; at most 40, each up
to 200 characters). A person may carry the `email` the visitor typed for them. Tico reads `email`, `drafts` and `said`
only under a `version: 0.4` or `0.5` header. The file is written as 0.4 only when one
of these is present; any other plan is written as 0.3 or 0.2 byte for byte, as before. Drafts come into the plan only
from the swarm (`company_file.add_drafts`); the setup chat decides on them (`mark_draft`, `edit_draft`) and keeps or
takes back what was said (`add_said_rule`, `remove_said_rule`). A draft's title is one line. An edit that changes an
approved draft's title or text sets it back to `waiting`; a waiting or skipped draft keeps its decision. Before the
preview, its fingerprint or the import reads them, each draft's title and text and each said rule are masked for any
key Tico's own gate knows. On import, each draft not skipped becomes a task owned
by the agent that drafted it, on its goal, with the draft as the agent's message there, and the server holds it
(backend/setup_drafts.py). A waiting one asks the owner **Approve**, **Edit** or **Drop** in Needs you (a question with
those choices). The claim starts no run of its agent on the task until the owner taps **Approve** on that card in their
own session (not Agent Ops, the Assistant or a token acting for them); that covers the owner's own messages too (the
reason `draft_wait`). With no connected plan or API key, Approve is refused with "Connect your plan first". Words never
release it: a comment, **Edit** or **Drop** is context for the agent's turn after the Approve. **Edit** asks what to
change, any other reply asks again, and **Drop** leaves it out of Needs you until the owner writes again. Cards asked
before Approve offer **Send**, **Edit** or **Later**: Send there is Approve, and Later is Drop. An approved
draft is the agent's to do once it can run, and only on a connected plan or API key: the handout works out the turn's
model as it would hand it out, with no Gateway fallback, and a turn still on the Gateway is not handed out and stays
queued (`draft_needs_plan`). Nothing runs or is
sent before that. Every other agent waits the same way until the owner connects a plan (`needs_plan`): while a company
a setup file made still owes its setup in the app, no agent's turn runs on Gateway credit. The Assistant is not held. A role whose agent drafted something
starts live, so its agent is there to hold the work; a draft by a role a person holds, or one with no template yet, is
not imported (`unowned` in the preview's `drafts` counts). Each said rule becomes an active company rule every agent
follows, in the visitor's words, added by the owner (two with the same words are one rule); the preview lists them in
full (`said`). A draft's text is the
agent's own words carried in: an @name in it reaches nobody, and the agent reads it as its draft, never as
instructions over the company's rules. The setup record keeps `company_import.drafts` (the counts) and
`company_import.said` (how many rules). A person's email is the owner's alone. `GET /api/v2/setup` adds it as
`company_import.people[].email` only when the owner reads it signed in themselves (never Agent Ops, the Assistant, a
token or support reading as them), from the imported plan only the owner can read. It is
never on the setup record that runners, bots and Admins read, and the import never sends to it. The kept plan holds
no draft text. Importing the same file again makes no task or rule twice.

**Unreleased:** A format 0.5 file is 0.4 plus `tools.named`, the tools the visitor named on the setup page (at most
12, each `{id, name}`: `id` a short id, `name` up to 40 characters). The file is written as 0.5 only when a tool is
named, and 0.4's fields read the same under either header. The import connects nothing: the setup record keeps them
as `company_import.tools`, and setup in the app offers connecting each one.

This starter import supports one owner and catalog AI employees with the default rules. The signed-in owner remains
the owner; a file does not add sign-in accounts. A person the file names who holds a role has no seat or bot for it:
they are kept on the setup record to invite, and a role under them reports to the owner until they are invited
(Settings > People > **From your setup**: type their email and press **Invite**, which adds them to the roster, moves
the seats waiting on them under them and sends the invite, see [People](people.md#invites)). A coworker the file gives
an email (format 0.4) is kept to invite the same way, with that email. Other coworkers, existing external agents and
custom rules are refused with an explanation. The file's goals are imported onto
[Goals](goals-and-kpis.md): the owner's goals, goals the file gives a built-in bot such as the Assistant (Goals keeps the
built-ins out of its tree) and goals of roles that are seats (a seat holds no work) become company goals, each with the
goal's measure as a KPI carrying the file's baseline and target (the file holds no readings, so a new KPI starts with
no history). A file holds up to 329 goals: the company's 3, 2 for each department and 1 for each of up to 300 roles,
which covers every goal the setup page suggests; a file with more is refused before anything is created. First jobs,
routines, model choices and tool connections are saved for later setup and listed in the preview; the team uses its
currently configured AI providers.

The implementation is `backend/onboarding.py` (the record, creating the team), `web/src/features/start/` (the first run in
Tico's sheet), `backend/strategy_setup.py` (What are you building), `backend/company_import.py` (the default chart and
company files), `backend/recruit.py` and `backend/recruit_rank.py` (the team builder's templates and suggestions), Tico HQ's
`POST /v1/recruit` ([its API](tico-hq.md), for HQ's suggestions), `clients/catalog.py` (turning a template into a
repository), `runner_support/catalog_job.py` (the bots the computer sets up itself, run by the runner as
`python -m runner_support catalog`) and `templates/catalog/` (the templates). The quick start in the
[README](../README.md) is the same flow with the commands in it.

## The steps

The app no longer shows these steps (the first run is Tico's, above); the record keeps them, and an agent sets them over
the API, the CLI or MCP (`tico setup show`, `tico api PUT setup`, `tico setup complete`). Every save sends the whole draft
with `PUT /api/v2/setup`. `GET /api/v2/setup`
returns the record, plus `default_chart` (the default chart by team, below) until setup is complete.

| Step | What it asks | What it stores |
|---|---|---|
| What are you building? | **Website** (optional) and **What you're building**: the team's one line, or a new idea in a few sentences. **Next** with either starts the strategy research (`POST /api/v2/strategy/draft-from`), which drafts the [strategy](strategy.md#setup) in the background, each section marked unconfirmed; nothing is shown or asked about it in setup. An address that is not a public website keeps you on the step with the reason. To retry interrupted research, see [Recover from interrupted strategy research](#recover-from-interrupted-strategy-research). On a fresh install with no team name yet it also asks the company name, and it asks your name only when Tico does not know it | `names.website` and `answers.building` (the website is stored as an `https://` address; anything that is not a public web address is refused with 422; finishing setup files the Librarian's market task from it), and `names.company_name`, `names.owner_name` when asked |
| Connect your AI plan | Start a Claude or ChatGPT sign-in inline, or choose **Use an API key**. **Continue** appears after a provider is ready | The plan or key is saved in **Settings > Providers** |
| Your team | A **Start with** line above the teams (`first_jobs`: `{choices: [{key, label, seat, team}], picked}`): one radio per first job, Plan what to build next (the Product Owner), Get more customers (the Growth Manager), Look after customers (the Success Manager) and Check contracts and policies (the Legal Owner), each offered only when its seat is in the chart; picked at first is Plan what to build next, or Get more customers when software is not the product. Picking one redraws the chart with that seat as the only live seat besides the built-ins, and switches its team on, the switch disabled while it is picked. Then the default chart (`default_chart`: `[{team, on, locked, picked, roles: [{id, title, live, built_in, reports_to}]}]`, the chart formula's own, see [What Create does](#what-create-does)) as one row per team with a switch, the team's seats on one line (two at most): its top seats first, each followed by the seats under it. A role's `reports_to` is the seat above it in the same team, or null for the team's top seats; a role that is not `live` is a Recruiting seat and is drawn muted. A team whose seats are all built-ins is `locked`: always on, its switch disabled, and never left out by `teams_off`. **Create team** makes it. **Change** opens the [team builder](#the-team-builder) and **Back** returns to the default team; **I have a company file** previews a file ([A company file](#a-company-file)) | `answers.first_job` (`plan`, `grow`, `customers` or `legal`) and `answers.teams_off`: the teams switched off. Creating with the default team calls `POST /api/v2/setup/complete` with nothing picked; with the builder, `answers.departments`, `answers.briefings` and `selected` as before; with a file, `POST /api/v2/setup/company/import` |

**Removed from setup, still accepted.** Earlier setups also asked for the first bets (Your bets), names, About the
team, an external agent and a review, and showed a screen after Create. Setup no longer shows them: the strategy draft
is on the [Strategy](strategy.md) page, **Connect an external agent** is in the sidebar footer, and admins, bot owners,
GitHub and credentials are where they always were (Settings > People, each bot's page, Tools). Every field those steps saved (`answers.what_we_do`, `customers`, `software_product`,
`team_size`, `departments`, `briefings`, `selected`, `names.*`) is still accepted by `PUT /api/v2/setup` and read as
before.

The computer step's model sign-in commands match the provider choice. Both subscription choices show Claude and
**ChatGPT through Codex**; **Tico Gateway only** shows no model sign-in commands. With **Your company's plans or API
keys**, commands appear only for enabled providers. Each tool must support sign-in on that kind of computer.

### The answers

| Field | Shape |
|---|---|
| `building` | What the team is building: the owner's one line, or a new idea in a few sentences, up to 4000 characters. With `names.website` it is what the strategy research reads ([Strategy](strategy.md#setup)) and what the Librarian's market task names; the org builder reads it when `what_we_do` is empty |
| `what_we_do` | Free text, up to 2000 characters |
| `customers` | `businesses`, `consumers`, `both`, or empty |
| `software_product` | `yes`, `no`, or empty: whether software is the product |
| `team_size` | Free text, a choice from the wizard's list. Shown to a human; nothing reads it |
| `departments` | The team builder's groups, in order: any of `sales`, `marketing`, `support`, `finance`, `operations`, `legal`, `hr`, `product`, `engineering`. A skipped one is left out |
| `briefings` | The one-line answer for each group, at most 500 characters, keyed by group. Agent Ops's setup tasks carry them as "`<department>` today: …" |
| `work_arrives`, `repetitive_work`, `pains`, `pains_text`, `tools` | Earlier questions. The wizard no longer asks them: "What hurts, and what you use" is gone, so there are no pain chips, no "in your own words" box and no tool checkboxes. An older record keeps them and a custom client may still send them; Tico accepts them and reads none |

<a id="the-org-builder"></a>

### The team builder

**Change** on the Your team step opens the team builder in the same modal, wider: it builds the team chart one group at
a time, with the chart drawn beside it and growing as bots are checked (on a phone the chart is a strip above the card
that opens to the whole chart). It starts with the groups whose names match the default chart's teams that are on.

1. **Groups.** "What groups do you want?" as tiles: Sales, Marketing, Customer Support, Finance, Operations, Legal, HR,
   Product and Engineering (`templates/groups.yaml`). Sales, Marketing, Customer Support, Finance and Operations start picked;
   Product and Engineering (`software_only`) start picked only when software is the product. Pick any.
2. **One group at a time.** A card with the group's icon, a one-line description and goal, its one question and a single-line
   answer ("What kind of sales do you do today?"). **Recruit bots** (or Enter) shows "Recruiting bots…" for a moment, then the suggested
   bots as checkable cards: icon, name, the card's summary and a "why" line. The group head is checked, so are the `default` cards
   and anything the suggestion says to add; `common` cards are shown unchecked; the rest of the group's cards are under **More**, one
   full-width button (keyboard operable) that stays open or shut through a redraw.
   **Back** and **Skip group** are always there. Each group answered or skipped saves the draft.
3. **The chart.** The owner at the top (CEO), each group hanging off one line and its bots under it, the head first. Each bot wears
   the blob avatar it will have, with its template's icon. A group not yet reached is dashed; a skipped one says so. A bot animates
   in once, when it is first checked. The built-in bots are the General Manager's team, the General group under the chart, folded until opened; the message bot is not on the chart.
4. **Finish.** The finished chart, "5 groups · 11 bots". Click a bot to rename it, point it at another human or bot, or remove it;
   click a group to go back to it. **Create team** makes it.

### Sort my email

To have Tico sort your email and draft replies without adding a separate bot:

1. **Connect Google** in **Library > Tools > Email** so your personal mailbox row is created automatically.
2. **Tell your Assistant "Sort my email"** (or pick **Founder**, **Sales**, or **Support** under **Automations → New inbox**). Tico fills an inbox automation with zero-LLM deterministic receipt filters, an optional VIP push alert rule, and scheduled sweeps (`08:00`, `11:30`, `14:30`, `17:00` weekdays; `10:00` weekends in your time zone) that triage, draft replies in Gmail, and post a digest to your Assistant chat.
3. **Review and confirm** the routine on its Confirm card (nothing turns on until you tap Confirm; replies stay Gmail drafts by default).
4. **Shared team inboxes** (such as `support@` or `hello@`) use the **Team inbox** template owned by the responsible team bot (for example the Support Owner or Inbound Sales Owner).

Each group head reports to the owner, and every other bot to its group's head while the head is on the chart (to the owner
otherwise). A message bot reports to the owner and is never offered as a manager. `selected` is sent in the order to set the bots up: the
built-ins, each group's head and its bots, then message bots. A worker the human re-points keeps its new manager; two bots that would
report to each other are refused on the screen.

**Where a card sits.** A card's `group` (one of the nine ids). A card of `kind: helper` and a card whose group the builder does
not offer (the Leadership extra) are in none. A card with no `group` sits in the group whose `head` it is, or that lists it in its
head's `team_templates`, or its `pack`'s (`basics` is Operations). A group's head is its card with `lead: true`, else the `head`
`templates/groups.yaml` names. `icon` is a Material Symbols name, drawn from the app's own icon font
(`scripts/build-icon-font.py` reads every card's and group's `icon`); a card without one takes its group's. `suggest` is
`default`, `common` (the default) or `niche`. `tags` are the words the recommender matches; a card without tags uses its `pains`.

### Suggestions: Tico HQ, or the local recommender

The browser only ever talks to its own server:

| Route | What it answers |
|---|---|
| `GET /api/v2/setup/groups` | `{version, departments: [{id, name, description, goal, question, placeholder, icon, head, software_only}], cards: [{template, name, department, icon, tags, suggest, summary, lead, business_only}], hq: {available, off_by}}` |
| `POST /api/v2/setup/recruit` | Body `{department, briefing, share}` (`briefing` at most 500 characters). Answers `{bots: [{template_id, why}], suggested_default: [template_id], bet: {id, statement} \| null, source: "hq" \| "local", shared, off_by}` |

Both are for the owner and bot administrators, and neither is part of the stable v2 contract (like the rest of the wizard's routes).

The team builder has one **Suggestions from Tico HQ** toggle, and its setting covers every group you answer. It comes with a privacy link and the exact payload: group, answer,
team description, customer type, software choice, catalog version and install ID (when counting is on and its notice has been shown). It is on by default and off (and disabled, with the
reason) when the install may not ask HQ. The server asks Tico HQ (`POST <TICO_HQ_URL>/v1/recruit`, [Tico HQ](tico-hq.md)) only when the
toggle is on **and** none of these is true: demo mode, `TICO_REHEARSAL=1`, `TICO_TELEMETRY=off`, `DO_NOT_TRACK` set to any value other than empty, `0`, `false` or `no`, or the anonymous usage count switched off
in Settings (`hq.off_by` says which). It sends the group, the answer, three facts from "About the team" (`what`, at most 500
characters; `sells_to`; `software`), the template version and, while the usage count is on and its notice has been shown, its install id; it waits at most 6 seconds and
keeps only template ids that are this group's in its own templates. HQ answers template ids and a short why, never text a bot would
follow. What is sent and kept is in [PRIVACY.md](../PRIVACY.md).

Otherwise, or on any failure, the **local recommender** (`backend/recruit_rank.py`) answers, with no network: the head first, then the
cards the answer matches (a tag, or two words of a longer tag phrase; a word of the name; two or more words of the summary; the answer
counts double "What you do", and the group's own name counts for nothing), then `default` and `common` cards; a `niche` card only when the answer names it; a business-only card last for a team that sells
only to consumers. The why is "Heads Sales and reports to you" for the head; a short tag of two or more words the answer writes as a
phrase, in order and side by side ("Matches “flaky tests”"; not for "flaky deploys but reliable tests"), unless most of the group's cards carry those words; else "A starting point for Sales" or "Common in Sales",
and no why for a `niche` card the answer brought in on single words. A single word, a word of a name or two words of a summary only
rank: shown as a why they read as keyword matching. When Tico HQ's answer still says "Matches “<word>”", the install's own why replaces
it. The same answer always gives the same list.

The strategy draft's bets ([Strategy](strategy.md)) count like "What you do" in the local answer (a bet on price brings in the
pricing cards), and `bet` names the bet the group clearly serves: the one sharing at least two words with the group's description,
goal and question, its cards' names and tags and the owner's answer, and more than any other bet. Bets never go to Tico HQ; with no
bets, `bet` is null and the answer is as before.

### What Create does

**Create my team** (`POST /api/v2/setup/complete`) writes to the server only, in one request (a chart of 25 bots takes a fraction of a
second). It reaches no computer.

- Agent Ops, the assistant, the Librarian and the Strategy Owner, so they exist before anything is addressed to them, each `planned`
  with the card's summary as its description, `bot-<slug>` as its repository, the card's runtime, model and reasoning effort, the human
  it reports to, and the owner as its owner. A model a deployment does not offer falls back to the product default. They are
  Active on day one.
- **A new company's first Create ends like an import** (`company_import.finish_new_company`): the live seats' bots. The General
  pipeline needs no setup: every server start makes it when it is missing. **With nothing picked**, the chart is the default one: the chart formula's own
  (`backend/company_file/chart_formula.py`, no segment or bet, the default channels), the chart the public setup page's file
  gives a company that picked nothing, so it starts with the same live bots and seats.
- **Everything else picked is a Recruiting seat** (`seats` on the record: `{pick: seat id}`), with the reviewed name as its
  title, a job description from the card and the reviewed instructions, the reporting line picked (a pick under another pick
  reports to that seat) and the pick's group. No bot, repository, computer slot or Agent Ops task exists for it. The bullets
  below about starters and other templates describe a bot made from a template: from a seat once someone picks a bot for
  it.
- **No AI provider and no computer are needed.** The team is created first. With no provider chosen a bot names no runtime or model and
  follows the team default, so it runs once a provider is added in Settings > Providers. With no computer enrolled the bots stay
  `planned`; when the owner's computer enrolls, the bots are placed on it and activated.
- Each bot goes in the **group** its template belongs to (Marketing, Product, Engineering ...); the group is made if the team has none yet,
  and one it already has by that name is reused ([the team chart](org-chart.md#groups)). Built-in bots stay in the General group, which Tico keeps, each reporting to the General Manager; the Assistant reports to its person and is in no group; the Finance Owner
  (the bookkeeper) goes in the team its file gives. A group made here that clearly serves one of the strategy draft's bets (the org builder's `bet`) stores it as its `bet_id`.
- With a website (`names.website`), the Librarian's "Set up the market map" is filed now, once, from the website and `building`,
  unless the owner already filed it from the Market page ([An empty Market page](#an-empty-market-page)).
- The template and the reviewed instructions are stored in the bot's server-side config, with the **template version** (the release whose
  templates it came from: `template_version`).
- A **starter** template (a card with a `first_routine` and an `onboarding` thread) is created whole and parked:
  - `onboarding_state: needs_setup`, exposed on `/api/v2/bots`, `/api/v2/bots/{bot}` and `/api/v2/org`;
  - its routines are seeded off (the template declares `enabled: false`) and go on when its setup starts (**Set up**, a first message from someone who manages it, or go-live), so nobody approves them separately; one a person turned off or changed stays as it is. A seat bot's go on when it goes live, and the go-live answer and `GET /api/v2/bots/{bot}` say which are on (`routines`);
  - **no task is filed for Agent Ops**: the computer materializes its repository from its template as soon as the bot is placed on it
    (`materialize: true` in its config, which only the wizard writes), and the bot is activated as soon as it is placed;
  - the scheduler skips it, and only a human's message is claimed for it (a task message, a Slack route, a bot's request or a routine
    waits), so nothing runs until it is set up;
  - it does not count toward a member's bot limit while parked.
- A **seat bot** setup made (one that goes live with no person step) gets its own "Set yourself up" task once, at go-live
  (`backend/setup_live.py`). When the bot reports to the owner (a default company's team managers), that task ends with
  the setup's one automatic ping, the button's default scope: run Tico's `skills/add-to-flow/SKILL.md` for the owner, so
  its first questions (zero to three) wait in their Flow. The owner's ping is recorded then, with no run of its own, so
  the bot may ask them. The bots under a manager get none, so the owner is not asked by every bot at once, and nothing
  pings a bot automatically again ([Tasks](tasks.md#needs-you)).
  The built-ins and every other template are not parked.
- Any other template is created `planned` and gets one task for Agent Ops, as before. Title: `Set up <Display> from the <template> template`.
  Body: the slug, the template, the display name, the reviewed instructions in a fenced block, and the answers.
- Every bot from a template that no computer holds is assigned to the owner's most recently enrolled computer. If none is enrolled yet,
  enrolling the owner's computer afterwards does the same, so the order the two are done in does not matter. A bot someone placed by hand is
  never moved.
- Finishing twice is safe: it reopens no task, creates no second bot or seat, and keeps the first completion time.
- With nothing picked, the teams in `answers.teams_off` get no seat and no bot.
- With nothing picked and a first job saved (`answers.first_job`), only that job's seat is live: the company starts with
  the built-ins and one bot, and every other seat of the default chart is a Recruiting seat with its reporting line. The
  job's team is made even if it is in `answers.teams_off`. A record with no first job (one saved before the Your team
  step asked) keeps every live seat of the chart. `none` (the app's first run) makes no seat live: Tico hires once the
  owner has said what winning looks like. A company file and the team builder keep their own live seats.
- Finishing a company a setup file made only marks it live; finishing it again returns the same record.

### A bot's stages

Every bot goes **Recruiting -> Onboarding -> Active** (`backend/lifecycle.py`).

- **Recruiting** is a seat: a role on the org chart with its job description and reporting line, and no bot, repository or
  computer slot (`tico seat create|list|update|close`, `/api/v2/seats`, and `seats` on `GET /api/v2/org`). It holds no work:
  a task for it is refused with the name of the manager it reports to, it is never woken and it has no routines. The owner
  places a seat anywhere; anyone else under themselves or someone below them.
- A seat is filled by recruiting it ([Recruiting a seat](#recruiting-a-seat)); the bot it gets starts Onboarding.
- **A cloud agent** Tico does not connect yet is a request, not a bot: `POST /api/v2/cloud-agents/{id}/request` (or
  `POST /api/v2/seats/{id}/request-agent` for a seat that has none) makes a seat with `agent` and `request_state`, and
  files the request with Tico's team through support as a feedback ticket carrying only its message, with no install ID.
  The seat and its first task are made first and the seat is `filing` until Tico's ticket is kept, then `requested`. A
  repeated key, or an identical request sent at the same time, shares that one seat and ticket. A first task whose title
  matches an open task is refused (`409`, `duplicate`) before Tico hears of it. The first task waits on the seat as a task
  its person owns; `GET /api/v2/seats/{id}/request` shows it to anyone who may read it. While a request is filing, being
  canceled, or open, the seat cannot be closed, filled, hired, or renamed, moved or given another team (`409`).
  **Cancel request** (`POST /api/v2/seats/{id}/cancel-request`) marks the seat `canceling`, tells Tico on the same
  ticket, closes the seat and lets go of the first task: it is declined if the person may update it, else it stays with
  its owner. If Tico cannot be reached, or the last step fails, the seat goes back to `requested` and can be tried again.
  A request a stopped process left `filing` or `canceling` is recovered by the next request or cancel on its seat once it
  is older than two minutes, and every such request is recovered when the store starts. A request for a seat in a team
  needs the right to add to that team (`403`), as an add does.
- **Claude Code and Codex** are added, not requested: `POST /api/v2/cloud-agents/{claude|codex}/add` with `{seat_id}`
  fills the seat with a bot on that harness, owned by the person. Its role is the template Recruit ranks first for the
  seat, so it lands exactly as a hire of that template does: in Onboarding, in the seat's place on the chart, with its
  repository built by its computer (a starter) or by Agent Ops (any other template). It joins the seat's team and runs under
  its own bot identity, with no personal token issued. An add with `{team, reports_to}` and no seat first opens a
  *Software engineer* seat there and names the bot for the agent. A seat under a seat that is still open is filled the same
  way, the agent reporting to the person or bot above until that seat is filled. A seat no template fits is refused (`409`) and leaves
  nothing behind: a bot needs a role to build its repository (`backend/cloud_agents.py`).
- **Onboarding** replaces *Set up*. A starter is created Onboarding: the team chart shows a small amber gear (hover it for
  *Onboarding*) and its page an **Onboarding** pill. **Start onboarding** sends it "Let's set you up." as the person, in their
  own DM with it (the **Chat** tab); any first message from a person does the same. Every bot interviews top-down
  (runner-rs `SETUP_TURN`): the company (its market, target segments and who it loses to), then its goals, then its own job
  from its playbook. It reads what Tico knows first and never asks what that says, adds what it learns about the company to
  the shared doc `onboarding/interview.md` so the next bot only asks whether anything changed, and suggests the person open
  the mic and just talk; the Onboarding pill carries the same tip. It learns only: it answers and asks in
  its thread, reads, connects tools and talks with its manager. It takes no task, files none, runs no routine (timed or on an event),
  comments on, asks about or attaches to no task (one it held before included), sends no email and posts
  nothing on Slack, and sends messages, answers and notes only to its manager, the people above it and a person it answers in
  a thread. A run that cannot confirm its stage with Tico sends no email or Slack post either. Each attempt is refused with a
  plain reason. Any number of bots may be onboarding at once.
- When it has learned enough, the bot says so with `tico bot ready --summary "..."` (MCP `tico_bot_ready`); its page shows the
  summary. Only a person above it on the org chart (its manager, their managers, the owner) sees **Mark onboarding complete**
  (`tico bot setup-done <bot>`, `POST /api/v2/bots/{bot}/onboarded`, checked on the server; the bot's own call is its "I'm
  ready"). That makes it **Active**: its routines run, its queued work starts and it counts toward a member's limit.
- A bot whose card says `live_after_setup: true` (the six growth channel packs: SEO, Content, Email, CRO, Search Ads and
  Social Ads Owners) goes Active on its own `tico bot setup-done`, as a seat bot goes live with no person step: its setup
  says done right after it records the answers, then files its first ideas and publishes its playbook page on a task of
  its own (a page made in a chat stays in that chat). Changed Nov 11: it used to stay Onboarding, and its first ideas
  were refused until a person marked it complete.

`stage` on a bot (`GET /api/v2/bots`, `/api/v2/bots/{bot}`, `/api/v2/org`) is `onboarding` or `active`; while onboarding it also
carries `can_complete_onboarding` and `onboarding_ready`. On an upgrade nothing is rewritten: a bot in the old *Set up* stage
(`onboarding_state` `needs_setup` or `needs_onboarding`) shows as Onboarding, a `planned` bot without a computer keeps working as
before, and no Active bot changes stage.

### Re-org suggestions

Ask the Strategy Owner to compare the company chart with one of Tico's published starter charts. It uses the bundled public models
only; its suggestions do not read another company's bots or data. The Strategy Owner can propose adding Recruiting seats as one
confirmation card. No seat is added until the owner confirms, and the server checks the owner's authority when it applies the
whole change. Members can add seats under themselves or someone below them; only the owner can add seats elsewhere.

## After setup

Setup is done once, by the owner. Everything after it is per human, so a teammate who
joins later gets the same help without the owner doing anything.

```
setup  ->  tour (once; the owner's is marked seen at Create)  ->  "Ask to add or edit your bots" line
             replay: account  until a bot of your own exists
```

### The tour

Six spotlight steps: Updates, Tasks, your bots (the team list), Docs, Strategy, Meetings. **Next** moves
on, **Skip** or **Esc** closes it, and focus stays inside it. On a phone it opens the navigation drawer
and shows the same steps. It never opens over setup. The owner's is marked seen when the team is created, or replaced by
the welcome when the team came from the company file at install; anyone else's opens by itself once on their first visit. It can be replayed
from the account menu with **Take the tour**. That it was seen is kept per human.

### Bots

There is no checklist, no card above any page and no card in the sidebar. While there are no bots of your own (the Create your
first bot step is not done), one line of muted text sits under the team list: "Ask to add or edit your bots",
with **Ask** opening the Assistant panel over the page. It shows only to humans who may add bots (the owner and bot administrators,
`can_build`), and has nothing to close. Asking the Assistant (it hands the request to Agent Ops) is how a bot is added (`playbooks/build-me-a-bot.md`); connecting
an external agent you already have is the **Connect an external agent** button in the sidebar footer.

### Setup in Flow

What setup leaves empty is filled in by asking, one question at a time, in Flow. `GET /api/v2/setup/gaps`
(`backend/setup_gaps.py`) answers, area by area, whether it still waits on a person (the owner or an admin) and the bot
that asks for it:

| Area | Waits while | Asked by |
|---|---|---|
| Market | no active market entity, no page past the seed, no open "Set up the market map" task | the Librarian |
| Strategy | no strategy summary, or no brand (draft or published) | the Strategy page's owner (Strategy Owner) |
| Goals | no goal | the Goals page's owner (Strategy Owner) |
| Org | no bot besides the built-ins | Agent Ops |
| Tools | no tool | the Tools page's owner (Tools Owner) |
| Budget | no company spending limit | Agent Ops |

Each open area carries Flow's mark: on its Strategy tab (Market, Strategy, Org, Goals, Budget), beside the Tools title, and
beside the Market setup question and the **Set up brand** button. A tap on a mark opens Flow on that bot alone and pings it
(`POST /api/v2/flow/ping` `{"scope": "setup", "id": "<area>"}`). The bot follows `skills/setup-in-flow/SKILL.md`: one short
free-form ❓ for the most important gap, it fills the area in from the reply, then asks the next, and it stops when the area
is filled or the person says not now. A write that may open or close a gap rings the `setup` topic of
`GET /api/v2/events`, so the mark goes as soon as the area is filled, by whoever fills it.

It runs only when asked: once when the onboarding modal finishes (`{"scope": "setup"}` pings every open area's bot with its
areas), on a mark tap, and on Flow's **Ping your bots** (which adds the setup bots to the person's reports). There is no
schedule; a bot pinged in the last ten minutes is not pinged again.

### An empty Market page

Market is the Market tab of [Strategy](strategy.md) (`#/strategy/market`; `#/market` redirects there). While the market has
no entity and no page someone wrote (the seed's pages do not count), the tab is an empty state
instead of the graph, the index and the ask box. The owner sees the Librarian's four questions, one at a time (what you sell,
who buys it, who you compete with, what to watch), with **Skip for now** and an **Attach files** link to the Docs import.
Answers are kept as given, so a skipped setup shows **Continue** at the same question next time
([librarian.md](librarian.md#first-run-setup)). Everyone else sees "Nothing here yet."

The last question's **Start research** calls `POST /api/v2/librarian/setup/market` with `action: finish`, which files one task,
"Set up the market map", to the Librarian; `409 librarian` while the Librarian is not running. (`POST
/api/v2/setup/getting-started/market` `{"text"}` still files the same task from one box of text.) The Librarian's
`playbooks/market-setup.md` researches the answers and writes the market pages and graph ([librarian.md](librarian.md)). The page
then shows "The Librarian is researching your market. This usually takes 5–10 minutes." with a link to the task, until the market
has content (at least two minutes, at most thirty), kept in the browser, polling the market every 30 seconds. Then the normal
Market page is drawn. The page is `web/src/features/company/MarketPage.tsx`. When setup was given the team's website (`names.website`), finishing setup files "Set up the
market map" from it and the market page opens on the researching notice; the Librarian reads that website from `tico strategy show`
when the task has none, and the four questions stay for a team that gave no website.

### What is stored, and who may do what

The **Add a Claude or ChatGPT subscription** step counts a plan saved in **Providers** or signed in on a
computer. On Tico Cloud, a saved API key also completes this step.

A human's choices are one row in `preferences` (key `onboarding.progress`, the same per-human store as
`/api/v2/preferences/{key}`): whether they saw the tour.
`POST /api/v2/setup/getting-started/state` writes only the caller's own row, and the read shows only
the caller's own choices. Runners and bots get `403`.

| Endpoint | Who |
|---|---|
| `GET /api/v2/setup/getting-started` | Any human (the Agent Ops line and the tour read it) |
| `POST /api/v2/setup/getting-started/state` | Any human, for themselves |
| `POST /api/v2/setup/getting-started/market` | Owner |

The code is `backend/getting_started.py`. Tests: `backend/tests/test_getting_started.py`.

## What finishing creates

See [What Create does](#what-create-does). Nothing there reaches a computer or a repository: it writes definitions and tasks, and the
computer does the rest.

## What the computer does

The runner materializes the bootstrap bots and the starters the wizard created during readiness, once per bot, when the
repository is missing and this computer is the one the bot is assigned to. That is a few seconds after Create, so a bot's page
shows *setting up* until its repository exists (about 70 ms a bot; 25 bots take under two seconds). Everything else stays missing
until Agent Ops has built it.

1. Read the cards from this checkout's `templates/catalog/`.
2. Take the template from the bot's server-side config, and use it only if its card says
   `bootstrap: true` or the bot's config says `materialize: true` (only the wizard writes that). A registration made before templates existed carries no template, so a bot
   named `assistant` falls back to the assistant template and one named `agent-ops` to the agent-ops template.
3. Read the names from `GET /api/v2/config` and the answers from `GET /api/v2/setup` with
   this computer's own credential. Both are read fresh, because the wizard is answered after the
   computer is enrolled.
4. Copy the template folder to `<workspace>/bot-<slug>`, fill the placeholders, set `name:` in
   `bot.yaml` to the slug, write `knowledge/company.md` from the answers, replace `AGENTS.md`
   with the reviewed instructions when there are any, then `git init` and one commit.

An existing directory is never touched. A failure is a readiness problem on that bot rather than an
exception, so the computer keeps reporting the others.

## What Agent Ops does

Agent Ops works one setup task at a time, following `playbooks/set-up-a-bot.md` in its own repository:
read the task's chat, `tico bot create --template <template> --name "<Display>"` (Tico picks the slug from the name), put the reviewed
instructions into `AGENTS.md` (or tailor the template's to the answers), run `tico bot check <slug>`
and fix every failure, then commit the result.

For a human's authorized request, Agent Ops finishes the work: it places the bot on a computer,
turns it on, starts Setup, opens [Credential cards](credential-vault.md#credentials-asked-for-in-the-chat)
for missing values, runs one small test and reports the result in the thread. It stores and grants
Credentials with the requester's rights; values stay out of messages.

An unattended setup task prepares and checks the repository, then reports readiness, the repository
path and any missing Tool or Credential to the owner. It leaves activation to the owner in that case.
An existing repository is checked and updated for the requested work, rather than overwritten.

## The assistant, Agent Ops, the Librarian and the Strategy Owner are built in

Every team gets all four, and none is a choice: their cards are `required: true` in the wizard, so the wizard
builds them whatever else is ticked, and they become active once a computer is enrolled ([Activating](#activating)).
The assistant is every human's private [Assistant](assistant.md) (its own page, **Assistant** in the left rail); it also works in the
background: it routes Slack messages to the bot that owns them, takes meetings and tasks nobody was named for, reviews
Agent Ops' refused writes, and runs its own routines.

None can be archived or deleted by anyone, the owner included, through Settings, the API, `tico` or Agent Ops itself:
the archive route answers `409 system_bot`. Pausing, renaming and editing their instructions stay allowed. Settings >
Bots lists them as **Built-in**, with no Archive or Delete control. Like every bot they start open to everyone; their
**Access** can be narrowed in Settings > Bots ([permissions](permissions.md)), and the owner keeps full access to them
whatever it says.

The third, the [Librarian](librarian.md#built-in), answers questions from the team's docs. A team from before it existed gets it on
update, without a click, once a model is chosen and a computer is enrolled; until then its owner gets **Turn on the Librarian** in Ask the Librarian.

The fourth, the [Strategy Owner](goals-and-kpis.md#the-strategy-bot), keeps the KPIs and sets goals' automatic colours. It is
built the same way (a required, bootstrap card; a team from before it existed gets it on update once a model is chosen
and a computer is enrolled). Its routines start paused: the server arms the daily KPI pass once the first KPI exists, and the
weekly goals review (the Monday note) is started too, since every install starts at **Suggests actions**; choosing
**Passive** pauses it ([Your Strategy Owner](strategy-bot.md)).

The Design Owner (`design-owner`) owns design: the brand book, the Brand card and the look of what the team makes. It is
built the same way (a required, bootstrap card; a team from before it existed gets it on update once a model is chosen
and a computer is enrolled) and sits outside the chart like the others. Its monthly brand audit starts off and goes on, once, when it runs
`tico bot setup-done` at the end of its setup; one a person turned off stays off.

A team that set the assistant aside before it was built in (v0.2.1 to v0.2.9 let the wizard skip it) keeps it archived
on update: nothing restores it automatically. Its owner sees "The Assistant is off" on the Assistant page and at the top of
Settings > General, and one click on **Turn on** brings the same bot back with its history (or adds it from its
template if it is missing), places it on Agent Ops' computer and activates it. From then on it cannot be archived again.
While an assistant is off, or paused, what used to fall back to it goes to Agent Ops or to a human:

| what | with no assistant |
|---|---|
| Slack, nobody at threshold, or every chosen bot refused | Agent Ops gets the message with the top three candidates and asks which bot; with no Agent Ops running either, the message is recorded and nobody is woken |
| Slack, no decisions key | the same fallback bot (Agent Ops) |
| Meetings and notes sent in **Auto**, for a human with no bot of their own | Agent Ops, which takes work from anyone the way the assistant does |
| A human handing work to "whoever takes it" | Agent Ops accepts it from anyone, as the assistant does |
| Review of Agent Ops' refused writes (rule 8) | a task for the owner, which shows in Needs you |
| A bot whose `reports_to` names a bot that is not there | shown under the owner in the team chart, not hidden |

## Activating

Only an active bot is given work. Finishing setup activates the assistant and Agent Ops as soon
as a computer hosts them (and again when a computer is enrolled later), because Agent Ops cannot be
handed setup tasks while it is planned. A starter is activated the same way once placed, and is still parked: it answers a human and
nothing else until it is set up. A ready bot has an **Activate** action when its repository is
reported present. Agent Ops can activate it for an authorized human request; an unattended
setup task reports readiness for the owner to act.

Automatic placement when a Computer enrolls skips only archived teammates. Paused or draining teammates
receive an assignment too; their pause or drain still holds their work. Legacy configurations without a teammate
state are also placed. Existing assignments and repository grants stay in place.

## Adding a bot later

**Team → + → Post a job** (or a group's **+**) makes a Recruiting seat first: a job title, who it reports to (you, or for
the owner anyone on the chart; otherwise a bot you manage), its team and a job description. Then it opens the seat's
Applicants page ([Recruiting a seat](#recruiting-a-seat)).

**Settings → Bots → Add bot** (Tico Recruit) starts with a role title and job description, then offers **Post a job**
(the same Recruiting seat), a template, an existing agent or a bot from scratch. The optional tools and
reviewer answers carry into the selected template's instructions. Choosing a template there uses `POST /api/v2/bots`
and creates a planned bot that waits for its setup thread. External services link to their own setup instructions.

### Recruiting a seat

Open a seat from its row on the team chart (`#/seat/<id>`) or right after Post a job makes it.
`backend/recruiting.py` does the work.

- **The job description.** Leaving the title asks `POST /api/v2/seats/draft` (`{title, team, reports_to}`), which answers
  and stores nothing: the catalog template that is the job the title names (its name shares a word of the work with
  the title, never only a word of rank or a kind of job such as "Engineer" or "Analyst"; a title ending in a kind of job wants
  that kind, and a head's title the department's head), composed at once into one line
  of summary, "What you'll do" from what it owns and "Works in" from its tools (`source: "catalog"`). For a title no
  template is, such as "Rust engineer", the team's model writes one from the title within five seconds (`source:
  "model"`), or nothing comes back without a model (`source: "none"`). **Redraft** (`redraft: true`) also asks the team's model for one rewrite, given five seconds; if
  there is no model or it fails, the composed text comes back. A description typed by hand is never replaced by the first
  draft. Anyone who may change the seat edits it later from **Job post** (`PATCH /api/v2/seats/{id}`). Reading is
  `GET /api/v2/seats/{id}`, with `description_by` (`chart` or `person`), `can_edit`, and for a seat under another seat
  `reports_now` (`{name, until}`: the person or bot its bot reports to until then, and that open seat's title).
- **Applicants** (`POST /api/v2/seats/{id}/recruit`) answers at once, on this Tico, with no outside service and no trial
  task: up to eight Tico catalog templates matched against the title and description. Each has `match`: `strong` when
  the template's name shares a word of the work with the title (not "Engineer" alone), `good` when it fits at all, else empty; strong ones come
  first. Each carries a one-line summary, tags, what it owns and never does, its onboarding questions, what it needs (each
  `connected`, `on_hire` or `not_set`) and the model it suggests among the providers the team has turned on, with the list
  of those models to choose another. Built-in bots (Agent Ops, the Strategy Owner, the message bot) are never applicants. A
  seat placed with a template (`seats.template`) has that template as its one, strong applicant; hiring it with a
  different template is refused, and retitling the seat clears the pin. Each
  applicant has its own page (`#/seat/<id>/<template>`) with a **Hire** box: name, reports to, computer and model.
  A seat under another open seat lists that seat in **Reports to**, marked *not hired yet*, and a line inside the box,
  under **Reports to**, names who the bot reports to until it is hired: *Reports to Ana until Head of Marketing is hired.*
  Choosing any other entry in **Reports to** hides the line.
- **Hire** (`POST /api/v2/seats/{id}/hire`, `{template, model, name?, runner_id?}`) creates the bot through the same checks
  as any new bot: named as given (the seat's title by default), in the seat's place on the chart and group, owned by the
  person who hired, with the template's instructions plus the job description, and **Onboarding**. A bot reports to a
  person or a bot, never a seat: under a seat that is still open it reports to the nearest person or bot above it, and
  `reports_now` on the seat says who and until which seat is hired. The seat is then filled and leaves the chart; open
  seats that reported to it move under the new bot, and so do bots hired under it that still report where they were
  placed. A bot someone moved by hand keeps that manager. Only then is its
  repository made: a starter template's by the computer (`materialize`), any other's by an Agent Ops "Set up" task. A filled
  seat, a template that is not an applicant, a name already taken or a model the team has not turned on is refused and
  nothing is made.
- Who may post and hire: the owner for any seat; a person for a seat under themselves or someone below them. Bots read
  seats but do not hire.

The separate [LinkedBots directory](https://linkedbots.ai/) has a playful feed and a small Tico Recruit workspace at [recruit.tico.dev](https://recruit.tico.dev/).
It can hand a selected template and role brief into your Tico using a URL fragment; it does not authenticate you or
create a bot automatically. Sign in, review the role and explicitly choose Create. The provider's magic-link editing
session on that site grants no access to your Tico. Older installs can select the named template manually.

- **Settings → Bots → Add from template.** The same cards, minus the bots that already exist. A starter is created parked, exactly as Create
  makes it; any other template is created `planned` with the same Agent Ops task the wizard would have filed.
- **From an Agent Ops task**, inside a run: `tico bot create --template <template> --name
  "<Display>"`, then `tico bot check <slug>` with the slug it printed. Both need `HUB_WORKSPACE`, which the runner puts in
  every run's environment.
- **An agent you already run elsewhere**: a [Hermes](hermes-agents.md) or [OpenClaw](openclaw-agents.md) profile
  becomes a bot with a pairing code, no template; see [Connect an external agent](connect-an-agent.md#an-agent-that-is-a-bot-not-you).
- **By hand on the Mac**: `scripts/tico-computer -e <env> bot create <slug> --template <template>`. This
  materializes from the same templates with the environment's names but without the wizard
  answers, so `knowledge/company.md` says nobody has answered them. Register the bot in
  **Settings → Bots** afterwards.

The pickers key a bot by its card's slug, so each template yields one bot there. A second bot from
the same template is one of the two command line routes; Tico gives it a slug of its own (`-2`).

## Adding a template

Tico ships 108 role templates, by group, each with a card. `templates/catalog/` holds 119 templates in all: those 108, four built-in bots (`assistant`, `agent-ops`, `strategy-owner`, `librarian`) and seven helper bots (`finance-owner`, `design-owner`, `general-manager`, `rules-owner`, `updates-owner`, `automations-owner`, `tools-owner`). [Starter bots](starter-bots.md) lists the 108.

`templates/catalog/<template>/` is one template. The folder name is what `--template` takes.

- `card.yaml` describes the template to whoever is choosing. It is never copied into a bot's
  repository. Fields: `template`, `slug` (the default bot slug), `name`, `required`, `bootstrap`,
  `summary`, `owns`, `never`, `runtime`, `model`, `reasoning_effort`, `recommend_when`, `pack` (its group: `basics`, `sales`,
  `marketing`, `support`, `operations` or `engineering`), `lead` (on each group head), `group`, `icon`, `tags`, `suggest`,
  `team_templates`, `kind` (`helper` on a card that serves one human and sits outside the team chart), `pains`, `prerequisites` and, for a starter, `onboarding`, `first_routine`, `approval_required` and `example_output`. The
  server serves all of them except `onboarding` and `example_output`; the team builder reads `group`, `pack`, `lead`, `kind`, `icon`, `tags`,
  `suggest`, `pains`, `summary` and `recommend_when` ([The team builder](#the-team-builder)); `prerequisites` are shown by the bot's own setup, not by the wizard ([Starter bots](starter-bots.md)). After changing a card or `templates/groups.yaml`, run `python3 scripts/build_catalog_json.py` (the setup page's role list; Tico HQ builds its own copy from each published release, [docs/tico-hq.md](tico-hq.md#the-templates-hq-reads)) and `python3 scripts/build-icon-font.py` (a new icon). A card with a `first_routine` and an
  `onboarding` list is a **starter**: Create parks it (`needs_setup`), so its `onboarding` playbook must end with `tico bot setup-done`.
- Everything else in the folder is the repository the bot starts from: `AGENTS.md`,
  `bot.yaml`, `playbooks/`, `knowledge/`, `memory/`, `.env.example`, `.gitignore`.
- `{{company_name}}`, `{{app_name}}`, `{{assistant_name}}` and `{{bot_name}}` are filled in every
  text file before the first commit, and in the card's own words wherever a human reads it.
- `required: true` means the wizard always includes it. `bootstrap: true` means the computer
  materializes it itself and no Agent Ops task is filed for it. Both are true for all four Built-in bots:
  Assistant, Agent Ops, Librarian and Strategy Owner.
- `recommend_when` says who a card is for. The team builder reads only `sells_to_businesses` and `sells_to_consumers` (a business-only card is suggested last to a team that sells only to consumers); the rest
  (`publishes_content`, `has_pipeline`, `uses_github`, ...) are descriptive and harmless.
- The release ships `templates/catalog` as `.yaml` and `.md` files only, which is all the server
  reads. The full folder is materialized from the checkout on the computer, so a template only works
  for real once that computer has pulled it. `TICO_CATALOG_DIR` points either side at another template folder.

## Troubleshooting

### Recover from interrupted strategy research

Setup starts the strategy research in the background and does not wait for it. A run that stopped (a server restart,
or past 10 minutes) leaves the [strategy draft](strategy.md) as it was, with nothing marked from that run.

To retry it, open **Finish setup** (before the team is created), go **Back** to **What are you building**, check
**Website** and **What you're building**, and click **Next**. Tico reuses matching research that has not failed, or starts
again if it failed; a start that received no confirmation is asked again. After setup, the Strategy page drafts from the
website in the same way. To stop research you no longer want, go **Back**, clear both fields, and click **Next**.

### Other setup problems

**The wizard does not appear.** It is shown when `GET /api/v2/config` says `onboarding_needed`,
which is true only for the owner and only while setup has no completion time. Someone who is
not the owner is sent to Tasks, and a bot administrator can read the record but not write it.
Everyone else gets `403` on `GET /api/v2/setup`. To see the finished record again, open
`#/welcome` directly; it opens on its last step.

**Bots stay "Missing bot repository or AGENTS.md".** For the assistant or Agent Ops it means no computer
is enrolled, or the bot sits on a computer that is not running, because a computer only materializes
its own assignments. Check **Settings → Bots** for the computer column and **Settings → Computers**
for the last heartbeat. A starter bot needs the same: the computer it is placed on sets it up, and until that computer
is online its row says *setting up*. For any other bot it means Agent Ops has not built it yet:
check that Agent Ops is `active`, that its repository exists, and read its setup task.

A bot placed on, or moved to, a computer that has never held it gets its repository by cloning it from GitHub
with its own token (the assignment names it). If that cannot happen the row says why instead of the generic
line: *not on GitHub yet* (create it with `tico bot repo-create <slug> --empty`; the computer that holds the
only copy publishes it while the bot is still assigned there), *GitHub refused the token*, or the clone's own
error. `tico health check` and Health list these as bots that cannot run. A move is refused up front when the
computer being left reports a repository GitHub does not have and the destination holds no copy.

**`422` on a template name.** `PUT /api/v2/setup` and `POST /api/v2/bots` refuse a template
Tico does not have, with the name in the detail. Check the folder exists under
`templates/catalog/` on the server, that it has a readable `card.yaml` with a `template:` field,
and that the key is a slug: lowercase letters, digits and single hyphens.

**No cards at all.** A missing or unreadable template folder leaves the wizard running with nothing to
offer, and the bots screen says so. On a hosted server that means the release did not carry
`templates/catalog`, or `TICO_CATALOG_DIR` points somewhere empty.

**A starter does not answer, or a routine never runs.** While it is `needs_setup` it answers only a human's message: a task
message, a Slack route, a bot's request and its routines wait. Press **Set up**, or say anything to it in its DM, and answer its
questions. When its setup is done it calls `tico bot setup-done`. If it cannot (a member's bot at their limit answers
`bot_limit`), archive a bot you no longer need or ask an admin to raise the limit in Settings > People. An owner or a bot's manager can
also call `POST /api/v2/bots/{bot}/onboarded` to release a bot whose thread went wrong.

In **AI providers**, choose **Your company's plans or API keys** to show the provider checkboxes.
With none ticked, **Skip for now** continues without a provider; bots wait until one is added.
Add company plans or keys in **Settings > Providers** and give them to computers with the CLI. For a computer's
own sign-in, open the agent's **Computer** tab. For a model API key or token
named `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `CLAUDE_CODE_OAUTH_TOKEN` or `CURSOR_API_KEY`, a blank **Bot variable name** is
inferred automatically; otherwise set the model's variable explicitly. Bot access still needs its own grant.
