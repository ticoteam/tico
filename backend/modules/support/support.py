"""Contact support: a person writes to the Tico team from the app, and the replies come back to it.

A person's request goes to Tico HQ (`POST <TICO_HQ_URL>/v1/support`, docs/telemetry.md) when they submit the form. A bot's
or Health Monitor's report goes when a person OKs it in Needs you, or at once while the owner's direct reports are on (off
by default on a self-hosted server, on where the Tico team runs it: backend/team_rules.py HOSTED_DEFAULTS). Nothing is
sent in demo mode. The counting choice (PRIVACY.md) blocks none of these: a person chose to send them or to let them go,
and what goes with a person's own request is shown on the form and switchable there.

HQ answers with a ticket id and a secret for that ticket alone. This server keeps both (the secret never reaches a
browser, and is sealed with the credential vault's key: `seal_plaintext_secrets`), and asks HQ for the status and messages of the caller's open tickets when the page asks (`refresh`), never on a
timer of its own. Every route shows a person their own tickets and no one else's. Ticket text, from either side, is data:
it is stored as plain text and the page escapes it.

A bot (or the Assistant, or a person's token) reports a Tico bug the same way, with one step more: it drafts the report
(`report`: the message, its hash, whether the IDs go; hubdb_text.lint_support), a person OKs it from its preview in
Needs you by their own click (backend/task_asks.py, subject `support:<id>`), and only then may whoever asked send it
(`file_approved`). The ticket is the person's who OK'd it: it is filed as them, counts against their day, and its
replies show on their Support page. No diagnostics bundle goes this way. Unless the team lets bots send without asking
(team rule `bot_reports_direct`): then a bot's draft is filed at once as the install's default person,
with no OK (`report`, through the same send).

`TICO_SUPPORT=off` removes the feature (an air-gapped install); PRIVACY.md and docs/support.md describe it.
"""

import base64
import binascii
import hashlib
import json
import logging
import os
import re
import secrets
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any, Literal, cast

import httpx

from clients import gateway
from fastapi import Request
from fastapi.responses import Response
from pydantic import Field

from backend import api_routing, diagnostics, outbound_lane, rule_links, task_asks, team_rules
from . import support_asks
from backend.census import hq_url
from backend.hubdb_text import CONTROL_CHARS, SUPPORT_MAX_MESSAGE
from backend.auth import Identity, not_in_person, validate_identity
from backend.models import Contract
from backend.plain_time import day_time
from backend.replication import rehearsal_on
from backend.credentials import SEALED
from backend.store import H, Problem, encode, refusal_problem
from backend.api_contract import api_v2
from backend.deps import Injected

log = logging.getLogger("tico.support")
REPORT_SAID = "A support request to Tico support"  # what the support link's check reads of a report (names only)
UNSET = object()  # `Support.file`'s checked: not made by its caller

MAX_MESSAGE = SUPPORT_MAX_MESSAGE  # Core checks it as well (backend/hubdb_text.py)
PER_DAY = 10  # new tickets one person may file in a day; HQ limits the address as well
# How often a ticket is asked about, at most. HQ counts every ask from this install (one address) together, so a ticket
# nobody has written on for an hour is asked about less often.
FRESH_S = 30  # a ticket written on (or filed) within ACTIVE_S, or the one in view
QUIET_FRESH_S = 300  # an open or answered one with nothing new for longer
CLOSED_FRESH_S = 6 * 3600  # a closed one, in case the team reopened it
ACTIVE_S = 3600
ASKED = 20  # tickets asked about in one refresh, at most
ASK_AT_ONCE = 4  # of them, at one time
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
LISTED = 50
HQ_WAIT = 8
IMAGES_WAIT = 30  # a message with images: up to ~27 MB to send and HQ to check, so a slow HQ is no lost answer
# The sources this server names when it files (HQ's `source` field; HQ owns the full list and stores `unknown` for any
# value it does not know): a person, a bot's report a person approved, Agent Ops, the Health Monitor.
SOURCES = ("person", "bot_report", "botops", "health_monitor")
# The person's own tickets, as SQL (`_source` says the same in Python). A bot's report, the Health Monitor's and Agent Ops'
# are not: they name their source in `sent`, and a ticket kept before that was by its request key (`approval:` for a
# bot's report, `health:` for the Health Monitor's). The person's chat lists only these; a bot's ticket is still pulled
# and stored, and the bots' own follow-ups (note) reach HQ. The person's own keys are `idem:` (their idempotency key)
# or `draft:` (their own approved draft), so no key of theirs can make a ticket a bot's.
OWN = (
    "COALESCE(json_extract(sent,'$.source'),'person')='person' "
    "AND COALESCE(request_key,'') NOT LIKE 'approval:%' AND COALESCE(request_key,'') NOT LIKE 'health:%'"
)
RESERVED_KEYS = ("approval:", "health:", "draft:", "idem:", "feedback:")  # request keys the server itself writes
RULE = "bot_reports_direct"  # the team rule: a bot's report is sent without an OK (`report`)
SUBJECT = "support:"  # an OK's subject for one report: SUBJECT + a new id
# Who may act for a person on their confirmation (`Identity.confirmed`): Agent Ops and the Assistant, with their yes to a
# read-back or their tap on a Confirm card (backend/app.py, backend/auth.py). Unconfirmed, they are refused here.
CONFIRMED_VIA = ("botops", "assistant")
TRANSPORT = None  # tests replace it with an httpx.MockTransport: nothing reaches the network
CONTROL = CONTROL_CHARS
EMAIL = re.compile(r"[^@\s<>\",;()\[\]\\]{1,64}@[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?\.[A-Za-z]{2,24}")
VERSION = re.compile(r"[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}(?:-[0-9A-Za-z][0-9A-Za-z.-]{0,31})?")
# Images a person attaches to a message (HQ's limits too; docs/support.md): the four types, each one's bytes starting as
# its type says, at most 5 MiB decoded and 4 to a message (HQ holds a ticket to 20). They go as standard base64 in JSON.
IMAGE_MAGIC = {
    "image/png": (b"\x89PNG\r\n\x1a\n",),
    "image/jpeg": (b"\xff\xd8\xff",),
    "image/gif": (b"GIF87a", b"GIF89a"),
    "image/webp": (b"RIFF",),  # and WEBP at byte 8 (_image_bytes_ok)
}
MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_IMAGES = 4
MAX_IMAGE_NAME = 200
IMAGE_ID = re.compile(r"im_[A-Za-z0-9_-]{8,64}")
IMAGES_REFUSED = "Images only: PNG, JPEG, WebP or GIF, up to 4 of 5 MB each."
IMAGES_BYTES = 28 * 1024 * 1024  # 4 x 5 MiB in base64 and the message
WRITE_ONCE = "support_write"  # the idempotency table's operation for a follow-up kept under its Idempotency-Key


def in_session(who):
    """A person at their own signed-in browser: not a personal API token, the server's local owner token (a bearer like
    one, assistant.signed_in_person), their Assistant or Agent Ops. Only they attach images (`write`)."""
    return who.is_person_self() and not (who.via_token or who.local_bearer)


def _images_limit(request, settings):
    who = getattr(request.state, "identity", None)
    return IMAGES_BYTES if who is not None and in_session(who) else 2_000_000


# A follow-up with images is over the guard's 2 MB: only from a person's own browser session; anyone else keeps 2 MB.
SEND_LIMIT = api_routing.BodyLimit(_images_limit, roles=("human", "owner"))


class SupportImage(Contract):
    """One image as the page sends it; `clean_images` holds it to the limits (a refusal names them)."""

    name: str = Field(default="image", max_length=1000)
    type: str = Field(max_length=100)
    data: str = Field(min_length=1, max_length=8_000_000)  # base64; 5 MiB is 6,990,508 characters


class SupportTicket(Contract):
    message: str = Field(min_length=1, max_length=MAX_MESSAGE)
    email: str = Field(default="", max_length=254)
    include_ids: bool = True  # the version and the install ID go with it, unless the person unticks it
    # The desktop app's own version (window.ticoNativeVersion) when the page runs in it; goes with the IDs.
    app_version: str = Field(default="", max_length=40)
    diagnostics: str = Field(
        default="", max_length=64
    )  # the digest of the bundle the person previewed (backend/diagnostics.py)
    # What the person is asking for: help, help with setting up (backend/modules/support/support_asks.py setup_snapshot), or feedback.
    kind: Literal["support", "setup", "feedback"] = "support"
    # Who is filing, for HQ's queue (`source`; HQ owns the list): the person's own app sends nothing, so `person`; only
    # Agent Ops' `tico support file` says `agent-ops`, kept only when Agent Ops makes the request. It sorts tickets at HQ and
    # grants nothing.
    source: Literal["person", "botops"] = "person"


class FeedbackAnswer(Contract):
    moment: Literal["first_result", "day_7", "day_30"]
    answer: str = Field(default="", max_length=MAX_MESSAGE - 200)  # empty: the person skipped the question


class SupportFromApproval(Contract):
    approval: str = Field(min_length=1, max_length=64)  # the OK of a report the caller asked for (its requirement id)


