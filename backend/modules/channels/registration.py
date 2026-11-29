# pyright: strict
"""The channels plug into Core here. Core imports nothing under backend/modules/ (scripts/landmines.py
`core-imports-module`): Core names what it needs of a channel in backend/channel_hooks.py, and `register` fills it.
backend/api_routing.py `register_modules` calls it once a process; calling it again changes nothing.

- Slack: its state (Settings' connections, Health, Diagnostics), its channel list (who may read which channel, for
  automations and the messaging pages) and a reply in a task's Slack thread (release close-out).
- Mail: who may use which mailbox (mailbox_access.py), for every Core check on a mailbox: automations, intake,
  connectors, access, threads, sql, the Directory.
- Calendar: the appointment routes' live read and booking on Google (backend/connectors.py), the calendar_watch
  worker (backend/drains.py), the daily purge of cancelled events and a person's working hours for routing.

Slack's Socket Mode gateway and Calendar's routes are installed by backend/app.py and backend/api_routing.py.

Each method reads its channel's module when it runs, not when it registered, so the function that runs is always the
module's current one (a test's patch of gcal_live included)."""

from collections.abc import Iterable
from typing import Any

from backend import channel_hooks

from .calendar import calendar_api, calendar_events, calendar_store, gcal_live, gcal_watch
from .mail import mailbox_access
from .slack import slack_app, slack_bots, slack_channels

_calendar_api: Any = calendar_api  # untyped or loosely typed modules, used with the types they have
_calendar_events: Any = calendar_events
_calendar_store: Any = calendar_store
_gcal_live: Any = gcal_live
_gcal_watch: Any = gcal_watch
_mailbox_access: Any = mailbox_access
_slack_app: Any = slack_app
_slack_bots: Any = slack_bots
_slack_channels: Any = slack_channels


class Slack:
    def status(self, c: Any) -> dict[str, Any]:
        return _slack_app.status(c)

    def listing(self, c: Any) -> list[dict[str, Any]]:
        return _slack_channels.listing(c, None)

    def channel_map(self, c: Any, settings: Any) -> dict[str, dict[str, Any]]:
        return _slack_channels.channel_map(c, settings)

    def reply_in_thread(
        self, c: Any, bot: str, channel: str, thread_ts: str, text: str, *, task_id: str, key: str
    ) -> int:
        SB = _slack_bots
        SB.need(c, bot, SB.slack_entry(c, None, bot), "post")
        SB.not_onboarding(c, bot)
        entry = SB.postable(c, None, channel)
        return int(
            SB.queue_post(c, bot, entry, thread_ts, SB.check_text(text), task_id=task_id, occurrence_key=key)["created"]
        )


class Calendar:
    def connected(self, c: Any, address: str) -> bool:
        return bool(_gcal_live.connected(c, address))

    def events(self, c: Any, address: str, start: Any, end: Any, *, limit: int) -> list[Any]:
        return list(_gcal_live.events(c, address, address, start, end, limit=limit))

    def insert(self, c: Any, address: str, fields: dict[str, Any], *, event_id: str) -> dict[str, Any]:
        return _gcal_live.insert_raw(c, address, address, fields, send_updates="none", event_id=event_id)

    def get(self, c: Any, address: str, event_id: str) -> dict[str, Any]:
        return _gcal_live.get_raw(c, address, address, event_id)

    def meeting_url(self, raw: dict[str, Any]) -> str:
        return str(_gcal_live.meeting_url(raw))

    def booked(self, c: Any, actor: str, address: str, event_id: str, raw: dict[str, Any], end: str) -> None:
        sequence = raw.get("sequence")
        written_end: Any = raw.get("end") or {}
        _gcal_watch.own_write(
            c,
            address,
            event_id,
            sequence=sequence if isinstance(sequence, int) else None,
            end=written_end.get("dateTime") or end,
        )
        _calendar_events.emit(
            c,
            actor,
            "created",
            event_id,
            _calendar_events.google_detail(address, "google:" + address + ":" + event_id),
            mailbox=address,
        )

    def watch(self, store: Any, budget: Any) -> int:
        return int(_gcal_watch.tick(store, budget=budget))

    def purge_cancelled(self, c: Any, now: str) -> int:
        return int(_calendar_store.purge_cancelled(c, now))

    def person_zone(self, c: Any, person_id: str) -> str | None:
        return _calendar_api.person_zone(c, person_id)

    def working_at(self, person: Any, at: Any, zone: str | None) -> bool:
        return bool(_calendar_api.working_at(person, at, zone))


class Mail:
    def principal(self, c: Any, who: Any) -> Any:
        return _mailbox_access.principal(c, who)

    def level(self, c: Any, who: Any, address: str) -> str:
        return str(_mailbox_access.level(c, who, address))

    def may(self, c: Any, who: Any, address: str) -> dict[str, bool]:
        return dict(_mailbox_access.may(c, who, address))

    def mailboxes_for(self, c: Any, who: Any, min_level: str = "read") -> list[dict[str, Any]]:
        return list(_mailbox_access.mailboxes_for(c, who, min_level))

    def levels_for(self, c: Any, who: Any, min_level: str = "read") -> dict[str, str]:
        return dict(_mailbox_access.levels_for(c, who, min_level))

    def row(self, c: Any, address: str) -> Any:
        return _mailbox_access.row_by_address(c, address)

    def row_by_id(self, c: Any, mailbox_id: str) -> Any:
        return _mailbox_access.row_by_id(c, mailbox_id)

    def intake_readers(self, who: Any) -> tuple[str, ...]:
        return tuple(_mailbox_access.intake_readers(who))

    def readable_intake_inboxes(self, c: Any, who: Any) -> set[str]:
        return set(_mailbox_access.readable_intake_inboxes(c, who))

    def action_refusal(
        self, c: Any, owner: Any, mailbox: str, action: str, args: Any = None, *, queued: bool = False
    ) -> str | None:
        return _mailbox_access.action_refusal(c, owner, mailbox, action, args, queued=queued)

    def company_domains(self, c: Any) -> list[str]:
        return list(_mailbox_access.company_domains(c))

    def feeds_directory(self, c: Any, row: Any) -> bool:
        return bool(_mailbox_access.feeds_directory(c, row))

    def directory_mailboxes(self, c: Any, who: str, ids: Iterable[str]) -> list[str]:
        return list(_mailbox_access.directory_mailboxes(c, who, ids))

    def bot_mailboxes(self, c: Any) -> dict[str, list[str]]:
        return dict(_mailbox_access.bot_mailboxes(c))

    def link_person(self, c: Any, person_id: str, email: str) -> Any:
        return _mailbox_access.link_person(c, person_id, email)

    def message_bot_mailbox(self, c: Any, person: Any, bot: str) -> str:
        return str(_mailbox_access.message_bot_mailbox(c, person, bot))

    def message_bot_changed(self, c: Any, person: Any, old_bot: Any, old_address: str, bot: Any) -> None:
        _mailbox_access.message_bot_changed(c, person, old_bot, old_address, bot)


SLACK = Slack()
CALENDAR = Calendar()
MAIL = Mail()


def register() -> None:
    channel_hooks.register_slack(SLACK)
    channel_hooks.register_calendar(CALENDAR)
    channel_hooks.register_mail(MAIL)
