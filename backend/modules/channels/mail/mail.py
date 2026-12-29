"""Read API over live Gmail (Tico keeps no copy of mail), and live organizing, drafting and unsubscribing.

People and bots use the mailboxes they hold a level on (backend/modules/channels/mail/mailbox_access.py), the owner and managers included,
with no bypass; a person's Assistant is that person. Runners are refused. Every thread, message body or attachment
read is audited as `mail.read`. A draft (`POST /api/v2/mail/drafts`) is written to Gmail under a Message-ID Tico
chose, so the same draft asked for again is found, not made twice (backend/modules/channels/mail/mail_compose.py); a bot's own draft meets
the lint first, and the second reviewer reads it. Sending a draft is the send gate's (`POST /api/v2/email/sends` with
its `draft_id`). Every draft in the mailbox, whoever made it, is listed, read, changed in place (meeting the same lint
and review) and discarded by its draft id (r-...) or by its message's id; a draft's message in a thread or a search
carries its `draft_id`. `tico email ...` (clients/commands/mail.py) is a thin call to each route.

`GET /api/v2/mail/access` answers what the caller, a person or a bot's turn, may do on each mailbox it holds.
"""

import base64
import hashlib
import json
import re
from types import SimpleNamespace

from fastapi import Request
from fastapi.responses import StreamingResponse
from pydantic import Field

from backend import gmail_live, google_tokens, google_workspace, read_cache, routines, row_clock
from backend import api_routing
from backend.deps import Injected
from . import inbox_mail, mail_compose, mailbox_access
from backend.models import Contract
from backend.store import H, Problem
from backend.views import human_only, roster
from backend.api_contract import api_v2, error, ref

LIMIT_DEFAULT, LIMIT_MAX = 50, 100
ATTACHMENTS_MAX = 20
DRAFT_ID = re.compile(r"r-?\d+")  # Gmail's draft ids; a message id is hex
DURATION = {"d": 86400, "h": 3600, "m": 60}
# action: (labels added, labels removed, its undo). Trash and spam are Gmail's own moves (`gmail_live.trash`, `spam`).
# What a routine turn (backend/routine_principal.py) may not do on its own, unattended, to mail it read: a person's Assistant
# chat may, with the person there to see it.
ROUTINE_REFUSED_ACTIONS = ("trash", "spam")

ORGANIZE_ACTIONS = {
    "archive": ((), ("INBOX",), "unarchive"),
    "unarchive": (("INBOX",), (), "archive"),
    "mark_read": ((), ("UNREAD",), "mark_unread"),
    "mark_unread": (("UNREAD",), (), "mark_read"),
    # Read and archived in one Gmail change (the Inbox's Mark read & archive): never one without the other.
    "read_and_archive": ((), ("UNREAD", "INBOX"), "unread_and_unarchive"),
    "unread_and_unarchive": (("INBOX", "UNREAD"), (), "read_and_archive"),
    "star": (("STARRED",), (), "unstar"),
    "unstar": ((), ("STARRED",), "star"),
    "important": (("IMPORTANT",), (), "not_important"),
    "not_important": ((), ("IMPORTANT",), "important"),
    "label": ((), (), "unlabel"),
    "unlabel": ((), (), "label"),
    "trash": ((), (), "untrash"),
    "untrash": ((), (), "trash"),
    "spam": ((), (), "not_spam"),
    "not_spam": ((), (), "spam"),
}


def _ids(value, name, what):
    if value is not None and (
        not isinstance(value, list)
        or not 1 <= len(value) <= 500
        or any(not isinstance(i, str) or not i.strip() or not i.isascii() or len(i) > 128 for i in value)
    ):
        raise Problem(name, f"Choose 1 to 500 {what} ids (up to 128 characters each)", 422)


def organize_selection(body):
    """(action, message ids, query, thread ids, limit, label): exactly one of ids, threads and query is given."""
    action, ids, query, threads = body.get("action"), body.get("ids"), body.get("query"), body.get("threads")
    if not isinstance(action, str) or action not in ORGANIZE_ACTIONS:
        raise Problem("action", "Choose one of " + ", ".join(ORGANIZE_ACTIONS), 422)
    if sum(x is not None for x in (ids, query, threads)) != 1:
        raise Problem("selection", "Choose either message ids, thread ids (threads) or a Gmail query", 422)
    _ids(ids, "ids", "message")
    _ids(threads, "threads", "thread")
    if query is not None and (not isinstance(query, str) or not query.strip() or len(query) > 4096):
        raise Problem("query", "A Gmail query is required (up to 4096 characters)", 422)
    limit = body.get("limit", 100)
    if type(limit) is not int or not 1 <= limit <= 500:
        raise Problem("limit", "limit must be between 1 and 500", 422)
    label = body.get("label")
    if action in ("label", "unlabel"):
        if not isinstance(label, str) or not label.strip() or len(label) > 225:
            raise Problem("label", "A label is required (up to 225 characters)", 422)
        label = label.strip()
    elif label is not None:
        raise Problem("label", "label is only used with label or unlabel", 422)
    unique = list(dict.fromkeys(ids)) if ids is not None else None
    return action, unique, query, list(dict.fromkeys(threads)) if threads is not None else None, limit, label


def visible_addresses(c, who):
    """Mailbox addresses this person may browse, their own first: the ones they hold a level on."""
    if who.role not in ("owner", "human"):
        return []
    return [box["address"] for box in mailbox_access.mailboxes_for(c, who)]


def reader(who):
    """A person (their Assistant included) or a bot's turn: what the mail routes answer."""
    if who.role not in ("owner", "human", "bot"):
        raise Problem("identity", "Mail is read by a person or a bot's turn", 403)


def usable_mailboxes(c, who):
    """Authorized mailbox descriptors keyed by address, preserving `kind` from the same authorization pass (Blocker 4)."""
    if who.role not in ("owner", "human", "bot"):
        return {}
    return {box["address"]: box for box in mailbox_access.mailboxes_for(c, who)}


def usable_addresses(c, who):
    """The mailboxes a person or a bot holds a level on, their own first."""
    return list(usable_mailboxes(c, who))


def can_access(c, who):
    return who.role in ("owner", "human") and bool(visible_addresses(c, who))


def require_mailbox(c, who, mailbox):
    addr = str(mailbox or "").strip().lower()
    allowed = usable_addresses(c, who)
    if not addr:
        raise Problem("mailbox", "mailbox is required", 422)
    if addr not in allowed:
        raise Problem("forbidden", "This mailbox is not visible", 403)
    return addr, allowed


def require_mailbox_read(c, who, mailbox):
    """Authorize `mailbox` AND capture personal classification from the SAME descriptor (Blocker 4: fail-closed).

    An own-address mailbox authorized as personal before it has a DB row carries `kind='personal'` in its descriptor
    (and anything not explicitly `kind=='shared'` is classified personal), preventing race or missing-row fail-open.
    """
    addr = str(mailbox or "").strip().lower()
    if not addr:
        raise Problem("mailbox", "mailbox is required", 422)
    boxes = usable_mailboxes(c, who)
    if addr not in boxes:
        # Preserve test monkeypatches of `usable_addresses` while still failing closed on classification.
        allowed = usable_addresses(c, who)
        if addr not in allowed:
            raise Problem("forbidden", "This mailbox is not visible", 403)
        box = None
    else:
        box = boxes[addr]
    was_personal = _is_personal_read(c, who, addr, box=box)
    return addr, was_personal


def live_read(store, who, mailbox):
    """Before a live read: (the mailbox, whether it was personal, the company's domains, its Gmail access). The
    connection is given back before Gmail is asked: the access takes its place in the gmail_live readers."""
    with store.read() as c:
        addr, was_personal = require_mailbox_read(c, who, mailbox)
        return addr, was_personal, mailbox_access.company_domains(c), gmail_live.Held(c, addr)


def _is_personal_read(c, who, addr, *, box=None):
    """Capture personal-mailbox classification at authorization time (BEFORE fetching Gmail bytes — Blocker 4)."""
    if not getattr(who, "attempt_id", ""):
        return False
    from backend import visibility

    if not visibility.is_assistant_turn(c, who):
        return False
    if isinstance(box, dict):
        # Fail closed: only explicitly `kind == 'shared'` mailboxes are non-personal.
        return box.get("kind") != "shared"
    return bool(visibility.mailbox_is_personal(c, addr))


def _taint_if_personal(store, who, addr, *, personal=None):
    """Guard S1: reading any `kind=personal` mailbox during an Assistant turn permanently taints that conversation.

    When `personal` was already captured at authorization time (before fetching Gmail), uses that snapshot so a
    concurrent share/conversion cannot race the taint. Fails CLOSED if tainting fails.
    """
    if not getattr(who, "attempt_id", ""):
        return
    from backend import visibility

    if personal is False:
        return
    if personal is None:
        with store.read() as c:
            if not _is_personal_read(c, who, addr):
                return
    visibility.taint_assistant_turn(store, who, source="personal_mail")


