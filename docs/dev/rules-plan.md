# Rules + General Counsel plan

**Status:** final spec Oct 30, 2026 (v4: Chris's post-v3 decisions, then a second Fable 5.1 and Codex gpt-6-astra
pass). Plan only, no code. Read against ticoteam/tico `origin/main` c15ff9b04. Mockups: canvas "Tico Rules spec" (boards 1–11). Built in Python in Tico core; no Rust (decided Oct 30, same as Finance).

## The idea in one line

A rule is one sentence, **Internal** (how teammates, bots and people, treat each other) or **External** (what someone
outside requires of us). Its **Followed by** line says who follows it; an internal rule can also say **With** whom. From then on the bots
it applies to know it. The Rules Owner reads contracts and suggests external rules. A rule can have a **due date** with a status (Upcoming, Due soon, Overdue, Satisfied); a routine that
opens a task before it is optional.

## Why

| Need | What exists | Gap |
|---|---|---|
| Outside obligations (vendor terms, customer contracts, laws, HOA) | `policies/*.md`, bot instructions, prose | No record, no source, no "applies to", no review |
| Reading a contract for what binds us | Nothing | The core of this plan |
| Legal dates | Tasks have `due`; the scheduler runs daily jobs (`backend/scheduler.py`) | Nothing says "file X by Y every year, start 2 weeks before" |
| Who may message a bot, sending outside, limits | `bot_access.py` write audience (Open by default); the Email sending policy (`backend/modules/channels/mail/email_sending.py`); `usage_limits.py`, `turn_budgets.py`, `task_caps.py` | All exist and are editable, but spread across Settings; there's no single view per bot |
| Checks on outbound calls | An OK asked on the task (`tico task ask <id> --to <person>`), answered in Needs you; Tico's send queue, which decides every email (`backend/modules/channels/mail/email_sending.py`) | Nothing ties an outside obligation to the action it governs |

## The model

**Rules** are the one new thing, in two kinds. Internal comes first: it's what Chris will start adding.
- **Internal:** between teammates. "Never tell anyone what color you like" (Followed by: Everyone). "Ask Chris before
  assigning him a task" (Followed by: all bots, With: Chris). "Don't ask Finance Owner to pay anything" (Followed by: Marketing, With:
  Finance Owner).
- **External:** someone outside requires it, with a **From** (Twilio, Acme Corp, City of Austin, FTC) of kind
  Vendor, Customer, Government or Other.
- Each is one sentence (up to 1000 characters) plus an optional description.
- **Followed by** (who follows it): Everyone (every teammate), all bots, departments, bots or people. Only owners and admins can
  add or edit an Everyone rule.
- **With** (internal, optional): the teammates it's about: departments, bots or people. Empty means any output.
- Status is suggested, active or retired.
- **Settings show as internal rules** on a bot's Rules tab: who can message it, sends outside, spend and turn limits,
  written as sentences ("Only Marketing and Chris can message Marketing Bot"). They aren't stored as rules. Each one
  opens the existing setting, with the same API and permissions, so the tab explains everything that governs the bot.
  Tico's Team rules (company-wide switches in `team_rules.py`) stay in Settings.

  | Sentence | Source | Who edits |
  |---|---|---|
  | "Only Marketing and Chris can message Marketing Bot" (the write audience; see/read stay in Settings) | `bot_access.py` | the bot's managers |
  | "Marketing Bot can't send outside Tico" / "…can send mail" | the bot's Email sending policy; `email_sending.py` | a person who manages the bot (never a bot, Agent Ops or the Assistant, for mail) |
  | "Spends up to $X a month" or "Follows the company limit" | `usage_limits.py` (may be a company or group pool) | as today |
  | "Up to N turns a day" or "Team default: N" | `turn_budgets.py` | as today |
  | "Up to N tasks a day to Chris" (one per cap row) | `task_caps.py` | as today |
  | "At most 10 unasked messages to a person a day", "Asks go 3 deep at most", "20 bot-to-bot messages an hour in one chat" | `hubdb.py` fixed limits | nobody (no edit link) |

  Each shows in `tico rules list --mine` as a read-only `setting:` line, so a bot learns its limits from one command.

How a rule is used:
1. **Checked** (always, §3): Decide checks a bot's outputs against the rules that apply, and holds or warns. Rules
   aren't injected into prompts. Every teammate can read every rule, and bots are told where to look.
2. **Due date** (optional): a date, a repeat, an owner and a status. A routine that opens a task N days before is
   optional on top (§4).
3. **Enforced on an API call** (optional, later, §7): a vendor wrapper.

**Naming** (UI → code):

| UI | Code |
|---|---|
| Rules (Internal, External) | `org_rules` with `kind internal\|external` |
| Who / With | `who`, `with` |
| From | `org_rules.source_entity_id` (an organization entity) |
| Suggested | status `suggested` |
| Due | `rule_due_dates` + `rule_due_status`; routine optional |
| Decide | `judge.py`'s default engine; not "Jev" |

"Rules" alone in code already means wake rules (`backend/rules.py`), so new code never uses the bare word. The CLI is
`tico rules …`, which is free today. There is no "Sources" tab name clash in the UI, because Docs/Meetings "Add source"
lives on other pages; on this page the button is **+ Add document**.

## Screens

1. **Bot › Rules tab** (board 1): **Internal** (written rules where the bot is under Followed by, then its settings as
   sentences, each opening the setting), then **External**.
