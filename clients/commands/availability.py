"""Availability endpoints (docs/availability.md): the open slots of a pool of hosts, and booking one for somebody.

A bot lists, reads, books and cancels with the tools here, and sets the times of an endpoint that lists it. Making an
endpoint, changing the rest of it and deciding on the bookings it holds is a person's: those are commands of the shell
alone (`add_commands`, `run`)."""

import argparse
import json
import os
import uuid
from pathlib import Path
from urllib.parse import quote

from clients.cli_spec import Arg, Command, Group
from clients.commands._registry import tool
from clients.commands._schemas import _key, _s

SLUG = _s("The endpoint's slug, from tico_availability_list")
TIMES = ("minutes", "step", "hours", "buffer", "min_notice_minutes", "days_ahead")


def _path(slug, *rest):
    return "/".join(["availability", quote(str(slug), safe=""), *(quote(str(part), safe="") for part in rest)])


@tool(
    "tico_availability_list",
    "The availability endpoints you may book on: each one's slug, title, meeting length and the questions it asks.",
    {"after": _s("The last page's `next`")},
)
def availability_list(api, args):
    return api.get("availability", after=args.get("after"))


@tool(
    "tico_availability_slots",
    "The open times of an availability endpoint, in UTC, its hosts taken together. `partial` means one host's calendar "
    "could not be read, so none of that host's times are listed.",
    {
        "slug": SLUG,
        "from": _s("First day, YYYY-MM-DD, or an ISO-8601 time with zone. Default: now"),
        "days": {"type": "integer", "minimum": 1, "maximum": 14, "description": "How many days. Default 7"},
    },
    required=("slug",),
)
def availability_slots(api, args):
    return api.get(_path(args["slug"], "slots"), **{"from": args.get("from"), "days": args.get("days")})


@tool(
    "tico_availability_book",
    "Book one of an endpoint's open times for somebody; Google Calendar invites them. `confirmed` is on the calendar, "
    "`held` waits for a person, `declined` was turned away by the endpoint's rules. When the time was just taken, read "
    "the slots again.",
    {
        "slug": SLUG,
        "start": _s("The slot's `start`, as tico_availability_slots gave it"),
        "booker": {
            "type": "object",
            "description": "Who the meeting is for",
            "properties": {
                "email": _s("Their email address; the invitation goes there"),
                "name": _s("Their name"),
                "time_zone": _s("Their time zone, such as America/Chicago"),
            },
            "required": ["email", "name"],
        },
        "answers": {
            "type": "object",
            "description": "Answers to the endpoint's `questions`, by question id",
            "additionalProperties": {"type": "string"},
        },
    },
    required=("slug", "start", "booker"),
    writes=True,
)
def availability_book(api, args):
    key = _key(args)
    body = {
        # The same operation is the same booking, however often it is sent.
        "request_id": "tico-" + (key or uuid.uuid4().hex),
        "start": args["start"],
        "booker": args["booker"],
        "answers": args.get("answers") or {},
    }
    return api.post(_path(args["slug"], "book"), body, key=key)


@tool(
    "tico_availability_cancel",
    "Cancel a booking you made on an availability endpoint. Its event leaves the calendar and its guests are told.",
    {
        "slug": SLUG,
        "booking_id": _s("The booking's id, bk_..."),
        "reason": _s("Why, kept on the booking", maxLength=500),
    },
    required=("slug", "booking_id"),
    writes=True,
)
def availability_cancel(api, args):
    body = {"reason": args["reason"]} if args.get("reason") else {}
    return api.call("DELETE", _path(args["slug"], "bookings", args["booking_id"]), body, key=_key(args))


@tool(
    "tico_availability_set_times",
    "Change when an availability endpoint can be booked: its meeting length, starts, week, gaps, notice and how far ahead. "
    "Only what you give changes. For its owner, the admins and a bot it lists; nothing else of an endpoint is a bot's to "
    "change. tico_availability_list shows the times it has: as `times` to a bot, in `policy` to its owner and the admins.",
    {
        "slug": SLUG,
        "minutes": {"type": "integer", "minimum": 5, "maximum": 480, "description": "The meeting's length"},
        "step": {
            "type": ["integer", "null"],
            "minimum": 5,
            "maximum": 240,
            "description": "Minutes between starts; null ('' as a flag) is 15, or the length when shorter",
        },
        "hours": {
            "type": ["object", "null"],
            "description": "The week it is open, inside its hosts' own hours; null ('' as a flag) is their hours alone",
            "properties": {
                "days": {
                    "type": "array",
                    "items": {"type": "string", "enum": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]},
                },
                "starts": _s("HH:MM"),
                "ends": _s("HH:MM"),
                "time_zone": _s("Such as America/Chicago"),
            },
            "required": ["days", "starts", "ends", "time_zone"],
        },
        "buffer": {"type": "integer", "minimum": 0, "maximum": 240, "description": "Free minutes kept on both sides"},
        "min_notice_minutes": {"type": "integer", "minimum": 0, "maximum": 20160, "description": "The shortest notice"},
        "days_ahead": {"type": "integer", "minimum": 1, "maximum": 60, "description": "How far ahead one may book"},
    },
    required=("slug",),
    writes=True,
)
def availability_set_times(api, args):
    policy = {name: args[name] for name in TIMES if name in args}
    if not policy:
        raise ValueError(f"Give at least one of {', '.join(TIMES)}")
    return api.patch(_path(args["slug"]), {"policy": policy}, key=_key(args))


