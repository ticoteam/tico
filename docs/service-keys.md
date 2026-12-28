# Service keys

A service key lets another system, such as your product's backend, put work in front of a person or a bot in Tico,
change it, and take it away when the work is done over there. An [update key](#update-keys) instead lets a release bot
on another install update this one, and an [availability key](#availability-keys) lets a booking page read open times
and book; a [bookings key](#bookings-keys) only reads the bookings made. A weekly report is ready, so its
account manager gets a
task to review it; the report is sent, so the task closes. The key files, updates and closes tasks and does nothing
else. Do not put a personal API token in a product backend: it carries everything its person may do.

## Make one

The owner and the admins make, list and revoke keys:

```sh
tico service-key create --label "Billing backend"
tico service-key list
tico service-key revoke <id>
```

`create` answers with the key (`tico_sk_...`) this once; Tico keeps only a hash. Put it in the other system's secret
store. The label names that system on every task it files. `list` shows every key, when it was last used and whether it
is revoked, never the secret. The same routes are `POST /api/v2/service-keys` `{"label": "..."}`,
`GET /api/v2/service-keys` and `POST /api/v2/service-keys/{id}/revoke`, from a signed-in session or a personal API
token, with an `Idempotency-Key` like other writes. A key made with a personal token ends with it: once that token is
revoked or expires the key is refused (`401`); `list` shows it as `made_with_token` and `token_label`. Retrying a create acknowledges the same key id without
returning its secret again; the retry cache stores only metadata. There is no Settings page for them yet.

## The one route

`POST /api/v2/inbound/tasks` with `Authorization: Bearer tico_sk_...` and a JSON body:

| Field | |
|---|---|
| `key` | Your own id for this piece of work, 1 to 200 characters. Required. The pair (this service key, `key`) is one task. |
| `owner` | `human:<id>`, `bot:<slug>`, or the email of a person on the roster. |
| `title`, `body` | The task's title and first message. |
| `labels` | The task's labels; they replace the ones it has. |
| `links` | Links to attach, such as the report's page. Added, never removed. |
| `due` | ISO 8601 with a timezone. |
| `close` | `true` when the work is done over there. |
| `note` | What a close says. |
| `create_only` | `true` to file the task once and never change it. Default `false`. Not with `close`. |

Each call says what the work looks like now, and the route makes the task match it. It is idempotent and
order-independent: no call depends on an earlier one, the same call twice changes nothing the second time, and the last
call wins. No `Idempotency-Key` header is needed.

- The first call for a `key` files the task. It needs `owner`, `title` and `body`.
- A later call changes what differs. A field you leave out stays as it is. The title is set when the task is filed;
  later calls leave it alone.
- `"close": true` closes the task, with `note`. On a closed task it does nothing. For a `key` that never had a task it
  files nothing.
- A call without `close` on a closed task reopens it in the stage it was last in, and applies the rest.
- With `"create_only": true` a call for a `key` that has a task changes nothing, whatever the task's state and whatever
  else the call says: no reopen, no new owner, no words. It answers with that task and `created` and `changed` both
  `false`. With no task yet it files one as usual. Use it when you retry a webhook, so a late retry never undoes what
  people did with the task. A deleted task no longer counts: the next call files a new one.
- The task is filed in General ([Pipelines and stages](tasks.md#pipelines-and-stages)).

The answer is `{"task": {...}, "created": true|false, "changed": true|false}`, with only `{"id": "..."}` acknowledging the task, or
`"task": null` for a close that filed nothing. A new task gets the checks any new task gets: it needs a title (`lint`),
and a bot owner must be active (bot-only plain-words ask checks do not apply to service-key filings). A refusal is `422` with a code naming what to fix: `owner`, `date`,
`validation` or `lint`. An unknown or revoked key is `401`.

```sh
curl -sS https://tico.acme.example/api/v2/inbound/tasks \
  -H "Authorization: Bearer $TICO_SERVICE_KEY" -H "Content-Type: application/json" \
  -d '{"key": "weekly-report-1042", "owner": "sam@acme.example",
       "title": "Review the weekly report for Acme",
       "body": "The report for the week of 28 September is ready.",
       "links": ["https://app.acme.example/reports/1042"]}'

curl -sS https://tico.acme.example/api/v2/inbound/tasks \
  -H "Authorization: Bearer $TICO_SERVICE_KEY" -H "Content-Type: application/json" \
  -d '{"key": "weekly-report-1042", "close": true, "note": "Sent to Acme."}'
```

## Update keys

An update key lets a release bot on another Tico install update this one, which is how one team's Release Owner rolls
a release out to several installs ([Releasing](releasing.md#the-release-owners-rollout)). Only the owner makes one,
because only the owner updates the install:

```sh
tico service-key create --label "Release Owner" --scope update
```

(`POST /api/v2/service-keys` with `{"label": "...", "scope": "update"}`.) It reaches these routes, the same ones the
owner's **Check for updates** and **Update now** use, and nothing else:

| Route | |
|---|---|
| `POST /api/v2/system/update/check` | Look for a new release now (at most once a minute); answers `current`, `latest`, `available` |
| `POST /api/v2/system/update` `{"version": "X.Y.Z"}` | Start the update to that release through the install's updater |
| `GET /api/v2/system/update/speed` `?base=X.Y.Z` | Each route's request count, p50 and p95 since the install took its release (its first 2 minutes left out), and in the day before it left `base` (default the release before): route templates and times only. The release train's speed check ([Releasing](releasing.md)) reads it |
| `GET /api/v2/system/update` | How the update stands (`state`, `from`, `to`, `message`), the release `running`, and `computers`: online computers counted by state (`current`, `updating`, `needs_update`, `incompatible`, `unknown`) |

`GET /healthz` needs no key; its `release` is the release the server runs. Every other route answers `403`, the task
routes included, and a tasks key answers `403` on these. The update is recorded as started by the key
(`system.update.started` with actor `service:<id>`). The updater checks, snapshots and rolls back exactly as for the
owner's click ([Updates](updates.md#the-servers-own-updater)). `tico service-key list` shows each key's `scope`.

## Availability keys

An availability key lets a website or another team's app book with your team through an
[availability endpoint](availability.md). The owner and the admins make one, then list it on the endpoint:

```sh
tico service-key create --label "Acme website" --scope availability
tico availability update acme-demo --caller service:<key id>
```

It reaches these routes, and only on endpoints whose `callers` list it; any other endpoint answers `404`, and every other
route `403`:

| Route | |
|---|---|
| `GET /api/v2/availability/{slug}/slots` | Open times |
| `POST /api/v2/availability/{slug}/book` | Book one |
| `GET /api/v2/availability/{slug}/bookings/{id}` | Read a booking the key made, by its id or `request_id` |
| `PATCH`, `DELETE /api/v2/availability/{slug}/bookings/{id}` | Move or cancel a booking, with its `manage_token` or as the key that made it |

An availability key never lists bookings: it sits behind a public page, and a booking holds a guest's details.

## Bookings keys

A bookings key lets another system, such as your reporting, read an endpoint's bookings and do nothing else. The owner
and the admins make one, then list it on the endpoint beside the callers it has:

```sh
tico service-key create --label "Acme reporting" --scope bookings
tico availability update acme-demo --caller service:<website key id> --caller service:<reporting key id>
```

It reaches `GET /api/v2/availability/{slug}/bookings` only, on endpoints whose `callers` list it, archived ones
included; any other endpoint answers `404`, and every other route `403`. It gets what the endpoint's owner reads there:
each booking's times, host, status, live meeting link (`meet_url`) and what the rules said, and the guest's name, email,
answers and `context`. Keep it on a server.

## What a person sees

The task arrives like any other, added by Tico, which files it as it files a routine's tasks. Its first message ends
with a line naming the key: *Filed by Billing backend (service key).* The task's history shows each change the key made
as made by Tico.

## Security

- A tasks key works on `POST /api/v2/inbound/tasks` only, an update key on the four update routes only, an
  availability key on the slots, booking and single bookings of the endpoints that list it, and a bookings key on
  their lists of bookings. Anywhere else that needs a sign-in it is refused with `403`, the
  SQL page, MCP and the service key routes included. A tasks key is told only a task id and write flags; task contents, comments, links and attachments are never returned.
- A task marked private is refused with `403` before any update, reopen or close, even when this key filed it.
  A `create_only` call changes nothing, so it gets its usual answer: the id the key was given when it filed the task,
  with `created` and `changed` both `false`, and nothing that says the task is private.
- Tico keeps a hash of the key, never the key; SQL cannot read either.
- Revoking a key stops it at once. The tasks it filed stay. A new key has its own `key`s: work filed with the old key is
  not found with the new one, so close those tasks first, or let people close them.
- Tasks are filed by Tico itself, so a key does not carry its maker's access: it can give work to any active bot and any
  person on the roster. Keep it as you would any credential with that reach.
- The audit log has every key made (`service_key.create`), every call a tasks key makes (`service_key.use`, with the
  `key` and the task) and every revocation (`service_key.revoke`). For the other keys it has the updates they start and
  the bookings they make, move or cancel; a read, so all a bookings key does, only sets the key's `last_used_at`. A
  call the task rules refuse (a request's wording, an inactive bot) is recorded as a refusal under the key.
- A key made with a personal token stops with that token, so a leaked token leaves no key behind. Keys made signed in,
  and keys made before this rule, last until revoked.