def taint_personal(store, who, addr):
    """Guard S1 for a read outside these routes (the Inbox's Mail lane, for any personal mailbox — own or delegated):
    taints an Assistant turn that read its words. The mailbox was personal when it was read, so its kind is not read
    again: a switch to shared since then must not skip the taint."""
    _taint_if_personal(store, who, addr, personal=True)


def epoch_bound(value, name):
    if not value:
        return None
    text = str(value).strip()
    if text.isdigit():
        return int(text)
    match = re.fullmatch(r"(\d+)([dhm])", text)
    if match:
        ts = H.shift(H.now(), seconds=-int(match[1]) * DURATION[match[2]])
        return int(H.parse_ts(ts).timestamp())
    at = H.parse_ts(text)
    if not at:
        raise Problem("date", f"{name} must be an ISO date/time, a unix epoch, or a duration such as 7d", 422)
    try:
        return int(at.timestamp())
    except (ValueError, OverflowError, OSError):
        raise Problem("date", f"{name} is out of range", 422) from None


def truthy(value):
    return str(value or "").strip().lower() in ("1", "true", "yes")


def message_public(row, body=False):
    attachments = json.loads(row["attachments"] or "[]")
    out = {
        "mailbox": row["mailbox"],
        "msg_id": row["msg_id"],
        "thread_id": row["thread_id"],
        "epoch": row["epoch"],
        "date": row["date"],
        "from_addr": row["from_addr"],
        "from_header": row["from_header"],
        "to": json.loads(row["to_addresses"] or "[]"),
        "cc": json.loads(row["cc"] or "[]"),
        "subject": row["subject"],
        "snippet": row["snippet"],
        "labels": json.loads(row["labels"] or "[]"),
        "has_attachment": bool(attachments),
        "attachment_count": len(attachments),
        "body_truncated": bool(row["body_truncated"]),
        "is_internal": bool(row["is_internal"]),
        "has_unsubscribe": bool(row["has_unsubscribe"]),
    }
    if body:
        out["body"] = row["body"]
        out["attachments"] = attachments
        out["rule_hits"] = json.loads(row["rule_hits"] or "[]")
        out["list_id"] = row["list_id"]
    return out


def gmail_query(q, label, since_epoch, until_epoch, has_attachment):
    terms = [f"({q.strip()})"] if q.strip() else []
    if label:
        terms.append("label:" + json.dumps(label, ensure_ascii=False))
    if since_epoch is not None:
        terms.append(f"after:{since_epoch}")
    if until_epoch is not None:
        terms.append(f"before:{until_epoch}")
    if truthy(has_attachment):
        terms.append("has:attachment")
    return " ".join(terms)


def live_message_public(mailbox, item, domains, body=False):
    """Adapt the shared Gmail normalizer to the stored read API's public shape, only in memory."""
    row = {
        **item,
        "mailbox": mailbox,
        "msg_id": item["id"],
        "from_addr": item["from"],
        "to_addresses": json.dumps(item["to"]),
        "cc": json.dumps(item["cc"]),
        "labels": json.dumps(item["labels"]),
        "attachments": json.dumps(item["attachments"]),
        "has_unsubscribe": item["unsubscribe"],
        "rule_hits": "[]",
    }
    everyone = [item["from"], *item["to"], *item["cc"]]
    row["is_internal"] = bool(item["from"]) and all(
        any(
            address.rpartition("@")[2] == domain or address.rpartition("@")[2].endswith("." + domain)
            for domain in domains
        )
        for address in everyone
    )
    return message_public(row, body=body)


CONNECTIONS = {"workspace": "workspace", "personal": "personal"}  # google_workspace.authority: anything else is none


def _mailbox_facts(c, addresses, people, who, auth):
    """What mailbox_view reads of these addresses, each table once however many there are. `agents` holds the inbox bots
    this caller may read, archived ones left out, each with its instructions row or None."""
    person_boxes = mailbox_access.person_mailboxes(c, people)
    persons = {address: routines.person_for_mailbox(address, person_boxes, people) for address in addresses}
    rows, agents = {}, {}
    for part in H.chunks(addresses):
        marks = ",".join("?" * len(part))
        sql = f"SELECT address,person_id,checked_at,check_error FROM mailboxes WHERE address IN ({marks})"
        rows.update((row["address"], row) for row in c.execute(sql, part))
    bots = {p["inbox_bot"] for p in persons.values() if p and p.get("inbox_bot")} if who.role != "bot" else ()
    if bots:
        states = {row["id"]: row["state"] for row in read_cache.rows(c, row_clock.BOTS)}
        live = sorted(bot for bot in bots if states.get(H.actor_id(bot), "archived") != "archived")
        agents = {bot: None for bot, level in auth.bot_accesses(c, who, live).items() if level["read"]}
    for part in H.chunks(list(agents)):
        marks = ",".join("?" * len(part))
        sql = f"SELECT bot,updated_at,length(content) AS size FROM mail_agent_instructions WHERE bot IN ({marks})"
        agents.update((row["bot"], row) for row in c.execute(sql, part))
    key, live_grants = google_workspace.active(c), google_workspace._live_mailboxes(c)
    return SimpleNamespace(persons=persons, rows=rows, agents=agents, key=key, live_grants=live_grants)


def mailbox_view(c, address, people, who, auth, box=None, preloaded=None):
    """One mailbox as the caller sees it. `preloaded`: _mailbox_facts of a list this address is in."""
    facts = preloaded or _mailbox_facts(c, [address], people, who, auth)
    row, person = facts.rows.get(address), facts.persons[address]
    bot = (person or {}).get("inbox_bot") or ""
    bot = bot if bot in facts.agents else ""
    instructions = facts.agents.get(bot)
    authority = google_workspace._decide(str(address or "").strip().lower(), facts.key, facts.live_grants)
    return {
        "address": address,
        "person_id": (person or {}).get("id") or (row["person_id"] if row else None),
        "name": (person or {}).get("name") or "",
        # When the server last read its Gmail (backend/gmail_watch.py), and why the last read failed.
        "synced_at": row["checked_at"] if row else None,
        "message_count": 0,
        "oldest_epoch": None,
        "newest_epoch": None,
        "error": row["check_error"] if row else None,
        "agent_bot": bot or None,
        "agent_instructions": bool(instructions and instructions["size"]),
        "agent_updated": instructions["updated_at"] if instructions and instructions["size"] else None,
        # What the caller may do here, and which credential the server reads it with (none: nothing can).
        "level": (box or {}).get("level") or mailbox_access.level(c, who, address),
        "may": (box or {}).get("may") or mailbox_access.may(c, who, address),
        "connection": CONNECTIONS.get(authority, "none"),
    }


class DraftBody(Contract):
    mailbox: str = Field(min_length=3, max_length=320)
    to: list[str] = Field(default_factory=list, max_length=50)
    cc: list[str] = Field(default_factory=list, max_length=50)
    bcc: list[str] = Field(default_factory=list, max_length=50)  # blind copies: the send gate counts and shows them
    subject: str = Field(default="", max_length=900)
    # The email text; a forward may have none (the forwarded message follows it).
    body: str = Field(default="", max_length=mail_compose.BODY_MAX)
    reply_to: str = Field(default="", max_length=200)  # a thread id: the reply answers its newest message from others
    reply_all: bool = False  # with reply_to: to the sender and everyone else on the message, the mailbox left out
    forward: str = Field(default="", max_length=200)  # a message id: forwarded with its files, after the text
    html: bool = False  # the body is Markdown, sent as HTML with the text as written beside it
    signature: bool = False  # the mailbox's Gmail signature under the text
    # Tico files to attach, in order: FILE (its current version) or FILE@N, each one the caller may download.
    attachments: list[str] = Field(default_factory=list, max_length=ATTACHMENTS_MAX)
    # Attachments of other emails in this mailbox, in order: MESSAGE/REF (refs from `tico email attachments`).
    email_attachments: list[str] = Field(default_factory=list, max_length=ATTACHMENTS_MAX)
    operation_id: str = Field(default="", max_length=200)


class LintBody(Contract):
    mailbox: str = Field(min_length=3, max_length=320)
    to: list[str] = Field(default_factory=list, max_length=50)
    cc: list[str] = Field(default_factory=list, max_length=50)
    bcc: list[str] = Field(default_factory=list, max_length=50)
    subject: str = Field(default="", max_length=900)
    body: str = Field(min_length=1, max_length=mail_compose.BODY_MAX)
    reply_to: str = Field(default="", max_length=200)
    reply_all: bool = False
    html: bool = False
    signature: bool = False


