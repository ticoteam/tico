# pyright: strict
"""The channels plug into Core here. Core imports nothing under backend/modules/ (scripts/landmines.py
`core-imports-module`): Core names what it needs of a channel in backend/channel_hooks.py, and `register` fills it.
backend/api_routing.py `register_modules` calls it once a process; calling it again changes nothing.

- Slack: its state (Settings' connections, Health, Diagnostics), its channel list (who may read which channel, for
  automations and the messaging pages) and a reply in a task's Slack thread (release close-out).
- Mail: who may use which mailbox (mailbox_access.py), for every Core check on a mailbox: automations, intake,
  connectors, access, threads, sql, the Directory. Reading mail (live messages, the Gmail normalizer, Settings' mailbox
  list), Mail settings, sending (the send policy, the queue and its worker, an automation's mail action, a calendar
  invitation), letters and postal mail (who may read a scan or letter, the system relay's deliveries).
- Calendar: the appointment routes' live read and booking on Google (backend/connectors.py), the calendar_watch
  worker (backend/drains.py), which also finishes the bookings of availability endpoints, the daily purge of cancelled
  events and a person's working hours for routing.
- Calls and Meetings: who reads a call, a meeting and the tasks they made (auth, hubdb, events, live_privacy), imported
  meetings (media, imports, context search, Updates, Settings' connections), live-meeting and voice-call turns on a
  runner (execution, the runner routes), the start-up step that retires capture, and the browser ring (web_push).

Slack's Socket Mode gateway and Calendar's routes are installed by backend/app.py and backend/api_routing.py.

Each method reads its channel's module when it runs, not when it registered, so the function that runs is always the
module's current one (a test's patch of gcal_live included)."""

from collections.abc import Callable, Iterable
from typing import Any

from fastapi import APIRouter

from backend import channel_hooks

from .calendar import availability, calendar_api, calendar_events, calendar_store, gcal_live, gcal_watch
from .calls import (
    call_follow_ups,
    call_ring,
    call_sessions,
    calls,
    live_meetings,
    meeting_audience,
    meeting_importers,
    meeting_items,
    meeting_task_links,
    meetings,
)
from .mail import email_sending, inbox_mail, letters, mail, mail_actions, mail_facts, mail_settings, mailbox_access
from .mail import mail_mandate, mail_setup, mailboxes
from .mail import postal_mail
from .mail.mail_lib import compose, gmail, labels
from .slack import slack_app, slack_bots, slack_channels

_availability: Any = availability
_calendar_api: Any = calendar_api  # untyped or loosely typed modules, used with the types they have
_calendar_events: Any = calendar_events
_calendar_store: Any = calendar_store
_gcal_live: Any = gcal_live
_gcal_watch: Any = gcal_watch
_compose: Any = compose
_email_sending: Any = email_sending
_gmail: Any = gmail
_inbox_mail: Any = inbox_mail
_labels: Any = labels
_letters: Any = letters
_mail: Any = mail
_mail_mandate: Any = mail_mandate
_mail_actions: Any = mail_actions
_mail_facts: Any = mail_facts
_mail_settings: Any = mail_settings
_mail_setup: Any = mail_setup
_mailbox_access: Any = mailbox_access
_mailboxes: Any = mailboxes
_postal_mail: Any = postal_mail
_slack_app: Any = slack_app
_slack_bots: Any = slack_bots
_slack_channels: Any = slack_channels
_call_follow_ups: Any = call_follow_ups
_call_ring: Any = call_ring
_call_sessions: Any = call_sessions
_calls: Any = calls
_live_meetings: Any = live_meetings
_meeting_audience: Any = meeting_audience
_meeting_importers: Any = meeting_importers
_meeting_items: Any = meeting_items
_meeting_task_links: Any = meeting_task_links
_meetings: Any = meetings


