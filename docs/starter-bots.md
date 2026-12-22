# Bot templates

A template is the repository a bot starts from, with a card that describes it. `templates/catalog/` ships the
built-in bots' templates (the Assistant, Agent Ops, the Librarian, the General Manager and the helpers) and two retired
ones Tico's own support and release train still run ([Adding a template](onboarding.md#adding-a-template)). Every other
teammate is a person, or a bot made from scratch with its name, role, instructions and manager
([Adding a bot later](onboarding.md#adding-a-bot-later)). The role templates earlier releases shipped (over a hundred, by
group) are gone; a bot built from one keeps working from its own repository, and its stored template reads as no card.

A **starter** is a template whose card has a `first_routine` and an `onboarding` list. The bot it makes is created parked
in "Needs setup" and costs nothing until someone sets it up; it then gets a first useful, reviewable result in its first
session. How to write and tune a bot is in [Creating bots](creating-bots.md).

## What every starter does the same way

1. **First message: setup.** On its first task the bot introduces itself in three lines, asks the
   template's `onboarding` questions in one message (each with its why), records the answers in
   its `knowledge/` files, and does not ask what Tico already answers.
2. **A first result in the same session.** It produces a real draft of its `first_routine` output from
   the team's own data, labelled "First draft, not yet reviewed". A human reacts to something real.
3. **A routine that starts with setup.** It checks the first routine and tells the human what it does. The routine is declared in
   `bot.yaml` with `enabled: false`, so `tico bot create` seeds it off; starting the setup (**Set up**, go-live) switches on every
   routine the template declares, except one a person turned off or changed, so nobody approves them separately, and the bot logs it.
4. **Draft until sending is on.** A bot drafts messages to outsiders until a person who manages it turns mail sending on in Tico
   (Settings → Agents → <bot> → Email sending: On their own or Ask first). Every send goes through Tico's send queue;
   under Ask first a person approves each one. The bot sends within the requested work and granted Tools.
5. **Parked until then.** A starter is created `needs_setup`: it answers a human's message and nothing else
   (no routine, task notice, Slack route or bot request wakes it) until its setup playbook ends with `tico bot setup-done`,
   which it calls once its answers and first result are recorded. A growth channel pack Owner (`live_after_setup` on its
   card) calls it as soon as its answers are recorded, and that call takes it live, so the ideas it files next are not
   refused. **Set up** on its page, or any first message, begins the
   conversation. Parked starters do not count toward a member's bot limit. See [A bot's stages](onboarding.md#a-bots-stages).

<a id="what-stops-a-starter-sending-things-outside-the-company"></a>

## What stops a starter sending things outside the team

A starter's own prompt is not the gate. What the platform does, checked for every template:

| It might | The gate | Where |
|---|---|---|
| Send, reply to or forward email | Every send goes through Tico's send queue on the server, which checks the bot's level on the mailbox and decides the send under its sending policy (On their own, Ask first or Never, set in Tico) with an undo window; under Ask first a person approves it. The starters declare `read` and `draft` only; a test refuses `send` in any starter's `access:` | `backend/modules/channels/mail/email_sending.py`, `backend/modules/channels/mail/mailbox_access.py`, `clients/tests/test_catalog.py` |
| Post to Slack | A post needs the `post` verb in the bot's Slack access, and the channel must be on the Slack channel list (`tico slack channel list`) with posting on, which it is unless an owner or admin turned it off; reading grants no posting right. Externally shared channels are always refused. The starters declare Slack read only, commented out until the owner connects it | [Slack gateway](slack-gateway.md) |
| Comment on or label a GitHub issue, or review a pull request | A template that reads GitHub declares `read` access, so a review is a draft on the task that a human posts. Turning writing on is the owner's edit of `bot.yaml`. The gate is the read-only access declared, the absence of any default write credential to a product repository, and the prompt | the card, `clients/tests/test_catalog.py` |
| Invite someone to a calendar event | Any address may be invited. Set `TICO_BLOCK_EXTERNAL_INVITES=1` to limit bots to humans on the team roster (`403 external_attendee` otherwise); an invitation to anyone else is then a human's act | `backend/connectors.py`, `backend/tests/test_security_review.py` |
| Message a human inside the team | Bot-to-human messages are linted and capped at ten unsolicited a day | `tico message send` |
| Change a record in a CRM, the support tool, the books or a repository | The templates declare no such access. A requested change needs that Tool's declared write access | the card |

No template declares a `send`, `write`, `modify` or `delete` verb in `tools:`, and the template test fails one that does. A template's `.claude/settings.json` holds only `deny` rules: Claude Code runs every turn with `bypassPermissions`, so an allow list would change nothing. Where a managed or repository setting sets `disableBypassPermissionsMode`, the turn runs in `auto` instead, or in `default` where `disableAutoMode` is set too; in `default` a tool that needs approval is denied. Every bot gets the catalog's base file, which denies only what cannot be undone or is a credential: force pushes (a `--force-with-lease` push is allowed), `gh repo delete`, making a repository public, `gh release delete`, `gh run delete`, `gh cache delete`, `gh issue delete`, `gh secret`, `gh variable`, and `gh workflow enable` and `disable`. Merging, tagging, releasing and `gh api` are ordinary work and are not denied: where Tico's merge queue merges, a bot's instructions say to leave merging to the queue; where a company merges and releases another way (its own skill or playbook, git-flow, no queue), the bot merges, tags and releases as that says, never with red checks.

When a person later gives such a bot write access but leaves the template's denies in place, Health shows **Harness
permissions**: the bot, the repositories it may write to and the `gh` or `git` commands its `.claude/settings.json` still
denies (the runner reports the denies; the server compares them with the bot's access, leaving out its own repository).
Remove the deny or take back the access. Denying `gh pr merge` or `gh pr review` is not counted: a bot that opens pull
requests and leaves merging and approving to someone else is following policy. Nor is write that comes only from
access to every repository when the bot's `bot.yaml` declares no GitHub write; a repository a person chose for it with write is.

## The card

`card.yaml` is read by whoever is choosing; it is never copied into a bot's repository. Besides `template`, `slug`,
`name`, `summary`, `owns`, `never` and `reasoning_effort`, a card may hold:

| Field | What it holds |
|---|---|
| `name` | The job title, as it would appear on a real team chart, never a feature, document or task |
| `kind` | `helper` for a template that serves one human or sits outside the team, never on the team chart |
| `icon` | A Material Symbols name that fits the role |
| `summary` | One crisp line of what it does. Its first sentence (40 to 185 characters) is the setup line |
| `retired` | `true` on a template offered nowhere that a bot already built from it keeps |
| `prerequisites` | A list of `{tool, why, required}`. `tool` is one of `hub`, `mail`, `chat`, `crm`, `github`, `meetings`, `calendar`, `docs`, `web`. Nothing is held back for a missing tool: the bot asks for what it needs in its own Set up conversation. Keep `required` for what the bot cannot work at all without |
| `onboarding` | Four to seven `{ask, why}` questions the bot asks on its first message |
| `first_routine` | `{title, cadence, output, draft_only: true}`: the reviewable internal result the bot produces first |
| `example_output` | Path, inside the template, to a short sample of excellent output under `knowledge/examples/` |
| `when` | Optional: one sentence saying who wants the template |

The retired team builder's fields (`group`, `pack`, `lead`, `team_templates`, `suggest`, `tags`, `pains`,
`recommend_when`) are accepted on an older card and read by nothing.

## The repository each one starts from

A template folder holds only what is its own. What every bot starts with (`.gitignore`, `.claude/settings.json`,
`memory/`, the `knowledge/` and `playbooks/` READMEs, empty `reports/` and `software/`) is one copy in
`templates/catalog/_base/`; a card's `base_skip` leaves a base path out. Files several templates share (the
`build-the-page` skill, the growth channel stage playbooks, the managers' skills) are one copy in
`templates/catalog/_shared/`, and each card that takes one names its path in `shared_files`. A bot is made from the
base, then its shared files, then the template's own folder, a later file replacing an earlier one at the same path
(`clients/catalog.py` `files`). A skill shared this way lives in `.claude/skills/`, where Claude Code loads it without
AGENTS.md listing it.

## The skill library

Business work a bot does end to end (answer a customer, close the month, review a contract, run a release, write the
spec) is one library skill in `templates/catalog/_shared/.claude/skills/<skill>/`: a `SKILL.md` with the steps, the
gates, what the bot does alone and what needs a person, plus `references/` for the long parts. There are 41, in eleven
functions: customers, engineering, finance, growth, hardware, legal, marketing, operations, people, product and sales. Each
`SKILL.md` names the roles that use it in `metadata.roles`, and a card that takes one lists it in `shared_files`. The
library is also every company's shared skill library (`backend/skill_library.py`), so a skill stays even when no
template takes it. A role's own `skills/` keep the narrow steps a library skill calls (a figure check, a deadline count);
a narrow skill that a library skill fully covers is deleted and its references point at the library skill. Each deleted
file or skill folder goes in `RETIRED` in `clients/catalog.py` with what replaced it: when a bot made before is refreshed,
the old copy goes if the bot never edited it, and the files the bot kept (its own `AGENTS.md`, an edited playbook) are
rewritten to name the replacement. A library skill that names another `.claude/skills/<name>` as a step needs that skill
given to every role it goes to; `clients/tests/test_catalog.py` checks it, and a line that says "where your repository
has it" marks a skill as optional.

Every `SKILL.md` in the catalog carries `metadata.function`, one of `tico`, `legal`, `marketing`, `growth`, `sales`,
`customers`, `finance`, `product`, `engineering`, `people`, `operations`, `hardware`, `data` or `security`:

```yaml
---
name: count-a-notice-deadline
description: "..."
metadata:
  function: legal
---
```

Skills about running Tico itself (Agent Ops, the Assistant, the
Librarian, the Tools, Rules, Automations, Updates and Inbox helpers, and shared helpers such as `build-the-page`) are
`tico`. Keep `metadata` after `name` and `description`: the frontmatter readers (`clients/skills.py`,
`runner-rs/src/goals.rs`) read top-level `key: value` lines and skip the indented ones. A skill folder stays under 100
files and 90,000 characters, and its description under 1,024 characters (`clients/skills.py` `bundle_problem`).

Same layout as every template, plus what makes a starter reviewable:

- `AGENTS.md`, under 150 lines (most are 80 to 100): mandate, what it owns, its setup conversation, `## Sending` (matching the bot's sending policy in Tico), how it starts and ends a run, how it uses `tico`, quality
  standards and how it escalates.
- `playbooks/`: one for the first routine, one for the most common request, and `onboarding.md`.
- `knowledge/examples/`: one sample of excellent output for the fictional team Acme. Never a real
  team or person.
- `bot.yaml`: no sending setting (sending is set in Tico), the first routine declared with `enabled: false`, and
  `tools:` with `read` unless drafting needs more. A tool the team may not have is a commented block
  the owner uncomments when it is connected, because changing access is an owner decision.

## What a good bot looks like

The quality bar, in five checks a reviewer can apply to any bot in ten minutes:

1. **Answer first.** The first line of every output is the result, not the process.
2. **Short and scannable.** One page. One line per item. A human decides in two minutes.
3. **Cited.** Every claim points at the record it came from and the date. A number with no source is
   left out.
4. **Honest about gaps.** What it could not read is named. "Not found" is never used for "could not
   look". A missing fact is a marked gap, never an invented one.
5. **Sending off by default.** The first result is a useful draft. Sending to outsiders starts when
   a person who manages it turns mail sending on in Tico; requested work then uses the bot's granted Tools.

A worked example. A human asks a support bot about a ticket. Weak:

> I looked at the ticket. The customer seems unhappy about their calendar and probably needs help.
> I would suggest replying soon and maybe offering a refund.

It buries the answer, cites nothing, and promises money it may not promise. Good:

> **T-2038: how to reset the calendar link. Answered before; draft ready.**
>
> Draft (nothing sent): "Hi Priya, thanks for asking about resetting the calendar link. Open Settings,
> then Calendar, and choose Reset link. Your old link stops working straight away, so share the new one
> with your studio."
> Source: `knowledge/answers.md`, "Reset calendar link", confirmed 2026-09-12. Not covered: whether their
> plan includes SMS reminders; asked to Cara Mendes.

It names the request, gives the draft, cites the answer and its date, says what is not covered, and
sends nothing.

## Adding your own

Copy the nearest template and keep the card fields above; give it a job title and an icon from Material Symbols, then
run `scripts/build-icon-font.py` so the icon is in the UI's font. `clients/tests/test_catalog.py` checks every template:
the 150 line limit, a first sentence of the summary that fits the setup line, a declared but paused routine, an example
that names the fictional team and no `send`, `write`, `modify` or `delete` verb in `tools:`. The card's
`first_routine.title` must be the title of the routine in `bot.yaml`.