def _book(fields):
    """--email, --name and --time-zone are the booker; each --answer is question=value."""
    booker = {key: fields.pop(key, None) for key in ("email", "name", "time_zone")}
    answers = {}
    for pair in fields.pop("answer", None) or []:
        question, sep, value = pair.partition("=")
        if not sep:
            raise ValueError("--answer is question=value")
        answers[question] = value
    return {
        **fields,
        "booker": {k: v for k, v in booker.items() if v},
        **({"answers": answers} if answers else {}),
    }


def _step(given):
    return int(given) if given else ""


def _hours(given):
    """'mon,tue 09:00-17:00 America/Chicago' as the policy has it."""
    days, _, rest = given.strip().partition(" ")
    span, _, zone = rest.strip().partition(" ")
    starts, sep, ends = span.partition("-")
    if not sep or not zone.strip():
        raise ValueError("--hours is days, times and a zone: 'mon,tue,wed 09:00-17:00 America/Chicago'")
    return {"days": days.split(","), "starts": starts, "ends": ends, "time_zone": zone.strip()}


def _times(fields):
    """The flags with --step and --hours as the policy has them; '' takes one away."""
    out = {key: None if key in ("step", "hours") and value == "" else value for key, value in fields.items()}
    return {**out, "hours": _hours(out["hours"])} if out.get("hours") else out


AVAILABILITY = (
    Group("availability", "open times a site or a bot can book with your team (docs/availability.md)"),
    Command("availability list", "the endpoints you may book on", example="tico availability list"),
    Command(
        "availability slots",
        "an endpoint's open times, in UTC",
        args=(Arg("from", flag="--from"),),
        example="tico availability slots demo --from 2026-12-01 --days 3",
    ),
    Command(
        "availability book",
        "book an open time for somebody",
        args=(
            Arg("start", flag="--start"),
            Arg("email", flag="--email", into="booker", required=True),
            Arg("name", flag="--name", into="booker", required=True),
            Arg("time_zone", flag="--time-zone", into="booker"),
            Arg("answer", flag="--answer", action="append", metavar="QUESTION=VALUE", into="answers", part="answers"),
        ),
        convert=_book,
        example="tico availability book demo --start 2026-12-01T18:00:00Z --email sam@shop.example --name Sam "
        "--answer company='Example Shop'",
    ),
    Command(
        "availability cancel",
        "cancel a booking and tell its guests",
        args=(Arg("reason", flag="--reason"),),
        example="tico availability cancel demo bk_3f9a1c7e5b2d4860",
    ),
    Command(
        "availability set-times",
        "change when an endpoint can be booked (its owner, admins and the bots it lists)",
        args=(
            Arg("step", type=_step, metavar="MINUTES"),
            Arg("hours", type=str, metavar="DAYS HH:MM-HH:MM ZONE"),
            Arg("min_notice_minutes", flag="--notice", metavar="MINUTES"),
        ),
        convert=_times,
        example="tico availability set-times demo --notice 240 --hours 'mon,tue,wed 09:00-17:00 America/Chicago'",
    ),
)


