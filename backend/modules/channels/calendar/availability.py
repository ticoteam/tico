# pyright: strict
"""Availability endpoints, `/api/v2/availability/*`: a named pool of hosts whose open slots a listed caller reads and
books, so a site's booking page or a bot can put a guest on a host's Google calendar.

Who may do what:
- An endpoint is made and changed by the owner and the admins. Its own `owner` also reads its bookings and approves,
  declines or retries one.
- An endpoint's times (`TIMES`) are also set by its own `owner` and by a bot in its `callers`; its `owner` sets its
  reminders too, and neither anything else of it.
- Slots and bookings are for the endpoint's `callers` (a service key with the `availability` scope, or a bot), for the
  people above, and, on a `public` endpoint, for a bot that may book the hosts (backend/reach.py). Everyone else gets
  404, so a slug never leaks. A caller reads a booking it made, and never lists bookings, which hold what guests
  typed, with one exception: a service key with the `bookings` scope, which does that and nothing else.
- An endpoint with a `booking_url`, the page where guests book, is one the team shares: every person on the
  team reads its title, length, hours, hosts and that address, never its slug, rules, callers or bookings. Bots do not,
  since a public endpoint never names its hosts to one.

A booking holds its host's time from the moment it is claimed, and its status says who it waits on:
- `evaluating`: the request that made it (the live Google check, and the model's check when the endpoint has rules).
- `held`: the endpoint's owner, until `hold_until`.
- `writing`: the request that writes the Google event.
- `confirmed`: on the calendar. `declined`, `slot_taken`, `calendar_failed`, `cancelled` and `rescheduled` are over and
  hold nothing.
Each change is a compare-and-set on the status, so two threads never both make it. `sweep` (the calendar_watch worker)
finishes what a stopped request left.

One time is never given twice: the claim is one write transaction, which checks overlap with buffers, and the unique
index `availability_live` backs it. The Google event's id comes from the booking's id, so a retried write finds the
event it already made. Google is never called inside a write transaction.

`policy` holds only what cutting and claiming slots needs. Everything else a team wants is said in the endpoint's
`rules`, plain English a decision model reads with the request and the hosts free for it: who may book, what waits for a
person, what is declined, and which host takes it. It is asked only when there are rules, or a pattern of outside text
matched. The check fails open: with no model, no room, a timeout or an error the booking goes ahead, marked unchecked. A
calendar that cannot be read never counts as free.
"""

import hashlib
import hmac
import json
import logging
import re
import secrets
import sqlite3
import threading
import time as clock
import urllib.parse
import uuid
import weakref
from collections.abc import Callable, Generator, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from functools import partial
from types import SimpleNamespace
from typing import Annotated, Any, Literal, cast
from zoneinfo import ZoneInfo

from fastapi import Query, Request, Response
from pydantic import Field, ValidationError

from backend import api_routing
from backend import connectors as _connectors
from backend import drains as _drains
from backend import judge as _judge
from backend import limits
from backend import reach as _reach
from backend import screening as _screening
from backend import webhooks as _webhooks
from backend.api_answers.availability import (
    AvailabilityBookingList,
    AvailabilityBookingRead,
    AvailabilityBookingResult,
    AvailabilityEndpointList,
    AvailabilityEndpointResult,
    AvailabilityLinkList,
    AvailabilitySlots,
)
from backend.api_contract import api_v2
from backend.decision_slots import NEUTRAL, REFUSED
from backend.decision_slots import Calls as _Calls
from backend.deps import Injected
from backend.models import Contract
from backend.store import H as _H
from backend.store import Problem, encode
from clients import judge as _J

from . import booking_reminders
from . import calendar_api as _calendar_api
from . import calendar_store as _calendar_store
from . import gcal_live as _gcal_live

# Untyped modules, used through Any (as calendar_api does). gcal is looked up on each call, so tests replace its
# functions.
H: Any = _H
J: Any = _J
Calls: Any = _Calls
cal: Any = _calendar_api
cal_store: Any = _calendar_store
connectors: Any = _connectors
drains: Any = _drains
gcal: Any = _gcal_live
judge: Any = _judge
reach: Any = _reach
screening: Any = _screening
webhooks: Any = _webhooks

Row = dict[str, Any]
Span = tuple[datetime, datetime]
State = Literal["free", "busy", "unreadable"]
log = logging.getLogger("tico.availability")
router = api_routing.router()

PATH = "/api/v2/availability"
LIVE = ("evaluating", "held", "writing", "confirmed")
_LIVE_SQL = "('evaluating','held','writing','confirmed')"
# Was put on the calendar: a later cancel or move keeps its event's id.
_REACHED_SQL = "status IN ('confirmed','cancelled','rescheduled') AND google_event_id<>''"
EMAIL = re.compile(r"[^\s@<>,;:\"()\[\]\\]{1,64}@(?:[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?\.)+[a-z0-9-]{2,63}")
HOSTS_MAX = 20
SLOTS_MAX = 1000  # one answer's slots; a longer window is read in parts with `from`
NEXT_SLOTS = 6
VIEW_SECONDS = 30
LIST_BYTES = 256 * 1024
CONTEXT_BYTES = 4096
SET, SET_LABEL = "booking-screen", "booking-screen@2"
GATE_SECONDS = 6
GATE_CALLS = 4
RULES_MAX = 40
MEET_TRIES = 3  # reads for an event's Meet link while the guest waits: the invitation carries it either way
TYPED_MAX = 16_000  # characters of a booker's name and answers the model reads
TIMES = ("minutes", "step", "hours", "buffer", "min_notice_minutes", "days_ahead")  # what who runs an endpoint may set
STEP = 15  # minutes between starts, or the meeting's own length when that is shorter
HOLD = timedelta(minutes=30)
HOLD_FLOOR = timedelta(minutes=5)  # a hold on the earliest bookable slot still gives its owner time to answer
EVALUATING_SECONDS, WRITING_SECONDS, UNREADABLE_SECONDS = 60, 120, 600
NO_VERDICT: Row = {"verdict": "allow", "host": "", "reason": "", "scores": {}, "checked": False, "error": ""}
GONE = ("not_found", "gone")
CANCELLING = "cancelling"  # the reason of a confirmed booking whose event a cancel is deleting


# ----------------------------------------------------------------------------- bodies
class Question(Contract):
    id: str = Field(pattern=r"^[a-z][a-z0-9_]{0,39}$")
    label: str = Field(min_length=1, max_length=200)
    required: bool = False
    choices: list[Annotated[str, Field(min_length=1, max_length=200)]] | None = Field(default=None, max_length=50)
    max: int = Field(default=500, ge=1, le=2000)


class Hours(Contract):
    """The week an endpoint is open. It narrows each host's own working hours and never widens them."""

    days: list[Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]] = Field(min_length=1, max_length=7)
    starts: str = Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    ends: str = Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    time_zone: str = Field(min_length=1, max_length=64)


MinutesBefore = Literal[15, 60, 120, 1440, 2880]


class Reminders(Contract):
    """How long before a booking its booker is reminded, on each channel."""

    email_minutes_before: list[MinutesBefore] = Field(default_factory=lambda: list[MinutesBefore](), max_length=3)
    sms_minutes_before: list[MinutesBefore] = Field(default_factory=lambda: list[MinutesBefore](), max_length=3)


class Policy(Contract):
    """What cutting an endpoint's slots needs, and the form its callers show. Working hours and time away come from each
    host's own calendar settings, which `hours` may narrow; anything else goes in `rules`."""

    minutes: int = Field(default=15, ge=5, le=480)
    step: int | None = Field(default=None, ge=5, le=240)
    """minutes between starts; without it 15, or the meeting's own length when that is shorter"""
    hours: Hours | None = None
    buffer: int = Field(default=15, ge=0, le=240)
    """free minutes kept on both sides of a booking"""
    min_notice_minutes: int = Field(default=120, ge=0, le=20_160)
    days_ahead: int = Field(default=14, ge=1, le=60)
    per_person: int = Field(default=1, ge=1, le=10)
    """upcoming bookings one email address may hold here at a time"""
    add_meet: bool = True
    questions: list[Question] = Field(default_factory=lambda: list[Question](), max_length=20)
    reminders: Reminders = Field(default_factory=Reminders)


class EndpointFields(Contract):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    owner: str | None = Field(default=None, max_length=320)
    hosts: list[Annotated[str, Field(max_length=320)]] | None = Field(default=None, min_length=1, max_length=HOSTS_MAX)
    public: bool | None = None
    callers: list[Annotated[str, Field(max_length=320)]] | None = Field(default=None, max_length=50)
    rules: str | None = Field(default=None, max_length=8000)
    booking_url: str | None = Field(default=None, max_length=2000)
    policy: dict[str, Any] | None = None


class EndpointCreate(EndpointFields):
    """`title` names the calendar event, with `{name}` for the booker. `hosts` are people with Google Calendar
    connected; `callers` are `service:<key id>` and `bot:<slug>`. `rules` are plain English for the decision model: who
    may book, what to hold or decline, and which host takes what. `booking_url` is the page where guests
    book, which every teammate can then copy; "" takes it away."""

    slug: str = Field(pattern=r"^[a-z0-9-]{2,60}$")


class EndpointChange(EndpointFields):
    """The fields given change; `policy` is merged over the one it has."""

    archived: bool | None = None


class Booker(Contract):
    email: str = Field(min_length=3, max_length=254)
    name: str = Field(min_length=1, max_length=200)
    time_zone: str = Field(default="", max_length=64)


class Client(Contract):
    ip: str = Field(default="", max_length=64)
    user_agent: str = Field(default="", max_length=1000)


class BookingCreate(Contract):
    request_id: str = Field(min_length=8, max_length=200)
    start: str = Field(min_length=10, max_length=40)
    booker: Booker
    answers: dict[str, str] = Field(default_factory=dict, max_length=40)
    client: Client | None = None
    context: dict[str, Any] = Field(default_factory=dict)
    host: str | None = Field(default=None, max_length=320)
    """book this host and no other: `human:<id>`, or the id alone"""
    guests: list[Annotated[str, Field(max_length=254)]] = Field(default_factory=list, max_length=5)
    """more people to invite, by email address"""
    manage_url: str | None = Field(default=None, max_length=500)
    """the caller's page where this booking is moved or cancelled; everyone invited reads it on the event"""


class BookingMove(Contract):
    start: str = Field(min_length=10, max_length=40)
    manage_token: str = Field(default="", max_length=200, repr=False)


class BookingCancel(Contract):
    manage_token: str = Field(default="", max_length=200, repr=False)
    reason: str = Field(default="", max_length=500)


class BookingDecision(Contract):
    reason: str = Field(default="", max_length=500)


# ----------------------------------------------------------------------------- endpoints
def _now() -> datetime:
    return datetime.now(timezone.utc)


def _endpoint(row: sqlite3.Row | Mapping[str, Any]) -> Row:
    out: Row = dict(row)
    out["hosts"], out["callers"] = json.loads(out["hosts"]), json.loads(out["callers"])
    out["policy"] = Policy.model_validate(json.loads(out["policy"])).model_dump()
    return out


def _by_slug(c: Any, slug: str, *, archived: bool = False) -> Row:
    row = c.execute("SELECT * FROM availability_endpoints WHERE slug=?", (slug,)).fetchone()
    if row is None or (row["archived_at"] and not archived):
        raise _unknown()
    return _endpoint(row)


def _unknown() -> Problem:
    return Problem("not_found", "There is no such availability endpoint", 404)


def _edits(c: Any, auth: Any, who: Any) -> bool:
    return who.role in ("owner", "human") and bool(cal._is_admin(c, auth, who))


def _owns(who: Any, ep: Row) -> bool:
    return who.role in ("owner", "human") and who.actor == ep["owner"]


def _manages(c: Any, auth: Any, who: Any, ep: Row) -> bool:
    """An admin, or the person the endpoint names as its owner."""
    return _edits(c, auth, who) or _owns(who, ep)


def _listed_bot(who: Any, ep: Row) -> bool:
    return who.role == "bot" and who.actor in ep["callers"]


def _forbidden() -> Problem:
    return Problem("forbidden", "Availability endpoints are made and changed by the owner and the admins", 403)


def _admin(c: Any, auth: Any, who: Any) -> None:
    if not _edits(c, auth, who):
        raise _forbidden()


def _to_change(c: Any, auth: Any, who: Any, slug: str, body: EndpointChange) -> tuple[Row, bool]:
    """The endpoint this caller may make this change to, and whether they may change all of it. A bot it does not list
    gets 404, so a slug never leaks; a person who neither owns it nor is an admin gets the same 403 whether or not it
    exists."""
    row = c.execute("SELECT * FROM availability_endpoints WHERE slug=?", (slug,)).fetchone()
    ep = _endpoint(row) if row else None
    if _edits(c, auth, who):
        if ep is None:
            raise _unknown()
        return ep, True
    if who.role == "bot":
        if ep is None or ep["archived_at"] or not _listed_bot(who, ep):
            raise _unknown()
    elif ep is None or not _owns(who, ep):
        raise _forbidden()
    may_set = TIMES if who.role == "bot" else (*TIMES, "reminders")
    if body.model_fields_set != {"policy"} or not body.policy or not set(body.policy) <= set(may_set):
        said = f"You may change only a `policy` of this endpoint, with {', '.join(may_set)}"
        raise Problem("forbidden", said, 403)
    return ep, False


