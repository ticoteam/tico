# Build your own frontend on Tico

Start here if your team wants its own web app on top of a running Tico: a customer portal, an internal tool, a
different look for the same data. Tico's server is an HTTP API, and a separate web app can sign your humans in and
use it from any address you allow. A working example that needs no build step is in
[`examples/custom-frontend/`](../examples/custom-frontend/); the full contract is in [api.md](api.md) and
[the v2 spec](api.md#the-contract).

In ten minutes you can have the example talking to your server:

1. On the Tico server, in `/opt/tico/.env`, allow the address your frontend runs on, then restart:

   ```
   TICO_CORS_ORIGINS=https://app.example.com,http://localhost:5173
   ```

   ```
   cd /opt/tico && docker compose up -d
   ```

   Use the exact origin (scheme, host, port; no path, no `*`). `http://localhost:5173` is for development
   on a laptop; drop it from a production server once the frontend is live.
2. In `examples/custom-frontend/config.js`, put your server's address: `window.TICO_URL = "https://tico.example.com";`
3. In that directory run `python3 -m http.server 5173` and open <http://localhost:5173>. Sign in with your work
   account. You see the team chart, a DM with a bot, tasks and what needs you.

The rest of this page is what the example does, and what you decide when you build your own.

## Contents

- [Options: how a frontend authenticates](#options)
- [Sign-in (option B)](#sign-in-option-b), the one to use for a separate address
- [Same origin (option A)](#same-origin-option-a) and [servers and scripts (option C)](#servers-and-scripts-option-c)
- [Key endpoints](#key-endpoints)
- [Live events](#live-events): replies as they stream, and every change to tasks, bots and Needs you
- [Errors](#errors)
- [Rate limits](#rate-limits)
- [Versioning and what is stable](#versioning)
- [Security notes](#security)
- [The example app](#the-example-app)

## Options

A human's browser session to Tico is a cookie, `__Host-tico_session` on an https server. That cookie is bound to
Tico's own host (`__Host-` forbids a `Domain`), and it is `SameSite=Lax`, so a browser sends it only to that host and,
for scripts, only from the same site. Three things follow, and they decide the options:

| Option | Works when | Credential | Notes |
|---|---|---|---|
| **A. Same origin** | Your frontend is served from Tico's own host, under a path such as `/app/` | The session cookie | Nothing to configure for CORS. Simplest and most secure, but your frontend and Tico share a host, so it is a reverse-proxy job ([below](#same-origin-option-a)). |
| **B. Separate origin** (recommended) | Your frontend has its own address: `app.example.com`, `localhost:5173`, a Vercel preview | A short-lived **bearer session**, earned through Tico's own sign-in with PKCE | One setting on the server (`TICO_CORS_ORIGINS`). Works from any origin, including `localhost` and other sites, where a `SameSite=Lax` cookie would not be sent. Not affected by CSRF. |
| **C. Server to server** | A backend, script or tool | A **personal API token** | Never for a browser. |

Why B is a bearer session and not "the cookie, with CORS": `localhost:5173` and `app.example.com` are different
*sites* from `tico.example.com` (or, for `localhost`, entirely different hosts), and a `Lax` cookie is not sent on a
cross-site `fetch`; making it `SameSite=None` would send Tico's cookie on every cross-site request and hand cross-site
forgery back a door that `Lax` closes. A bearer session is sent only by the code that holds it, so there is nothing
ambient to forge. A sibling subdomain (`app.example.com` calling `tico.example.com`) can in principle reuse the Tico
cookie with `fetch(..., {credentials: "include"})` once the human has signed in on Tico's own page, and the server
answers the CORS credential headers that needs; but the human has to visit Tico first and the cookie cannot be
obtained from your frontend. Use B.

## Sign-in (option B)

Requires the built-in sign-in (`TICO_AUTH_PROXY=oidc`, Google, Microsoft or any OpenID provider). Your frontend never
sees a password, a provider token or a client secret; the provider only ever redirects to Tico.

```
your app                       Tico                              identity provider
   | 1 GET /auth/login?next=<your page>&code_challenge=<S256>       |
   |------------------------->|  2 redirect ------------------------>|
   |                          |<---------------- 3 the human signs in, returns to /auth/callback
   |<-- 4 302 <your page>#tico_code=<one-time code> (60 s, once)      |
   | 5 POST /auth/token {code, code_verifier}                        |
   |------------------------->|                                       |
   |<-- 6 {"access_token": "tico_st_...", ...}                        |
   | 7 GET /api/v2/... with Authorization: Bearer tico_st_...         |
```

1. **Make a PKCE pair.** `code_verifier` is a random string of 43 to 128 characters from `A-Z a-z 0-9 - . _ ~`.
   `code_challenge` is `base64url(SHA-256(code_verifier))` without padding (43 characters). Keep the verifier
   (in `sessionStorage`, say).
2. **Send the browser to Tico:** `GET https://tico.example.com/auth/login?next=<your page URL>&code_challenge=<challenge>`.
   `next` is your page's absolute URL. Its origin must be exactly one of `TICO_CORS_ORIGINS`; a path and query are
   allowed, a `#fragment` is not. Anything else is refused with a page saying so (an open redirect is impossible: no
   other address is ever redirected to). Add `&fresh=1` to make the provider show its account chooser.
3. **The human signs in** at the provider. They must be on your Tico roster (or admitted by its allow list); otherwise
   Tico shows "You're not on the list" and no code is issued.
4. **Tico redirects to your page** with `#tico_code=<code>` in the fragment, so it appears in no server log. The code is
   good for 60 seconds and one use. Read it and remove it from the address bar at once (`history.replaceState`).
5. **Exchange it:** `POST /auth/token` with `{"code": "...", "code_verifier": "..."}`. Only a browser on the
   page's origin can do this (Tico checks the `Origin` header against the one that started the sign-in), and only with
   the verifier that matches the challenge. A wrong verifier or origin burns the code.
6. **You get a session:**

   ```json
   {"access_token": "tico_st_...", "token_type": "Bearer", "expires_in": 7776000, "idle_timeout": 2592000, "person": "ana"}
   ```

7. **Call the API** with `Authorization: Bearer <access_token>`. The session ends after 30 days without use or 90 days
   in all (the same as a browser session on Tico's own page). An expired or revoked session answers
   `401` with `{"error": {"code": "identity", "sign_in": "/auth/login"}}`: start again at step 1.
   Sign out with `POST /auth/token/revoke` (with the bearer), which ends it on the server at once.

Tico stores only a hash of the session. Removing a human from the roster ends their sessions.

The iPhone app uses the same flow with one fixed `next`, `tico://signin`, which no frontend can claim. Its code is
bound to the app rather than an origin, so `POST /auth/token` never accepts it (and a try there leaves it unspent); the
app's own web view spends it at `POST /auth/session` (with the header `Tico-Native-Sign-In: 1`, which no other site's
page can send) for that web view's session cookie. A sign-in that cannot finish returns to the app as `tico://signin#error=unavailable`,
`#error=not_on_roster` or `#error=failed`, never as a page, even when the ten-minute login window ran out. On the
server's own address (`TICO_PUBLIC_URL`, not an alias or the files address) `GET /healthz` says `"native_bridge": 1`
(and `"native_sign_in": true` with the built-in sign-in) so the app knows the server supports it.

On the wire, in a browser with `fetch`, that is:

```js
const res = await fetch("https://tico.example.com/api/v2/me", { headers: { Authorization: "Bearer " + token } });
```

The browser sends a CORS preflight first (`OPTIONS`) for the `Authorization` header, and for a write the
`Idempotency-Key` header; the server answers it for the origins in `TICO_CORS_ORIGINS` with
`Access-Control-Allow-Origin: <that origin>`, `Access-Control-Allow-Credentials: true`, the methods
`GET, POST, PATCH, PUT, DELETE, OPTIONS` and the headers `Authorization, Content-Type, Idempotency-Key, Last-Event-ID`.
Any other origin gets no CORS header at all, and the value is never `*`. With `TICO_CORS_ORIGINS` unset, none of this
exists: the server adds no CORS behavior.

Where to keep the token: in memory, or `sessionStorage` as the example does (it is gone when the tab closes and is not
shared with other tabs). Not in a cookie you set yourself, not in `localStorage`, and never in a URL. The token is what
a script injected into your page could steal, so keep your page free of injected script (see [security](#security)).

## Same origin (option A)

Put a reverse proxy in front that sends `/app/*` to your static files and everything else to Tico. Your page and the
API are then one origin: no CORS, no token, `fetch("/api/v2/me")` carries the cookie, and when it answers
`401` you send the browser to `/auth/login?next=/app/`. This is a sketch for the Docker install's Caddy (test it before
you rely on it): replace the caddy service's command in a `compose.override.yaml` next to `compose.yaml`,

```yaml
services:
  caddy:
    command: caddy run --config /etc/caddy/Caddyfile --adapter caddyfile
    volumes:
      - ./Caddyfile:/etc/caddy/Caddyfile:ro
      - ./frontend:/srv/frontend:ro
```

with a `Caddyfile` that keeps the domain from `.env` and adds the path:

```
tico.example.com {
	handle_path /app/* {
		root * /srv/frontend
		try_files {path} /index.html
		file_server
	}
	reverse_proxy server:8765
}
```

Your frontend's files go in `/opt/tico/frontend`. Cookie mode needs no `Authorization` header (drop it from the
example's `api()`), and writes from the same origin pass Tico's origin check. A frontend on a sibling *subdomain* is
option B, not A.

## Servers and scripts (option C)

A **personal API token** is a long random string that is the human who made it, for scripts and services:
`Authorization: Bearer tico_pt_...`. Make one signed in on Tico's own page, or with `POST /api/v2/me/tokens` from a
cookie session. Like every write, it needs an `Idempotency-Key` header (a new UUID per token):

```
POST /api/v2/me/tokens   {"label": "portal-backend", "expires_in_days": 90}
Idempotency-Key: 7f9c2e4a-0b1d-4c3e-9a8f-2d6b5e1c0a94
-> {"id": "...", "token": "tico_pt_...", "label": "portal-backend", "expires_at": "..."}
```

The token is shown once and only its hash is kept. `GET /api/v2/me/tokens` lists yours (without the tokens) and
`POST /api/v2/me/tokens/{id}/revoke` ends one at once. Know what you are creating:

- **There are no scopes.** A personal token acts with its human's own rights, including a member's.
  Members can create tokens by default; the owner can turn off member tokens in **Settings → People**.
  A token grants no extra rights and cannot create or revoke tokens. See
  [External agent permissions](connect-an-agent.md).
- It lasts 90 days unless you say otherwise, at most a year. Rotate before it expires. It ends when the human leaves
  the roster.
- **Never put one in a browser**, in a mobile app, or in frontend source code. Anything a browser holds, a human can read.
  If your frontend needs server-held credentials, run a small backend of your own (a "backend for frontend") that keeps
  the token in its environment, signs the human in itself, and calls Tico on their behalf.
- Keep it in a credential store, send it only over https, and give each tool its own labeled token so one can be
  revoked without the others.

A token in a `curl` on the server that made it:

```
curl -H "Authorization: Bearer $TICO_TOKEN" https://tico.example.com/api/v2/needs-you
```

## Key endpoints

All paths are under your server's address, and all need `Authorization: Bearer ...` except `/healthz` and the sign-in
routes. Every `POST` also needs an `Idempotency-Key` header. Answers below are trimmed to the fields a frontend uses;
[The v2 spec](api.md#the-contract) has the full list.

| Resource | Request | Answer |
|---|---|---|
| Who am I | `GET /api/v2/me` | `{"actor": "human:ana", "role": "owner", "email": "ana@example.com"}`. `role` is `owner` or `human`. |
| Sign out | `GET /api/v2/logout` (a browser navigation; no sign-in needed) | A `302` to where sign-in starts again, with the session's cookies cleared. |
| Tico Cloud access | `GET /api/v2/cloud-access` | `{"cloud": {"access": "open"\|"frozen"\|"locked", "reason", "plan", "billing_url", "days_left"}}`, `null` off Tico Cloud. While it is locked, other routes answer `402 locked` with the same object as `error.cloud`. |
| Team | `GET /api/v2/config` | `{"company_name", "app_name", "assistant_name", "public_url", "owner_email", "version", "update": {...}}` |
| Team chart | `GET /api/v2/org` | `{"people": [{"id", "name", "email", "title", "reports_to", "team": "marketing", "org_parent": "p:ana"}], "bots": [{"id", "display_name", "description", "reports_to", "team": "marketing", "department": "Marketing", "org_parent": "b:assistant", "status", "onboarding_state", "access": {"see", "read", "write"}}], "org_groups": [{"id", "name", "parent", "org_parent": "g:marketing"}]}`. `org_parent` is `p:<person>`, `b:<bot>`, `g:<group>` or `""` (top) and follows `reports_to`; to draw groups, put each human or bot in the group its `team` names and nest a group under its `parent` (the web app hangs a teammate under its manager only when the manager is in the same group). Only bots the caller can see are in it, and the ones under a hidden bot hang from the nearest thing above it that is shown; `?can=read` or `?can=write` keeps the bots they hold that level on. |
| Groups | `GET /api/v2/groups`; `POST /api/v2/groups` `{"name", "parent", "add": {"people": [], "bots": []}}`; `PATCH /api/v2/groups/{id}` `{"name", "parent", "add", "remove"}`; `DELETE /api/v2/groups/{id}` | `[{"id", "name", "parent", "people": ["cara"], "bots": ["seo"], "order"}]`; a write answers with the group. Owners and admins write; everyone reads (the bots they may see). A teammate is in one group: adding it to another takes it out of the first. `"parent": ""` moves a group to the top; a delete moves what is in it up to its parent. |
| Bots and status | `GET /api/v2/bots` | `[{"slug", "display_name", "state", "online": true, "queued": 0, "status": {"state", "focus"}, "owners": [...], "onboarding_state": "", "access": {"see": true, "read": true, "write": true}}]`. `state` is `active`, `paused`...; `onboarding_state` is `needs_setup` for a starter bot that Finish setup created and that has not yet been set up (it does nothing on its own until then), `onboarded` once it has, and empty for every other bot (draw a "Needs setup" mark on the first); `online` says whether its computer is connected. Only the bots the caller can see are listed, each with the caller's own `access`; a bot they may see but not read has no `status`, `online` or `queued`. `?can=read` or `?can=write` keeps the bots they hold that level on. Archived bots are left out (add `?include_archived=1` for an admin view that needs them). |
| One bot | `GET /api/v2/bots/{bot}` | `{"slug", "display_name", "description", "state", "reports_to", "reports_to_name", "owner_id", "owner_name", "team", "owners": [...], "onboarding_state", "template", "template_version", "access": {"see", "read", "write"}}` for anyone who can see it (`template` and `template_version` are set for a bot built from a template; the version is the release whose templates it came from); for anyone who can also read it: `"online"`, `"queued"`, `"status": {"state", "focus"}`, `"assignment"` and `"goals"` (the text set on its page). `404` for a bot the caller cannot see. This replaces the web app's own `GET /api/employees`, which is internal: build on this route and `GET /api/v2/bots`. |
| Mark a starter bot as set up | `POST /api/v2/bots/{bot}/onboarded` `{}` | `{"bot", "onboarding_state": "onboarded", "changed": true}`. The bot's own call (`tico bot setup-done`, MCP `tico_bot_setup_done`) once its setup is done, or its manager's; repeating it answers `"changed": false`. The bot stops being parked: its routines may run and its work is claimed. `409 bot_limit` for a human's bot when they already hold their limit of active bots (a parked bot does not count until now). To start a parked bot's setup, send it a message as the human: `POST /api/v2/chat/{bot}` `{"text": "Let's set you up."}`; while it is `needs_setup` only a human's message wakes it. A message from someone who manages the bot also switches its routines on. |
| A bot's routines | `GET /api/v2/bots/{bot}/routines` | `{"routines": [{"id", "bot", "key", "title", "cron", "on", "kind": "cron"\|"event", "timezone", "enabled", "active", "text", "last_fired_at", "next_due_at", "deleted_at"}]}`. Needs Read on the bot (`403 forbidden` otherwise, `404` if the caller cannot see it); `?include_deleted=true` adds removed ones. |
| Who can use a bot | `GET /api/v2/bots/{bot}/access` / `PUT` | `{"bot", "see": {"everyone": true, "people": [], "teams": [], "bots": []}, "read": {...}, "write": {...}, "revision", "you": {"see", "read", "write"}, "teams": [{"id", "name"}]}`. For the owner, bot administrators and the humans the bot reports up to; anyone else gets `403`. `PUT` takes `see`, `read`, `write` (each `{"everyone": true}` or lists of `people` ids, `teams` and `bots` slugs) and the `revision` you read; `409 version_conflict` if it moved. See [permissions.md](permissions.md). |
| What a bot's tasks run on | `POST /api/v2/bots/{bot}/task-model` `{"task_model": {"harness", "model", "effort", "compact_at"} or null, "expected_revision"}` | `{"bot", "task_model", "revision", "readiness", "warning"}`. Whoever may manage the bot; a missing model is the bot's own, null clears it. The bots listing carries `task_model` and `compact_at` on bots whose configuration the caller may read. |
| My DMs | `GET /api/v2/conversations?chat_with=ops` | `{"conversations": [{"id", "participants", "last_message_at"}]}`: my open chat with that bot, or its Home after its chats move there (none yet is an empty list). |
| Messages | `GET /api/v2/conversations/{id}/messages` | `{"messages": [{"id", "sender_id": "human:ana", "sender_name": "Ana", "recipient_id": "bot:ops", "recipient_name": "Ops", "body", "created_at", "refs", "run": {"job_id", "run_id", "state": "started_run"\|"added_to_run"}}], "actors": {...}, "has_more", "next_before"}`. Oldest first, up to 200; `?before=<next_before>` pages back. `run` says which run took a message and is absent until one has; a bot's reply carries `run` and `answers` too ([below](#which-run-took-a-message)). |
| Send to a bot | `POST /api/v2/chat/ops` `{"text": "Hello"}` | `{"conversation": {"id"}, "message": {"id", "body"}}`. Once the bot's chats have moved, it posts to the bot's Home, unless the sender may not read that Home; the Assistant, the Strategy Owner and bots synced from another app keep their DMs, and the Librarian's per-person docs chats are rooms of their own that do not move to a Home. Otherwise it opens the DM if needed. The reply arrives [live](#live-events). |
| Send in a thread | `POST /api/v2/conversations/{id}/messages` `{"text": "Again"}` | `{"message": {...}}` |
| A run's steps | `GET /api/v2/runs/{run_id}/steps?after=0&limit=100&output=compact` | `{"run_id", "bot", "conversation_id", "state", "started_at", "finished_at", "request_text", "final_text", "steps": [{"seq", "kind", "created_at", ...}], "next_after"}`: the run's steps in order, for a person who may read the run (`403` for a bot's token, `404` for a run you may not read). With `output=compact` (the default) a step is `{"compact": true, "bytes", "label", "status"}` without its contents (`label` on a starting tool call, `status` on a failed/interrupted tool call), except the reply's own words, which come whole with `payload`; `output=full` sends each step whole. A step over 64 KB is always compact, and a page stops at `limit` (1 to 200) steps or about 256 KB: pass `next_after` back as `after` until it is `null`. `request_text` (the prompt, at most 64 KB, with `request_text_clipped: true` past that) comes on the first page (`after=0`); `final_text`, the reply (at most 64 KB, with `final_text_clipped: true` past that), comes on that last page of a run that completed; a failed or stopped run has none. Read one step whole with `GET /api/v2/runs/{run_id}/steps/{seq}` (`{"output": {...}}`). While an org rule's check holds a bot's reply, its words and `final_text` are left out. |
| Catch up | `GET /api/v2/threads/catch-up`; `GET /api/v2/threads/catch-up/count` | Each thread with something new for you and each open Needs attention item, mentions and asks first, with its new messages; `count` is the badge. The count read alone answers `{"count", "ids", "mentions", "dms"}`: open `@mentions` of you live here, not in Needs you. |
| Tasks | `GET /api/v2/tasks?status=open&owner=human:ana&limit=100` | `{"tasks": [{"id", "title", "body", "owner", "owner_name", "requester", "requester_name", "status", "due", "version", "labels", "number", "pipeline_id", "stage_id", "turn", "late", "snoozed"}], "actors": {...}, "next_offset": null}`. Statuses: `open done closed`; what an open task waits on is `turn` ([tasks.md](tasks.md#whose-turn-it-is)). `?offset=` pages. `?number=` filters. To poll, keep the largest `updated_at` you have seen and ask `?updated_since=<it, ISO 8601 with a timezone>`: only tasks changed after it come back, closed ones included. `?brief=true` leaves out each task's `body` and `acceptance_criteria`; read one task for them. A snoozed task is left out unless you ask for it by id or with `?snoozed=`. `?counts=stage` adds `"counts": {"total": 57, "stage": {"<stage id>": 12}}`: how many tasks the same filters select in each stage across every page, so a board shows each stage's count with only its first page loaded. `?stage=<id>&sort=priority` lists a stage in your order from Tico: your last saved sort, each task it does not hold placed yours (you have it) first, then due within two days, above it, and the rest below it, newest first; it is read whole (up to `limit`, 500, with `truncated: true` past that; never paged, so not with `after`, `offset` or `changed_after`), and the answer adds `sorting` and `sorting_until`. `POST /api/v2/stages/{id}/sort` `{"ids"}` (your list of the stage, with the ids it shows) starts that background sort when it is due, and a `setup` event `{"area": "stage_order", "stage"}` reaches only you when it lands. |
| Page and follow a task list | `GET /api/v2/tasks?status=open&after=<next_after>`; `GET /api/v2/tasks?status=open&changed_after=<cursor>` | Each page answers `next_after` while there is more: pass it back as `after` (a keyset page: a task added or removed meanwhile does not shift it; `next_offset` still pages by `offset`). Each answer carries a `cursor`: `changed_after=<cursor>` with the same filters answers `{"tasks", "gone", "cursor"}`, only the tasks changed since and the ids that left, or `"reset": true` when you must read in full ([below](#catching-a-task-list-up)). |
| Find tasks | `GET /api/v2/tasks?ids=abc123,42,#43`; `?link=jira:issue:PROJ-12@tool_1`; `?link_url=https://trello.com/c/AbC123` | `ids` takes up to 100 task ids or numbers, comma-separated; a snoozed task named there is included, and `missing` lists those that are unknown, ambiguous or not yours to read. `link` takes a typed outside item (`<source>:<type>:<key>[@<connection_id>]`, or the item's URL) and keeps the tasks linking that item through its connection (`422 link` for a reference no source knows). `link_url` takes any `http(s)` URL, such as a Trello card or a doc, and keeps the tasks with a link to it, compared without case and with or without one trailing `/` on its path (`/card?view=full` and `/card/?view=full` match; the query is compared as it is). A URL of a page you may not open matches nothing. `422 link_url` for anything else, or over 2,000 characters. Both work with the other filters, `brief`, `changed_after` and the `ETag`. |
| Close or move many tasks | `POST /api/v2/tasks/move` `{"ids": [...], "to": "closed", "why"}`; `POST /api/v2/task-bulk` `{"filter": {...}, "action": "close", "why", "dry_run"}` | `tasks/move` moves up to 500 tasks (or every open task of `from: {pipeline, stage}`), each as a single move would: `{"batch_id", "moved", "moved_unseen", "skipped": [{"id", "code"}]}`; one that cannot move is skipped and the rest still move. `task-bulk` makes one change (`move`, `owner`, `tags` or `close`) to up to 200 tasks a `GET /api/v2/tasks` filter selects, people only; `dry_run: true` makes and undoes every change, so its counts are the real ones. |
| One task | `GET /api/v2/tasks/{id}` | `{"task": {...}, "events": [...], "comments": [...], "children": [...]}`. The task carries `conversation_id` (its chat) and `links` (its pull requests, issues, docs and pages). |
| Create task | `POST /api/v2/tasks` `{"title": "Draft the launch plan", "body": "Two pages.", "owner": "bot:ops"}` | `{"task": {...}}`. It starts in the first stage of its pipeline (`pipeline`, General when left out). Titles start with a verb (`422 lint` otherwise). `owner` is `bot:<slug>` or `human:<id>`. `POST /api/v2/tasks/dry-run` runs the checks without writing. |
| Update task | `POST /api/v2/tasks/{id}` `{"version": 3, "title": "Draft the launch plan v2"}` | `{"task": {...}}`. Field edits only: title, due, labels, privacy, goal. Send the `version` you read; `409 task_changed` means someone changed it: read again. |
| Move a task | `POST /api/v2/tasks/{id}/done` `{"version": 3}`; `POST /api/v2/tasks/{id}/move` `{"to": "closed", "version": 3}` | `done` says the work of this stage is finished; `move` takes `next`, `done`, `closed`, `reopen` or a stage, with `why`. `/owner`, `/snooze` and `/unsnooze` are the rest. A refusal is a 409 with `missing` and `next` ([tasks.md](tasks.md#api)). |
| A pipeline's visits | `GET /api/v2/pipelines/{id}/visits?since=7d&limit=200` | `{"visits": [{"id", "task_id", "number", "stage_id", "entered_at", "entered_how", "left_at", "how", "by_id"}], "next_after", "cursor"}`: each stay of a task in one of the pipeline's stages, oldest first, of the tasks you may read, to work out your own flow measures. `next_after` is the next page's `after` while there is more; keep `cursor` and pass it as `after` later to read only newer visits. Visits are ordered by when they were entered and each is sent once: a change to one already sent does not come again. Most leaves show as the task's next visit, but a move to another pipeline leaves nothing new here, and an undone close or a reopen can change an earlier visit, so a client that tracks open visits reads again with `since=<its oldest open visit's entered_at>` now and then. `limit` is 1 to 500; `since` an ISO time or a duration such as `7d`. |
| Roadmap | `GET /api/v2/roadmap-tasks?sort=requester_count&direction=desc&limit=25` | `{"tasks": [{"id", "number", "title", "status", "visibility", "public_title", "size", "version", "pipeline_id", "stage_id", "stage_name", "requester_count", "external_requesters", "internal_requesters", "important_requesters", "organization"}], "next_offset"}`: the Product pipeline's tasks the caller may read, ranked by who asked for them (`sort` is also `external_requesters`, `important`, `organization` or `size`); `404` when the company has no Product pipeline. Publish a task with Update task (`visibility`, `public_title`, `public_summary`) and place it with Move. Its requesters are `GET`/`POST /api/v2/tasks/{id}/requesters` ([roadmaps.md](roadmaps.md)). |
| Comment | `POST /api/v2/tasks/{id}/comments` `{"text": "Looks good"}` | `{"comment": {...}, "comments": [...], "woke": false, "delivered": false}`: a plain comment reaches nobody and answers no ❓; one with `ask` (or a Reply to a ❓'s message) answers that ❓ and reaches the agent that asked. `@name` in the text, `in_reply_to` (a Reply) or `to` (an agent's session) reaches someone ([Reach someone](connect-an-agent.md#reach-someone-mentions-replies-and-sessions)). Whom to offer after an `@`: [Build an @ picker](connect-an-agent.md#build-an--picker). `woke` is true only when the comment queued an agent turn; `delivered` is true when it reached a person (its recipient or an @mentioned one), so a bot's comment to a person is `woke: false, delivered: true`. Each comment carries `edited_at`, null until its author edits it. |
| Edit or delete a comment | `POST /api/v2/tasks/{id}/comments/{comment_id}` `{"text": "Looks good to me"}`; `POST /api/v2/tasks/{id}/comments/{comment_id}/delete` `{}` | `{"comment": {..., "edited_at"}, "comments": [...], "woke": false}`; after a delete the tombstone has an empty body and `deleted_at` and is no longer in `comments`. Only its author, signed in as themselves (`403` for anyone else, and for a question, an answer or a chat line); `404` for a comment not on the task. Wakes nobody. Only plain comments without attachments or structured review data can change. Prior delivery does not block editing the current record; existing external and provider copies cannot be recalled. Offer it when the spec has `editTaskComment` ([api.md](api.md#task-comments)). |
| Updates | `GET /api/v2/updates` | The default list is the signed-in person's inbox of the bots' updates. `archive=true` lists that person's archived updates; `include_archive=true` is for explicit bot-history browsing. A newer logical day from the same bot, of any kind, supersedes its older updates without deleting history; an update the reader may not see (one flagged as holding a meeting summary) supersedes nothing for them. `POST /api/v2/updates/archive` `{"ids": [...], "archived": true\|false}` archives or restores those updates for the signed-in person only. Restoring an automatically superseded update returns it to that person's inbox; a later successful post for a newer logical day from the same bot, of any kind, supersedes it again. A backdated redo or same-day replacement/retry does not revoke the restore. An update has no read marks and takes no replies; `POST /api/v2/bots/{bot}/updates` `{"every_hours": n}` sets a bot's cadence (0 is off). |
| Tools | `GET /api/v2/bots/{bot}/tools` | `{"bot", "tools": [{"id", "service", "name", "logo_key", "identity", "can": [...], "scope": {...}, "env", "note", "status": "ready"\|"problem"\|"unknown", "problem", "detail", "url", "pending", "task_id"}], "computer", "online", "reported_at"}`: the tool icons beside a bot's name and the Tools list under its Info tab. The model and harness first, then its repository, then each `tools:` (older `access:`) entry of its `bot.yaml` as its computer reports it, then each tool granted to it in Tools that no entry names. `scope` holds database, channels, project, mailbox, page and the like (any short lowercase name); `granted` (`level`, `kind`, `href`, `tool_id`) marks a tool the bot can use through a grant in Tools, listed even when no entry declares it; `env` is a variable's name, never a value; `problem` is why a tool is not ready ("Credential missing on Test Mac"); `logo_key` is a [Simple Icons](https://simpleicons.org) slug or `null`, so draw the name's first two letters when you have no logo for it. A computer that predates the report yields the model and repository only. See [creating-bots.md](creating-bots.md#what-humans-see-about-a-bots-tools). |
| Register a tool | `POST /api/v2/bots/{bot}/tools` `{"service": "posthog", "identity": "PostHog project 340585 (US)", "can": ["read"], "scope": {"project": "340585"}, "env": "POSTHOG_KEY", "note": "funnels only"}` | `{"tool": {..., "status": "pending"}, "task_id", "yaml", "credentials"}`; an entry that only names a tool the bot already holds through a grant (no identity, scope, note or `mcp`) needs no entry and returns `{"tool": <its granted row>, "granted": true, "task_id": null}` with no task. For the bot itself, Agent Ops, the Tools Owner, a credential admin and the bot's managers (the owner, a bot administrator who owns it, or someone above it on the team chart). The server holds no bot repository, so it validates the entry against the `bot.yaml` schema, keeps it as a pending request and opens a task for Agent Ops with the exact `access:` entry (external profiles receive their own configuration task and report their tools through `POST /api/v2/agents/heartbeat`); the tool shows as `pending` until the bot's computer reports it, then `ready` or `problem`. `env` is a variable's name: a value, or anything that looks like a key or a token, is refused (`422 secret`), and the owner installs the credential on the bot's computer ([install.md](install.md), [creating-bots.md](creating-bots.md#6-access-and-credentials)). 409 `botops` while Agent Ops is not running; `409 duplicate` for a tool already there or requested. |
| Remove a tool | `DELETE /api/v2/bots/{bot}/tools/{id}` | `{"removal": true, "task_id"}`: an Agent Ops task to take a declared tool out of `bot.yaml` (the id is from the list; `model` and `repo` cannot be removed). A `pending-…` id withdraws a request instead: `{"canceled": true}`. `POST /api/v2/bots/{bot}/tools/{id}/delete` does the same for clients that only send GET and POST (the `tico` CLI and MCP tools use it). |
| Connect GitHub | `GET /api/v2/github/app`; `GET /api/v2/github/app/manifest?org=acme&administration=true`; `POST /api/v2/github/app/disconnect` `{}` | The Owner only (`403` for anyone else). `{"connected", "org", "slug", "account_type", "installed", "administration", "authorized", "install_url", ...}`, or `{"connected": false, "app_name"}`; no secret or token is ever in it. The manifest answers `{"action", "manifest", "state"}`: POST a form to `action` with one field `manifest` (the JSON text), or send the browser to the same address with `&html=true` and it posts itself. The rest are browser navigations in the owner's Tico session, not calls: GitHub comes back to `/api/v2/github/app/callback`, `install_url` (`/api/v2/github/app/install`) goes to GitHub's install page, and each return ends on `/#/tools/github?github=` `connected`, `pending`, `installed`, `authorized`, `declined`, `again`, `expired` or `finish` (no session: `POST /api/v2/github/app/finish` `{"state"}` answers the install page). `check-permissions`, `authorize-link` and `replace-lost-key` are the other steps ([github-app.md](github-app.md)). |
| Files | `GET /api/v2/bots/{bot}/files?limit=3&cursor=...&kind=page` | `{"bot", "files": [{"id", "title", "kind", "library_kind", "locator", "scope", "version", "state", "synced", "open": {"type": "tico"\|"external", "url"}, "note", "task_title", "working", "github_url", "actor", "actor_name", "last_activity_at"}], "total", "next_cursor", "has_more", "can_manage"}`. Newest activity first; only what the caller may see, the total included. `kind` is the stored kind; filter with `library_kind` (`kind=page` lists pages whatever their stored kind; see [files.md](files.md#api)). A stored file's `open.url` is a Tico route that needs the bearer; an `external` one opens at its provider. `PATCH /api/v2/files/{id}` with `{"promote": true}` or `{"archived": true}` (owner and bot administrators). See [files.md](files.md). |
| Files named in a message | `GET /api/v2/bots/{bot}/files/mentions?m=reports/pack.docx&m=notes.docx` (up to 60 `m`) | `{"bot", "files": {"reports/pack.docx": {"id", "title", "kind", "open", ...}}}`: each path or name the bot wrote that is exactly one file the caller may see, keyed as sent (trimmed), with the same fields as a Files row. A name that is none, two or more files, or one the caller may not read, is absent: draw it as text. A path matches the file published from it (or the one path it ends with); a bare name only when no other file the caller may see has it. 404 for a bot the caller may not see, 422 over 60. Stable within v2; see [files.md](files.md#files-named-in-a-message). |
| Assistant | `GET /api/v2/assistant` | `{"available", "name", "can_turn_on", "room_id", "messages": [...], "execution", "actions": {...}, "pending": [...]}`: the caller's own private Assistant DM ([assistant.md](assistant.md)). `POST /api/v2/assistant/messages` `{"text"}` starts a bot run: poll `GET /api/v2/assistant` while `execution` is set (show "thinking"). A message with `refs.action` is a Confirm / Cancel card: `POST /api/v2/assistant/actions/{id}/confirm` or `/cancel` (the human's own session only). `POST /api/v2/assistant/turn-on` (owner) turns it on when `available` is false. Links in a reply are `[title](#/task/<id>)`-style in-app routes or `https:` links: map the `#/` ones to your own routes. |
| Needs you | `GET /api/v2/needs-you` | `{"actor", "count", "items": [{"id", "kind": "task"\|"ask"\|"paused"\|"question"\|"access"\|"key"\|"key_drop", "line", "since", "task", ...}], "version", "sorting"}`. In Tico's order for the person: their last saved order, new items placed due soon first, then blocking others, then oldest; `POST /api/v2/needs-you/sort` `{"ids"}` (your Needs you page, with the ids it shows) starts that background sort when it is due; `sorting` is true while it runs, until `sorting_until` (stop showing it then), and a `needs` event follows with the new order. `line` is the one sentence to show; `task` is the brief task; an ask also has `requirement_id` and `ask` (its requirement: `kind`, `line`, `shows`, `may`). `?count=true` gives `{"actor", "count", "flow_count"}`. Use `flow_count` for a Flow badge that counts each task row once, plus each request. `?limit=50` sends a page of the same list, in the same order, with `count` (the whole list), `next` (pass it as `?cursor=` for the next page; `null` on the last) and `bots` (each bot's count over the whole list); a cursor from an older `version` starts again from the top, with `"restart": true`. Without `limit` or `cursor`, the whole list. |
| Answer an ask | `POST /api/v2/tasks/{id}/asks/{requirement_id}/answer` `{"value": "ok", "note": ""}` | `value` is `ok` or `no` (send back, with a `note`). `/give` `{"to": "human:ben"}` hands it to another person. |
| OK what you were shown | `GET /api/v2/oks/{requirement_id}`, then `POST /api/v2/tasks/{id}/asks/{requirement_id}/ok` `{"shown_hash": "..."}` | For an OK bound to exact content (an email, a letter, an edition): the `GET` shows it and returns `shown_hash`; the `POST` is the person's own click in their own session. |
| Meetings | `GET /api/v2/meetings/search?q=roadmap&limit=20` | `{"results": [{"id", "title", "created_at", "excerpt", "passages": [...]}], "next_offset"}`. No `q` lists the newest. `GET /api/v2/meetings/transcript?id=...` reads one. `GET /api/v2/meetings?review=shared` lists the meetings others shared with you (`pending`, `dismissed`: your own queue). `GET /api/v2/meetings/sources` says where meetings come from and how each source is doing; the owner's `GET /api/v2/meeting-importers` and `POST /api/v2/meeting-importers/{source}` `{"enabled", "runner_id"}` turn an importer on and choose its computer. |
| Docs | `GET /api/v2/docs?path_prefix=sales/` | `{"docs": [{"id", "path", "title", "updated_at", "updated_by", "updated_by_name", "locked", "version"}], "next_cursor"}`: the team's internal docs (Markdown) without their text. `POST /api/v2/docs` `{"title", "body", "path"?}` writes one; `GET /api/v2/docs/{id}` reads it (`body`, `version`); `PATCH /api/v2/docs/{id}` `{"version": 3, "body": "..."}` edits it (`409 version_conflict` means someone saved first: read again; `403 locked` for a locked doc; `locked` itself is for owners and bot administrators); `GET /api/v2/docs/{id}/versions` and `POST /api/v2/docs/{id}/restore` `{"version": 1}` are the history; `POST /api/v2/docs/import` takes a multipart `file` (.md .txt .html .docx .pdf). `GET /api/v2/linked-docs` lists links to docs that live elsewhere (`POST`, and `PATCH /api/v2/linked-docs/{id}` to change or remove one). See [docs.md](docs.md). |
| Docs search | `GET /api/v2/docs/search?q=refund` | `{"results": [{"type": "internal", "id", "path", "title", "excerpt", "score"}, {"type": "linked", "id", "title", "url", "kind", "description", "score"}]}`: both kinds, best first. The Assistant's older `GET /api/v2/context/search?q=refund&source=docs` covers both too: `{"results": [{"kind": "document" or "linked_doc", "id", "title", "excerpt", "url", "score"}], "has_more"}`, and `GET /api/v2/context/document?id=...` reads one. |
| Goals | `GET /api/v2/goals/tree` | `{"goals": [{"id", "title", "owner_id", "owner_name", "parent_id", "status", "status_note", "status_by_id", "status_source": "auto"\|"person", "suggest_status", "suggest_note", "kpis": [{"id", "name", "unit", "latest", "freshness", "spark", "link", "target_label", "status", "reason"}], "checkin"}], "owners", "other_kpis": [...], "proposals": [...]}`. Every goal the caller may see with its KPIs; `status` is `red`, `yellow`, `green`, `gray`, `done`, `dropped` or null. `GET /api/v2/goals/{id}` is one goal with its tasks, history and check-ins; `GET /api/v2/goals?all=1` a flat list. [Goals and KPIs](goals-and-kpis.md) has the model. |
| Set a goal's colour | `POST /api/v2/goals/{id}/status` `{"status": "yellow", "note": "Backend is late."}` | `{"goal": {...}}`. Sets it by hand: it sticks (`status_source` is `person`) until `POST /api/v2/goals/{id}/status/auto` `{}` hands it back and it is worked out again. |
| KPIs | `GET /api/v2/kpis?unlinked=true` | `{"kpis": [{"id", "slug", "name", "definition", "unit", "direction", "cadence", "owner_id", "owner_name", "definition_version", "archived_at", "archived_by_id", "latest", "freshness", "spark", "status", "reason", "goals": [...]}]}`. Archived KPIs are omitted by default; `include_archived=true` is the historical view. `GET /api/v2/kpis/{id}` adds `links` (goal, target, colour), `readings`, `definitions`, `checkins`, `may_edit` and `may_log`. `POST /api/v2/kpis` makes one (with `goal_id` and target fields it is linked), `POST /api/v2/kpis/{id}` edits it, and `POST /api/v2/kpis/{id}/archive` or `/restore` hides or restores it without deleting its history. |
| Link a KPI | `POST /api/v2/goals/{id}/kpis` `{"kpi_id": "...", "kind": "improve", "baseline": 40, "target": 65, "deadline": "2026-12-31"}` | `{"kpi": {...}}`. `kind` is `improve`, `maintain` (`min`, `max`) or `none`. `POST /api/v2/goals/{id}/kpis/{kpi}` changes the target; `.../unlink` removes the link. |
| Readings | `GET /api/v2/kpis/{id}/readings` / `POST` `{"value": 52, "period_end": "2026-09-28", "evidence": "https://...", "quality": "measured"}` | `{"readings": [...]}` / `{"reading": {...}}`. Readings are never edited: post another with `"supersedes": "<reading id>"` and a note to correct one. A bot's automatic KPIs are `GET /api/v2/bots/{bot}/kpis`. |
| Proposals | `GET /api/v2/proposals` / `POST /api/v2/proposals/{id}/decide` `{"decision": "confirm"}` | `{"proposals": [{"id", "kind", "goal_id", "kpi_id", "payload", "reason", "proposed_by", "may_decide"}]}`. The Strategy Owner proposes a definition or target change; the owner decides. `GET /api/v2/goals/needs-you` lists what waits on the caller. |
| Health | `GET /healthz` (no sign-in) / `GET /api/v2/health` | `{"ok": true, ...}` / `{"checks": [{"id", "label", "status", "summary"}], "attention": 0, "stuck": [...], "on_fallback": [{"bot", "harness", "model", "set_to", "waiting_for_sign_in", "line", "changed_at"}], "limited": [{"bot", "since"}], ...}` (people and bots; bots see a subset; people see only bots they may read) |
| A computer's screen | `POST /api/v2/computers/{id}/screen` `{"mode": "off"\|"view"\|"control"}`; `POST /api/v2/computers/{id}/screen/sessions` `{"control": false}` | `{"screen", "screen_available"}` / `{"session_id", "control", "ws_path", "width", "height"}`. The computer's operator or an admin; a session only in person (not the Assistant or a token). `ws_path` carries a single-use ticket good for a minute: open its WebSocket at once and never log it. |
| Download all files | `GET /api/v2/system/storage/export` (the owner; a browser download) | A zip of every file the owner may open; `X-Tico-Left-Out` counts the ones private to someone else. |
| Directory sync | `GET /api/v2/directory` / `PUT` `{"source", "filter", "interval_minutes", "mass_leave_limit", "credentials", "expected_revision"}`; `POST /api/v2/directory/preview`, `/sync` `{"confirm", "plan_hash"}`, `/scim-token` | The owner only. The read never returns credentials, only `{"configured", "hint"}` per source. A sync that needs confirming answers `applied: false` until sent again with the preview's `plan_hash`. The SCIM token is shown once, in its answer. |

**Names next to ids.** Ids such as `human:ana` and `bot:ops` are stable keys; show humans the names. Answers on these routes
carry them beside the ids and never instead of them: an object with an `owner_id`, `requester_id`, `sender_id`, `recipient_id` or
`actor` also has `owner_name`, `requester_name`, `sender_name` and so on (`participant_names` and `owner_names` for lists), and a
`GET` answer that is an object has `actors`, `{"human:ana": "Ana Alvarez", "bot:ops": "Ops"}`, for every id it mentions, so a
list needs no extra lookups. Notices Tico writes ("New task from bot:ops: ...") are shown to humans with names in `body`;
the text as stored is in `body_raw`, and the ids stay in `from_actor`, `to_actor` and `refs`. A name is only a label: match on
the id. An id with no name (the owner, a removed human) has no `_name` field: show the id or your own fallback.

What a human may see or do is decided by the server, not the frontend: a bot they may not see is missing from the
list and answers `404`, a bot they may see but not read or write to answers `403 forbidden` with what is missing, a task
they may not read is left out of lists and refused by id, and an edit they may not make is a `403`. Use the `access` on each
bot to decide what to show (a message box needs `write`, its activity needs `read`), and build for those answers. A human who
may write to a bot but not read it still sees their own threads with it and the tasks they requested or own.

## Live events

One stream carries everything a page shows changing: tasks, the messages and runs of a thread, bots' status
lines, and the person's own Needs you. Open one per page, not one per thing, and nothing needs polling.

```
GET /api/v2/events?topics=tasks,messages,runs,bots,needs&after=<n>&conversation=<id>      Accept: text/event-stream
```

It is [Server-Sent Events](https://developer.mozilla.org/docs/Web/API/Server-sent_events): blocks separated by a blank
line. Each change has an `id:` (its change number), an `event:` (its topic) and JSON `data` with `seq`, `actor` (who made
it, when you may know) and `at`:

```
id: 4120
event: tasks
data: {"seq": 4120, "actor": "human:ben", "at": "2026-10-05T10:00:01.120Z", "id": "t9", "kind": "update", "kinds": ["files", "update"], "task": {...as GET /api/v2/tasks shows it...}}

id: 4121
event: runs
data: {"seq": 4121, "run_id": "a1", "conversation_id": "c1", "bot_id": "ops", "output": {"kind": "delta", "payload": {"text": "Filed"}}}

: keepalive
```

| Topic | `data` |
|---|---|
| `tasks` | `id`, `kind` (the last change), `kinds` (all distinct change kinds for this task in the batch) and `task`, or `gone: true` for a deleted task; `files` in `kinds` invalidates the task's files and linked pages, even when `kind` is `update`; `bulk: true` (no `id`) when one change touched more than 100 tasks, such as a type edit: read task lists in full |
| `messages` | `id`, `conversation_id` and `message`, or `deleted: true`; a chat goal set, paused, met or stopped is `goal_id` and `goal` |
| `runs` | `run_id`, `conversation_id`, `bot_id`, and `output` (one step of the run) or `state` (the job's state, or the run's: [Runs](status-and-state.md#runs)) |
| `bots` | `bot` and `status`, as `GET /api/v2/status` lists it |
| `needs` | your own Needs-you `count` and `items`, as `GET /api/v2/needs-you`, whenever anything on it may have moved |
| `letters` | `id` and `letter`, as `GET /api/v2/letters/{id}` shows it; replace that row. `{id, gone:true}` removes a row after access is lost. Source access changes above `FAN_CAP` coalesce to `{invalidate:true}`: clear held rows and re-read the paged list once. Other letter events never re-read the list. |
| `screen` | `id`, `action`, `input` and `done`: an action from `contracts/screen-actions.json` your Assistant asks your open app to do (`done: true`: the change is already made, only show it). Sent to your own streams only, and only while the Assistant waits, up to 3 seconds. One tab does it and reports `POST /api/v2/screen-actions/{id}/result` with `{"ok": true, "did": "<what it did>"}` or `{"ok": false, "error": "<why>"}`; another person's report, a second one or a late one is a `404`. |

- **Only what you may read is sent.** A private task, a thread you are not in, or a bot whose activity you may
  not read never shows up, not even as a number. Bots cannot open the stream (`403`).
- **Narrow it.** `topics` defaults to every supported topic. `conversation=<id>` (up to 20, comma-separated) limits messages and runs to
  those threads; `bot=<slug>` limits runs and bots; `task=<id>` and `party=<actor>` limit tasks to those tasks
  and to the ones that actor owns or asked for (a bot's or person's page). A thread page opens
  `topics=messages,runs&conversation=<id>`.
- **Small run steps.** `output=compact` sends each run step's `output` as `{"id", "attempt_id", "seq", "kind",
  "created_at", "bytes", "compact": true}` instead of its contents, however large the step (Tico's own pages ask for it).
  The reply's own text still comes whole: a `delta` (not a `delta_kind: "thought"` one) and a `message`, so a page can
  draw the reply as it is written.
  Read a step whole when you need it: `GET /api/v2/runs/{run_id}/steps/{seq}` gives `{"output": ...}`, the step as the
  stream would have sent it, or `404` if the stream would not have sent it to you; a bot's token gets `403`. Without
  `output` (or with `output=full`) the stream sends each step whole, as above.
- **A live reply.** On a `messages` or `runs` event for the open thread, read `GET /api/v2/conversations/{id}/snapshot`
  again (one read at a time; fold a burst into one). Its `execution.text` is **the reply so far** while
  `execution.state` is `leased` or `running`; when the run completes, the final message is in `messages`. `execution.parts`
  is the same run as a list of `{"kind", "text", "at"}`: `reply` (what the bot wrote), `progress` (what it wrote just
  before a tool call) and `tool` (a short label such as `Filing a task` or `Ran npm`, never the call's arguments; Claude and
  Codex do not report tools, so their pieces are all `reply`). `text` joins the bot's messages with a blank line and leaves
  the tool labels out.
- **Resume.** The stream ends after about fifteen minutes by design; `event: ready`
  opens each one with where the log stands, and, when the server has a web build, `build`: the path of the build's entry
  script (`/next/assets/index-<hash>.js`). Tico's own app loads its next page whole once that differs from its own. Reconnect with `after` set to the last `id` you saw (or let `EventSource` send
  `Last-Event-ID`); `event: cursor` moves it past changes you were not sent. Back off (0.5 s, 1 s, 2 s ... up to 15 s)
  while the network is down.
- **`event: reset`** means you were further behind than the server keeps (a day, or more than 5,000 changes): read your page in full, then carry on
  from the `seq` it gives. **`event: expired`** means the session ended: sign in again.
- **Do not use `EventSource` with a bearer session:** it cannot send an `Authorization` header. Read the stream with
  `fetch` and a `ReadableStream`, as `watch()` in [`examples/custom-frontend/app.js`](../examples/custom-frontend/app.js)
  does (about twenty lines). With the same-origin cookie option, `EventSource` works.

Reads that do not need a stream: `GET /api/v2/conversations/{id}/snapshot` is one snapshot; `GET
/api/v2/conversations/{id}/messages` is the message history.

### Catching a task list up

A list you keep in memory (after a reconnect, a sleep, or as a slow backstop to the stream) need not be read again in
full. Every `GET /api/v2/tasks` answer carries a `cursor`; keep the one from a full read's first page, and later ask
with the same filters for what changed since:

```
GET /api/v2/tasks?lane=company&changed_after=<cursor>
{"tasks": [...changed, still matching...], "gone": ["t7"], "cursor": "<next>", "next_offset": null}
```

- `tasks` are the tasks changed since the cursor that still match (with the tasks that show them, such as a parent whose
  progress moved); replace your copies. `gone` are ids that changed and no longer match: deleted, no longer yours to
  read, or out of the filters (a task that finished, under an active-status filter). Remove them. A task you could
  never read is never named.
- `reset: true` means the cursor cannot be caught up. Read in full if the cursor is older than the log, task access
  changed, or there are too many task changes. Treat the cursor as opaque.
- Refresh claimable task lists on a `setup` event with `area: "availability"`.
- For group labels, send up to 100 entity IDs in `{"ids": [...]}` to `POST /api/v2/entities/names`. It returns
  `{"names": {"<id>": "<name>"}}` for the requested entities currently visible to the caller.
- A task's open `ask` can lag: a change to who may read its thread alone does not move the cursor or the ETag,
  so it shows on the task's next change or full read.
- A full read of `/api/v2/tasks` or `/api/v2/tasks/labels` has an `ETag`. Send it back as
  `If-None-Match` and an unchanged answer is `304` with no body. For `/api/v2/tasks` "unchanged" means the rows it
  would return (and its `counts`, with `?counts=stage`) and the reader's task access. A change to a task outside
  them still answers `304`.
- The reads a page repeats (`GET /api/v2/org`, `/bots`, `/pipelines`, `/tags`, `/needs-you`, `/assistant/feed`,
  `/threads/catch-up/count`, `/automations`, `/me`, `/groups`, `/docs`, `/notes`, `/updates`, `/status`, `/config` and
  `/health`) carry an `ETag` of
  their bytes: sent back as `If-None-Match`, an unchanged answer is `304` with no body. The server still reads it.

### Which run took a message

Messages sent while a bot is working are folded into its current run (`execution.label` reads "Working — follow-up
added"). The messages say so themselves, on the routes that return them (`/messages` and `/snapshot`):

```json
{"messages": [
  {"id": "m1", "sender_id": "human:ana", "body": "Draft the launch plan",
   "run": {"job_id": "j1", "run_id": "a1", "state": "started_run"}},
  {"id": "m2", "sender_id": "human:ana", "body": "Also cover pricing",
   "run": {"job_id": "j1", "run_id": "a1", "state": "added_to_run"}},
  {"id": "m3", "sender_id": "bot:ops", "in_reply_to": "m1", "body": "The plan is in the task.",
   "run": {"job_id": "j1", "run_id": "a1", "did": [...], "steps": 4, "tool_calls": 2, "took_s": 38},
   "answers": ["m1", "m2"]}]}
```

- A human's message that starts a run has `run.state` `started_run`; one delivered into a run that was already working
  has `added_to_run`. Either way `job_id` and `run_id` name that run, so `m2` above belongs to the run of `m1`.
- A message no run has taken yet (it is still queued) has no `run`. A reply written before this existed has `run` only when it was answering a run, and no `answers`.
- The reply the run wrote carries `run` (the same `job_id` and `run_id`, with a summary of what it did) and `answers`,
  the ids of every message in that thread the run handled: the one that started it first, then the ones folded in.
  Use it to show one reply under both messages, and to tell "answered" from "waiting for the next run".
- These are stored with the run, so they are the same after a restart or a reconnect. If a run fails and its
  messages are queued again, they get a new `run` when the next run takes them.
- A send that repeats the words of a message whose run is still going is dismissed as a duplicate. The chat keeps
  showing that run: `execution.label` reads "Working", not "Delivery dismissed". A send dismissed for any other reason
  still reads "Delivery dismissed".

## Errors

Most failures are a **Problem** with an HTTP status:

```json
{"error": {"code": "version_conflict", "detail": "Task changed; fetch it and retry your update", "retryable": false}}
```

`code` is for your code to branch on, `detail` is a sentence a human can read, and `retryable` says whether the same
request may succeed later. Some carry one extra fact beside them (a `sign_in` path on a 401). Codes you will meet:

| Status | `code` | Meaning |
|---|---|---|
| 401 | `identity` | Not signed in, or the session or token ended. With built-in sign-in the body has `"sign_in": "/auth/login"`. Start the [sign-in](#sign-in-option-b) again. |
| 403 | `identity` | Signed in, but not on this Tico's roster, or the human has left the team. |
| 403 | `forbidden` | The human may not do this, or may not see that bot. |
| 403 | `origin` | A browser write came from an origin that is not allowed: add it to `TICO_CORS_ORIGINS`. |
| 404 | `not_found` | Missing, or not visible to this human (the two look the same on purpose). |
| 409 | `task_changed` | The task changed since you read it; read again and reapply. |
| 409 | `idempotency_conflict` | An `Idempotency-Key` was reused with a different body. Use a new key per action. |
| 409 | `moved` | Who the message goes to, or its thread, changed while it was checked. Send it again (`retryable: true`). |
| 413 | `too_large` | Over 2 MB (uploads 20 MB). |
| 422 | `idempotency_key` | A write without an `Idempotency-Key`. |
| 422 | `lint`, `date`, `hierarchy`... | A rule of the product refused the request. `detail` says what to change. |
| 422 | `import_failed` | A file import was refused. `detail` says why: the file took over 30 seconds, needed over 1 GiB of memory, converted to over 1,000,000 characters, or could not be converted. |
| 429 | `cap`, `budget` | A daily allowance is used. |
| 503 | `busy` | The database was busy. Wait for `Retry-After` seconds and retry with the same `Idempotency-Key`. |
| 503 | `imports_busy` | Two file imports are converting already. Wait a minute and send the import again (`retryable: true`). |
| 503 | `storage_unavailable` | Try again shortly (`retryable: true`); back off. |

Request validation (a missing field, a wrong type or an unknown field) uses the same envelope:
`{"error": {"code": "validation", "detail": "body.text: Field required", "retryable": false}}` with status `422`.
The detail names the field and reason; it does not echo its input. MCP validates arguments against the tool's input schema
before making an API call and preserves these field details.

A network failure or CORS refusal has no body at all: `fetch` throws. In the browser console a CORS error names the
missing header; on the server the cause is nearly always an origin missing from `TICO_CORS_ORIGINS` (the origin is
scheme, host and port exactly, and has no trailing slash).

## Rate limits

A person's own sign-in (the cookie or a bearer session) has **no request-rate limit**: Tico answers as fast as it can.
The limits that exist:

- A personal API token runs at most 4 requests at once and 240 a minute ([api.md](api.md#rate-limits-and-size-limits));
  past that it gets `429 rate_limited` with `Retry-After`. Wait that long and send it again.
- Bodies: 2 MB for writes; 20 MB for uploads (`/api/v2/uploads/...`) and meeting imports (`413 too_large`).
- A few actions have a daily allowance (tool notes, the server's decisions) and answer `429` when it is used; the
  `detail` says which.
- Live events: an open `/api/v2/events` costs nothing while nothing changes, and one read per burst of changes; keep
  to one per page.
- Be a good client: follow `/api/v2/events` instead of polling a thread, a task list or a badge, and [catch a list
  up](#catching-a-task-list-up) rather than reading it again; do not refetch `/api/v2/org` or `/api/v2/bots` on every render (cache them for a
  minute). Answers are marked `no-store`, so cache in your own code.
- If you expose your frontend to many humans, set a limit at the reverse proxy (Caddy, Cloudflare) in front of Tico.

## Versioning

The path carries the version: `/api/v2/`. The rules are in [api.md](api.md#stable-and-internal); in short, what is in
The v2 spec only grows within v2, everything else is internal, and unknown response fields are to be ignored.
`info.version` in the spec is the API version (`2.0.0`), not the server's; `GET /api/v2/config` has the server's `version`.
Pin your generated client to the spec you built against, and check `openapi/v2.json` in each release for additions.

To generate a typed client, feed `GET /api/v2/openapi.json` (or the release's `openapi-v2.json`, the same document) to any OpenAPI 3.1 generator (`openapi-typescript`, for one). Answers
are described loosely on purpose (`additionalProperties` is open), so treat the generated types as a floor.

## Security

- **Bot text is untrusted.** A bot's reply, a task's first message or a document can contain anything, including HTML and links. Put
  it on the page as text (`textContent`), or through a sanitizer such as DOMPurify if you render Markdown. Never assign
  it to `innerHTML`. Tico's own page does the same. The example renders plain text only.
- **Set a Content-Security-Policy** on your frontend (`script-src 'self'`; no inline script; `connect-src` your Tico
  address). It is your defense for the bearer session in the page.
- **https everywhere** except `localhost` (Tico refuses `http` origins in `TICO_CORS_ORIGINS` for any other host).
- **`localhost` in production.** Listing `http://localhost:5173` lets whatever runs on that port on a colleague's laptop
  sign in as them and call the API. Fine for development and staging; remove it from the production server, or use a
  separate Tico for development.
- **CSRF.** A bearer session is sent only by your code, so a forged request from another site carries nothing. The
  cookie path stays protected as before: `SameSite=Lax` and an `Origin` check on every write, which allows only Tico's
  own address and the origins you listed.
- **Redirects.** Tico redirects a signed-in browser only to a path on its own address or to an origin you listed, with
  the code in the fragment; the code is single-use, expires in 60 seconds and is useless without your PKCE verifier.
- **Sign out** with `POST /auth/token/revoke`, not only by forgetting the token.
- **Personal API tokens** carry a human's full rights. Servers only; see [option C](#servers-and-scripts-option-c).
- Tico's own page cannot be put in a frame (`frame-ancestors 'self'`); embed by building the screens, not by iframe.
- The built-in sign-in is the only method that hands a separate frontend a session. With Cloudflare Access or an AWS load
  balancer in front (`TICO_AUTH_PROXY=cloudflare|aws-alb`), the proxy owns sign-in and its cookie is for Tico's own
  host: use option A (same host, behind the same proxy) or option C from a backend of your own.

## The example app

[`examples/custom-frontend/`](../examples/custom-frontend/) is `index.html`, `app.js`, `style.css` and `config.js`: about
280 lines of script, no build, no dependencies, and it is what this page describes. It signs in with the flow above, then shows
the team chart (humans and bots nested by `reports_to`), a DM with any bot with the reply streaming in through
`/api/v2/events`, the open tasks, and Needs you. It sets no cookies and puts everything on the page as text.

`backend/tests/test_frontend_access.py` covers the server side: CORS for allowed and other origins, preflights, the
redirect allowlist (open redirects refused), and the code exchange (single-use, verifier and origin bound, expiry).

Ideas for the next step: answer asks from Needs you (`/tasks/{id}/asks/{requirement_id}/answer`), create
tasks, show updates, and attach files (`POST /api/v2/uploads/chat/{bot}`, `multipart/form-data`).

## Tag display and checklists

Task responses retain `labels` as keys and add `tags` with `id`, `key`, `label`, `metadata`,
`markdown`, `is_template`, `template_id`, `owner` and `version`. Show the label and metadata
on a chip, and use the key with existing label filters and task writes. Read a tag with
`GET /api/v2/tags/{id}` for its notes, `editable` flag and visible tasks. Save notes with
`POST /api/v2/tags/{id}` and its current version; preserve a draft when a `409 version_conflict`
requires loading newer notes. Create an instance with `POST /api/v2/tags/{id}/instances`
instead of attaching a template directly. [The tag API](api.md#tags) describes all fields.
