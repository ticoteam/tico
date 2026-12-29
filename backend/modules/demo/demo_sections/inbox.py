"""The Inbox's Mail lane for Ana: a demo has no Gmail (gmail_watch skips it), so her own mailbox's unread mail is these
rows, shaped as Gmail's metadata read gives them (backend/modules/channels/mail/inbox_mail.py DEMO_PREF). Headers
only, as the live lane reads them: no snippet, no body. The Tasks and Threads lanes are the demo's own asks and
threads. Every sender is fictional (acme.example and its suppliers)."""

import json

from backend.modules.channels.mail import inbox_mail

MAILBOX = "ana@acme.example"
MAIL = (
    ("demo-m1", "demo-t1", "Lumen Parts <orders@lumenparts.example>", "Revised quote for the spring order", 2, True),
    (
        "demo-m2",
        "demo-t1",
        "Lumen Parts <orders@lumenparts.example>",
        "Re: Revised quote for the spring order",
        1,
        True,
    ),
    ("demo-m3", "demo-t2", "Northline Freight <billing@northline.example>", "Invoice 2291 is due Friday", 5, False),
    ("demo-m4", "demo-t3", "Ben Ito <ben@acme.example>", "Can we move the launch review?", 20, False),
    ("demo-m5", "demo-t4", "Retail Weekly <news@retailweekly.example>", "This week in retail lighting", 30, False),
)


def seed(builder):
    rows = [
        {
            "mailbox": MAILBOX,
            "id": mid,
            "thread_id": thread,
            "from": sender,
            "subject": subject,
            "date": "",
            "list_id": "retail-weekly.retailweekly.example" if "Weekly" in sender else "",
            "label_ids": ["INBOX", "UNREAD", *(["needs-owner"] if owner else [])],
            "internal_date": str(int(builder.ago(hours=hours).timestamp() * 1000)),
        }
        for mid, thread, sender, subject, hours, owner in MAIL
    ]

    def write(c):
        c.execute(
            "INSERT INTO preferences(actor,key,value,updated_at) VALUES(?,?,?,?) "
            "ON CONFLICT(actor,key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            ("human:ana", inbox_mail.DEMO_PREF, json.dumps(rows), builder.ago().isoformat()),
        )

    builder.write(write)