def _door(c: Any, auth: Any, who: Any, slug: str, *, archived: bool = False) -> tuple[Row, list[Row]]:
    """The endpoint and the hosts this caller may read and book on it, or 404 for a caller it does not list."""
    ep = _by_slug(c, slug, archived=archived)
    hosts = [h for h in (cal._person(c, H.actor_id(ref)) for ref in ep["hosts"]) if h is not None]
    if _manages(c, auth, who, ep) or (who.role in ("service", "bot") and who.actor in ep["callers"]):
        return ep, hosts
    if who.role != "bot" or not ep["public"]:
        raise _unknown()
    asked = [(h, *reach.may_book(c, who.actor, h["ref"])) for h in hosts]
    allowed = [h for h, ok, _ in asked if ok]
    if asked and not allowed:
        raise Problem("book_rule", str(asked[0][2]), 403)
    return ep, allowed


def _policy(given: Mapping[str, Any]) -> Row:
    """A whole policy from the fields given, checked as one."""
    try:
        policy = Policy.model_validate(dict(given)).model_dump()
    except ValidationError as bad:
        first = bad.errors()[0]
        raise Problem("validation", f"policy.{'.'.join(map(str, first['loc']))}: {first['msg']}", 422) from None
    names = [q["id"] for q in policy["questions"]]
    if len(set(names)) != len(names):
        raise Problem("validation", "Each question needs its own id", 422)
    hours = policy["hours"]
    if hours is not None:
        if hours["starts"] >= hours["ends"]:
            raise Problem("validation", "policy.hours: the day ends after it starts", 422)
        if cal._zone(hours["time_zone"]) is None:
            raise Problem("validation", f"policy.hours: {hours['time_zone']} is not a time zone", 422)
        hours["days"] = [day for day in cal.DAY_NAMES if day in hours["days"]]
    return policy


def _page_url(given: str, said: str) -> str:
    """A page guests are sent to: https, with a host and no sign-in in it. `said` is the refusal."""
    url = given.strip()
    if not url:
        return ""
    try:
        parts = urllib.parse.urlsplit(url)
        fine = parts.scheme == "https" and bool(parts.hostname) and "@" not in parts.netloc
    except ValueError:
        fine = False
    if not fine or re.search(r"[\s\x00-\x1f<>\"\\]", url):
        raise Problem("validation", said, 422)
    return url


def _roster_person(c: Any, ref: str, field: str) -> Row:
    """A person by `human:<id>` or email."""
    value = str(ref).strip()
    if "@" in value:
        found = c.execute("SELECT id FROM humans WHERE lower(email)=?", (value.lower(),)).fetchone()
        person = cal._person(c, found["id"]) if found else None
    else:
        actor = H.resolve_actor(c, value)
        person = cal._person(c, H.actor_id(actor)) if actor and H.is_human(actor) else None
    if person is None:
        raise Problem("validation", f"{field}: {value[:80]} is not a person on the roster", 422)
    return cast(Row, person)


def _host(c: Any, ref: str) -> str:
    person = _roster_person(c, ref, "hosts")
    if person["home"] != "google":
        raise Problem(
            "host_not_connected",
            f"{person['name']} has no Google Calendar connected, so nobody can be booked with them",
            422,
        )
    return str(person["ref"])


def _listed_caller(c: Any, ref: str) -> str:
    value = str(ref).strip()
    kind, _, ident = value.partition(":")
    if kind == "service":
        key = c.execute("SELECT scope,revoked_at FROM service_keys WHERE id=?", (ident,)).fetchone()
        if key is None or key["revoked_at"] or key["scope"] not in ("availability", "bookings"):
            said = f"callers: {value[:80]} is not a live service key of scope availability or bookings"
            raise Problem("validation", said, 422)
        return value
    bot = H.resolve_bot(c, ident) if kind == "bot" else None
    if bot is None:
        raise Problem("validation", f"callers: {value[:80]} is neither service:<key id> nor bot:<slug>", 422)
    return str(H.bot_actor(bot["id"]))


def _columns(c: Any, body: EndpointFields) -> Row:
    """The columns the given fields set; `policy` is the caller's to merge."""
    out: Row = {}
    if body.title is not None:
        out["title"] = " ".join(body.title.split())
    if body.owner is not None:
        out["owner"] = _roster_person(c, body.owner, "owner")["ref"]
    if body.hosts is not None:
        out["hosts"] = encode(list(dict.fromkeys(_host(c, ref) for ref in body.hosts)))
    if body.public is not None:
        out["public"] = int(body.public)
    if body.callers is not None:
        out["callers"] = encode(list(dict.fromkeys(_listed_caller(c, ref) for ref in body.callers)))
    if body.rules is not None:
        out["rules"] = body.rules.strip()
    if body.booking_url is not None:
        said = "booking_url is the https address of the page where guests book"
        out["booking_url"] = _page_url(body.booking_url, said)
    return out


def _plain_title(ep: Row) -> str:
    """The endpoint's title as a page shows it: the event's, without the booker's place in it."""
    return re.sub(r"(?:\s+(?:with|for|and))?[\s:,|&+/-]*\{name\}", "", ep["title"], flags=re.IGNORECASE).strip() or str(
        ep["title"]
    )


def _hosts_shown(c: Any, ep: Row) -> list[Row]:
    return [{"id": ref, "name": H.person_name(c, ref)} for ref in ep["hosts"]]


def _endpoint_answer(c: Any, who: Any, ep: Row, manage: bool, edit: bool) -> Row:
    out: Row = {
        "slug": ep["slug"],
        "title": ep["title"] if manage else _plain_title(ep),
        "public": bool(ep["public"]),
        "minutes": ep["policy"]["minutes"],
        "questions": ep["policy"]["questions"],
        "can_manage": manage,
        "can_edit": edit,
        "booking_url": (ep["booking_url"] or None) if manage else None,
    }
    if manage:
        out["hosts"] = _hosts_shown(c, ep)
        for key in ("id", "owner", "callers", "rules", "policy", "created_by", "created_at", "updated_at"):
            out[key] = ep[key]
        out["archived_at"] = ep["archived_at"]
    elif _listed_bot(who, ep):
        out["times"] = {key: ep["policy"][key] for key in TIMES}
    return out


@router.get(
    PATH,
    **api_v2(
        "Availability",
        "listAvailabilityEndpoints",
        "The availability endpoints the caller may book on or manage, by slug; `after` is the last page's `next`",
        AvailabilityEndpointList,
    ),
)
def list_endpoints(
    request: Request,
    deps: Injected,
    after: str = "",
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    archived: bool = False,
) -> Row:
    store: Any = deps.store
    who = request.state.identity
    out: list[Row] = []
    with store.read() as c:
        size, last, edit = 0, after, _edits(c, deps.auth, who)
        for row in c.execute("SELECT * FROM availability_endpoints WHERE slug>? ORDER BY slug", (after,)):
            ep = _endpoint(row)
            manage = _manages(c, deps.auth, who, ep)
            if ep["archived_at"] and not (archived and manage):
                continue
            if not manage:
                try:
                    _door(c, deps.auth, who, ep["slug"])
                except Problem:
                    continue
            shown = _endpoint_answer(c, who, ep, manage, edit)
            size += len(encode(shown))
            if out and (len(out) >= limit or size > LIST_BYTES):
                return {"endpoints": out, "next": last}
            out.append(shown)
            last = str(ep["slug"])
    return {"endpoints": out, "next": None}


@router.get(
    PATH + "/links",
    **api_v2(
        "Availability",
        "listBookingLinks",
        "The booking pages the team shares with guests, for every person on it: title, length, hours, hosts and "
        "address. Who manages an endpoint also sees it without a page yet, and its slug; `after` is the last page's `next`",
        AvailabilityLinkList,
    ),
)
def list_links(
    request: Request,
    deps: Injected,
    after: Annotated[str, Query(max_length=64)] = "",
    limit: Annotated[int, Query(ge=1, le=100)] = 100,
) -> Row:
    store: Any = deps.store
    who = request.state.identity
    if who.role not in ("owner", "human"):
        raise Problem("forbidden", "Booking links are for the people on the team", 403)
    out: list[Row] = []
    with store.read() as c:
        size, edit = 0, _edits(c, deps.auth, who)
        for row in c.execute(
            "SELECT * FROM availability_endpoints WHERE id>? AND archived_at IS NULL ORDER BY id", (after,)
        ):
            ep = _endpoint(row)
            manage = _manages(c, deps.auth, who, ep)
            if not manage and not ep["booking_url"]:
                continue
            shown: Row = {
                "id": ep["id"],
                "title": _plain_title(ep),
                "url": ep["booking_url"] or None,
                "hosts": _hosts_shown(c, ep),
                **{key: ep["policy"][key] for key in ("minutes", "step", "hours")},
                "slug": ep["slug"] if manage else None,
                "can_edit": edit,
            }
            size += len(encode(shown))
            if out and (len(out) >= limit or size > LIST_BYTES):
                return {"links": out, "next": out[-1]["id"]}
            out.append(shown)
    return {"links": out, "next": None}


@router.post(
    PATH,
    **api_v2(
        "Availability",
        "createAvailabilityEndpoint",
        "Make an availability endpoint (owner and admins): its hosts, callers, booking rules and slot policy",
        AvailabilityEndpointResult,
    ),
)
def create_endpoint(request: Request, deps: Injected, body: EndpointCreate) -> Any:
    who = request.state.identity

    def work(c: Any) -> Row:
        _admin(c, deps.auth, who)
        if c.execute("SELECT 1 FROM availability_endpoints WHERE slug=?", (body.slug,)).fetchone():
            raise Problem("slug_taken", "Another availability endpoint has this slug", 409)
        columns = _columns(c, body)
        for field in ("title", "hosts"):
            if field not in columns:
                raise Problem("validation", f"An availability endpoint needs {field}", 422)
        now, endpoint_id = H.now(), H.new_id()
        row: Row = {
            "owner": who.actor,
            "public": 0,
            "callers": "[]",
            "rules": "",
            "booking_url": "",
            **columns,
            "id": endpoint_id,
            "slug": body.slug,
            "policy": encode(_policy(body.policy or {})),
            "created_by": who.actor,
            "created_at": now,
            "updated_at": now,
        }
        c.execute(
            f"INSERT INTO availability_endpoints({','.join(row)}) VALUES({','.join('?' * len(row))})",
            tuple(row.values()),
        )
        H.event(c, who.actor, "availability.endpoint.create", endpoint_id, {"slug": body.slug})
        return {"endpoint": _endpoint_answer(c, who, _by_slug(c, body.slug), True, True)}

    return deps.mutate(request, body, work)


@router.patch(
    PATH + "/{slug}",
    **api_v2(
        "Availability",
        "updateAvailabilityEndpoint",
        "Change, archive or restore an availability endpoint (owner and admins). Its own owner and the bots in its callers "
        "may send `policy` alone, with only minutes, step, hours, buffer, min_notice_minutes and days_ahead in it",
        AvailabilityEndpointResult,
    ),
)
def update_endpoint(request: Request, deps: Injected, slug: str, body: EndpointChange) -> Any:
    who = request.state.identity
    allowed: list[tuple[Row, bool]] = []

    def check(c: Any) -> None:
        # Before a saved answer is replayed too: a caller who lost the endpoint gets nothing of it from an old key.
        allowed[:] = [_to_change(c, deps.auth, who, slug, body)]

    def work(c: Any) -> Row:
        ep, edit = allowed[0]
        columns = _columns(c, body)
        if body.policy is not None:
            columns["policy"] = encode(_policy({**ep["policy"], **body.policy}))
        if body.archived is not None:
            columns["archived_at"] = (ep["archived_at"] or H.now()) if body.archived else None
        if columns:
            columns["updated_at"] = H.now()
            c.execute(
                f"UPDATE availability_endpoints SET {','.join(k + '=?' for k in columns)} WHERE id=?",
                (*columns.values(), ep["id"]),
            )
            H.event(
                c, who.actor, "availability.endpoint.update", ep["id"], {"slug": slug, "fields": sorted(set(columns))}
            )
            _forget_views(c)
        ep = _by_slug(c, slug, archived=True)
        return {"endpoint": _endpoint_answer(c, who, ep, edit or _owns(who, ep), edit)}

    return deps.mutate(request, body, work, check=check)


# ----------------------------------------------------------------------------- when a host is free
@dataclass(frozen=True)
class View:
    """One host as their calendars read: working hours, and busy times or None when Google would not say."""

    host: Row
    settings: Row
    busy: list[Span] | None


@dataclass
class _Held:
    until: float
    key: tuple[Any, ...]
    views: list[View]


# Each endpoint's hosts as last read, for VIEW_SECONDS, per database file. `_GENERATION` moves with each booking change,
# so a read that began before the change is not kept after it.
_VIEWS: dict[str, dict[str, _Held]] = {}
_GENERATION: dict[str, int] = {}
_VIEWS_LOCK = threading.Lock()


def _forget_views(c: Any) -> None:
    """Read the hosts again once this write commits."""
    path = str(H._main_path(c))

    def drop() -> None:
        with _VIEWS_LOCK:
            _VIEWS.pop(path, None)
            _GENERATION[path] = _GENERATION.get(path, 0) + 1

    hooks = getattr(c, "after_commit", None)
    if hooks is None:
        drop()
    else:
        hooks.append(drop)