class SupportReport(Contract):
    """A report a bot, a person's token or the Assistant drafts: the message, its SHA-256, whether the IDs go."""

    payload: dict = Field(default_factory=dict)
    task_id: str = Field(default="", max_length=64)  # the task the report belongs to; none files one


class SupportRefresh(Contract):
    ticket: str = Field(default="", max_length=64)  # the ticket a person has in view: asked about first


class SupportMessage(Contract):
    # Empty only with images: the images a new ticket's words went ahead of (docs/support.md).
    message: str = Field(default="", max_length=MAX_MESSAGE)
    diagnostics: str = Field(default="", max_length=64)
    images: list[SupportImage] = Field(default_factory=list, max_length=20)


class BrowserFailure(Contract):
    kind: Literal["error", "unhandledrejection"]
    at: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{3})?Z$")
    file: str = Field(default="", max_length=80)
    line: int = Field(default=0, ge=0, le=10000000)
    column: int = Field(default=0, ge=0, le=10000000)
    count: int = Field(default=1, ge=1, le=1000000)


class AppShell(Contract):
    """The desktop app the page runs in: its version and the end of its log file (web/src/desktop logTail)."""

    version: str = Field(default="", max_length=40)
    lines: list[Annotated[str, Field(max_length=2000)]] = Field(default_factory=list, max_length=diagnostics.APP_LINES)
    mac: bool = False  # the Mac app, which is Beta until it is signed (backend/beta.py)


class CheckRow(Contract):
    """One Setup check row (backend/setup_check.py)."""

    name: str = Field(min_length=1, max_length=120)
    status: Literal["ok", "bad", "warn", "info"]
    detail: str = Field(default="", max_length=600)
    fix: str = Field(default="", max_length=1200)
    source: Literal["doctor", "health"] = "doctor"


class Report(Contract):
    """What a person reports with Report this (an error toast, a failed run, a red Health line, a stuck bot) or from
    Help's Setup check. `group` names the error the same way each time, so the same problem reads as one."""

    kind: Literal["toast", "run", "health", "stuck", "setup_check"]
    title: str = Field(default="", max_length=200)
    detail: str = Field(default="", max_length=2000)
    ref: str = Field(default="", max_length=120)  # the run, Health check or bot it is about
    group: str = Field(default="", max_length=120)
    checks: list[CheckRow] = Field(default_factory=list, max_length=40)


class DiagnosticsCapture(Contract):
    browser: list[BrowserFailure] = Field(default_factory=list, max_length=20)
    app: AppShell | None = None
    # The computers' performance over this many hours (backend/performance.py); 0 leaves it out.
    performance_hours: int = Field(default=24, ge=0, le=336)
    report: Report | None = None


class DiagnosticsEdit(Contract):
    id: str = Field(min_length=64, max_length=64)
    text: str = Field(max_length=diagnostics.MAX_BYTES)


def off_reason(settings):
    if settings.demo:
        return "demo"
    if settings.rehearsal or rehearsal_on():
        return "rehearsal"
    if os.environ.get("TICO_SUPPORT", "").strip().lower() in ("off", "0", "false", "no", "disabled"):
        return "TICO_SUPPORT"
    return ""


def require_on(settings):
    if off_reason(settings):
        raise Problem("support_off", "Contact support is not available here.", 409)


SOURCE_COPY = "source_copy"


def from_source():
    """This copy runs from source (version "dev": a checkout, a test, the factory simulation) and names no HQ of its own.
    It sends no report that no person sent (the Health Monitor's, a bot's under the team rule): its findings are about
    unreleased code, and every run of a seeded copy is the same install filing the same ticket again. A person's own
    request still goes. Setting TICO_HQ_URL (even to the default) sends them as a release does."""
    from backend import releases

    return releases.version() == "dev" and not os.environ.get("TICO_HQ_URL", "").strip()


def require_person(who):
    """A person at their own browser: not a personal token, not a bot or a computer, and not the Assistant or Agent Ops acting
    for them unless they act on the person's confirmation (`confirmed`: a yes to their read-back, or a tap on a Confirm
    card). The Assistant's chat turn is a token too (`via_token`, auth.py chat_person), so it counts only when confirmed.
    Confirmed, they file as that person; Agent Ops with its own rights is a bot and is refused."""
    if (
        who.role not in ("owner", "human")
        or (who.via_token and who.via != "assistant")
        or not_in_person(who, tap=who.via in CONFIRMED_VIA)
    ):
        raise Problem("forbidden", "Only a signed-in person can contact support.", 403)


def clean_message(value):
    value = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    if CONTROL.search(value) or not value.strip():
        raise Problem("validation", "Write a message.", 422)
    if len(value) > MAX_MESSAGE:
        raise Problem("validation", f"Keep it under {MAX_MESSAGE} characters.", 422)
    return value.strip()


def _image_name(value):
    """A file's name without its folders or control characters, at most MAX_IMAGE_NAME characters; `image` when none."""
    name = CONTROL.sub("", str(value or "").replace("\\", "/").rsplit("/", 1)[-1]).strip()
    return name[:MAX_IMAGE_NAME].strip() or "image"


def _image_bytes_ok(kind, raw):
    if not 0 < len(raw) <= MAX_IMAGE_BYTES or kind not in IMAGE_MAGIC:
        return False
    if not raw.startswith(IMAGE_MAGIC[kind]):
        return False
    return kind != "image/webp" or raw[8:12] == b"WEBP"


def clean_images(images):
    """The images a person attached, as HQ takes them ([{name, type, data}]), or a Problem before anything goes: at
    most MAX_IMAGES, each one of the four types, its bytes starting as that type does, at most 5 MiB decoded."""
    if len(images) > MAX_IMAGES:
        raise Problem("validation", IMAGES_REFUSED, 422)
    out = []
    for image in images:
        try:
            raw = base64.b64decode(image.data, validate=True)
        except (binascii.Error, ValueError):
            raise Problem("validation", IMAGES_REFUSED, 422) from None
        if not _image_bytes_ok(image.type, raw):
            raise Problem("validation", IMAGES_REFUSED, 422)
        out.append({"name": _image_name(image.name), "type": image.type, "data": image.data})
    return out


def _images_rejected():
    return Problem("images_rejected", "Tico support could not take those images.", 422)


def clean_email(value):
    value = str(value or "").strip()
    if not value:
        return ""
    if len(value) > 254 or not EMAIL.fullmatch(value):
        raise Problem("validation", "That email address looks wrong.", 422)
    return value


def _ask_hq(method, path, *, body=None, secret="", wait=HQ_WAIT, idem="", staff="", base=None, install_key=""):
    """One request to HQ, or a Problem the person can act on. Nothing from HQ's answer is logged. `wait` is longer for
    a long poll (backend/modules/support/support_access.py). `idem` is sent as Idempotency-Key: the same report sent again (a retry
    after a crash or a lost answer) is the same ticket at an HQ that keeps keys."""
    base = base if base is not None else hq_url()
    if install_key and not base.startswith("https://"):
        install_key = ""
    headers = {"Accept": "application/json", "User-Agent": "tico-support"}
    if secret:
        headers["X-Ticket-Secret"] = secret
    if bearer := staff or install_key:
        headers["Authorization"] = "Bearer " + bearer
    if idem:
        headers["Idempotency-Key"] = idem
    try:
        with httpx.Client(timeout=wait, transport=TRANSPORT, follow_redirects=False, trust_env=not install_key) as http:
            return http.request(method, base + path, json=body, headers=headers)
    except httpx.HTTPError as exc:
        diagnostics.RING.handle(
            logging.LogRecord(
                "tico.support", logging.WARNING, "", 0, "HQ did not answer (%s)", (type(exc).__name__,), None
            )
        )
        raise Problem(
            "support_unreachable", "Could not reach Tico support. Try again in a moment.", 502, retryable=True
        ) from None


def _install_key(store, vault, settings, base):
    from backend import gateway_connection

    if not base.startswith("https://"):
        return ""
    try:
        with store.read() as c:
            key, target, _ = gateway_connection.target(c, vault, settings)
    except (Problem, ValueError, AttributeError):
        # A missing or unreadable credential leaves the support request usable without proof.
        return ""
    if re.fullmatch(r"[!-~]+", key):
        try:
            hq, configured = (httpx.URL(gateway.safe_base(url)) for url in (base, target))
        except (ValueError, httpx.InvalidURL):
            return ""
        if (hq.scheme, hq.netloc) == (configured.scheme, configured.netloc):
            return key
    return ""


def _refused_field(response):
    try:
        return response.json().get("field")
    except (ValueError, AttributeError):
        return None


def _answer(response, success):
    """HQ's JSON when the status is one of `success`, else the Problem for it."""
    if response.status_code in success:
        try:
            value = response.json()
            if isinstance(value, dict):
                return value
        except ValueError:
            pass
    if response.status_code == 429:
        # HQ's `busy` (a moment) and `images_busy` (an hour of images used up) alike: a retry may go through later.
        raise Problem("support_busy", "Too many requests just now. Try again later.", 429, retryable=True)
    if response.status_code == 404:
        raise Problem("not_found", "Ticket not found", 404)
    if response.status_code == 409:
        try:
            full = response.json().get("error") == "too_many_images"
        except (ValueError, AttributeError):
            full = False
        if full:
            raise Problem("too_many_images", "This conversation has all the images it can take.", 409)
        raise Problem("support_closed", "This request is closed.", 409)
    if response.status_code == 422:
        raise Problem("validation", "Tico support did not accept that. Check the message and email.", 422)
    raise Problem("support_unreachable", "Could not reach Tico support. Try again in a moment.", 502, retryable=True)


