# pyright: strict
"""How Core reaches the channels under backend/modules/channels/ without importing them (scripts/landmines.py
`core-imports-module`). Each channel registers here what Core calls of it (backend/modules/channels/registration.py,
called by backend/api_routing.py register_modules), and Core reads it with `slack()`, `calendar()` or `mail()`.

Every process that serves Core registers first: create_app, `manage.py vault-rotate` and the test session. A process
that did not gets a LookupError naming the missing step, never a silent default, so a channel that is not there cannot
look connected or empty.

So far Slack, Calendar and Mail's mailbox access register; Mail's sending and postal mail, and Calls, are still imported
by Core and held at their count by the ratchet."""

from collections.abc import Iterable
from typing import Any, Protocol

MAILBOX_PROVIDER = "google_workspace"  # the `provider` of a Workspace mailbox row (migration 0092), Core's and Mail's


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
    """What Core needs of Mail (backend/modules/channels/mail/): who may use which mailbox (mailbox_access.py).
    `who` is an auth Identity, an actor string or a mailbox principal, as mailbox_access reads it."""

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
