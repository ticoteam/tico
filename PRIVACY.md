# Privacy

What a Tico install sends outside your own server, and what the receiving side keeps: the anonymous usage count,
Maintenance suggestions, a support ticket when you press Send, and
[reports from bots and Health Monitor](#health-monitor-reports), which on a self-hosted server wait for a person's OK
unless the owner lets them go on their own. Each has its own switch.
[Linking your server to a Tico company](#linking-to-a-tico-company-optional) is optional and sends more, listed below.
Tico Cloud machines also come with support access, on by default, which the owner can turn off
([below](#tico-support-on-cloud-machines)).
The setup page on tico.team, which you use before installing, has its own section ([below](#the-setup-page-on-ticoteam)).
The chat on the tico.dev home page ([below](#the-chat-on-the-ticodev-home-page)) and guided setup on tico.dev/guided
([below](#guided-setup-on-ticodevguided)) have their own sections.
Ask Tico, the chat on tico.team's pages, has its own section too ([below](#ask-tico-the-chat-on-ticoteam)).
Separately, the server calls AI models for a few features, with keys set on the server or through the Tico AI Gateway ([below](#the-servers-own-model-calls)). Requests to the Gateway (Tico HQ unless you set another address) cover bots' model calls, the server's own, Tico Meet calls, the Gateway's tools, Tico Mail and personal alerts; HQ answers some itself and passes the rest to the providers named [below](#tico-models-through-tico-hq). Tico is open source, so you can read the code that
sends them (`backend/census.py`, `backend/releases.py`, `backend/suggestions.py`, `backend/modules/support/support.py`). The service that receives them,
Tico HQ, is run by the Tico team from a separate, private repository; its code is not published. What it is sent and what it keeps is described in [docs/tico-hq.md](docs/tico-hq.md).

## Maintenance suggestions

**Share stats for suggestions**, in Settings > General > Privacy, starts off. Enabling it requires the owner's consent
and a hosted install or Tico Gateway connection. Suggest sends counts at most once every 24 hours through the install's
authenticated Gateway connection: snapshot version, active bots in total and by role, open tasks and automations.
It sends no names or message text. Demo, rehearsal and plain open-source installs never send these requests.

**Report suggestion outcomes** starts on, only while sharing is on. Its JSON contains only the HQ suggestion id and
`delivered`, `acted`, `dismissed`, `expired` or `condition_false`, at most 100 per run. It sends no bot ids, timestamps,
suggestion text or local facts. Turn either switch off to stop its requests. This is separate from usage counting.
See [Suggest](docs/learnings.md#suggest) and `backend/suggestions.py` for the full install-side contract.

## The anonymous usage count

Tico counts how many installs are in use, so the project can tell whether it is helping anyone. It does this the way
Homebrew, Next.js and Astro do: anonymously, in the open, and with a switch you control.

### What is sent

Your Tico looks for a new release about every six hours. With counting on, it asks Tico HQ instead of GitHub, and the
request carries exactly these five fields and nothing else:

```
GET https://updates.tico.team/v1/latest?install_id=6f1c2a9e-3b7d-4c58-9a10-2d4e8b7f5a63&version=0.2.15&active_people=true&active_bots=false&first_result=true
```

| Field | What it is |
|---|---|
| `install_id` | A random UUID made once and stored in your database. It is not derived from your domain, team, computer or anything else. You can replace it at any time. |
| `version` | The Tico release you run, for example `0.2.15`. |
| `active_people` | `true` if at least one human used Tico in the last 7 days, otherwise `false`. |
| `active_bots` | `true` if at least one bot run finished in the last 7 days, otherwise `false`. |
| `first_result` | `true` once a run of one of your own bots has ever finished on this install (the built-in Assistant, Agent Ops, Librarian, General Manager, Finance Owner, Design Owner, Rules Owner, Updates Owner, Automations Owner, Tools Owner and Loop Agent do not count), otherwise `false`. It lets the project measure how long a new install takes to reach its first working bot. |

That is all. No team name, domain, email address, humans, bot names, counts, content, hostnames or file names. Your
IP address is unavoidably seen by any server you connect to (GitHub sees it today), and HQ handles it as described below.

### When

Only while counting is on, only from a real install (never in demo mode, never from a source checkout that reports
`dev`), and only after the owner has been shown the notice. A new install shows it in the installer, and the web app shows it to
the owner in **Settings > General > Privacy**; nothing is sent before the owner has seen it. A server our team hosts for a company (`TICO_HOSTED`) shows no notice and counts by
default, since the company signed up for hosting; its owner can still switch it off.

### What HQ stores

For the usage count, one row per install ID, and nothing else:

| Column | Value |
|---|---|
| `install_id` | the random ID |
| `first_seen_at` | the UTC day the ID first arrived |
| `last_seen_at` | the UTC day it last arrived |
| `last_version` | the version in the last request |
| `last_people` | the last UTC day `active_people` was true |
| `last_bots` | the last UTC day `active_bots` was true |
| `first_result` | the first UTC day `first_result` was true |
| `result_from_start` | whether the ID's first request already carried `first_result`, so its wait for a first result is known |

- **No IP addresses are stored or logged.** HQ uses the address in memory only, as a salted hash forgotten when the
  process restarts, to limit each address to 60 requests an hour. Its access log is switched off, so no address and no
  query string reaches a log. There is no ping history, user agent or other column.
- **Request counts, in memory only.** HQ counts how many requests it answered per route group (support, support
  access, recruit, everything else) and result class (2xx to 5xx): 16 numbers and nothing else, with no install ID,
  address, path or time. They are never logged or written, and they are gone when HQ restarts.
- Every field is checked strictly (a UUID, a version number, the words `true` or `false`); a request with anything
  else is refused and stores nothing. Extra fields are ignored and never stored.
- **Retention:** an install row not heard from in 13 months is deleted, by a job that runs daily. This rule is for these rows only;
  support tickets are kept as described below.
- The database is on one server run by the Tico team, separate from any customer's Tico.

### What we publish

`https://updates.tico.team/v1/stats` is public. It shows the number of installs that have tried Tico (a human and a bot
active at some point), that were active in the last 7 days, and that are still running bots 30 or more days after they
first appeared, plus a count by major version. Counts by version under 5 are left out. Those are the numbers behind
Tico's goal of 100 teams trying it and 100 still using it after 30 days.

### Turn it off

Any one of these is enough. When counting is off, the update check still works: it asks GitHub directly, exactly as
before, with no ID and no flags.

1. **In the app:** Settings > General > Privacy, switch off "Help count active installs" (the owner).
2. **Environment:** `TICO_TELEMETRY=off` in your `.env`.
3. **The standard:** `DO_NOT_TRACK=1` in your environment ([consoledonottrack.com](https://consoledonottrack.com/)).
4. **The command line:** `docker compose exec server python -m backend.manage usage-count /data/hub.sqlite off`.

Other controls: **Reset ID** in Settings > General > Privacy (or `... usage-count /data/hub.sqlite reset-id`) makes a new
random ID, so the old one no longer connects to your install; do it when you clone a server.
In the app, **Reset ID** asks you to confirm first. **Cancel** keeps the current ID. `TICO_UPDATE_CHECK=off`
stops the update check altogether, and with it the count. `TICO_HQ_URL` points the check at your own HQ.

At each start of a release image, the server also asks GitHub which commit that release's tag names
(`GET api.github.com/repos/ticoteam/tico/commits/v<version>`, nothing else in the request) to check its image was built from it
([flight recorder](docs/observability.md#the-flight-recorder)). `TICO_UPDATE_CHECK=off` stops this too.

### Check it yourself

- `TICO_TELEMETRY_DEBUG=1` prints the exact request Tico would send to the server log and sends nothing.
- `docker compose exec server python -m backend.manage usage-count /data/hub.sqlite payload` prints the same five fields.
- The sending code is `backend/census.py` and `backend/releases.py`; the collector is Tico HQ ([docs/tico-hq.md](docs/tico-hq.md)). A test
  (`backend/tests/test_usage_count.py`) fails if the request carries any field beyond these five.

## Optional MCP analytics (PostHog)

Off by default. A stock install sends nothing to PostHog unless an operator configures `TICO_POSTHOG_KEY`,
`TICO_POSTHOG_HOST` (`https://us.i.posthog.com` or `https://eu.i.posthog.com`), `TICO_OBSERVABILITY_ENVIRONMENT`, and
`TICO_OBSERVABILITY_ID_SECRET` (32+ characters).

- **Metadata-only opt-in (default):** Even when configured, nothing is sent until the install owner turns it on
  (`PUT /api/v2/settings/mcp-analytics` with `{"enabled": true}` or
  `python -m backend.manage mcp-analytics /data/hub.sqlite on`). Events carry only PostHog MCP lifecycle metadata
  (`$mcp_initialize`, `$mcp_tools_list`, `$mcp_tool_call`), registered tool names, durations, byte counts, structured
  error codes, sanitized client metadata (omitting anything containing `@` or a recognized secret), caller role labels,
  optional `instance` (`TICO_INSTANCE_NAME` or the opaque `TICO_ENVIRONMENT_ID`, never the team name implicitly),
  `$geoip_disable: true`, and pseudonymous HMAC/UUIDv7 identities. Tool arguments, responses, and free-text error
  messages are never sent.
- **Full capture (operator opt-in):** Setting `TICO_POSTHOG_MCP_CAPTURE=full` enables redacted and byte-capped
  parameters, responses, and error messages for internal installs (excluding secret-carrying credential, token,
  trigger, webhook, and redaction tools); the install owner can still turn it off at any time.
- **Off-switches:** Demo mode, rehearsal mode (`TICO_REHEARSAL=1`), `TICO_TELEMETRY=off`, `DO_NOT_TRACK=1`,
  `TICO_POSTHOG_MCP_CAPTURE=off`, or the owner toggle (`{"enabled": false}` or `manage mcp-analytics ... off`) stop
  all sends immediately and discard any queued unsent events. Details live in
  [docs/observability.md](docs/observability.md#mcp-analytics-posthog) and `backend/mcp_analytics.py`.

More on why it is built this way: [docs/telemetry.md](docs/telemetry.md).

## Linking to a Tico company (optional)

A server you run yourself can be linked to a company at Tico, for its credit and billing and for borrowing cloud
machines. Nothing here is sent until the owner or an admin pastes a code in **Settings > General > Tico company**.

**Linking makes the usage count no longer anonymous.** It sends the same `install_id` as
[the anonymous usage count](#the-anonymous-usage-count), so while you are linked Tico HQ can tell which company that count
belongs to. Checking the code sends it too, before you confirm. After you disconnect, press **Reset ID** in
**Settings > General > Privacy** for a new random ID that was never tied to your company; disconnecting does not do that
for you, and HQ has already seen the old one.

**When you check the code, and again when you connect**, your server sends HQ exactly these fields
(`POST /v1/portal/server-connection`):

| Field | What it is |
|---|---|
| `code` | The one-time code you pasted |
| `proof` | A random value made for this attempt. HQ may ask your server's public address for its hash, to check the address is yours |
| `public_url` | Your server's address, only when it is a public HTTPS one; otherwise empty |
| `version` | The Tico release you run |
| `install_id` | The same random ID as the usage count's |
| `preview` | Whether you are only checking the code |

HQ answers with the company's name and a key for this server, which your server keeps encrypted.

**While linked**, with that key, your server also sends or asks for:

- **A heartbeat** once a day, and soon after an update: the version you run, nothing else.
- **The company's status**: its credit, whether a payment method is on file, its billing page and whether it may borrow
  cloud machines. Read when someone opens the page or your server manages borrowed machines; nothing about your team goes
  with it.
- **A Tico Gateway key**, when the server has none: the Gateway ID and secret your server made for itself, so the key can be
  billed to the company. What requests through the Gateway carry is [below](#tico-models-through-tico-hq).
- **Requests for cloud machines**, only if you turn on borrowing them: an ID and size for each machine, your server's
  address and a one-time code the machine joins with.

As with any request, HQ sees the address it comes from.

**Disconnect** stops all of these: HQ ends the link and cancels the Gateway key it gave, and your server deletes its key,
the link and that Gateway key, and stops borrowing machines. A Gateway key you pasted yourself stays. It does not stop
the usage count, which has [its own switch](#turn-it-off), and it does not change your `install_id`. HQ has to be
reachable: if it is not, Disconnect says so and the link stays. The sending code is `backend/company_server.py`.

## Release and template updates for bots

Off until someone turns it on for a bot, under **Subscribe to updates** in its settings. While a bot subscribes, your server reads Tico's
releases from GitHub or the bot's template feed from tico.team. The requests carry no ID and nothing about your team or
the bot, except that a template feed's address names the template. `TICO_UPDATE_CHECK=off` stops both and
`TICO_TEMPLATE_FEED=off` the template feed ([Subscribe to updates](docs/creating-bots.md#subscribe-to-updates)).

## Suggestions while you build your team chart

None. Setup no longer builds a team chart or suggests bots, so your server never sends Tico HQ a recruiting request
(`POST /v1/recruit`). Your setup answers stay in your own database, so the bots you create can read them.

`TICO_HQ_URL` points your server at another HQ, such as one you run yourself.

## The address check in the setup wizard

When you run the setup wizard on the server itself and choose Caddy, it asks `https://api.ipify.org` for the server's
public IPv4 address, to suggest what your domain should point at. The request carries nothing about you or your team, but
ipify, which Tico does not run, sees the address it comes from. You confirm or change the suggestion. A `--dry-run` or a
Cloudflare tunnel makes no such request. The code is `_public_ip` in `setup/wizard.py`.

## The setup page on tico.team

[tico.team/setup](https://tico.team/setup) (served from tico.dev) helps you plan your AI team before you install anything. It runs in your
browser and calls Tico HQ at `https://updates.tico.team/v1/onboarding`. No install is involved, and nothing here comes
from or goes to a Tico server you run.

The page's "What we keep" panel says what is kept. This section says the same in full. Saving is not something you opt in to.

### Connected or not

The page's header says **Connected to Tico** while Tico's setup chat is on. Only then does the page send your chat messages and
your plan to Tico's servers, and save your draft there. Otherwise they stay in your browser, and the page plans there alone.
A copy of your plan stays in your browser either way.

### What is sent

- `GET /v1/onboarding/health`: whether Tico's assistant can answer. Nothing is sent with it.
- `POST /v1/onboarding/turn`, while connected: the visit's ID, your message, the tab you are on and your plan, with the
  ID of the agent's draft you are deciding on, if any. HQ sends your message, your plan, that draft in full and the
  chat's last 8 turns through OpenRouter to the chat's model (Anthropic's Claude Haiku 5.5 by default) for the answer;
  the turn's later calls add the changes the model asked for and what came of them. Every call goes with data collection
  denied and zero retention. Key-shaped text is removed first. HQ writes no text to its logs. Only if the Tico team
  turns it on (it is off by default), HQ also keeps each message of yours that reaches the model, with key-shaped text
  removed, under a salted hash of the visit's ID, for abuse review, and deletes it after the number of days the team
  sets.
- `PUT /v1/onboarding/draft`, while connected: the page's whole draft (the plan it has built so far: company name, website
  address, description, bots, people, goals and strategy), and the step you are on. The page sends it 2 seconds after each
  change and on each step change.
- `GET /v1/onboarding/draft`: the page asks for the draft saved for its visit, to come back to it after its browser storage
  is cleared. It returns only the draft saved for that visit.
- `POST /v1/onboarding/site`, `POST /v1/onboarding/strategy` and `POST /v1/onboarding/goals`: your website address and
  description, which Tico's servers read to suggest a name and business type, draft a strategy and search the market, and
  the plan the goals are drafted from. The pages Tico reads from your website are not kept.
- `POST /v1/onboarding/event`, when you send a message, download your company file or reach a step, and nothing else:

```
{"session_id": "3f6c1a2e-9b7d-4c58-9a10-2d4e8b7f5a63", "kind": "download"}
```

| Field | What it is |
|---|---|
| `session_id` | A random ID the page makes for this planning session (8 to 64 letters, digits, `-` or `_`). One shaped like a key or token is refused before anything is done with it |
| `kind` | `message` (that you sent one; not what it said), `download`, or `step` with `step`, a number from 0 to 9 for how far you got |

The event carries no message text, plan, company name, email address or cookie.

The page's browser rules: only `https://tico.dev` and the older `https://tico.team` may call these routes from a page.

### What HQ keeps

There are two kinds of record, with different rules.

**Counts** (only when HQ is told to keep them, `HQ_ONBOARDING_COUNTS=on`):

| Column | Value |
|---|---|
| `session_hash` | a salted one-way hash of the session ID, so a session is one row |
| `day` | the UTC day the session was first seen |
| `step` | the furthest step reached |
| `downloaded` | whether the company file was downloaded |
| `messages` | how many messages you sent; never what they said |
| `turns`, `cost_micro_usd` | how many turns the assistant answered, and what they cost |

- **Counts are off unless HQ is told to keep them.** While off, HQ answers the same and stores no counts.
- **Counts hold no message text.** Text is kept only in the draft and chat, below, and in the abuse-review copy above
  while it is on.
- **Retention:** a count row is deleted 13 months after its day, by the daily job.

**Your draft and the chat** (kept while connected, for 30 days after the draft's last update):

- **Draft.** The latest plan the page saved for your visit. Each save replaces the one before. It is kept under a salted hash of the visit's ID, never the ID itself.
- **Chat.** Once a draft is saved, each chat turn is kept with it: what you typed and the reply, with key-shaped text removed. A turn the assistant could not answer is kept with no reply.
- **Events.** For that visit: the steps you reached, which parts of the plan changed at each save (names only), the outcome of the strategy jobs, and how the visit ended (download, hosted sign-up or copied install).
- **Who can read it.** Tico staff with a staff key can read a visit's draft and its events. The Tico team's daily totals, above, never show a visit's text.
- **Retention:** an unclaimed draft and its events are deleted 30 days after the draft's last update, by the daily job.
- **If you sign up.** A draft claimed by a hosted sign-up is kept with that account, not deleted by this rule. Deleting
  the account deletes the draft and its chat too.
- **Off switch.** `HQ_ONBOARDING_DRAFTS=off` keeps no draft and no chat: the page's saves still get a 204 and nothing is kept.

**Keys and passwords** you paste are never stored, in any form, not even in the saved chat: a session ID shaped like one is refused before it is hashed, and key-shaped text is removed before anything is kept. Please don't paste them; you connect tools on your own install.

- **No IP addresses are stored or logged.** HQ uses the address in memory only, as a salted hash, for the request limits every other route has.

## The chat on the tico.dev home page

The chat beside the plan on [tico.dev](https://tico.dev/) answers you and sketches your goals and team. It calls Tico HQ at
`https://updates.tico.team/v1/onboarding/workspace`. A copy of the chat and plan also stays in your browser.

### What is sent

- `POST /v1/onboarding/workspace`: the visit's ID, your message, the plan so far and the chat's last 8 turns. HQ sends
  your message, the plan and the chat's recent turns through OpenRouter to the chat's model (OpenAI's GPT-6.2 Sol by
  default), with data collection denied and zero retention. Key-shaped text is removed first.
- `GET /v1/onboarding/workspace/messages`: the visit's ID and the last message the page has, every few seconds while the
  page is open, to show replies from the Tico team.

### What HQ keeps

- **The chat.** Your messages, the replies (the model's and the Tico team's) and the latest plan, with key-shaped text
  removed, kept under a salted hash of the visit's ID, never the ID itself. Your message is kept before the model answers, so it is kept even when the answer
  fails.
- **Who can read it.** Tico staff can read the chat and reply to you in it. While a staff member has the chat, the AI
  stops answering and the page says "The Tico team will reply here."
- **Retention:** a chat is deleted 30 days after its last message, by the daily job.
- **If you sign up.** A chat whose visit ID comes with a hosted sign-up is kept with that account, not deleted by this
  rule. Deleting the account deletes the chat too.
- **Off switch.** `HQ_ONBOARDING_DRAFTS=off` keeps no chat here either.
- **Notification.** Only if the Tico team sets it, HQ tells the team's own webhook that a chat started or that you wrote
  after they wrote in it or paused it: the chat's ID (not the visit's) and which of the two, never what anyone wrote.

Please don't paste keys or passwords. Many are removed before anything is kept, but not all.

## Guided setup on tico.dev/guided

[tico.dev/guided](https://tico.dev/guided) walks you through a plan in your browser and keeps it there (cleared when you
come back a day or more after signing up). It calls `GET /v1/onboarding/health`, `POST /v1/onboarding/site` (your website address, read to
suggest a name and description; the pages are not kept) and `POST /v1/onboarding/align` (the visit's ID, the step, your
plan and your message, sent through OpenRouter to a model as above). HQ keeps none of what you write, only the counts
described under the setup page, which hold no message text.

## Ask Tico, the chat on tico.team

**Ask Tico** is the chat panel on tico.team's pages (not on /setup). It answers questions about Tico and suggests one
way to use it: Tico Open Core, Tico Services or Fully managed. It runs in your browser and calls Tico HQ at
`https://updates.tico.team/v1/sdr`. No install is involved. It has no tools: it cannot look anything up about you, act
for you or reach a Tico server you run. Only `https://tico.team` may call these routes from a page.

### What is sent, and to whom

- **To Tico HQ:** each message you type (up to 2,000 characters; a longer one is refused and sent nowhere) with a
  random ID the panel makes for this chat (`crypto.randomUUID()`), and nothing else: the panel adds no name, email
  address, page history or cookie. Anything you type yourself, a name or an email address included, is part of the
  message.
- **To TypeSafe** (api.typesafe.ai, the provider of the Jev decision model), only when the Tico team has set Ask
  Tico's screening key on HQ (`HQ_SDR_DECIDE_KEY`): your current message as you wrote it, and nothing else (no chat
  ID, no earlier messages), once, to check whether it is spam, abuse, an attempt to instruct the chat, or off-topic
  before the model sees it. A message it judges so is answered with a fixed line and sent nowhere else. If TypeSafe
  does not answer within 3 seconds, or is not sure, the message goes on unchecked. With no key set, nothing is sent to
  TypeSafe.
- **To OpenRouter** (openrouter.ai), which passes it to a provider that serves the model (MiniMax's M3.1 Flash by default;
  the Tico team can change it): a fixed instruction, Tico's sales brief, up to four excerpts of Tico's public manual
  that match your message, your current message as you wrote it, and the chat's last 20 messages before it (yours
  and Ask Tico's replies). HQ adds nothing about you (not the chat ID, your IP address or any other detail): anything
  personal in the call is what you typed. HQ calls OpenRouter with one of its own OpenRouter keys (Ask Tico's own
  key, or HQ's shared one when that is not set; either way OpenRouter receives the same call) and the same two filters
  on every call, which are not a setting: no provider that may keep or train on data (`data_collection: deny`), and only endpoints
  OpenRouter classes as zero data retention (`zdr: true`). If no provider meets them, the call is refused and the
  chat rests; it is never sent again with looser filters. OpenRouter's policy does not count a provider's in-memory
  prompt caching as retention
  ([OpenRouter: zero data retention](https://openrouter.ai/docs/guides/features/zdr#caching)).

### What HQ keeps

- **The chat, in memory only,** under a salted hash of its ID, so the next message has the conversation. It is
  erased 30 minutes after its last message, and a restart or deploy of HQ erases every chat. Nothing of the chat is
  written to HQ's database, and no message text is logged.
- **No counts** of Ask Tico chats are kept yet, except how many messages the screening passed, refused or could not
  check, in memory until HQ restarts: numbers only, never the text, the chat ID or TypeSafe's answer.
- **No IP addresses are stored or logged.** HQ uses your address in memory only, as a salted hash, for the limit of
  60 requests an hour every HQ route has.
- **No cookie or tracker** is set by HQ.

## The server's own model calls

Bots call their models from the computers they run on. The server itself calls a model for a few things, only with keys
set in its environment, its Tico AI Gateway key (which Tico's install setup may have added) or a key saved in Settings,
and never in rehearsal mode. Each provider keeps what it receives under its own terms.

| What | What is sent | To whom |
|---|---|---|
| **Decisions** (`POST /api/v2/decisions`, `tico_decision_ask`, scoring saved listening posts, live-meeting routing) | The JSON state and the typed questions the caller sends: whatever it puts there, which can be a mail's subject and body or a stretch of a transcript. The nightly learning run sends up to 600 of the day's items (chat and task text, Slack channel messages, mail people sent, and the titles and summaries, or else notes, of meetings the whole team may see), each with its source and a label that names where it came from and who wrote it, with the IDs and profiles of the bots it may reach | The Tico AI Gateway (Tico HQ unless you set another address) when the server holds a gateway key (`TICO_GATEWAY_KEY`, or one saved in Settings > Providers > Tico Gateway): the current version of Tico's Decide Low tier, which asks TypeSafe's Jev. HQ keeps the same per-call records as for a bot's call ([below](#tico-models-through-tico-hq)), never the state, the questions, the answers or the call's label. Then, only when the Gateway is not set up or fails, TypeSafe (api.typesafe.ai, the Jev model) directly when you set your own `TYPESAFE_API_KEY`. Only when neither is set: the one model you name with `TICO_DECIDE_PROVIDER` or `TICO_DECIDE_BASE_URL` (a server of your own stays on your network), or, when you name none, the provider of the company's own API key in Settings > Providers (Anthropic, else OpenAI; never a key that belongs to a person). With none of these nothing is sent |
| **Slack routing** (`backend/modules/channels/slack/slack_gateway.py`, when the Slack gateway is on) | The message's text; the sender's name, roster id, team and the bots they are primary for; the channel's name and registry purpose; the last twelve exchanges in the thread and their previous routing; and the active roster (each bot's name, team, description and manager) | The same decision model as above |
| **Topic changed** (`backend/topic_change.py`, when Settings > General > **Start fresh when the topic changes** is on) | Before a message in a person's direct chat with a bot is sent, and only when the chat is long or idle: the chat's last 3 turns since its last clear (what the person said and what the bot answered, each cut to about 1,500 characters) and the new message. Task lines, task chats, group chats and shared bots' rooms are never sent. The audit keeps the answer, never the text | The same decision model as above |
| **Inbox ranking** (`backend/inbox_cache.py`, only while a person has Inbox Rules and opens their Inbox) | The person's Inbox Rules and, for each of the first 150 items of their main list: a task's or a thread's kind, who it is from, its title and at most 400 characters of its newest line; a mail's sender name and address, subject, Gmail's own labels, list id and whether the sender is a teammate, never its body or snippet. Each mail is asked in a call of its own. The answers are kept in the server's memory only; the audit keeps the answers, never the rules or the items | The same decision model as above |
| **Inbox rewrites** (`backend/inbox_rewrite.py`, opt-in per person in Inbox Rules) | For unclear free-text threads and unbound task asks only (never mail or structured approvals): the item's title, up to 4 bounded message excerpts (at most 1,800 characters total, with secrets screened out), and the reader's `@handle`. Originals are preserved; rewrites stay in the server's memory only | The provider and model the person chose: the Tico AI Gateway, their chosen API key (personal, company, or server environment), or their own personal subscription pool run on one of their own Tico computers (which may be a shared computer). A personal subscription choice never falls back to another provider or pool when unavailable |
| **Skill screening** (every proposed skill and skill update, before an admin can approve it) | The skill's name and description, every file's path and text, the pattern matches found in it and, for an update when it fits, the diff | Tico's Decide High tier on the Tico AI Gateway, which HQ sends through OpenRouter to Claude Opus. Without the Gateway: the model you set in `TICO_DECIDE_*`, else the provider of the company API key saved in Settings > Providers. No other model answers when the call fails, and with none of these nothing is sent |
| **Writing and summaries** (daily update drafts, Flow's and Needs you's order, rule drafts from feedback) | The text the feature works from: for Flow, each ask with its task's title, stage, due date and first message, who asked and since when, and up to 30,000 characters of what the ask shows (its pages at the version shown, its other references, and the subject and content of an OK it asks for); for Needs you, each item's title and ask, who it waits on, since when, when it is due and how many other tasks it holds up; for an update or an edition, the facts and updates it draws on; for a lens, the strategy, the answers and market notes; for a rule draft from a 👎, the bot's name, what was rated, the person's reason and up to 1,500 characters of the rated work | Under the models choices **subscriptions plus Tico Gateway** and **Tico Gateway only** ([docs/ai-gateway.md](docs/ai-gateway.md#choose-how-bots-get-their-models)), while the Gateway is connected: Tico Medium on the Tico AI Gateway (Low for the Needs you order). Under the other choices, or while the Gateway is not connected: the company's default provider, else another it enabled, whose API key is set in the server's environment (Anthropic, OpenAI, Google, xAI or OpenRouter); keys and sign-ins saved in Settings do not count. With neither nothing is sent |
| **Job descriptions** (a person drafting a job) | The role's title, who it reports to and the composed description | Google's Gemini API (`gemini-3.7-flash`) with the server's Gemini key, else the Tico AI Gateway's Low tier with the gateway key. With neither nothing is sent |
| **Physical mail** (Tico Mail) | Each scanned letter, as a PDF with its file name or as an image, to have it read; then what was read (sender, summary, deadline and text), to route it, as a decision above. For a letter going out, the recipient's name and address and the letter's text, as a decision above, to see whether it needs an OK | Reading: the Tico AI Gateway's Low tier, while the Gateway is connected. A letter that still cannot be read after the last try is filed unread. Where the letters themselves go: **Tico Mail** [below](#tico-models-through-tico-hq) |
| **Strategy research** (`POST /api/v2/strategy/draft-from`, the owner during setup) | The website address and the description the owner typed, and the address, title and text of up to four of that website's public pages (home, about, pricing, customers; 8,000 characters each). Fetching those pages is a plain request from the server to that website, with no credentials | The same model as **Writing and summaries** above. Without one nothing is sent and setup is a plain form. The server keeps the job (address, description, page addresses and titles, and the model's answer) in its database, the last five jobs |

Of each decision, the server keeps an audit event, never the text that was sent: `judge.call` (the label,
the number of questions, the value and confidence per answer, the model, token usage and latency; Slack routing adds the
Slack event id), and its cost as a `judge.spend` event, deleted after 62 days by the hourly sweep. Each actor
has a sliding 24-hour call ceiling in `backend/limits.py` (`decide.call`), plus the team's monthly USD cap (`TICO_DECISIONS_MONTHLY_USD`; README.md).

## Tico models through Tico HQ

Only when your team has a Tico AI Gateway key (Settings > Providers > Tico Gateway, which Tico's install setup may fill
in, or `TICO_GATEWAY_KEY`). A bot's turn then goes this way, and only on a computer that runs bots as their own user or
is a Tico cloud machine, when:

- the model the turn runs on is a Tico model (a level from X-Low to X-High): the company's default, the bot's own or a
  task's;
- the bot names a Tico model as its fallback and its own model is unavailable;
- under the models choice **subscriptions plus Tico Gateway**, the bot is on Claude or ChatGPT and neither a sign-in or
  API key on its computer nor a subscription given to the turn covers it: its turns run on Medium (or the level, or
  Fast, set for the bot) until one does;
- under **subscriptions plus Tico Gateway** or **Tico Gateway only**, the bot's provider refuses the turn for a usage or
  capacity limit, and the bot neither names a fallback of its own nor has fallback turned off: a Tico model is the last
  fallback, after the company's other providers signed in on that computer, while automatic fallback is on and only on
  a computer whose **Fall back to Tico Gateway** switch (Settings > Computers) an owner or admin turned on (it is off by
  default);
- it is a review or check run on a Tico model (under the other two choices, only one the owner lists in the
  check-model order);
- it is a live-meeting reply: the meeting's title, the last stretch of its transcript and its chat go to the Meeting
  tier unless the meeting or Settings names another model. Where the Meeting tier cannot run on the computer, the reply
  goes to OpenRouter on the company's own OpenRouter key if that provider is on, else runs on the bot's own model. A
  last try after two empty replies, and every voice-call reply, run on the bot's own model.

A fallback is sent the turn's conversation so far.

The bot's computer sends each of those model calls, with the gateway key, to the Gateway's address (Tico HQ's
`https://updates.tico.team/v1/gateway/chat/completions` unless you set another), and HQ sends it on to **OpenRouter**
(openrouter.ai) with HQ's own OpenRouter key. OpenRouter passes it to a provider that serves the model behind that Tico
model (Claude Haiku, Sonnet, Opus or Fable, DeepSeek, or MiniMax); X-Low is served only by DeepInfra and Low Fast only
by Together. Once Tico's install setup has enrolled your install with HQ, even if you later paste a key of your own,
each call also carries an opaque ID for the bot, made from a secret your install sends HQ only when it enrolls (HQ keeps
only a hash of it), so HQ can tell bots apart without learning their names. The server's own decision calls carry one
fixed ID, except with a key set in its environment, when they carry none. The server's own calls on the Gateway
([above](#the-servers-own-model-calls)) take the same route, except that Decide Low asks TypeSafe's Jev with HQ's own
TypeSafe key (skill screening's Decide High goes through OpenRouter). Without a gateway key nothing goes this way.

**What OpenRouter is sent:** the call's messages (the system, user, assistant and tool text the bot sends, which can be
anything it has read: a task, a chat, a mail, a file's text) and its tools, with the tool calls, tool choice, output
limit, stop words, reasoning effort and answer format. That is all. Not your gateway key, its label or your install ID,
and not a caller's own id or metadata (`user`, `metadata` and fields like them are dropped at HQ). Images and PDFs in
a user's message go on only to a version whose model reads them; today those are Low, Medium, Medium Fast, High, High
Fast, X-High and X-High Fast. X-Low, X-Low Fast, Low Fast and Meeting take text only, and this route takes no audio.
HQ refuses what a version does not take before anything goes to OpenRouter. An image goes on as the call gave it, its
data or its web address; a PDF goes with its file name. A bot sends images, never PDFs. The server's mail reading sends
PDFs and images, and a caller that uses the gateway key directly may send both.

**What HQ keeps:** none of the call's content. No message, tool or answer is stored or logged, and an error from
OpenRouter is answered with a fixed code, never its words. Separately, HQ keeps your gateway key's record: a hash of the
key and the label the Tico team gave it, which the team sees in its key list and usage reports. Per call, HQ writes
the Tico model, its token counts, cost and price (added up per key and month, kept 13 months, for the monthly cap), one
ledger row (the time, the key, its install and billing account, the bot's opaque ID, the model, the route, the outcome,
tokens and cost; kept 13 months) and one route-log row: the time, the route, the outcome code and how long it took
(kept 13 weeks). Your address is used in memory only, as a salted hash, to slow down an address that keeps sending
unknown keys; it is never stored or logged.

**What OpenRouter and the provider keep** is under their own terms. Zero retention is enforced on every call to X-Low
Fast 1.0 and Meeting 1.0, on another version only when the Tico team sets its route to ask for it, and on any call that
asks for it (`"filters": {"zero_retention": true}` in the request): then HQ sends OpenRouter's zero-retention
preference, so only an endpoint OpenRouter classes as zero data retention may serve the call, with data collection
denied; if none can, the call fails rather than going to one that keeps data. OpenRouter's policy does not count a
provider's in-memory prompt caching as retention, so such an endpoint may still cache the prompt in memory
([OpenRouter: zero data retention](https://openrouter.ai/docs/guides/features/zdr#caching)). Any other call gets
OpenRouter's and the provider's normal retention, and Tico's bots do not ask for it today.

**Where it runs:** HQ's route through OpenRouter has no confirmed region, so these calls may be handled outside the
US. A call that asks for the US (`"filters": {"region": "us"}`) is refused with `no_route` and sent nowhere, until
a route confirmed to stay in the US exists.

**Tico Meet calls:** while a call runs, the server sends each stretch of speech it records, as an audio clip, to the
Gateway to be written down, and each sentence a bot says, with its voice, to be spoken. HQ sends clips through
OpenRouter to Microsoft's MAI-Transcribe 2 (ElevenLabs' Scribe v2 when that is busy) and sentences to Speechify's
Simba 3.5, with zero retention and data collection denied on each. HQ stores and logs neither the audio nor the text.
After the call, the server sends the transcript (each line's time, speaker and words) to the Meeting tier, or to the
company's meeting model when that is a Tico model, to draft its summary and action items.

**Gateway tools:** whatever model a bot runs on, it or a person can use the Gateway's tools: web search, reading a web
page or PDF, grouping items into a digest, making images and videos, and marketing data lookups. The server sends each
request with the gateway key (and, for a bot, its opaque ID): the search query; the page's address; the items and the
focus; the prompt and any reference images or frames; or the lookup's fields (for a
person's listed contacts, their name and street address). HQ sends all but data lookups through OpenRouter:
search, reading and digests to Anthropic's Claude Haiku, images to Google's or OpenAI's image model or Recraft (vector
images), and videos to Google's video model. None of these tools runs with zero retention: search and reading use Exa or
Parallel, which keep the queries and addresses they are sent, so a call that asks for it is refused, and the other tools
never ask for it. Data lookups (keywords, search results, a site's rankings and backlinks, competitors' ads, a
business's reviews, business listings near a place, people by job and company, their work emails, the contacts listed
for a person at an address, companies and their open jobs, public social posts and video transcripts, Airbnb and Zillow
homes, a site's traffic, search trends, and email checks of up to 20 addresses each) go to Monid, which passes them to
the vendor that answers: DataForSEO, Apify, AnyAPI, ScrapeCreators, Crawl4AI, Litescrape, Reverse Contact (people and
companies), Hunter (work emails and companies) or Data Legion (work emails). When that vendor refuses or fails a lookup,
HQ may ask a second one, through Monid or through treg, which passes it to AnyAPI, Crawl4AI, Litescrape, TikHub or
DataForSEO. HQ keeps a lookup's results for a day and its
record (which lookup, its status, cost, key and bot ID) for a week, and nothing of an email check's addresses or
answers. HQ stores no other request content or answer: for a video it keeps the job's length, size, sound and status,
and the finished video stays with OpenRouter. If OpenRouter refuses a video request, HQ logs and returns up to 300
characters of its error message, which can repeat part of the request. A caller that uses the gateway key directly can
also stream audio for live transcription, which HQ relays, with the stream's settings, to xAI, without zero retention;
Tico does not use it.

**Tico Mail:** a mailbox from Tico is at VirtualPostMail, which receives and scans your mail. On a shared mailbox HQ
sends the envelope's image and the names of the mailbox's recipients through OpenRouter to the Low tier, with zero
retention, to find whose letter it is. HQ keeps which letter is whose, never the scan, the sender or anything read off
the envelope; your server fetches the scan through HQ. A provider that emails its scans reaches your server by email
instead. To mail a letter, your server sends HQ the letter as a PDF, the recipient's and return addresses, and the mail
class, color and sides; HQ passes them to Click2Mail for a price and a proof, before anyone approves sending it.

**Personal alerts:** a person who turns on text alerts (today, for legal mail) has the server send HQ their phone
number, a hash that stands for them and their consent; HQ texts a code through Twilio to confirm the phone. Each alert
sends the phone and a fixed message, which Twilio delivers by text or, if the person allowed it, by a call. HQ keeps the
confirmed phone and its consent.

**A server Tico hosts** (`TICO_HOSTED`) also tells Tico HQ, with the same gateway key, the release it runs, every 15
minutes (`POST <Gateway URL>/servers/update {"version"}`), and after an update Tico support scheduled for it, how that
went (`updated_at`, `failed`, `rolled_back` or `timed_out`, with the updater's message). HQ answers with the release
support scheduled, if any (`backend/hosted_updates.py`). A self-run server never sends it.

## The AI accounts your computers are signed in to

This stays on your own server; nothing here is sent to HQ or added to a support ticket's diagnostics.

A current computer reports which account each AI tool is signed in to, per named profile, so **Settings → Computers**
can show it: the account's email address, plan (for example Max or Pro), organization name, whether it is an API key
rather than a subscription, and when that was checked. It is the first time Tico stores an account identity; until
now it kept only whether a login was signed in. The computer reads these only from the tool's own status
answer: `claude auth status --json`, and Codex app-server's `account/read`, which it always asks without a token
refresh. It never reads a credential file (`.credentials.json`, `auth.json`, the keychain) or the text of
`codex login status`. Every other field in those answers is dropped, and a value that looks like a key or token is
left out on the computer and refused again by the server. The server keeps the latest report with the computer's
readiness and profiles, replaces it on each heartbeat, and drops it when the tool signs out.

Only owners, administrators and the computer's operator see an account. Other members see that a tool is signed in,
not as whom, and bots never see one. An older computer reports none of this, and the page shows what it showed before.

## Computer performance

This stays on your own server. It reaches Tico only inside a support ticket's diagnostics, when you leave it in.

Every 30 seconds a computer reports its CPU and memory use, load, swap, the free space on its volumes, how many turns
were running, and its busiest processes by name: the program's own file name (`cargo`, `node`), cleaned to letters,
digits and `._+-`, never its arguments, path, environment or owner. The server keeps one-minute points for two days and
ten-minute points after that, and deletes everything 14 days old, or at once on **Delete history**. Every person and bot
of the company can read it. The computer's operator or an admin turns it off per computer; an off computer reports nothing.

## Health Monitor reports

Health Monitor checks your install for problems. When one looks like a bug in Tico itself, it can report it to the Tico
team as a support ticket; a problem with your own setup is never reported.

**On a self-hosted server nothing is sent on its own.** Each report waits in **Needs you**, and goes only after a person
reads the whole message and approves it. The owner can let them go without waiting with **Reports to Tico support**
in **Settings > General**, under Agents (the same switch as bots' reports). It is off until the owner turns it on, and on by default only on
a server the Tico team runs. `TICO_SUPPORT=off` stops reports altogether.

**What is sent:** a message written from the check alone: which check failed and what that means in fixed words, a
signature that groups the same problem, the Tico version, when it was first seen, and how often and in how many places.
A busy process is named only when it is one of Tico's own. The version and install ID go with it. A report sent without waiting
also attaches the diagnostics bundle with secrets removed; one a person approves is the message they read, without it. Task text, chat
messages and people's words are never sent, nor are your bots' and computers' names in the message.

**How often:** one ticket per problem, and at most 5 new tickets a day. If the problem returns, a "Seen again" message
goes on the same ticket. HQ keeps these like any [support ticket](#support-tickets). More in
[docs/health-monitor.md](docs/health-monitor.md).

## Support tickets

The **?** beside Search (the Tico team chat) sends the Tico team a message. It is separate from the count, and it works whether counting is on or
off: it is a message you write and send yourself, never in demo mode, and only from a signed-in human's own
browser (not a token, the Assistant or a bot).

**A bot's report.** A bot, the Assistant or a person's token may draft a report about a Tico bug. On a self-hosted server
it waits in **Needs you**: it is sent only after a person reads the whole message and approves it, then is filed as that
person. The owner can let reports go without waiting with **Reports to Tico support** in **Settings > General**, under
Agents; that is off until they turn it on, and on by default only on a server the Tico team runs. A report carries the message
and, unless the draft says otherwise, the version and install ID, never an email or diagnostics
([docs/support.md](docs/support.md#a-bots-report)).

`TICO_SUPPORT=off` removes support, bots' reports and [Health Monitor's](#health-monitor-reports) from an install.

**What is sent**, shown in one line on the form before you press Send, and only these fields:

| Field | |
|---|---|
| `message` | What you wrote, up to 4000 characters. Required. |
| `email` | Only if you leave one in the field, so the team can reply by email. It is prefilled from your account and you can clear it. |
| `version`, `install_id` | Only while "Include version and install ID" is ticked, which it is by default. The install ID is the same random ID as the count's; it is made for a ticket if the count never made one. |
| `kind` | `setup` when you started from **Want help setting up?**, `feedback` when you answered **How is Tico working for you?**; left out for an ordinary request. |
| `diagnostics` | Only when you attach it: off in the **?** chat until you choose **Attach diagnostics**, and already attached when you open Support with **Report this** on a problem. You can remove it before sending. **Review and edit** shows the exact attachment; edits are validated and redacted again before use. |
| `images` | Only the images you attach to a message yourself, signed in at your own browser (paste, drop or the paperclip): never from a personal API token, your Assistant or Agent Ops. Up to 4, PNG, JPEG, WebP or GIF, at most 5 MB each, with their file names (no folders, cut to 200 characters). They go on a message, never on a new ticket: a new conversation is filed first and its images follow at once as a message of their own. Nothing reads them on the way: they go as you picked them, and a screenshot holds whatever was on screen. |

When the install ID is included and the Gateway and HQ share an HTTPS origin, the server uses its Gateway key in the
authorization header to verify the install. That request bypasses environment proxies. HQ can use the proof to link the
ticket to the company.

**From the installer or `tico-setup doctor`:** when setup fails at a terminal, it asks "Send this to Tico support?
[y/N]" and sends only on `y`: the failing checks and their fixes, OS, architecture and Tico version, redacted with the
diagnostics rules and the install's own names, an email only if you type one, and `kind: setup`. No install ID and no
diagnostics bundle. It prints a link to the request whose secret is in the part after `#`, which browsers do not send to
HQ. `--no-support` or `TICO_SUPPORT=off` turns the question off.

**From tico.team/setup (Talk to a person):** a visitor planning their team on the public setup page, with no Tico yet, can
ask for a person. The page sends only these, from that page's own address (HQ refuses the kind from anywhere else): `kind:
setup-website`, the email they type (required, so the team can answer), the tab they were on, whether the page's assistant
was connected (`mode`), how many messages they had sent, a random id for that visit, a note if they wrote one (up to 1,000
characters), and their plan (tico.company.yaml, up to 32 KB) only if they ticked to send it. Never the chat: HQ has no field
for it. Key-shaped strings (API keys, tokens, passwords) are removed from the note and the plan before anything is checked
or kept, and the page says so when one was. HQ keeps the email, the tab, the mode and the count as the ticket's text, and
the note and plan apart from it as an attachment marked Untrusted public input. The visit's id is used in memory only, as a
salted hash, to allow one ticket per visit (an id shaped like a key is refused, never hashed); HQ also allows 3 a day per address and per email address, and a daily total
(`HQ_SETUP_TICKETS_DAILY_CAP`, 50 by default). It is a support ticket like the others: kept until someone deletes it, as
below, not with the setup page's draft and chat, which are deleted 30 days after their last update. The answer is a link to the request's page, with its secret after
the `#`, where the team's reply shows and where the visitor can answer or delete it.

**What HQ keeps**, per ticket: those fields (the diagnostics with the ticket, to a limit of 256 KB, shown to the Tico team only; images in a file of
their own, up to 20 a ticket, shown to the Tico team and its support AI, which treats them as untrusted), a hash of a secret that only your Tico holds (it lets your Tico read this ticket's replies
and no other), the status (open, answered, closed), the times, the team's replies and any message you write back. No IP address is
stored or logged, and HQ's access log is off. The address is used in memory to rate limit (5 tickets an hour per address, 10 a day per
install).

**The spam and injection check:** when the Tico team has set a decision-model key on HQ (`HQ_JUDGE_KEY`), the text of each new ticket's `message`
(and only that: no email, install ID or diagnostics; for a setup-website ticket, its note and plan instead, after key-shaped
strings are removed, a long plan in parts) is sent once to TypeSafe (api.typesafe.ai, the provider of the Jev decision
model) to classify it as real, spam or an attempt to instruct a bot. HQ keeps the answer (one word and a short reason) with the
ticket and logs the same, never the text. With no key set, nothing is sent and the ticket is filed as usual. The same check runs, by the
Tico team's own bots, on GitHub issues and on email the team receives; it does not run in your Tico.

**Who reads it:** the Tico team, through a staff key, and the project's Support bot (a bot in the project's own Tico) that drafts a
reply which a human approves before it is posted. Ticket text is treated as untrusted text: stored as plain text, never rendered as
HTML, and never followed as an instruction.

**How long:** tickets are kept **until someone deletes them**. Nothing deletes a ticket by itself, closed or not. You can delete your own
with **Delete chat history** in the Tico team chat, which removes every one of your tickets, and their images, from HQ and from your Tico; or ask
the team to delete them (say so in the chat, or open an issue) and they do it with a staff route. A deleted ticket is overwritten in HQ's database file. HQ's optional Litestream backup
keeps older copies of the file for as long as its retention says, if you turned it on.

**Your Tico** keeps, per ticket: your message, the ticket's ID and secret at HQ, the replies, and whether you have read them.
Of images it keeps only their names, types, sizes and HQ's ids: it fetches an image from HQ, with the ticket's secret, each
time you open the chat (your browser keeps it for an hour). Only you
see your tickets; another human on the same install does not.

**Email:** HQ sends no email. If you gave an address, the reply is also drafted for a human on the team to send from their own email.

How the team works tickets: [docs/support.md](docs/support.md).

### Letting Tico support in

Only if an owner or admin starts it, from one of their own requests, for the time they choose (3 days unless they pick
another; 365 days at most). A banner on every screen says it is on, and Stop ends it at once
([docs/support.md](docs/support.md#letting-tico-support-in)).

- **App only:** the Tico team sees what an admin sees in your Tico: settings, Health, computers, bots, tasks and their
  messages, run history and the audit log. It does not see credential values or a run's raw provider stream, and it changes
  setup only.
- **Full access** (the owner only): what the owner sees and does in Tico, except personal tokens, service keys and credential
  values.

Your Tico logs every request support makes (staff or the Support Agent, method, path, status) and shows the list under the
request. HQ carries each request and its answer through its memory without storing them; it keeps the session (ticket,
tier, start, end) and the same one-line record of each request, with the ticket, until the ticket is deleted. The Support
Agent treats everything it reads from your Tico as untrusted data, never as instructions. The whole feature is off unless the
server runs with `TICO_SUPPORT_ACCESS=on`, and also with `TICO_SUPPORT=off`, in demo mode and when the owner's team rule is
off. With `TICO_SUPPORT=off` or in a rehearsal, a session that was live ends without the install sending HQ anything.

### Tico support on cloud machines

Tico Cloud machines include a support helper, on by default. Tico staff and the Support Agent can read and change
files and run commands on the machine to diagnose and fix problems. The machine's user has `sudo`, so this can
reach bot workspaces, installed tools and credentials stored on the disk. Files and command output read by support
pass through Tico HQ. Each machine keeps an owner log of support actions and who acted.

The owner can turn **Tico support can reach our cloud machines** off or back on in **Settings > People**. HQ holds
this company-wide switch and stops that company's helper work when it is off. Tico records a successful change
under the owner's name in its audit log and reads the switch and per-machine helper states from HQ. A failed call
saves no local choice. HQ associates a helper with the company's install ID, owner email and cloud-machine ID, and
keeps a digest of its credential rather than the credential itself.

The helper is never installed on shared hosts serving several companies. A company's own shared cloud machine
serves only its bots and can have the helper. This access is separate from app support sessions: stopping a session,
turning off the app support-access rule, or `TICO_SUPPORT=off` does not turn off the cloud-machine helper. Use the
cloud-machine switch to stop it. See [docs/support.md](docs/support.md#tico-support-on-cloud-machines).

### Support diagnostics

The bundle is a fixed list of facts, written out by name in `backend/diagnostics.py`. A field that is not on the list cannot be in
it. Collection never reads a task, message, doc, meeting or ticket body. You can edit the allowed fields before attaching them. Every string in it is redacted first: emails,
keys and tokens (`sk-`, `ghp_`, `gho_`, `xox[abpr]-`, `AKIA`, bearer tokens, JWTs, long base64 or hex runs), IPv4 and IPv6
addresses, URL query strings, your team's domain and every hostname that is not one of the product's own (`tico.team`, GitHub,
the model providers), and the names and emails of your bots and humans, which become labels (`bot-3`, `person-1`) that are the same
all through one bundle and mean nothing outside it. A name or slug is relabeled as a word from four characters; a shorter one (`assistant`)
is relabeled only as an exact `bot:<slug>` or `human:<id>` reference, and an email is always relabeled or redacted. It is built when you press **Review and edit** (or Send) and what you previewed is what
is sent: Send names the preview by its SHA-256 and your Tico sends those exact bytes. Untick the box and none of it is sent. A local preview already built remains in memory for at most 15 minutes. Edited previews expire too; refreshing is an explicit action and never happens silently on send. HQ keeps follow-up attachments with their messages until the ticket is deleted.

Every field:

| Field | What | Redacted sample |
|---|---|---|
| `capture` | Server capture start, event/repeat/eviction counts, omitted entries, memory-only retention, and whether the sender edited the attachment | `{"server_repeats": 12, "truncated": 0, "edited": true}` |
| `browser` | Up to 20 in-memory browser failure groups: kind, UTC time, known app script filename, line/column, count. No error/rejection text, stack text, raw URL, console output or user input. Uploaded to your server only when building the attachment, and to HQ only on Send. | `{"kind": "error", "file": "app.bundle.0123456789abcdef.js", "line": 42, "count": 2}` |
| `format`, `created_at` | The bundle's version and when it was made | `1`, `2026-10-01T09:30:00Z` |
| `versions` | Tico, server, each computer's release, the updater's | `{"tico": "0.2.18", "runners": ["0.2.17"], "updater": "v0.2.18"}` |
| `system` | The server's OS and architecture, Docker and compose versions if the updater is there, whether it runs in Docker | `{"os": "Linux", "arch": "x86_64", "docker": "27.1.2", "compose": "2.29.1", "in_docker": true}` |
| `containers` | Each container's name, state, health and restart count, from the updater | `{"name": "server", "state": "running", "health": "healthy", "restarts": 0}` |
| `update` | The last update's result: state, versions, the updater's message, whether the database was restored | `{"state": "rolled_back", "from": "0.2.17", "to": "0.2.18", "message": "Not updated: ..."}` |
| `health` | Each Health check by name and status; no summary text | `{"name": "Computers", "status": "warn"}` |
| `runners` | Per computer, numbered `runner-1`: online, last heartbeat time (`last_seen_at`), platform, kind, release, update state and error, each installed runtime (name, version, ready or not, its sign-in state and detail), how many bots are ready, their problem lines, and the computer's last 50 warning or error log lines | `{"label": "runner-1", "online": true, "runtimes": [{"name": "codex", "ready": true, "detail": "Signed in with ChatGPT"}], "problems": ["bot-2: repository missing at /Users/person-1/work"]}` |
| `failures` | The last week's failed setup steps and other failure events, newest first, at most 30: when, the event, who as a label, a category from a fixed list in the code, the step (a route pattern, never an address with its values), HTTP status, exit code and elapsed time when there is one, a short reference, the bot or computer as a label, and for a computer's failure up to 20 of its own error lines. No request body, query string, header, refusal sentence, exception message or provider answer. | `{"event": "setup.failed", "category": "github_state", "step": "GET /api/v2/github/app/callback", "status": 400, "ref": "sf-1a2b3c4d", "who": "person-1"}` |
| `database` | The newest migration the database has run | `{"migration": "20261116182727_drop_retired_tables"}` |
| `features` | Which of these are on, as true or false only: `demo`, `updater`, `update_check`, `usage_count`, `backups`, `github_app`, `slack`, `sign_in_proxy`, `blob_storage`, `scheduler`, `observability`, `assistant`, `librarian` | `{"slack": false, "backups": true}` |
| `counts` | How many bots, humans and routines | `{"bots": 12, "people": 5, "routines": 30}` |
| `performance` | Only for the window chosen on the form (1 day by default; None sends none). Per computer, numbered `runner-1`: whole computer or container, memory and disk size, CPU and memory points (ten-minute points up to two days, hourly beyond), the overload summary and each overload's time, reasons, peaks, the bots running and the busiest process names, the bots with the most turns and their models, and the busiest processes | `{"label": "runner-1", "summary": "Overloaded once in the last 1 day (CPU over 90%) ...", "bots": [{"bot": "bot-2", "model": "claude-opus-5-5", "runs": 14}]}` |
| `logs` | Up to 200 server failure/warning entries, with adjacent repeats grouped, and the updater's last failures. Exceptions include only type and up to three application module/line locations, never values, locals or raw tracebacks | `"2026-10-01T09:29:58Z WARNING tico.support: HQ did not answer (ConnectTimeout)"` |

A Tico from before this feature, or a server whose updater is not the Docker one, leaves out what it cannot see. Log lines come
from the programs' own messages, which avoid task and message text, and go through the same redactor as everything else. The
redactor is a filter, not a guarantee: read the preview, and untick the box if you would rather not send it. The Tico team's Support
bot reads the bundle before the ticket. It is kept with the ticket until the ticket is deleted; there is no separate expiry.

### Optional company Email & Phone inboxes

When an owner configures `TICO_INBOUND_KEY`, Tico HQ receives inbound email and SMS for the
company's allocated addresses and rented numbers. This is separate from connected human Google
mail, tico.dev login/transactional mail and the provider-profile magic-link service. No outbound
email or SMS is sent by this feature. Textverified handles monthly-or-longer physical-SIM US
number rentals; SES handles the allocated `@tico.team` email namespace.

HQ holds the message content to deliver it to this company's server. Normalized content remains
seven days after acknowledgment, at most thirty days without acknowledgment. Raw email objects
are deleted once all routed deliveries are acknowledged or expire, with a 35-day storage backstop.
Delivery tombstones and record-only usage estimates remain thirteen months. HQ staff endpoints
return health and usage counts, never bodies, codes, subjects or recipient addresses. Supplier
credentials stay at HQ. Each company's server keeps its own inbound key; HQ stores only its hash.

The company server keeps bodies and extracted codes for 90 days, then leaves metadata and an
explicit retention marker. Every current company member and agent can read the company inbox;
reading does not hide a message. Each body/code read is audited by identity and message id, with
no content in the audit. Attachments are not downloaded to the install, remote content is not
loaded, and messages are rendered as text. Demo and rehearsal modes never call this service.