def _by(item):
    """Who wrote a staff reply, as HQ marks it (`by.kind`): "ai" or "human". A reply HQ didn't mark (written before HQ
    kept it, or anything else) has none, and is never shown as a person's. The staff member's email stays at HQ."""
    by = item.get("by")
    kind = by.get("kind") if isinstance(by, dict) else None
    return kind if kind in ("ai", "human") else None


def _images(value):
    """HQ's list of a message's images ([{id, name, type, size}]) cut down to the ones that read right: an id HQ makes
    (`im_` and url-safe characters), one of the four types, a size within the limit. Anything else is left out."""
    out = []
    for item in value if isinstance(value, list) else []:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not IMAGE_ID.fullmatch(item["id"]):
            continue
        size = item.get("size")
        if item.get("type") not in IMAGE_MAGIC or type(size) is not int or not 0 < size <= MAX_IMAGE_BYTES:
            continue
        out.append({"id": item["id"], "name": _image_name(item.get("name")), "type": item["type"], "size": size})
    return out[:MAX_IMAGES]


def _messages(value):
    """HQ's message list cut down to the fields the page shows, whatever HQ sent. HQ calls a message's time `created`;
    the hub keeps it as `created_at`. A staff reply carries `by` when HQ says who wrote it (`_by`); a message with
    images carries their `images` (`_images`)."""
    out = []
    for item in (value if isinstance(value, list) else [])[:200]:
        if isinstance(item, dict) and isinstance(item.get("id"), int):
            staff = item.get("from") != "person"
            message = {
                "id": item["id"],
                "created_at": str(item.get("created") or item.get("created_at") or "")[:30],
                "from": "staff" if staff else "person",
                "body": str(item.get("body") or "")[:8000],
                "has_diagnostics": item.get("has_diagnostics") is True,
            }
            if staff and (by := _by(item)):
                message["by"] = by
            if images := _images(item.get("images")):
                message["images"] = images
            out.append(message)
    return out


def _stored_messages(row):
    """A ticket's stored messages; one stored before the time column renames has HQ's `created` instead of `created_at`."""
    return [
        {**m, "created_at": m.get("created_at") or m.get("created") or ""} if "created" in m else m
        for m in json.loads(row["messages"] or "[]")
    ]


def _last_activity(row):
    """When the ticket was last written on, by either side, or filed: an aware datetime (the epoch when none reads)."""
    times = [H.parse_ts(m.get("created_at")) for m in _stored_messages(row)] + [H.parse_ts(row["created_at"])]
    return max((t for t in times if t and t.tzinfo), default=EPOCH)


def _source(row, sent):
    """Who filed a ticket, as HQ's `source` names it. A ticket the person wrote keeps `sent` as it always was; any other
    filer is kept in `sent`. A ticket filed before that was kept is told apart by its request key (OWN): a bot's report
    is `approval:`, the Health Monitor's direct report is `health:`."""
    if sent.get("source") in SOURCES:
        return sent["source"]
    key = row["request_key"] or ""
    if key.startswith("health:"):
        return "health_monitor"
    return "bot_report" if key.startswith("approval:") else "person"


def view(row):
    """A ticket as the page sees it. The HQ secret and id are not in it. `images`: the opening message's, as HQ last
    said (kept in `sent`, `_pull`)."""
    messages, sent = _stored_messages(row), json.loads(row["sent"] or "{}")
    opening = {"images": sent["images"]} if isinstance(sent.get("images"), list) and sent["images"] else {}
    return {
        "id": row["id"],
        "created_at": row["created_at"],
        "status": row["status"],
        "message": row["message"],
        "email": row["email"],
        "sent": sent,
        "source": _source(row, sent),
        "messages": messages,
        "unread": sum(1 for m in messages if m["from"] == "staff" and m["id"] > row["seen_id"]),
        **opening,
    }


def _context(ticket_id):
    return "support_tickets:" + ticket_id


def seal_plaintext_secrets(store, vault):
    """Seal, with the credential vault, every ticket secret an older release kept in plaintext. Idempotent: a sealed one
    is left alone. Returns how many were sealed. Run on start; a vault that cannot be opened now (KMS unreachable)
    leaves them for the next start or the next use (`Support.secret`)."""
    with store.transaction() as c:
        # The table is made by Store.initialize, which can run after this (a fresh database): no table, nothing stored yet.
        if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='support_tickets'").fetchone():
            return 0
        rows = c.execute(
            "SELECT id,hq_secret FROM support_tickets WHERE substr(hq_secret,1,?)<>?", (len(SEALED), SEALED)
        ).fetchall()
        for row in rows:
            c.execute(
                "UPDATE support_tickets SET hq_secret=? WHERE id=? AND hq_secret=?",
                (vault.cipher.seal(c, _context(row["id"]), row["hq_secret"]), row["id"], row["hq_secret"]),
            )
    if rows:
        log.info("Sealed %d support ticket secret(s) kept in plaintext by an earlier release", len(rows))
    return len(rows)


def ok_given(c, grant, ctx=None):
    """In the transaction of the person's click on a report's OK (task_asks.ON_OK "support"): the click claims the OK
    for whoever asked (task_asks.use, authority checked once more) and so queues the report. A claimed report with no
    ticket yet is the queue (CLAIMED_SQL): Maintenance delivers it (maintenance_health._send_approved), and nothing in
    the background ever claims an OK itself."""
    task_asks.use(c, grant["requirement_id"], grant["subject"], grant["content"], grant["asked_by_id"])


# Reports a person's click claimed that have no ticket yet and were not given up on (task_asks.not_done): what
# Maintenance still has to deliver, and the number Health shows. A ticket the same report got under the team rule
# (its key is `approval:` and the report's own key, the subject's id after "support:") is that report's one send.
CLAIMED_SQL = (
    "SELECT g.requirement_id, g.asked_by_id FROM ok_grants g WHERE g.subject LIKE 'support:%' "
    "AND g.used_at IS NOT NULL AND NOT EXISTS (SELECT 1 FROM support_tickets t WHERE t.request_key IN "
    "('approval:' || g.requirement_id, 'draft:' || g.requirement_id, 'approval:' || substr(g.subject, 9))) "
    "AND NOT EXISTS (SELECT 1 FROM events e "
    "WHERE e.action='ok.not_done' AND e.target=g.requirement_id) ORDER BY g.used_at"
)


def claimed(c):
    """[{requirement_id, asked_by_id}] of the reports claimed and not delivered yet (CLAIMED_SQL)."""
    return [dict(r) for r in c.execute(CLAIMED_SQL).fetchall()]


def refused_lately(c, days=7):
    """How many reports a person's click claimed were given up on in the last `days` (task_asks.not_done: the stored
    report no longer matched its hash, or whoever OK'd it could no longer): the number Health shows."""
    return c.execute(
        "SELECT count(DISTINCT g.requirement_id) FROM ok_grants g JOIN events e ON e.target=g.requirement_id "
        "AND e.action='ok.not_done' WHERE g.subject LIKE 'support:%' AND e.created_at>?",
        (H.shift(H.now(), days=-days),),
    ).fetchone()[0]


def _key_of(by, payload):
    """One report by one asker: the same message drafted again is the same report."""
    return hashlib.sha256((str(by) + "\n" + str(payload.get("content_sha256") or "")).encode()).hexdigest()[:32]


def ask_report(c, by, payload, *, task_id=None, person=None):
    """Ask a person for an OK of a report to Tico support, exactly as drafted (`payload`: message, content_sha256,
    include_ids). Asked of `person`; else the person whose token or Assistant drafted it, the task's owner when that is
    a person, or the install's default person. Returns {task_id, requirement_id}. The Health Monitor asks with this
    too, as the engine."""
    if not person:
        owner = (H.task(c, task_id) or {}).get("owner_id") if task_id else None
        person = by if H.is_human(by) else owner if H.is_human(owner) else None
        person = person or (H.human_actor(H.default_human(c)) if H.default_human(c) else None)
    if not person:
        raise Problem("identity", "This install has no person to OK a report yet.", 409)
    return task_asks.ask_ok(
        c,
        by,
        person,
        "Send this report to Tico support?",
        shows=["support:report"],
        subject=SUBJECT + _key_of(by, payload),
        content=dict(payload),
        task_id=task_id,
        title="Send a report to Tico support",
    )


