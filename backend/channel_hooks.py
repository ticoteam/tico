# pyright: strict
"""How Core reaches the channels under backend/modules/channels/ without importing them (scripts/landmines.py
`core-imports-module`). Each channel registers here what Core calls of it (backend/modules/channels/registration.py,
called by backend/api_routing.py register_modules), and Core reads it with `slack()`, `calendar()`, `mail()` or
`calls()`.

Every process that serves Core registers first: create_app, `manage.py vault-rotate` and the test session. A process
that did not gets a LookupError naming the missing step, never a silent default, so a channel that is not there cannot
look connected or empty.

Slack, Calendar, Mail and Calls (with Meetings) all register.

The few words Core and Calls share (a voice runner's capability, a closed lease's answer, a gathered turn's source key)
are Core's, here, and Calls imports them: Core reads them at import time, a route's signature included."""

from collections.abc import Callable, Iterable
from typing import Any, Literal, Protocol

from fastapi import APIRouter

VOICE_CAPABILITY = "voice_sessions_v1"  # a runner that holds a call's resident voice session says so
CLOSED_COMPLETION: dict[str, Any] = {"outcome": "interrupted", "message": None}  # a closed call lease's answer
VoicePhase = Literal["ready", "busy", "restart"]  # what the resident voice session asks its inputs for
MEETING_AUDIENCE_REFUSAL = "Someone who would see this isn't in the meeting"  # a meeting task's audience is wider
GATHERED_SOURCE = "turn:"  # a gathered 1:1 turn's source_key: "turn:<its last piece's transcript seq>"

MAILBOX_PROVIDER = "google_workspace"  # the `provider` of a Workspace mailbox row (migration 0092), Core's and Mail's

# Mail's values Core reads when it loads, before any channel registered; Mail reads them from here too.
MAX_RAW_EMAIL = 24 * 1024 * 1024  # bytes: the largest raw email Tico composes or sends (email_content.MAX_RAW)
POSTAL_TRIGGER = "_mail"  # HQ's per-delivery trigger for postal mail on the system relay; no address can reach it
NEEDS_OWNER_LABEL = "hub/needs-owner"  # the Gmail label of a message an automation left for its owner


class Failure(Exception):
    """Something in Mail went wrong (a bad value, a bad attachment). `msg` says what, `hint` what to do. Mail raises it
    as mail_lib.Failure; Core raises and catches it from here. The class keeps its name: a routine's failure words are
    picked by it (system_routines.FAILURE_WORDS)."""

    def __init__(self, msg: str, hint: str = "", status: int | None = None) -> None:
        super().__init__(msg)
        self.msg, self.hint, self.status = msg, hint, status


class Refused(Failure):
    """A hub policy refused a mail action (mail_lib.Refused)."""


class Slack(Protocol):
    """What Core needs of Slack (backend/modules/channels/slack/)."""

    @property
    def silent_seconds(self) -> int:
        """How long a connected gateway may go without rewriting its Health line before Health says Can't tell."""
        ...

    def status(self, c: Any) -> dict[str, Any]:
        """The gateway's state for Settings, Health and Diagnostics: configured, state, never a token."""
        ...

    def listing(self, c: Any) -> list[dict[str, Any]]:
        """Every channel on the team's list (Settings > Tools > Slack), with its readers."""
        ...

    def channel_map(self, c: Any, settings: Any) -> dict[str, dict[str, Any]]:
        """{channel id: {name, purpose, post, readers}} for the listed channels that have an id."""
        ...

    def reply_in_thread(
        self, c: Any, bot: str, channel: str, thread_ts: str, text: str, *, task_id: str, key: str
    ) -> int:
        """Queue `bot`'s reply in a Slack thread, as the bot's own post with its checks; 1 when a post was queued."""
        ...


