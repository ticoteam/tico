# Tico AI Gateway

The Tico AI Gateway is Tico's own model service. With a gateway key from Tico, your bots can run on a **pick**: a
level (X-Low, Low, Medium, High or X-High), Fast or not, and a version. Decide asks the Gateway with the same key. You
connect it once in **Settings → Providers → Tico Gateway**. Each agent's **Model** controls show the available picks.
How runs reach the Gateway, for developers, is in
[Harnesses](harnesses.md#the-tico-ai-gateway).

## The picks

A pick is a name, not a model: Tico can change what runs underneath it.

| Level | Version 1.0 runs | Fast runs | For |
|---|---|---|---|
| X-Low | DeepSeek V4 Flash · $0.14 / $0.27 per 1M | MiniMax M3.1 Flash · $0.30 / $1.05 | Bulk sorting, tagging, short checks |
| Low | Claude Haiku 5.5 · $0.15 / $0.75 | DeepSeek V4.1 Flash · $0.45 / $1.80 | Triage, short replies, routine checks |
| Medium | Claude Sonnet 5.5 · $2.50 / $12.50 | Claude Opus 5.5 in fast mode · $10 / $50 | Writing, analysis, most turns |
| High | Claude Opus 5.5 · $5 / $25 | Claude Opus 5.5 in fast mode · $10 / $50 | Hard problems, long plans, careful work |
| X-High | Claude Fable 5.1 · $12.50 / $62.50 | Claude Fable 5.1 (no fast mode yet) · $12.50 / $62.50 | The hardest problems |

Prices are input and output, USD per 1M tokens. A Low request whose prompt is over 100,000 tokens costs the whole request
at $0.75 input, $0.075 cached input and $3.75 output, and **Usage** estimates it that way.

Images a bot sends go to the models that read them: Low, Medium, High and X-High, and their Fast picks except Low Fast.
X-Low and X-Low Fast read text only.

The ids are `tico-<level>` with `-fast` for Fast: `tico-medium`, `tico-xhigh-fast`. That id always means the tier's
**current version**. Add the version to pin it: `tico-medium-1.0` keeps its model and price when a newer version ships.
Settings pins the current version by default and also offers older versions and **Auto (always latest)**. Tico publishes
the list at `GET <gateway url>/catalog` (schema 2); the server asks for it at most once an hour while the Gateway is
connected, ignores an answer it cannot read, and otherwise uses the list shipped with its release.

Ids from before this lineup (with a department, such as Sales or Engineering, or the first lineup's Cheap, Mid and
Power) were rewritten once to the level they ran at when the server updated, and an id like that from an older install
still runs as that level.

## Choose how bots get their models

The company's models choice decides whether bots can use the Gateway while their computers wait for a sign-in
(`backend/models_preset.py`). To let one computer's bots use the Gateway when their plans run out, whatever the choice,
open the computer in **Settings → Computers** and use **Fall back to Tico Gateway** ([Computers](computers.md#subscriptions)).

The four choices:

- **Your Claude and ChatGPT subscriptions, plus Tico Gateway** (`subscriptions-gateway`). Bots do their main work on your Claude
  and ChatGPT subscriptions. Personal plans are fine. Sign in with your own Claude and ChatGPT accounts in
  **Settings → Providers**, and don't share one login across your team. Until you sign in, bots run on Tico Medium 1.0
  through the Gateway, and they move to your subscriptions on their next turn once you do, with no restart. When a
  plan runs out, the bot finishes on the Gateway, after any other provider signed in on its computer. Decide and
  update drafts run on the Gateway.
- **Your Claude and ChatGPT subscriptions only** (`subscriptions`, recommended). Bots wait until a Claude or ChatGPT
  account is signed in on their computer, and never spend the gateway key unless you pick a Tico model for them. Decide,
  search and Tico's other Gateway services still run on the Gateway when it is connected.
- **Tico Gateway only** (`gateway`). Bots run on the Tico models you pick for them. A bot whose plan runs out finishes on the
  Gateway too.
- **Your company's plans or API keys** (`own-keys`). Bring your own: sign in or add API keys in **Settings →
  Providers**. As with subscriptions only, the gateway key is spent only for a bot you put on a Tico model.

The installer's recommended setup (`install.sh --recommended`, [Recommended setup](install.md#recommended-setup))
writes subscriptions only (`TICO_MODELS_PRESET=subscriptions`, read on the server's first start),
and connects the Gateway too when the install was given an invite ([Connected automatically](#connected-automatically)).
Any other install starts with no choice, which keeps the rules from before the choices existed. The web app has no
picker for it: the owner changes it with `PUT /api/v2/providers` and `preset` set to one of the four ids, or
`tico_settings_set` on `models.providers`.

While a subscriptions choice waits for a sign-in, the owner sees one **Needs you** item, "Sign in to Claude and
ChatGPT, or add API keys", with **Open Settings → Computers**. It goes away by itself once both are signed in on a
computer. Gateway work runs only on a computer that runs bots as their own user (Tico's Docker runner, see
[below](#pick-a-tico-model-for-a-bot)) or on a Tico cloud machine (docs/cloud-machines.md). When no computer here can, the item also says "This computer can't run Gateway
work without the Docker runner; sign in to Claude and ChatGPT or add API keys", and bots wait for a sign-in instead of
running on the Gateway. They never fail for it. The missing sign-in is the only thing the Gateway stands in for: a bot
whose checkout is missing, whose settings differ from the server's, or whose computer doesn't have pi waits as before,
and Health says which.

Each run the Gateway takes this way is marked as run on it (Runs shows the `pi` fallback mark), and Health's **What bots
run on** says which bots ran on something other than what they are set to, for example "Reviewer 2 is set to Codex
(gpt-6-luna) and runs on Tico Medium: its computer has no Codex subscription", or one line when every bot that ran did.
Two bots set to different models for independent work, such as two reviewers, are the same model until then.

When a used-up login has its bots on the Gateway, **Settings → Status → Health** says so in one line, for example "Team box's
Claude login is used up. Agents are on Tico Gateway until it resets." When the bot's computer can't run Gateway work,
Health says the bot stopped and what to do: sign in another login, or add a Docker runner. When the gateway key reaches
its monthly cap, the Gateway work stops and Health says **Gateway cap reached** ([What the card says](#what-the-card-says)).

## Connect the Gateway

Only the owner can do this.

1. Open **Settings → Providers → Tico Gateway** and select **Change** on the **Gateway key** row.
2. Paste the key Tico gave you in **Key**.
3. Leave **Address** empty to use the default, `https://updates.tico.team/v1/gateway`. Enter another only if Tico gave
   you one; it starts with `https://` (plain `http://` only for `localhost`). A URL set in the server's environment
   (`TICO_GATEWAY_URL`) follows the same rule, or the key is not sent and the card says **Not working**.
4. Press **Save**. The key field clears and the row shows a short preview of the saved key.

To update the address and keep the saved key, leave **Key** empty when you save. If the server sets the key through
`TICO_GATEWAY_KEY`, change it where the server is configured.

### Connected automatically

When Tico invites your company, the install command carries an invite code (`TICO_GATEWAY_INVITE`). The server then
gets its own gateway key from Tico when it starts, with nothing to paste, and the card says **Tico AI Gateway: connected
automatically**. Nobody types or sees the code or the key. The server replaces the key with a new one every 30 days by
itself. The invite is only needed for this first sign-up: after it, the server keeps its key with no invite in the
environment.

### Connect a self-run server through your Tico company

A self-run server can get its Gateway key through its company on [app.tico.dev](https://app.tico.dev/), without an invite code or a pasted key.
Sign in directly as an owner or admin to link the server:

1. Get a server code from your company on app.tico.dev.
2. Open **Settings → General → Tico company** in your Tico.
3. Paste the code into **Server code** and press **Preview**.
4. Check the company name, then press **Connect**.

![Synthetic example of the Tico company card with a masked server code, company preview, and Connect button.](images/company-gateway-preview.png)

*Synthetic example of the preview step. No server was connected.*

The card shows your company and its credit. For example, connecting to Acme shows **Acme** and that company's balance.
With automatic connection enabled, the server asks for a Gateway key immediately, then retries hourly while it has none.
Gateway use spends that company's credit.
If linking fails, check the error beside the form. Tico must be able to reach your server's
[connection proof](install.md#cloudflare-tunnel). If the Gateway remains disconnected, check **Settings → Status → Health**.
The company Gateway endpoint also needs to be available at Tico HQ.

An existing key stays in use when you link the server. A pasted or environment key takes precedence over automatic enrollment.
To unlink the server, press **Disconnect** on the **Tico company** card and confirm.
Disconnecting the company removes a key obtained through that link; a pasted key stays.
Reconnecting lets the same install ask for its company key again.
The server also reports its version daily and within an hour after an update, when HQ is reachable.

### Automatic key maintenance

When the key rotates, a running bot keeps its previous key for up to 24 hours, with the same install spending cap.
Turning the install off still stops all its keys immediately. A run that could exceed that grace is limited to just
under 24 hours, including any fallback; its run details explain the shorter limit.

- A key you paste on the card, or one the server's environment sets, wins over the automatic key.
- Disconnecting the linked company from **Settings → General → Tico company** removes its automatic key.
- If Tico turns the Gateway off for your install, Health says "Tico AI Gateway was turned off for this install by
  Tico. Contact support." Decide and bots on Tico models stop, and the server stops asking for a key.
- If the invite code doesn't work (expired, used by all the installs it allows, or canceled), Health says so. Ask
  Tico Team for a new code and run the install command again with it, or paste a gateway key on the card.

The Gateway counts each call against the install, its key, the model and the bot. It gets an id for the bot that only
your server can make, never the bot's name.

## Changing where an integration sends

A saved Gateway key goes only to the **Address** it was saved with. Before you change that address to another service,
Tico asks what to do with the key. It asks when the new address differs in scheme (`https` or `http`), host or port.
Going back to the default, `https://updates.tico.team/v1/gateway`, counts as a change too. Changing the key alone does not
ask.

The question shows the old and new scheme, host and port, and the name of the saved key. It never shows the key. Pick one:

- **Keep and send to the new address**: the saved key goes to the new address. Models and **Connect automatically** stay on.
- **Clear and re-enter**: the key is removed and the new address is saved in the same step. Models and **Connect
  automatically** turn off, and Tico sends no check. Paste a key for the new address to turn them back on.
- **Cancel**: nothing is saved. The old address and key stay.

Only the owner can change the Gateway, so the owner decides. If Agent Ops makes the change for you, it asks in a Confirm card
in your Agent Ops chat, and only you can tap it.

Each move is recorded once in Tico's audit log as `integration.destination_changed`: who made it and when, the old and
new scheme, host and port, and whether the key was kept or cleared. The key never appears in it. Settings > Status > History does
not list it.

## Pick a Tico model for a bot

While the Gateway is connected, open the affected agent's **Settings → Model**. Choose a Tico model from the available
picks and select **Apply**. See [Harness, model, effort and fallback](creating-bots.md#7-harness-model-effort-and-fallback).

A bot on the Gateway with no model of its own, for example one that waits for a sign-in, runs on Medium at the current
version. A template can start a bot on another level: its `bot.yaml` may hold
`gateway: {level: low, fast: true}` (level `xlow`, `low`, `medium`, `high` or `xhigh`) ([Creating bots](creating-bots.md#7-harness-model-effort-and-fallback)).

Decide, rule checks, pipeline judges, automation Decide steps, and Slack routing use the current decision model on
`tico-decide-low`. A server can also use its own TypeSafe key as a fallback, and a server with neither can use a
[model of its own](configuration.md) (`TICO_DECIDE_PROVIDER`). Skill screening uses Decide High,
or on a server with no Gateway the team's own language model ([Skills](skills.md#screening)).

Before promoting a new Decide Low version, run the repository's labeled comparison with the current version pinned.
Dispatch **Decide Low evaluation** from `main` with the deployed pin and candidate. The workflow uses the existing
`TICO_GATEWAY_KEY` and a scoped `DECIDE_EVAL_OPENROUTER_KEY` repository secret. To invoke the same comparison in another
CI environment, set `TICO_GATEWAY_KEY` and `OPENROUTER_API_KEY` and run:

```sh
python -m evals.pipeline_judge.run --models "$CURRENT_DECIDE_PIN" \
  --candidate "$DATED_OPENROUTER_ID" --endpoint "$PAID_ENDPOINT_SLUG" --out decide-results
```

Use the paid endpoint and dated model ID from the HQ proposal. The comparison exercises the shipped pipeline
thresholds and the support and reply question sets. The JSON report includes case outcomes, error counts, cost, and
latency for both models. Keep the report with the promotion PR and review any changed verdicts or threshold needs
before changing the default.

No bot ever holds the gateway key. For a bot on a Tico model, or with a Tico model as its own fallback, the computer
running it fetches the key and passes the bot's model calls on to the Gateway. The bot gets a pass that works only for
that run and only for model calls. That is why Tico models need a computer that runs bots as their own user: Tico's
Docker runner does, and says so when it checks in. So does a Tico cloud machine, where all of one company's bots run as
one user: there a Gateway turn gets the same pass with no separate user (docs/cloud-machines.md). On the current Docker runner, every Tico model turn (including
a fallback to a Tico model) gets a separate OS user from a pool of 64. Other bots cannot read its live environment,
open file descriptors or private temporary files, or use its Gateway connection, and it can enter only the checkouts
its turn runs in. Workspace files remain shared through the bot group; subscription sign-ins and turns on other providers keep their existing boundary. At turn
end the connection is revoked, remaining processes are killed and temporary files are cleaned before the user is
reused. If all 64 users are busy, a new Gateway turn waits, before it starts, until one is free. Update the image as well as the runner binary;
an older image without the user pool cannot start a Gateway turn. On a computer that says it runs bots as itself (a Mac), the model
list marks the Tico models **not on this computer** and Tico doesn't save one for a bot there: the reason says
"<computer> can't run Tico Gateway work (it needs Tico's Docker runner)". A runner from before it said either way is
treated the same, with "<computer> hasn't said it can run Tico Gateway work": update its runner. A bot already on a
Tico model there doesn't start and doesn't fail: its work waits in the queue, and Health says why, until you pick
another model, move the bot or update the runner. A Tico fallback is left out there: the bot's own model's outcome
stands.

If a runner refuses a Tico turn anyway (it said it runs bots as their own user, but can't when the turn starts), the
bot stops once with "Tico models need a runner that runs bots as their own user (Tico's Docker runner). This computer
can't, so pick another model or move the bot", and the run is saved for later rather than tried again. The bot's
status and **Needs you** say so.

## What the card says

Tico checks the key when you save it, when the owner opens Providers (at most once a minute), and every hour.
**Settings → Status → Health** shows Gateway warnings to the owner and links back to Providers.

| The card says | What it means | What to do |
|---|---|---|
| **Connected** | The key works. | Nothing. |
| "This key has used 80% of its monthly Gateway cap. Bots stop at 100% until next month." | The key is near its monthly cap. The number is the share used. | Nothing yet, or ask Tico for a higher cap. |
| **Gateway cap reached** | The key has used its monthly cap. Bots on Tico models stop until next month, or until Tico raises the cap. | Wait for the next month (UTC), or ask Tico to raise the cap. |
| **Not working**: key not recognised | The Gateway doesn't accept the key: it was revoked, or it was mistyped. | Check you pasted the whole key, or ask Tico for a new one and save it. |
| **Not ready** | The Gateway at that URL doesn't serve Tico models yet. | Check the Gateway **Address**, or wait until Tico turns the models on. |
| "Not checked: the Gateway did not answer." | The Gateway was unreachable. This says nothing about the key. | Nothing. Bots keep trying; check again later. |

## When the Gateway refuses a bot's run

The bot's status says why, in plain words, and the run waits or is saved for later. The same holds when a Tico model ran as the bot's own fallback.
The Gateway is one login for the whole company, as a provider login is for its computer ([How it works](how-it-works.md)): its cap, a rate limit, a pause for want of credit or an outage holds every Tico run, not only the bot that met it. A bot whose own model is not a Tico model runs on it meanwhile, and when the wait ends one run tries the Gateway before the rest:

| The bot's status says | What happens to the run |
|---|---|
| **Gateway cap reached** | Waits until the next month (UTC). |
| The Tico AI Gateway key is not working | Waits for a new key in **Settings → Providers**. |
| Tico models are paused: this company is out of credit | The company's credit is at its minimum ([Credit and the minimum balance](#credit-and-the-minimum-balance)). The bot runs on its other models meanwhile and tries Tico models again after a minute. The Gateway can take up to five minutes to refresh its balance after credit is added. |
| Tico AI Gateway rate limited | Retries after the Gateway's requested wait, for the key's minute rate window or an address block. When the bot's other model finished the turn, the bot tries Tico models again after a minute. Update the server and its computers to use that wait; older computers without it wait at least an hour. |
| The Tico AI Gateway doesn't offer this model | Saved for later. Choose another in the agent's **Model** controls. |
| The Tico AI Gateway refused the request as sent, with the Gateway's reason | Saved for later, not retried. |
| No Tico route for this request | Saved for later, not retried. |
| The Tico AI Gateway doesn't serve Tico models at its URL yet | Saved for later. Check the Gateway **Address** in **Settings → Providers**. |
| Tico AI Gateway is unavailable, try again | Back in the queue if nothing ran yet: tried up to three times, waiting a minute, then two. After the third try, or if the run had already acted, saved for later. |

If the Gateway cuts a reply off after the bot started answering, the bot posts what it had written, with a note
saying the Tico AI Gateway cut the reply off.

## Settings → Providers → Tico Gateway

The **Gateway key** row lets the owner change the key and address. **Limits** opens the company usage limits.
The old **Settings → Gateway** address (`#/settings/gateway`) opens Providers.

Services today: **Decide** (live), **Inbox** email addresses (live) and numbers (on request), **Search**, **Fetch**,
**Images**, **SVG**, **Video**, **Marketing data**, **Signals**, **Digest**, **Transcribe** (live: $0.33 per audio hour for recordings, $0.15 on Recordings 1.1, $0.30 per audio hour for live text), **Mail** and **Voice** (live), with
US **Maps** and sending letters next, and sending email and enrichment later.
A choice question (which of your labels fits) is a Decide question. Bots and agents read
the same list with the `tico_gateway_catalog` tool and search the web with `tico_gateway_search` (`tico gateway catalog [query]`,
`tico gateway search QUERY`, `tico gateway fetch URL`, `tico gateway digest --items-file FILE`, the `tico_gateway_digest` tool, which groups many items into a summary at Low prices; Signals watch pages and releases for changes); search is billed like Low tokens plus $0.00875 per answered search, from the same cap. `tico_gateway_fetch` reads a page or PDF by URL, billed like Low tokens plus $0.00125 per page. The
skill is `skills/gateway/SKILL.md`.

## API keys

To use the Gateway from other tools (your own code, Claude Code, Codex, curl), make an API key on
[app.tico.dev/gateway](https://app.tico.dev/gateway#api-keys).
Each key has a name and a monthly cap in dollars billed ($1 to $100, $20 by default), and its use bills to the company's
credit like its bots' use. The company's owners and admins on app.tico.dev make and revoke keys once the company has
prepaid credit. The key is shown once.

An API key calls only the model and service endpoints: chat, models, decisions, search, fetch, images, videos, audio, markets,
MCP and key. It can't reach billing, servers, computers, mail, webhooks, files or anything else of the company's.

Bots don't need an API key: they use the install's Gateway key.

OpenAI SDK:

```python
from openai import OpenAI

client = OpenAI(base_url="https://updates.tico.team/v1/gateway", api_key="<key>")
reply = client.chat.completions.create(model="tico-medium",
                                       messages=[{"role": "user", "content": "Hello"}])
```

Claude Code (the Gateway's tools over MCP):

```sh
claude mcp add --transport http tico https://updates.tico.team/v1/gateway/mcp --header "Authorization: Bearer <key>"
```

Search with curl:

```sh
curl https://updates.tico.team/v1/gateway/search -H "Authorization: Bearer <key>" \
  -H "Content-Type: application/json" -d '{"query": "Tico AI Gateway", "max_results": 5}'
```

## Images

`tico gateway image PROMPT --out PATH` makes an image through the Gateway and saves it. Pick the model with `--model`:

- **low** (the default): fast, and keeps people and places from `--ref` images (up to 4, PNG, JPEG or WebP, 2 MiB each).
  Good for quick pictures and drafts.
- **high** (the best the Gateway has; use it for finals, storyboards, characters and anything customers see): `--category photo` (the default), `graphic` (best for text and layout) or `character` (keeps a person or
  character from the `--ref` files).
- **svg**: a vector image, scalable without loss, saved as `.svg`. `--quality standard` (the default) or `pro`. It takes no
  `--ref` and no `--size`. HQ strips scripts and event handlers from the SVG before it
  reaches the computer, and anything in the app that shows an SVG does it as a picture (`<img>`), never inline.

`--size WxH` asks for the nearest aspect ratio (not for svg), `--count N` makes up to 4 images. The first image is saved to
`PATH`, the others beside it as `name-2.png`, `name-3.png`. Each image gets a sidecar `PATH.json` with its prompt, model,
category or quality, cost, the reference names and their sha256. An existing file is never overwritten. A call with
`--category` and no `--model` keeps the older door's choice (`storyboard`, `photo`, `character` or `graphic`).

Each image is billed at what the image model costs plus 25%, from the same cap as the other Gateway services; the price
varies with the model and size, so it is not one number. The catalog lists the services (`tico gateway catalog images`
and `tico gateway catalog svg`). Bots use the same thing with the `tico_gateway_image` tool, which runs on the computer and
answers the saved paths, never the image bytes.

## Videos

`tico gateway video PROMPT` starts a short video, with two models chosen by `--model`:

- **`medium` (default, Muse Video 2):** 4 to 30 seconds (8 by default), 720p, `16:9` (default), `9:16`, `1:1`, `4:3`,
  `3:4` or `21:9`, with sound unless `--no-audio`. Pass up to 4 optional reference images with repeated `--ref FILE`
  (PNG, JPEG or WebP, up to 2 MiB each) to guide look and subject.
- **`high` (Gemini Omni 1.2 Flash):** 3 to 15 seconds (8 by default), `360p`, `720p` (default), `1080p` or `4k`,
  `16:9` or `9:16`, with sound unless `--no-audio`. Pass optional `--first-frame` and `--last-frame` (PNG or JPEG, up to
  2 MiB each) to anchor the start or end frame.

`--shot NAME` names the shot (by default, the prompt's first words). It answers a job id at once. A video takes minutes, so the command does not wait: check it with
`tico gateway video-status ID --out PATH.mp4`. While the job runs the answer says so and nothing is saved; once it is done
the MP4 is saved to `PATH.mp4` (never overwritten) with a sidecar `PATH.mp4.json`, and the answer gives its seconds and cost.
The Gateway keeps no video: save it when it is done, as the status command does. A video that fails costs nothing;
one still open after 15 minutes is given up and charged its hold, since the provider may still finish it. Only the key
that started a job can read it.

One charge per shot: before a video is sent, the server writes down its shot (who asks, the card's stage visit, the
input and the shot name) and sends that key to the Gateway as the Idempotency-Key. Asking for the same shot again answers
the same job without a second call, even when the Gateway or the budget would refuse a new one. Only a certain refusal,
judged by status and code (a 4xx, `503 unconfigured`, `502 auth`, `502 http`), lets a shot be sent again. When the
outcome is unknown (no answer, a timeout, any other 5xx, a restart mid-call; a shot a restart left unanswered is marked
unknown within minutes) the shot is never sent again: the request is refused with `reconcile_shot`, and its `shots`
name every unknown shot of the card by key and name. The card itself waits on its person: "Reconcile 1 shot", in their
Needs you and status line, until they check Gateway usage and mark the shots reconciled on the card (or
`tico gateway reconcile TASK --shot KEY` in their own shell); an agent never may. A reconciled shot is never sent again; the agent names a new shot to
render it again, and never renders an unknown one again under another name to get around it. A request with no shot name outside a task is keyed to its own Idempotency-Key (one without is refused),
and a retry under the same key is the same shot, on the card and visit it was first asked on, even after the task moved
on; the same key with another video or shot name is a 409 `idempotency_conflict`.

Bots use the same two things with the `tico_gateway_video` and `tico_gateway_video_status` tools. The video is priced per
second at what the video model costs plus 25% (`tico gateway catalog video`), held when the job starts and charged when it
ends, from the same cap as the other Gateway services.

When the Finance budget for Video production refuses at its limit and is used up for whoever asks (a bot or a person,
by the team they are in), new images and videos are refused with `video_budget_reached` until the budget is raised or its
period ends.

## Data lookups

| Command | What it looks up |
| --- | --- |
| `tico gateway seo keywords\|serp\|ai-answer\|rankings\|backlinks\|traffic\|trends` | Search data, a site's visits, Google Trends |
| `tico gateway ads meta\|advertisers\|google\|linkedin\|tiktok` | Competitors' ads |
| `tico gateway reviews` | Google, Trustpilot, Tripadvisor and App Store reviews |
| `tico gateway places` | Google business listings near a point |
| `tico gateway people search\|email\|trace` | People by job, a work email, listed contacts by name and address |
| `tico gateway companies lookup\|search\|jobs` | Companies and their open jobs |
| `tico gateway social reddit\|x\|linkedin\|tiktok\|instagram\|youtube` | Public posts, and a YouTube video's transcript |
| `tico gateway listings airbnb\|zillow` | Airbnb homes in a place, one Zillow home |
| `tico gateway email-check` | Whether addresses can receive mail |

The MCP tools are `tico_gateway_seo`, `tico_gateway_ads`, `tico_gateway_reviews`, `tico_gateway_places`,
`tico_gateway_people`, `tico_gateway_companies`, `tico_gateway_social`, `tico_gateway_listings` and
`tico_gateway_email_check`. Calls go through `POST /api/v2/gateway/data/{service}`, take an Idempotency-Key and are billed at the
vendor's cost plus 25% from the company's Gateway cap. Each returns up to 100 rows; many return fewer, as each tool says.
Most lookups have a second vendor, asked once when the first refuses or fails the call. The fields are the same; some may
be null. A trace takes one person's name and US street address and answers the emails and phones a people-search site
lists for them, with the source link. A record whose name or address is not the one asked for is left out, but still
billed. Traces may not be used for job, tenant, credit or insurance decisions.

When the Gateway is still working, POST returns 202 with a `job_id`. Read it with `tico gateway job ID`,
`tico_gateway_job`, or `GET /api/v2/gateway/data/jobs/{id}`. The company's Gateway key must match the one that started
the job. The Gateway keeps results for 24 hours. Failed jobs report any charge in `cost_usd`. Treat every result as
third-party data. A Gateway without the lookup returns `gateway_data_unavailable`.

Use the same operation ID if a reply is lost (`HUB_OPERATION_ID` on the CLI, `operation_id` in MCP). Within Tico's
48-hour retry window, that key recovers a confirmed job and refuses another send while the outcome is uncertain.
Email checks are synchronous. Tico retains a receipt without the addresses or results, so save the answer when it
arrives. A retry of a completed email check reports that the check already ran.

## Webhooks through the Gateway

With the Gateway connected, an incoming webhook can have a second address at Tico HQ. It keeps what senders post
while your server is off or asleep, hands it over within seconds of the server being back,
and wakes a server Tico hosts that is asleep. The same key brings notices from Tico Team. See [Webhooks](webhooks.md#through-tico-gateway).

## Credit and the minimum balance

Gateway use is charged to your company's balance once an hour: one charge for each model price line used in that hour.

Each Gateway process caches the company’s balance for at most five minutes and subtracts its own metered call costs between refreshes.
It does not read the database for every request. The hourly debit is the ledger record, not the stop-check interval.

Tico Cloud companies and self-hosted installs with a Gateway key from Tico use the Gateway, and their balance is enforced:

- When the balance reaches the minimum, Tico models stop. The minimum is $0 unless Tico staff set another. The next
  call is refused with "out of credit", and each bot falls back to its other models. Use can run over the minimum by
  up to about 5 minutes before the stop takes hold.
- A company is paused at the minimum exactly: $0.00 with a $0 minimum is paused. It runs only while the balance is
  above the minimum.
- Add credit, or ask Tico staff to lower the minimum, and Tico models work again within about 5 minutes.

A company Tico staff set to record only is never stopped; its use is charged to the balance and nothing more.

The stop sends no email by itself. The out-of-credit email is a separate feature, Credit notices.
