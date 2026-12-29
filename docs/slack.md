# Slack

Talk to your bots in Slack. DM Tico, or `@Tico` in a channel it has been invited to, and the message
reaches the bot it is for; the reply comes back in the same thread under that bot's name.
How messages are routed and stored is in [slack-gateway.md](slack-gateway.md).

## Set it up (about five minutes)

1. In `.env` add `slack` to `COMPOSE_PROFILES` (for example `caddy,updater,slack`), then `docker compose up -d`.
   This starts one extra container from the same image. It only makes an outbound connection to Slack
   (Socket Mode): no port to open and no public URL.
2. At <https://api.slack.com/apps> choose **Create New App > From a manifest**, pick your workspace, and paste
   the manifest `tico api GET slack/manifest` prints (it is `connectors/slack-app-manifest.json` with this server's host
   filled in).
3. **Install App** to the workspace and copy the **Bot User OAuth Token** (`xoxb-`).
4. **Basic Information > App-Level Tokens > Generate**, scope `connections:write`, and copy it (`xapp-`).
5. As the owner, with `tico` [signed in to this server](cli.md#which-company-profiles), save both tokens from a file
   only you can read, then delete the file. The first line makes it; put your tokens in before the second:

   ```sh
   (umask 077; echo '{"bot_token": "xoxb-...", "app_token": "xapp-..."}' > slack-tokens.json)
   tico api PUT slack/tokens --file slack-tokens.json && rm slack-tokens.json
   ```

   They are stored encrypted in Tico's database and never shown again. Do not put them in `.env`.

**A company Tico hosts on a cloud cell** has no `.env` of its own to edit, so skip step 1: the cell's operator turns
the gateway on for that company with `python3 -m setup cell set-slack --company <slug> on` ([cell.md](cell.md#the-slack-gateway)),
and it stays on through updates. Until then Slack's row in Apps says the tokens are saved and the service is not running.

Within a minute Slack in **Library > Apps** and on the Health page (Settings > Status > Health > Details) says **Connected**. The first connection pins the workspace
the tokens belong to; to pin it in advance, set `SLACK_TEAM_ID` in `.env`. To change workspace, disconnect
(`tico api POST slack/disconnect`) and save the new tokens. Invite Tico to a channel with `/invite @Tico`.

**An app created before a scope was added** (the latest are `links:read` and `links:write`, which show a preview under
a pasted link to a task; before them `files:read`, which lets bots open screenshots and other files people share in
Slack): on the app's **App Manifest** page paste the current manifest over the old one (the one `tico api GET slack/manifest`
prints has this server's host in `unfurl_domains`), then **Install App > Reinstall to Workspace**, and save the new Bot User
OAuth Token (step 5 above). Until then the gateway's log names the missing scope, task links get no preview, and a
bot that tries to open a file is told the app needs `files:read`.

## Choose the channels bots use

Tico, invited to a channel, stores what is said there. Which bots read it, and whether bots may post in it, is a
list in Tico's database, not a file:

- **With `tico`** (an owner or an admin). `tico slack channel add '#customer_success' --reader support`,
  `tico slack channel list`, `tico slack channel remove '#customer_success' [--reader BOT]`. The channel is its name or
  its id; bots may post unless you add `--no-post`, and `--note` says what it is for. A channel listed by name gets its
  id from Slack once Tico is in it.
- **By asking Agent Ops.** "Let the support bot read #customer_success": Agent Ops adds it as the person who asked,
  so a member is told who to ask. The MCP tools are `tico_slack_channel_add`, `_list` and `_remove`.

A connected channel defaults to a two-way (read-write) thread, including Slack threads (sub-threads in Tico):
messages and thread replies flow both ways, any listed bot readers follow the thread and get what is new about once
an hour ([slack-gateway.md](slack-gateway.md)), and people can subscribe to the channel in Inbox Sources and reply
back to Slack. Pass `read_only: true` (`--read-only`) to keep a channel read-only (nothing goes back to Slack).
A channel already linked both ways keeps its link,
and its readers follow that thread. A bot's own `history` reads through `connectors/slack.py` follow the same
list and its `tools:` entry, checked by Tico and answered by the gateway. Channels shared outside the workspace
(Slack Connect) or containing guests are always refused, whatever the list says.

A bot's `service: slack` entry can instead read every channel the gateway can see: `channels: all`, or `channels: "*"`
(quoted, since a bare `*` is YAML syntax). Its history and file reads then need no list entry, and Slack Connect
channels are still refused. A channel named all is written `#all`. `all` widens reads only: a post still needs its
channel on the list with posting on.

A `service: slack` entry with no `can` may read and post. Write `can: [read]` to keep the bot read-only. Posting
also needs the channel on the list with posting on, whatever the entry says.

## Link a channel to a thread

A channel can be linked to a Tico thread, and the two carry each other's messages.

- A **public** channel links to a **company** thread; a **private** channel links to a **members** thread. Only the
  root of a thread links.
- Slack Connect channels (shared outside the workspace), guests, and users from another workspace are refused.
  Other Slack bots/apps, deactivated users, and internal workspace teammates not yet on Tico's roster are allowed;
  on a manually linked existing thread, every mapped roster member of the channel must be able to read the thread.
- An owner or an admin asks for the link with `POST /api/v2/slack/links` (`thread_id`, `channel`, `history`), or
  connects a channel with `tico slack channel add` (`POST /api/v2/slack/channels`, which defaults to two-way). The
  gateway checks it on its next pass and activates or refuses it. The API never holds Slack's tokens.
- A message said in the channel is written in the thread as the roster person who said it (other apps' posts and
  non-roster internal teammates' posts are carried in under their Slack name). A message written in the thread
  goes to the channel as the Tico app, with "*Name* · via Tico" first. Edits and deletes follow. A Slack thread
  reply maps to a Tico sub-thread both ways; a sub-thread two levels down is flattened into its root's Slack thread
  with a `↳ title` line.
- A message a screening rule holds (a Block), or that breaks an org rule in force, is not written, and its author gets a
  private note. Edits of a held message are held too. A rule's owner or editor can send it anyway; it is then written as
  its author.
- If the channel becomes a Slack Connect channel, gains a guest or outside-workspace member, or the thread narrows,
  the link is suspended and one Needs-you item asks an owner to look. Nothing moves until the link is checked again
  (`POST /api/v2/slack/links/{id}/resume`). A message that arrives while the link is suspended is kept, and posted in
  order when the link resumes.
- An explicit read-only link (`read_only: true`) carries messages into a members thread and sends nothing back to
  Slack. It ends with its last reader.
- Unlinking (`DELETE /api/v2/slack/links/{id}`) stops both ways at once: the channel stops being one of the thread's
  readers, and anything not yet sent is not sent.
- Slack senders are looked up once an hour, not once a message. A repeated edit event (Slack retries) is one revision,
  and an edit to the same text is not a revision.
- History is opt-in (`history: true`): the last 30 days, up to 5,000 messages, from members who map to roster people.
  Nothing wakes a bot for it.

An owner or an admin links a thread with `tico thread link-slack
<thread> [<channel>]` (without a channel it lists the thread's links and their state; `--off` unlinks), the `tico_thread_link_slack` tool (MCP), or the API. Resume is `tico thread slack-resume <link-id>`. `GET /api/v2/slack/links` reads a page
at a time (`limit`, `cursor`; follow `next_cursor`).

## What humans can do

- DM Tico to ask for anything; the router picks the right bot, or asks one clarifying question.
- Ask Agent Ops for a change in a DM: it acts with your rights, as in your Tico DM. A request in a channel or thread
  only gets an answer; Agent Ops changes nothing for you from there.
- `@Tico` in a channel; mention it again in the thread to continue.
- Reply in a thread a bot already talks in; no mention needed.
- Only humans on the roster (Settings > People) whose Slack email matches can wake a bot. Guests and Slack Connect
  channels are refused.

## Troubleshooting

| Slack in Library > Apps or the Health page (Settings > Status > Health > Details) says | Do this |
|---|---|
| Tokens saved, waiting | The service is not running: `slack` is missing from `COMPOSE_PROFILES`, or run `docker compose logs slack`. |
| `invalid_auth` | The bot token is wrong or was revoked; reinstall the app and save the new token (step 5 above). |
| Socket Mode did not connect | The app-level token is wrong or lacks `connections:write`, or Socket Mode is off (the manifest turns it on). |
| Missing scopes in `docker compose logs slack` | Paste the current manifest over the app's, then reinstall it. |
| No reply in a channel | Tico must be invited to it, and the sender must be on the roster. |
| A bot's Slack history says it does not declare Slack access or lacks `read` | Add `service: slack` to the bot's `tools:` in `bot.yaml`. With no `can` it may read and post; if `can:` is set, it must list `read`. |
| A bot's Slack post says it may not post | Remove `can:` from its Slack entry, or add `post` to it; the channel must also be on the list with posting on. |
| A bot's Slack history says it may not read the channel | Add the channel to the bot's Slack `channels:` or add the bot as a reader with `tico slack channel add`. |
| Slack history says to invite @Tico | Check the channel name or ID and use `/invite @Tico` in the channel. |
| Replies show as "Tico", not the bot | The `chat:write.customize` scope is missing; update the manifest and reinstall. |

Kill switch: remove `slack` from `COMPOSE_PROFILES` and run `docker compose up -d --remove-orphans`.
The server, its data and the saved tokens are untouched.

## Bot messages

A bot's message to you is also copied into your Tico DM in Slack, including the report a bot writes
at the end of a run. Under **Profile → Notifications**, turn off **Bot messages in Slack** to keep every
bot's messages in Tico, or mute only some bots in the **Muted** row under it. Through the API, send
`{"notify_slack_bot_messages": false}` or `{"slack_muted_bots": ["<bot>", ...]}` (the whole list) to
`POST /api/v2/humans/<id>`.

While you are talking to a bot in Slack, it still answers there: when your latest message in that
DM came from Slack within the last day, the bot's messages in it go to Slack.