class Calendar(Protocol):
    """What Core needs of Calendar and its Google sync (backend/modules/channels/calendar/)."""

    def connected(self, c: Any, address: str) -> bool:
        """Whether the server holds a credential for `address`'s Google calendar."""
        ...

    def events(self, c: Any, address: str, start: Any, end: Any, *, limit: int) -> list[Any]:
        """`address`'s own Google calendar between start and end, read live as that mailbox."""
        ...

    def insert(self, c: Any, address: str, fields: dict[str, Any], *, event_id: str) -> dict[str, Any]:
        """Make the event on `address`'s own Google calendar with a fixed id, sending no invitations; Google's event."""
        ...

    def get(self, c: Any, address: str, event_id: str) -> dict[str, Any]:
        """Google's own event on `address`'s calendar, as its writer reads it back."""
        ...

    def meeting_url(self, raw: dict[str, Any]) -> str:
        """The join link in a Google event, or ''."""
        ...

    def booked(self, c: Any, actor: str, address: str, event_id: str, raw: dict[str, Any], end: str) -> None:
        """A booking Tico just made: the watcher knows it as Tico's own write, and calendar.event.created is emitted."""
        ...

    def watch(self, store: Any, budget: Any) -> int:
        """One pass of the Google calendars' own changes (the calendar_watch worker)."""
        ...

    def purge_cancelled(self, c: Any, now: str) -> int:
        """Remove cancelled events 90 days after they were cancelled (the daily clean-up)."""
        ...

    def working_at(self, person: Any, at: Any, zone: str | None) -> bool:
        """Whether `at` is inside the person's effective working hours in `zone`."""
        ...


