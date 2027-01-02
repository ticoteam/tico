# Outbound actions

The outbound gate queues Jira transitions and comments, Twilio and Close texts, Help replies, Slack posts,
replies and DMs, Gmail sends, and social posts.
See `backend/outbound_actions.py` and the `outbound_actions` table.

The Slack gateway sends Slack actions. The server's email drain sends email actions.

## Queue an action

```python
from backend import outbound_actions

row, created = outbound_actions.enqueue(
    c, settings,
    actor="bot:release-owner", channel="jira", operation="transition", destination="HM-12",
    connection_id=jira_tool_id, occurrence_key="release:v1.2:HM-12:done",
    payload={"to": "Done"},
    metadata={"release": "v1.2"},
)
```

Or over the API, CLI or MCP:

| | |
|---|---|
| `POST /api/v2/outbound-actions` | queue one as a bot (`tico outbound send`, `tico_outbound_send`) or queue Social posts and replies in person |
| `GET /api/v2/outbound-actions` | yours, or all for the owner or an admin (`tico outbound list`) |
| `GET /api/v2/outbound-actions/{id}` | one, with its payload and the `shown_hash` its OK sends back |
| `POST /api/v2/outbound-actions/{id}/approve` | the person asked OKs it, in Tico or with their personal token (`tico task review`, then `tico task approve`) |
| `POST /api/v2/outbound-actions/{id}/cancel` | cancel one that has not gone (waiting, queued or blocked) |
| `POST /api/v2/outbound-actions/{id}/confirm-sent` | a person, as themselves, confirms an unknown one went (`tico outbound confirm-sent`) |
| `GET`/`PUT /api/v2/outbound-actions/policy` | the company's policy (`tico outbound policy`, `policy-set`) |

Only a bot (or Tico itself) queues. The same `occurrence_key` always answers the action it already made. A
`task_id` must be a task the bot reads, a `connection_id` a tool it may see, `send_after` an ISO time (stored in UTC). Every listed field is bounded at enqueue (a destination at most 500
characters), so every action fits on a list page. These routes keep caller-provided `metadata` in the action detail.

An action is seen by whoever queued it, the owner and admins, and the person asked to OK it. Slack status uses
the existing Slack post endpoint. Slack actions can also be listed with `tico outbound list --channel slack` or
opened by id through the outbound API by the bot that queued them or
an admin who can read its Tico message. Follow `next_cursor` until it is empty. A page can have no readable
items and still have a continuation.

## The policy

One resolver (`decide`) runs when the action is queued and again before every attempt, with the audience derived
anew by the channel's adapter.

1. **The floor**, which only tightens: the company's Never for the channel and audience, and a Contacts rule
   (backend/entities/rules.py) on the destination that blocks (Never) or escalates (Ask first).
2. **The default** for the channel and audience: the company's setting, else the channel's own default (Jira: On its
   own), else On its own (`on_their_own`) inside the company and Ask first (`ask_first`) outside it. Relationship-level
   overrides come later.

An audience the adapter cannot tell is external. Ask first waits on one OK (backend/task_asks.py, subject
`outbound:<id>`) bound to the frozen action, asked of the bot's manager when that is a person who is here and the bot
may ask, else the company's default person. With nobody to ask, the action is `blocked` and says so. Who may OK it
is checked again when the OK is given and before it is used: an OK from someone no longer the bot's manager (or the
default person) is asked again of someone who is. An OK sent back or taken back, or whose task closed, stops the
action: a queued one is `blocked` at its next attempt, a waiting one `canceled` by the sweep; neither is asked again.

A bot that is onboarding, paused or archived queues nothing, and its queued actions are `blocked` before they go.

## States

`waiting_approval`, `queued`, `attempting`, `done`, `failed`, `unknown`, `blocked`, `canceled`
(docs/status-and-state.md has each one and its moves).

- **Fenced attempt.** The worker claims a due row through backend/outbox.py (a claim token). Before the provider call,
  one durable write under that token, and only while `provider_attempted_at` is empty, sets it and uses the OK. A
  worker whose claim lapsed, or a replay of the same claim, calls nothing.
- **Stale claims.** A row still claimed after two minutes goes back to `queued` only when it was never attempted; one
  that was is `unknown`, in the same transaction.
