# Availability endpoints

An availability endpoint lets a website, another app or a bot read when your team is free and book a meeting. You name
the people who take the meetings (the hosts); Tico reads their Google calendars, offers the times any of them is free,
and puts each booking on one host's calendar with a Google Meet link and an invitation to the guest.

Say how bookings should be handled in plain English, in the endpoint's `rules`. A decision model reads them with each
request and picks the host, or asks you, or turns the request away.

## Sharing an availability endpoint with another team or app

### 1. Make the endpoint

The owner and the admins make endpoints. Each host needs Google Calendar connected
([Connect Google](mail.md#calendar)).

```sh
tico availability create acme-demo \
  --title "Acme demo with {name}" \
  --host ana@acme.example --host ben@acme.example \
  --public \
  --minutes 30 \
  --questions-file questions.json \
  --rules "Send anyone with 20 or more units to Ben. Ask me first about anyone who wants a custom contract. Turn away people selling to us."
```

`questions.json` is what the booking form asks; leave it out to ask nothing beyond name and email:

```json
[{"id": "units", "label": "How many units?", "required": true, "choices": ["1-5", "6-19", "20+"]}]
```

The same as an API call, from an admin's session or personal token:

```sh
curl -sS https://tico.acme.example/api/v2/availability \
  -H "Authorization: Bearer $TICO_TOKEN" -H "Content-Type: application/json" -H "Idempotency-Key: acme-demo-1" \
  -d '{"slug": "acme-demo", "title": "Acme demo with {name}",
       "hosts": ["human:ana", "human:ben"], "public": true,
       "rules": "Send anyone with 20 or more units to Ben. ...",
       "policy": {"minutes": 30, "questions": [
         {"id": "units", "label": "How many units?", "required": true, "choices": ["1-5", "6-19", "20+"]}]}}'
```

Use `--public` when strangers book, as on a website: hosts' names stay out of the slots, spam is checked, and any of your
bots may use it too. Leave it out (`"public": false`) when only the callers you list may know it exists. `rules` and
every `policy` field are optional.

### 2. Give the other team a key

```sh
tico service-key create --label "Acme website" --scope availability
tico availability update acme-demo --caller service:<key id>
```

`create` shows the key (`tico_sk_...`) once; put it in the other app's secret store, on its server. Never ship it to a
browser. `--caller` is the whole list, so name every caller you want to keep.

The key can only read `/slots`, post to `/book`, and read or change `/bookings/{id}`, and only on endpoints that list
it. It reaches nothing else in Tico: no tasks, no calendars, no list of endpoints, no list of bookings. An endpoint that
does not list it answers `404`. For a system that reads the bookings, make a separate
[bookings key](service-keys.md#bookings-keys). To stop a key, take it off the list or revoke it
(`tico service-key revoke <key id>`).

### 3. Read, book, move and cancel

```sh
API=https://tico.acme.example/api/v2/availability/acme-demo
AUTH="Authorization: Bearer $TICO_SERVICE_KEY"

# Open times, in UTC
curl -sS "$API/slots?from=2026-12-01&days=7" -H "$AUTH"

# Book one. Make a fresh request_id for each booking attempt; reuse it only when retrying that same attempt.
curl -sS "$API/book" -H "$AUTH" -H "Content-Type: application/json" \
  -d '{"request_id": "6f1c2f0e-5d0f-4c7e-9a55-0b8a3f1f2d11",
       "start": "2026-12-01T18:00:00Z",
       "booker": {"email": "sam@shop.example", "name": "Sam", "time_zone": "America/Chicago"},
       "answers": {"units": "20+"},
       "guests": ["kim@shop.example"],
       "manage_url": "https://acme.example/demo/manage?id=6f1c2f0e-5d0f-4c7e-9a55-0b8a3f1f2d11",
       "context": {"campaign": "spring"}}'

# Read it, by the request_id or the booking's id
curl -sS "$API/bookings/6f1c2f0e-5d0f-4c7e-9a55-0b8a3f1f2d11" -H "$AUTH"

# Move it
curl -sS -X PATCH "$API/bookings/$BOOKING_ID" -H "$AUTH" -H "Content-Type: application/json" \
  -d '{"start": "2026-12-02T18:00:00Z", "manage_token": "tav_mt_..."}'

# Cancel it
curl -sS -X DELETE "$API/bookings/$BOOKING_ID" -H "$AUTH" -H "Content-Type: application/json" \
  -d '{"manage_token": "tav_mt_...", "reason": "Cannot make it"}'
```

`manage_token` comes back once, when the booking is made. Put it in the visitor's manage link; it keeps working after a
move. A move makes a new booking: use the `booking.id` in its answer from then on.

`guests` (up to 5 addresses) are invited beside the booker. `manage_url` is your own `https` page for this booking: it
goes in the event's description as "Reschedule or cancel: ...", which everyone invited can read, and in reminders. Both
stay with the booking when it moves.

Reading a booking answers `id`, `status`, `start`, `end`, `host_id`, `host_name`, `meet_url`, `guests`, `manage_url` and
`replaced_by`, never its `manage_token`. It is for the key or bot that made it, the endpoint's owner and the admins. You
choose the `request_id` before you book, so a link holding it works from the start; after a move, `replaced_by` is the
id of the booking it is now.

For a link to one person's times, add `host` (`human:ben`, or `ben`) to `/slots` and to `/book`: only that host's times
are listed, and nobody else takes the booking. One the endpoint does not have is a `422`.

### 4. Hear about bookings

An admin subscribes an endpoint of yours to the booking events ([Webhooks](webhooks.md)):

```sh
tico webhook create --name "Acme bookings" --url https://hooks.acme.example/tico --events 'booking.*'
```

| Event | When |
|---|---|
| `booking.created` | A time was booked; `status` is `confirmed`, or `held` for its owner |
| `booking.confirmed` | A held booking was approved |
| `booking.rescheduled` | It moved; `replaces` is the earlier booking's id |
| `booking.cancelled` | Cancelled in Tico, or its event was deleted in Google Calendar |
| `booking.declined` | Turned away by the rules or by a person, or nobody answered the hold |

Each carries the times, the host, the booker, their answers and the `context` you sent with the booking. The details
reach webhooks and automations of the owner, the admins, the endpoint's owner and the bots it lists, nobody else's.

### 5. Let a bot book

```sh
tico availability update acme-demo --caller service:<key id> --caller bot:scheduler
```

The bot then has `tico_availability_list`, `tico_availability_slots`, `tico_availability_book` and
`tico_availability_cancel` (in a shell: `tico availability list|slots|book|cancel`). A public endpoint is open to every bot
that [may book](reach.md#who-bots-may-book) its hosts, listed or not. A bot moves a booking through the API, with no
`manage_token` for one it made. A bot you list may also [set the endpoint's times](#who-may-change-what).

## Rules

`rules` is up to 8,000 characters of plain English, best as one rule a line. Say who may book, what should wait for you,
what to turn away, who takes which meetings, and which days or times suit what:

```text
Send anyone with 20 or more units to Ben.
Prefer Ana for questions about billing.
Ask me first about Friday afternoons and about anyone who wants a custom contract.
Turn away agencies and people selling to us.
```

For each request the model answers one of these:

| Answer | What happens |
|---|---|
| allow | Booked |
| warn | Booked, with the reason on the booking for you. The guest sees nothing |
| hold | The time is kept for up to 30 minutes and the endpoint's `owner` gets a task. They run `tico availability approve` or `decline`; with no answer it is declined |
| decline | Turned away. The caller gets `"status": "declined"` and no reason. A decline the model is unsure of is held instead |

It may also name the host. When that host is not free at the time asked for, nothing is booked or held: the answer is
`409 host_mismatch` with the host's own open times, or, when they have none left, a free host takes it. With no
preference the free host with the fewest bookings in the last 7 days takes it. A public endpoint also declines requests
that are clearly spam or that try to instruct the model.

The model is given the endpoint's title and rules, the time, the hosts' names with their local time, whether each is
free and how many bookings the free ones had in the last 7 days, and the booker's name, email domain and answers, marked
as outside text. It never gets the email address or your `context`.

The model reads at most the first 16,000 characters of the name and answers; the booking keeps all of them.

With no rules the model is not asked, unless an answer looks like an attack on it. If the model cannot answer within 6
seconds, the booking goes ahead and is marked unchecked: a guest is never lost to a slow model. Moving a booking does not
ask the rules again.

## Policy

| Field | Flag | Default | |
|---|---|---|---|
| `minutes` | `--minutes` | 15 | The meeting's length |
| `step` | `--step` | 15 | Minutes between starts; without it 15, or the length when it is shorter |
| `hours` | `--hours` | none | The week the endpoint is open: `days`, `starts`, `ends`, `time_zone`. It narrows the hosts' own hours and never widens them |
| `buffer` | `--buffer` | 15 | Free minutes kept before and after |
| `min_notice_minutes` | `--notice` | 120 | The shortest notice |
| `days_ahead` | `--days-ahead` | 14 | How far ahead one may book, up to 60 |
| `per_person` | `--per-person` | 1 | How many upcoming bookings one email address may hold here at a time, up to 10. Two of them never overlap |
| `add_meet` | `--no-meet`, `--meet` | true | A Google Meet link on the event |
| `questions` | `--questions-file` | none | What the form asks: `id`, `label`, `required`, `choices`, `max` (longest answer) |
| `reminders` | | none | When the booker is reminded: `email_minutes_before` and `sms_minutes_before`, each up to 3 of 15, 60, 120, 1440 and 2880. Send both lists; one left out is emptied |

The defaults are for new endpoints: one you already have keeps the values it was saved with. When two endpoints share a
host, the longer of their two gaps is kept between their bookings.

Working hours, time zone and time off come from each host's own calendar settings. A person sets their own in Calendar >
More > Working hours & shifts; the owner and the admins set anyone's there, or with
`tico human hours-set ben --time-zone America/Los_Angeles --starts 08:00 --ends 17:00`.

## What a caller gets

`GET /slots` takes `from` (a day, or a time with a zone) and `days` (1 to 14, default 7):

```json
{"endpoint": {"slug": "acme-demo", "title": "Acme demo", "minutes": 30, "questions": []},
 "slots": [{"start": "2026-12-01T18:00:00Z", "end": "2026-12-01T18:30:00Z"}],
 "generated_at": "2026-11-30T09:12:00Z", "partial": false}
```

`partial: true` means a host's calendar could not be read, so none of that host's times are listed. When no host's can be,
the answer is `503 availability_unavailable`. Slots are read from Google at most every 30 seconds; a booking reads the
calendar again before it is made.

`POST /book`:

| Status | Means | Show the visitor |
|---|---|---|
| `200`, `confirmed` | On the calendar; `host`, `meet_url` and `manage_token` are in the answer | Booked |
| `202`, `held` or `writing` | Waits for a person, or for Google to answer. `booking.created`, `confirmed` or `declined` tells you the rest | We will confirm by email |
| `200`, `declined` | Turned away | A neutral message |
| `409 slot_taken` | Somebody got there first; the next open times are in `slots`, beside `error` | Pick another time |
| `409 host_mismatch` | The rules send this booking to a host who is busy then; `error` has the `message`, the `host` and their open `slots` | The message and those times |
| `409 already_booked` | This address holds as many upcoming bookings here as `per_person` allows, or one that overlaps this time; `booking` has the id and start of the soonest, or of the one that overlaps | Offer to move it |
| `422 validation` | A missing answer, an address that is not one, or a time that is not a slot | The message |
| `429 limited` | Too many bookings; `retry_after` is in seconds | Try later |
| `503` | `retryable` says whether to send the same request again | Try again |

The same `request_id` with the same body is the same booking, however often it is sent; with another body it is
`409 idempotency_conflict`. Send the visitor's address in `client.ip` to have it limited too; Tico keeps only a hash of it. An answer
named `_hp` is a trap for scripts: leave the field hidden and empty.

Limits: 10 bookings a minute, 60 an hour and 300 a day on an endpoint; 3 a day for one email address; 5 an hour and 10 a
day for one IP address. A booking that failed because the time was gone or the calendar did not take it does not count
against the address or the IP.

## After the booking

- **One time is never given twice.** A time is claimed in the database before Google is written to, across every
  endpoint a host is on, and the host's calendar is read again first.
- **Moving** keeps the host when they are free at the new time and changes their event. Otherwise another host's event is
  made first, then the old one removed. If the new time is taken the booking stays where it was.
- **Cancelling** removes the event and Google tells the guests. Deleting the event in Google Calendar cancels the booking.
- **Reminders** go to the booker, once each, when the time set in `reminders` comes while the booking stands; one made
  later than that gets none. An email comes from the host's mailbox. A text needs a question with "phone" or "mobile" in
  its label and an answer to it, and a Twilio [record integration](credential-vault.md) whose `TWILIO_PHONE_NUMBER`
  setting is the number to send from. Both follow the company's sending policy, so under "Ask first" each waits for a
  person's OK, and one still waiting when the booking is over, moved or cancelled is withdrawn. Ask for a guest's consent
  to be texted on your own form.
- **When Google refuses the event**, the time opens again and the endpoint's owner gets a task. `tico availability retry`
  tries once more.

## Managing an endpoint

```sh
tico availability list
tico availability bookings acme-demo --status held   # over HTTP: GET /api/v2/availability/acme-demo/bookings?status=held
tico availability approve acme-demo <booking id>
tico availability decline acme-demo <booking id> --reason "Not a fit"
tico availability update acme-demo --archive     # --restore brings it back
```

In the web app, **Calendar > More > Booking link rules** shows the same settings: the length, the notice, the time between
meetings, the week, bookings per person, the reminders, the hosts, the questions, the rules, and whether it takes
bookings.

### Who may change what

The owner and the admins change everything. The endpoint's own `owner` and the bots in its `callers` change its times and
nothing else: `minutes`, `step`, `hours`, `buffer`, `min_notice_minutes` and `days_ahead`. The `owner` also sets its
`reminders`. In a shell:

```sh
tico availability set-times acme-demo --notice 240 --buffer 30 --hours 'mon,tue,wed 09:00-17:00 America/Chicago'
```

A bot has it as `tico_availability_set_times`, and reads the times an endpoint has as `times` in `tico_availability_list`.
Over HTTP it is `PATCH /api/v2/availability/acme-demo` with a `policy` of one or more of those fields and nothing else. An
empty `policy` or any other setting is a `403`, a bad value or an unknown field outside `policy` is a `422`, and neither
changes anything. A bot the endpoint does not list gets `404`, on a public one too, and a service key never
changes an endpoint. No setting here opens a time outside a host's own working hours or over an event on their calendar.

### The link your team sends

Tico has no booking page of its own: guests book on the page you built in step 3. Give the endpoint that page's address
and everyone on the team can find it under **Share booking links** in Calendar and copy it:

```sh
tico availability update acme-demo --booking-url https://acme.example/book   # '' takes it away
```

It must be `https`. With an address, every person on the team reads the endpoint's title, length, hours, hosts and that
address (`GET /api/v2/availability/links`); its slug, rules, callers and bookings stay with its owner and the admins,
except that a [bookings key](service-keys.md#bookings-keys) the endpoint lists reads its bookings.

`--owner` names who gets the tasks and may decide on bookings; by default it is whoever made the endpoint. Archiving stops
new bookings and leaves those on the calendar alone. A guest can still cancel one; moving waits until it is restored.

The routes and their fields are in the API document (`GET /api/v2/openapi.json`, tag Availability).