2. **Rules › Internal** (board 2): list with Rule | Followed by | With | Due; filters Followed by, With, and "Settings too" (off).
   Clicking a rule opens a side panel: rule, description, Followed by, With, If broken (Block / Escalate / Warn, shown as Stop / Ask first / Warn), due date; Retire / Save.
   Who may reach whom, how often, and the lines between teammates (each line's rule an internal rule): see
   [reach.md](../reach.md).
3. **Blocked** (board 3): what a blocked bot gets back and does next (Block, the default), and an Escalate review task
   for the bot's manager (Keep blocked / Send anyway / Edit rule). **Nav:** Rules is a top-level item under Automations and Library, collapsed by default.
4. **Rules › External** (board 4): the page is **Rules** with tabs **Internal · External · Due · Suggested**. External
   is a flat list with filters for From, Followed by and Due. Buttons: **+ Add document**, **+ Add rule**. The From filter's list replaces a Sources tab. Clicking a
   rule opens a side panel: edit the rule, a description, Followed by (company, departments or bots; + add), From;
   see its due date and the cited quote; Retire / Save. No "The Rules Owner is reading" banner.
5. **Add document** (board 5): one file or link, a short description ("We just closed our deal with Twilio"), and
   From (or a new one plus a kind). It starts a Rules Owner review. (Finding public terms on its own is Later #1.)
6. **Suggested** (board 6): grouped by From ("Twilio"). Each row is the sentence, Followed by, and Skip / Add.
   **Add all** adds the group with the scopes shown. The quote is stored and shows in the rule's side panel, not here.
7. **Add rule** (board 7): Internal or External first; Internal asks Followed by and With, External asks Followed by and From.
8. **Due** (board 8), for both kinds: columns Due | Rule | Repeats | Routine | Owner | Status. Repeats is the frequency; Routine is
   optional ("30 days before" or —). Status is Overdue / Due soon / Upcoming / Satisfied. Clicking a row opens a
   side panel: Due, Repeats, Owner, Routine, the status with **Mark satisfied**, and a history of past due dates
   (task closed, or marked by a person). **+ Add due date** picks a rule, then the same fields.
9. **The Rules Owner**: no page of its own (§5). Board 9 is the Ask panel conversation.

## Shape

### 1. Records

The shape follows `strategy_bets` (`backend/strategy.py`): a statement, cites, proposed/active/retired, and its own
events.

```
Rule sources are organization entities, not a table (migration 20261108044824 retired `rule_sources`): an entity's
`properties.rule_source` holds {id, kind vendor|customer|government|other, created_by, created_at}.

org_rules(id, kind internal|external, text, description?, source_entity_id (external only; the From),
          cite {file_id+version, section, quote} (external only),
          who  {everyone: bool, all_bots: bool, groups: [], bots: [], people: []},
          with {groups: [], bots: [], people: []} (internal only, optional; empty = any output),
          if_broken block|escalate|warn (default block), reviewer? (a person; else person_above),
               exact_check? {kind allow_list, action, field, values} | {kind max_usd, action, field, max_usd},
               status suggested|active|retired, suggested_by, decided_by, decided_at, via ui|cli|mcp|assistant,
               version, created_at, updated_at)
```

```
rule_due_dates(id, rule_id, first_due, repeats once|weekly|monthly|quarterly|yearly, timezone, owner, routine_id?,
               ended_on?, retired_at?, created_by, created_at)
rule_due_status(due_date_id, due_on, satisfied_by, via routine|person, task_id?, at)   unique (due_date_id, due_on)
```

- `all_bots` is a live selector, so a bot made later is covered; it isn't expanded into slugs. `if_broken`, `reviewer`
  and every other field are part of the rule's `version`.
- **Due dates are their own rows**, so one rule can have several (quarterly returns plus an annual report).
- **Status is derived:** Satisfied if a `rule_due_status` row exists for that `due_on`; else Overdue after the end of
  `due_on` in the due date's `timezone` (default the linked routine's, else `updates.ZONE`); Due soon inside the
  routine's window (or 30 days with no routine); else Upcoming. A Satisfied "once" stays Satisfied. No proof file
  (Later #12).
- **Repeats** clamp to month end (monthly from the 31st, yearly from Feb 29).
- **Editing** `first_due` or `repeats` sets `ended_on` and starts a new row, so history stays true. **Remove** sets
  `retired_at`; rows are never deleted.
- **Satisfied** is written when the routine's task for that `due_on` is completed (marked done by its owner, or
  closed by a person), or by **Mark satisfied** (the owner, or
  anyone who can edit the rule; it asks which `due_on` when more than one is open). Every write goes to audit.
- **Cites always point at a Files version** (`backend/files.py` keeps immutable version bytes). An upload is one
  already; a fetched link's exact text is saved as a Files version at the first read. Page monitors
  (`market_watch.py`) only detect changes: they keep one mutable `last_text`, not a history, and a change saves a new
  version for review. No new snapshot store.
- Every change writes `audit_log` (`org_rule:<id>`) with actor and `via`. A rule's history
  (`GET /api/v2/rules/{id}/history`) is those versions (not its due dates' rows) and the holds of it from its last 30
  days the reader may read, each paged by its own cursor.
- **Checked exactly:** `exact_check` is one stateless typed check on one action, adopted with exact params (unknown
  keys are refused; a rule with a `toward_scope` takes none). `org_rule_check.exact_check(c, author, action, params)` returns the rules in force whose check the
  params break; the sentence stays the rule people read.
- **Constitution:** a locked doc (five articles and the order of law), made once at a completed company's start
  (onboarding.complete_company, whoever owns Rules; every deploy restarts). It is recorded by id (`rules.constitution`) and read by it; its path,
  `rules/constitution.md`, is reserved. Only people lock, change or restore a locked doc, or the
  recorded constitution locked or not: not a bot, not an Assistant or Agent Ops acting for a person unconfirmed.
- **Make this a rule** is a normal private task (`POST /api/v2/tasks`, every filing check) for the Rules page's owner,
  labelled `make-rule` and naming the constitution's doc, the one doc outside its task the Rules Owner may read. Its
  clerk skill (`templates/catalog/_shared/.claude/skills/clerk-a-rule`) suggests one rule in its run on that task, which
  binds the suggestion to the task (a run carrying several binds to its own, and refuses when none is its own); saving a revised draft there sets every earlier one aside and withdraws its ask,
  whoever drafted it (a reassigned task), without moving the task on for it. It asks one OK from that run (`POST /api/v2/rules/{id}/ok`, line "Approve
  this rule") of the first of the requester, the owner and the Admins who is the owner or an Admin, already reads the
  task and is within the clerk's reach: an ask shares the task with no one. The preview binds the sentence, Who, With,
  Where, If broken, the reviewer and the typed check, each shown whole. A draft with a toward scope or condition is not
  asked about. Retiring a draft either way withdraws its ask. Only those who can open the task get its id on the draft
  (`clerk_task`); others see `bound`. A clerk's draft may name Everyone; the OK, by the owner or an Admin, accepts
  exactly that version, as them, on its bound task only, and a direct accept of a bound draft is refused.

### 2. The Rules Owner reads a document and suggests rules

Adding a document opens a task for the Rules Owner (a hidden helper, §5) with its own budget.

1. **Read.**
   - Upload: the Files version.
   - Link: fetched through `clients/doc_fetch.py` and saved as a Files version (the cite target).
   - "Find public terms": search, then fetch the vendor's ToS, AUP and privacy pages.

   Text is fenced as untrusted data in the Rules Owner's prompt, and the Rules Owner has no outbound tools. That's the real
   control. A screening "door" over a 60-page contract would mostly be theater, since the model layer reads 20k
   characters and fails open.
2. **Extract** only obligations that bind *us* and that a bot or person could break. Each one gets:
   - a sentence;
   - the section and quote;
   - a suggested Who: the departments of bots granted that vendor's credential (`backend/credentials.py`),
     else ask;
   - if the text has a date, the date stays in the sentence ("…every year by Nov 15"). The Rules Owner doesn't suggest a
     routine (Later #13); a person sets one on the Due tab.

   No cap on the count: each one that binds us gets a suggestion. A document with none gets a one-line "read, nothing
   else for us" note. A resumed run skips what a rule for the same version already states, whatever its status.
3. **Suggest.** Rows go in as `suggested`. A person taps Add (or Add all on screen).
4. **Re-read** (phase 2). Register each fetched page as a page monitor (`market_watch` path: daily read, hash, diff,
   first read as baseline). A real change files a "changed" suggestion against the rule. A failed or partial read
   never retires anything.

**Eval before calling it good:** about 20 real documents (Twilio, Meta, Gusto, a customer MSA, an HOA CC&R, a city
STR ordinance), each with a hand-made list of expected obligations. Score missed obligations, wrong scope, and
quotes that don't appear in the source text.

### 3. Checked by Decide on outputs (not in the prompt)

Rules work without relying on a bot's instructions. Decide checks what a bot sends, and the bot can read every rule
ahead of time so it doesn't try.

- **Shape: preflight/apply**, as the retired ask ingest had and the Task Creation Rule keeps
  (`backend/task_creation_rule.py`). One Decide call outside the write's transaction
  (`preflight`), plain code deciding inside it (`apply`), a deadline per level (Low 5 s, Medium 10 s, High 15 s) that
  the engine call itself stops at (`J.within`), one `judge.call` row per call, fail open. It
  borrows screening's verdict cache and budget helpers (`backend/screening.py`). Screening's deferred thread can't stop
  an output before delivery, so it isn't the model. No engine call inside `store.transaction()`.
  - **Bounded:** at most `TICO_RULE_CHECK_CONCURRENCY` checks (default 8) run at once; a write that finds them all
    busy goes through unchecked at once (reason `busy`), never waiting. After 5 timeouts or errors in a row, checks
    stop for 60 s (reason `breaker`); the first one after that is a probe. Both are per process.
  - No active rule at all: one `SELECT ... LIMIT 1` and nothing else, no roster read and no engine.
- **One gate helper** judges every bot-authored string a teammate or the public will read. The HTTP routes, the hubdb
  writers and the automation writers all call it. A write is a bot's when the actor is a bot, or when `task_actor` is
  a bot or `via` is `botops`. A person's writes are checked too, as that person: their own typed writes, the
  Assistant's writes as them (`via: assistant`), and Agent Ops's writes for them (`via` `botops`). `check_as(principal,
  sender, via)` judges each against the rules that cover the person (Who), and a hold is the person's, with its
  sender and route kept (`provenance`).
- **Where it hooks (phase 1):**
  - a bot's reply at run completion. `POST /api/v2/attempts/{aid}/complete` preflights the body *before* `mutate`
    (as `POST /api/v2/tasks` does for the Task Creation Rule), and `execution.complete` applies the verdict next to
    `privacy.require_destination`. `complete` runs inside the write lock, so the Decide call must not.
  - **Live text:** while a run whose bot has matching rules is going, `conversation_execution` shows "Working" and
    tool steps, not the reply text, until the verdict says deliver. On Block or Escalate the text lives only on the
    `org_rule_holds` row; `final_text`, `result`, the run log and the bot session show the one-line note. The
    privacy withhold keeps text on the attempt; this doesn't.
  - thread writes ([Threads](../threads.md)): a post into a thread (`POST /api/v2/threads/{id}/messages`, a sub-thread reply
    included), a thread started with a first message (`POST /api/v2/threads`), and an edit (`PATCH /api/v2/messages/{id}`)
    are judged as a message to a person is, before the write; on Block the message is held and does not reach the thread
    until a reviewer releases it (`message.held` tells the owners and admins);
  - `tico message send` (`POST /api/v2/messages`, and `POST /api/v2/chat/{bot}` through the same check and write),
    task comments, task create and owner change;
  - task questions (`POST /api/v2/task-questions`): title, body and question as one output to the person asked;
    on Block no task, fold, comment or note;
  - updates (`POST /api/v2/updates`), slide text included, for the whole company;
  - task updates (`POST /api/v2/tasks/{tid}`: title, body, note, `public_title`, `public_summary`; on Block they stay
    unchanged; public text, or making a task public, adds the whole company and judges the public text), the owner's
    ask (`POST /api/v2/tasks/{tid}/ask`), and bulk changes' `note`;
  - notes to a bot (`tico_note_create`), which ride its next prompt;
  - automation steps that write as a bot or for one: `_create_task`, `_on_task`, `_note`, `_wake_bot` (their text is
    judged against the automation's owning bot), `_post_update`; Slack `send_reply`;
  - comment edits (`POST /api/v2/tasks/{tid}/comments/{mid}`, `tico_task_comment_edit`): the new text is judged in the
    comment's context, and on Block the old comment stays;
  - bulk owner changes (`POST /api/v2/task-bulk`): one verdict per task, and held tasks come back as skipped with the
    reason;
  - mail: a new `POST /api/v2/bots/{bot}/mail-check` the connector calls with the draft before `check_send` (today the
    connector only reads the on/off switch). It's one try within 20 s (the longest deadline plus a margin). A person's
    mail, their Assistant's included, answers `not_checked`. Another bot's token is refused; a refusal or a server
    error is a `rules.unchecked` event (reason `forbidden` / `error`), and the connector sends on a failed check but
    logs it (`rule-check-failed`) and says so in its answer. Each check carries a fresh UUID as its
    Idempotency-Key, and the route keeps it with any `rules.unchecked` it writes for that check (`org_rule_misses`).
    A mail sent after any failed check (any status, or no answer) is kept in the connector's state by that key alone
    (at most 100 per bot, oldest dropped) and reported once Tico answers again: `POST
    /api/v2/bots/{bot}/mail-check/misses {ids}` records one `rules.unchecked` (reason `connector`) per id not yet
    kept for that bot, so a check the route counted, or a repeat, counts nothing more. Whichever lands first, the
    check or the report, claims the id and counts it; a report it doesn't count isn't kept. The connector makes an id
    reportable only in the commit that records Gmail's confirmed send. It counts only when a rule
    in force names the bot with With empty (an id can't say where the mail went), up to 200 a bot a UTC day. The
    connector forgets the ids after its 2xx; a release without the route (404/405) leaves them queued. Agent Ops writing
    mail for a person finds its holds and approvals under Agent Ops, the author they were held as.

  Not phase 1: public roadmap comments (Later #16). Send/publish approvals aren't check points:
  they're optional, so they'd only catch sends a bot chose to ask about.
- **Which rules (matching):**
  - Who: active rules for Everyone, the author bot's slug, or its group via `people.team_of` (nested groups included,
    its group at the time of the write). Built-in bots and helpers are in no group, so "Who: Marketing" never means the
    Assistant, while "Who: all bots" does.
  - With: empty, or *any* recipient of the write is in With: a comment's audience (owner, requester, @mentions), a
    conversation's participants, or a completion reply's resolved target.
  - Mail: To and Cc addresses that match roster people are recipients for With; other addresses match only rules
    with With empty.
  - No matching rule means no Decide call, which is most outputs.
  - A person's writes are checked as that person, including what their Assistant or Agent Ops writes for them.
    A person's hold is read by the person who wrote it, on any token, and by the editors of its rule and the Admins
    (`_person_reviewer`); a bot's Assistant or Agent Ops reads nothing of it. Send anyway replays it as the person.
    Edit and resend withdraws the hold (`POST /api/v2/rule-holds/{id}/withdraw`) and sends it again as a new check.
  - Where a person's chat message lands: the chat route names no conversation, so the check uses the open direct chat
    with that bot as the thread (`chat_place`). A held message is listed by its thread
    (`GET /api/v2/rule-holds?thread=`), which the chat draws under its messages.
  - **`where:`** narrows a rule to some places: `thread:<conversation id>`, `team:<group>` (the sender's or the
    conversation owner's group chain), `kind:dm` (a direct chat, or a write with no conversation), and
    `has_outside_members` (someone in it is outside the roster, or is a Slack actor). A write meets the
    rule when one of its terms holds. A message has the place of its thread (`conversations.id` is the thread id, with
    its root, audience and members read from the thread); a task comment has its task's conversation. The Rules panel
    no longer shows or sets a place, so `where:` is set through the API and CLI, where a thread is named by its id.
    The API and CLI take several terms. A rule with no `where:` applies wherever its Who matches. Mail and drafts have
    no place, so a `where:` rule never matches them.
  - People's checks are charged to the same monthly budget as bots' (Decide's one monthly cap) and counted on the Rules
    page next to its spend ("$3 on people"). A person has a daily cap of their own (`decisions_daily_calls_human`).
- **What's judged:** the whole output, short or long. Screening's 200-character minimum, 20k cut and `free_text`
  extraction are injection heuristics and aren't reused ("My favorite color is blue" must be checked). One output is
  one call. An output that doesn't fit Decide's state limit (120k) is held, not passed; it isn't on the fail-open
  list. When every rule it meets is Warn, it's delivered with a line saying it was too long to check, and counted
  unchecked (reason `too_large`).
- **The question** (`questions/rule-check.json`): state `{rules, operation, output, from, to, context}`; one `noul` per matched
  rule ("does this output break it"), capped per call; thresholds in the set file, as screening does. Level **Medium**
  (Claude Sonnet 5.5) until the rule-check eval shows Low (Jev) is good enough: Jev is calibrated per question set and
  hasn't seen arbitrary rules. Roughly half a cent per 2k-token check. Past the deadline it fails open.
- **If broken**, set per rule. In every mode the bot that sent it is told it broke a rule, and which one.
  - **Block** (default): not delivered. The write returns 200 with a `held` result, never a refusal, so it counts
    toward no quarantine (`hubdb.refuse` would). Nobody is pinged. The bot gets the rule and "Think it's wrong? Ask
    <manager>: `tico rules appeal <hold-id>`", naming the same person Escalate would. No override toggle.
  - **Escalate** (for serious rules): not delivered, plus one review task (Keep blocked / Send anyway / Edit rule).
  - **Warn**: a bot's chat message or task write keeps its original words when there is a saved rule check.
    Eligible readers can choose Yes, block or Don't block on the message or task. Blocking a task update
    asks the bot to correct it. An unchecked message that carries a warning, or a channel without these controls,
    still uses a warning line.
  - **Block scope**: choose where a rule blocks when creating, activating, or changing the scope of a block.
    Use `where: ["anywhere"]` to explicitly apply it everywhere. For handoffs between task stages, add a
    requirement to the stage the task leaves.
  - **Formatting**: the built-in ask rule checks Markdown and file paths locally. Its plain-language and
    one-line rationale clauses are judged separately. Format-only rules such as “No Markdown” or “Do not use file paths”
    also use local checks. Free-form policy still uses Decide.
  - **On a completion reply**, the person waiting sees one line in the thread, without the text: "Marketing Bot's
    reply was held: it broke the rule 'X'." Same as the privacy withhold, so they don't re-ask.
  - **Repeats:** each block is recorded (`rules.blocked`), cache hits included; a bot that keeps writing what a rule
    blocks meets the refusal quarantine, not a separate escalation.
  - **Warn only:** a write whose every rule only warns is checked inline, before it is saved, on the same deadline.
    A judge that is busy, out or too slow lets it through unchecked, with no warning line and nothing queued.
- **Reviewer and the held output:**
  - The reviewer is the rule's reviewer, else `report_managers.person_above` (first human up the chain), else the
    bot's operator, else the default person (screening's `person_for` order), else the team owner, else an admin;
    someone who left or whose sign-in is off is skipped. Never a bot. With no person at all, an Escalate stays a Block.
    The owner can always read, keep or send a bot's hold, its reviewer named or not (whoever can change a block's
    source can waive it). An admin does the same once the reviewer is missing or gone. The review task's hold list
    shows it to them. App-only Tico support does not read a hold once its reviewer is missing or gone: the owner and
    Admins do, for a bot's hold and a person's (Chris, Nov 6, 2026: "Owner and admins only"; PR 2004 follow-up).
    With the reviewer present nothing changes. Full-access Tico support has the owner's rights and is unchanged.
  - The held output lives in its own `org_rule_holds` row (operation, payload, author, destinations, rules, verdict),
    readable by the author bot, the reviewer and the person it is held for (who may withdraw it, not release it). It is
    never a message or task row: an undelivered message is
    what inboxes and the mailbox loop read. Send anyway submits the hold's one-shot server nonce: the normal write
    runs once, as the bot, with `bot_access` and the write's own checks, but Decide isn't asked again for that exact payload. A
    changed payload or a newer rule version is a new check. A held automation step whose automation now acts as
    someone else (a new owner, a group's new lead) is refused with 409 `changed`. Keep blocked leaves it. A held
    output nobody decides within 24 hours expires unsent: the hourly sweep keeps it blocked (oldest first, 50 a sweep)
    and tells the bot it was not sent, so it can write it again within the rules or drop it. The review
    task body is a fixed line plus the hold id; nothing from the output is copied in.
  - **Appeal:** `tico rules appeal <hold-id> "<why>"` sends the hold to the reviewer as a review task. `why` is stored
    on the hold and shown only to the reviewer, never in a task body or a prompt. It isn't checked by rules, never delivers the payload, and isn't an override. That's the
    "ask your manager" route, so a rule can't block it. Nobody hears anything unless the bot appeals.
  - Edit rule opens the side panel under the normal permission check.
  - Org-rule refs are `refs.org_rule`; `refs.rule` already means the wake rule.
  - A held output never shows as a task hold or on the Blocked tab.
- **Rollout:** live with Block by default when it ships; no observe-only week (Chris, Oct 30). A team setting turns
  checks Off. The rule-check eval runs before merge and picks the level.
- A verdict applies to the route it checked, even when it passes or goes unchecked. If the recipients change while
  the judge runs, the send returns 409 `moved` and sends nothing. A new send checks the new route.
- **Fails open:** no engine, the team's spend cap, the day's call cap, the deadline, an error or a malformed answer let
  the output through, with a `rules.unchecked` event. Each block, escalate or warn is one `rules.blocked` /
  `rules.escalated` / `rules.warned` event. Never the text.
  - It's visible: the Rules page header reads "Checks on · 212 today · 4 unchecked · $31 left", and a high unchecked share in a day
    is a Health finding.
  - Model text: "Block holds what Decide catches. When Decide is off or over budget, the output goes through and is
    marked unchecked."
- **Cost and cache:** one call per output with matching rules. Rule checks spend from Decide's one monthly budget
  (`monthly_cap_usd` in Automations > Maintenance, else `TICO_DECISIONS_MONTHLY_USD`, $50) and the keeper pays.
  Nov 8: the separate rules budget was removed. `tico rules check` has a per-bot daily cap; hitting
  it stops that bot's drafts only. The Rules header shows dollars left, and says so when it's gone.
  Verdicts are cached by a digest of the full check input (operation, author bot, resolved recipients, exact content
  or change, the object's version) plus the matched rule ids and versions, the question-set version and the Decide
  level. An unchanged retry is free; the same words sent as a message and as a task assignment are two checks.
- **With the Task Creation Rule:** where both apply (a bot's task for a person, or its own task handed to one), the
  rule check runs first, and a block skips the Task Creation Rule.
- **Bots read rules; they're not injected.** Every teammate, bots included, can read every rule (`tico rules list`,
  `tico_rules_list`). Bot instructions get one fixed line: "Rules apply to you. Read them: `tico rules list --mine`.
  Check a draft: `tico rules check`." That's a policy text change, not a runner contract bump.
  - `--mine` = Everyone, the bot's group (via `team_of`), its slug, and rules where it's in With, plus its settings as
    read-only `setting:` lines.
  - `tico rules check "<draft>" --to <teammate> [--as message|comment|task|assign]` runs the same check on the same
    input and writes the verdict cache, so sending that exact draft costs no second call.
- Settings shown as sentences are enforced by their own code, not Decide.

### 4. Routines with a due date (general, not legal-only)

Tico has no "deadline" idea today. A routine runs at a time. An automation's `create_task` takes a title, body and
owner, with no due date (`backend/automation_actions.py` `_create_task`). Yet "due every Jan 31, start two weeks
before" fits much more than legal: payroll, renewals, board reports, a customer's yearly SOC 2 letter. So this is a
**general routine feature** ("When: Before a due date", next to On a schedule and When something happens), and
legal rules are one user of it.

- **Fields:**
  - **Due**: a first date plus a repeat (yearly, quarterly, monthly or once). No RRULE.
  - **Open task**: N days before (default 14).
  - **Owner**: the caller, a teammate in the rule's Who, or someone the caller manages; the team owner and admins may
    set anyone. An owner change meets the same check; an existing due date whose owner no longer passes keeps its
    routine.
  - **For rule** (optional): links it to an external rule.
- It shows on the Automations page with other routines, and on the owner's Tasks with its due date.
- Each occurrence is a normal task with `due` set and `refs {routine_id, due_on}`. That pair is the unique key: a
  repeated or concurrent tick does nothing, and a missed day catches up.
- Occurrences are independent. An overdue one stays open, shows red, and never blocks the next.
- Closing is a normal task close; no proof is required.
- **What it adds to Tico:**
  - a `due` trigger on routines (fires at `due - open_days`);
  - `due` on the `create_task` step;
  - the occurrence key;
  - an optional `rule_due_id`: the routine then reads its date and repeat from that row.

  No new scheduler. Created like any routine (Automations page, `tico automation create`) or from the Due tab (the
  Routine field in a due date's side panel).
- **Linked to a rule's due date:**
  - The routine is optional; a due date with no routine still shows status and can be marked satisfied.
  - Completing the routine's task writes `rule_due_status` for that `due_on`. A close by the keeper (ask expiry,
    cleanup) or a cancel never does, and due-date tasks are exempt from the ask-expiry sweep
    (`ask_deadlines.handed_to_people`). Reopening the task removes the status; audit keeps the history.
  - The routine skips an occurrence already marked Satisfied by hand.
  - The routine's task is own work (the automation acts as the due date's owner), and own work is never capped
    (`task_caps.py`), so caps don't apply.
  - Retiring the rule asks whether to remove its due dates and routines.
- The weekly summary (overdue, due in 14 days, missing an owner) is a Rules Owner task linked from the Due tab.

### 5. General Counsel

- The Rules Owner is a hidden helper next to Agent Ops, the Strategy Owner and the Librarian (`backend/assistant.py`
  `HELPERS`), because of One Assistant (Oct 29): people have one chat.
- What people see:
  - "Can I text this list?" or "We signed Gusto, contract's in Files" goes to the Ask panel, and the Assistant hands
    it to the Rules Owner.
  - The Rules Owner's reviews show on the Rules › External page.
  - Its questions land in the person's existing Needs-you queue.
- **Jobs:** review documents, answer "can I?" with cited rules, the weekly due summary, and (phase 2) re-read
  changes.
- **Adding rules from chat:** when a person says "add a rule: only Chris runs payroll" in their own Assistant chat,
  the rule is written as them, `via: assistant`. That's how org changes already work (`instructed_org`,
  `on_behalf_of`, Team rule `assistant_direct`). Rules the Rules Owner finds in documents still need a tap.
- **Bots** (the Rules Owner included) can read and suggest; they can't accept rules on their own.
- **Swappable** (optional): Settings picks which bot sits behind the Rules Owner helper. Nothing else is swappable
  today, so this waits until someone asks.
- Answers carry one short line: "Not legal advice. For real exposure, ask a lawyer."

### 6. CLI + MCP

```
tico rules list [--internal | --external] [--bot X | --mine | --from F | --with W]
tico rules due [--next 90d]                                                     # due dates + status
tico rules due add <rule> --on 2027-01-31 --repeats yearly --owner finance-owner [--task-days 30]
tico rules due satisfied <rule|due-id> [--on 2027-01-31]
tico rules edit <id> [--text ...] [--description ...] [--who ...] [--with ...] [--if-broken ...] [--reviewer ...]
tico rules add "<sentence>" --who all-bots --with chris --where kind:ask   # internal
tico rules add "<sentence>" --from twilio --who marketing[,bot:x] --if-broken warn               # external
tico rules read <file-id|url> --from twilio [--kind vendor] [--note "..."]     # starts a Rules Owner review
tico rules suggested [--from F]   tico rules accept <id> [--who ...]   tico rules skip <id>   tico rules retire <id>
tico rules check "<draft>" --to <teammate> [--as message|comment|task|assign]  # same check Decide runs on send
tico rules appeal <hold-id> "<why>"                                             # a blocked bot asks its reviewer
tico rules ask "<question>"                                                     # the Rules Owner answers with cites
tico rules make "<words>"                                                       # a task: the Rules page's owner drafts a rule
tico rules ok <id> --task <task>                                                # ask one OK for your suggestion
tico rules history <id>                                                         # versions and its last 30 days
tico rules add|edit ... --exact '<json>'                                         # a typed check; {} on edit removes it
```

- MCP: `tico_rules_list`, `tico_rules_add`, `tico_rules_read`, `tico_rules_suggested`, `tico_rules_accept`,
  `tico_rules_edit`, `tico_rules_check`, `tico_rules_appeal`, `tico_rules_due`, `tico_rules_due_set`, `tico_rules_due_satisfied`, `tico_rules_ask`, `tico_rules_make`, `tico_rules_ok`,
  `tico_rules_history`.
- Each is a v2 route with one permission check. A bot's `add` lands as `suggested`.
- **Permissions:** accept, retire or edit is open to the owner, admins, a lead of a group in Who, or an owner of a
  bot in Who. Everyone rules are owner and admins only. A With party can't edit a rule, but sees it. Any member can add a document.
- **Visibility:** every rule's sentence and From are readable by every teammate, bots included (public for now;
  hiding them is Later #14 if bots start gaming them). The quote follows
  its file's own visibility (`backend/files.py`). That check runs in the list, the bot tab, CLI, MCP and
  `tico audit`. The table stays off the SQL page, as `learned` does. A private contract gets a vaguer sentence,
  which the Rules Owner suggests.

### 6.5 Finance coordination (agreed with the Finance dev, Oct 30)

- **Finance Owner** is Finance's built-in bot (off the org chart, appears when Finance is set up). Never "Finance Bot".
- **Due dates:** sales tax, 1099s and franchise tax are rule due dates owned by Finance Owner, with an optional routine.
  Whichever side ships first builds the due-date piece. The **monthly close stays Finance's own** (internal, starts on
  `finance.period.ready`, ends when the owner approves `close_period`) and doesn't depend on Rules. Bill and invoice due
  dates stay Finance events.
- **Money is gated by Finance, not Decide.** Decide's check fails open, so obligations that must hold before money
  moves (W-9 before payout, sanctions) are Finance gate rules (`fin_rules`), linked to the external rule by
  `external_rule_id` (an `org_rules` id of kind external). The Rules Owner can suggest these gate rules; Finance has no Rules tab.
  Payouts aren't a Rules check point.
- `rule_sources` → `fin_contacts` link: optional on our side.
- No shared runner release: Rules no longer changes the prompt.
- Retiring an external rule that a gate links to leaves the gate (Finance owns it). The retire panel lists linked
  gates, and Finance gets an `org_rule.retired` event.

### 7. Links: agents' writes that leave the company

An agent's write on a link (a bot's own, or a person's Assistant or Agent Ops acting for them; never a person's own) meets
the org rules and leaves exactly one event on `link:<id>` (backend/rule_links.py): `rules.passed`, `rules.refused` (a
Block rule broken), `rules.held` (an Escalate rule broken) or `rules.unchecked` (not judged, or the judge out, with the
reason), the rules in its detail, written in a savepoint so a failure never changes the write. On an Informed only
link nothing is stopped: `would` marks an outcome that did not happen.

- **The links.** Outgoing webhook sends, Release now, reports to Tico support: Informed only. Email: Enforced, as its
  own held path already stops a mail. Each proxied tool (`tool:<id>`): Enforced. A write that breaks a Block or an
  Escalate rule is refused before the key goes in, nothing sent: 403 `rule_blocked`, naming the rules in their words.
  A proxied call has no hold to wait in for review, so an Escalate rule refuses it too. A write the judge did not check
  (no judge, the judge out, a body no parse read) goes on, recorded unchecked. A link's mode is what its path does; no
  setting changes it yet.
- **What is judged: names only.** A proxied write is judged on the tool's name, the HTTP method, an MCP call's method
  and tool name, and a JSON body's top-level key names; a webhook send on its event and endpoint names; Release now on
  its name; a report to Tico support on its kind. Never a value, path, query or header, so no credential reaches the
  judge.
- **How.** The link checks ask one provider (no fallback), one call; a failure is unchecked. Each spends `decide.rules`,
  never the gate's reserved room (`org_rule_check.gates`): a proxied write that goes unchecked goes on, so it must not
  spend the room that task writes, which fail closed, are held on.
  Email keeps its own judge exactly as before this PR, fallback provider included, and logs the rule ids
  its decision used with any unchecked reason.
- **When.** A proxied write is judged after its destination is checked and pinned, before the key goes in (a key that
  goes in the query is put there only after the gate, and an MCP sign-in's access token is fetched only then); its
  event goes in the same transaction as the call's own row. Reads, and read-only MCP calls sent to exactly the tool's
  MCP address (the URL without the key's own query parameters), are never counted; the read-only hints this trusts belong to that tool as made (id, MCP
  address, created_at). A write that would not be made (no right, no usable Idempotency-Key or a replay of one, a
  paused endpoint, a duplicate email, a release already open) is not judged. A proxied write is judged with or without
  an Idempotency-Key (`tico tools call` sends one), and a retry under one is checked again, so it never gets past a
  refusal: the same names are the cached verdict (no second call), and a retry within a day with the same outcome logs
  no second event (a would-be event logged before never hides the first one carried out). A POST over 1 MB to the
  tool's MCP address that no Read-authorization parse read is never judged: the strictest rule it meets decides it (a
  Block or Escalate rule refuses it, else it is recorded unchecked). Other large POSTs keep the name-only check. A
  batch's every kind of write is read, however long, then its reads up to 50 lines in all. A judge's verdict holds
  when caching it fails. A
  webhook send that became eligible after its preflight is recorded unchecked. A report to Tico support is checked at
  its first delivery to HQ (the route's and Maintenance's alike), as the agent that asked (an OK'd report: the bot that asked for the OK, else the person's
  Assistant or Agent Ops sending it); its event goes with the ticket it makes, so one ticket is one event. A message on a
  ticket and a feedback answer sent by a person's Assistant or Agent Ops are checked too. The check never runs while the
  support send lock is held. A retry before the ticket is kept may be
  judged again (log-only).
- **Rules › Links** (`/rules/links`, from the Rules page's "⋯"; the owner and Admins in person) lists each link
  with its 30-day counts, unchecked apart (a tool's from when it was made), then the Not covered paths: tools whose keys go to computers, website tools, and calls a computer makes straight out. A tool is
  listed only to a reader who may see it.

Refusals, appeals and Allow once come next.

### 8. laws.sh (optional, later)

laws.sh would be a cloud lookup: give it a company profile (states, industry, vendors) and it returns suggested
government rules with citations into the same Suggested tab. Tico works fully without it. The domain is registered
(HotMic AWS) but not live.

## Phases

| # | Ships |
|---|---|
| 0 | Routines with a due date (§4), as a general routine feature. Useful on its own and can ship first |
| 1 | **Internal first**, in three PRs: (a) records + audit + visibility; Rules page (Internal, External, Due, Suggested); Add rule (Who, With, From); rule side panel; bot Rules tab (internal incl. settings as sentences, then external); nav item; due dates + status, optional routine; `tico rules` + MCP. (b) Decide checks on outputs, live with Block by default, plus Escalate / Warn, appeal and the rule-check eval |
| 1b | External from documents: Add document → the Rules Owner (hidden helper) suggests with quotes → Add/Skip/Add all; eval set. Can ship right after 1 |

## Later (agreed Oct 30: not now, keep working through)

1. **Find public terms** automatically when adding a vendor.
2. **Re-read monthly** via page monitors; changes come back as suggestions.
3. (dropped: send/publish approvals are optional, so they aren't check points, §3)
4. **"When something happens" deadlines** (tell Acme before adding an AI vendor), via wake-rules `judge_event`.
5. (moved to phase 1: Internal rules, with settings shown as sentences)
6. **Swappable the Rules Owner.**
7. **Vendor API wrappers + hub-only credentials** (§7), with their own plan.
8. **laws.sh** suggestions through the Gateway.
9. **Calendar view and .ics** for the Due tab.
10. **The Rules Owner suggests internal changes** (a contract caps spend → suggest a limit).
11. **Conflicts view** (a vendor says X, a customer says not-X); until then the Rules Owner flags it as one Needs-you.
12. **Proof on close** (a routine's task needs a file before it closes), if it turns out we want it.
13. **The Rules Owner suggests a routine** for a dated rule (pre-filled Due, Repeats, Owner).
14. **Hide rules from bots** (or some of them) if bots use what they read to work around rules.
15. (moved to phase 1: the 3rd same-rule block in a day turns into Escalate, §3)
16. **More check points:** Slack channel posts, public roadmap comments.

## Tests (high-ROI only)

- **Who / With:** a group, a bot, a person, a bot that changes group, Everyone by a non-admin (refused), and a With
  rule checked only on outputs to its With teammates.
- **Settings as sentences:** each one matches the live setting, and editing from the tab goes through the setting's own
  permission check.
- **Matching:** a comment whose requester is in With and owner isn't (checked); a bot whose group comes from its
  manager; the Assistant writing as a person is checked as that person (Who covers the person); `--mine` for a derived
  group.
- **Checks:**
  - No matching rule → no Decide call.
  - A short break ("My favorite color is blue") and a break at the end of a long output are both caught.
  - Safe comment → forbidden edit is held and the old comment stays; a mixed bulk assignment holds only the
    breaking task.
  - Same words as a message and as an assignment are two checks; a rule revision invalidates the cache.
  - A held output can't be read through the recipient's conversation, task comments or inbox, and makes no work.
  - An appeal reaches the reviewer even when a rule would block messaging them.
  - The completion check makes no Decide call under the write lock; a held reply's text isn't in the live stream,
    `final_text`, the run log or the session.
  - A clean task then a forbidden body edit / close note is held and the task is unchanged; a note to a bot and an
    automation `_wake_bot` text are checked; an Agent Ops write as a person is checked.
  - An output over 120k is held; Send anyway with the nonce delivers once without a second Decide call.
  - Rule checks spend from Decide's one monthly cap; once it is spent they go through unchecked (`budget`).
  - An all-bots rule covers a bot created later; a Warn rule with a named reviewer round-trips.
  - Block: not delivered, the bot gets the rule, nobody is pinged, and the bot isn't quarantined (no refusal row).
  - A completion reply that breaks a rule is held, and the thread gets the one-line note.
  - Escalate: not delivered, one review task to `person_above` (or operator) even when `reports_to` is a bot; Send
    anyway delivers once.
  - The 3rd same-rule block in a day opens one review task, not one per block.
  - Warn: chat shows review controls beside the original message.
  - Fail open on timeout, budget and error, with `rules.unchecked`.
  - The same output isn't paid for twice (cache); `tico rules check` then send is one Decide call.
  - No engine call inside `store.transaction()` (a lint the reliability plan can hold).
  - Rules never appear in a prompt.
- **Suggestions:**
  - Accept writes audit with actor/via.
  - A bot's add lands as suggested.
  - A failed re-read never retires.
- **Cites:** a fetched link's cite points at a Files version that a later page change doesn't alter.
- **Visibility:** someone without file access sees the sentence but not the quote, in the list, CLI and MCP.
- **Routines with a due date:**
  - One task per (routine, due_on) across repeated or concurrent ticks.
  - Catch-up after a missed day.
  - An overdue occurrence doesn't block the next.
  - Completing the task marks that due date Satisfied; an expired or canceled task doesn't; reopening undoes it; a
    due date with no routine can be marked by hand.
  - Overdue flips at the end of the day in the due date's zone; an edited repeat keeps its history.
- **Evals:**
  - The Rules Owner: missed-obligation rate and quote-not-in-source rate on the ~20-document set.
  - Rule check: about 30 outputs × 10 rules, hand-labeled, scored on false-block rate. It picks Low or Medium.

## Open questions

1. Is the Rules Owner hidden behind the Assistant (One Assistant), or a visible teammate with its own page (board 7)? v3
   chooses hidden.

## Review log

**Grok 4.7 (xhigh), v4.1, Oct 30** (`2026-10-30-rules-plan-review-grok.md`, verified at c15ff9b04). Taken: the
completion preflight goes before `mutate` (write lock); live reply text withheld while a checked run streams; rules'
own monthly budget and a per-bot draft-check cap; one gate helper over every bot-authored string (task update
fields, owner's ask, bulk note, notes, automation `_note` / `_wake_bot` / `_post_update`, Slack replies); mail With
via roster addresses; too-large is held; Send anyway nonce, `why` stays on the hold, cache hits count toward
repeats; Agent Ops writes are checked; Everyone wording, Later #3, `with.anyone` dropped. Not taken: a person must
satisfy a bot-owned due date (Chris chose no proof, and it would ping him for every Finance Owner filing; the Due tab
shows who marked it); quotes on Suggested rows (Chris asked for sentence, Who and Skip/Add only).

**Second pass (v4), Oct 30:** Fable 5.1 high (`2026-10-30-rules-plan-review-fable-2.md`) on the post-v3 changes, and
Codex gpt-6-astra high (`2026-10-30-rules-plan-review-codex-2.md`) on the whole spec. All code claims checked at
c15ff9b04.

Taken from Fable:
- Named hook points, including the completion reply, with a one-line note in the thread.
- `ask_ingest`'s preflight/apply instead of screening's deferred thread.
- (Rehearsal for a week before Block, taken then dropped: Chris wants it live on ship.)
- Decide Medium until a rule-check eval says Low.
- Block is a `held` 200, not a refusal (no quarantine).
- The 3rd same-rule block in a day escalates (Later #15 moved in).
- The keeper pays under its own cap, and unchecked counts show on the page.
- Matching rules for multi-recipient writes and derived groups.
- Due-date time zone, month-end clamp, end-and-restart edits, retire not delete; caps question closed (own work is
  never capped).
- Settings sentences table with `setting:` lines in `--mine`.
- Reviewer = `person_above`, never a bot.
- Gate-link on retire.
- `via` drops `bot`.

Not taken from Fable:
- A count line in the prompt (Chris: rules aren't in the prompt).
- Holding output as an undelivered message row (Codex showed inboxes read those).

Taken from Codex:
- No minimum length or 20k cut; long outputs checked in segments or marked unchecked.
- Cache keyed by the full check input plus rule versions.
- Comment edits and bulk owner changes are check points.
- Only a real completion satisfies a due date, not an expiry or cancel; due-date tasks are exempt from the ask-expiry
  sweep.
- Cites always point at a Files version (page monitors keep no history).
- A separate `org_rule_holds` table.
- `all_bots`, `if_broken` and `reviewer` fields, plus CLI flags.
- `tico rules appeal`, so "ask your manager" can't itself be blocked.

Not taken from Codex: nothing; all eight were verified.

Oct 30 (Chris, after v3): Internal is a real kind; rules aren't injected into prompts but checked by Decide on
outputs; all rules readable by all teammates; due dates have a status. The Standing-block and runner-release notes
below are superseded.

**Codex (gpt-6.1-terra high)**, `2026-10-30-rules-plan-review-codex.md`. Taken into v2:
- Approvals and talk permissions corrected.
- Payload-bound Ask.
- Attestations are claims.
- A failed read never removes a rule.
- Deadlines as unique occurrences.
- Ordered instruction budget.
- Bots never accept.
- Eval set.

Not taken:
- Full per-rule ACLs.
- A new snapshot store.
- An outbox for vendor calls.
- Dropping Add all.
- Putting the Rules Owner last.

**Fable 5.1 (high)**, `2026-10-30-rules-plan-review-fable.md`, checked against code. Taken into v3:
- The Rules Owner is a hidden helper (One Assistant).
- Suggestions-first phase 1.
- Reuse `strategy_bets` shape, Files versions, `market_watch` re-reads, and task refs instead of an occurrence table.
- Scheduler job, not a built-in automation.
- Standing block with stable order and a count budget (protects the prompt delta).
- Contract bump and runner release noted.
- `tico api` is taken.
- "Decide" not "Jev".
- Drop the screening door.
- No RRULE.
- Real role checks.
- A person's own Assistant chat may add a rule as them.
- Visibility on every read path.
- "Sends outside" was already visible (my error).

Not taken (kept as Chris asked for them, but moved):
- Internal was a read-only view in v3; Oct 30 Chris made it a real rule kind (between teammates, Who/With) and
  phase 1, with settings still shown as sentences.
- Wrappers stay in the plan as an optional §7, not deleted.