class DraftUpdateBody(Contract):
    """What changes in a draft; a field left out keeps what the draft has now (its files included)."""

    mailbox: str = Field(min_length=3, max_length=320)
    to: list[str] | None = Field(default=None, max_length=50)
    cc: list[str] | None = Field(default=None, max_length=50)
    bcc: list[str] | None = Field(default=None, max_length=50)
    subject: str | None = Field(default=None, max_length=900)
    body: str | None = Field(default=None, min_length=1, max_length=mail_compose.BODY_MAX)
    html: bool = False  # with body: it is Markdown, and replaces the draft's text and HTML both
    signature: bool = False  # with body: the mailbox's Gmail signature under it
    # Tico files and other emails' attachments (MESSAGE/REF) that together replace the draft's files, in order; [] for
    # both takes them all off.
    attachments: list[str] | None = Field(default=None, max_length=ATTACHMENTS_MAX)
    email_attachments: list[str] | None = Field(default=None, max_length=ATTACHMENTS_MAX)
    # The draft's message id the caller last saw: a draft changed since (by Gmail, a person or another edit) is
    # refused, not overwritten.
    message: str = Field(default="", max_length=200)
    operation_id: str = Field(default="", max_length=200)


def stale(addr, did, expected, current):
    """409 when the draft no longer holds the message the caller acted on."""
    if expected and current and expected != current:
        raise Problem(
            "draft_changed",
            f"Draft {did} in {addr} changed since you read it (its message is now {current}, not {expected}). Read it "
            f"again with `tico email draft-show {addr} {did}` and redo the change on what it says now",
            409,
            extra={"draft": did, "message": current},
        )


class AttachmentFileBody(Contract):
    mailbox: str = Field(min_length=3, max_length=320)
    name: str = Field(default="", max_length=255)  # the file's name in Tico; the attachment's own when left out
    title: str = Field(default="", max_length=300)
    task: str = Field(default="", max_length=100)
    scope: str = Field(default="", max_length=100)


class MailboxBody(Contract):
    mailbox: str = Field(min_length=3, max_length=320)


class LabelBody(Contract):
    mailbox: str = Field(min_length=3, max_length=320)
    name: str = Field(min_length=1, max_length=225)


def no_draft(addr, ident):
    return Problem(
        "not_found",
        f"{addr} has no draft {ident}: it was sent or discarded, or the id is neither a draft id (r-...) nor a draft's "
        f"message id. `tico email drafts {addr}` lists its drafts",
        404,
    )


def draft_public(addr, item, domains, body=False):
    """A draft's message as the read API shows a message, with its draft id and when it was last saved."""
    out = live_message_public(addr, item, domains, body=body)
    if not body:
        out["attachments"] = [a["name"] for a in item["attachments"]]
    return {"draft_id": item["draft"], **out, "updated": out["date"]}


def with_draft_ids(c, addr, messages):
    """Each draft's message among these carries its `draft_id`: the id a discard, update or send names."""
    ids = [m["msg_id"] for m in messages if "DRAFT" in m["labels"]]
    found = gmail_live.draft_ids(c, addr, ids) if ids else {}
    for m in messages:
        if m["msg_id"] in found:
            m["draft_id"] = found[m["msg_id"]]
    return messages


def read_draft(c, addr, ident):
    """The draft named by its draft id or its message's id, its message read whole; not_found when neither."""
    found = gmail_live.draft_message(c, addr, ident)
    if found is None:
        row = next(iter(gmail_live.draft_scan(c, addr, lambda r: r["message"] == ident, enough=bool)), None)
        found = gmail_live.draft_message(c, addr, row["id"]) if row else None
    if found is None:
        raise no_draft(addr, ident)
    return found


def edited_draft(raw, to=None, cc=None, subject=None, text=None, files=None, bcc=None, html=""):
    """A draft's MIME (base64url) with only the fields given changed, in place: every other header (In-Reply-To,
    References...) and part (an HTML version, a forwarded message, inline images) stays byte for byte as it was.
    `files` replaces the draft's attachments. New words with `html` replace the text and HTML both
    (multipart/alternative); new words alone for a draft whose text has an HTML version are refused: Tico cannot
    change the HTML to match, and dropping it would lose the draft's formatting. The Message-ID is removed for the
    caller to set. Returns the email.message.EmailMessage."""
    from email import policy
    from email.parser import BytesParser

    msg = BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))

    def put(name, value):
        del msg[name]
        if value:
            msg[name] = value

    if to is not None:
        put("To", ", ".join(to))
    if cc is not None:
        put("Cc", ", ".join(cc))
    if bcc is not None:
        put("Bcc", ", ".join(bcc))
    if subject is not None:
        put("Subject", subject[: mail_compose.SUBJECT_MAX])
    del msg["Message-ID"]
    if text is not None and html:
        _new_body(msg, text, html)
    elif text is not None:
        plain = msg.get_body(preferencelist=("plain",))
        if plain is None or msg.get_body(preferencelist=("html",)) is not None:
            raise Problem(
                "body",
                "This draft's text has an HTML version Tico cannot change to match. Give the new words with --html "
                "to replace both, change them in Gmail, or draft it again with `tico email draft` and discard this one",
                422,
            )
        plain.set_content(text)
    if files is not None:
        attached = {id(part) for part in msg.iter_attachments()}
        if attached:
            msg.set_payload([part for part in msg.iter_parts() if id(part) not in attached])
        for name, content_type, data in files:
            maintype, _, subtype = (content_type or "").partition("/")
            if not maintype or not subtype:
                maintype, subtype = "application", "octet-stream"
            msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=name)
    return msg


def _new_body(msg, text, html):
    """The draft's body replaced by `text` and `html` as multipart/alternative, its headers and files kept. A body with
    inline images (multipart/related) is refused: the new HTML could not name them."""
    from email.message import MIMEPart

    refused = Problem(
        "body",
        "This draft's body has parts Tico cannot replace (inline images). Change it in Gmail, or draft it again with "
        "`tico email draft` and discard this one",
        422,
    )
    kind = msg.get_content_type()
    if kind in ("text/plain", "text/html", "multipart/alternative"):
        if kind == "multipart/alternative" and any(p.is_multipart() for p in msg.iter_parts()):
            raise refused
        msg.clear_content()
        msg.set_content(text)
        msg.add_alternative(html, subtype="html")
        return
    if kind != "multipart/mixed":
        raise refused
    parts = list(msg.iter_parts())
    at = next(
        (
            i
            for i, part in enumerate(parts)
            if part.get_content_disposition() != "attachment"
            and part.get_content_type() in ("text/plain", "text/html", "multipart/alternative")
        ),
        None,
    )
    if at is None or any(p.is_multipart() for p in parts[at].iter_parts()):
        raise refused
    body = MIMEPart(policy=msg.policy)
    body.set_content(text)
    body.add_alternative(html, subtype="html")
    parts[at] = body
    msg.set_payload(parts)


def header_addresses(msg, name):
    from email.utils import getaddresses

    return mail_compose.addresses([a for _, a in getaddresses(msg.get_all(name) or [])])


def _no_live_changes(store, what):
    if store.settings.rehearsal or store.settings.demo:
        raise Problem("rehearsal", f"This install does not {what} live email", 403)


def _refused(c, who, addr, need):
    """403 unless `who` may `need` (draft, organize, send) on `addr`, naming the switch or the access that stops it."""
    if mailbox_access.may(c, who, addr).get(need):
        return
    words = {"draft": "write drafts in", "organize": "organize", "send": "send from"}[need]
    if mailbox_access.level(c, who, addr) == "read_write":
        raise Problem(
            "forbidden", f"Tico may not {words} {addr}: it is off in Library > Apps > More > Email settings", 403
        )
    raise Problem("forbidden", f"You may not {words} {addr} (Library > Apps > {addr} > Who may use it)", 403)


def answered(c, addr, body):
    """The message a reply answers (the thread's newest from someone else), or None for a new email."""
    return mail_compose.answered_in(addr, gmail_live.thread(c, addr, body.reply_to)) if body.reply_to else None


def recipients(addr, body, original):
    """(to, cc) the email goes to: as named; for a reply with no `to`, the answered message's sender; for a reply to
    all, everyone on the answered message but the mailbox."""
    if original and body.reply_all:
        return mail_compose.reply_all(addr, original, body.to, body.cc)
    if original:
        return mail_compose.addresses(body.to) or mail_compose.addresses(
            [original.get("from")]
        ), mail_compose.addresses(body.cc)
    return mail_compose.addresses(body.to), mail_compose.addresses(body.cc)


def compose(c, who, addr, body, mid, files=(), original=None):
    """(raw, thread id, recipients, subject, the message it answers or None) for a draft or a lint. `files` are the
    attachments' (name, content type, bytes), in order; a forward carries the forwarded message's own files first.
    `original` is the answered message when already read."""
    forward_id = getattr(body, "forward", "")
    if forward_id and body.reply_to:
        raise Problem("forward", "A forward is a new email: give forward or reply_to, not both", 422)
    if body.reply_all and not body.reply_to:
        raise Problem("reply_all", "reply_all answers a thread: give reply_to too", 422)
    if not forward_id and not body.body.strip():
        raise Problem("body", "Give the email text", 422)
    style = written(c, addr, body)
    bcc = mail_compose.addresses(body.bcc)
    if forward_id:
        source, carried = forwarded(c, addr, forward_id)
        raw, thread, to, subject = mail_compose.forward(
            addr, source, body.body, body.to, mid, cc=body.cc, attachments=[*carried, *files], bcc=bcc, **style
        )
        return raw, thread, to, subject, None
    original = original or answered(c, addr, body)
    if original:
        to, cc = recipients(addr, body, original)
        raw, thread, to, subject = mail_compose.reply(
            addr, original, body.body, mid, to=to, cc=cc, attachments=files, bcc=bcc, **style
        )
        return raw, thread, to, subject, original
    to = mail_compose.addresses(body.to)
    if not to:
        raise Problem("to", "A new email needs a recipient: --to, or --reply-to a thread", 422)
    text, html = mail_compose.bodies(body.body, **style)
    raw = mail_compose.build(
        to,
        body.subject,
        text,
        from_addr=addr,
        message_id=mid,
        cc=mail_compose.addresses(body.cc),
        bcc=bcc,
        attachments=files,
        html=html,
    )
    return raw, "", to, body.subject, None


