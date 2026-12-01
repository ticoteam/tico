"""Invoice emails: the send approval a reminder or an invoice goes out under, and how each send went.

A reminder or invoice enters the shared frozen send queue when the finance action commits. An invoice's own email and
a late-stage reminder (60 or 90 days) are held: their exact MIME, recipients and invoice document hash are bound to a
send approval which still needs an authorized preview and yes, so the finance decision alone never approves unseen
MIME, and so is any reminder once the invoice is 60 days late (kinds.remind_held). An early reminder (1, 7 or 30 days,
kinds.EARLY_REMIND_STAGES) is Tico's fixed text with no consequence in it: it is decided by the company's sending policy
as a money email (its ask about money emails, and for a bot's request the lint and second review, apply), so it goes
out on its own where the policy lets the sender send, and waits for the policy's OK where it does not. Each stage's
subject names the stage, so each is its own send. The shared connector dispatches after approval and undo;
the delivery outcome is reported back. A failed send raises one Needs-you for the finance admin, and an
unreported send raises another after a day. Operation retries preserve the original frozen send.

The ask carries the email's intent (`intent`: addresses, subject, text, document and mailbox), resolved when the action is
planned. If any of it changes before the ask is decided, the ask is void and asked again; no send approval is issued for
the changed email (actions.approval_decided).
"""

import hashlib
import json
from collections.abc import Mapping
from typing import Any, cast

from clients.manifest import tools_of

from .context import Ctx
from .core.errors import CONFLICT, DENIED, FinanceError
from .core.org import SYSTEM
from .... import bot_settings as BS
from .store import ap as SAP
from .store import tico

FINANCE_OWNER = "finance-owner"  # the Finance Owner's slug; its stored bot config names the mailbox
SEND = "send"  # the Tico approval kind a mail send is checked against
GMAIL = "gmail"  # the connector the Finance Owner sends from
MAIL = "mail"  # the resolved key an invoice email's intent is kept under (documents.py, actions.py)


def digest(text: str) -> str:
    """The sha256 an approval's body_sha256 holds for this exact text (the mail connector hashes the body it sends)."""
    return hashlib.sha256((text.rstrip("\r\n") + "\n").encode("utf-8")).hexdigest()