class Support:
    def __init__(self, store, settings, census, vault=None):
        self.store, self.settings, self.census, self.vault = store, settings, census, vault
        self.previews = diagnostics.Previews()
        self.sending = threading.Lock()  # one OK is used once, even when two calls race
        self.keyed, self.keyed_guard = {}, threading.Lock()  # one send at a time per Idempotency-Key (_one_at_a_time)
        self.app = None  # set by `install`

    # ------------------------------------------------------------------ for Core
    # What Core asks of Support through this service (app.state.support, store.report_support), so it imports nothing
    # of the module (backend/cloud_agents.py, backend/maintenance_health.py). Each reads this module's function when
    # called.
    SOURCE_COPY = SOURCE_COPY

    @staticmethod
    def require_on(settings):
        require_on(settings)

    @staticmethod
    def require_person(who):
        require_person(who)

    @staticmethod
    def from_source():
        return from_source()

    @staticmethod
    def ask_report(c, by, payload, **options):
        return ask_report(c, by, payload, **options)

    @staticmethod
    def claimed(c):
        return claimed(c)

    @staticmethod
    def ticket(**fields):
        """A ticket to `file`, as the form sends it."""
        return SupportTicket(**fields)

    def secret(self, row):
        """The ticket's HQ secret, opened with the vault. One still in plaintext (sealing failed at start) is sealed
        now, best effort, and used as it is."""
        stored = row["hq_secret"]
        if not stored.startswith(SEALED):
            try:
                seal_plaintext_secrets(self.store, self.vault)
            except Exception as exc:
                log.warning("Support ticket secrets are still in plaintext: %s", type(exc).__name__)
            return stored
        with self.store.read() as c:
            return self.vault.cipher.unseal(c, _context(row["id"]), stored)

    # ------------------------------------------------------------------ the form
    def compose(self, who):
        """What the form will send by default and where it goes; creates the install ID if it has none yet."""
        from backend import releases

        version = releases.version()
        return {
            "enabled": True,
            "email": who.email or "",
            "version": version if VERSION.fullmatch(version) else "",
            "install_id": self.census.install_id(),
            "to": hq_url().split("://", 1)[-1].split("/", 1)[0],
            "max": MAX_MESSAGE,
            "diagnostics": True,
        }

    def preview(self, who, app, browser=None, performance_hours=24, shell=None, report=None):
        """Build the diagnostics bundle and keep it for this person, so the request that files the ticket sends these
        very bytes. Returns its digest and the text the page shows."""
        bundle = diagnostics.build(
            self.store,
            self.settings,
            app.state.auth,
            who,
            self.census,
            github=getattr(app.state, "github_app", None),
            performance_hours=performance_hours,
            shell=shell.model_dump() if shell else None,
            report=report.model_dump() if report else None,
        )
        if browser:
            # A browser event names its script by the last part of its URL: one of the web app's own files.
            files = build_files(self.settings.web_dir)
            bundle["browser"] = [
                {**event.model_dump(), "file": event.file if event.file in files else ""} for event in browser
            ]
            bundle = diagnostics.fit(bundle)
        text = diagnostics.canonical(bundle)
        return {"id": self.previews.keep(who.actor, bundle), "bytes": len(text.encode()), "text": text}

    def edit_preview(self, who, body):
        original = self.previews.take(who.actor, body.id)
        if original is None:
            raise Problem("diagnostics_stale", "This preview expired. Refresh diagnostics and review again.", 409)
        try:
            value = json.loads(body.text, parse_constant=lambda _: (_ for _ in ()).throw(ValueError("Invalid number")))
            diagnostics.validate_edit(value, original)
            if value.get("format") != diagnostics.FORMAT:
                raise ValueError("Keep the diagnostics format field unchanged.")
            with self.store.read() as c:
                from backend.views import roster

                people = roster(c).get("people") or []
                redactor = diagnostics.Redactor(
                    diagnostics._domains(self.settings, {"people": people}),
                    [(b["slug"], [b.get("display_name"), b["id"]]) for b in H.bots(c)],
                    [(p.get("id", ""), [p.get("name"), p.get("email")]) for p in people],
                )
            value = redactor.clean(diagnostics.allowed(value))
            value.setdefault("capture", {})["edited"] = True
            text = diagnostics.canonical(value)
            if len(text.encode()) > diagnostics.MAX_BYTES:
                raise ValueError("Keep diagnostics under 256 KB.")
        except (ValueError, TypeError, RecursionError) as exc:
            detail = str(exc) if not isinstance(exc, json.JSONDecodeError) else "Enter valid JSON before saving."
            raise Problem("validation", detail, 422) from None
        return {"id": self.previews.keep(who.actor, value), "bytes": len(text.encode()), "text": text}

    def attachment(self, who, key):
        bundle = self.previews.take(who.actor, key)
        if bundle is None:
            raise Problem("diagnostics_stale", "This preview expired. Refresh diagnostics and review again.", 409)
        return bundle

    def file(self, who, body, key="", **options):
        """`_file`, one at a time for one key: a retry sent while the first is still on its way waits for it and answers
        with its ticket, never a second one."""
        if not key:
            return self._file(who, body, key, **options)
        with self._one_at_a_time("file", who.actor, key):
            return self._file(who, body, key, **options)

    @contextmanager
    def _one_at_a_time(self, *name):
        with self.keyed_guard:
            lock, users = self.keyed.get(name, (threading.Lock(), 0))
            self.keyed[name] = (lock, users + 1)
        try:
            with lock:
                yield
        finally:
            with self.keyed_guard:
                lock, users = self.keyed[name]
                if users == 1:
                    del self.keyed[name]
                else:
                    self.keyed[name] = (lock, users - 1)

    def _file(self, who, body, key="", on_filed=None, source="", idem="", asker=None, before_send=None, checked=UNSET):
        """Send the ticket to HQ, then keep HQ's id and secret. Nothing is kept when HQ refuses or cannot be reached.
        `on_filed(c, ticket_id)` runs in the transaction that keeps it (an approval spent with it). `source` is who
        filed it, as HQ's queue sorts tickets (one of SOURCES; the body's own when not given). `idem` is an OK already
        used for this report (file_approved): HQ hears it as Idempotency-Key, and the day's cap, counted when it was
        asked, refuses nothing after the claim. `asker`: the agent that asked for this send, (principal, sender, via):
        checked on the support link (backend/rule_links.py) before this delivery, its one event kept with the ticket.
        `before_send()` runs after that check and right before the first request to HQ (an OK's authority, rechecked).
        `checked`: that check, made already by a caller that holds the lock `sending` (no judge call is made under it);
        None from such a caller means it found no delivery, so one made after all is recorded unchecked."""
        message, email = clean_message(body.message), clean_email(body.email)
        with self.store.read() as c:
            if key:
                again = c.execute(
                    "SELECT * FROM support_tickets WHERE actor=? AND request_key=?", (who.actor, key)
                ).fetchone()
                # A key the person sent before it was kept as `idem:<key>`: a retry across the upgrade finds the ticket
                # its first send made, not a second one. A bare key that starts like a server key is never matched.
                if not again and key.startswith("idem:") and key[5:] and not key[5:].startswith(RESERVED_KEYS):
                    again = c.execute(
                        "SELECT * FROM support_tickets WHERE actor=? AND request_key=?", (who.actor, key[5:])
                    ).fetchone()
                if again:
                    return view(again)
            since = H.shift(H.now(), hours=-24)
            recent = c.execute(
                "SELECT count(*) FROM support_tickets WHERE actor=? AND created_at>?", (who.actor, since)
            ).fetchone()[0]
        if recent >= PER_DAY and not idem:
            raise Problem("support_busy", "That is enough requests for today. Try again tomorrow.", 429)
        # The secret HQ answers with is sealed with the vault's key: make sure it opens (or, on a fresh install, make
        # it, as the first saved credential would) before anything goes to HQ, so no ticket is made that this server
        # could not keep.
        with self.store.transaction() as c:
            self.vault.cipher.key(c)
        # Only Agent Ops says agent-ops: the same claim from a person's own app or the Assistant is the person's ticket.
        source = source or ("person" if body.source == "botops" and who.via != "botops" else body.source)
        if source not in SOURCES:
            raise ValueError(f"not a support source: {source}")
        sent, payload = {}, {"message": message, "source": source}
        if email:
            payload["email"] = email
        if body.include_ids:
            details = self.compose(who)
            sent = {k: details[k] for k in ("version", "install_id") if details[k]}
            if VERSION.fullmatch(body.app_version):
                sent["app_version"] = body.app_version
            payload.update(sent)
        if body.diagnostics:
            payload["diagnostics"] = self.attachment(who, body.diagnostics)
        if body.kind != "support":
            payload["kind"] = sent["kind"] = body.kind
        said = f"A {body.kind or 'support'} request to Tico support"
        if checked is UNSET:
            found = self._link_check(asker, said)
        elif checked is None and asker:
            found = rule_links.unchecked(asker[0], asker[1], "support", "support_report", "changed_during_check")
        else:
            found = cast(Any, checked)  # the check its caller made (or None: no agent)
        if before_send:
            before_send()
        base = hq_url()
        proof = _install_key(self.store, self.vault, self.settings, base) if payload.get("install_id") else ""
        answer = _ask_hq("POST", "/v1/support", body=payload, idem=idem, base=base, install_key=proof)
        if answer.status_code == 422 and _refused_field(answer) == "fields":
            # An HQ from before source refuses it as an unknown field: the ticket goes again without it, keeping the
            # rest (Agent Ops' and the Health Monitor's messages start with their name, which is how such an HQ reads it).
            payload.pop("source")
            answer = _ask_hq("POST", "/v1/support", body=payload, idem=idem, base=base, install_key=proof)
        if answer.status_code == 422 and {"app_version", "kind"} & set(payload) and _refused_field(answer) == "fields":
            # An HQ from before app_version or kind refuses unknown fields; the ticket still goes without them, and
            # names its kind in the message instead.
            for name in ("app_version", "kind"):
                payload.pop(name, None)
                sent.pop(name, None)
            named = f"[{body.kind.capitalize()}] {message}"
            if body.kind != "support" and len(named) <= MAX_MESSAGE:
                payload["message"] = named
            answer = _ask_hq("POST", "/v1/support", body=payload, idem=idem, base=base, install_key=proof)
        if answer.status_code == 422 and "diagnostics" in payload:
            raise Problem(
                "diagnostics_rejected",
                "Support could not accept this attachment. Review it or remove diagnostics to send just the message.",
                422,
            )
        made = _answer(answer, (201, 200))
        if "diagnostics" in payload:
            sent["diagnostics"] = len(diagnostics.canonical(payload["diagnostics"]).encode())
        hq_id, hq_secret = str(made.get("ticket_id") or ""), str(made.get("secret") or "")
        if not hq_id or not hq_secret:
            raise Problem(
                "support_unreachable", "Could not reach Tico support. Try again in a moment.", 502, retryable=True
            )
        ticket_id = "sup_" + secrets.token_hex(6)
        # Kept with the ticket who filed it, unless it is the person's own (OWN reads it back for the chat).
        kept = sent if source == "person" else {**sent, "source": source}
        with self.store.transaction() as c:
            c.execute(
                "INSERT INTO support_tickets(id,actor,created_at,status,message,email,sent,hq_id,hq_secret,"
                "request_key) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    ticket_id,
                    who.actor,
                    H.now(),
                    "open",
                    message,
                    email,
                    encode(kept),
                    hq_id,
                    self.vault.cipher.seal(c, _context(ticket_id), hq_secret),
                    key or None,
                ),
            )
            H.event(
                c,
                who.actor,
                "support.filed",
                ticket_id,
                {
                    "email": bool(email),
                    "ids": bool({k: v for k, v in sent.items() if k != "diagnostics"}),
                    "diagnostics": "diagnostics" in sent,
                },
            )
            if on_filed:
                on_filed(c, ticket_id)
            rule_links.record(c, found)  # one ticket, one event: with the row it makes
            return view(c.execute("SELECT * FROM support_tickets WHERE id=?", (ticket_id,)).fetchone())

    def _link_check(self, asker, said):
        """The support link's check of an agent's write (backend/rule_links.py), outside any write and never under the
        lock `sending`, on its names only (`said`); None when no agent asked for it. A retry before the ticket is kept
        may be judged again (log-only: its event is still one, with the ticket)."""
        if not asker:
            return None
        judge = getattr(getattr(self.app, "state", None), "judge", None)
        principal, sender, via = asker
        return rule_links.check_as(self.store, judge, principal, sender, via, "support", "support_report", said)

    def report(self, who, payload, task_id="", check=None):
        """Draft a report to Tico support (POST /api/v2/support/reports). A bot's draft is filed at once as the
        install's default person while the team rule lets bots send without asking (`RULE`), this copy names an HQ of
        its own (`from_source`) and the privacy check `check(c)` passes. Otherwise a person OKs it first: the person
        whose token or Assistant drafted it, the task's owner when that is a person, or the install's default person.
        A report that already went under the rule answers with its ticket. Returns {ticket, sent, filed_as, status:
        sent, task_id} when it went, else {id, approval, task_id, requirement_id, status: pending}."""
        from backend import lifecycle

        problems = H.lint_support(payload) if isinstance(payload, dict) else ["a report is an object"]
        if not problems and not payload.get("content_sha256"):
            problems = ["a report needs content_sha256: the SHA-256 of the exact message, as hex"]
        if problems or not H.support_text_matches(payload):
            raise Problem("validation", "; ".join(problems) or "The message does not match its hash", 422)
        key = "approval:" + _key_of(who.actor, payload)
        asker = rule_links.agent_of(self.store, who)
        checked = self._report_checked(who, payload, key, asker) if asker else None
        with self.sending:
            claimed_rid = None
            with self.store.transaction() as c:
                validate_identity(c, who)
                lifecycle.refuse_send(c, who, None, what="anything")
                done = c.execute(
                    "SELECT * FROM support_tickets WHERE request_key=? OR request_key IN (SELECT p.prefix || "
                    "g.requirement_id FROM ok_grants g, (SELECT 'approval:' AS prefix UNION ALL SELECT 'draft:') p "
                    "WHERE g.subject=? AND g.asked_by_id=? AND g.used_at IS NOT NULL) ORDER BY created_at LIMIT 1",
                    (key, SUBJECT + _key_of(who.actor, payload), who.actor),
                ).fetchone()
                if done:
                    # This very report already went, under the team rule or on a person's OK: a retry gets its ticket,
                    # whatever the rule says now, and no person is asked to OK a report HQ already has.
                    return {
                        "ticket": view(done),
                        "sent": True,
                        "filed_as": done["actor"],
                        "status": "sent",
                        "task_id": task_id or None,
                    }
                person = H.default_human(c)
                direct = who.role == "bot" and team_rules.load(c)[RULE] and not from_source()
                if direct:
                    try:
                        if check is not None:
                            check(c)
                    except Problem:
                        direct = False  # this send is not allowed for its source: a person OKs it
                if direct and not person:
                    raise Problem("identity", "This install has no person to file a report for yet.", 409)
                # A person already OK'd this very report and their click claimed it, and Maintenance has not delivered
                # it yet: that OK is the one send, whichever path gets here first.
                claimed_rid = next(
                    (
                        r["requirement_id"]
                        for r in claimed(c)
                        if r["asked_by_id"] == who.actor
                        and (task_asks.grant(c, r["requirement_id"]) or {}).get("subject")
                        == SUBJECT + _key_of(who.actor, payload)
                    ),
                    None,
                )
                if not direct and not claimed_rid:
                    asked = ask_report(c, who.actor, payload, task_id=task_id or None)
                    return {
                        **asked,
                        "id": asked["requirement_id"],
                        "approval": asked["requirement_id"],
                        "status": "pending",
                    }
                # An OK this bot asked for the same report, still waiting, is not needed now it goes under the rule.
                for (rid,) in (
                    ()
                    if claimed_rid
                    else c.execute(
                        "SELECT requirement_id FROM ok_grants WHERE subject=? AND asked_by_id=? AND used_at IS NULL",
                        (SUBJECT + _key_of(who.actor, payload), who.actor),
                    ).fetchall()
                ):
                    if task_asks.standing(c, rid) == task_asks.WAITING:
                        task_asks.withdraw(c, rid, "Sent to Tico support under the team rule")
            if claimed_rid:
                sent = self._file_approved(who, claimed_rid, checked=checked)
                return {
                    "ticket": sent["ticket"],
                    "sent": True,
                    "filed_as": sent["filed_as"],
                    "status": "sent",
                    "task_id": task_id or None,
                }
            ticket = self._send(
                Identity(H.human_actor(person), "human"),
                payload,
                "bot_report",
                key,
                asker=asker,
                checked=checked,
            )
            return {
                "ticket": ticket,
                "sent": True,
                "filed_as": H.human_actor(person),
                "status": "sent",
                "task_id": task_id or None,
            }

    def file_approved(self, who, rid):
        """Send the report a person OK'd, for whoever asked for the OK. The ticket is filed as the person who OK'd it
        (theirs to read and answer, counted against their day). Claim, then send: the OK is used and committed first,
        then the report goes with Idempotency-Key `tico-support:<rid>`. HQ refusing or out of reach leaves the OK used
        with no ticket; calling again (Maintenance does, for the Health Monitor) sends the same report under the same
        key. A call once the ticket is kept answers with it."""
        with self.store.read() as c:
            found = task_asks.grant(c, rid)
            kept = c.execute(
                "SELECT 1 FROM support_tickets WHERE request_key IN (?,?)", ("approval:" + rid, "draft:" + rid)
            )
            kept = kept.fetchone()
        # The support link's check, before the lock: never a judge call while `sending` is held.
        checked = self._link_check(self._approval_asker(found, who), REPORT_SAID) if found and not kept else None
        with self.sending:
            return self._file_approved(who, rid, checked=checked)

    def _approval_asker(self, grant, who):
        """The agent an OK'd report is checked as: the bot that asked for the OK, else the agent sending it now (a
        person's Assistant or Agent Ops, whose OK keeps the person's id), else None."""
        by = str(grant["asked_by_id"])
        return (by, by, "") if H.is_bot(by) else rule_links.agent_of(self.store, who)

    def _report_checked(self, who, payload, key, asker):
        """`report`'s support check before the lock, only when the report will be delivered now (under the team rule,
        or a person's OK it already claimed) and is not already kept; None otherwise (a draft spends no call)."""
        with self.store.read() as c:
            if c.execute("SELECT 1 FROM support_tickets WHERE request_key=?", (key,)).fetchone():
                return None
            direct = who.role == "bot" and team_rules.load(c)[RULE] and not from_source()
            subject = SUBJECT + _key_of(who.actor, payload)
            ready = any(
                r["asked_by_id"] == who.actor
                and (task_asks.grant(c, r["requirement_id"]) or {}).get("subject") == subject
                for r in claimed(c)
            )
        return self._link_check(asker, REPORT_SAID) if direct or ready else None

    def _file_approved(self, who, rid, checked=None):
        """The send itself, under the lock `sending` that report and file_approved both hold."""
        with self.store.read() as c:
            found = task_asks.grant(c, rid)
            standing = task_asks.standing(c, rid) if found else None
            quarantined = H.is_bot(who.actor) and (H.bot(c, H.actor_id(who.actor)) or {}).get("state") == "quarantined"
            health = found and (
                c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='health_reports'").fetchone()
                and c.execute("SELECT 1 FROM health_reports WHERE approval_id=?", (rid,)).fetchone()
            )
        if not found or not str(found["subject"]).startswith(SUBJECT):
            raise Problem("not_found", "No such report to send", 404)
        if found["asked_by_id"] != who.actor:
            raise Problem("forbidden", "Only whoever asked for this OK may send it.", 403)
        if quarantined:
            raise Problem("forbidden", "A quarantined bot sends nothing until a person clears it.", 403)
        payload = found["content"] or {}
        if H.lint_support(payload) or not H.support_text_matches(payload):
            words = (
                "The OK'd report has no content_sha256; nothing was sent."
                if not payload.get("content_sha256")
                else "The OK'd message no longer matches its hash; nothing was sent."
            )
            if standing == task_asks.USED:
                # Claimed and never deliverable: refused once, for good. It leaves the queue (not_done), the task of
                # the person who OK'd it says why, and Health counts it (health._claimed_oks_check).
                with self.store.transaction() as c:
                    if not c.execute("SELECT 1 FROM events WHERE action='ok.not_done' AND target=?", (rid,)).fetchone():
                        task_asks.not_done(c, rid, words)
            raise Problem("approval", words, 409)
        person = Identity(found["ok_by_id"], "human") if found["ok_by_id"] else None
        # Who asked decides whose ticket it is. A Health Monitor report (health_reports names the OK, whoever asked)
        # is the monitor's; a bot's report a person OK'd is the bot's; a report a person asked for and sent is theirs,
        # filed as `person`. The monitor's and the bot's keep `approval:` (the monitor's "Seen again" finds its ticket by
        # it); the person's own keeps `draft:`, so their chat lists it (OWN).
        if health:
            source, key = "health_monitor", "approval:" + rid
        elif H.is_bot(who.actor):
            source, key = "bot_report", "approval:" + rid
        else:
            source, key = "person", "draft:" + rid

        def kept():
            with self.store.read() as c:
                return c.execute(
                    "SELECT * FROM support_tickets WHERE actor=? AND request_key=? ORDER BY created_at LIMIT 1",
                    (found["ok_by_id"], key),
                ).fetchone()

        if standing != task_asks.USED or not person:
            # The person's click claims the OK (ok_given); a report it did not claim is never sent from here.
            state = {
                task_asks.WAITING: "waiting for a person",
                task_asks.SENT_BACK: "sent back",
                task_asks.OK: "OK'd but not claimed by its click",
            }.get(str(standing), "not asked any more")
            raise Problem("approval", f"This report is {state}: only a report a person's OK claimed is sent.", 409)
        done = kept()
        if done:
            return {"ticket": view(done), "approval": rid, "filed_as": found["ok_by_id"], "again": True}
        with self.store.read() as c:
            # The same report already went under the team rule (`report`, its own key): one report, one send.
            ruled = c.execute(
                "SELECT * FROM support_tickets WHERE request_key=? ORDER BY created_at LIMIT 1",
                ("approval:" + _key_of(found["asked_by_id"], payload),),
            ).fetchone()
        if ruled and found["subject"] == SUBJECT + _key_of(found["asked_by_id"], payload):
            with self.store.transaction() as c:
                task_asks.settle(c, rid, "Sent the report to Tico support.")
            return {"ticket": view(ruled), "approval": rid, "filed_as": ruled["actor"], "again": True}
        if found["used_by_id"] != who.actor:
            raise Problem("approval", f"This OK was already used on {day_time(found['used_at'])}.", 409)
        if health:
            # A Health Monitor report takes its room on `health.report` right before it is sent, however it is sent
            # (Maintenance, `tico support send --ok`, this route): over the day's cap it waits. A ticket already kept
            # answered above, and any other report is outside the Health cap.
            from backend import maintenance_health

            with self.store.transaction() as c:
                limited = maintenance_health.reserve_report(c, rid)
            if limited is not None:
                raise Problem(
                    "support_busy",
                    f"The Health Monitor's new reports for the day are used up: room at {limited.until}.",
                    429,
                    retryable=True,
                )

        def before_send():
            """Claimed, with no ticket yet: the first send, or a retry after a crash or HQ out of reach, under the same
            Idempotency-Key (HQ does not replay by it yet, so a retry after a lost answer can make a second ticket:
            #4891). Right before the first send (after
            the support link's check, so authority lost while it ran still stops it), whoever gave the OK must still be
            here and still entitled to give it (rule C); if not, it is given up on and never sent. Once a send has begun
            (`ok.sending`) HQ may have it, so a retry is never refused for that."""
            with self.store.transaction() as c:
                started = c.execute("SELECT 1 FROM events WHERE action='ok.sending' AND target=?", (rid,)).fetchone()
                refused = task_asks.claimed_problem(c, rid, authority=not started)
                if refused:
                    task_asks.not_done(c, rid, refused)
                elif not started:
                    H.event(c, who.actor, "ok.sending", rid, {"task": task_asks.task_of(c, rid)})
            if refused:
                raise Problem("approval", f"{refused}: the report was not sent.", 409)

        def settle(c, _ticket_id=None):
            task_asks.settle(c, rid, "Sent the report to Tico support.")

        # Checked as whoever asked for the OK when that is an agent (the grant keeps it), an approval from before too;
        # else as the person's Assistant or Agent Ops sending it now.
        asker = self._approval_asker(found, who)
        try:
            ticket = self._send(
                person,
                payload,
                source,
                key,
                on_filed=settle,
                idem="tico-support:" + rid,
                asker=asker,
                before_send=before_send,
                checked=checked,
            )
        except BaseException:
            if health:
                from backend import maintenance_health

                with self.store.transaction() as c:
                    maintenance_health.release_report(c, rid)
            raise
        return {"ticket": ticket, "approval": rid, "filed_as": person.actor, "again": False}

    def _send(self, person, payload, source, key, on_filed=None, idem="", asker=None, before_send=None, checked=None):
        """File a report as `person`, once per `key`: a ticket kept under that key answers again."""
        with self.store.read() as c:
            done = c.execute(
                "SELECT * FROM support_tickets WHERE actor=? AND request_key=? ORDER BY created_at LIMIT 1",
                (person.actor, key),
            ).fetchone()
        if done:
            if on_filed:
                with self.store.transaction() as c:  # a ticket kept before its OK was used (an older crash)
                    on_filed(c, done["id"])
            return view(done)
        return self.file(
            person,
            SupportTicket(message=payload["message"], include_ids=payload.get("include_ids", True) is not False),
            key,
            on_filed=on_filed,
            source=source,
            idem=idem,
            asker=asker,
            before_send=before_send,
            checked=checked,
        )

    def write(self, who, ticket_id, text, attachment="", asker=None, images=(), key=""):
        """Add a message to one of the person's own tickets (the chat's; a bot's ticket is not theirs to write on).
        `asker`: the agent writing it for the person (their Assistant or Agent Ops), checked on the support link before it
        goes and logged once it went. `images`: the ones the person attached at their own browser (`clean_images`,
        `in_session`); with them the words may be empty. `key`: the send's Idempotency-Key: the same key again is
        answered as the first was (kept two days, store.sweep_idempotency), and a repeat sent while the first is on its way
        waits for it, so a lost answer never makes a second message."""
        images = list(images)
        text = "" if images and not str(text or "").strip() else clean_message(text)
        row = self._own(who, ticket_id)  # theirs, before any image is read
        if images and not in_session(who):
            raise Problem("forbidden", "Only you can attach images, from your own browser.", 403)
        if not key:
            return self._write(who, row, text, attachment, asker, images)
        hashed = hashlib.sha256(
            encode([ticket_id, text, attachment, [[i.name, i.type, i.data] for i in images]]).encode()
        ).hexdigest()
        with self._one_at_a_time(WRITE_ONCE, who.actor, key):
            with self.store.read() as c:
                prior = c.execute(
                    "SELECT request_hash FROM idempotency WHERE actor=? AND operation=? AND key=?",
                    (who.actor, WRITE_ONCE, key),
                ).fetchone()
            if prior:
                if prior["request_hash"] != hashed:
                    raise Problem("idempotency_conflict", "This Idempotency-Key belongs to a different message.", 409)
                return self.one(who, ticket_id)  # sent already: the answer is the ticket as it is now
            answer = self._write(who, row, text, attachment, asker, images)
            with self.store.transaction() as c:
                c.execute(
                    "INSERT INTO idempotency(actor,operation,key,request_hash,response,created_at) VALUES(?,?,?,?,?,?)",
                    (who.actor, WRITE_ONCE, key, hashed, encode({"ticket": ticket_id}), H.now()),
                )
            return answer

    def _write(self, who, row, text, attachment, asker, images):
        cleaned = clean_images(images)
        ticket_id = row["id"]
        found = self._link_check(asker, "A message on a Tico support request")
        payload = {"message": text}
        if attachment:
            payload["diagnostics"] = self.attachment(who, attachment)
        if cleaned:
            payload["images"] = cleaned
        answer = _ask_hq(
            "POST",
            f"/v1/support/{row['hq_id']}/messages",
            body=payload,
            secret=self.secret(row),
            wait=IMAGES_WAIT if cleaned else HQ_WAIT,
        )
        if cleaned and (
            answer.status_code == 413 or answer.status_code == 422 and _refused_field(answer) in ("images", "fields")
        ):
            # HQ refused the images (too large, not as their type says, a ticket it holds as spam) or is from before
            # them: said, never sent again without them.
            raise _images_rejected()
        if answer.status_code == 422 and attachment:
            raise Problem(
                "diagnostics_rejected",
                "Support could not accept this attachment. Review it or remove diagnostics to send just the message.",
                422,
            )
        _answer(answer, (201, 200))
        if found:
            with self.store.transaction() as c:
                rule_links.record(c, found)
        self._pull(row)
        return self.one(who, ticket_id)

    def image(self, who, ticket_id, image_id):
        """One image on one of the person's own tickets, from HQ with the ticket's secret: (bytes, type, name). An id
        HQ could not have made, or one HQ does not have on this ticket, is not found; bytes not of an allowed type, or
        not as their type says, are not passed on."""
        row = self._own(who, ticket_id)
        if not IMAGE_ID.fullmatch(image_id):
            raise Problem("not_found", "Image not found", 404)
        answer = _ask_hq("GET", f"/v1/support/{row['hq_id']}/images/{image_id}", secret=self.secret(row))
        if answer.status_code == 404:
            raise Problem("not_found", "Image not found", 404)
        if answer.status_code != 200:
            _answer(answer, ())
        kind = answer.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if not _image_bytes_ok(kind, answer.content):
            raise Problem(
                "support_unreachable", "Could not reach Tico support. Try again in a moment.", 502, retryable=True
            )
        kept = next(
            (i["name"] for m in _stored_messages(row) for i in m.get("images") or () if i["id"] == image_id),
            next(
                (i["name"] for i in json.loads(row["sent"] or "{}").get("images") or () if i["id"] == image_id), "image"
            ),
        )
        return answer.content, kind, kept

    def note(self, row, text):
        """Tell HQ that a ticket this install filed has changed, such as a request withdrawn (backend/cloud_agents.py) or
        Check health saw its problem again (backend/maintenance_health.py). It
        goes with the ticket's own secret, not as a person's words; a ticket HQ already deleted has no one to hear it."""
        answer = _ask_hq(
            "POST",
            f"/v1/support/{row['hq_id']}/messages",
            body={"message": clean_message(text)},
            secret=self.secret(row),
        )
        if answer.status_code != 404:
            _answer(answer, (201, 200))

    def remove(self, who, ticket_id):
        """Delete one of the person's own tickets at HQ, then here."""
        row = self._own(who, ticket_id)
        answer = _ask_hq("DELETE", f"/v1/support/{row['hq_id']}", secret=self.secret(row))
        if answer.status_code not in (200, 404):  # 404: the team already deleted it
            _answer(answer, (200,))
        with self.store.transaction() as c:
            c.execute("DELETE FROM support_tickets WHERE id=?", (ticket_id,))
            H.event(c, who.actor, "support.deleted", ticket_id, {})
        return {"deleted": True}

    # ------------------------------------------------------------------ the list
    def _own(self, who, ticket_id):
        """One of the person's own tickets (OWN). A bot's report is not in their chat, so it is not read, answered or
        deleted there either. The bots' own follow-ups (note) do not come this way."""
        with self.store.read() as c:
            row = c.execute(
                f"SELECT * FROM support_tickets WHERE id=? AND actor=? AND {OWN}", (ticket_id, who.actor)
            ).fetchone()
        if not row:
            raise Problem("not_found", "Ticket not found", 404)
        return row

    def one(self, who, ticket_id):
        return view(self._own(who, ticket_id))

    def listing(self, who):
        """The person's own tickets, newest first, and the replies on them they have not seen. A bot's ticket is not
        listed and does not count; the filter runs before LISTED, so bots' tickets never crowd the person's out."""
        with self.store.read() as c:
            rows = c.execute(
                f"SELECT * FROM support_tickets WHERE actor=? AND {OWN} ORDER BY created_at DESC, id DESC LIMIT ?",
                (who.actor, LISTED),
            ).fetchall()
        tickets = [view(r) for r in rows]
        return {"enabled": True, "tickets": tickets, "unread": sum(t["unread"] for t in tickets)}

    def _pull(self, row):
        """Ask HQ about one ticket and keep the answer. Returns False when HQ could not be reached."""
        answer = self._ask(row)
        if answer is None:
            return False
        self._keep([answer])
        return True

    def _ask(self, row):
        """HQ's answer about one ticket: (its id, when it was asked, status, messages, the opening message's images), or
        None when HQ could not be reached or did not answer with a ticket. Writes nothing."""
        asked_at = H.now()
        try:
            answer = _ask_hq("GET", f"/v1/support/{row['hq_id']}", secret=self.secret(row))
        except Problem:
            return None
        if answer.status_code == 404:
            return row["id"], asked_at, "gone", None, []  # deleted at HQ: stop asking
        if answer.status_code != 200:
            return None
        try:
            data = answer.json()
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        status = data.get("status") if data.get("status") in ("open", "answered", "closed") else row["status"]
        return row["id"], asked_at, status, _messages(data.get("messages")), _images(data.get("images"))

    def _keep(self, answers):
        """Keep HQ's answers in one write, but none asked for before the one kept now: a message sent while a refresh
        waited on HQ stays on the page."""
        with self.store.transaction() as c:
            for ticket_id, asked_at, status, messages, opening in answers:
                kept = c.execute(
                    "UPDATE support_tickets SET status=?, messages=COALESCE(?,messages), checked_at=? "
                    "WHERE id=? AND (checked_at IS NULL OR checked_at<=?)",
                    (status, encode(messages) if messages is not None else None, asked_at, ticket_id, asked_at),
                ).rowcount
                if kept and messages is not None and opening:
                    sent = json.loads(
                        c.execute("SELECT sent FROM support_tickets WHERE id=?", (ticket_id,)).fetchone()[0]
                    )
                    if sent.get("images") != opening:
                        c.execute(
                            "UPDATE support_tickets SET sent=? WHERE id=?",
                            (encode({**sent, "images": opening}), ticket_id),
                        )

    def refresh(self, who, ticket=""):
        """Ask HQ about the caller's tickets that are due: the person's own first, then the most recently written on. A
        bot's ticket is still pulled after them, so HQ's replies to it are kept. Then list the person's own. `ticket`
        is the one a person has in view: it is due every FRESH_S whatever its pace. HQ being down, or asking us to slow
        down (429), ends the round and keeps what was known."""
        now = H.now()
        with self.store.read() as c:
            # The limit cuts the bots' tickets first: the person's own are ordered ahead of them in SQL, and the ticket in
            # view is asked about whatever its place.
            rows = c.execute(
                f"SELECT *, ({OWN}) AS own FROM support_tickets WHERE actor=? AND status!='gone' "
                "ORDER BY own DESC, created_at DESC LIMIT ?",
                (who.actor, LISTED),
            ).fetchall()
            if ticket and all(r["id"] != ticket for r in rows):
                rows = (
                    rows
                    + c.execute(
                        f"SELECT *, ({OWN}) AS own FROM support_tickets WHERE actor=? AND id=? AND status!='gone'",
                        (who.actor, ticket),
                    ).fetchall()
                )
        active_since = H.parse_ts(now) - timedelta(seconds=ACTIVE_S)
        rows = sorted(rows, key=lambda r: (r["id"] == ticket, r["own"], _last_activity(r)), reverse=True)
        due = []
        for row in rows:
            if row["id"] == ticket or (row["status"] != "closed" and _last_activity(row) > active_since):
                wait = FRESH_S
            else:
                wait = CLOSED_FRESH_S if row["status"] == "closed" else QUIET_FRESH_S
            if row["checked_at"] and row["checked_at"] > H.shift(now, seconds=-wait):
                continue
            due.append(row)
        due, answers = due[:ASKED], []
        with ThreadPoolExecutor(max_workers=ASK_AT_ONCE) as pool:
            for start in range(0, len(due), ASK_AT_ONCE):
                answers += pool.map(self._ask, due[start : start + ASK_AT_ONCE])
                if None in answers:
                    break  # HQ is down or busy: do not ask again for every ticket
        failed = None in answers
        if kept := [answer for answer in answers if answer is not None]:
            self._keep(kept)
        result = self.listing(who)
        result["refresh_failed"] = failed
        return result

    def read(self, who, ticket_id):
        row = self._own(who, ticket_id)
        newest = max([m["id"] for m in json.loads(row["messages"] or "[]")] or [0])
        with self.store.transaction() as c:
            c.execute("UPDATE support_tickets SET seen_id=MAX(seen_id,?) WHERE id=?", (newest, ticket_id))
        return self.one(who, ticket_id)