def written(c, addr, body):
    """How the email is written, as mail_compose takes it: {markdown, signature}, the mailbox's Gmail signature read
    from Gmail when asked for. Asked for with none set in Gmail is refused, never silently left off."""
    signature = gmail_live.signature(c, addr) if body.signature else ""
    if body.signature and not signature:
        raise Problem("signature", f"{addr} has no Gmail signature: set one in Gmail, or leave out signature", 422)
    return {"markdown": body.html, "signature": signature}


def message_attachments(c, addr, mid):
    from .mail_lib import gmail as gm

    return gm.attachment_refs((gmail_live.payload(c, addr, mid, max_bytes=None) or {}).get("payload") or {})


def attachment_bytes(c, addr, mid, ref, cap=None):
    """One attachment of message `mid` by its ref (a1): (its listing, its bytes).
    A cap is supplied by callers composing outbound email."""
    from .mail_lib import Failure
    from .mail_lib import gmail as gm

    if not gm.valid_attachment_ref(ref):
        raise Problem("ref", "An attachment reference looks like a1: list them with `tico email attachments`", 422)
    item = next((a for a in message_attachments(c, addr, mid) if a["ref"] == ref), None)
    if item is None:
        raise Problem("not_found", f"Message {mid} has no attachment {ref}", 404)
    if cap is not None and item["size"] > cap:
        raise Problem("too_large", f"The attachment is over {cap // (1024 * 1024)} MB; open it in Gmail", 413)
    if item["inline"]:
        encoded, size = item["_data"], item["size"]
    elif item["attachment_id"]:
        fetched = gmail_live.attachment(c, addr, mid, item["attachment_id"])
        encoded, size = fetched["data"], max(item["size"], fetched["size"])
    else:
        raise Problem("not_found", f"Attachment {ref} has no data Gmail can give; open it in Gmail", 404)
    try:
        return item, gm.attachment_bytes(encoded, size, limit=cap)
    except Failure as bad:
        raise Problem("attachment", bad.msg, 502) from bad


def email_files(c, addr, refs, room):
    """Attachments of emails in mailbox `addr` for a draft: (metadata [{ref, name, content_type, size, digest}],
    [(name, type, bytes)]). `refs` are MESSAGE/REF; their sizes together are checked against `room` (bytes) before any
    is read."""
    wanted = []
    for given in refs or ():
        mid, slash, part = str(given).strip().rpartition("/")
        if not slash or not mid or not part:
            raise Problem("email_attachments", f"{given} is not MESSAGE/REF, such as 18c2f0a1b2c3d4e5/a1", 422)
        wanted.append((mid, part))
    if not wanted:
        return [], []
    listed = {
        mid: {a["ref"]: a for a in message_attachments(c, addr, mid)} for mid in dict.fromkeys(m for m, _ in wanted)
    }
    declared = sum(int((listed[mid].get(part) or {}).get("size") or 0) for mid, part in wanted)
    if declared > room:
        raise Problem(
            "attachments",
            f"These files are {declared / mail_compose.MB:.1f} MB; an email through Tico carries about "
            f"{mail_compose.RAW_MAX * 3 // 4 // mail_compose.MB} MB of files. Attach fewer, or share a link",
            413,
        )
    found, files = [], []
    for mid, part in wanted:
        item, data = attachment_bytes(c, addr, mid, part, cap=room)
        room -= len(data)
        kind = item["type"] or "application/octet-stream"
        found.append(
            {
                "ref": f"{mid}/{part}",
                "name": item["name"],
                "content_type": kind,
                "size": len(data),
                "digest": hashlib.sha256(data).hexdigest(),
            }
        )
        files.append((item["name"], kind, data))
    return found, files


def read_audit(c, who, addr, found, why):
    """Each other email's attachment a draft carries is read from the mailbox: audited as its download is."""
    for f in found:
        mid, _, ref = f["ref"].rpartition("/")
        H.event(
            c,
            who.actor,
            "mail.read",
            mid,
            {"mailbox": addr, "kind": "attachment", "ref": ref, "bytes": f["size"], "for": why},
        )


def forwarded(c, addr, mid):
    """The message being forwarded, whole: (its headers with its full text, never the read API's shortened one, and its
    files as (name, type, bytes), in order, within the outbound MIME budget. A file Gmail cannot give refuses the
    forward, never drops out of it; a text over the email's limit is refused when the email is built."""
    from .mail_lib import Failure
    from .mail_lib import gmail as gm

    raw = gmail_live.payload(c, addr, mid)
    source = gm.normalize(raw)
    source["body"] = gm.body_text(raw.get("payload") or {})[0]
    cap, files = mail_compose.RAW_MAX * 3 // 4, []
    for item in gm.attachment_refs(raw.get("payload") or {}):
        if item["size"] > cap:
            raise Problem("too_large", f"{item['name']} is over {cap // (1024 * 1024)} MB; forward it from Gmail", 413)
        if item["inline"]:
            encoded, size = item["_data"], item["size"]
        elif item["attachment_id"]:
            fetched = gmail_live.attachment(c, addr, mid, item["attachment_id"])
            encoded, size = fetched["data"], max(item["size"], fetched["size"])
        else:
            raise Problem("attachment", f"Gmail gives no data for {item['name']}; forward this message from Gmail", 502)
        try:
            data = gm.attachment_bytes(encoded, size, limit=cap)
            cap -= len(data)
            files.append((item["name"], item["type"], data))
        except Failure as bad:
            raise Problem("attachment", bad.msg, 502) from bad
    return source, files


def attachment_file(c, app, auth, who, ref):
    """One attachment named by a Tico file id, FILE or FILE@N: {ref, name, content_type, size, digest}, read under the
    check its download makes (GET /api/v2/files/{id}): a Library file through Files.readable_version, any other
    stored file (a message's or a task's) through media.blob_for. One the caller may not read is not found."""
    from backend.files import is_file_id
    from backend.media import blob_for

    fid, at, number = str(ref).strip().partition("@")
    if not fid or at and not (number.isdigit() and int(number) >= 1):
        raise Problem(
            "attachments",
            f"{ref} is not a Tico file id (FILE or FILE@N); a file on your computer goes up with "
            "`tico email draft --attach PATH`",
            422,
        )
    version = int(number) if number else None
    library = is_file_id(fid) or c.execute("SELECT 1 FROM bot_files WHERE id=?", (fid,)).fetchone()
    if library:
        try:
            v = app.state.files.readable_version(c, who, fid, version)
            return {
                "ref": f"{fid}@{v['version']}",
                "name": v["name"],
                "content_type": v["mime"],
                "size": v["size"],
                "digest": v["blob_digest"],
            }
        except Problem as exc:
            # An adopted legacy blob id is also a plain stored file, as its download falls back to (media.py).
            if is_file_id(fid) or version not in (None, 1) or exc.status not in (403, 404):
                raise
    if version not in (None, 1):
        raise Problem("not_found", "File version not found", 404)
    row = blob_for(c, auth, who, fid)
    return {
        "ref": fid,
        "name": row["name"],
        "content_type": row["content_type"],
        "size": row["size"],
        "digest": row["digest"],
    }


def attachment_files(store, app, auth, who, refs):
    """The attachments' metadata (attachment_file) and then their bytes: (metadata, [(name, type, bytes)]). Files
    together over the email's limit are refused before any is read."""
    if not refs:
        return [], []
    if who.via == mailbox_access.ROUTINE_VIA:
        # A routine turn acts on its person's mail alone: their Tico files are not its to read.
        raise Problem("forbidden", "A routine turn may attach only the mailbox's own emails' files", 403)
    with store.read() as c:
        found = [attachment_file(c, app, auth, who, ref) for ref in refs]
    total = sum(int(f["size"] or 0) for f in found)
    if total * 4 // 3 > mail_compose.RAW_MAX:
        raise Problem(
            "attachments",
            f"These files are {total / mail_compose.MB:.1f} MB; an email through Tico carries about "
            f"{mail_compose.RAW_MAX * 3 // 4 // mail_compose.MB} MB of files. Send fewer or smaller files, or share "
            "a link",
            413,
        )
    blobs = app.state.blobs
    return found, [(f["name"], f["content_type"] or "application/octet-stream", blobs.get(f["digest"])) for f in found]


