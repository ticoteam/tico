# First-run setup

The first time the owner opens a new company, Tico sets it up with them in its own chat: the Assistant's place on a
computer, Tico's card on a phone (`web/src/features/start/SetupChat.tsx`). Nothing runs before a plan is connected, so Tico's first lines are the app's own, each with its card
in the chat:

1. **Welcome.** "Hi, I'm Tico. I help companies win, with a team of AI agents."
2. **Connect your AI.** One card lists every way: a Claude, ChatGPT or Gemini subscription, or an OpenRouter, OpenAI or
   Anthropic key. **Connect** beside a subscription starts its sign-in; beside a key it takes the key. Connect as many as
   you like, then **Continue**. A subscription is what we recommend: it runs your agents' model calls, which leaves your
   credit for cloud compute and optional Tico services. An OpenRouter key runs the models no subscription covers and
   answers Decide's questions when no Agent Tools key, TypeSafe key, `TICO_DECIDE_*` setting or company Anthropic or OpenAI
   key does ([configuration](configuration.md)). With nothing connected the button is **Skip**: it opens Tico right
   away, without the email and tools steps, and says how to [connect a model later](#connecting-a-model-after-skip).
   While no computer is online to sign in on, the card says it is waiting for one, links to **Settings > Computers** and
   still takes a key (on Tico Cloud, Connect starts the company's own machine instead).
   A sign-in that fails offers Try again or its token pasted instead, and every other way stays offered.
3. **Email.** Connect Gmail so agents can read and draft the owner's mail, or Skip. An install with no Google OAuth app
   leads with Skip, and an admin may set one up there.
4. **What tools do you use?** One card, names only, no sign-in or key: Team chat (Slack, Microsoft Teams, None), Tasks
   (Tico, Linear, Jira, Asana), CRM (HubSpot, Pipedrive, Attio, None), Also (Google Calendar, Google Drive, Notion) and
   an Other name, then Done or Skip ([What tools do you use?](#what-tools-do-you-use)).
5. **Stay in touch.** One line, no choice to make: Tico will reach you in the desktop app when you're needed (in a
   computer's browser, linked to the app's download). Notifications are in **Settings > Account**; on a phone, add
   Tico to the home screen for [push](push.md). What email sends depends on the install ([the thread digest](thread-helper.md)).
6. **Live.** As soon as every step is done or skipped, the app says "Going live" and finishes by itself. The finish (`POST /api/v2/setup/complete` with `hand_off`) makes the built-ins and owes the owner's "Set up
   my company." to Tico (`hand_off_owed`). It is said in their chat, once, as soon as the Assistant is active and has
   a model of the company's own (never Tico models alone): a plan or API key, an OpenRouter key given to it with a model
   that runs on it, or its own OpenClaw or Hermes agent paired. That is checked at the end of the finish, at every start, when
   a computer enrolls, on a move onto cloud machines, and when a plan or key is saved, a key is given to the Assistant,
   its model or the company's providers change, or its agent is paired. A reload or a lost answer never
   loses it. Tico takes the setup over in its chat, winning first: what winning looks like, the company and its website,
   the chart, each owner's goal under the company's, then their first drafts in the Inbox, and the owner's
   feedback becomes rules (`templates/catalog/assistant/skills/set-up-the-company/`).

### Connecting a model after Skip

Tico starts setting the company up as soon as one of these is done:

- **A Claude, ChatGPT or Gemini plan, or an Anthropic or OpenAI API key:** connect it in **Settings > Providers**.
- **OpenRouter:** in **Settings > Providers**, an owner or admin presses **Add**, chooses **OpenRouter key** and pastes
  it. That turns OpenRouter on and gives the key to Tico, the Assistant; one with no model yet, or on Tico models by
  default, then runs on its recommended model. In a company that already chose another provider, pick a `pi` model for
  the Assistant (**Settings > Agents**). **Change** and **Remove** are in the same place.
  Every other agent that should run on OpenRouter needs the key too: open the OpenRouter app in **Library > Apps** and add
  the agent to who can use it. Its runs get the key itself, not one behind Tico's proxy, so **Everyone can read** never
  gives it out. From a terminal, the same is
  `tico credential add OPENROUTER_API_KEY --env OPENROUTER_API_KEY --from-env OPENROUTER_API_KEY`, then
  `tico credential grant OPENROUTER_API_KEY --to assistant`.
- **A local model:** Tico runs none itself; an [OpenClaw](openclaw-agents.md) or [Hermes](hermes-agents.md) agent on your
  own computer brings it. Set the Assistant's model to OpenClaw's or Hermes's own model in **Settings > Agents**, run the
  `pair` command from that guide on the computer, and approve its code with
  `tico agent pair approve <code> --bot assistant`. The Tico address the command needs is in **Settings > Computers**,
  under **Add computer**.

### From a brief

On a new self-hosted server you can bring your plan from [tico.dev](https://tico.dev).

1. On the site, choose **Go live** and **Download JSON**. Keep the file private.
2. Sign in as the owner. On the **Connect your AI** card, choose **Import plan** before **Continue** or **Skip**.
3. Choose `tico-company.json` and review the company, goal and team. **Cancel** keeps the file on your device.
   **Import** saves it to your server. Only import a plan you trust. Once saved, it can’t be replaced.
4. When you see **Your team is ready**, connect your AI to run the agents. You can also skip and connect later.

A reference-only `tico-draft.json` or a legacy YAML file won’t import. A Tico Cloud plan arrives through signup.

The brief includes the goal, plan, people, owners (each with a goal, plan, agents
and a first draft), rules, limits and tools (`backend/setup_brief.py` checks it; unknown keys are refused). The cell
stages it at `add` (`--brief`, [cell](cell.md#companies)), or the owner gives it once with `POST /api/v2/setup/brief`
before setup is finished (the same brief again is a no-op; a different one, or any after the finish, is a 409). It
sets the company name and website when blank and names the tools, so the first run skips **What tools do you use?**
and opens on connecting the AI (Claude, ChatGPT, Gemini, or an API key). `GET /api/v2/setup` says `brief: {given, applied}`.

It is built once, with no model (`backend/setup_brief_apply.py`), and only after setup is complete. The finish builds it
right after the built-ins when the General Manager is there; otherwise the hand-off builds it just before it says
"Set up my company.", which is never held for it. Built: the company goal and plan page, each owner as an active agent
reporting to the General Manager (to the owner when there is none, or to the named person), its goal under the
company's, its plan page and its agents, then its first draft held in the approver's Inbox (nothing is sent). A plan
page or draft with no agent to write it is skipped. A person with an email joins the roster; one without gets the owner
a task "Invite <name>", and their items fall to the owner. Rules become company rules; limits become rules or the
company's daily AI budget (a limit naming an owner holds only that owner's agents, one whose owner has none is
skipped, and a daily AI limit naming an owner is skipped: there is no per-owner AI pool in v1). An item that fails is
logged and skipped, and a build that fails as a whole is rolled back and left unbuilt (`brief.applied` stays false).
Tico then confirms what was built instead of building it again, or says the build didn't finish.

The default model is in **Settings > Agents > Defaults**.

Every team gets the assistant, Agent Ops, the Librarian, the General Manager, the Rules Owner, the Tools Owner and the Loop Agent, and none of them can be archived.
**Setup makes the built-ins, not the chart:** they are the bots on day one, and they work at once. Every other teammate
is added on the [team chart](org-chart.md), a person or a bot made from scratch with its name, role, instructions and
manager ([Adding a bot later](#adding-a-bot-later)). To get the most from a first team, read the
[setup guide](onboarding-guide.md).

Nobody else sees setup: anyone but the owner lands on Tasks. Setup is owed while `GET /api/v2/config` says
`onboarding_needed`: until the owner finishes. A company an older release's setup file made keeps `live_owed` on its
setup record until the owner's finish clears it; that finish only says they are live and lays nothing out. While setup
is owed, nothing asks Tico (Search's Ask Tico opens setup instead). The pages stay usable beside it. Once it is done,
**Set up** on the Company page asks Tico to set up the rest in its chat. GitHub is connected from Library › Apps › GitHub.

Tico retired the old company file, team builder and starter charts. An install upgraded from a release that had them keeps every bot, seat and group it made, and a bot
whose template the catalog no longer ships keeps working from the card it was built from.

The implementation is `backend/onboarding.py` (the record, creating the built-ins), `web/src/features/start/` (the
first run in Tico's sheet), `clients/catalog.py` (turning a
template into a repository), `runner_support/catalog_job.py` (the bots the computer sets up itself, run by the runner
as `python -m runner_support catalog`) and `templates/catalog/` (the templates). The quick start in the
[README](../README.md) is the same flow with the commands in it.

## The steps

The app no longer shows these steps (the first run is Tico's, above); the record keeps them, and an agent sets them over
the API, the CLI or MCP (`tico setup show`, `tico api PUT setup`, `tico setup complete`). Every save sends the whole draft
with `PUT /api/v2/setup`. `GET /api/v2/setup`
returns the record.

| Step | What it asks | What it stores |
|---|---|---|
| What are you building? | **Website** (optional) and **What you're building**: the team's one line, or a new idea in a few sentences. An address that is not a public website keeps you on the step with the reason. On a fresh install with no team name yet it also asks the company name, and it asks your name only when Tico does not know it | `names.website` and `answers.building` (the website is stored as an `https://` address; anything that is not a public web address is refused with 422; finishing setup files the Librarian's market task from it), and `names.company_name`, `names.owner_name` when asked |
| Connect your AI plan | Start a Claude or ChatGPT sign-in inline, or choose **Use an API key**. **Continue** appears after a provider is ready | The plan or key is saved in **Settings > Providers** |

**Removed from setup, still accepted.** Earlier setups also asked for the first bets (Your bets), names, About the
team, a team (a starter chart, the team builder or a company file), an external agent and a review, and showed a screen
after Create. Setup no longer shows them: an external agent connects with a token from **Settings > Account > API
tokens** ([Connect an external agent](connect-an-agent.md)), and admins, bot owners, GitHub and credentials are where
they always were (Settings > People, each bot's page, Library › Apps). Every field those steps saved (`answers.what_we_do`, `customers`, `software_product`,
`team_size`, `selected`, `names.*`) is still accepted by `PUT /api/v2/setup` and read as before. The team steps'
answers (`departments`, `briefings`, `teams_off`, `first_job`) are accepted and read by nothing.

### The answers

| Field | Shape |
|---|---|
| `building` | What the team is building: the owner's one line, or a new idea in a few sentences, up to 4000 characters. With `names.website` it is what the Librarian's market task names |
| `what_we_do` | Free text, up to 2000 characters |
| `customers` | `businesses`, `consumers`, `both`, or empty |
| `software_product` | `yes`, `no`, or empty: whether software is the product |
| `team_size` | Free text, from an older setup's list. Shown to a human; nothing reads it |
| `work_arrives`, `repetitive_work`, `pains`, `pains_text`, `tools` | Earlier questions no setup asks any more. An older record keeps them and a custom client may still send them; Tico accepts them and reads none |

### What tools do you use?

The first run's tools card (`web/src/features/start/ToolsPick.tsx`, `backend/setup_tools.py`) saves names, never keys.
**Done** sends `PUT /api/v2/setup/tools` with `named` ([{id, name, row}], at most 12, each name at most 40 characters;
an Other name's id is made from it) and the setup record keeps them as `tools.named`, with `tools.answered` `done`;
**Skip** sends `skip` and keeps nothing (`answered` `skipped`). The answer lives on the record, so a reload shows the
step answered. Tico's own Tasks pick and None keep nothing. A name the key detector reads as a key is refused with 422
`looks_like_key`, "Names only, no keys", whatever its length, and nothing is saved. Once setup is complete the step
changes nothing.

Finishing setup makes, once each (a second finish or a reload makes nothing twice):

- **A Connect task** for each named tool not connected yet: "Connect HubSpot", owned and asked by the owner, so it is
  theirs and not in Needs you. Its first line links to the tool's Tools entry. It is done by itself when an API tool of
  that tool passes its check (for one product of a vendor with several, that product: a Google Drive tool never
  connects Google Calendar), or, for Slack, when Slack's app connects. A tool already connected at the finish gets none.
  A company a setup file made, whose owner has not finished their first run, answers the step and gets these too.
- **A Tools row** under **Named in setup**, between In use and Unassigned, for the owner only, one a pick and never
  grouped under its vendor: Not connected, with
  Connect (Add tool on that service). It leaves once the tool reads Working or Works (limited), or, for Slack, once
  Slack's app is connected. Jira and Microsoft Teams are not in Tico's service list: Connect opens Add tool, where a
  person connects one by its MCP address or a key.
- **One rule** when the Tasks pick is Linear, Jira or Asana: "We track work in Linear. Tico tasks stay the record;
  agents work in Linear through its connector. Nothing syncs between them." Nothing syncs: there is no sync job.

### Sort my email

To have Tico sort your email and draft replies without adding a separate bot:

1. **Connect Google** in **Library > Apps > Email** (or the first run's Gmail step) so your personal mailbox row is created automatically.
2. **Tell your Assistant "Sort my email"** (or pick **Founder**, **Sales**, or **Support** under **Automations → New inbox**). Tico fills an inbox automation with zero-LLM deterministic receipt filters, an optional VIP push alert rule, and scheduled sweeps (`08:00`, `11:30`, `14:30`, `17:00` weekdays; `10:00` weekends in your time zone) that triage, draft replies in Gmail, and post a digest to your Assistant chat.
3. **Review and confirm** the routine on its Confirm card (nothing turns on until you tap Confirm; replies stay Gmail drafts by default).
4. **Shared team inboxes** (such as `support@` or `hello@`) use the **Team inbox** template owned by the responsible team bot (for example the Support Owner or Inbound Sales Owner).

### What Create does

The finish (`POST /api/v2/setup/complete`, from the first run's last step or `tico_setup_complete`) writes to the server only, in one request (a chart of 25 bots takes a fraction of a
second). It reaches no computer.

- The built-ins (the `required` cards: Agent Ops, the assistant, the Librarian, the General Manager, the Rules Owner, the Tools Owner and the Loop Agent), so they exist before anything is addressed to them, each `planned`
  with the card's summary as its description, `bot-<slug>` as its repository, the card's runtime, model and reasoning effort, the human
  it reports to, and the owner as its owner. A model a deployment does not offer falls back to the product default. They are
  Active on day one.
- **Every other pick is a bot** (`selected` on the record, sent by an agent over the API): one whose template the catalog
  still ships is made from it, once; a pick whose template is gone makes nothing. The app's first run sends nothing
  picked, so a new company starts with the built-ins alone. The General pipeline needs no setup: every server start
  makes it when it is missing.
- **No AI provider and no computer are needed.** The team is created first. With no provider chosen a bot names no runtime or model and
  follows the team default, so it runs once a provider is added in Settings > Providers. With no computer enrolled the bots stay
  `planned`; when the owner's computer enrolls, the bots are placed on it and activated.
- Built-in bots and helpers go in the General group, made when the company has none, each reporting to the General
  Manager; the Assistant reports to its person and is in no group. Any other bot is left in the group it has, or in
  none until someone adds it to one ([the team chart](org-chart.md#groups)).
- The template and the reviewed instructions are stored in the bot's server-side config, with the **template version** (the release whose
  templates it came from: `template_version`).
- A **starter** template (a card with a `first_routine` and an `onboarding` thread) is created whole and parked:
  - `onboarding_state: needs_setup`, exposed on `/api/v2/bots`, `/api/v2/bots/{bot}` and `/api/v2/org`;
  - its routines are seeded off (the template declares `enabled: false`) and go on when its setup starts (**Set up**, a first message from someone who manages it, or go-live), so nobody approves them separately; one a person turned off or changed stays as it is. A seat bot an older release planned has its routines go on when it goes live, and the go-live answer and `GET /api/v2/bots/{bot}` say which are on (`routines`);
  - **no task is filed for Agent Ops**: the computer materializes its repository from its template as soon as the bot is placed on it
    (`materialize: true` in its config, which only the finish writes), and the bot is activated as soon as it is placed;
  - the scheduler skips it, and only a human's message is claimed for it (a task message, a Slack route, a bot's request or a routine
    waits), so nothing runs until it is set up;
  - it does not count toward a member's bot limit while parked.
- A **seat bot** an older release's setup planned (one that goes live with no person step) gets its own "Set yourself up" task once, at go-live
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
- Finishing twice is safe: it reopens no task, creates no second bot, and keeps the first completion time.
- Finishing a company an older release's setup file made only marks it live; finishing it again returns the same record.

### A bot's stages

Every bot goes **Recruiting -> Onboarding -> Active** (`backend/lifecycle.py`).

- **Recruiting** is a seat: a role on the org chart with its job description and reporting line, and no bot, repository or
  computer slot (`tico seat create|list|update|close`, `/api/v2/seats`, and `seats` on `GET /api/v2/org`). It holds no work:
  a task for it is refused with the name of the manager it reports to, it is never woken and it has no routines. The owner
  places a seat anywhere; anyone else under themselves or someone below them.
- A seat is filled when a cloud agent is added to it (below), and otherwise waits on the chart until someone closes it.
- **A cloud agent** Tico does not connect yet is a request, not a bot: `POST /api/v2/cloud-agents/{id}/request` (or
  `POST /api/v2/seats/{id}/request-agent` for a seat that has none) makes a seat with `agent` and `request_state`, and
  files the request with Tico's team through support as a feedback ticket carrying only its message, with no install ID.
  The seat and its first task are made first and the seat is `filing` until Tico's ticket is kept, then `requested`. A
  repeated key, or an identical request sent at the same time, shares that one seat and ticket. A first task whose title
  matches an open task is refused (`409`, `duplicate`) before Tico hears of it. The first task waits on the seat as a task
  its person owns; `GET /api/v2/seats/{id}/request` shows it to anyone who may read it. While a request is filing, being
  canceled, or open, the seat cannot be closed, filled, or renamed, moved or given another team (`409`).
  **Cancel request** (`POST /api/v2/seats/{id}/cancel-request`) marks the seat `canceling`, tells Tico on the same
  ticket, closes the seat and lets go of the first task: it is declined if the person may update it, else it stays with
  its owner. If Tico cannot be reached, or the last step fails, the seat goes back to `requested` and can be tried again.
  A request a stopped process left `filing` or `canceling` is recovered by the next request or cancel on its seat once it
  is older than two minutes, and every such request is recovered when the store starts. A request for a seat in a team
  needs the right to add to that team (`403`), as an add does.
- **Claude Code and Codex** are added, not requested: `POST /api/v2/cloud-agents/{claude|codex}/add` with `{seat_id}`
  fills the seat with a bot on that harness, owned by the person and made from scratch: the seat's title is its name and
  its job description the bot's description, with no template. It lands in the seat's place on the chart, joins the
  seat's team and runs under its own bot identity, with no personal token issued. An add with `{team, reports_to}` and
  no seat first opens a *Software engineer* seat there and names the bot for the agent. A seat under a seat that is
  still open is filled the same way, the agent reporting to the person or bot above until that seat is filled
  (`backend/cloud_agents.py`).
- **Onboarding** replaces *Set up*. A starter is created Onboarding: the team chart shows a small amber gear (hover it for
  *Onboarding*) and its page an **Onboarding** pill. **Start onboarding** sends it "Let's set you up." as the person, in their
  own DM with it (the **Chat** tab); any first message from a person does the same. Every bot interviews top-down
  (runner-rs `SETUP_TURN`): the company (who it serves and who it loses to), then its goals, then its own job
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

## After setup

Setup is done once, by the owner. Everything after it is per human, so a teammate who
joins later gets the same help without the owner doing anything.

There is no tour, checklist or setup card. The first time a person opens a page, Tico introduces it in its chat: one
plain message and up to three spotlights on the page's own parts (`web/src/tico/intros.ts`). It plays once per person
per page, and again from Tico's **Show me how this works** chip.

### Bots

A bot is added by asking the Assistant (it hands the request to Agent Ops, `playbooks/build-me-a-bot.md`) or from
**Team → + → Add teammate** ([Adding a bot later](#adding-a-bot-later)). An external agent you already run connects
with a token ([Connect an external agent](connect-an-agent.md)).

### Setup in Flow

What setup leaves empty is filled in by asking, one question at a time. `GET /api/v2/setup/gaps`
(`backend/setup_gaps.py`) answers, area by area, whether it still waits on a person (the owner or an admin) and the bot
that asks for it:

| Area | Waits while | Asked by |
|---|---|---|
| Goals | no goal | the Goals page's owner (General Manager) |
| Org | no bot besides the built-ins | Agent Ops |
| Tools | no tool | the Tools page's owner (Tools Owner) |
| Budget | no company spending limit | Agent Ops |

The bot that fills an area follows `skills/setup-in-flow/SKILL.md` when asked: one short question for the most important gap, in a comment that @mentions
the person, it fills the area in from the reply, then asks the next, and it stops when the area is filled or the person
says not now. A write that may open or close a gap rings the `setup` topic of `GET /api/v2/events`, so an area leaves
the list as soon as it is filled, by whoever fills it.

### What is stored, and who may do what

The getting-started checklist's **subscription** item counts a plan saved in **Providers** or signed in on a
computer. On Tico Cloud, a saved API key also completes it.

A human's choices are one row in `preferences` (key `onboarding.progress`, the same per-human store as
`/api/v2/preferences/{key}`).
`POST /api/v2/setup/getting-started/state` writes only the caller's own row, and the read shows only
the caller's own choices. Runners and bots get `403`.

| Endpoint | Who |
|---|---|
| `GET /api/v2/setup/getting-started` | Any human |
| `POST /api/v2/setup/getting-started/state` | Any human, for themselves |

The code is `backend/getting_started.py`. Tests: `backend/tests/test_getting_started.py`.

## What finishing creates

See [What Create does](#what-create-does). Nothing there reaches a computer or a repository: it writes definitions and tasks, and the
computer does the rest.

## What the computer does

The runner materializes the bootstrap bots and the starters the finish created during readiness, once per bot, when the
repository is missing and this computer is the one the bot is assigned to. That is a few seconds after Create, so a bot's page
shows *setting up* until its repository exists (about 70 ms a bot; 25 bots take under two seconds). Everything else stays missing
until Agent Ops has built it.

1. Read the cards from this checkout's `templates/catalog/`.
2. Take the template from the bot's server-side config, and use it only if its card says
   `bootstrap: true` or the bot's config says `materialize: true` (only the finish writes that). A registration made before templates existed carries no template, so a bot
   named `assistant` falls back to the assistant template and one named `agent-ops` to the agent-ops template.
3. Read the names from `GET /api/v2/config` and the answers from `GET /api/v2/setup` with
   this computer's own credential. Both are read fresh, because setup can finish after the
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

## The built-in bots

Every team gets the assistant, Agent Ops, the Librarian, the General Manager, the Rules Owner, the Tools Owner and
the Loop Agent, and none is a choice: their cards are `required: true`, so the finish
builds them whatever else is picked, and they become active once a computer is enrolled ([Activating](#activating)).
The assistant is every human's private [Assistant](assistant.md) (at `/`, under the Inbox in the left rail); it also works in the
background: it routes Slack messages to the bot that owns them, takes meetings and tasks nobody was named for, reviews
Agent Ops' refused writes, and runs its own routines.

None can be archived or deleted by anyone, the owner included, through Settings, the API, `tico` or Agent Ops itself:
the archive route answers `409 system_bot`. Pausing, renaming and editing their instructions stay allowed. Settings >
Agents lists them as **Built-in**, with no Archive or Delete control. Like every bot they start open to everyone; their
**Access** can be narrowed in Settings > Agents ([permissions](permissions.md)), and the owner keeps full access to them
whatever it says.

The third, the [Librarian](librarian.md#built-in), answers questions from the team's docs. A team from before it existed gets it on
update, without a click, once a model is chosen and a computer is enrolled; until then it stays off.

The Finance Owner is built the same way once Finance is set up (every install sets it up), as a bootstrap card that is
not required: it can be archived, and an archived one stays archived. The Design, Updates and Automations Owners are
hired from the catalog like any starter: their routines start off and go on when the bot goes live.

A team that set the assistant aside before it was built in (v0.2.1 to v0.2.9 let setup skip it) keeps it archived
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

**Team → + → Add teammate** (or a group's **+**) offers three ways in:

- **New agent**: a bot made from scratch with its name, role and computer, in the team the dialog was opened from
  (`POST /api/v2/bots`). Its manager and instructions are set on its page afterwards, like any bot's.
- **Invite a person** by email, onto the team.
- **Cloud agents**: Claude Code or Codex added as a bot, or a request for an agent Tico does not connect yet
  ([A bot's stages](#a-bots-stages)).

Other ways in:

- **From an Agent Ops task**, inside a run: `tico bot create --record-only --name "<Display>" --description "<role>"`
  registers a bot from scratch; `--template <template>` instead builds a catalog template in the workspace, checked
  with `tico bot check <slug>`. Building needs `HUB_WORKSPACE`, which the runner puts in every run's environment.
- **An agent you already run elsewhere**: a [Hermes](hermes-agents.md) or [OpenClaw](openclaw-agents.md) profile
  becomes a bot with a pairing code, no template; see [Connect an external agent](connect-an-agent.md#an-agent-that-is-a-bot-not-you).
- **A seat** (`tico seat create`, `POST /api/v2/seats`) puts an open role on the chart with its job description and
  reporting line, for a cloud agent to fill.

## Adding a template

`templates/catalog/` holds the built-in bots' templates: the seven built-ins (`assistant`, `agent-ops`,
`librarian`, `general-manager`, `rules-owner`, `tools-owner`, `loop-agent`, the stateless agent behind [Improve](improve.md)), the Finance Owner
(`finance-owner`, built once Finance is set up), and the hireable helpers (`design-owner`, `updates-owner`, `automations-owner`). It also keeps two retired templates (`support-owner`,
`release-notes-writer`, `retired: true` on the card) that are offered nowhere: their software still runs for Tico's
own support and release train, and a bot already built from one keeps its card. A bot whose template an older release
shipped and this one does not keeps working: its stored template reads as no card, never as an error.

`templates/catalog/<template>/` is one template. The folder name is what `--template` takes.

- `card.yaml` describes the template. It is never copied into a bot's repository. Fields: `template`, `slug` (the
  default bot slug), `name`, `required`, `bootstrap`, `retired`, `summary`, `owns`, `never`, `runtime`, `model`,
  `reasoning_effort`, `icon`, `kind` (`helper` on a card that serves one human and sits outside the team chart),
  `prerequisites` and, for a starter, `onboarding`, `first_routine`, `approval_required` and `example_output`. The
  retired team builder's fields (`pack`, `lead`, `group`, `tags`, `suggest`, `team_templates`, `pains`,
  `recommend_when`) are accepted on an older card and read by nothing. A card with a `first_routine` and an
  `onboarding` list is a **starter**: Create parks it (`needs_setup`), so its `onboarding` playbook must end with
  `tico bot setup-done`.
- Everything else in the folder is the repository the bot starts from: `AGENTS.md`,
  `bot.yaml`, `playbooks/`, `knowledge/`, `memory/`, `.env.example`, `.gitignore`.
- `{{company_name}}`, `{{app_name}}`, `{{assistant_name}}` and `{{bot_name}}` are filled in every
  text file before the first commit, and in the card's own words wherever a human reads it.
- `required: true` means setup always includes it. `bootstrap: true` means the computer
  materializes it itself and no Agent Ops task is filed for it. Both are true for every built-in and helper.
- The release ships `templates/catalog` as `.yaml` and `.md` files only, which is all the server
  reads. The full folder is materialized from the checkout on the computer, so a template only works
  for real once that computer has pulled it. `TICO_CATALOG_DIR` points either side at another template folder.

## Troubleshooting

### Other setup problems

**The first run does not appear.** It is shown when `GET /api/v2/config` says `onboarding_needed`,
which is true only for the owner and only while setup has no completion time. Someone who is
not the owner is sent to Tasks, and a bot administrator can read the record but not write it.
Everyone else gets `403` on `GET /api/v2/setup`. A finished record is read with `GET /api/v2/setup` or `tico setup
show`; an old `#/welcome` link opens the Assistant.

**Bots stay "Missing bot repository or AGENTS.md".** For the assistant or Agent Ops it means no computer
is enrolled, or the bot sits on a computer that is not running, because a computer only materializes
its own assignments. Check **Settings → Agents** for the computer column and **Settings → Computers**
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

**No built-ins at all.** A missing or unreadable template folder leaves the finish with nothing to
build. On a hosted server that means the release did not carry
`templates/catalog`, or `TICO_CATALOG_DIR` points somewhere empty.

**A starter does not answer, or a routine never runs.** While it is `needs_setup` it answers only a human's message: a task
message, a Slack route, a bot's request and its routines wait. Press **Set up**, or say anything to it in its DM, and answer its
questions. When its setup is done it calls `tico bot setup-done`. If it cannot (a member's bot at their limit answers
`bot_limit`), archive a bot you no longer need or ask an admin to raise the limit in Settings > People. An owner or a bot's manager can
also call `POST /api/v2/bots/{bot}/onboarded` to release a bot whose thread went wrong.

Add company plans or keys in **Settings > Providers** and give them to computers with the CLI. For a computer's
own sign-in, open the agent's **Computer** tab. For a model API key or token
named `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `CLAUDE_CODE_OAUTH_TOKEN` or `CURSOR_API_KEY`, a blank **Bot variable name** is
inferred automatically; otherwise set the model's variable explicitly. Bot access still needs its own grant.