def wire(app, census):
    """The app's Support, made once per app where the old install stood: the Health Monitor and the Check health step
    file through it, and the routes below read it from `app.state.support`."""
    store = app.state.deps.store
    settings = app.state.deps.settings
    vault = app.state.vault
    support = Support(store, settings, census, vault)
    support.app = app  # its judge, for the support link's check (`_link_check`)
    app.state.support = support  # the Health Monitor files its reports through it (backend/maintenance_health.py)
    store.report_support = support  # and so does the Check health step, from the scheduler's timer (no app here)
    try:
        seal_plaintext_secrets(store, vault)
    except Exception as exc:  # KMS unreachable, or credential.key missing: Health names the vault's state
        log.warning(
            "Support ticket secrets kept in plaintext by an earlier release are not sealed yet: %s", type(exc).__name__
        )
    diagnostics.watch_logs()


def _person(request):
    who = request.state.identity
    require_person(who)
    return who


router = api_routing.router()


@router.get("/api/v2/support/tickets")
def support_list(request: Request, deps: Injected):
    settings = deps.settings
    support = request.app.state.support
    who = _person(request)
    if off_reason(settings):
        return {"enabled": False, "tickets": [], "unread": 0}
    return support.listing(who)


@router.get("/api/v2/support/compose")
def support_compose(request: Request, deps: Injected):
    settings = deps.settings
    support = request.app.state.support
    who = _person(request)
    require_on(settings)
    return support.compose(who)