def _verdict(review):
    """The second reviewer's verdict in a word: send, stop, or None when it gave none."""
    return None if review is None else ("send" if review else "stop")


def _writing_bot(store, who):
    """The bot whose writing a draft is, or "" for a person's own: a bot's turn, or a person's Assistant (or Agent Ops)
    acting for them, which arrives as its person but is checked as the bot that wrote it (org_rule_check)."""
    from backend import org_rule_check

    found = org_rule_check.checked_as(who, store.settings.assistant_bot)
    sender = found[1] if found else ""
    return sender if sender.startswith("bot:") else ""


def _bot_checks(auth, c, bot, addr, snap, thread, reply_id):
    """A bot's own draft meets the lint (an error refuses it) before Gmail sees it; the second reviewer's context,
    or None for a person's draft."""
    from . import email_sending as ES

    if not bot:
        return None
    errors = ES.lint_findings(snap)["errors"]
    if errors:
        raise Problem(
            "lint",
            "The lint refused this draft: "
            + ", ".join(e["id"] for e in errors)
            + ". "
            + str(errors[0].get("fix") or ""),
            422,
            extra={"lint": [e["id"] for e in errors]},
        )
    ask = SimpleNamespace(reply_to_id=reply_id, thread_id=thread, approval_id="")
    return ES.review_context(c, auth, bot, ask, addr, snap)


router = api_routing.router()


@router.post(
    "/api/v2/mail/messages/organize",
    **api_v2(
        "Email",
        "organizeMailMessages",
        "Organize up to 500 messages (by id, thread or query) live in Whole Workspace Gmail: archive, read, star, "
        "important, labels, spam and trash, each with its undo; requires organize access; never deletes for good",
        "MailOrganizeResult",
        request_body={"required": True, "content": {"application/json": {"schema": ref("MailOrganizeBody")}}},
        responses={"403": error("Organize access or the company organize switch is off")},
    ),
)
def organize(request: Request, body: dict, deps: Injected):
    store = deps.store
    who = request.state.identity
    addr = body.get("mailbox")
    if not isinstance(addr, str) or not addr.strip() or len(addr) > 254:
        raise Problem("mailbox", "mailbox is required", 422)
    addr = addr.strip().lower()

    def access(c):
        if not mailbox_access.may(c, who, addr)["organize"]:
            if mailbox_access.level(c, who, addr) == "read_write":
                reason = f"Tico may not organize {addr}: it is off in Library > Apps > More > Email settings"
            else:
                reason = f"You may not organize {addr} (Library > Apps > {addr} > Who may use it)"
            raise Problem("forbidden", reason, 403)
        if not google_tokens.covered(c, addr):
            raise Problem("mailbox", "Live organizing needs Whole Workspace or Connect Google", 422)
        if store.settings.rehearsal or store.settings.demo:
            raise Problem("rehearsal", "This install does not organize live email", 403)

    key, selection_operation = request.headers.get("idempotency-key"), request.url.path + ":selection"
    with store.read() as c:
        access(c)
        action, ids, query, threads, limit, label = organize_selection(body)
        if who.via == mailbox_access.ROUTINE_VIA and action in ROUTINE_REFUSED_ACTIONS:
            raise Problem("forbidden", f"A routine turn may not {action} mail; archive or label it instead", 403)
        completed = store.saved(c, who, request.url.path, key)
        if ids is None and not completed and not store.saved(c, who, selection_operation, key):
            if threads is not None:
                ids = gmail_live.thread_message_ids(c, addr, threads)
            else:
                ids = gmail_live.message_ids(c, addr, query, limit)
    if completed:

        def expired(c):
            raise Problem("receipt_expired", "This organize receipt expired; retry the request", 409)

        return store.mutate(who, request.url.path, key, body, expired, check=access)
    # Retain only ids before writing Gmail. A retry of an archive query must not pick another page of mail.
    ids = store.mutate(who, selection_operation, key, body, lambda c: {"ids": ids}, check=access)["ids"]
    with store.read() as c:
        access(c)
        add, remove, inverse = ORGANIZE_ACTIONS[action]
        if label is not None and ids:
            label_id = gmail_live.resolve_label(c, addr, label, create=action == "label")
            add, remove = ((label_id,), ()) if action == "label" else ((), (label_id,))
        if action in ("trash", "untrash"):
            gmail_live.trash(c, addr, ids, restore=action == "untrash")
        elif action in ("spam", "not_spam"):
            gmail_live.spam(c, addr, ids, restore=action == "not_spam")
        else:
            gmail_live.organize(c, addr, ids, add=add, remove=remove)
    # The Inbox's Mail lane reads this mailbox again; until then a count leaves out what just left its unread mail.
    unread = {"INBOX", "UNREAD"}
    gone = ids if unread & set(remove) or action in ("trash", "spam") else ()
    back = bool(unread & set(add)) or action in ("untrash", "not_spam")
    inbox_mail.invalidate(addr, gone=gone, drop_stale=back)
    detail = {"mailbox": addr, "action": action, "label": label, "count": len(ids), "ids": ids}
    label_fields = {"label": label} if label is not None else {}
    result = {
        "mailbox": addr,
        "action": action,
        "count": len(ids),
        "ids": ids,
        **label_fields,
        "undo": {"action": inverse, "ids": ids, **label_fields},
    }

    def record(c):
        H.event(c, who.actor, "mail.organize", addr, detail)
        return result

    return store.mutate(who, request.url.path, key, body, record, check=access)


@router.get("/api/v2/mail/access")
def mail_access(request: Request, deps: Injected, mailbox: str = ""):
    """What the caller may do: on every mailbox it holds, and on `mailbox` when named. A person (their Assistant
    included, which is them) or a bot's turn; a computer holds no mailbox."""
    store = deps.store
    who = request.state.identity
    if who.role not in ("owner", "human", "bot"):
        raise Problem("identity", "Mail access is answered for a person or a bot's turn", 403)
    with store.read_transaction() as c:
        principal = mailbox_access.principal(c, who)
        out = {
            "principal": principal.ref,
            "mailboxes": mailbox_access.mailboxes_for(c, principal),
            "company": google_workspace.permissions(c),
        }
        addr = str(mailbox or "").strip().lower()
        if addr:
            out.update(
                {
                    "mailbox": addr,
                    "level": mailbox_access.level(c, principal, addr),
                    "may": mailbox_access.may(c, principal, addr),
                }
            )
        return out


@router.get("/api/v2/mail/mailboxes")
def mailboxes(request: Request, deps: Injected):
    store = deps.store
    auth = deps.auth
    who = request.state.identity
    reader(who)
    with store.read_transaction() as c:
        people = roster(c)
        boxes = mailbox_access.mailboxes_for(c, who)
        facts = _mailbox_facts(c, [box["address"] for box in boxes], people, who, auth) if boxes else None
        return {"mailboxes": [mailbox_view(c, box["address"], people, who, auth, box, facts) for box in boxes]}


@router.get("/api/v2/mail/agent")
def agent_instructions(request: Request, deps: Injected, mailbox: str = ""):
    store = deps.store
    auth = deps.auth
    who = request.state.identity
    human_only(who)
    with store.read() as c:
        addr, _ = require_mailbox(c, who, mailbox)
        people = roster(c)
        person = routines.person_for_mailbox(addr, routines.message_bot_mailboxes(c, people), people)
        bot = (person or {}).get("inbox_bot") or ""
        bot_row = H.bot(c, bot) if bot else None
        if not bot_row or bot_row["state"] == "archived" or not auth.bot_access(c, who, bot)["read"]:
            raise Problem("not_found", "This mailbox has no visible agent", 404)
        row = c.execute("SELECT content,updated_at FROM mail_agent_instructions WHERE bot=?", (bot,)).fetchone()
        if not row or not row["content"].strip():
            raise Problem("not_found", "Agent instructions are not available yet", 404)
        return {"mailbox": addr, "bot": bot, "instructions": row["content"], "updated_at": row["updated_at"]}


@router.get("/api/v2/mail/messages")
def messages(
    request: Request,
    deps: Injected,
    mailbox: str = "",
    q: str = "",
    label: str = "",
    since: str = "",
    until: str = "",
    has_attachment: str = "",
    cursor: str = "",
    limit: int = LIMIT_DEFAULT,
):
    store = deps.store
    who = request.state.identity
    reader(who)
    cap = min(LIMIT_MAX, max(1, int(limit or LIMIT_DEFAULT)))
    since_epoch, until_epoch = epoch_bound(since, "since"), epoch_bound(until, "until")
    if not mailbox:
        with store.read() as c:
            if not usable_addresses(c, who):
                return {"messages": [], "next_cursor": None, "q": q}
        raise Problem("mailbox", "Choose a mailbox to read live from Gmail", 422)
    addr, was_personal, domains, gmail = live_read(store, who, mailbox)
    query = gmail_query(q, label, since_epoch, until_epoch, has_attachment)
    page = gmail_live.list(gmail, addr, query, page_token=cursor, limit=min(cap, gmail_live.LIMIT_MAX))
    listed = [live_message_public(addr, item, domains) for item in page["messages"]]
    out = {**page, "messages": with_draft_ids(gmail, addr, listed)}
    _taint_if_personal(store, who, addr, personal=was_personal)
    return out


