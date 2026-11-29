# pyright: strict
"""How Core reaches the channels under backend/modules/channels/ without importing them (scripts/landmines.py
`core-imports-module`). Each channel registers here what Core calls of it (backend/modules/channels/registration.py,
called by backend/api_routing.py register_modules), and Core reads it with `slack()` or `calendar()`.

Every process that serves Core registers first: create_app, `manage.py vault-rotate` and the test session. A process
that did not gets a LookupError naming the missing step, never a silent default, so a channel that is not there cannot
look connected or empty.

So far Slack and Calendar register; Mail and Calls are still imported by Core and held at their count by the ratchet."""

from typing import Any, Protocol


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


_slack: Slack | None = None
_calendar: Calendar | None = None


def register_slack(channel: Slack) -> None:
    global _slack
    _slack = channel


def register_calendar(channel: Calendar) -> None:
    global _calendar
    _calendar = channel


def slack() -> Slack:
    if _slack is None:
        raise LookupError("Slack is not registered: call backend.api_routing.register_modules() first")
    return _slack


def calendar() -> Calendar:
    if _calendar is None:
        raise LookupError("Calendar is not registered: call backend.api_routing.register_modules() first")
    return _calendar