@router.get("/api/v2/support/diagnostics")
def support_diagnostics(request: Request, deps: Injected, performance_hours: int = 24):
    settings = deps.settings
    support = request.app.state.support
    who = _person(request)
    require_on(settings)
    return support.preview(who, request.app, performance_hours=max(0, min(performance_hours, 336)))


@router.post("/api/v2/support/diagnostics/capture")
def support_capture_diagnostics(request: Request, deps: Injected, body: DiagnosticsCapture):
    settings = deps.settings
    support = request.app.state.support
    who = _person(request)
    require_on(settings)
    return support.preview(who, request.app, body.browser, body.performance_hours, body.app, body.report)


@router.post("/api/v2/support/setup-check")
def support_setup_check(request: Request, deps: Injected):
    """Help's Setup check: doctor's checks from this server plus Health's failing lines (backend/setup_check.py).
    It works with support turned off too; only attaching the result needs support."""
    store = deps.store
    settings = deps.settings
    from backend import onboarding, setup_check

    who = _person(request)
    return setup_check.run(
        store,
        who,
        settings,
        request.app.state.auth,
        getattr(request.app.state, "github_app", None),
        lambda c: onboarding.config_view(c, settings, who),
    )


@router.post("/api/v2/support/diagnostics")
def support_edit_diagnostics(request: Request, deps: Injected, body: DiagnosticsEdit):
    settings = deps.settings
    support = request.app.state.support
    who = _person(request)
    require_on(settings)
    return support.edit_preview(who, body)