@router.get("/api/v2/mail/threads/{thread_id}")
def thread(request: Request, thread_id: str, deps: Injected, mailbox: str = ""):
    store = deps.store
    who = request.state.identity
    reader(who)
    tid = str(thread_id or "").strip()
    if not tid:
        raise Problem("thread", "thread_id is required", 422)
    # The thread is read outside the write lock; the audit event is written, in a short transaction, before
    # anything is returned.
    addr, was_personal, domains, gmail = live_read(store, who, mailbox)
    items = [live_message_public(addr, item, domains, body=True) for item in gmail_live.thread(gmail, addr, tid)]
    out = {"mailbox": addr, "thread_id": tid, "messages": with_draft_ids(gmail, addr, items)}
    with store.transaction() as c:
        H.event(c, who.actor, "mail.read", tid, {"mailbox": addr, "kind": "thread", "messages": len(items)})
        if was_personal:
            from backend import visibility

            visibility.taint_assistant_turn(c, who, source="personal_mail")
    return out


@router.get("/api/v2/mail/messages/{msg_id}")
def message(request: Request, msg_id: str, deps: Injected, mailbox: str = ""):
    """One message with its body. A draft id (r-...) reads that draft's message, with its `draft_id`."""
    store = deps.store
    who = request.state.identity
    reader(who)
    mid = str(msg_id or "").strip()
    if not mid:
        raise Problem("message", "msg_id is required", 422)
    addr, was_personal, domains, gmail = live_read(store, who, mailbox)
    if DRAFT_ID.fullmatch(mid):
        out = draft_public(addr, read_draft(gmail, addr, mid), domains, body=True)
    else:
        found = live_message_public(addr, gmail_live.message(gmail, addr, mid), domains, True)
        out = with_draft_ids(gmail, addr, [found])[0]
    with store.transaction() as c:
        H.event(c, who.actor, "mail.read", mid, {"mailbox": addr, "kind": "message", "thread_id": out["thread_id"]})
        if was_personal:
            from backend import visibility

            visibility.taint_assistant_turn(c, who, source="personal_mail")
    return out


@router.get("/api/v2/mail/drafts")
def drafts(
    request: Request,
    deps: Injected,
    mailbox: str = "",
    q: str = "",
    thread: str = "",
    cursor: str = "",
    limit: int = LIMIT_DEFAULT,
):
    """The mailbox's drafts, newest first, whoever made them: each its draft id, message id, thread, recipients,
    subject, when it was last saved and its files' names. `q` is a Gmail query over drafts; `thread` keeps one
    thread's drafts."""
    store = deps.store
    who = request.state.identity
    reader(who)
    addr, was_personal, domains, gmail = live_read(store, who, mailbox)
    page = gmail_live.drafts(
        gmail,
        addr,
        q.strip(),
        thread.strip(),
        cursor,
        min(max(1, int(limit or LIMIT_DEFAULT)), gmail_live.LIMIT_MAX),
    )
    out = {**page, "mailbox": addr, "drafts": [draft_public(addr, d, domains) for d in page["drafts"]]}
    _taint_if_personal(store, who, addr, personal=was_personal)
    return out


@router.get("/api/v2/mail/drafts/{draft_id}")
def draft_read(request: Request, draft_id: str, deps: Injected, mailbox: str = ""):
    """One draft, named by its draft id or its message's id: headers, body and files; audited as a read."""
    store = deps.store
    who = request.state.identity
    reader(who)
    did = str(draft_id or "").strip()
    addr, was_personal, domains, gmail = live_read(store, who, mailbox)
    out = draft_public(addr, read_draft(gmail, addr, did), domains, body=True)
    with store.transaction() as c:
        H.event(c, who.actor, "mail.read", out["msg_id"], {"mailbox": addr, "kind": "draft", "draft": out["draft_id"]})
        if was_personal:
            from backend import visibility

            visibility.taint_assistant_turn(c, who, source="personal_mail")
    return out


@router.post("/api/v2/mail/drafts")
def draft(request: Request, body: DraftBody, deps: Injected):
    """A Gmail draft in a mailbox the caller may write drafts in: a new email, or a reply in a thread. The same
    draft asked again (the same words and files, or the same operation_id) finds the first one. `attachments` are
    Tico files the caller may download, `email_attachments` other emails' attachments in this mailbox, sent as they
    are now (multipart/mixed). `bcc` is kept in the draft: the send gate counts it and shows it before an OK.
    `html` sends the body (Markdown) as HTML too; `signature` adds the mailbox's Gmail one. A bot's own draft meets
    the lint (an error refuses it) and the second reviewer, whose verdict comes back; who receives it, and whether
    it is sent at all, is the send gate's to decide when it is sent."""
    store = deps.store
    auth = deps.auth
    from . import email_sending as ES
    from .email_content import snapshot

    who = request.state.identity
    reader(who)
    addr = body.mailbox.strip().lower()
    bot = _writing_bot(store, who)
    with store.read() as c:
        require_mailbox(c, who, addr)
        _refused(c, who, addr, "draft")
        _no_live_changes(store, "write")
        original = answered(c, addr, body)
    # The draft's own words make its Message-ID: asked again (a retry, a rerun step) it is found, not made twice.
    # Each file counts as it is now, its version and the hash of its bytes: other files, or a file changed since,
    # are another draft. A reply also counts the message it answers and whom it goes to: the same words after a
    # newer message in the thread are another draft, never the old one with its old recipients. A new email
    # without files keeps the key it always had.
    found, files = attachment_files(store, request.app, auth, who, body.attachments)
    room = mail_compose.RAW_MAX * 3 // 4 - sum(int(f["size"] or 0) for f in found)
    with store.read() as c:
        mailed, mail_files = email_files(c, addr, body.email_attachments, room)
    attached = [json.dumps([[f["ref"], f["digest"]] for f in found])] if found else []
    answers = ["answers:" + original["id"], *recipients(addr, body, original)] if original else []
    # A reply to all and a forward are other drafts than the same words as a plain reply or a new email.
    kind = (["reply_all"] if body.reply_all else []) + (["forward:" + body.forward] if body.forward else [])
    # So are a Bcc, HTML, a signature and other emails' files; a draft with none of them keeps the key it had.
    more = {
        "bcc": mail_compose.addresses(body.bcc),
        "html": body.html,
        "signature": body.signature,
        "email_attachments": [[f["ref"], f["digest"]] for f in mailed],
    }
    more = {k: v for k, v in more.items() if v}
    kind += [json.dumps(more, sort_keys=True)] if more else []
    key = mail_compose.key(
        who.actor,
        addr,
        body.operation_id,
        body.reply_to,
        body.to,
        body.cc,
        body.subject,
        body.body,
        *attached,
        *answers,
        *kind,
    )
    mid = mail_compose.message_id("draft", key, addr)
    with store.read() as c:
        raw, thread, to, subject, original = compose(c, who, addr, body, mid, [*files, *mail_files], original)
        snap = snapshot(raw, addr)
        review = _bot_checks(auth, c, bot, addr, snap, thread, original["id"] if original else "")
    made = mail_compose.ensure_draft(store, addr, raw, thread, mid)
    if not made["created"]:
        # Found, not made: answer with what the draft says now (a person may have changed it in Gmail since).
        with store.read() as c:
            snap = snapshot(gmail_live.draft_raw(c, addr, made["id"])["raw"], addr)
        subject = snap["subject"]
    to, cc = snap["recipient_headers"]["to"], snap["recipient_headers"]["cc"]
    checked = ES.classify(request.app, store, snap, review) if bot else {}
    verdict = checked.get("review")
    # The verdict a bot's draft got, with its reason, is kept beside the draft: what the bot was told can be read back.
    said = {"review": _verdict(verdict), "review_reason": checked.get("review_reason", "")} if bot else {}
    with store.transaction() as c:
        read_audit(c, who, addr, mailed, "draft")
        H.event(
            c,
            who.actor,
            "mail.draft",
            addr,
            {"mailbox": addr, "draft": made["id"], "thread": made["thread"], "created": made["created"], **said},
        )
    return {
        "mailbox": addr,
        "draft": made["id"],
        "message": made["message"],
        "thread": made["thread"] or thread,
        # Whom the draft goes to, read from its MIME: what a send of it freezes.
        "to": to,
        "cc": cc,
        "bcc": snap["recipient_headers"]["bcc"],
        "subject": subject,
        "attachments": [{k: f[k] for k in ("ref", "name", "content_type", "size")} for f in [*found, *mailed]],
        # A forward carries the forwarded message's files first, then the ones named here.
        **(
            {
                "forwarded": [
                    a["name"] for a in snap["attachments"][: len(snap["attachments"]) - len(found) - len(mailed)]
                ]
            }
            if body.forward
            else {}
        ),
        "created": made["created"],
        # The second reviewer on a bot's own draft: send, stop (rewrite it), or None when it could not answer.
        # `review_reason` says why in words whenever it is not send (backend/modules/channels/mail/email_sending.py `reviewed`).
        "review": _verdict(verdict),
        "review_reason": checked.get("review_reason", ""),
    }