def _endpoint_flags(parser, creating):
    parser.add_argument("slug", help="the endpoint's name in its address: a-z, 0-9 and -")
    parser.add_argument("--title", required=creating, help="the calendar event's title; {name} is the booker's name")
    parser.add_argument(
        "--host",
        action="append",
        required=creating,
        metavar="PERSON",
        help="who takes the meetings: human:<id> or an email, with Google Calendar connected; repeat for a pool",
    )
    parser.add_argument("--owner", metavar="PERSON", help="who decides on held bookings, as its hosts may; default you")
    public = parser.add_mutually_exclusive_group()
    public.add_argument(
        "--public",
        action="store_true",
        default=None,
        help="strangers book here: every bot may use it, hosts' names stay out of the slots, and spam is checked",
    )
    public.add_argument("--private", dest="public", action="store_false", help="only its callers (the default)")
    parser.add_argument(
        "--caller",
        action="append",
        metavar="CALLER",
        help="who may read and book: service:<key id> or bot:<slug> (a bookings key only lists the bookings); repeat for "
        "more. Replaces the whole list; '' alone empties it",
    )
    rules = parser.add_mutually_exclusive_group()
    rules.add_argument("--rules", help="plain English: who may book, what to hold or decline, which host takes what")
    rules.add_argument("--rules-file", metavar="FILE", help="the rules, from a file")
    parser.add_argument(
        "--booking-url",
        metavar="URL",
        help="the https page where guests book; everyone on the team can then copy it. '' takes it away",
    )
    parser.add_argument("--minutes", type=int, help="the meeting's length; default 15")
    parser.add_argument(
        "--step", type=_step, metavar="MINUTES", help="minutes between starts; '' is 15, or the length when shorter"
    )
    parser.add_argument(
        "--hours",
        metavar="DAYS HH:MM-HH:MM ZONE",
        help="the week it is open, inside its hosts' own hours: 'mon,tue,wed 09:00-17:00 America/Chicago'; '' is "
        "their hours alone",
    )
    parser.add_argument("--buffer", type=int, help="free minutes kept on both sides; default 15")
    parser.add_argument("--notice", type=int, metavar="MINUTES", help="the shortest notice; default 120")
    parser.add_argument("--days-ahead", type=int, help="how far ahead one may book; default 14")
    parser.add_argument("--per-person", type=int, metavar="N", help="upcoming bookings one email may hold; default 1")
    parser.add_argument("--meet", action=argparse.BooleanOptionalAction, help="make a Google Meet link; the default")
    parser.add_argument(
        "--questions-file", metavar="FILE", help="JSON: [{id, label, required, choices, max}], asked of the booker"
    )


def add_commands(group):
    """The commands with no tool, under `tico availability`."""
    create = group.add_parser("create", help="make an endpoint (owner and admins)")
    _endpoint_flags(create, True)
    create.set_defaults(fn="availability create")
    update = group.add_parser("update", help="change an endpoint; only what you give changes (owner and admins)")
    _endpoint_flags(update, False)
    archived = update.add_mutually_exclusive_group()
    archived.add_argument("--archive", dest="archived", action="store_true", default=None, help="stop taking bookings")
    archived.add_argument("--restore", dest="archived", action="store_false", help="take bookings again")
    update.set_defaults(fn="availability update")
    bookings = group.add_parser("bookings", help="an endpoint's bookings, newest first (its owner and admins)")
    bookings.add_argument("slug")
    bookings.add_argument("--status", help="confirmed, held, declined, calendar_failed, cancelled, ...")
    bookings.add_argument("--before", help="the last page's `next`")
    bookings.set_defaults(fn="availability bookings")
    for word, said in (
        ("approve", "put a held booking on the calendar (the endpoint's hosts and owner, and admins)"),
        ("decline", "decline a held booking (the endpoint's hosts and owner, and admins)"),
        ("retry", "try again a booking the calendar refused (the endpoint's owner and admins)"),
    ):
        one = group.add_parser(word, help=said)
        one.add_argument("slug")
        one.add_argument("booking_id")
        if word == "decline":
            one.add_argument("--reason", help="kept on the booking; the booker never sees it")
        one.set_defaults(fn="availability " + word)


def _endpoint_body(args):
    policy = {
        "minutes": args.minutes,
        "step": args.step,
        "hours": args.hours,
        "buffer": args.buffer,
        "min_notice_minutes": args.notice,
        "days_ahead": args.days_ahead,
        "per_person": args.per_person,
        "add_meet": args.meet,
        "questions": json.loads(Path(args.questions_file).read_text()) if args.questions_file else None,
    }
    policy = _times({key: value for key, value in policy.items() if value is not None})
    body = {
        "title": args.title,
        "hosts": args.host,
        "owner": args.owner,
        "public": args.public,
        "callers": None if args.caller is None else [caller for caller in args.caller if caller],
        "rules": Path(args.rules_file).read_text() if args.rules_file else args.rules,
        "booking_url": args.booking_url,
        "policy": policy or None,
        "archived": getattr(args, "archived", None),
    }
    return {key: value for key, value in body.items() if value is not None}


def run(client, args):
    """One of `add_commands`' commands."""
    key, word = os.environ.get("HUB_OPERATION_ID"), args.fn.partition(" ")[2]
    if word == "create":
        return client.post("availability", {"slug": args.slug, **_endpoint_body(args)}, key=key)
    if word == "update":
        return client.patch(_path(args.slug), _endpoint_body(args), key=key)
    if word == "bookings":
        return client.get(_path(args.slug, "bookings"), status=args.status, before=args.before)
    body = {"reason": args.reason} if getattr(args, "reason", None) else {}
    return client.post(_path(args.slug, "bookings", args.booking_id, word), body, key=key)


COMMANDS = frozenset("availability " + word for word in ("create", "update", "bookings", "approve", "decline", "retry"))
