# pyright: strict
"""How Core reaches the channels under backend/modules/channels/ without importing them (scripts/landmines.py
`core-imports-module`). Each channel registers here what Core calls of it (backend/modules/channels/registration.py,
called by backend/api_routing.py register_modules), and Core reads it with `slack()`, `calendar()` or `mail()`.

Every process that serves Core registers first: create_app, `manage.py vault-rotate` and the test session. A process
that did not gets a LookupError naming the missing step, never a silent default, so a channel that is not there cannot
look connected or empty.

So far Slack, Calendar and Mail register; Calls is still imported by Core and held at its count by the ratchet."""

from collections.abc import Iterable
from typing import Any, Protocol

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

    def person_zone(self, c: Any, person_id: str) -> str | None:
        """The person's calendar zone with no Google call (routing reads it inside a write); None when unknown."""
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

    def directory_mailboxes(self, c: Any, who: str, ids: Iterable[str]) -> list[str]:
        """Which of the requested mailbox ids feed Contacts and are readable by `who`."""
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

    def message_bot_changed(self, c: Any, person: Any, old_bot: Any, old_address: str, bot: Any) -> None:
        """A person's message bot was set: the new bot gets its grant, a bot that stopped loses the one it had."""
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

    def mailbox_listing(self, c: Any, who: Any) -> dict[str, Any]:
        """Settings' mailbox page for `who`: {admin, mine, shared, mailboxes}."""
        ...

    def sent_to(self, c: Any, mailbox: str, address: str) -> bool:
        """Whether `mailbox` ever wrote to `address` (Gmail's Sent)."""
        ...

    def normalize(self, msg: Any) -> dict[str, Any]:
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
        ...


_slack: Slack | None = None
_calendar: Calendar | None = None
_mail: Mail | None = None


def register_slack(channel: Slack) -> None:
    global _slack
    _slack = channel


def register_calendar(channel: Calendar) -> None:
    global _calendar
    _calendar = channel


def register_mail(channel: Mail) -> None:
    global _mail
    _mail = channel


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