@router.patch("/api/v2/mail/drafts/{draft_id}")
def update_draft(request: Request, draft_id: str, body: DraftUpdateBody, deps: Injected):
    """Change a draft in place, keeping its draft id (Gmail gives its message a new id): any of to, cc, bcc,
    subject, body (with html and signature) and files (Tico files and other emails' attachments, which together
    replace the draft's). Everything else in it (its thread headers, an HTML version, a forwarded message) stays as
    it was; new words without html for a draft with an HTML version are refused rather than dropping it. Named by
    its message id, or with `message`, a draft changed since is refused (409). A retry under the same Idempotency-Key answers the
    first change, never writing it again. A bot's draft (an Assistant's included) meets the lint and the second
    reviewer again, as a new one does."""
    store = deps.store
    auth = deps.auth
    from . import email_sending as ES
    from .email_content import snapshot

    who = request.state.identity
    reader(who)
    addr = body.mailbox.strip().lower()
    bot = _writing_bot(store, who)
    ident = str(draft_id or "").strip()
    key = request.headers.get("idempotency-key")
    if (body.html or body.signature) and body.body is None:
        raise Problem("body", "html and signature go with a new body", 422)

    was_personal = False

    def access(c):
        nonlocal was_personal
        _, personal = require_mailbox_read(c, who, addr)
        if personal:
            was_personal = True
        _refused(c, who, addr, "draft")
        _no_live_changes(store, "change")

    is_replay = False
    with store.read() as c:
        access(c)
        if store.saved(c, who, request.url.path, key):
            is_replay = True
        else:
            found = gmail_live.draft_resolve(c, addr, ident)
            if not found:
                raise no_draft(addr, ident)
            current = gmail_live.draft_raw(c, addr, found["id"])
    if is_replay:
        # Guard S1 + Blocker 3: idempotent replay still returns retained recipients/subject from a personal mailbox -> taint!
        if was_personal:
            _taint_if_personal(store, who, addr, personal=True)

        def expired(c):
            raise Problem("receipt_expired", "This draft change's receipt expired; read the draft again", 409)

        return store.mutate(who, request.url.path, key, body.model_dump(), expired, check=access)
    # Named by a message id, that message is the version the caller saw.
    expected = body.message or (ident if ident == found["message"] else "")
    stale(addr, found["id"], expected, current["message"])
    listed, files = attachment_files(store, request.app, auth, who, body.attachments or [])
    room = mail_compose.RAW_MAX * 3 // 4 - sum(int(f["size"] or 0) for f in listed)
    text, html = body.body, ""
    with store.read() as c:
        mailed, mail_files = email_files(c, addr, body.email_attachments, room)
        if body.body is not None:
            text, html = mail_compose.bodies(body.body, **written(c, addr, body))
    replaced = body.attachments is not None or body.email_attachments is not None
    msg = edited_draft(
        current["raw"],
        to=mail_compose.addresses(body.to) if body.to is not None else None,
        cc=mail_compose.addresses(body.cc) if body.cc is not None else None,
        bcc=mail_compose.addresses(body.bcc) if body.bcc is not None else None,
        subject=body.subject,
        text=text,
        html=html,
        files=[*files, *mail_files] if replaced else None,
    )
    if not header_addresses(msg, "To") + header_addresses(msg, "Cc") + header_addresses(msg, "Bcc"):
        raise Problem("to", "A draft needs a recipient: --to", 422)
    mid = mail_compose.message_id(
        "draft", mail_compose.key(who.actor, addr, found["id"], hashlib.sha256(msg.as_bytes()).hexdigest()), addr
    )
    msg["Message-ID"] = mid
    mime = msg.as_bytes()
    if len(mime) > mail_compose.RAW_MAX:
        raise Problem("attachments", "This draft would be over the email's size limit; attach fewer files", 413)
    raw = base64.urlsafe_b64encode(mime).decode().rstrip("=")
    thread = current["thread"] if msg["In-Reply-To"] or msg["References"] else ""
    snap = snapshot(raw, addr)
    # Guard S1 + CR: commit personal taint BEFORE mutating Gmail (`draft_update`), so a failed taint write
    # fails closed without leaving Gmail mutated ahead of a missing receipt!
    if was_personal:
        _taint_if_personal(store, who, addr, personal=True)
    with store.read() as c:
        access(c)  # again at the write: the files were read since
        reply_id = ES.resolve_reply(c, addr, snap, "", thread)[0] if thread else ""
        review = _bot_checks(auth, c, bot, addr, snap, thread, reply_id)
        again = gmail_live.draft_get(c, addr, found["id"])
        if again is None:
            raise no_draft(addr, ident)
        stale(addr, found["id"], current["message"], again["message"])
        made = gmail_live.draft_update(c, addr, found["id"], raw, thread)
    checked = ES.classify(request.app, store, snap, review) if bot else {}
    said = {"review": _verdict(checked.get("review")), "review_reason": checked.get("review_reason", "")}
    result = {
        "mailbox": addr,
        "draft": made["id"],
        "message": made["message"],
        "previous_message": current["message"],
        "thread": made["thread"] or thread,
        "to": snap["recipient_headers"]["to"],
        "cc": snap["recipient_headers"]["cc"],
        "bcc": snap["recipient_headers"]["bcc"],
        "subject": snap["subject"],
        "attachments": [{"name": a["name"], "content_type": a["type"], "size": a["size"]} for a in snap["attachments"]],
        "updated": True,
        **said,
    }

    def record(c):
        # The draft's words changed: a later `draft` of its old words is another draft, and of these words is this.
        c.execute("DELETE FROM mail_drafts WHERE draft_id=? OR message_id=?", (made["id"], mid))
        c.execute(
            "INSERT INTO mail_drafts(message_id,mailbox,claimed_at,draft_id,message,thread) VALUES(?,?,?,?,?,?)",
            (mid, addr, H.now(), made["id"], made["message"], made["thread"]),
        )
        read_audit(c, who, addr, mailed, "draft")
        H.event(
            c,
            who.actor,
            "mail.draft_updated",
            addr,
            {"mailbox": addr, "draft": made["id"], "thread": made["thread"], **(said if bot else {})},
        )
        # Guard S1 + Blocker 3: draft edit returns retained recipient headers/subject from a personal mailbox -> taint!
        if was_personal:
            from backend import visibility

            visibility.taint_assistant_turn(c, who, source="personal_mail")
        return result

    # Guard S1 + Blocker 3: taint again if `access(c)` newly classified personal before `store.mutate`.
    if was_personal:
        _taint_if_personal(store, who, addr, personal=True)
    return store.mutate(who, request.url.path, key, body.model_dump(), record, check=access)


@router.delete("/api/v2/mail/drafts/{draft_id}")
def discard(request: Request, draft_id: str, deps: Injected, mailbox: str = "", message: str = ""):
    """Discard one draft, named by its draft id or its message's id, whoever made it. Gmail deletes a draft for
    good. A name that is no draft is not_found, never a silent false. With `message` (the draft's message id the
    caller last saw), a draft changed since is refused (409), not discarded."""
    store = deps.store
    who = request.state.identity
    reader(who)
    ident = str(draft_id or "").strip()
    with store.read() as c:
        addr, _ = require_mailbox(c, who, mailbox)
        _refused(c, who, addr, "draft")
        _no_live_changes(store, "change")
        found = gmail_live.draft_resolve(c, addr, ident)
        if not found:
            raise no_draft(addr, ident)
        stale(addr, found["id"], message.strip(), found["message"])
        deleted = gmail_live.draft_delete(c, addr, found["id"])
    with store.transaction() as c:
        H.event(
            c,
            who.actor,
            "mail.draft_discarded",
            addr,
            {"mailbox": addr, "draft": found["id"], "message": found["message"], "deleted": deleted},
        )
    return {"mailbox": addr, "draft": found["id"], "message": found["message"], "deleted": deleted}


@router.post("/api/v2/mail/lint")
def lint(request: Request, body: LintBody, deps: Injected):
    """The deterministic lint on an email before it is drafted: errors refuse a bot's draft, warnings do not."""
    store = deps.store
    from . import email_sending as ES
    from .email_content import snapshot

    who = request.state.identity
    reader(who)
    addr = body.mailbox.strip().lower()
    with store.read() as c:
        require_mailbox(c, who, addr)
        raw, *_ = compose(c, who, addr, body, mail_compose.message_id("lint", "check", addr))
        found = ES.lint_findings(snapshot(raw, addr))
    return {"mailbox": addr, "ok": not found["errors"], "errors": found["errors"], "warnings": found["warnings"]}


_attachments = message_attachments