@router.post("/api/v2/support/tickets")
@outbound_lane.on(outbound_lane.SUPPORT)
def support_file(request: Request, deps: Injected, body: SupportTicket):
    store = deps.store
    settings = deps.settings
    support = request.app.state.support
    who = _person(request)
    require_on(settings)
    # The person's own key, kept apart from the keys bots' tickets keep (approval:, health:): see OWN.
    key = (request.headers.get("idempotency-key") or "")[:200]
    return support.file(who, body, "idem:" + key if key else "", asker=rule_links.agent_of(store, who))


@router.get("/api/v2/support/setup-snapshot")
def support_setup_snapshot(request: Request, deps: Injected, asked_from: Literal["wizard", "health", "bot"] = "health"):
    """The text a "Want help setting up?" request starts with; the person reads and edits it before sending."""
    store = deps.store
    settings = deps.settings
    who = _person(request)
    require_on(settings)
    github = getattr(request.app.state, "github_app", None)
    with store.read() as c:
        return support_asks.setup_snapshot(
            c, who, settings, request.app.state.auth, github.row(c) if github else None, asked_from
        )


@router.post("/api/v2/support/feedback")
@outbound_lane.on(outbound_lane.SUPPORT)
def support_feedback(request: Request, deps: Injected, body: FeedbackAnswer):
    """The answer to "How is Tico working for you?", sent as a feedback request, or the person skipping it."""
    store = deps.store
    settings = deps.settings
    support = request.app.state.support
    who = _person(request)
    require_on(settings)
    return support_asks.answer_feedback(store, support, who, body)