class Mail(Protocol):
    """What Core needs of Mail (backend/modules/channels/mail/): who may use which mailbox (mailbox_access.py), reading,
    settings, sending, letters and postal mail. `who` is an auth Identity, an actor string or a mailbox principal, as
    mailbox_access reads it."""

    def principal(self, c: Any, who: Any) -> Any:
        """The mailbox principal behind `who`: its `kind` ("person", "bot" or "none") and `id`."""
        ...

    def level(self, c: Any, who: Any, address: str) -> str:
        """ "none", "read" or "read_write": what `who` holds on this mailbox now."""
        ...

    def may(self, c: Any, who: Any, address: str) -> dict[str, bool]:
        """{read, organize, send, change_calendar, draft}: the level capped by the company's What Tico may do."""
        ...

    def mailboxes_for(self, c: Any, who: Any, min_level: str = "read") -> list[dict[str, Any]]:
        """The mailboxes `who` holds at least `min_level` on: [{id, address, kind, person_id, level, may}]."""
        ...

    def levels_for(self, c: Any, who: Any, min_level: str = "read") -> dict[str, str]:
        """{address: level} for `mailboxes_for`."""
        ...

    def row(self, c: Any, address: str) -> Any:
        """The mailbox row at `address`, or None."""
        ...

    def row_by_id(self, c: Any, mailbox_id: str) -> Any:
        """The mailbox row with this id, or None."""
        ...

    def intake_readers(self, who: Any) -> tuple[str, ...]:
        """The actors a saved intake automation needs inbox access for: the person and any delegated actor."""
        ...

    def readable_intake_inboxes(self, c: Any, who: Any) -> set[str]:
        """The mailbox ids every intake reader of `who` may read."""
        ...

    def may_show_setup(self, c: Any, auth: Any, who: Any, setup_id: str) -> bool:
        """Whether `who` may put a mail setup's Confirm card in a message (`refs.shows`, backend/connect_cards.py)."""
        ...

    def has_setup_card(self, c: Any, setup_id: str, actor: str) -> bool:
        """Whether Tico already posted this setup's Confirm card to `actor`."""
        ...

    def mandate_reply(self, c: Any, message_id: str, text: str) -> dict[str, Any] | None:
        """What a reply with `text` to this message answers, when Tico asked a person there to sign a mailbox mandate:
        {draft, yes}, `yes` when it is the word yes alone. None for any other message."""
        ...

    def person_wrote(self, c: Any, typed: Any, message: Any, answers: Any) -> None:
        """A message was just written: a reply to a mandate's draft (`answers`) is answered, and one its signer typed to
        the agent is noted. `typed` is what the request says of it (hubdb_messages.typed_by), None when no person did."""
        ...

    def mandate_yes_lost(self, c: Any, who: Any, message_id: str, text: str, held: bool) -> None:
        """A reply that was not written (`held` by a company rule, or refused): a yes to a mandate's draft is answered."""
        ...

    def turned_away(self, store: Any, who: Any, path: str, problem: Any) -> None:
        """The request guard refused this caller's write before its route ran: a try at signing or ending a mandate is
        recorded."""
        ...

    def mandate_reply_edited(self, c: Any, message: Any) -> None:
        """A message was just edited: one that now says yes to a mandate's draft signs nothing, and is told so."""
        ...

    def action_refusal(
        self, c: Any, owner: Any, mailbox: str, action: str, args: Any = None, *, queued: bool = False
    ) -> str | None:
        """Why an automation of `owner` may not have Tico carry out `action` on `mailbox`, or None when it may."""
        ...

    def company_domains(self, c: Any) -> list[str]:
        """The company's email domains."""
        ...

    def feeds_directory(self, c: Any, row: Any) -> bool:
        """Whether this mailbox row's mail feeds the Directory."""
        ...

    def bot_mailboxes(self, c: Any) -> dict[str, list[str]]:
        """{bot id: [address]}: the addresses `mailboxes_for` lists for every bot at once."""
        ...

    def link_person(self, c: Any, person_id: str, email: str) -> Any:
        """A person joined with verified `email`: a personal mailbox awaiting them becomes theirs; the row or None."""
        ...

    def message_bot_mailbox(self, c: Any, person: Any, bot: str) -> str:
        """The address `bot` reads for `person` as their message bot."""
        ...

    def bot_archived(self, c: Any, bot: str) -> None:
        """The bot's mail setups end: an active one is revoked as one step, a proposal voided (mail_setup.end_for)."""
        ...

    def person_left(self, c: Any, person_id: str) -> None:
        """The mail setups on the person's own mailboxes end, as `bot_archived`'s do."""
        ...

    def message_bot_changed(self, c: Any, person: Any, old_bot: Any, old_address: str, bot: Any) -> None:
        """A person's message bot was set: the new bot gets its grant, a bot that stopped loses the one it had."""
        ...

    def person_mailboxes(self, c: Any, roster: Any = None) -> list[dict[str, Any]]:
        """The mailboxes that stand for people, [{address, person_id, bot, declared}]: each message bot's mailbox, then
        each active personal mailbox of someone on the team (`bot` empty)."""
        ...

    def ensure_own_mailboxes(
        self, c: Any, wanted: Iterable[tuple[str, str]], *, connection: str, created_by: str
    ) -> list[dict[str, Any]]:
        """Each (person id, address) pair's own mailbox row, made active when missing, for a team member's own email."""
        ...

    # Reading mail (mail.py, mailboxes.py, mail_facts.py, mail_lib/gmail.py)

    def visible_addresses(self, c: Any, who: Any) -> list[str]:
        """The mailbox addresses whose mail `who` may see in Tico."""
        ...

    def can_access(self, c: Any, who: Any) -> bool:
        """Whether `who` may open Mail at all."""
        ...

    def live_message_public(self, mailbox: str, item: Any, domains: Any) -> dict[str, Any]:
        """A message read live from Gmail, as the messaging pages show it."""
        ...

    def inbox_mail(
        self,
        c: Any,
        who: Any,
        *,
        demo: bool = False,
        refresh: bool = False,
        modes: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """The Inbox's Mail lane: {status, mailbox, threads}, unread INBOX threads from the person's enabled mailboxes
        as metadata alone, kept in memory for half an hour (inbox_mail.lane)."""
        ...

    def inbox_mail_prepare(
        self,
        c: Any,
        who: Any,
        *,
        demo: bool = False,
        refresh: bool = False,
        modes: dict[str, str] | None = None,
        warm_only: bool = False,
    ) -> dict[str, Any]:
        """Phase 1 of the Inbox's Mail lane: resolve enabled mailboxes and OAuth tokens for cold ones inside a short
        DB read, with no Gmail HTTP (inbox_mail.prepare). `warm_only` leaves cold mailboxes out, resolving no token."""
        ...

    def inbox_mail_fetch(self, plan: dict[str, Any]) -> dict[str, Any]:
        """Phase 2 of the Inbox's Mail lane: fetch cold mailboxes from Gmail with no SQLite connection held, coalescing
        concurrent fetches per `(address, gen)` (inbox_mail.fetch)."""
        ...

    def inbox_mail_finish(self, c: Any, plan: dict[str, Any], fetched: dict[str, Any]) -> dict[str, Any]:
        """Phase 3 of the Inbox's Mail lane: apply DB pre-filters against the current snapshot and return
        `{status, mailbox, threads}` (inbox_mail.finish)."""
        ...

    def inbox_mail_owns(self, c: Any, who: Any, mailbox_id: str, modes: dict[str, str] | None = None) -> bool:
        """Whether a Mail lane item's mailbox is enabled in `who`'s Inbox (inbox_mail.owns)."""
        ...

    def inbox_mail_allowed_ids(self, c: Any, who: Any, modes: dict[str, str] | None = None) -> set[str]:
        """Set of mailbox ids `who` may read in their Inbox now (inbox_mail.allowed_ids)."""
        ...

    def inbox_mail_own_senders(self, c: Any, who: Any) -> dict[str, str]:
        """{address: "you" | "company"}: senders whose mail the Inbox hides for `who`, their own addresses and the
        company's own shared or agent inboxes (inbox_mail.own_senders)."""
        ...

    def inbox_mail_heard(self, mailbox: str) -> None:
        """The mailbox changed (new mail heard, or Tico organized it): the next Inbox reads it again."""
        ...

    def inbox_mail_archive(self, c: Any, who: Any, mailbox_id: str, thread_id: str) -> list[str]:
        """Reversibly archive one personal-mailbox thread in Gmail (remove INBOX) when `who` has organize access and
        the thread is not `needs_owner`; returns the archived message ids (or [])."""
        ...

    def inbox_mail_snapshot(
        self, c: Any, who: Any, mailbox_id: str, thread_id: str, modes: dict[str, str] | None = None
    ) -> tuple[str, str, str, bool, int] | None:
        """Read a Gmail thread the caller may read and return `(subject, quoted_snapshot, address, was_personal,
        msg_count)` for a Team side chat."""
        ...

    def taint_personal_read(self, store: Any, who: Any, mailbox: str) -> None:
        """Personal mail's words reached `who` (`mailbox` was personal when read): an Assistant turn is tainted, without
        reading the mailbox's kind again."""
        ...

    def mailbox_listing(self, c: Any, who: Any) -> dict[str, Any]:
        """Settings' mailbox page for `who`: {admin, mine, shared, mailboxes}."""
        ...

    def sent_to(self, c: Any, mailbox: str, address: str) -> bool:
        """Whether `mailbox` ever wrote to `address` (Gmail's Sent)."""
        ...

    def normalize(self, msg: Any, *, load_body: Callable[[str], dict[str, Any] | None] | None = None) -> dict[str, Any]:
        """A Gmail API message as Tico's message fields."""
        ...

    def dkim_tags(self, value: str) -> dict[str, str]:
        """The tags of a DKIM-Signature header."""
        ...

    def label_name(self, name: object) -> str:
        """The Gmail label Tico uses for a tag."""
        ...

    # Mail settings (mail_settings.py)

    def require_person(self, who: Any) -> None:
        """Refuse unless `who` is a person acting as themselves (Mail sending and Google's Send mail)."""
        ...

    def message_sender_can_approve_send(self, c: Any, auth: Any, row: Any) -> bool:
        """Whether a chat message's sender may OK the email it asks to send."""
        ...

    # Sending (email_sending.py, mail_lib/compose.py, mail_actions.py)

    def sends_on_own(self, c: Any, bot: str) -> bool:
        """Whether this bot's own sending switch is on."""
        ...

    def send_policy(self, c: Any, mailbox: str = "", bot: str = "") -> dict[str, Any]:
        """The send policy that holds for this mailbox or bot: {mode, ...}."""
        ...

    def compose(self, to: Any, subject: str, text: str, *, from_addr: str) -> str:
        """A raw email from `from_addr`."""
        ...

    def with_invitation(
        self, raw: str, event: Any, organizer: str, attendees: Any, start: Any, end: Any, summary: str
    ) -> str:
        """`raw` with the calendar invitation for `event` attached."""
        ...

    def letters_cap(self, c: Any) -> dict[str, Any]:
        """The company Letters out monthly cap and month-to-date spend in USD."""
        ...

    def set_letters_cap(self, c: Any, auth: Any, who: Any, monthly_cap_micros: int | None) -> dict[str, Any]:
        """Owner or admin sets or clears the company Letters out monthly cap (microdollars)."""
        ...

    def classify(self, app: Any, store: Any, raw: str, mailbox: str) -> dict[str, Any]:
        """How the send policy reads this raw email from `mailbox`."""
        ...

    def enqueue(
        self, c: Any, auth: Any, actor: Any, fields: dict[str, Any], classification: Any, **options: Any
    ) -> dict[str, Any]:
        """Queue an email (`fields` as email_sending.Enqueue takes them); the queued send."""
        ...

    def drain_sends(self, store: Any, auth: Any, budget: Any) -> Any:
        """One pass of the email queue (the email worker)."""
        ...

    def record_bounces(self, c: Any, mailbox: str, sender: str, body: Any) -> Any:
        """A bounce Gmail delivered: the sends it names are marked."""
        ...

    def email_ok_given(self, c: Any, grant: Any, ctx: Any) -> object:
        """An email send's OK was given (task_asks)."""
        ...

    def turn_task(self, c: Any, who: Any) -> str | None:
        """The task of a bot's current turn, or None."""
        ...

    def held_changed(self, c: Any, task_id: str) -> None:
        """A matter's key dates changed: a send held for them reads its day again."""
        ...

    def task_closed(self, c: Any, task_id: str) -> None:
        """A task closed: an email still to go for it, or whose OK waits on it, is canceled."""
        ...

    def sends_for_tasks(self, c: Any, ids: Any) -> dict[str, Any]:
        """{task id: its email send}, for the task lists."""
        ...

    def send_dates_sql(self) -> str:
        """The SQL column (on `outbound_email s`) listing a queued send's matter dates, for `latest_bound`."""
        ...

    def latest_bound(self, values: Any) -> str:
        """The latest of a send's matter dates."""
        ...

    def perform_action(self, store: Any, row: Any, actor: str, app: Any) -> dict[str, Any]:
        """Carry out an automation's draft, send, forward or unsubscribe."""
        ...

    # Letters (letters.py) and postal mail (postal_mail.py)

    def letter_ok_given(self, c: Any, grant: Any, ctx: Any) -> object:
        """A letter's OK was given (task_asks)."""
        ...

    def letter_blob_access(self, c: Any, auth: Any, who: Any, blob_id: str) -> bool | None:
        """For a letter's source or proof: whether `who` may read it; None when the blob is no letter's."""
        ...

    def letter_outbox_access(self, c: Any, auth: Any, who: Any, row: Any = None) -> bool:
        """Whether `who` may see the letters outbox (or this letter's row in it)."""
        ...

    def letter(self, c: Any, auth: Any, who: Any, ident: str, *, metadata: bool = False) -> dict[str, Any]:
        """The letter `who` may read; Problem when not."""
        ...

    def letter_public(self, row: Any) -> dict[str, Any]:
        """A letter as the API shows it."""
        ...

    def letter_bot_reader(self, c: Any, actor: str, row: Any) -> bool:
        """Whether this bot may read the letter's content."""
        ...

    def scan_access(self, c: Any, auth: Any, who: Any, blob_id: str) -> bool | None:
        """For a postal scan: whether `who` may read it; None when the blob is no scan."""
        ...

    def scan_granted(self, c: Any, actor: str, blob_id: str) -> bool:
        """Whether a scan's explicit Read grant names `actor`."""
        ...

    def scans_sql(self) -> str:
        """The query postal mail reads a blob's scans with (read_cache primes it)."""
        ...

    def letter_arrived(self, c: Any, body: Any, delivery: str) -> Any:
        """A postal delivery the system relay carried: the letter is kept."""
        ...

    def scan_emailed(self, c: Any, item: Any) -> bool:
        """A scan another provider emailed to the mail-intake inbox becomes a letter; whether it did."""
        ...

    def finance_templates(self) -> tuple[str, ...]:
        """The bot templates that receive postal mail as the Finance bot."""
        ...

    def finance_bot(self, c: Any) -> Any:
        """The bot postal mail goes to, or None."""


class Calls(Protocol):
    """What Core needs of Calls and Meetings (backend/modules/channels/calls/)."""

    # Who reads a call, a meeting and the tasks they made (auth, hubdb, events, live_privacy).
    def auth(self) -> Any:
        """The Auth the calls routes were installed with, or None before they were."""
        ...

    def call_readable(self, c: Any, actor: str, thread_id: str) -> bool:
        """Whether `actor` may read the call's thread, and so hear the call in it."""
        ...

    def attachment_standing(self, c: Any, joined_by: str, thread_id: str, slug: str) -> bool:
        """Whether a bot attached by `joined_by` still answers to that person's access."""
        ...

    def participant_access_sql(self, c: Any, actor_sql: str) -> str:
        """SQL true for a task a meeting's participant `actor_sql` may read as a participant."""
        ...

    def participant_tasks(self, c: Any, actor: str) -> frozenset[str]:
        """The tasks `actor` reads as a meeting's participant."""
        ...

    def follow_up_reader_sql(self, c: Any, actor: str) -> str:
        """SQL true for a call follow-up task whose source thread `actor` may read."""
        ...

    def follow_up_reader(self, c: Any, actor: str, task_id: str) -> bool:
        """Whether `actor` reads the call follow-up task through its source thread."""
        ...

    def meeting_task_events(self, c: Any, who: Any, rows: list[Any]) -> tuple[list[Any], dict[Any, Any]]:
        """The task change rows `who` may see, and the meeting links among them."""
        ...

    def check_audience(
        self,
        c: Any,
        auth: Any,
        who: Any,
        owner: str,
        *,
        record: dict[str, Any] | None = None,
        live_id: str | None = None,
        roles: Any = None,
        readers: Any = (),
        requester: str | None = None,
        allow_bot: bool = False,
    ) -> Any:
        """A task made from a live or saved meeting: which participants read it (None when nobody is added). Refuses an
        audience wider than the meeting's (MEETING_AUDIENCE_REFUSAL)."""
        ...

    def grant_audience(self, c: Any, task_id: str, participants: Any, author: str) -> None:
        """The participants `check_audience` passed read the task filed from the meeting."""
        ...

    # Imported meetings (media, imports, context_search, updates).
    def meeting(self, c: Any, rid: str) -> dict[str, Any] | None:
        """The imported meeting `rid`, or None."""
        ...

    def save_meeting(self, c: Any, meta: dict[str, Any], transcript: str, notes: str, *, readable: Any) -> None:
        """One meeting row and one immutable version of it."""
        ...

    def filed_for(self, record: dict[str, Any], who: Any) -> bool:
        """Whether the meeting was filed for `who` by address."""
        ...

    def meeting_context(self, record: dict[str, Any]) -> str:
        """The meeting's calendar and delivery context as text."""
        ...

    def initial_review(self, c: Any, who: Any) -> str:
        """'live' when `who` shares new meetings at once, else 'pending'."""
        ...

    def announce(self, c: Any, auth: Any, rid: str, meta: dict[str, Any]) -> None:
        """Publish a shared transcript once, in the transaction that makes it live."""
        ...

    def revoke_saved(self, c: Any, rid: str) -> None:
        """A saved meeting's pushed items and tasks lose what they read of its old version."""
        ...

    def redact(self, c: Any, who: Any, auth: Any, value: Any) -> Any:
        """A meetings answer with current task access applied, a replayed receipt included."""
        ...

    def importers(self) -> dict[str, dict[str, Any]]:
        """{source: its spec (name, interval, ...)} for each meeting importer."""
        ...

    def importer_status(self, enabled: bool, health: Any, interval: Any, now: str) -> str:
        """An importer's state from its setting and its service_health row."""
        ...

    def importer_error(self, code: str) -> str:
        """The words for an importer's error code, or ''."""
        ...

    def importer_routes(self, app: Any, importer: Any) -> APIRouter:
        """The meeting importers' router, its importer check kept on the app (backend/imports.py adds its routes)."""
        ...

    # Live meetings and voice calls on a runner (execution, fleet_runner_routes).
    def turn_config(
        self,
        c: Any,
        settings: Any,
        config: Any,
        bot: str,
        rid: Any,
        runner_id: Any,
        job_id: Any,
        turn_id: Any,
        *,
        preview: bool,
    ) -> Any:
        """The model a live-meeting turn runs on."""
        ...

    def claim_turn(self, c: Any, rid: Any, turn_id: Any, bot: str, *, auth: Any, job: str) -> dict[str, Any]:
        """Claim a live-meeting turn for a runner job's lease."""
        ...

    def drop_turn(self, c: Any, rid: str, turn: Any, reason: str) -> None:
        """A live-meeting turn nobody will answer ends with `reason`."""
        ...

    def complete_turn(self, c: Any, rid: Any, turn_id: Any, bot: str, text: str, outcome: str, **fields: Any) -> None:
        """A runner's answer to a live-meeting turn."""
        ...

    def closed_attempt(self, c: Any, aid: str) -> bool:
        """Whether a voice call closed the attempt's lease."""
        ...

    def recover(self, c: Any, attempt: Any) -> bool:
        """Requeue a resident voice lease after a computer restart; True when it did."""
        ...

    def standing(self, c: Any, call_id: str, bot: str, job_id: str) -> Any:
        """The voice call's standing for this bot's job, or None."""
        ...

    def dispatch_pending(self, c: Any, rid: str, bot: str) -> None:
        """Unsent resident utterances become durable deliveries."""
        ...

    def is_voice(self, c: Any, meeting_id: str | None) -> bool:
        """Whether the live meeting is a Tico Meet call that speaks its replies."""
        ...

    def voice_model(self, model: str | None) -> dict[str, Any] | None:
        """The model's spec when it runs voice sessions, else None."""
        ...

    def accepts_runner(self, spec: dict[str, Any], capabilities: list[str]) -> bool:
        """Whether a runner with `capabilities` can hold the voice session for `spec`."""
        ...

    def voice_inputs(
        self, c: Any, attempt: Any, call_id: str, auth: Any, *, phase: VoicePhase, if_idle: bool
    ) -> dict[str, Any] | None:
        """The resident voice session's next inputs."""
        ...

    def voice_output(
        self, c: Any, attempt: Any, origin: dict[str, Any], events: list[tuple[str, dict[str, Any]]]
    ) -> None:
        """The resident voice session's output events."""
        ...

    def finish_voice(self, c: Any, rid: str, aid: str) -> None:
        """The voice lease's claimed turns end with the lease."""
        ...

    # Process wiring (store, web_push).
    def started(self, c: Any) -> None:
        """Calls' own step at Store.initialize: a meeting left waiting on capture is finished with what it has."""
        ...

    def add_ring_hook(self, hook: Callable[[Any, str, list[str], dict[str, str]], None]) -> None:
        """Add a way to ring a call's people (once, however often it is added)."""
        ...


class InboxSourceProvider(Protocol):
    """One pluggable Inbox source provider (Email, Slack, or any future channel/feed). Core queries the registered
    providers generically without knowing any connector's schema or tables."""

    @property
    def provider(self) -> str: ...
    @property
    def label(self) -> str: ...
    @property
    def default_mode(self) -> str: ...
    @property
    def modes(self) -> tuple[str, ...]: ...
    @property
    def max_enabled(self) -> int | None: ...

    def list_sources(self, c: Any, auth: Any, who: Any, saved_modes: dict[str, str]) -> list[dict[str, Any]]:
        """Readable sources for `who` under this provider, each shaped as `answers.InboxSource`."""
        ...

    def thread_roots(self, c: Any, root_ids: list[str]) -> dict[str, str]:
        """For thread-backed providers: `{root_id: source_id}` for every root in `root_ids` owned by this provider."""
        ...


_slack: Slack | None = None
_calendar: Calendar | None = None
_mail: Mail | None = None
_calls: Calls | None = None
_inbox_sources: dict[str, InboxSourceProvider] = {}


def register_inbox_source(source: InboxSourceProvider) -> None:
    _inbox_sources[source.provider] = source


def inbox_sources() -> list[InboxSourceProvider]:
    return list(_inbox_sources.values())


def register_slack(channel: Slack) -> None:
    global _slack
    _slack = channel


def register_calendar(channel: Calendar) -> None:
    global _calendar
    _calendar = channel


def register_mail(channel: Mail) -> None:
    global _mail
    _mail = channel


def register_calls(channel: Calls) -> None:
    global _calls
    _calls = channel


def slack() -> Slack:
    if _slack is None:
        raise LookupError("Slack is not registered: call backend.api_routing.register_modules() first")
    return _slack


def calendar() -> Calendar:
    if _calendar is None:
        raise LookupError("Calendar is not registered: call backend.api_routing.register_modules() first")
    return _calendar


def mail() -> Mail:
    if _mail is None:
        raise LookupError("Mail is not registered: call backend.api_routing.register_modules() first")
    return _mail


def calls() -> Calls:
    if _calls is None:
        raise LookupError("Calls is not registered: call backend.api_routing.register_modules() first")
    return _calls


def started(c: Any) -> None:
    """The channels' own steps at Store.initialize, which registers the modules first in every process (the server, a
    standalone backup restore, `manage.py init`, the redesign migration's copy). Unregistered is a LookupError, so a
    step can never be skipped silently."""
    calls().started(c)