- **Answers.** A receipt is `done`. A safe rejection (a rate limit with Retry-After) is requeued in one write that
  clears `provider_attempted_at` and sets `next_attempt_at`; the OK it used carries the retry only while whoever gave
  it may still give it. A certain refusal is `failed`. Anything else is `unknown`.
- **Unknown.** Never sent again on its own, never put back in line: the worker that made the attempt may still reach
  the provider. The adapter's reconcile (outside any transaction) may settle it done or failed from the provider's own
  record; the original attempt's own answer arriving after all (matched by the row and its attempt marker) settles it;
  otherwise it is logged and waits until a person confirms it went. It is never canceled or marked not sent. An
  external one still unknown after a lookup (at once when its channel has no lookup) asks its owner once
  (backend/owner_asks.py, a people-only OK) on a small task of its own (the action id, its link and the exact
  `tico outbound confirm-sent` command), filed for the first who can read the action's task among that task's owner
  (a person), the bot's manager and the company's default person; nobody is asked when none can. The row keeps it
  (kept in the row's metadata under `_tico`, which the server owns); that person may read the action and confirm it went while they still read its task. After its first lookup a row is looked up at most hourly (`_tico.looked`), and the ask is taken
  back (its own task closed) when the row settles: a lookup, a late answer, confirm-sent. A new action (a new
  occurrence key) is safe only once the original attempt provably can no longer act: finding no record of it at the
  provider is not proof, since a paused worker may still reach it. Its OK's task stays open until it ends.

`payload` is wiped when an action is done, failed or canceled; `metadata` and `receipt` stay. Rows are never pruned.

## The worker

One thread per server (`start`, restarted by the scheduler's tick) handles Jira, SMS, Help and Social actions.
A commit that queues or approves one wakes the worker. At most once a minute, it recovers stale claims, cancels
actions whose OK was sent back, and makes a few provider lookups for unknown rows. Sleep when idle stays up for
a row in flight or due within 15 minutes and wakes for a later one. A dev copy empties the table.

## Email

`backend/modules/channels/mail/email_sending.py` applies mailbox policy, pacing, bounce suppression, and the undo window before dispatch.
Its Gmail adapter writes the provider attempt and consumes the exact-content OK in the same transaction.
The queue wipes frozen MIME when a send ends and keeps its recipients, subject, and delivery receipt.
Use the [email routes and commands](mail.md#turning-sending-on) for the mailbox-scoped audit, preview, approval and undo.

On upgrade, queued mail keeps its send ID, deadline, frozen content and approval. In-flight mail becomes unknown
and its approval, automation and invoice records receive an unconfirmed outcome. The operation ledger keeps its
request hashes and send IDs for retries. The legacy `email_sends` table holds the pre-upgrade audit with MIME removed.

## Social

Open **Settings → Social**. Owners and admins connect and disconnect accounts,
set the posting policy, delete or reschedule posts, and edit weekly queue slots. Agents can publish, schedule or queue
new posts with `tico_social_post`. Members can reply to comments, reviews and direct messages in Inbox & Reviews.
Posts & Queue shows delivery and approval states, links to approval tasks, and lets the sender or an admin cancel
an unsent action.
Social uses the install's existing Agent Tools connection.

Owners and admins can also run `tico social connect twitter` and open the returned sign-in link. Members and bots
can read `tico social status`, `accounts`, `posts`, `post-get`, `comments`, `reviews`, `conversations`, `mentions`,
`analytics` and `queue-slots`. To read a comment thread, pass `--post-id` and `--account-id` to `tico social comments`.
To read direct messages, pass `--conversation-id` and `--account-id` to `tico social conversations`.
`tico social reviews --has-reply false` lists the reviews still to answer, and `conversations --status` takes `active`
or `archived`.

```sh
tico social post --to twitter:acct-1 --key launch:announcement --payload '{"content":"We are live!"}'
```

Replies from Settings and posts or replies from the CLI or MCP go through the `social:external` policy, which
defaults to Ask first.
Use `platforms` to target several accounts, or `platform_specific_data` to supply X thread items when `twitter` is one
of them. The payload says when the post goes out, in one of three ways:

- At once: `publish_now: true`, or none of the three.
- At a time: `scheduled_for`, an ISO timestamp such as `2027-01-02T09:00:00-08:00`, with an optional `timezone`.
- In the next open weekly slot: `queued: true`, with an optional `queue_id` for a queue other than the default.

Two of them together, or a field the post does not have, are refused, so a misspelled time never publishes at once.

`tico social upload launch.png` (`tico_social_upload` on the local MCP server) uploads an image or video from the checkout
and answers its `type` and `url`. Put those two in `media_items`; media can accompany text or make up the entire post.

```sh
tico social upload launch.png
tico social post --to twitter:acct-1 --key launch:card \
  --payload '{"content":"We are live!","queued":true,"media_items":[{"type":"image","url":"<url>"}]}'
```

Over the API, `POST /api/v2/social/media/presign` gives members and active, onboarded bots a signed upload URL when
company policy permits external Social posting.

Change a post before it goes out with `tico social post-update` (its text, time, accounts, media or title), take it back
with `tico social post-delete`, and set the weekly slots with `tico social queue-set`. These act at once, with no
approval, so they are for owners and admins in person and for bots whose company sets `social:external` to On their own.
Under Ask first, a bot asks an owner or admin. Under Never, no one edits a post; owners and admins can still delete one.

Use `tico social reply-comment`, `reply-review` or `reply-dm` with the account ID, the item ID, a message and a stable
`--key`. The equivalent MCP tools are `tico_social_reply_comment`, `tico_social_reply_review` and
`tico_social_reply_dm`. Each queues a reply through the outbound gate.

`GET /api/v2/social/comments/{post_id}` and `GET /api/v2/social/conversations/{conversation_id}/messages` require
`account_id`. Inbox reads accept a page size and cursor. `GET /api/v2/social/posts` (`tico social posts`) lists up to 50
posts a page, the latest scheduled time first: `status=scheduled&sort=scheduled-asc` gives what goes out next, `from_date`
and `to_date` bound the time, and `next_cursor`, sent back as `cursor`, reads the next page.
`PUT /api/v2/social/posts/{post_id}` changes the fields it is given. `GET /api/v2/social/queue/slots` shows the recurring schedule, and `PUT` replaces its weekly slots.

The occurrence key identifies the action in Tico. The worker sends the action ID to Agent Tools as the idempotency
key for every attempt. Rate limits and Agent Tools 503 responses requeue the action. A failed post ends as `failed`.
A partial publication ends as `done` with a `partial` receipt and the outcome for each platform. A timeout or an
uncertain provider failure leaves the action `unknown` for a person to check.

## Help tickets

The Support Agent can queue `help-ticket` actions for its own open tasks filed by the matching HQ watcher.
Use the HQ ticket ID as the destination and the Support task as `task_id`. Include `body` and `last_message_id`
(the latest customer message ID from `hq-tickets show`, or zero for the original request). Use `answer` for a docs
answer on a ticket triaged as a question. A body-only `reply` applies to the original request (message ID zero).
The server keys the reply by HQ, ticket and normalized body. `answer`, `reply` and `close-signature` return the same
action for the same draft, including when its delivery is unknown.
HQ's receipt or a person's confirmation via `tico outbound confirm-sent` records the reply on the task and settles an
`answer` if the task is still open, owned by the Support Agent and has no newer customer message.
HQ checks the draft's message ID as it records the reply. A changed message ID blocks the draft. The Support Agent
reads the ticket and queues a revised draft with the current customer message ID.

Help replies default to Ask first. The Support Agent's effective sending mode can tighten the outbound policy.
For a Support-filed Engineering subtask with a linked Tico GitHub issue, its PR merge or Done queues one follow-up
on the Support task through the same gate. If the draft becomes stale, Support writes the next reply. A merge or Done
does not establish that a release is available.
See [Support setup](support.md#set-it-up) for the staff credential.

## Jira

`backend/outbound_jira.py`. Destination: the issue key (`HM-12`), or for two-way sync's `set_title` and `set_status` Jira's
numeric issue id (a sync pair is keyed on it once read); `connection_id`: the Jira connection, which must be a
record integration (an Everyone API tool an administrator marked as holding records, on one Jira site) with a shared
read and write key: the same rule, key lookup and deadline-bounded call as the background reads
(backend/item_sources/jira.py). The bot (or person) queuing it must hold Read and write on the exact key a write goes with (the
oldest read and write key; a grant a person passed on to their bot is stored at no more than their own); Tico itself always may. The connection's Jira site is
frozen into the payload (`site`), so an OK shows and binds it with the key, and an attempt on another site is blocked. Anything else is refused at enqueue and blocked at an attempt, so a grant taken back stops a queued action.
While an action to it may still go or is unknown, the connection's base URL and sites cannot move to another site
(tool_services.referenced). The audience is external,
but a record write is bookkeeping, not a message to people, so `jira` goes On its own until the company sets
`jira:external` to Ask first or Never.

| operation | payload | the write |
|---|---|---|
| `transition` | `{"to": "Done"}` | the transition Jira offers from the issue's status whose target status is `to`; none offered is a certain refusal |
| `comment` | `{"body": "text"}` (at most 30,000 characters) | a comment, blank lines making paragraphs, ending with the action's marker `[tico:<10 hex of sha256(occurrence_key)>]` as its own last paragraph |
| `set_title` | `{"title": "text"}` | two-way sync only (Tico itself, `sync:` keys): the issue's summary, one line of at most 255 characters, never cut short (longer is blocked) |
| `set_status` | `{"status_id": "10001"}` | two-way sync only: the transition Jira offers to exactly that status id (never matched by name); none, or only one whose screen requires a field with no default, blocks the row with the reason and writes nothing, as does Jira's 400 to the transition |

`set_title` and `set_status` are dispatched by backend/issue_sync.py `deliver` (the value already there: done with no
write) and reconciled by its `look_up`, through item_sources/jira.py `SYNC`. Release close-out owns the status of an
issue any task was filed for (a primary link to it on the same site): every sync pair on that issue, through whichever
task's link, syncs its title only, and a status write queued before the claim is canceled at its final permit.

Before the write it asks whether the effect is already there (the issue already in the status; a comment among the
newest 100, read 20 at a time (up to 2 MiB a page) and in halves when a page is too long, whose last paragraph is one text node that is
exactly the marker; a comment or node that cannot be read, or one comment still too long alone, makes the lookup fail): found, the action is done with no write (`"already": true` in the receipt). Reconcile
uses the same lookup to settle an unknown row done; a row it cannot prove stays unknown for the owner. A 429 is a safe
rejection after its Retry-After (else a minute), as is anything that fails before the write, a lookup answer cut off
or not the shape asked for included. Jira's 400, 401, 403 or
404 to the write is a certain refusal; any other answer, or none, is unknown.

### Release close-out

backend/release_closeout.py queues the Jira side of a released task filed for a Jira issue (its one primary link):
once every merged PR of the task is in an actual release tag (the In a release reading of saved releases, no new
GitHub call), the task's forward or done move out of its Release visit queues a `transition` to `Done` (Jira's default
Done status name) and one `comment` naming each tag with its GitHub release link, as Tico itself, with occurrence keys
`closeout:<task>:<repo>@<newest tag>:jira:<operation>` (the newest release holding its merges; none is queued when one
published at the same time or later was announced for the task already, so a reopen or a removed PR adds nothing).
Only Tico itself may queue a `closeout:` key (422 for anyone else). Both carry `closeout:
true`, the issue's saved Ready and the `done` target in their payload: the sender reads the issue right before the
write, and while it is withdrawn, gone (404, at the read or the write) or closed in another Done status it waits an
hour and tries again (not counted as a retry, so the retry cap never ends it). Each is on its own: one refused is logged (`closeout.skipped`) and the other goes. A record integration
with a shared write key is the administrator's explicit opt-in for Tico to keep linked issues in step, and a close-out
also needs a merged PR in a real release tag. A public task with an eligible bot also gets a reply in its oldest
linked Slack thread in the configured workspace. The gateway checks that the task still has one primary Jira issue.
The gateway reads Jira, then fetches Slack audience evidence before taking its send permit. The permit checks the
evidence's age and result, the Jira target, the Slack thread, task privacy and the org-rule audience and versions.
A withdrawn, missing, or differently closed issue defers the same action. Changed org rules or recipients trigger
another check. Send anyway resumes the held action through
the same dispatch checks. A settled Slack send records a `slack.post` event.
Its independent occurrence key is
`closeout:<task>:<repo>@<newest tag>:slack`. The gateway rechecks the task's privacy, thread, bot posting access and
org rules at dispatch.

## Slack

Channel posts, automation replies and the gateway's conversation copies use `outbound_actions` with the Tico message
id as the action id and reserve the `slack:post:` key namespace. Existing action keys still resolve. The Slack routes
apply their normal posting gates.
The gateway checks the live Slack destination before issuing a durable permit. It checks current task privacy, the
DM recipient's identity and read access, the source message revision, and an automation's inbox send switch under
that same permit write. Automatic copies also respect Slack notification and mute settings unless the recipient is
active in the Slack conversation.

A verified internal post goes at once without an approval or undo window, subject to the company's Never policy.
Internal Slack policy accepts On its own or Never. External Slack policy is always Never. A temporary audience lookup
failure or Slack rate limit defers the action. A rate limit on the post itself clears the attempt marker and preserves
Slack's Retry-After. Slack errors that may have posted leave the action unknown. A confirmed post keeps its Slack
timestamp in the receipt and the frozen text in history. Redaction wipes the history text.
[Slack post errors](https://docs.slack.dev/reference/methods/chat.postMessage/#errors)

The gateway's two-way thread bridge and its direct routing and hold notices use their existing delivery paths.
See [Slack gateway recovery](slack-gateway.md#recovery) for the cutover and the status query.

## SMS

Use `operation: "send"`, an E.164 phone number as the destination and the provider's Tools connection as
`connection_id`.

| Channel | Payload | Tools connection |
|---|---|---|
| `sms` | `{"from":"+12025550100","body":"Your appointment is ready."}` | Twilio at `https://api.twilio.com`. Use the Twilio template with an Account SID and Auth Token or API key pair, or a Basic password key with the Account SID as its username. Grouped templates can keep the Account SID as a credential. |
| `close_sms` | `{"from":"+12025550100","body":"Your appointment is ready."}`. Add `lead_id` to link the SMS to a Close lead. | Close CRM at `https://api.close.com` with a Basic user API key. The sender must be an internal Close number. |

Both connections must be Everyone API tools marked as record integrations by an administrator. The bot needs
Read and write on each shared key used. Such a connection is reserved for the queue: through the Tools proxy it only
reads (GET and HEAD); every other request, MCP calls included, is refused, so use another connection for other writes
to Twilio or Close. The Twilio
account is frozen in the approval preview. Both channels are external and default to Ask first. A Contacts block on
`channel:sms` applies to both. The destination is matched by canonical number against Contacts phone fields and phone
identifiers. Rules follow merges of contacts and rule targets. The sender checks policy again in the transaction
that authorizes the exact credential it will use. If policy now requires an OK, the action waits for approval.

Twilio creates a Message. Close creates an SMS activity with status `outbox`. The receipt's `provider_id` records
provider acceptance. A 429 requeues using the first Retry-After value (capped at one day) or a one-minute fallback. A vault outage
before dispatch also requeues. These endpoints
have no documented lookup by a client reference. A lost or unreadable answer goes to the owner with the action
still unknown, with no automatic resend. [Twilio Messages API](https://www.twilio.com/docs/messaging/api/message-resource)
[Close SMS API](https://developer.close.com/api/resources/activities/sms/create)

## Adding a channel

Register an `Adapter(channel, prepare, dispatch, reconcile=None)`:

- `prepare(c, settings, actor, destination, payload)` checks the action, at enqueue and before each attempt, and
  answers `(audience, destination)`; a Problem blocks it.
- `dispatch(store, row)` makes the one provider call and answers a receipt dict or `SafeRejection(retry_after,
  error)`; it raises `Refused` for a certain refusal, anything else for unknown.
- `reconcile(store, row)`, where the provider can be asked, answers `Settled(state, receipt, error)` with state done or
  failed, or None when its record cannot tell.
- `defaults`, optional: the channel's own choice per audience when the company set none.
- `freeze(c, connection_id, destination)`, optional: fields frozen into the payload at enqueue (what an OK shows).
- `approval_prompt`, `action_label(destination)` and `provider_name`, optional: text for approval and owner asks.

Import the module at the end of `backend/outbound_actions.py`, so it registers whenever the gate is loaded.