@router.post(
    "/api/v2/support/reports",
    **api_v2(
        "Support",
        "draftSupportReport",
        "Draft a report to Tico support, optionally on a task: filed at once when the team allows it, otherwise a person OKs its preview first",
        "SupportReportResult",
    ),
)
@outbound_lane.on(outbound_lane.SUPPORT)
def support_report(request: Request, deps: Injected, body: SupportReport):
    """A bot, a person's token or the Assistant drafts a report to Tico support: filed at once under the team rule
    `bot_reports_direct`, otherwise a person OKs it from its preview first (docs/support.md)."""
    settings = deps.settings
    support = request.app.state.support
    require_on(settings)
    who = request.state.identity
    auth = request.app.state.auth
    auth.domain(who)
    if who.role not in ("bot", "owner", "human"):
        raise Problem("forbidden", "Only a bot or a person drafts a report.", 403)

    def privacy_now(c):
        from backend import task_privacy

        task_privacy.guard_write(c, getattr(request.state, "privacy_source", who), request.url.path, auth)

    try:
        return support.report(who, body.payload, body.task_id, check=privacy_now)
    except H.Refused as exc:
        raise refusal_problem(exc) from None


@router.post("/api/v2/support/tickets/from-approval")
@outbound_lane.on(outbound_lane.SUPPORT)
def support_file_approved(request: Request, deps: Injected, body: SupportFromApproval):
    """A bot, a person's token or the Assistant sends the report a person OK'd (docs/support.md)."""
    settings = deps.settings
    support = request.app.state.support
    require_on(settings)
    try:
        return support.file_approved(request.state.identity, body.approval)
    except H.Refused as exc:
        raise refusal_problem(exc) from None


@router.post("/api/v2/support/tickets/refresh")
@outbound_lane.on(outbound_lane.SUPPORT)
def support_refresh(request: Request, deps: Injected, body: SupportRefresh | None = None):
    settings = deps.settings
    support = request.app.state.support
    who = _person(request)
    require_on(settings)
    return support.refresh(who, body.ticket if body else "")


@router.post("/api/v2/support/tickets/{ticket_id}/messages")
@api_routing.guarded(body_limit=SEND_LIMIT)
@outbound_lane.on(outbound_lane.SUPPORT)
def support_write(request: Request, deps: Injected, ticket_id: str, body: SupportMessage):
    store = deps.store
    settings = deps.settings
    support = request.app.state.support
    who = _person(request)
    require_on(settings)
    return support.write(
        who,
        ticket_id,
        body.message,
        body.diagnostics,
        asker=rule_links.agent_of(store, who),
        images=body.images,
        key=(request.headers.get("idempotency-key") or "")[:200],
    )


@router.get("/api/v2/support/tickets/{ticket_id}/images/{image_id}", response_class=Response)
@outbound_lane.on(outbound_lane.SUPPORT)
def support_image(request: Request, deps: Injected, ticket_id: str, image_id: str):
    """One image on the person's own ticket, from HQ: only the four types, never sniffed, kept by the browser an hour."""
    support = request.app.state.support
    who = _person(request)
    require_on(deps.settings)
    data, kind, name = support.image(who, ticket_id, image_id)
    quoted = re.sub(r"[^A-Za-z0-9 ._-]", "_", name)  # a header is ASCII: the name as a download names it
    return Response(
        data,
        media_type=kind,
        headers={
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, max-age=3600",
            "Content-Disposition": f'inline; filename="{quoted}"',
        },
    )


@router.post("/api/v2/support/tickets/{ticket_id}/read")
def support_read(request: Request, ticket_id: str):
    support = request.app.state.support
    return support.read(_person(request), ticket_id)


@router.delete("/api/v2/support/tickets/{ticket_id}")
@outbound_lane.on(outbound_lane.SUPPORT)
def support_delete(request: Request, deps: Injected, ticket_id: str):
    settings = deps.settings
    support = request.app.state.support
    who = _person(request)
    require_on(settings)
    return support.remove(who, ticket_id)


def build_files(web_dir):
    """The file names of the web app's scripts this server serves (backend/web_routes.py), as a browser event names
    them: its build's files and the service worker."""
    from pathlib import Path

    folder = Path(web_dir)
    return {p.name for p in (folder / "assets").glob("*.js")} | {p.name for p in folder.glob("*.js")} | {"sw.js"}