def _view(c: Any, host: Row, lo: datetime, hi: datetime) -> View:
    """The host's busy times in [lo, hi): Google read live as their own mailbox, their Tico calendar, the Tico events
    they attend and their time away."""
    settings = cast(Row, cal._settings_of(c, host))
    try:
        answered = cast("dict[str, list[tuple[str, str]]]", gcal.freebusy(c, host["email"], [host["email"]], lo, hi))
    except Problem as refused:
        log.warning("a host's calendar could not be read: %s", refused.code)
        return View(host, settings, None)
    if host["email"] not in answered:
        return View(host, settings, None)
    busy: list[Span] = [(cal._instant(a, "start"), cal._instant(b, "end")) for a, b in answered[host["email"]]]
    zone = _zone_of(settings)
    wide_lo, wide_hi = lo - timedelta(days=1), hi + timedelta(days=1)
    own = cal._tico_id(c, host)
    occurrences = cast("list[Row]", cal_store.occurrences(c, [own] if own else [], wide_lo, wide_hi))
    occurrences = occurrences + cast("list[Row]", cal._attending_copies(c, [host], wide_lo, wide_hi))
    occurrences = occurrences + cast(
        "list[Row]",
        cal_store.absences(
            c, [host["id"]], wide_lo.date().isoformat(), (wide_hi + timedelta(days=1)).date().isoformat()
        ),
    )
    busy += [(cal._occ_start(o, zone), cal._occ_end(o, zone)) for o in occurrences if not cal._declined(o, host)]
    return View(host, settings, sorted(busy))


def _views(store: Any, ep: Row, hosts: list[Row]) -> list[View]:
    """Every host over the endpoint's whole horizon, read side by side and kept VIEW_SECONDS. With no host readable
    nothing can be offered: 503. A host whose zone or hours changed since is read again."""
    with store.read() as c:
        path = str(H._main_path(c))
    week = ("id", "time_zone", "work_starts", "work_ends", "work_days")
    key = (ep["updated_at"], tuple(tuple(h["row"][k] for k in week) for h in hosts))
    with _VIEWS_LOCK:
        held = _VIEWS.get(path, {}).get(ep["id"])
        generation = _GENERATION.get(path, 0)
    if held is not None and held.key == key and held.until > clock.monotonic():
        return held.views
    lo = _now() - timedelta(days=1)
    hi = lo + timedelta(days=ep["policy"]["days_ahead"] + 2)

    def read(host: Row) -> View:
        with store.read() as c:
            return _view(c, host, lo, hi)

    if hosts:
        with ThreadPoolExecutor(max_workers=min(8, len(hosts)), thread_name_prefix="availability") as pool:
            views = list(pool.map(read, hosts))
    else:
        views = []
    if all(view.busy is None for view in views):
        raise Problem(
            "availability_unavailable", "No host's calendar could be read; try again shortly", 503, retryable=True
        )
    with _VIEWS_LOCK:
        if _GENERATION.get(path, 0) == generation:
            _VIEWS.setdefault(path, {})[ep["id"]] = _Held(clock.monotonic() + VIEW_SECONDS, key, views)
    return views


def _zone_of(settings: Row) -> ZoneInfo:
    return cal._zone(settings["time_zone"]) or ZoneInfo("UTC")