class Slack:
    @property
    def silent_seconds(self) -> int:
        return int(_slack_app.SILENT_SECONDS)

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
        # A budget each, so a slow calendar holds up neither the other calendars' reading nor the bookings.
        checked = int(_gcal_watch.tick(store, budget=budget))
        checked += int(_availability.sweep(store, budget.again() if budget is not None else None))
        # Then a few unsaved zones from Google; not counted, so it never keeps the watcher awake by itself.
        zones = budget.again() if budget is not None else None
        _calendar_api.fill_zones(store, zones.left if zones is not None else None)
        return checked

    def purge_cancelled(self, c: Any, now: str) -> int:
        return int(_calendar_store.purge_cancelled(c, now))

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

    def may_show_setup(self, c: Any, auth: Any, who: Any, setup_id: str) -> bool:
        return bool(_mail_setup.may_show(c, auth, who, setup_id))

    def has_setup_card(self, c: Any, setup_id: str, actor: str) -> bool:
        return bool(_mail_setup.has_card(c, setup_id, actor))

    def mandate_reply(self, c: Any, message_id: str, text: str) -> dict[str, Any] | None:
        return _mail_mandate.reply_to(c, message_id, text)

    def person_wrote(self, c: Any, typed: Any, message: Any, answers: Any) -> None:
        _mail_mandate.wrote(c, typed, message, answers)

    def mandate_yes_lost(self, c: Any, who: Any, message_id: str, text: str, held: bool) -> None:
        _mail_mandate.yes_lost(c, who, message_id, text, held)

    def turned_away(self, store: Any, who: Any, path: str, problem: Any) -> None:
        _mail_mandate.turned_away(store, who, path, problem)

    def mandate_reply_edited(self, c: Any, message: Any) -> None:
        _mail_mandate.edited(c, message)

    def action_refusal(
        self, c: Any, owner: Any, mailbox: str, action: str, args: Any = None, *, queued: bool = False
    ) -> str | None:
        return _mailbox_access.action_refusal(c, owner, mailbox, action, args, queued=queued)

    def company_domains(self, c: Any) -> list[str]:
        return list(_mailbox_access.company_domains(c))

    def feeds_directory(self, c: Any, row: Any) -> bool:
        return bool(_mailbox_access.feeds_directory(c, row))

    def bot_mailboxes(self, c: Any) -> dict[str, list[str]]:
        return dict(_mailbox_access.bot_mailboxes(c))

    def link_person(self, c: Any, person_id: str, email: str) -> Any:
        return _mailbox_access.link_person(c, person_id, email)

    def message_bot_mailbox(self, c: Any, person: Any, bot: str) -> str:
        return str(_mailbox_access.message_bot_mailbox(c, person, bot))

    def message_bot_changed(self, c: Any, person: Any, old_bot: Any, old_address: str, bot: Any) -> None:
        _mailbox_access.message_bot_changed(c, person, old_bot, old_address, bot)

    def bot_archived(self, c: Any, bot: str) -> None:
        _mail_setup.end_for(c, _mail_setup.BOT_ARCHIVED, bot=bot)

    def person_left(self, c: Any, person_id: str) -> None:
        _mail_setup.end_for(c, _mail_setup.PERSON_LEFT, person_id=person_id)

    def person_mailboxes(self, c: Any, roster: Any = None) -> list[dict[str, Any]]:
        return list(_mailbox_access.person_mailboxes(c, roster))

    def ensure_own_mailboxes(
        self, c: Any, wanted: Iterable[tuple[str, str]], *, connection: str, created_by: str
    ) -> list[dict[str, Any]]:
        return list(_mailbox_access.ensure_own_mailboxes(c, wanted, connection=connection, created_by=created_by))

    def visible_addresses(self, c: Any, who: Any) -> list[str]:
        return list(_mail.visible_addresses(c, who))

    def can_access(self, c: Any, who: Any) -> bool:
        return bool(_mail.can_access(c, who))

    def live_message_public(self, mailbox: str, item: Any, domains: Any) -> dict[str, Any]:
        return _mail.live_message_public(mailbox, item, domains)

    def mailbox_listing(self, c: Any, who: Any) -> dict[str, Any]:
        return _mailboxes.listing(c, who)

    def inbox_mail(
        self,
        c: Any,
        who: Any,
        *,
        demo: bool = False,
        refresh: bool = False,
        modes: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        return dict(_inbox_mail.lane(c, who, demo=demo, refresh=refresh, modes=modes))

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
        return dict(_inbox_mail.prepare(c, who, demo=demo, refresh=refresh, modes=modes, warm_only=warm_only))

    def inbox_mail_fetch(self, plan: dict[str, Any]) -> dict[str, Any]:
        return dict(_inbox_mail.fetch(plan))

    def inbox_mail_finish(self, c: Any, plan: dict[str, Any], fetched: dict[str, Any]) -> dict[str, Any]:
        return dict(_inbox_mail.finish(c, plan, fetched))

    def inbox_mail_owns(self, c: Any, who: Any, mailbox_id: str, modes: dict[str, str] | None = None) -> bool:
        return bool(_inbox_mail.owns(c, who, mailbox_id, modes=modes))

    def inbox_mail_allowed_ids(self, c: Any, who: Any, modes: dict[str, str] | None = None) -> set[str]:
        return set(_inbox_mail.allowed_ids(c, who, modes=modes))

    def inbox_mail_own_senders(self, c: Any, who: Any) -> dict[str, str]:
        return dict(_inbox_mail.own_senders(c, who))

    def inbox_mail_heard(self, mailbox: str) -> None:
        _inbox_mail.invalidate(mailbox)

    def inbox_mail_archive(self, c: Any, who: Any, mailbox_id: str, thread_id: str) -> list[str]:
        return list(_inbox_mail.archive_thread(c, who, mailbox_id, thread_id))

    def inbox_mail_snapshot(
        self, c: Any, who: Any, mailbox_id: str, thread_id: str, modes: dict[str, str] | None = None
    ) -> tuple[str, str, str, bool, int] | None:
        return _inbox_mail.snapshot_thread(c, who, mailbox_id, thread_id, modes=modes)

    def taint_personal_read(self, store: Any, who: Any, mailbox: str) -> None:
        _mail.taint_personal(store, who, mailbox)

    def sent_to(self, c: Any, mailbox: str, address: str) -> bool:
        return bool(_mail_facts.sent_to(c, mailbox, address))

    def normalize(self, msg: Any, *, load_body: _gmail.BodyLoader | None = None) -> dict[str, Any]:
        return _gmail.normalize(msg, load_body=load_body)

    def dkim_tags(self, value: str) -> dict[str, str]:
        return _gmail.dkim_tags(value)

    def label_name(self, name: object) -> str:
        return str(_labels.label_name(name))

    def require_person(self, who: Any) -> None:
        _mail_settings.require_person(who)

    def message_sender_can_approve_send(self, c: Any, auth: Any, row: Any) -> bool:
        return bool(_mail_settings.message_sender_can_approve_send(c, auth, row))

    def sends_on_own(self, c: Any, bot: str) -> bool:
        return bool(_email_sending.sends_on_own(c, bot))

    def send_policy(self, c: Any, mailbox: str = "", bot: str = "") -> dict[str, Any]:
        return _email_sending.effective(c, mailbox, bot)

    def compose(self, to: Any, subject: str, text: str, *, from_addr: str) -> str:
        return str(_compose.build(to, subject, text, from_addr=from_addr))

    def with_invitation(
        self, raw: str, event: Any, organizer: str, attendees: Any, start: Any, end: Any, summary: str
    ) -> str:
        return str(_compose.with_invitation(raw, event, organizer, attendees, start, end, summary))

    def letters_cap(self, c: Any) -> dict[str, Any]:
        from backend.store import H

        info = _letters.settings(c)
        cap_micros = info.get("monthly_cap_micros")
        month = H.now()[:7]
        spent_micros = int(
            c.execute(
                "SELECT COALESCE(SUM(CASE WHEN billing='reversed' AND charged_micros IS NOT NULL "
                "THEN charged_micros ELSE total_micros END), 0) "
                "FROM letters WHERE substr(submitted_at, 1, 7)=? AND spend_released=0",
                (month,),
            ).fetchone()[0]
            or 0
        )
        return {
            "monthly_cap_usd": cap_micros / 1_000_000 if cap_micros is not None else None,
            "month_spend_usd": round(spent_micros / 1_000_000, 2),
        }

    def set_letters_cap(self, c: Any, auth: Any, who: Any, monthly_cap_micros: int | None) -> dict[str, Any]:
        from backend.store import H

        _letters.require_admin(auth, who)
        c.execute(
            "UPDATE letter_outboxes SET monthly_cap_micros=?,updated_at=? WHERE id='company'",
            (monthly_cap_micros, H.now()),
        )
        H.event(c, who.actor, "letter.settings", "company", {"fields": ["monthly_cap_micros"]})
        return self.letters_cap(c)

    def classify(self, app: Any, store: Any, raw: str, mailbox: str) -> dict[str, Any]:
        return _email_sending.classify(app, store, _email_sending.snapshot(raw, mailbox))

    def enqueue(
        self, c: Any, auth: Any, actor: Any, fields: dict[str, Any], classification: Any, **options: Any
    ) -> dict[str, Any]:
        return _email_sending.enqueue(c, auth, actor, _email_sending.Enqueue(**fields), classification, **options)

    def drain_sends(self, store: Any, auth: Any, budget: Any) -> Any:
        return _email_sending.drain(store, auth, budget=budget)

    def record_bounces(self, c: Any, mailbox: str, sender: str, body: Any) -> Any:
        return _email_sending.record_bounces(c, mailbox, sender, body)

    def email_ok_given(self, c: Any, grant: Any, ctx: Any) -> object:
        return _email_sending.ok_given(c, grant, ctx)

    def turn_task(self, c: Any, who: Any) -> str | None:
        return _email_sending.turn_task(c, who)

    def held_changed(self, c: Any, task_id: str) -> None:
        _email_sending.held_changed(c, task_id)

    def task_closed(self, c: Any, task_id: str) -> None:
        _email_sending.task_closed(c, task_id)

    def sends_for_tasks(self, c: Any, ids: Any) -> dict[str, Any]:
        return _email_sending.for_tasks(c, ids)

    def send_dates_sql(self) -> str:
        return str(_email_sending.DATES_SQL)

    def latest_bound(self, values: Any) -> str:
        return _email_sending.latest_bound(values)

    def perform_action(self, store: Any, row: Any, actor: str, app: Any) -> dict[str, Any]:
        return _mail_actions.perform(store, row, actor, app)

    def letter_ok_given(self, c: Any, grant: Any, ctx: Any) -> object:
        return _letters.ok_given(c, grant, ctx)

    def letter_blob_access(self, c: Any, auth: Any, who: Any, blob_id: str) -> bool | None:
        return _letters.blob_access(c, auth, who, blob_id)

    def letter_outbox_access(self, c: Any, auth: Any, who: Any, row: Any = None) -> bool:
        return bool(_letters.outbox_access(c, auth, who, row))

    def letter(self, c: Any, auth: Any, who: Any, ident: str, *, metadata: bool = False) -> dict[str, Any]:
        return _letters.get(c, auth, who, ident, metadata=metadata)

    def letter_public(self, row: Any) -> dict[str, Any]:
        return _letters.public(row)

    def letter_bot_reader(self, c: Any, actor: str, row: Any) -> bool:
        return bool(_letters.bot_reader(c, actor, row))

    def scan_access(self, c: Any, auth: Any, who: Any, blob_id: str) -> bool | None:
        return _postal_mail.scan_access(c, auth, who, blob_id)

    def scan_granted(self, c: Any, actor: str, blob_id: str) -> bool:
        return bool(_postal_mail.scan_granted(c, actor, blob_id))

    def scans_sql(self) -> str:
        return str(_postal_mail.SCANS_SQL)

    def letter_arrived(self, c: Any, body: Any, delivery: str) -> Any:
        return _postal_mail.arrived(c, body, delivery)

    def scan_emailed(self, c: Any, item: Any) -> bool:
        return bool(_postal_mail.emailed(c, item))

    def finance_templates(self) -> tuple[str, ...]:
        return tuple(_postal_mail.FINANCE_TEMPLATES)

    def finance_bot(self, c: Any) -> Any:
        return _postal_mail.finance_bot(c)


class Calls:
    def auth(self) -> Any:
        return _calls.AUTH

    def call_readable(self, c: Any, actor: str, thread_id: str) -> bool:
        return bool(_calls.readable(c, actor, thread_id))

    def attachment_standing(self, c: Any, joined_by: str, thread_id: str, slug: str) -> bool:
        return bool(_calls.attachment_standing(c, joined_by, thread_id, slug))

    def participant_access_sql(self, c: Any, actor_sql: str) -> str:
        return str(_meeting_audience.participant_access_sql(c, actor_sql))

    def participant_tasks(self, c: Any, actor: str) -> frozenset[str]:
        return _meeting_audience.participant_tasks(c, actor)

    def follow_up_reader_sql(self, c: Any, actor: str) -> str:
        return str(_call_follow_ups.reader_sql(c, actor))

    def follow_up_reader(self, c: Any, actor: str, task_id: str) -> bool:
        return bool(_call_follow_ups.thread_reader(c, actor, task_id))

    def meeting_task_events(self, c: Any, who: Any, rows: list[Any]) -> tuple[list[Any], dict[Any, Any]]:
        return _meeting_task_links.event_changes(c, who, rows)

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
        return _meeting_audience.check(
            c,
            auth,
            who,
            owner,
            record=record,
            live_id=live_id,
            roles=roles,
            readers=readers,
            requester=requester,
            allow_bot=allow_bot,
        )

    def grant_audience(self, c: Any, task_id: str, participants: Any, author: str) -> None:
        _meeting_audience.grant(c, task_id, participants, author)

    def meeting(self, c: Any, rid: str) -> dict[str, Any] | None:
        return _meetings.get(rid, c)

    def save_meeting(self, c: Any, meta: dict[str, Any], transcript: str, notes: str, *, readable: Any) -> None:
        _meetings.snapshot(meta, transcript, notes, conn=c, readable=readable)

    def filed_for(self, record: dict[str, Any], who: Any) -> bool:
        return bool(_meetings.filed_for(record, who))

    def meeting_context(self, record: dict[str, Any]) -> str:
        return _meetings.context(record)

    def initial_review(self, c: Any, who: Any) -> str:
        return str(_meetings.initial_review(c, who))

    def announce(self, c: Any, auth: Any, rid: str, meta: dict[str, Any]) -> None:
        _meetings.announce(c, auth, rid, meta)

    def revoke_saved(self, c: Any, rid: str) -> None:
        _meeting_audience.revoke_saved(c, rid)

    def redact(self, c: Any, who: Any, auth: Any, value: Any) -> Any:
        return _meeting_items.redact(c, who, auth, value)

    def importers(self) -> dict[str, dict[str, Any]]:
        return _meeting_importers.IMPORTERS

    def importer_status(self, enabled: bool, health: Any, interval: Any, now: str) -> str:
        return str(_meeting_importers.status_of(enabled, health, interval, now))

    def importer_error(self, code: str) -> str:
        return str(_meeting_importers.ERROR_TEXT.get(code, ""))

    def importer_routes(self, app: Any, importer: Any) -> APIRouter:
        _meeting_importers.wire(app, importer)
        return _meeting_importers.router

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
        return _live_meetings.turn_config(c, settings, config, bot, rid, runner_id, job_id, turn_id, preview=preview)

    def claim_turn(self, c: Any, rid: Any, turn_id: Any, bot: str, *, auth: Any, job: str) -> dict[str, Any]:
        return _live_meetings.claim_runner_turn(c, rid, turn_id, bot, auth=auth, job=job)

    def drop_turn(self, c: Any, rid: str, turn: Any, reason: str) -> None:
        _live_meetings._finish_pass(c, rid, turn, reason)

    def complete_turn(self, c: Any, rid: Any, turn_id: Any, bot: str, text: str, outcome: str, **fields: Any) -> None:
        _live_meetings.complete_runner_turn(c, rid, turn_id, bot, text, outcome, **fields)

    def closed_attempt(self, c: Any, aid: str) -> bool:
        return _call_sessions.closed_attempt(c, aid)

    def recover(self, c: Any, attempt: Any) -> bool:
        return _call_sessions.recover(c, attempt)

    def standing(self, c: Any, call_id: str, bot: str, job_id: str) -> Any:
        return _call_sessions.standing(c, call_id, bot, job_id)

    def dispatch_pending(self, c: Any, rid: str, bot: str) -> None:
        _call_sessions.dispatch_pending(c, rid, bot)

    def is_voice(self, c: Any, meeting_id: str | None) -> bool:
        return _call_sessions.is_voice(c, meeting_id)

    def voice_model(self, model: str | None) -> dict[str, Any] | None:
        return _call_sessions.model_spec(model)

    def accepts_runner(self, spec: dict[str, Any], capabilities: list[str]) -> bool:
        return _call_sessions.accepts_runner(spec, capabilities)

    def voice_inputs(
        self, c: Any, attempt: Any, call_id: str, auth: Any, *, phase: channel_hooks.VoicePhase, if_idle: bool
    ) -> dict[str, Any] | None:
        return _call_sessions.inputs(c, attempt, call_id, auth, phase=phase, if_idle=if_idle)

    def voice_output(
        self, c: Any, attempt: Any, origin: dict[str, Any], events: list[tuple[str, dict[str, Any]]]
    ) -> None:
        _call_sessions.output(c, attempt, origin, events)

    def finish_voice(self, c: Any, rid: str, aid: str) -> None:
        _call_sessions.finish(c, rid, aid)

    def started(self, c: Any) -> None:
        # Tico no longer records: a meeting left waiting on audio or transcription is finished with what it has.
        _meetings.retire_capture(c)

    def add_ring_hook(self, hook: Callable[[Any, str, list[str], dict[str, str]], None]) -> None:
        if hook not in _call_ring.HOOKS:
            _call_ring.HOOKS.append(hook)


class _EmailInboxSource:
    provider = "email"
    label = "Email"
    default_mode = "all"
    modes = _inbox_mail.EMAIL_SOURCE_MODES
    max_enabled: int | None = _inbox_mail.MAX_ENABLED_MAILBOXES

    def list_sources(self, c: Any, auth: Any, who: Any, saved_modes: dict[str, str]) -> list[dict[str, Any]]:
        return list(_inbox_mail.sources(c, who, saved_modes=saved_modes))

    def thread_roots(self, c: Any, root_ids: list[str]) -> dict[str, str]:
        return {}


class _SlackInboxSource:
    provider = "slack"
    label = "Slack"
    default_mode = _slack_channels.SLACK_DEFAULT_MODE
    modes = _slack_channels.SLACK_SOURCE_MODES
    max_enabled: int | None = None

    def list_sources(self, c: Any, auth: Any, who: Any, saved_modes: dict[str, str]) -> list[dict[str, Any]]:
        return list(_slack_channels.inbox_source_list(c, auth, who, saved_modes))

    def thread_roots(self, c: Any, root_ids: list[str]) -> dict[str, str]:
        return dict(_slack_channels.inbox_thread_roots(c, root_ids))


SLACK = Slack()
CALENDAR = Calendar()
MAIL = Mail()
CALLS = Calls()
EMAIL_INBOX_SOURCE = _EmailInboxSource()
SLACK_INBOX_SOURCE = _SlackInboxSource()


def register() -> None:
    channel_hooks.register_slack(SLACK)
    channel_hooks.register_calendar(CALENDAR)
    channel_hooks.register_mail(MAIL)
    channel_hooks.register_calls(CALLS)
    channel_hooks.register_inbox_source(EMAIL_INBOX_SOURCE)
    channel_hooks.register_inbox_source(SLACK_INBOX_SOURCE)
