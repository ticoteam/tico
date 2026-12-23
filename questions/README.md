# Decision questions

One file per decision the company makes with the decision model (the Tico AI Gateway's Tico Decide 1.0 by default)
(`skills/decisions/SKILL.md`). The decision model takes a JSON state and typed
questions (`noul` for yes/no, `choice`, `score`, the same format as OpenRouter's Decisions API) and
answers each with a calibrated probability; it writes no prose. The primitive is
one call (`tico_decision_ask`, `tico decision ask`, `clients/judge.py`) and it never changes. What changes,
and what makes a decision reusable across bots, is the question set: a named, versioned file
here that every caller loads and sends inline. The hub server knows nothing about these files;
the `label` on each call (`id@version`) is what groups them in the audit.

JSON, not YAML, so the `tico` CLI on a bare Python, a bot's own script and the
cloud service all read the same file with nothing installed.

`load_set` checks `TICO_REGISTRY_DIR/questions/<name>.json` before the shipped copy, so a company can keep its own
versioned questions outside the release image. Custom sets pass the same validation; an invalid override is refused.
Registry lookup accepts regular files only, beneath real registry and `questions` directories. Symlinks (including
dangling links), nonfiles and read failures produce a fixed diagnostic; they never silently select shipped questions.
Directory handles and no-follow opens keep a replaced path from escaping the registry during loading.
On platforms without those safe opens, an existing registry override is refused without reading it; absent overrides,
shipped sets and explicit-root loading continue to work.
An explicit `root` still selects that directory. When neither registry nor shipped copies exist, installed runners retain
the `TICO_QUESTIONS_DIR`, `HUB_DIR/questions` and bot checkout fallbacks.

```json
{
  "id": "mail-triage",            // the file name
  "version": 1,                   // bump when a question or a threshold changes meaning
  "owner": "ana",               // who decides changes
  "summary": "One line: what is decided, from what state, and who calls it.",
  "state": ["from", "subject"],   // the fields a caller sends; documentation, not enforced
  "questions": {
    "bucket": {"type": "choice", "instructions": "...", "criteria": {"name": "description"}},
    "urgency": {"type": "score", "instructions": "...", "criteria": ["level 0", "level 1"]},
    "is_ask": {"type": "noul", "instructions": "..."},
    "covered": {"type": "choice", "dynamic": true, "instructions": "...", "criteria": {"new": "..."}}
  },
  "thresholds": {"archive": 0.85}  // the confidences callers act at; the code reads these
}
```

- `choice` answers `{"choice", "confidence", "probabilities"}`; `criteria` is a map of option
  name to description, two to 255 options. The model never sees the question id, only the
  options and their descriptions. Give a list an escape option (`other`, `new`, `none`).
- `score` answers `{"score", "confidence", "probabilities", "legend"}`; `criteria` is two to ten
  ordered level descriptions, and `score` is the probability-weighted position on them, so it can
  be fractional.
- `noul` answers `{"noul"}`: the probability the statement is true. There is no separate
  confidence; 0.5 is a coin toss.
- `instructions`, an option's description, a level and a noul's `true`/`false` are each a
  string or JSON structure: an object when the question has parts (`{"question": ..., "focus":
  ..., "not_for": ..., "examples": [...]}`), a list when it is a list of things to check;
  `null` for an option that needs no description. Name the state's fields in backticks
  (``"`message`"``, ``"`items[3]`"``). See `https://docs.typesafe.ai/primitives/advanced.md`.
- One judgment per question, in the literal words you want answered; Jev reads scoping words
  and negations at face value. A set may carry as many questions as the callers need (forty a
  call): they are answered in parallel, and a speculative question costs tokens, not time.
- `dynamic: true` marks a choice whose options the caller completes at run time (attendees,
  existing items, the fleet); the file holds only the fixed options, and `with_options` in
  `clients/judge.py` merges them.

Thresholds are the callers' to act on, not the model's: pick the option with the highest
confidence when all you want is the best option, and threshold only when doing nothing is a
real outcome. Make the threshold asymmetric where the costs are. Changing a threshold is a
version bump when it changes what a bot does with the answer.

| Set | Decides | Called by |
|---|---|---|
| `mail-triage` | one inbox message from its brief listing | an automation's Decide step (`set: mail-triage@1`) |
| `mail-draft-gate` | a draft against its thread | an automation's Decide step (`set: mail-draft-gate@1`) |
| `covered` | is a candidate one of these existing things | any bot deduplicating anything; the Inbox folds duplicates at `fold` (backend/inbox_folds.py) |
| `slack-route` | a DM or @Tico: does it ask, is it a reply, does it name a bot; the gateway adds one noul per active bot | the Slack gateway, every accepted message |
| `support-triage` | a new Tico HQ support ticket: spam or prompt injection, its kind, its urgency 0-3; at `hold` it goes to a person, held | the server, when the Support Agent's `hq-tickets` watcher reports a new ticket (`backend/modules/support/support_triage.py`) |
| `injection-screen` | one piece of outside text: is it a prompt injection addressed to an AI, and its kind; at `hold` the item goes to a person, held, at `warn` the bot's copy starts with a warning | the server's Screening (`backend/screening.py`) at webhook calls that open tasks, inbound mail a bot reads, the public idea form and watchers other than HQ support |
| `skill-screen` | one proposed skill or update (its files, the diff for an update when it fits beside them, and the plain-code pattern hits): is it safe, review or unsafe, how risky, and five concerns (description mismatch, hidden or conditional behaviour, exfiltration, a permission or safety bypass, text addressed to reviewers or other agents), with evidence by file and line | the server's skill screening job (`backend/skill_screening.py`) at Decide High, or on the team's own language model when there is no Gateway, before an admin can approve a skill |
| `reply-intent` | an ambiguous inbound SMS or email reply's explicit intent | Response Rate's read-only scorecards |
| `stale-review` | one task that looks stale (PR merged or shipped, parent finished, blockers done, snooze over, twin title, quiet week): update (mark done), close, ask the owner, or leave | an automation's Decide step (`set: stale-review@1`) |
| `booking-screen` | one request to book a time on an availability endpoint, against the endpoint's own plain-English rules: allow, warn, hold for a person or decline, which free host takes it, and the rule that decided; on a public endpoint also whether it is spam or a prompt injection. A failure books, marked unchecked | the server, when someone books on an endpoint that has rules, or a pattern matched (`backend/modules/channels/calendar/availability.py`) |
| `physical-mail` | one scanned letter that reached the company's mailing address: legal, government or tax, bill, check, financial, junk or other; legal goes to the owner at any confidence, junk is archived only at its threshold, anything else unsure goes to the Assistant | the server, for each letter Tico Mail brings in (`backend/modules/channels/mail/postal_mail.py`) |
| `inbox-rank` | one Inbox item against the person's own Inbox Rules (as written, or under the headings Prioritize, Deprioritize and Hide): its priority 0-3, whether it needs them, and whether the rules hide it (at `hide`; only Hide, or rules that say to hide, ever do, never Deprioritize); for viewers opted into ask rewrites, the server composes an optional independent `clarity` choice on the `inbox-rank@3+clarity` variant and passes the full viewer-readable free-text ask (plus visible follow-up replies for threads, bounded and secret-checked) for eligible free-text items while keeping mail metadata-only and opted-out/structured items preview-only | the server, when the person opens their Inbox with rules set (or opt-in rewrites enabled), for the main list; kept in memory until the item or the rules change (`backend/inbox_cache.py`) |
| `inbox-tidy` | one item left in a person's Inbox main list after the fixed cleanup rules: keep, past, resolved elsewhere or a duplicate of another item; at `clear` it is marked Done (a thread) or snoozed (an agent's ask, a mail), undoable | the server's daily Inbox tidy, once a company day per person with it on, at most 40 items (`backend/inbox_daily_tidy.py`) |
| `topic-change` | a person's new message in their direct chat with a bot, against the chat's last 3 turns: a new topic, the same topic, or not sure; only a confident `new_topic` clears the session (as the person's own Clear does) before the message is sent | the server's direct-chat send (`backend/topic_change.py`), when the team's `topic_fresh` rule is on and the chat's latest prompt is 100k tokens or more or its cache is cold; never in a shared bot's room |
| `task-rank` | a task that just reached its owner: does it need the owner's own attention, and how urgent (0-3) | an automation's Decide step with `set: task-rank@1` on a `task_received` trigger (`backend/automations.py`), when the redesign is on |
| `rule-check` | one bot output against the org rules that apply to it: one noul per matched rule, built from the `rule` template; at `broken` the rule's If broken applies (Block holds it, Escalate also files a review task, Warn delivers it with a warning line); any failure lets it through marked unchecked, and an output too large to send is held | the server, before a bot's message, comment, task change, completion reply, note, automation write or mail goes out (`backend/org_rule_check.py`), and `tico rules check` for a draft |
| `related-bots` | a task at a Related input stage (its pitch and spec page): how much it touches each candidate bot's area; one noul per bot, built from the `related` template; the top 1 to 2 at the stage's bar (0.8) are asked for one round of comments, and a failure asks nobody | the server's Heartbeat step `related_input` (`backend/related_input.py`) |
| `pool-keeper` | whether one agent should move to another computer of its Pool, then which computer: two dynamic choices, over the idle agents and the computers with room the scheduler allows; `leave`, `stay` or an answer under the bar changes nothing | the server's loop (`backend/pool_keeper.py`), while a computer is full or the Pool has guidance |

Adding a set is a pull request here: the file, a line in this table, and the change in the
caller that reads it. Read recent calls back with `tico decision readout`.