def _grid(settings: Row, policy: Row, lo: datetime, hi: datetime) -> Generator[datetime]:
    """The starts in [lo, hi) the working hours allow, each working day counted from its own first minute. The
    endpoint's `hours` cut the host's day, and what is left of it is the day."""
    length = timedelta(minutes=policy["minutes"])
    step = timedelta(minutes=policy["step"] or min(STEP, policy["minutes"]))
    # Read two days wider, so a working day `lo` or `hi` falls in keeps its real first and last minute.
    around = timedelta(days=2)
    days = cast("list[Span]", cal._working(settings, lo - around, hi + around))
    if policy["hours"]:
        week = policy["hours"]
        window = {
            "time_zone": week["time_zone"],
            "work_starts": week["starts"],
            "work_ends": week["ends"],
            "work_days": ",".join(week["days"]),
        }
        open_days = cast("list[Span]", cal._working(window, lo - around, hi + around))
        days = [(max(a, x), min(b, y)) for a, b in days for x, y in open_days if max(a, x) < min(b, y)]
    for opens, closes in days:
        at = opens
        if at < lo:
            at += step * -(-(lo - at) // step)
        while at < hi and at + length <= closes:
            yield at
            at += step


def _booked(c: Any, hosts: list[Row], lo: datetime, *, but: str = "") -> dict[str, list[Row]]:
    """Each host's live bookings on every endpoint from `lo` on, with their own buffer. `but`: a booking being moved."""
    out: dict[str, list[Row]] = {h["ref"]: [] for h in hosts}
    for row in c.execute(
        "SELECT b.host, b.start_at, b.end_at, json_extract(e.policy,'$.buffer') AS buffer FROM availability_bookings b "
        f"JOIN availability_endpoints e ON e.id=b.endpoint_id WHERE b.status IN {_LIVE_SQL} AND b.end_at>? AND b.id<>? "
        "AND b.host IN (SELECT value FROM json_each(?))",
        (cal._z(lo), but, encode(list(out))),
    ):
        out[row["host"]].append(
            {
                "start": cal._instant(row["start_at"], "start"),
                "end": cal._instant(row["end_at"], "end"),
                "buffer": timedelta(minutes=int(row["buffer"] or 0)),
            }
        )
    return out


def _clear(view: View, policy: Row, booked: list[Row], start: datetime) -> bool:
    """Whether the host is free at `start`: no busy time within this endpoint's buffer, and no live booking within the
    wider of the two endpoints' buffers."""
    if view.busy is None:
        return False
    end, room = start + timedelta(minutes=policy["minutes"]), timedelta(minutes=policy["buffer"])
    if any(a < end + room and start - room < b for a, b in view.busy):
        return False
    return not any(
        other["start"] < end + max(room, other["buffer"]) and start - max(room, other["buffer"]) < other["end"]
        for other in booked
    )


def _open_slots(c: Any, ep: Row, views: list[View], lo: datetime, hi: datetime, most: int) -> list[Row]:
    """The pooled starts in [lo, hi) at least one readable host has free, within the notice and the horizon."""
    policy, now = ep["policy"], _now()
    lo = max(lo, now + timedelta(minutes=policy["min_notice_minutes"]))
    hi = min(hi, now + timedelta(days=policy["days_ahead"]))
    booked = _booked(c, [v.host for v in views], now - timedelta(days=1))
    found: set[datetime] = set()
    for view in views:
        for at in _grid(view.settings, policy, lo, hi):
            if at not in found and _clear(view, policy, booked[view.host["ref"]], at):
                found.add(at)
    length = timedelta(minutes=policy["minutes"])
    return [{"start": cal._z(at), "end": cal._z(at + length)} for at in sorted(found)[:most]]


def _chosen(hosts: list[Row], ref: str | None) -> str:
    """The host a caller asked for by `human:<id>` or by id alone, out of those it may book; '' for no one host."""
    if not ref:
        return ""
    found = next((str(h["ref"]) for h in hosts if ref in (h["ref"], h["id"])), "")
    if not found:
        raise Problem("validation", "host is not one of this endpoint's hosts", 422)
    return found


def _only(views: list[View], host: str) -> list[View]:
    """The one host asked for, out of a read of them all: the kept views are every host's, whoever asked."""
    return [view for view in views if not host or view.host["ref"] == host]


class _Refusal(Problem):
    """A refusal with what the caller does next (`slots`, `booking`) beside `error`, where a booking page reads it."""

    def __init__(self, code: str, detail: str, **beside: object) -> None:
        super().__init__(code, detail, 409)
        self.payload = {"error": {"code": code, "detail": detail, "retryable": False}, **beside}


def _next_open(store: Any, ep: Row, hosts: list[Row], host: str, near: datetime, most: int) -> list[Row]:
    """The next open slots from a time on, of one host or of them all; none when no calendar could be read."""
    try:
        views = _only(_views(store, ep, hosts), host)
        with store.read() as c:
            return _open_slots(c, ep, views, near, near + timedelta(days=60), most)
    except Problem as unread:
        log.warning("no other slots could be offered: %s", unread.code)
        return []


def _taken(store: Any, ep: Row, hosts: list[Row], near: datetime, host: str = "") -> Problem:
    """409 with the next open slots from the asked time on."""
    slots = _next_open(store, ep, hosts, host, near, NEXT_SLOTS)
    return _Refusal("slot_taken", "That time was just taken; pick another", slots=slots)


@router.get(
    PATH + "/{slug}/slots",
    **api_v2(
        "Availability",
        "listAvailabilitySlots",
        "The open slots of an endpoint's hosts together, in UTC, at most 14 days and 1000 slots from `from` "
        "(YYYY-MM-DD; default now); `host` keeps one host's",
        AvailabilitySlots,
        security=[{"bearer": []}, {"serviceKey": []}, {"cookie": []}],
    ),
)
def read_slots(
    request: Request,
    deps: Injected,
    slug: str,
    start: Annotated[str, Query(alias="from", max_length=40)] = "",
    days: Annotated[int, Query(ge=1, le=14)] = 7,
    host: Annotated[str, Query(max_length=320)] = "",
) -> Row:
    store: Any = deps.store
    with store.read() as c:
        ep, hosts = _door(c, deps.auth, request.state.identity, slug)
    views = _only(_views(store, ep, hosts), _chosen(hosts, host))
    lo = cal._instant(start, "from") if start else _now()
    hi = lo + timedelta(days=days)
    if len(start.strip()) == 10:
        # A day is the hosts' own day: from where it starts first to where it ends last, so nobody's is cut short.
        zones = [_zone_of(view.settings) for view in views]
        first, last = lo.date(), hi.date()
        lo = min(datetime.combine(first, time(), zone) for zone in zones)
        hi = max(datetime.combine(last, time(), zone) for zone in zones)
    with store.read() as c:
        slots = _open_slots(c, ep, views, lo, hi, SLOTS_MAX)
    shown: Row = {
        "slug": ep["slug"],
        "title": _plain_title(ep),
        "minutes": ep["policy"]["minutes"],
        "questions": ep["policy"]["questions"],
    }
    if not ep["public"]:
        shown["hosts"] = [view.host["name"] for view in views]
    return {
        "endpoint": shown,
        "slots": slots,
        "generated_at": cal._z(_now()),
        "partial": any(view.busy is None for view in views),
    }


# ----------------------------------------------------------------------------- one booking
def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _event_id(booking_id: str) -> str:
    return "tav" + _hash(booking_id)[:32]


def _fingerprint(booking_id: str) -> str:
    return "availability:" + booking_id


def _booking(c: Any, booking_id: str) -> Row:
    row = c.execute("SELECT * FROM availability_bookings WHERE id=?", (booking_id,)).fetchone()
    if row is None:
        raise Problem("not_found", "There is no such booking", 404)
    return dict(row)


def _on_endpoint(c: Any, ep: Row, booking_id: str) -> Row:
    row = _booking(c, booking_id)
    if row["endpoint_id"] != ep["id"]:
        raise Problem("not_found", "There is no such booking", 404)
    return row


def _endpoint_of(c: Any, row: Row) -> Row:
    return _endpoint(c.execute("SELECT * FROM availability_endpoints WHERE id=?", (row["endpoint_id"],)).fetchone())


def _move(c: Any, actor: str, booking_id: str, was: str | tuple[str, ...], to: str, **fields: object) -> bool:
    """Change a booking's status if it is still `was`. Answers whether this call made the change; only then does the
    caller tell anyone."""
    before = (was,) if isinstance(was, str) else was
    columns: Row = {"status": to, "updated_at": H.now(), **fields}
    done = c.execute(
        f"UPDATE availability_bookings SET {','.join(k + '=?' for k in columns)} "
        f"WHERE id=? AND status IN ({','.join('?' * len(before))})",
        (*columns.values(), booking_id, *before),
    ).rowcount
    if done:
        # Its reason stays on the booking: it can be a guest's own words, and the audit log has more readers.
        H.event(c, actor, "availability.booking." + to, booking_id, {})
        _forget_views(c)
        if to in ("slot_taken", "calendar_failed"):
            _refund(c, booking_id)
    return bool(done)


def _refund(c: Any, booking_id: str) -> None:
    """Give the booker back what a booking that failed on Tico's side took of their own limits. The endpoint's keeps
    it: that one bounds the calls to Google."""
    limits.release_action(c, booking_id, only=("availability.book_email", "availability.book_ip"))


def _publish(c: Any, name: str, booking_id: str, actor: str) -> None:
    """Tell the outgoing webhooks and the automations, in the caller's write; never raises. The booker's address and
    answers go only to who may read the endpoint's bookings (webhooks.view_for)."""
    if H.NO_TRIGGERS.get():
        return

    def data() -> Row:
        row = _booking(c, booking_id)
        out: Row = {
            "id": row["id"],
            "endpoint": _endpoint_of(c, row)["slug"],
            "status": row["status"],
            "start": row["start_at"],
            "end": row["end_at"],
            "host_name": H.person_name(c, row["host"]),
            "booker": {"email": row["booker_email"], "name": row["booker_name"]},
            "answers": json.loads(row["answers"]),
            "context": json.loads(row["context"]),
        }
        if row["replaces"]:
            out["replaces"] = row["replaces"]
        if row["meet_url"]:
            out["meet_url"] = row["meet_url"]
        return out

    def hears(rule: Mapping[str, Any]) -> bool:
        kind, _, ident = str(rule.get("owner_id") or "").partition(":")
        reader = "human:" + ident if kind == "person" else kind + ":" + ident
        return kind != "group" and webhooks.view_for(c, reader, name, booking_id, {}, {}) is not None

    try:
        if webhooks.listening(c):
            webhooks.publish(c, name, booking_id, data(), actor)
        from backend import automations as _automations

        automations: Any = _automations
        automations.on_event(c, name, booking_id, data, actor, access=hears)
    except Exception:  # noqa: BLE001 - logged: a listener's problem never undoes the booking
        log.warning("booking event %s was not sent", name, exc_info=True)


def _answer(c: Any, row: Row) -> Row:
    out: Row = {"id": row["id"], "status": row["status"]}
    if row["status"] in LIVE:
        out |= {"start": row["start_at"], "end": row["end_at"]}
    if row["status"] == "confirmed":
        out |= {"host": {"name": H.person_name(c, row["host"])}, "meet_url": row["meet_url"] or None}
    return out


def _reply(store: Any, response: Response, booking_id: str, *, token: str = "", **more: object) -> Row:
    """A booking as it stands, as an answer: 202 while someone or something still has to finish it."""
    with store.read() as c:
        row = _booking(c, booking_id)
        shown = _answer(c, row)
    if row["status"] == "calendar_failed":
        raise Problem(
            "calendar_failed",
            "The calendar did not take this booking; its owner has been asked to look",
            503,
            extra={"booking": shown},
        )
    if row["status"] in ("evaluating", "held", "writing"):
        response.status_code = 202
    if token and row["status"] in LIVE:
        shown["manage_token"] = token
    return {"booking": shown, **more}


# ----------------------------------------------------------------------------- what a booking asks for
def _clean_answers(policy: Row, given: Mapping[str, str]) -> dict[str, str]:
    answers = {key: str(value).strip() for key, value in given.items()}
    if answers.pop("_hp", ""):
        # A field people never see was filled in: a script sent this.
        raise Problem("validation", "This booking could not be accepted", 422)
    questions = {q["id"]: q for q in policy["questions"]}
    unknown = sorted(set(answers) - set(questions))
    if unknown:
        raise Problem("validation", f"answers.{unknown[0][:40]} is not a question of this endpoint", 422)
    for name, question in questions.items():
        value = answers.get(name, "")
        if not value:
            answers.pop(name, None)
            if question["required"]:
                raise Problem("validation", f"answers.{name} is required", 422)
        elif question["choices"] and value not in question["choices"]:
            raise Problem("validation", f"answers.{name} is not one of its choices", 422)
        elif len(value) > question["max"]:
            raise Problem("validation", f"answers.{name} is at most {question['max']} characters", 422)
    return answers


@dataclass(frozen=True)
class Ask:
    """A booking request, checked: what the claim writes."""

    request_id: str
    start: datetime
    email: str
    name: str
    zone: str
    answers: dict[str, str]
    context: str
    ip: str
    host: str
    guests: list[str]
    manage_url: str

    def same_as(self, row: Row) -> bool:
        return (
            row["start_at"] == cal._z(self.start)
            and row["booker_email"] == self.email
            and json.loads(row["answers"]) == self.answers
            and json.loads(row["guests"]) == self.guests
            and self.host in ("", row["host"])
        )


def _ask(body: BookingCreate, policy: Row, hosts: list[Row]) -> Ask:
    email = body.booker.email.strip().lower()
    if not EMAIL.fullmatch(email):
        raise Problem("validation", "booker.email is not an email address", 422)
    name = " ".join(body.booker.name.split())
    if not name:
        raise Problem("validation", "booker.name is required", 422)
    guests = list(dict.fromkeys(guest.strip().lower() for guest in body.guests))
    if not all(EMAIL.fullmatch(guest) for guest in guests):
        raise Problem("validation", "guests holds something that is not an email address", 422)
    context = encode(body.context)
    if len(context.encode()) > CONTEXT_BYTES:
        raise Problem("validation", "context is at most 4 KB", 422)
    return Ask(
        request_id=body.request_id,
        start=_start(body.start),
        email=email,
        name=name,
        # Kept only to be shown, so a name this server does not know is dropped, never the booking.
        zone=body.booker.time_zone if cal._zone(body.booker.time_zone) else "",
        answers=_clean_answers(policy, body.answers),
        context=context,
        ip=body.client.ip.strip() if body.client else "",
        host=_chosen(hosts, body.host),
        guests=[guest for guest in guests if guest != email],
        manage_url=_page_url(body.manage_url or "", "manage_url is the https address of the caller's own page"),
    )


def _start(value: str) -> datetime:
    at = cast(datetime, cal._instant(value, "start"))
    if len(value.strip()) == 10:
        raise Problem("validation", "start is a time, not a day", 422)
    return at


def _offered(ep: Row, views: list[View], start: datetime) -> bool:
    """Whether any host's working hours have this start, taken or not."""
    within = _now() + timedelta(days=ep["policy"]["days_ahead"])
    one = timedelta(seconds=1)
    return start < within and any(start in _grid(v.settings, ep["policy"], start, start + one) for v in views)


def _guest_allowed(c: Any, store: Any, who: Any, ep: Row, email: str, *, booker: bool) -> None:
    """A public endpoint is booked by people outside; on a private one a bot invites as it may anywhere else, and so it
    does a teammate a booker brings along."""
    found = c.execute("SELECT id FROM humans WHERE lower(email)=?", (email,)).fetchone()
    if ep["public"]:
        if found and booker:
            raise Problem("validation", "This person is on the team; book them on the calendar instead", 422)
        if not found:
            return
    if who.role != "bot":
        return
    if found:
        allowed, reason = reach.may_book(c, who.actor, "human:" + found["id"])
        if not allowed:
            raise Problem("book_rule", reason, 403)
    elif store.settings.block_external_invites:
        raise Problem("external_attendee", "A bot may invite only people on the company roster", 403)


def _company_allows(c: Any) -> None:
    refused = cal._company_writes(c)
    if refused is not None:
        raise refused


# ----------------------------------------------------------------------------- the claim
@dataclass(frozen=True)
class Free:
    """A host free for the asked start, as the claim found them."""

    view: View
    recent: int
    """their bookings on this endpoint confirmed in the last 7 days"""


def _free(c: Any, ep: Row, views: list[View], start: datetime, *, but: str = "", first: str = "") -> list[Free]:
    """The hosts who can take this start, the one to ask first leading: `first`, then whoever has the fewest bookings in
    the last week, then the endpoint's own order."""
    if start < _now() + timedelta(minutes=ep["policy"]["min_notice_minutes"]):
        return []
    booked = _booked(c, [v.host for v in views], start - timedelta(days=2), but=but)
    recent = {
        str(row["host"]): int(row["n"])
        for row in c.execute(
            "SELECT host, COUNT(*) AS n FROM availability_bookings WHERE endpoint_id=? AND status='confirmed' "
            "AND created_at>? GROUP BY host",
            (ep["id"], H.shift(H.now(), days=-7)),
        )
    }
    out = [
        Free(v, recent.get(v.host["ref"], 0))
        for v in views
        if _clear(v, ep["policy"], booked[v.host["ref"]], start)
        and start in _grid(v.settings, ep["policy"], start, start + timedelta(seconds=1))
    ]
    out.sort(key=lambda f: (f.view.host["ref"] != first, f.recent, ep["hosts"].index(f.view.host["ref"])))
    return out


def _limit(c: Any, action_id: str, wants: Mapping[str, str]) -> None:
    taken = limits.take(c, action_id, wants)
    if isinstance(taken, limits.Limited):
        wait = max(1, (taken.readmit_at - limits.clock_ms() + 999) // 1000)
        raise Problem("limited", taken.words(), 429, retryable=True, extra={"retry_after": wait})


class _NoHost(Exception):
    """Nobody is free at the asked time: the claim wrote nothing."""


def _insert(c: Any, actor: str, row: Row) -> Row:
    now = H.now()
    row = {**row, "status": "evaluating", "created_at": now, "updated_at": now}
    try:
        c.execute(
            f"INSERT INTO availability_bookings({','.join(row)}) VALUES({','.join('?' * len(row))})",
            tuple(row.values()),
        )
    except sqlite3.IntegrityError:
        raise _NoHost from None
    H.event(c, actor, "availability.booking.evaluating", row["id"], {"endpoint": row["endpoint_id"]})
    _forget_views(c)
    return _booking(c, row["id"])


def _holds(c: Any, ep: Row, email: str, *, but: str = "") -> list[Row]:
    """The upcoming bookings this address holds on the endpoint, soonest first. `but`: a booking being moved."""
    rows = c.execute(
        "SELECT id,start_at,end_at,replaces FROM availability_bookings WHERE endpoint_id=? AND booker_email=? "
        # One that moved to another host is over for its booker, though its old event is still to be taken down.
        f"AND status IN {_LIVE_SQL} AND end_at>? AND id<>? AND NOT EXISTS (SELECT 1 FROM availability_bookings r "
        f"WHERE r.replaces=availability_bookings.id AND r.{_REACHED_SQL}) ORDER BY start_at, id",
        (ep["id"], email, cal._z(_now()), but),
    )
    return [dict(row) for row in rows]


def _already(held: Row) -> _Refusal:
    return _Refusal(
        "already_booked",
        "This person already has a booking here; move or cancel that one",
        booking={"id": held["id"], "start": held["start_at"]},
    )


def _apart(held: list[Row], start: datetime, end: datetime) -> None:
    """Refuse a time that overlaps one the booker holds: another host may be free then, the booker is not."""
    for row in held:
        if row["start_at"] < cal._z(end) and cal._z(start) < row["end_at"]:
            raise _already(row)


def _claim(c: Any, who: Any, ep: Row, views: list[View], ask: Ask, token: str) -> tuple[Row, list[Free]]:
    """Take the slot in one write, for the host who leads: (the booking, every host free for it). A second send of
    `request_id` is the first one's booking, with nobody left to choose."""
    prior = c.execute(
        "SELECT * FROM availability_bookings WHERE endpoint_id=? AND caller=? AND request_id=?",
        (ep["id"], who.actor, ask.request_id),
    ).fetchone()
    if prior is not None:
        if not ask.same_as(dict(prior)):
            raise Problem("idempotency_conflict", "This request_id was used for a different booking", 409)
        return dict(prior), []
    held = _holds(c, ep, ask.email)
    ids = {row["id"] for row in held}
    # A booking on its way to a new time is one booking, though both its times are held.
    if sum(row["replaces"] not in ids for row in held) >= ep["policy"]["per_person"]:
        raise _already(held[0])
    _apart(held, ask.start, ask.start + timedelta(minutes=ep["policy"]["minutes"]))
    booking_id = "bk_" + secrets.token_urlsafe(12)
    wants = {
        "endpoint:" + ep["id"]: "availability.book",
        "email:" + _hash(ask.email): "availability.book_email",
    }
    if ask.ip:
        wants["ip:" + _hash(ask.ip)] = "availability.book_ip"
    _limit(c, booking_id, wants)
    free = _free(c, ep, [v for v in views if v.host["email"] != ask.email], ask.start)
    if not free:
        raise _NoHost
    return (
        _insert(
            c,
            who.actor,
            {
                "id": booking_id,
                "endpoint_id": ep["id"],
                "host": free[0].view.host["ref"],
                "start_at": cal._z(ask.start),
                "end_at": cal._z(ask.start + timedelta(minutes=ep["policy"]["minutes"])),
                "booker_email": ask.email,
                "booker_name": ask.name,
                "booker_tz": ask.zone,
                "answers": encode(ask.answers),
                "caller": who.actor,
                "request_id": ask.request_id,
                "manage_hash": _hash(token),
                "context": ask.context,
                "guests": encode(ask.guests),
                "manage_url": ask.manage_url,
            },
        ),
        free,
    )


# ----------------------------------------------------------------------------- the live check
def _without(busy: list[Span], own: Span | None) -> list[Span]:
    """Busy times without the part the moved booking's own event fills. Google joins events that touch, so the part is
    cut out rather than looked up."""
    if own is None:
        return busy
    out: list[Span] = []
    for a, b in busy:
        if b <= own[0] or own[1] <= a:
            out.append((a, b))
            continue
        out += [(x, y) for x, y in ((a, own[0]), (own[1], b)) if x < y]
    return out


def _span(row: Row) -> Span:
    return cal._instant(row["start_at"], "start"), cal._instant(row["end_at"], "end")


def _live(store: Any, ep: Row, row: Row, refs: list[str]) -> dict[str, State]:
    """Each host's calendar read live, after the claim, side by side: whatever was put on it since the slots were
    read."""
    start, end = _span(row)
    room = timedelta(minutes=ep["policy"]["buffer"])

    def read(ref: str) -> State:
        with store.read() as c:
            host = cal._person(c, H.actor_id(ref))
            if host is None or host["home"] != "google":
                return "unreadable"
            moved = _moved_from(c, row)
            view = _view(c, host, start - room, end + room)
        if view.busy is None:
            return "unreadable"
        busy = _without(view.busy, _span(moved) if moved and moved["host"] == ref else None)
        return "busy" if any(a < end + room and start - room < b for a, b in busy) else "free"

    with ThreadPoolExecutor(max_workers=min(8, len(refs)), thread_name_prefix="availability") as pool:
        return dict(zip(refs, pool.map(read, refs), strict=True))


def _moved_from(c: Any, row: Row) -> Row | None:
    """The confirmed booking this one takes the place of, while it still stands."""
    if not row["replaces"]:
        return None
    old = _booking(c, row["replaces"])
    return old if old["status"] == "confirmed" else None


# ----------------------------------------------------------------------------- the booker's check
_POOLS: weakref.WeakKeyDictionary[Any, Any] = weakref.WeakKeyDictionary()
_POOLS_LOCK = threading.Lock()


def _calls_for(store: Any) -> Any:
    """This check's own slots and breaker, apart from every other Decide caller's."""
    with _POOLS_LOCK:
        pool = _POOLS.get(store)
        if pool is None:
            pool = _POOLS[store] = Calls(GATE_CALLS, "availability gate")
        return pool


def _typed(ep: Row, name: str, answers: Mapping[str, str]) -> str:
    """What the booker typed, as lines."""
    labels = {q["id"]: q["label"] for q in ep["policy"]["questions"]}
    return "\n".join(["Name: " + name, *(f"{labels.get(key, key)}: {value}" for key, value in answers.items())])


def _outside(typed: str, room: int) -> str:
    """The booker's words, fenced, cut to TYPED_MAX and to `room` characters as the call sends them: it escapes a letter
    outside ASCII to 6 or 12, and a call too long is refused, which would let a long form past the rules."""
    text = typed[:TYPED_MAX]
    while text and (size := J.chars(screening._fenced(text))) > room:
        text = text[: len(text) * max(room, 0) // size]
    return str(screening._fenced(text))


def _rule_lines(rules: str) -> list[str]:
    """The rules one by one: a line each, or a sentence each when they are written as one paragraph."""
    lines = [line.strip().lstrip("-*• ").strip() for line in rules.splitlines()]
    lines = [line for line in lines if line]
    if len(lines) == 1:
        lines = re.split(r"(?<=[.!?;])\s+", lines[0])
    return lines[:RULES_MAX]


def _gate(store: Any, primary: Any, ep: Row, row: Row, free: list[Free], busy: list[View]) -> Row:
    """What the endpoint's rules say of this booking: allow, warn, hold or decline, the host they send it to, free then
    or `busy`, and the rule that decided. The model is asked only when there are rules or a pattern matched; any failure
    to ask it is a warn, marked unchecked."""
    answers = json.loads(row["answers"])
    typed = _typed(ep, row["booker_name"], answers)
    patterns = cast("list[str]", screening.pattern_kinds(typed))
    if not ep["rules"] and not patterns:
        return dict(NO_VERDICT)
    suspect = {**NO_VERDICT, "verdict": "warn", "reason": "pattern: " + patterns[0] if patterns else ""}
    start, _ = _span(row)
    recent = {f.view.host["ref"]: f.recent for f in free}
    hosts = {f"host_{n}": view for n, view in enumerate([*(f.view for f in free), *busy], 1)}
    rules = {f"rule_{n}": text for n, text in enumerate(_rule_lines(ep["rules"]), 1)}
    try:
        chosen = J.load_set(SET)
        questions: Row = dict(chosen["questions"])
        if not ep["public"]:
            del questions["spam"], questions["injection"]
        if rules:
            questions["reason"] = J.with_options(questions["reason"], rules)
        else:
            del questions["reason"]
        if rules and len(hosts) > 1:
            names = {key: view.host["name"] for key, view in hosts.items()}
            questions["preferred_host"] = J.with_options(questions["preferred_host"], names)
        else:
            del questions["preferred_host"]
        state: Row = {
            "endpoint_title": _plain_title(ep),
            "rules": ep["rules"],
            "public": bool(ep["public"]),
            "slot_start_utc": row["start_at"],
            "hosts": [
                {
                    "option": key,
                    "name": view.host["name"],
                    "free": view.host["ref"] in recent,
                    "local_start": start.astimezone(_zone_of(view.settings)).strftime("%A %Y-%m-%d %H:%M"),
                    "time_zone": view.settings["time_zone"],
                    "bookings_last_7_days": recent.get(view.host["ref"]),
                }
                for key, view in hosts.items()
            ],
            "booker": {"email_domain": row["booker_email"].rpartition("@")[2], "answers": ""},
        }
        state["booker"]["answers"] = _outside(typed, J.MAX_STATE_CHARS - J.chars(state))
        result, error = _model(store, primary, state, questions)
        if error:
            return {**suspect, "error": error}
        found = J.check_answers(result["answers"], questions)
        at = chosen["thresholds"]
        verdict, sure = J.choice(found, "decision")
        picked = hosts.get(J.choice(found, "preferred_host")[0]) if "preferred_host" in found else None
        reason = rules.get(J.choice(found, "reason")[0], "") if rules else ""
        scores = {"decision": round(sure, 4)}
        scores |= {name: round(J.noul(found, name), 4) for name in ("spam", "injection") if name in found}
        unsafe = [name for name in ("spam", "injection") if scores.get(name, 0.0) >= at["unsafe"]]
        if unsafe:
            verdict, reason = "decline", unsafe[0]
        elif verdict == "decline" and sure < at["decline"]:
            verdict = "hold"  # turning somebody away on a guess costs more than asking a person
        elif verdict == "allow" and patterns:
            verdict, reason = "warn", suspect["reason"]
    except (J.JudgeError, KeyError, TypeError, ValueError) as bad:
        return {**suspect, "error": str(getattr(bad, "code", "") or "shape")}
    host = picked.host["ref"] if picked else ""
    return {"verdict": verdict, "host": host, "reason": reason, "scores": scores, "checked": True, "error": ""}


def _model(store: Any, primary: Any, state: Row, questions: Row) -> tuple[Any, str]:
    """One Decide call in GATE_SECONDS: (its result, '') or (None, why it did not answer)."""
    action_id = "decide.availability:" + uuid.uuid4().hex
    with store.read() as c:
        if judge.over_spend_cap(c, store.settings) is not None:
            return None, "spend_cap"
        engine = judge.server_engine(store, c, primary)
    if engine is None:
        return None, "unconfigured"
    with store.transaction() as c:
        if isinstance(limits.take(c, action_id, {"company": "decide.availability"}), limits.Limited):
            return None, "limited"
    calls = _calls_for(store)
    refused, probe = calls.admit()
    if refused:
        error, box = str(refused), {}
    else:
        box = cast(Row, {})

        def work() -> None:
            try:
                with J.within(GATE_SECONDS):
                    box["result"] = engine(state, questions, SET_LABEL)
            except J.JudgeError as failed:
                box["error"] = str(failed.code)
            except Exception as failed:  # noqa: BLE001 - the check fails open, whatever the engine raised
                log.warning("the booking check failed: %s", type(failed).__name__)
                box["error"] = "error"
            finally:
                calls.slots.release()

        worker = threading.Thread(target=work, name="availability-gate", daemon=True)
        worker.start()
        worker.join(GATE_SECONDS)
        if worker.is_alive():
            calls.done(False, probe)
            error = "timeout"
        else:
            error = str(box.get("error") or ("" if isinstance(box.get("result"), dict) else "shape"))
            calls.done(None if error in NEUTRAL else not error, probe)
    result = None if error else box["result"]
    with store.transaction() as c:
        if error in REFUSED:
            limits.release_action(c, action_id)  # never sent, so it takes no room
        else:
            detail = judge.audit_detail(result) if result is not None else {"error": error}
            H.event(c, H.TICO_ACTOR, "judge.call", SET_LABEL, {"label": SET_LABEL, **detail})
    return result, error


# ----------------------------------------------------------------------------- what the check decides
def _hold_until(ep: Row, row: Row) -> str:
    now, (start, _) = _now(), _span(row)
    notice = start - timedelta(minutes=ep["policy"]["min_notice_minutes"])
    return cal._z(min(start, max(notice, now + HOLD_FLOOR), now + HOLD))


def _quoted(text: str) -> str:
    """Outside words as a quote in a task, where they cannot pass for Tico's own."""
    return "\n".join("> " + line for line in text.splitlines())


def _ask_owner(c: Any, ep: Row, row: Row, title: str, lines: list[str]) -> None:
    """A task for the endpoint's owner about one booking, named on the booking. Never undoes the booking's change."""
    try:
        body = "\n\n".join(
            [
                *lines,
                _quoted(
                    f"{row['booker_email']}, {row['start_at']}\n"
                    + _typed(ep, row["booker_name"], json.loads(row["answers"]))
                ),
            ]
        )
        task = H.task_create(c, H.TICO_ACTOR, title, body, ep["owner"], None, deduplicate=False, lint=False)
        c.execute("UPDATE availability_bookings SET task_id=? WHERE id=?", (task["id"], row["id"]))
    except (H.Refused, Problem) as refused:
        log.warning("no task was filed for booking %s: %s", row["id"], refused)


def _close_task(c: Any, row: Row, note: str) -> None:
    task = H.task(c, row["task_id"]) if row["task_id"] else None
    if not task or task["status"] != "open":
        return
    try:
        H.task_close(c, H.TICO_ACTOR, task["id"], note)
    except (H.Refused, Problem) as refused:
        log.warning("the task of booking %s stayed open: %s", row["id"], refused)


def _seat(c: Any, ep: Row, row: Row, wanted: str, free: list[Free], live: Mapping[str, State]) -> str:
    """Who takes the booking: the host the rules asked for, else the one who holds it, else another who was free, the
    first whose calendar is open now and whose time no other booking took since the claim. '' when nobody is."""
    views = {f.view.host["ref"]: f.view for f in free}
    start, _ = _span(row)
    booked = _booked(c, [v.host for v in views.values()], start - timedelta(days=2), but=row["replaces"] or "")
    for ref in dict.fromkeys([wanted, row["host"], *views]):
        if live.get(ref) != "free":
            continue
        # The claim already keeps its own host's time; anybody else's is checked here, in the write that takes it.
        if ref == row["host"] or _clear(
            View(views[ref].host, views[ref].settings, []), ep["policy"], booked[ref], start
        ):
            return ref
    return ""


def _settle(c: Any, ep: Row, row: Row, verdict: Row, free: list[Free], live: Mapping[str, State]) -> str:
    """Move an `evaluating` booking on, from its check and the live calendars, to the host who takes it. Answers the
    status it took, '' when another thread moved it first, or `unreadable` when no calendar that answered is free and
    one did not answer, with nothing changed."""
    actor = H.TICO_ACTOR
    word, why = verdict["verdict"], str(verdict["reason"])
    seat = "" if word == "decline" else _seat(c, ep, row, verdict["host"], free, live)
    if word != "decline" and not seat and "unreadable" in live.values():
        return "unreadable"
    kept = encode(verdict)
    if verdict["error"]:
        H.event(c, actor, "availability.unchecked", row["id"], {"reason": verdict["error"]})
    if word == "hold" and seat:
        room = limits.take(c, row["id"] + ":hold", {"endpoint:" + ep["id"]: "availability.hold"})
        if isinstance(room, limits.Limited):
            word, why = "decline", "hold_cap"
    if word == "decline":
        if not _move(c, actor, row["id"], "evaluating", "declined", verdict=kept, reason=why):
            return ""
        _publish(c, "booking.declined", row["id"], row["caller"])
        return "declined"
    if not seat:
        moved = _move(c, actor, row["id"], "evaluating", "slot_taken", verdict=kept, reason="calendar")
        return "slot_taken" if moved else ""
    if word == "hold":
        until = _hold_until(ep, row)
        if not _move(c, actor, row["id"], "evaluating", "held", host=seat, verdict=kept, reason=why, hold_until=until):
            return ""
        _ask_owner(
            c,
            ep,
            row,
            f"Approve or decline a booking on {_plain_title(ep)}",
            [
                f"The endpoint's rules ask for a person here{': ' + why if why else ''}. The time is kept until {until}; "
                "after that the booking is declined.",
                f"Approve: `tico availability approve {ep['slug']} {row['id']}`  \n"
                f"Decline: `tico availability decline {ep['slug']} {row['id']}`",
            ],
        )
        _publish(c, "booking.created", row["id"], row["caller"])
        return "held"
    return "writing" if _move(c, actor, row["id"], "evaluating", "writing", host=seat, verdict=kept) else ""


# ----------------------------------------------------------------------------- the Google event
def _guests(row: Row, host: Row) -> list[str]:
    """Who else a booking invites, but for the host it went to: they are on it already."""
    return [guest for guest in json.loads(row["guests"]) if guest != host["email"]]


def _event_fields(ep: Row, row: Row, host: Row) -> Row:
    answers = json.loads(row["answers"])
    labels = {q["id"]: q["label"] for q in ep["policy"]["questions"]}
    notes = "\n".join(f"{labels.get(key, key)}: {value}" for key, value in answers.items())
    if row["manage_url"]:
        # The calendar keeps 8000 characters of notes: long answers are cut before the link is.
        notes = f"{notes[:7000]}\n\nReschedule or cancel: {row['manage_url']}".strip()
    return {
        "title": ep["title"].replace("{name}", row["booker_name"]),
        "start": row["start_at"],
        "end": row["end_at"],
        "notes": notes or None,
        "attendees": [
            {"email": host["email"], "response": "accepted"},
            *({"email": email} for email in (row["booker_email"], *_guests(row, host))),
        ],
        "add_meet": ep["policy"]["add_meet"],
        "actor": row["caller"],
        "request": _fingerprint(row["id"]),
        **({"bot": H.actor_id(row["caller"])} if H.is_bot(row["caller"]) else {}),
    }


def _ours(c: Any, host: Row, row: Row) -> Row | None:
    """The event this booking already made on Google, or None."""
    try:
        found = cast("Row | None", gcal.own_event(c, host["email"], host["email"], _event_id(row["id"])))
    except Problem as missing:
        if missing.code in GONE:
            return None
        raise
    return found if found is not None and found.get("tico_request") == _fingerprint(row["id"]) else None


def _put(c: Any, ep: Row, row: Row, host: Row, moved: Row | None) -> tuple[str, Row]:
    """Make this booking's event, or move the one it replaces when the host stays: (`created` or `changed`, the event).
    An event a lost answer already made is found by its id and taken as this booking's."""
    email = host["email"]
    if moved is not None and moved["host"] == row["host"] and moved["google_event_id"]:
        fields: Row = {"start": row["start_at"], "end": row["end_at"], "actor": row["caller"]}
        try:
            return "changed", gcal.patch(c, email, email, moved["google_event_id"], fields, send_updates="all")
        except Problem as refused:
            if refused.code not in GONE:
                raise
    event_id = _event_id(row["id"])
    try:
        occ = cast(
            Row, gcal.insert(c, email, email, _event_fields(ep, row, host), send_updates="all", event_id=event_id)
        )
    except Problem as refused:
        if refused.status != 409 and refused.code != "conflict":
            raise
        found = _ours(c, host, row)
        if found is None:
            raise
        occ = found

    def again(event: Row) -> Row:
        # Google has taken the event and invited the guest: not reading it back costs the Meet link, never the booking.
        try:
            return cast("Row | None", gcal.own_event(c, email, email, event_id)) or event
        except Problem as unread:
            log.warning("a booking's Meet link could not be read: %s", unread.code)
            return event

    if ep["policy"]["add_meet"]:
        occ = connectors.wait_for_meet(occ, lambda event: event.get("meeting_url"), again, tries=MEET_TRIES)
    return "created", occ


def _guest_link(occ: Row) -> str:
    """The event's Meet link as a guest opens it: without `authuser`, which is the host's own address."""
    link = urllib.parse.urlsplit(str(occ.get("meeting_url") or ""))
    query = [(key, value) for key, value in urllib.parse.parse_qsl(link.query) if key != "authuser"]
    return link._replace(query=urllib.parse.urlencode(query)).geturl()


def _own_id(occ: Row) -> str:
    """The id Google has the event under."""
    return str(occ.get("event_id") or "") or str(occ.get("occurrence_id") or "").rpartition(":")[2]


def _record(c: Any, row: Row, host: Row, action: str, occ: Row) -> None:
    """Tell the calendar's own records of a write: its watcher, its audit and its events."""
    bot = H.actor_id(row["caller"]) if H.is_bot(row["caller"]) else None
    cal._record_google(
        c, SimpleNamespace(actor=row["caller"]), {"actor": row["caller"]}, action, occ, host["email"], bot
    )


def _write(store: Any, booking_id: str, *, last: bool = False) -> None:
    """Put a `writing` booking on its host's calendar and confirm it. Google refusing it ends it as `calendar_failed`;
    Google not answering leaves it for the sweep, whose one more try is the `last`."""
    with store.read() as c:
        row = _booking(c, booking_id)
        if row["status"] != "writing":
            return
        ep, moved = _endpoint_of(c, row), _moved_from(c, row)
        host = cal._person(c, H.actor_id(row["host"]))
        try:
            if host is None:
                raise Problem("not_found", "The host has left the team", 404)
            action, occ = _put(c, ep, row, host, moved)
        except Problem as refused:
            failed, retryable = refused.code, refused.retryable
        except Exception as broken:  # noqa: BLE001 - a lost answer: the sweep looks for the event by its id
            log.warning("a booking's calendar write was interrupted: %s", type(broken).__name__)
            failed, retryable = "interrupted", True
        else:
            failed, retryable = "", False
    if failed:
        if last or not retryable:
            with store.transaction(notify=True) as c:
                _fail(c, ep, row, failed)
        return
    with store.transaction(notify=True) as c:
        done = _move(
            c,
            row["caller"],
            booking_id,
            "writing",
            "confirmed",
            google_event_id=_own_id(occ),
            meet_url=_guest_link(occ),
            reason="",
        )
        if not done:
            return
        if moved is not None and action == "changed":
            _move(c, row["caller"], moved["id"], "confirmed", "rescheduled", reason="")
        _record(c, row, host, action, occ)
        name = "booking.rescheduled" if row["replaces"] else "booking.confirmed" if row["decided_by"] else None
        _publish(c, name or "booking.created", booking_id, row["caller"])
    if moved is not None and action == "created":
        _retire(store, moved["id"])


def _fail(c: Any, ep: Row, row: Row, reason: str) -> None:
    if not _move(c, H.TICO_ACTOR, row["id"], "writing", "calendar_failed", reason=reason):
        return
    _ask_owner(
        c,
        ep,
        row,
        f"A booking on {_plain_title(ep)} did not reach the calendar",
        [
            f"Google Calendar did not take it ({reason}), so nobody has been invited and its time is open again. Check "
            "the host's Google connection, then try again or get in touch with the booker.",
            f"Try again: `tico availability retry {ep['slug']} {row['id']}`",
        ],
    )


def _delete_event(store: Any, row: Row) -> Row | None:
    """Take a booking's event off Google (one already gone is fine); its host, or None when the host has left."""
    with store.read() as c:
        host = cast("Row | None", cal._person(c, H.actor_id(row["host"])))
        if host is None:
            return None
        try:
            gcal.delete(c, host["email"], host["email"], row["google_event_id"], send_updates="all")
        except Problem as refused:
            if refused.code not in GONE:
                raise
    return host


def _deleted(row: Row, host: Row) -> Row:
    """A deleted event as `_record_google` reads one."""
    event_id = row["google_event_id"]
    return {"event_id": event_id, "occurrence_id": f"google:{host['email']}:{event_id}", "end": row["end_at"]}


def _retire(store: Any, booking_id: str) -> None:
    """Take down the old host's event of a booking that moved to another host. It stays `confirmed` until that is done,
    so the sweep tries again when Google does not answer; a refusal goes to the endpoint's owner."""
    with store.read() as c:
        row = _booking(c, booking_id)
        ep = _endpoint_of(c, row)
    if row["status"] != "confirmed":
        return
    host, refusal = None, ""
    try:
        host = _delete_event(store, row)
    except Problem as refused:
        if refused.retryable:
            with store.transaction() as c:
                c.execute("UPDATE availability_bookings SET updated_at=? WHERE id=?", (H.now(), booking_id))
            return
        refusal = refused.code
    with store.transaction(notify=True) as c:
        if not _move(c, row["caller"], booking_id, "confirmed", "rescheduled", reason=refusal):
            return
        if host is not None:
            _record(c, row, host, "cancelled", _deleted(row, host))
        elif refusal:
            _ask_owner(
                c,
                ep,
                row,
                f"Remove a moved booking from {H.person_name(c, row['host'])}'s calendar",
                [f"The booking moved to another host, but Google refused to delete the old event ({refusal})."],
            )


# ----------------------------------------------------------------------------- booking, moving, cancelling
NO_KEY = "Not needed: `request_id` makes a repeated call the same booking, and the header is ignored."
NO_KEY_CHANGE = "Not needed: the booking's own status makes a repeated call harmless, and the header is ignored."
DOOR = [{"bearer": []}, {"serviceKey": []}, {"cookie": []}]


def _release(store: Any, row: Row, why: str) -> bool:
    """Give a claim back, so the same request may be sent again. Answers whether it was still this request's."""
    with store.transaction() as c:
        gone = c.execute("DELETE FROM availability_bookings WHERE id=? AND status='evaluating'", (row["id"],)).rowcount
        if gone:
            H.event(c, H.TICO_ACTOR, "availability.booking." + why, row["id"], {})
            _refund(c, row["id"])
            _forget_views(c)
    return bool(gone)


def _elsewhere(store: Any, ep: Row, hosts: list[Row], row: Row, verdict: Row, busy: list[View]) -> None:
    """Refuse a time whose free hosts are not the one the rules send this booking to, with that host's open slots and
    the claim given back. A host with none left is passed over, so nobody is turned away for want of them."""
    host = next((view.host for view in busy if view.host["ref"] == verdict["host"]), None)
    if host is None or verdict["verdict"] == "decline":
        return
    slots = _next_open(store, ep, hosts, host["ref"], _now(), SLOTS_MAX)
    if slots and _release(store, row, "host_mismatch"):
        said = f"Based on your details, this call is best with {host['name']}. Here are their open times."
        beside = {"message": said, "host": {"id": host["ref"], "name": host["name"]}, "slots": slots}
        raise Problem("host_mismatch", said, 409, extra=beside)


def _apply(store: Any, ep: Row, row: Row, verdict: Row, free: list[Free], live: Mapping[str, State]) -> None:
    """Settle a claim and write it; 503, with the claim given back, when the calendars would not say."""
    with store.transaction(notify=True) as c:
        settled = _settle(c, ep, row, verdict, free, live)
    if settled == "unreadable":
        _release(store, row, "unreadable")
        raise Problem(
            "availability_unavailable", "The host's calendar could not be read; try again shortly", 503, retryable=True
        )
    _write(store, row["id"])


@router.post(
    PATH + "/{slug}/book",
    **api_v2(
        "Availability",
        "bookAvailability",
        "Book an open slot for someone. 200 is confirmed or declined, 202 is held for the endpoint's owner or still "
        "being written; a taken time is 409 `slot_taken` with the next open `slots`, and one whose free hosts are not "
        "the one the rules pick is 409 `host_mismatch` with that `host` and their open `slots` in `error`",
        AvailabilityBookingResult,
        security=DOOR,
        idempotency=NO_KEY,
    ),
)
def book(request: Request, response: Response, deps: Injected, slug: str, body: BookingCreate) -> Row:
    store: Any = deps.store
    who = request.state.identity
    with store.read() as c:
        ep, hosts = _door(c, deps.auth, who, slug)
        ask = _ask(body, ep["policy"], hosts)
        _company_allows(c)
        for email in (ask.email, *ask.guests):
            _guest_allowed(c, store, who, ep, email, booker=email == ask.email)
        sent = c.execute(
            "SELECT 1 FROM availability_bookings WHERE endpoint_id=? AND caller=? AND request_id=?",
            (ep["id"], who.actor, ask.request_id),
        ).fetchone()
    # A repeated request is answered from its booking, whatever the calendars say now.
    views = [] if sent else _only(_views(store, ep, hosts), ask.host)
    if not sent and not _offered(ep, views, ask.start):
        raise Problem("validation", "start is not one of this endpoint's slots", 422)
    token = "tav_mt_" + secrets.token_urlsafe(24)
    try:
        row, free = store.write(who, lambda c: _claim(c, who, ep, views, ask, token))
    except _NoHost:
        raise _taken(store, ep, hosts, ask.start, ask.host) from None
    if free:
        primary = getattr(request.app.state, "judge", None)
        refs = [f.view.host["ref"] for f in free]
        busy = [v for v in views if v.busy is not None and v.host["ref"] not in refs and v.host["email"] != ask.email]
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="availability") as pool:
            calendars = pool.submit(_live, store, ep, row, refs)
            verdict = _gate(store, primary, ep, row, free, busy)
            live = calendars.result()
        _elsewhere(store, ep, hosts, row, verdict, busy)
        _apply(store, ep, row, verdict, free, live)
    with store.read() as c:
        status = _booking(c, row["id"])["status"]
    if status == "slot_taken":
        raise _taken(store, ep, hosts, ask.start, ask.host)
    return _reply(store, response, row["id"], token=token if free else "", created=bool(free))


def _may_change(c: Any, auth: Any, who: Any, ep: Row, row: Row, token: str) -> None:
    """The booker by their token, or whoever made or manages the booking. A wrong token is refused whoever sends it:
    a site sends its visitor's."""
    if token:
        allowed = hmac.compare_digest(_hash(token), row["manage_hash"])
    else:
        allowed = who.actor == row["caller"] or _manages(c, auth, who, ep)
    if not allowed:
        raise Problem("forbidden", "This booking is changed with its manage_token, or by whoever made it", 403)


def _not_live(c: Any, row: Row) -> Problem:
    """409 for a booking that is over, with the one it moved to when there is one."""
    after = c.execute(
        f"SELECT id,start_at FROM availability_bookings WHERE replaces=? AND status IN {_LIVE_SQL} LIMIT 1",
        (row["id"],),
    ).fetchone()
    # One that moved to another host stays `confirmed` until its old event is gone.
    status = "rescheduled" if row["status"] == "confirmed" and _replaced(c, row["id"]) else str(row["status"])
    extra = {"booking": {"id": after["id"], "start": after["start_at"]}} if after else {"status": status}
    return Problem("booking_changed", f"This booking is {status.replace('_', ' ')}", 409, extra=extra)


def _not_cancelling(c: Any, booking_id: str) -> None:
    """Refuse while a cancel is deleting this booking's event: a move would hand that event to the new booking."""
    row = _booking(c, booking_id)
    since = H.shift(H.now(), seconds=-WRITING_SECONDS)
    if row["status"] == "confirmed" and row["reason"] == CANCELLING and row["updated_at"] > since:
        raise Problem("busy", "This booking is being cancelled; try again in a moment", 409, retryable=True)


def _still_movable(c: Any, old_id: str) -> None:
    """Refuse a failed move's second try once the booking it moves is over, or has moved or is moving another way."""
    old = _booking(c, old_id)
    moving = f"SELECT 1 FROM availability_bookings WHERE replaces=? AND status IN {_LIVE_SQL}"
    if old["status"] != "confirmed" or c.execute(moving, (old_id,)).fetchone() or _replaced(c, old_id):
        raise _not_live(c, old)
    _not_cancelling(c, old_id)


def _claim_cancel(c: Any, booking_id: str) -> str:
    """Keep a confirmed booking's event for the cancel about to delete it, so no move takes it over meanwhile. It stays
    `confirmed` until the event is gone, and the claim lapses after WRITING_SECONDS if the request stops. Answers when
    it was claimed, which tells this claim from a later one, or '' when the booking is over already."""
    row = _booking(c, booking_id)
    if row["status"] != "confirmed":
        return ""
    _not_cancelling(c, booking_id)
    if _replaced(c, booking_id):
        raise _not_live(c, row)
    moving = f"SELECT 1 FROM availability_bookings WHERE replaces=? AND status IN {_LIVE_SQL}"
    if c.execute(moving, (booking_id,)).fetchone():
        raise Problem("busy", "This booking is being moved; try again in a moment", 409, retryable=True)
    claimed_at = str(H.now())
    c.execute(
        "UPDATE availability_bookings SET reason=?, updated_at=? WHERE id=?", (CANCELLING, claimed_at, booking_id)
    )
    return claimed_at


def _drop_cancel(store: Any, booking_id: str, claimed_at: str) -> None:
    """Give one cancel's claim back, never a later one's: the booking stands and may be moved or cancelled again."""
    with store.transaction() as c:
        c.execute(
            "UPDATE availability_bookings SET reason='' WHERE id=? AND status='confirmed' AND reason=? AND updated_at=?",
            (booking_id, CANCELLING, claimed_at),
        )


def _lapse_cancel(store: Any, booking_id: str) -> None:
    """Clear the claim of a cancel whose request stopped."""
    with store.read() as c:
        row = _booking(c, booking_id)
    if row["updated_at"] <= H.shift(H.now(), seconds=-WRITING_SECONDS):
        _drop_cancel(store, booking_id, row["updated_at"])


def _not_held(row: Row) -> Problem:
    said = row["status"].replace("_", " ")
    return Problem("not_held", f"This booking is {said}, so there is nothing to decide", 409)


def _claim_move(c: Any, who: Any, ep: Row, views: list[View], old_id: str, start: datetime) -> tuple[Row, list[Free]]:
    """Claim the new time of a confirmed booking: (the new booking, every host free for it, the same one first). The old
    one keeps its time until the new one is on the calendar."""
    old = _booking(c, old_id)
    after = c.execute(
        f"SELECT * FROM availability_bookings WHERE replaces=? AND status IN {_LIVE_SQL} LIMIT 1", (old_id,)
    ).fetchone()
    if after is not None and after["start_at"] == cal._z(start):
        return dict(after), []
    if old["status"] != "confirmed" or after is not None or _replaced(c, old_id):
        raise _not_live(c, old)
    _not_cancelling(c, old_id)
    if old["start_at"] == cal._z(start):
        return old, []
    if _span(old)[0] <= _now():
        raise Problem("booking_changed", "This booking has already started", 409, extra={"status": old["status"]})
    _apart(_holds(c, ep, old["booker_email"], but=old_id), start, start + timedelta(minutes=ep["policy"]["minutes"]))
    booking_id = "bk_" + secrets.token_urlsafe(12)
    _limit(c, booking_id, {"endpoint:" + ep["id"]: "availability.book"})
    open_views = [
        v if v.busy is None or v.host["ref"] != old["host"] else View(v.host, v.settings, _without(v.busy, _span(old)))
        for v in views
        if v.host["email"] != old["booker_email"]
    ]
    free = _free(c, ep, open_views, start, but=old_id, first=old["host"])
    if not free:
        raise _NoHost
    kept = ("booker_email", "booker_name", "booker_tz", "answers", "caller", "manage_hash", "context", "verdict")
    kept += ("guests", "manage_url")
    row = {
        **{key: old[key] for key in kept},
        "id": booking_id,
        "endpoint_id": ep["id"],
        "host": free[0].view.host["ref"],
        "start_at": cal._z(start),
        "end_at": cal._z(start + timedelta(minutes=ep["policy"]["minutes"])),
        "request_id": "move:" + booking_id,
        "replaces": old_id,
    }
    return _insert(c, who.actor, row), free


def _became(c: Any, booking_id: str) -> str | None:
    """The booking this one is now, after every move that reached the calendar; None when it never moved."""
    sql = f"SELECT id FROM availability_bookings WHERE replaces=? AND {_REACHED_SQL}"
    latest = None
    while after := c.execute(sql, (latest or booking_id,)).fetchone():
        latest = str(after["id"])
    return latest


@router.get(
    PATH + "/{slug}/bookings/{booking_id}",
    **api_v2(
        "Availability",
        "getAvailabilityBooking",
        "One booking, for whoever made it and who manages the endpoint, by its id or the `request_id` it was made with",
        AvailabilityBookingRead,
        security=DOOR,
    ),
)
def read_booking(request: Request, deps: Injected, slug: str, booking_id: str) -> Row:
    store: Any = deps.store
    who = request.state.identity
    with store.read() as c:
        ep, _ = _door(c, deps.auth, who, slug, archived=True)
        # Two callers may use one request_id: a booking's own id comes first, then the asker's own booking.
        found = c.execute(
            "SELECT * FROM availability_bookings WHERE endpoint_id=? AND (id=? OR request_id=?) "
            "ORDER BY id=? DESC, caller=? DESC LIMIT 1",
            (ep["id"], booking_id, booking_id, booking_id, who.actor),
        ).fetchone()
        if found is None:
            raise Problem("not_found", "There is no such booking", 404)
        row = dict(found)
        _may_change(c, deps.auth, who, ep, row, "")
        after = _became(c, row["id"])
        host = cal._person(c, H.actor_id(row["host"])) if row["google_event_id"] else None
        return {
            "booking": {
                "id": row["id"],
                # One that moved to another host stays `confirmed` until its old event is gone.
                "status": "rescheduled" if after and row["status"] == "confirmed" else row["status"],
                "start": row["start_at"],
                "end": row["end_at"],
                "host_id": row["host"] if row["google_event_id"] else None,
                "host_name": H.person_name(c, row["host"]) if row["google_event_id"] else None,
                "meet_url": row["meet_url"] or None,
                "guests": _guests(row, host) if host else json.loads(row["guests"]),
                "manage_url": row["manage_url"] or None,
                "replaced_by": after,
            }
        }


@router.patch(
    PATH + "/{slug}/bookings/{booking_id}",
    **api_v2(
        "Availability",
        "rescheduleAvailabilityBooking",
        "Move a confirmed booking to another open slot, as a new booking that replaces it and keeps its `manage_token`",
        AvailabilityBookingResult,
        security=DOOR,
        idempotency=NO_KEY_CHANGE,
    ),
)
def move_booking(
    request: Request, response: Response, deps: Injected, slug: str, booking_id: str, body: BookingMove
) -> Row:
    store: Any = deps.store
    who = request.state.identity
    start = _start(body.start)
    with store.read() as c:
        ep, hosts = _door(c, deps.auth, who, slug)
        old = _on_endpoint(c, ep, booking_id)
        _may_change(c, deps.auth, who, ep, old, body.manage_token)
        _company_allows(c)
    views = _views(store, ep, hosts) if old["status"] == "confirmed" else []
    if views and not _offered(ep, views, start) and old["start_at"] != cal._z(start):
        raise Problem("validation", "start is not one of this endpoint's slots", 422)
    try:
        row, free = store.write(who, lambda c: _claim_move(c, who, ep, views, booking_id, start))
    except _NoHost:
        raise _taken(store, ep, hosts, start) from None
    if free:
        live = _live(store, ep, row, [f.view.host["ref"] for f in free])
        # The rules were read when they booked, and the host who has them keeps them while free.
        passed = {**NO_VERDICT, **json.loads(row["verdict"]), "verdict": "allow", "host": "", "error": ""}
        _apply(store, ep, row, passed, free, live)
    with store.read() as c:
        status = _booking(c, row["id"])["status"]
    if status == "slot_taken":
        raise _taken(store, ep, hosts, start)
    more = {"replaces": booking_id} if row["id"] != booking_id else {}
    return _reply(store, response, row["id"], **more)


@router.delete(
    PATH + "/{slug}/bookings/{booking_id}",
    **api_v2(
        "Availability",
        "cancelAvailabilityBooking",
        "Cancel a booking and take its event off the calendar, telling its guests",
        AvailabilityBookingResult,
        security=DOOR,
        idempotency=NO_KEY_CHANGE,
    ),
)
def cancel_booking(
    request: Request, deps: Injected, slug: str, booking_id: str, body: BookingCancel | None = None
) -> Row:
    store: Any = deps.store
    who = request.state.identity
    given = body or BookingCancel()
    with store.read() as c:
        # A guest can still call off a meeting after the endpoint stops taking new ones.
        ep, _ = _door(c, deps.auth, who, slug, archived=True)
        row = _on_endpoint(c, ep, booking_id)
        _may_change(c, deps.auth, who, ep, row, given.manage_token)
        if row["status"] == "confirmed":
            _company_allows(c)
    if row["status"] == "writing":
        raise Problem("busy", "This booking is being put on the calendar; try again in a moment", 409, retryable=True)
    host, claimed_at = None, ""
    if row["status"] == "confirmed":
        claimed_at = store.write(who, lambda c: _claim_cancel(c, booking_id))
    if claimed_at:
        try:
            host = _delete_event(store, row)
        except Exception:
            _drop_cancel(store, booking_id, claimed_at)
            raise

    def work(c: Any) -> Row:
        held = _booking(c, booking_id)
        if held["status"] == "confirmed" and (held["reason"], held["updated_at"]) != (CANCELLING, claimed_at):
            # This request took so long that its claim lapsed: whoever has the booking now decides.
            raise Problem("busy", "This booking changed meanwhile; try again in a moment", 409, retryable=True)
        stands = ("evaluating", "held", "calendar_failed") if row["status"] != "confirmed" else "confirmed"
        if _move(c, who.actor, booking_id, stands, "cancelled", reason=given.reason.strip()):
            _close_task(c, row, "The booking was cancelled.")
            if host is not None:
                _record(c, row, host, "cancelled", _deleted(row, host))
            _publish(c, "booking.cancelled", booking_id, who.actor)
        now = _booking(c, booking_id)
        if now["status"] != "cancelled":
            raise _not_live(c, now)
        return {"booking": _answer(c, now)}

    return store.write(who, work)


# ----------------------------------------------------------------------------- the owner's side
@router.get(
    PATH + "/{slug}/bookings",
    **api_v2(
        "Availability",
        "listAvailabilityBookings",
        "An endpoint's bookings, newest first, for its owner, the admins and a `bookings` service key it lists; "
        "`before` is the last page's `next`, and `from` and `to` keep those on the calendar between two times",
        AvailabilityBookingList,
        security=DOOR,
    ),
)
def list_bookings(
    request: Request,
    deps: Injected,
    slug: str,
    status: Annotated[str, Query(max_length=40)] = "",
    before: Annotated[str, Query(max_length=40)] = "",
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    starts_after: Annotated[str, Query(alias="from", max_length=40)] = "",
    starts_before: Annotated[str, Query(alias="to", max_length=40)] = "",
) -> Row:
    store: Any = deps.store
    who = request.state.identity
    lo = cal._z(cal._instant(starts_after, "from")) if starts_after else ""
    hi = cal._z(cal._instant(starts_before, "to")) if starts_before else ""
    out: list[Row] = []
    with store.read() as c:
        ep = _by_slug(c, slug, archived=True)
        reads = who.role == "service" and who.scope == "bookings" and who.actor in ep["callers"]
        if not reads and not _manages(c, deps.auth, who, ep):
            raise _unknown()
        size = 0
        rows = c.execute(
            "SELECT * FROM availability_bookings WHERE endpoint_id=? AND (?='' OR status=?) AND (?='' OR created_at<?) "
            "AND (?='' OR end_at>?) AND (?='' OR start_at<?) ORDER BY created_at DESC LIMIT ?",
            (ep["id"], status, status, before, before, lo, lo, hi, hi, limit + 1),
        ).fetchall()
        for row in rows:
            shown = {
                "id": row["id"],
                "status": row["status"],
                "start": row["start_at"],
                "end": row["end_at"],
                "host": {"id": row["host"], "name": H.person_name(c, row["host"])},
                "booker": {
                    "email": row["booker_email"],
                    "name": row["booker_name"],
                    "time_zone": row["booker_tz"],
                },
                "answers": json.loads(row["answers"]),
                "caller": row["caller"],
                "context": json.loads(row["context"]),
                "verdict": json.loads(row["verdict"]),
                "meet_url": row["meet_url"] or None,
                "event_id": row["google_event_id"] or None,
                **{key: row[key] for key in ("replaces", "reason", "task_id", "hold_until", "decided_by")},
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }
            size += len(encode(shown))
            if out and (len(out) >= limit or size > LIST_BYTES):
                return {"bookings": out, "next": out[-1]["created_at"]}
            out.append(shown)
    return {"bookings": out, "next": None}


def _managed(c: Any, auth: Any, who: Any, slug: str) -> Row:
    """The endpoint for who decides on its bookings; 404 for everyone else, as at the door."""
    ep = _by_slug(c, slug, archived=True)
    if not _manages(c, auth, who, ep):
        raise _unknown()
    return ep


@router.post(
    PATH + "/{slug}/bookings/{booking_id}/approve",
    **api_v2(
        "Availability",
        "approveAvailabilityBooking",
        "Approve a held booking (the endpoint's owner and admins): it goes on the calendar if the host is still free",
        AvailabilityBookingResult,
        idempotency=NO_KEY_CHANGE,
    ),
)
def approve_booking(request: Request, response: Response, deps: Injected, slug: str, booking_id: str) -> Row:
    store: Any = deps.store
    who = request.state.identity
    with store.read() as c:
        ep = _managed(c, deps.auth, who, slug)
        row = _on_endpoint(c, ep, booking_id)
        _company_allows(c)
        if row["status"] != "held":
            raise _not_held(row)
    state = _live(store, ep, row, [row["host"]])[row["host"]]
    if state == "unreadable":
        raise Problem(
            "availability_unavailable", "The host's calendar could not be read; try again shortly", 503, retryable=True
        )

    def work(c: Any) -> None:
        now = _booking(c, booking_id)
        if now["status"] == "held" and now["hold_until"] <= cal._z(_now()):
            raise Problem("not_held", "This booking's hold has run out", 409)
        to, reason = ("slot_taken", "calendar") if state == "busy" else ("writing", now["reason"])
        if not _move(c, who.actor, booking_id, "held", to, decided_by=who.actor, reason=reason):
            raise _not_held(now)
        _close_task(c, now, "Approved." if state == "free" else "The host is no longer free then.")

    store.write(who, work)
    if state == "busy":
        raise Problem("slot_taken", "The host is no longer free then; the booking was let go", 409)
    _write(store, booking_id)
    return _reply(store, response, booking_id)


@router.post(
    PATH + "/{slug}/bookings/{booking_id}/decline",
    **api_v2(
        "Availability",
        "declineAvailabilityBooking",
        "Decline a held booking (the endpoint's owner and admins): its time opens again",
        AvailabilityBookingResult,
        idempotency=NO_KEY_CHANGE,
    ),
)
def decline_booking(
    request: Request, deps: Injected, slug: str, booking_id: str, body: BookingDecision | None = None
) -> Row:
    store: Any = deps.store
    who = request.state.identity
    reason = (body.reason.strip() if body else "") or "declined"

    def work(c: Any) -> Row:
        ep = _managed(c, deps.auth, who, slug)
        row = _on_endpoint(c, ep, booking_id)
        if not _move(c, who.actor, booking_id, "held", "declined", decided_by=who.actor, reason=reason):
            raise _not_held(row)
        _close_task(c, row, "Declined.")
        _publish(c, "booking.declined", booking_id, who.actor)
        return {"booking": _answer(c, _booking(c, booking_id))}

    return store.write(who, work)


@router.post(
    PATH + "/{slug}/bookings/{booking_id}/retry",
    **api_v2(
        "Availability",
        "retryAvailabilityBooking",
        "Try a booking the calendar refused again (the endpoint's owner and admins), if its time is still open",
        AvailabilityBookingResult,
        idempotency=NO_KEY_CHANGE,
    ),
)
def retry_booking(request: Request, response: Response, deps: Injected, slug: str, booking_id: str) -> Row:
    store: Any = deps.store
    who = request.state.identity
    with store.read() as c:
        ep = _managed(c, deps.auth, who, slug)
        row = _on_endpoint(c, ep, booking_id)
        _company_allows(c)
        if row["status"] != "calendar_failed":
            raise _not_live(c, row)
        host = cal._person(c, H.actor_id(row["host"]))
        made = _ours(c, host, row) is not None if host is not None else False
    start, end = _span(row)
    # The length it was booked with: the endpoint's may have changed since.
    policy = {**ep["policy"], "minutes": int((end - start).total_seconds() // 60)}
    # An event a lost answer left behind is this booking's own, so it does not make its host busy.
    state = "free" if made else _live(store, ep, row, [row["host"]])[row["host"]]
    if state == "unreadable":
        raise Problem(
            "availability_unavailable", "The host's calendar could not be read; try again shortly", 503, retryable=True
        )

    def work(c: Any) -> None:
        free = View(host, cal._settings_of(c, host), [])
        others = _booked(c, [host], start - timedelta(days=2), but=row["replaces"] or "")[host["ref"]]
        if state == "busy" or start <= _now() or not _clear(free, policy, others, start):
            raise Problem("slot_taken", "That time is no longer open", 409)
        _apart(_holds(c, ep, row["booker_email"], but=row["replaces"] or ""), start, end)
        if row["replaces"]:
            _still_movable(c, row["replaces"])
        if not _move(c, who.actor, booking_id, "calendar_failed", "writing"):
            raise _not_live(c, _booking(c, booking_id))
        _close_task(c, row, "Trying again.")

    store.write(who, work)
    _write(store, booking_id)
    return _reply(store, response, booking_id)


# ----------------------------------------------------------------------------- what happens without a request
def event_cancelled(c: Any, event_id: str, mailbox: str) -> None:
    """A Google event was cancelled or deleted (calendar_events.emit, in its write): the confirmed booking it was made
    for is cancelled with it. One that already moved to another host is only marked moved."""
    if not event_id:
        return
    row = c.execute(
        "SELECT b.* FROM availability_bookings b JOIN humans h ON b.host='human:'||h.id "
        "WHERE b.google_event_id=? AND b.status='confirmed' AND lower(h.email)=?",
        (event_id, mailbox.strip().lower()),
    ).fetchone()
    if row is None:
        return
    if _replaced(c, row["id"]):
        _move(c, H.TICO_ACTOR, row["id"], "confirmed", "rescheduled", reason="")
    elif _move(c, H.TICO_ACTOR, row["id"], "confirmed", "cancelled", reason="calendar"):
        _publish(c, "booking.cancelled", row["id"], H.TICO_ACTOR)


def _replaced(c: Any, booking_id: str) -> bool:
    """Whether a booking that took this one's place reached the calendar, whatever became of it since."""
    sql = f"SELECT 1 FROM availability_bookings WHERE replaces=? AND {_REACHED_SQL}"
    return c.execute(sql, (booking_id,)).fetchone() is not None


def _resume(store: Any, booking_id: str) -> None:
    """A booking whose request stopped before its check was done goes ahead, marked unchecked, once its host's calendar
    answers."""
    with store.read() as c:
        row = _booking(c, booking_id)
        ep = _endpoint_of(c, row)
    if row["status"] != "evaluating":
        return
    ref = row["host"]
    live = _live(store, ep, row, [ref])
    if live[ref] == "unreadable":
        if row["created_at"] > H.shift(H.now(), seconds=-UNREADABLE_SECONDS):
            # The sweep reads it again in EVALUATING_SECONDS, not at every pass.
            with store.transaction() as c:
                c.execute(
                    "UPDATE availability_bookings SET updated_at=? WHERE id=? AND status='evaluating'",
                    (H.now(), booking_id),
                )
            return
        with store.transaction(notify=True) as c:
            if _move(c, H.TICO_ACTOR, booking_id, "evaluating", "writing"):
                _fail(c, ep, row, "unreadable")
        return
    verdict = {**NO_VERDICT, "verdict": "warn", "error": "interrupted"}
    with store.transaction(notify=True) as c:
        _settle(c, ep, row, verdict, [], live)
    _write(store, booking_id)


def _expire(store: Any, booking_id: str) -> None:
    with store.transaction(notify=True) as c:
        row = _booking(c, booking_id)
        if _move(c, H.TICO_ACTOR, booking_id, "held", "declined", reason="expired"):
            _close_task(c, row, "Nobody answered in time, so the booking was declined.")
            _publish(c, "booking.declined", booking_id, H.TICO_ACTOR)


# Each reminder an endpoint asks for whose moment came while its booking stood and the setting was already saved. After
# an outage only the nearest one goes: a longer notice than one already given is no use.
_DUE_SQL = """
SELECT b.id, ch.name AS channel, min(m.value) AS minutes FROM availability_bookings b
JOIN availability_endpoints e ON e.id=b.endpoint_id
JOIN (SELECT 'email' AS name UNION ALL SELECT 'sms') ch
JOIN json_each(e.policy, '$.reminders.' || ch.name || '_minutes_before') m
WHERE b.status='confirmed' AND b.start_at>:now
AND strftime('%Y-%m-%dT%H:%M:%SZ', b.start_at, '-' || m.value || ' minutes')
  BETWEEN max(b.created_at, e.updated_at) AND :now
AND NOT EXISTS (SELECT 1 FROM availability_reminders r
  WHERE r.booking_id=b.id AND r.channel=ch.name AND r.minutes_before<=m.value)
GROUP BY b.id, ch.name ORDER BY b.start_at LIMIT 20"""


def _remind(store: Any, booking_id: str, *, channel: str, minutes: int) -> None:
    """Send one reminder of a booking that still stands. It is recorded in the same write, sent or not, so it never goes
    twice; one that cannot go is logged and not tried again."""
    with store.transaction(notify=True) as c:
        row = _booking(c, booking_id)
        if row["status"] != "confirmed" or row["reason"] == CANCELLING or _replaced(c, booking_id):
            return
        key = (booking_id, channel, minutes)
        c.execute(
            "INSERT INTO availability_reminders(booking_id,channel,minutes_before,created_at) VALUES(?,?,?,?)",
            (*key, H.now()),
        )
        c.execute("SAVEPOINT reminder")
        try:
            ep, host = _endpoint_of(c, row), cal._person(c, H.actor_id(row["host"]))
            phone = booking_reminders.typed_phone(ep["policy"]["questions"], json.loads(row["answers"]))
            reminder = booking_reminders.Reminder(
                *key,
                title=_plain_title(ep),
                start=_span(row)[0].astimezone(cal._zone(row["booker_tz"]) or _zone_of(cal._settings_of(c, host))),
                host=host,
                to=row["booker_email"] if channel == "email" else phone,
                meet_url=row["meet_url"],
                manage_url=row["manage_url"],
            )
            sent = booking_reminders.send(c, store, reminder)
        except Exception as refused:  # noqa: BLE001 - logged: the booking stands without its reminder
            c.execute("ROLLBACK TO reminder")
            log.warning("a reminder of booking %s was not sent: %s", booking_id, refused)
            sent = ""
        c.execute("RELEASE reminder")
        c.execute(
            "UPDATE availability_reminders SET sent_id=? WHERE booking_id=? AND channel=? AND minutes_before=?",
            (sent, *key),
        )


def sweep(store: Any, budget: Any = None) -> int:
    """Finish what a stopped request or an unanswered hold left, and send the reminders that are due, until the budget is
    spent. Answers how many bookings it looked at."""
    now = H.now()
    work: list[tuple[Callable[[Any, str], None], str]] = []
    with store.read() as c:
        for step, sql, cutoff in (
            (_expire, "status='held' AND hold_until<=?", cal._z(_now())),
            (_resume, "status='evaluating' AND updated_at<?", H.shift(now, seconds=-EVALUATING_SECONDS)),
            (
                lambda s, booking_id: _write(s, booking_id, last=True),
                "status='writing' AND updated_at<?",
                H.shift(now, seconds=-WRITING_SECONDS),
            ),
            (
                _lapse_cancel,
                f"status='confirmed' AND reason='{CANCELLING}' AND updated_at<=?",
                H.shift(now, seconds=-WRITING_SECONDS),
            ),
            (
                _retire,
                "status='confirmed' AND updated_at<? AND id IN "
                f"(SELECT replaces FROM availability_bookings WHERE replaces IS NOT NULL AND {_REACHED_SQL})",
                H.shift(now, seconds=-WRITING_SECONDS),
            ),
            (
                booking_reminders.withdraw,
                f"id IN ({booking_reminders.WAITING_SQL}) AND (status<>'confirmed' OR start_at<=? OR id IN "
                f"(SELECT replaces FROM availability_bookings WHERE replaces IS NOT NULL AND {_REACHED_SQL}))",
                cal._z(_now()),
            ),
        ):
            found = c.execute(
                f"SELECT id FROM availability_bookings WHERE {sql} ORDER BY updated_at LIMIT 20", (cutoff,)
            )
            work += [(step, row["id"]) for row in found]
        for due in c.execute(_DUE_SQL, {"now": cal._z(_now())}).fetchall():
            work.append((partial(_remind, channel=due["channel"], minutes=due["minutes"]), due["id"]))
    done = 0
    for step, booking_id in work:
        if not drains.left(budget):
            break
        try:
            step(store, booking_id)
        except Exception:  # noqa: BLE001 - logged: one booking's trouble never stops the others
            log.warning("booking %s could not be finished", booking_id, exc_info=True)
        done += 1
    return done
