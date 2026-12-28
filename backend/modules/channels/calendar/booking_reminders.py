# pyright: strict
"""The email or text that reminds a booker of a confirmed booking (availability.py says when one is due).

The words are a fixed template with nothing a guest typed in it. Both go through the outbound gate, so the company's
policy decides whether one goes on its own or waits for a person's OK. An email comes from the host's own mailbox; a text
comes from the number in `TWILIO_PHONE_NUMBER`, a setting of the team's Twilio record integration."""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from backend import outbound_actions as _outbound_actions
from backend import personal_alerts as _personal_alerts
from backend.auth import Auth as _Auth
from backend.entities.store import PHONE_CONTACT
from backend.modules.channels.mail import email_sending as _email_sending
from backend.modules.channels.mail.mail_lib import compose as _compose
from backend.store import H as _H
from backend.store import Problem
from backend.tool_services import RECORD_INTEGRATION

Auth: Any = _Auth
H: Any = _H
actions: Any = _outbound_actions
alerts: Any = _personal_alerts
compose: Any = _compose
email: Any = _email_sending

NUMBER = "TWILIO_PHONE_NUMBER"
OVER = "The booking is over, or was moved or cancelled"
# The bookings with a reminder that has not gone yet: it waits for an OK or in the undo window.
WAITING_SQL = (
    "SELECT r.booking_id FROM availability_reminders r JOIN outbound_actions a ON a.id=r.sent_id "
    "WHERE a.state IN ('waiting_approval','queued')"
)


@dataclass(frozen=True)
class Reminder:
    booking_id: str
    channel: str
    minutes: int
    title: str
    start: datetime
    """in the booker's own time zone"""
    host: Mapping[str, Any]
    to: str
    """the booker's email address, or their phone number as they typed it"""
    meet_url: str
    manage_url: str


def words(reminder: Reminder) -> str:
    when = reminder.start.strftime("%A, %B %-d at %-I:%M %p %Z")
    lines = [f"Reminder: {reminder.title} with {reminder.host['name']} on {when}."]
    if reminder.meet_url:
        lines.append(f"Join: {reminder.meet_url}")
    if reminder.manage_url:
        lines.append(f"Reschedule or cancel: {reminder.manage_url}")
    return "\n".join(lines)


def typed_phone(questions: list[dict[str, Any]], answers: Mapping[str, str]) -> str:
    """The answer to the endpoint's question for a phone number, as typed; '' when it asks none or has no answer."""
    asks = (q["id"] for q in questions if re.search(r"phone|mobile", f"{q['id']} {q['label']}", re.IGNORECASE))
    return next((answers[name] for name in asks if answers.get(name)), "")


def send(c: Any, store: Any, reminder: Reminder) -> str:
    """Queue it in the caller's write: its outbound action's id, or '' for a text to a booker who left no number. A
    Problem says why it cannot go."""
    key = f"booking-reminder:{reminder.booking_id}:{reminder.channel}:{reminder.minutes}"
    if reminder.channel == "sms":
        return _text(c, store, reminder, key) if reminder.to else ""
    auth, mailbox = Auth(store), reminder.host["email"]
    auth.sync_access(c)
    raw = compose.build([reminder.to], f"Reminder: {reminder.title}", words(reminder), from_addr=mailbox)
    body = email.Enqueue(mailbox=mailbox, raw=raw, operation_id=key)
    fixed = {"legal_or_money": False, "status": "booking_reminder", "lint": []}
    return str(email.enqueue(c, auth, reminder.host["ref"], body, fixed, wait_for_gmail=True)["id"])


def _text(c: Any, store: Any, reminder: Reminder, key: str) -> str:
    phone = re.sub(r"[\s().-]", "", reminder.to)
    if not PHONE_CONTACT.fullmatch(phone):
        phone = alerts.normalize(reminder.to)
    sender = c.execute(
        f"SELECT s.tool_id, s.value FROM tool_settings s JOIN tools tl ON tl.id=s.tool_id WHERE {RECORD_INTEGRATION} "
        "AND s.name=? ORDER BY s.created_at LIMIT 1",
        (NUMBER,),
    ).fetchone()
    if sender is None:
        raise Problem("not_connected", f"No Twilio record integration has a {NUMBER} setting to text from", 422)
    row, _ = actions.enqueue(
        c,
        store.settings,
        actor=H.TICO_ACTOR,
        channel="sms",
        operation="send",
        destination=phone,
        occurrence_key=key,
        payload={"from": sender["value"], "body": words(reminder)},
        connection_id=sender["tool_id"],
    )
    return str(row["id"])


def withdraw(store: Any, booking_id: str) -> None:
    """Take back the reminders of a booking that is over, moved or cancelled, where they have not gone yet."""
    with store.transaction(notify=True) as c:
        for row in c.execute(
            "SELECT a.* FROM outbound_actions a JOIN availability_reminders r ON r.sent_id=a.id "
            "WHERE r.booking_id=? AND a.state IN ('waiting_approval','queued')",
            (booking_id,),
        ).fetchall():
            if row["channel"] == "sms":
                actions.settle(c, row, "canceled", error=OVER)
            else:
                email.retire(c, c.execute("SELECT * FROM outbound_email WHERE id=?", (row["id"],)).fetchone(), OVER)