@router.get("/api/v2/mail/messages/{msg_id}/attachments")
def attachments(request: Request, msg_id: str, deps: Injected, mailbox: str = ""):
    store = deps.store
    who = request.state.identity
    reader(who)
    mid = str(msg_id or "").strip()
    addr, was_personal, _, gmail = live_read(store, who, mailbox)
    found = [
        {k: item[k] for k in ("ref", "name", "type", "size", "part_id", "attachment_id")}
        for item in _attachments(gmail, addr, mid)
    ]
    with store.transaction() as c:
        H.event(c, who.actor, "mail.read", mid, {"mailbox": addr, "kind": "attachments", "count": len(found)})
        if was_personal:
            from backend import visibility

            visibility.taint_assistant_turn(c, who, source="personal_mail")
    return {"mailbox": addr, "message_id": mid, "attachments": found}


@router.get("/api/v2/mail/messages/{msg_id}/attachments/{ref}")
def attachment(request: Request, msg_id: str, ref: str, deps: Injected, mailbox: str = ""):
    """One attachment's bytes (base64); `tico email attachment` writes them to a private file."""
    store = deps.store
    who = request.state.identity
    reader(who)
    mid = str(msg_id or "").strip()
    addr, was_personal, _, gmail = live_read(store, who, mailbox)
    item, data = attachment_bytes(gmail, addr, mid, ref)
    with store.transaction() as c:
        H.event(
            c,
            who.actor,
            "mail.read",
            mid,
            {"mailbox": addr, "kind": "attachment", "ref": ref, "bytes": len(data)},
        )
        if was_personal:
            from backend import visibility

            visibility.taint_assistant_turn(c, who, source="personal_mail")
    metadata = {
        "mailbox": addr,
        "message_id": mid,
        "ref": ref,
        "name": item["name"],
        "type": item["type"],
        "size": len(data),
    }

    def chunks():
        # Keep the existing JSON shape without materializing another full base64 copy on the server.
        yield json.dumps(metadata).encode()[:-1] + b',"data":"'
        chunk_bytes = 3 * 64 * 1024  # only the last chunk can need base64 padding
        view = memoryview(data)
        for offset in range(0, len(view), chunk_bytes):
            yield base64.b64encode(view[offset : offset + chunk_bytes])
        yield b'"}'

    return StreamingResponse(chunks(), media_type="application/json")


@router.post("/api/v2/mail/messages/{msg_id}/attachments/{ref}/file")
def attachment_to_file(request: Request, msg_id: str, ref: str, body: AttachmentFileBody, deps: Injected):
    """One attachment saved into Tico Files as the caller's file, as `tico file publish` publishes one (the same
    name, scope and task rules; a retry with the same Idempotency-Key finds it). Read from Gmail, audited."""
    store = deps.store
    who = request.state.identity
    reader(who)
    mid = str(msg_id or "").strip()
    addr, was_personal, _, gmail = live_read(store, who, body.mailbox)
    item, data = attachment_bytes(gmail, addr, mid, ref)
    # Guard S1 + Blocker 3/4: commit taint BEFORE publishing personal attachment bytes into Tico Files!
    _taint_if_personal(store, who, addr, personal=was_personal)
    fields = {k: v for k, v in {"title": body.title, "task": body.task, "scope": body.scope}.items() if v}
    made = request.app.state.files.publish(request, who, {**fields, "name": body.name or item["name"]}, data)
    with store.transaction() as c:
        H.event(
            c,
            who.actor,
            "mail.read",
            mid,
            {"mailbox": addr, "kind": "attachment", "ref": ref, "bytes": len(data), "file": made["file"]["id"]},
        )
    return {"mailbox": addr, "message_id": mid, "ref": ref, **made}


@router.post("/api/v2/mail/messages/{msg_id}/unsubscribe")
def unsubscribe(request: Request, msg_id: str, body: MailboxBody, deps: Injected):
    """One one-click unsubscribe from the message's own link, from the server (backend/modules/channels/mail/mail_unsubscribe.py). Mail
    the mailbox keeps, or a link Tico may not use, is refused with why and nothing is sent; a repeat sends nothing
    again."""
    store = deps.store
    from . import mail_unsubscribe

    who = request.state.identity
    reader(who)
    mid = str(msg_id or "").strip()
    with store.read_transaction() as c:
        addr, _ = require_mailbox(c, who, body.mailbox)
        _refused(c, who, addr, "organize")
    return {"mailbox": addr, "message_id": mid, **mail_unsubscribe.unsubscribe(store, addr, mid, who.actor)}


@router.get("/api/v2/mail/messages/{msg_id}/original")
def original(request: Request, msg_id: str, deps: Injected, mailbox: str = "", raw: bool = False):
    """The message as it was received: every header in order (Received, Authentication-Results, DKIM...) and its
    size; with `raw`, its whole MIME (base64), up to 6 MiB. Audited as a read."""
    store = deps.store
    from email.parser import BytesHeaderParser

    who = request.state.identity
    reader(who)
    mid = str(msg_id or "").strip()
    addr, was_personal, _, gmail = live_read(store, who, mailbox)
    data = gmail_live.raw_message(gmail, addr, mid)
    if raw and len(data) > 6 * 1024 * 1024:
        raise Problem("too_large", "This message is over 6 MB; open its original in Gmail", 413)
    parsed = BytesHeaderParser().parsebytes(data)
    out = {
        "mailbox": addr,
        "message_id": mid,
        "size": len(data),
        "headers": [{"name": k, "value": str(v)} for k, v in parsed.items()],
        **({"raw": base64.b64encode(data).decode()} if raw else {}),
    }
    with store.transaction() as c:
        H.event(c, who.actor, "mail.read", mid, {"mailbox": addr, "kind": "original", "raw": raw})
        if was_personal:
            from backend import visibility

            visibility.taint_assistant_turn(c, who, source="personal_mail")
    return out


def _label_change(store, c, who, addr):
    """A label change needs organize access, a live connection and an install that changes live email."""
    _refused(c, who, addr, "organize")
    if not google_tokens.covered(c, addr):
        raise Problem("mailbox", "Live organizing needs Whole Workspace or Connect Google", 422)
    _no_live_changes(store, "change")


@router.get("/api/v2/mail/labels")
def mail_labels(request: Request, deps: Injected, mailbox: str = ""):
    """Every Gmail label of the mailbox, system first, with Gmail's message and thread counts (total, unread)."""
    store = deps.store
    who = request.state.identity
    reader(who)
    addr, was_personal, _, gmail = live_read(store, who, mailbox)
    out = {"mailbox": addr, "labels": gmail_live.labels_counted(gmail, addr)}
    _taint_if_personal(store, who, addr, personal=was_personal)
    return out


@router.post("/api/v2/mail/labels")
def label_create(request: Request, body: LabelBody, deps: Injected):
    """A user label, made when missing (asked again, it is found: `created` false)."""
    store = deps.store
    who = request.state.identity
    reader(who)
    name = body.name.strip()
    with store.read() as c:
        addr, _ = require_mailbox(c, who, body.mailbox)
        _label_change(store, c, who, addr)
        made = gmail_live.label_create(c, addr, name)
    if made["created"]:
        with store.transaction() as c:
            H.event(c, who.actor, "mail.label_created", addr, {"mailbox": addr, "label": made["id"], "name": name})
    return {"mailbox": addr, **made}


@router.patch("/api/v2/mail/labels/{label:path}")
def label_rename(request: Request, label: str, body: LabelBody, deps: Injected):
    """Rename a user label (by its name or id); its messages keep it. Gmail's system labels are refused."""
    store = deps.store
    who = request.state.identity
    reader(who)
    name = body.name.strip()
    with store.read() as c:
        addr, _ = require_mailbox(c, who, body.mailbox)
        _label_change(store, c, who, addr)
        row = gmail_live.user_label(c, addr, label)
        renamed = gmail_live.label_rename(c, addr, row["id"], name)
    with store.transaction() as c:
        H.event(
            c,
            who.actor,
            "mail.label_renamed",
            addr,
            {"mailbox": addr, "label": row["id"], "from": row["name"], "to": name},
        )
    return {"mailbox": addr, **renamed, "previous_name": row["name"]}


@router.delete("/api/v2/mail/labels/{label:path}")
def label_delete(request: Request, label: str, deps: Injected, mailbox: str = ""):
    """Delete a user label (by its name or id): Gmail takes it off its messages and keeps every message. Gmail's
    system labels are refused."""
    store = deps.store
    who = request.state.identity
    reader(who)
    with store.read() as c:
        addr, _ = require_mailbox(c, who, mailbox)
        _label_change(store, c, who, addr)
        row = gmail_live.user_label(c, addr, label)
        deleted = gmail_live.label_delete(c, addr, row["id"])
    with store.transaction() as c:
        H.event(c, who.actor, "mail.label_deleted", addr, {"mailbox": addr, "label": row["id"], "name": row["name"]})
    return {"mailbox": addr, "id": row["id"], "name": row["name"], "deleted": deleted}