def document_digest(document: Mapping[str, Any]) -> str:
    """The sha256 of the invoice document the email is about, as Finance showed it when the approval was made."""
    return hashlib.sha256(json.dumps(document, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def intent(to: Any, subject: str, text: str, box: str, document: Mapping[str, Any]) -> dict[str, Any]:
    """What an invoice email sends, as its send approval names it: the normalized addresses, the subject, the sha256 of
    the exact text, the sha256 of the invoice document, and the mailbox it goes from. Finance resolves it when the action
    is planned (Plan.resolved) and asks with it; a change to any of these before the ask is decided asks again."""
    return {
        "to": recipients(to),
        "cc": [],
        "subject": subject,
        "body_sha256": digest(text),
        "mailbox": box,
        "document_sha256": document_digest(document),
    }


def recipients(emails: list[Any] | tuple[Any, ...] | None) -> list[str]:
    """An approval's `to`: the customer's addresses, trimmed, lower-case, sorted, each once."""
    values: list[Any] = list(emails) if emails else []
    return sorted({str(e).strip().lower() for e in values if str(e).strip()})


def subject_of(stage: int | None, number: str) -> str:
    """The email's subject. A reminder's names its stage, so each stage is its own email: the send queue keys an email
    on its content, and the same text twice would reuse the earlier stage's send."""
    return f"Invoice {number} is unpaid ({stage}-day reminder)" if stage is not None else f"Invoice {number}"


def mailbox(c: Any) -> str:
    """The address the Finance Owner sends from: its gmail tool in the stored bot config, with `send` in its `can`. Empty
    when it has none; then a reminder is refused and an invoice is sent without an email."""
    if c.execute("SELECT 1 FROM bot_config WHERE bot=?", (FINANCE_OWNER,)).fetchone() is None:
        return ""
    config = BS.read(c, FINANCE_OWNER)
    tools: Any = tools_of(config)
    entries: list[Any] = cast(list[Any], tools) if isinstance(tools, list) else []
    for raw in entries:
        if not isinstance(raw, Mapping):
            continue
        entry = cast(Mapping[str, Any], raw)
        if str(entry.get("service") or "") != GMAIL:
            continue
        can: list[Any] = cast(list[Any], entry.get("can") or [])
        if SEND not in can:
            continue
        box = str(entry.get("identity") or "").strip().lower()
        if "@" in box:
            return box
    return ""


def issue(
    c: Any,
    decider: str,
    requester: str,
    *,
    to: Any,
    subject: str,
    text: str,
    box: str,
    document: Mapping[str, Any],
    ref: str,
    held: bool = True,
) -> str:
    """Freeze an invoice email. Held (the default): for its own preview and approval, which a person decides; the
    finance decision never approves unseen MIME. Not held (an early reminder's fixed text): the sending policy decides
    it as it would any email from `requester`, with no decider. What the invoice row keeps to follow the send: the OK's
    id when one was asked, else SENT_PREFIX and the queued send's id."""
    if held and not tico.is_person(decider):
        raise FinanceError(DENIED, "an invoice email is approved by a person, not by a bot")
    return tico.queue_email(
        c,
        requester,
        recipients(to),
        subject,
        text,
        ref,
        {"mailbox": box, "document_sha256": document_digest(document), "ref": ref},
        held=held,
    )


SENT_PREFIX = "send:"  # an invoice email the sending policy let go with no OK: "send:<email send id>"


def asked(follow: str) -> bool:
    """Whether an invoice email's follow id (issue) is an OK a person decides, not a send the policy let go."""
    return bool(follow) and not follow.startswith(SENT_PREFIX)


def follow_ids(c: Any, follow: str) -> tuple[str | None, str | None]:
    """An invoice email's follow id (issue) as (the OK a person decides, the queued send's id). A send the policy let go
    has no OK, unless the queue asked for one since (the policy tightened during its undo window): then that OK."""
    if follow.startswith(SENT_PREFIX):
        sid = follow.removeprefix(SENT_PREFIX)
        row = c.execute("SELECT approval_id FROM outbound_email WHERE id=?", (sid,)).fetchone()
        return (str(row[0]) if row and row[0] else None), sid
    row = c.execute("SELECT subject FROM ok_grants WHERE requirement_id=?", (follow,)).fetchone()
    subject = str(row[0]) if row else ""
    return follow, (subject.removeprefix("email_send:") if subject.startswith("email_send:") else None)


def pending(c: Any, invoice_id: str | None = None) -> list[dict[str, Any]]:
    """Invoice emails still waiting on a delivery report, oldest first: the invoice's own email (stage None) and each
    reminder's. With `invoice_id`, only that invoice's."""
    where = " AND i.id=?" if invoice_id else ""
    args = (invoice_id, invoice_id) if invoice_id else ()
    rows = c.execute(
        "SELECT i.id, i.number, NULL, i.send_approval_id, i.send_to, i.send_text, i.delivery_reason, i.sent_at AS since "
        "FROM fin_invoices i WHERE i.send_approval_id IS NOT NULL AND i.delivered_at IS NULL" + where + " "
        "UNION ALL "
        "SELECT i.id, i.number, r.stage, r.send_approval_id, r.sent_to, r.text, r.delivery_reason, r.created_at "
        "FROM fin_invoice_reminders r JOIN fin_invoices i ON i.id = r.invoice_id "
        "WHERE r.send_approval_id IS NOT NULL AND r.delivered_at IS NULL"
        + (" AND i.id=?" if invoice_id else "")
        + " ORDER BY since",
        args,
    ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        approval, send = follow_ids(c, str(r[3]))
        out.append(
            {
                "invoice_id": str(r[0]),
                "number": str(r[1]),
                "stage": r[2],
                "approval_id": approval,  # the OK to send it under; None when the sending policy let it go
                "send_id": send,
                "to": recipients(json.loads(r[4] or "[]")),
                "subject": subject_of(r[2], str(r[1])),
                "text": str(r[5] or ""),
                "reason": r[6],
                "since": str(r[7] or ""),
            }
        )
    return out


def _which(stage: int | None) -> str:
    return f" ({stage}-day reminder)" if stage is not None else ""


def report(c: Any, at: str, invoice_id: str, stage: int | None, delivered: bool, reason: str, person: str) -> None:
    """Record how a send went: delivered, or failed with its reason (one Needs-you for `person`, the finance admin).
    A failed email stays on the invoice as not delivered; its OK was used when it was handed to the provider, so it is
    never sent again under that OK."""
    if stage is None:
        table, where, args = "fin_invoices", "id=?", (invoice_id,)
    else:
        table, where, args = "fin_invoice_reminders", "invoice_id=? AND stage=?", (invoice_id, stage)
    row = c.execute(f"SELECT id, send_approval_id, delivered_at FROM {table} WHERE {where}", args).fetchone()
    if row is None or not row[1]:
        raise FinanceError(CONFLICT, "no invoice email waits on a send approval for that invoice and stage")
    if row[2]:
        raise FinanceError(CONFLICT, "that invoice email is already delivered")
    if delivered:
        SAP.update(c, table, str(row[0]), {"delivered_at": at, "delivery_reason": None})
        return
    SAP.update(c, table, str(row[0]), {"delivery_reason": reason[:300]})
    number = str(c.execute("SELECT number FROM fin_invoices WHERE id=?", (invoice_id,)).fetchone()[0])
    tico.needs_you(
        c,
        person,
        f"Invoice email not sent: {number}{_which(stage)}",
        f"{reason[:300]}\n\nNothing else goes out under the OK it was sent with: a send again is asked again.",
    )


def outcome(c: Any, send: Mapping[str, Any], status: str, detail: str) -> None:
    """The email queue's answer for one of Finance's invoice emails (email_sending `_outcome`), reported as the
    Finance Owner would: delivered once the provider took it; otherwise failed with what happened. Its OK was used before
    the provider was called, so a failed one is never sent again under it. An email that is not an invoice's, or whose
    invoice row is gone or already delivered, is left alone: the queue's own write never fails on Finance's account."""
    from .context import load
    from .payments import admin_person

    parts = str(send.get("operation_key") or "").split(":")
    if len(parts) not in (2, 3) or parts[0] != "invoice":
        return
    stage = int(parts[2]) if len(parts) == 3 and parts[2].isdigit() else None
    if status == "sent":
        reason = ""
    elif status == "failed":
        reason = "Not sent: " + (detail or "the mail service refused it") + ". Nothing else goes out under that OK."
    else:
        reason = "The mail service did not confirm it went: check the mailbox before anything is sent again."
    c.execute("SAVEPOINT finance_delivery")
    try:
        report(c, tico.now(), parts[1], stage, status == "sent", reason, admin_person(load(c)))
    except FinanceError as exc:
        c.execute("ROLLBACK TO finance_delivery")
        tico.audit(c, SYSTEM, "finance.delivery_skipped", str(send.get("id") or ""), {"why": str(exc)[:300]})
    c.execute("RELEASE finance_delivery")


def queue_items(c: Any) -> list[dict[str, str]]:
    """The Finance Owner's queue items for invoice emails waiting to send. The text itself is read through Finance's
    invoice search (its `emails` field), so the label names the search rather than carrying the text."""
    items: list[dict[str, str]] = []
    for row in pending(c):
        label = (
            f"Invoice {row['number']}{_which(row['stage'])} email waits to send. Read it: "
            f"tico finance search --kind invoice --q {row['number']}"
        )
        items.append(
            {
                "kind": "invoice_email",
                "id": f"{row['invoice_id']}:{row['stage'] or 'invoice'}",
                "label": label[:160],
                "stamp": str(row["reason"] or "pending"),
            }
        )
    return items


def watch(ctx: Ctx) -> int:
    """The hourly look: an approved invoice email with no delivery report a day after it was made raises one Needs-you
    for the finance admin. How many it raised."""
    from .payments import admin_person

    cut = tico.shift(ctx.at, days=-1)
    n = 0
    for row in pending(ctx.c):
        if row["reason"] or row["since"] > cut:
            continue
        title = f"Invoice email has no delivery report: {row['number']}{_which(row['stage'])}"
        body = (
            "The Finance Owner has not reported whether this email was sent. Check the mailbox before anything is "
            "resent; a retry uses the same approval and the same text."
        )
        if tico.needs_you(ctx.c, admin_person(ctx), title, body):
            n += 1
    return n


__all__ = [
    "FINANCE_OWNER",
    "MAIL",
    "SENT_PREFIX",
    "asked",
    "follow_ids",
    "SEND",
    "digest",
    "document_digest",
    "intent",
    "issue",
    "mailbox",
    "outcome",
    "pending",
    "queue_items",
    "recipients",
    "report",
    "subject_of",
    "watch",
]
