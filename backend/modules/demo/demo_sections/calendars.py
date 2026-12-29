"""Calls › Calendar: the team's standing week, its hours, and the pages where guests book.

Every event repeats, so the week, month and list have something in them however long the demo stays open, and no row
is dated after the build's moment. They live on Tico calendars: nobody in the demo has Google connected, so the
booking pages are written as an admin left them while their hosts were, and their open times read as unavailable."""

from datetime import timedelta

from backend.modules.channels.calendar import availability, calendar_store
from backend.store import H, encode

ZONE = "America/Los_Angeles"
HOURS = {
    # person: (zone, starts, ends)
    "ana": (ZONE, "09:00", "17:00"),
    "ben": (ZONE, "08:00", "16:00"),
    "cara": ("America/New_York", "09:00", "17:00"),
    "eli": (ZONE, "10:00", "18:00"),
}
EVENTS = (
    # (whose calendar, title, weekday of the first one, starts, minutes, repeat, who else is on it)
    ("human:ana", "Team standup", 0, "09:15", 15, "every weekday", ("human:ben", "human:cara", "human:eli")),
    ("human:ana", "Weekly business review", 0, "10:00", 60, "weekly on mon", ("human:ben", "human:cara")),
    ("human:ana", "Focus time", 1, "13:00", 120, "weekly on tue,thu", ()),
    ("human:ana", "Ana and Cara", 2, "11:00", 30, "weekly on wed", ("human:cara",)),
    ("human:ana", "Interview: installer lead", 3, "10:30", 45, "weekly on thu", ("human:ben", "bot:recruiter")),
    ("human:ana", "Demo with Lakeside Hotel", 3, "15:30", 30, "every 2 weeks on thu", ("pat@lakeside.example",)),
    ("human:ana", "Plan next week", 4, "15:00", 45, "weekly on fri", ()),
    ("human:ben", "Warehouse walk", 1, "08:30", 45, "weekly on tue", ("bot:operations-manager",)),
    ("human:ben", "Supplier call", 2, "10:30", 60, "weekly on wed", ("bot:procurement-manager",)),
    ("human:ben", "Returns review", 4, "11:00", 30, "weekly on fri", ("bot:support-owner",)),
    ("human:cara", "Campaign planning", 0, "13:00", 60, "weekly on mon", ("bot:growth-manager",)),
    ("human:cara", "Shop partners call", 2, "10:45", 45, "weekly on wed", ("bot:sdr",)),
    ("human:cara", "Creator check-in", 3, "09:45", 30, "weekly on thu", ()),
    ("human:eli", "Firmware release review", 1, "11:00", 45, "weekly on tue", ("bot:firmware", "bot:qa-owner")),
    ("human:eli", "Build day", 3, "", 0, "weekly on thu", ()),
    ("bot:growth-manager", "Send the weekly numbers", 0, "08:30", 15, "weekly on mon", ()),
    ("bot:support-owner", "Review open tickets", 0, "14:00", 30, "every weekday", ()),
    ("bot:recruiter", "Screening calls", 2, "13:30", 60, "weekly on wed", ()),
)
PAGES = (
    # (slug, what the event is called, hosts, shared with every caller, minutes, rules, days or None, questions)
    (
        "acme-demo",
        "Acme demo with {name}",
        ("ana", "cara"),
        True,
        30,
        "Send hotels and towns to Ana.\nHold anyone who asks for a custom contract, and ask me first.\n"
        "Turn away people selling to us.",
        ["mon", "tue", "wed", "thu"],
        [
            {"id": "units", "label": "How many units?", "required": True, "choices": ["1-5", "6-19", "20+"]},
            {"id": "site", "label": "Where would they go?"},
        ],
    ),
    (
        "install-visit",
        "Install visit with {name}",
        ("ben", "eli"),
        True,
        60,
        "Towns need two weeks' notice.",
        None,
        [{"id": "address", "label": "Address of the install", "required": True}],
    ),
    ("ana", "Ana and {name}", ("ana",), False, 30, "", None, []),
    ("ben", "Ben and {name}", ("ben",), False, 30, "", None, []),
    ("cara", "Cara and {name}", ("cara",), False, 30, "", None, []),
)


def seed(b):
    for person, (zone, starts, ends) in HOURS.items():
        b.call(
            "PUT",
            f"calendar/settings/{person}",
            {"time_zone": zone, "work_starts": starts, "work_ends": ends, "work_days": "mon,tue,wed,thu,fri"},
        )
    # Two weeks back, so this week and the one before are full whatever day the demo starts.
    first = b.now.date() - timedelta(days=b.now.weekday() + 14)
    b.at(days=6)
    b.write(lambda c: [_event(c, first, *row) for row in EVENTS])
    b.write(lambda c: [_page(c, *row) for row in PAGES])


def _event(c, monday, owner, title, weekday, starts, minutes, repeat, guests):
    kind, _, ident = owner.partition(":")
    day = monday + timedelta(days=weekday)
    if starts:
        hour, minute = map(int, starts.split(":"))
        ends = hour * 60 + minute + minutes
        when = {
            "start": f"{day}T{starts}:00",
            "end": f"{day}T{ends // 60:02}:{ends % 60:02}:00",
            "time_zone": ZONE,
        }
    else:
        when = {"start": str(day), "all_day": True}
    calendar = calendar_store.calendar_for(c, kind, ident)
    if calendar is None:
        raise RuntimeError(f"{owner} has no calendar in the demo")
    calendar_store.create_event(
        c, calendar["id"], {"title": title, "repeat": repeat, "attendees": list(guests), **when}, owner
    )


def _page(c, slug, title, hosts, public, minutes, rules, days, questions):
    hours = {"days": days, "starts": "09:00", "ends": "16:00", "time_zone": ZONE} if days else None
    at = H.now()
    row = {
        "id": H.new_id(),
        "slug": slug,
        "title": title,
        "owner": "human:ana",
        "hosts": encode(["human:" + host for host in hosts]),
        "public": int(public),
        "callers": "[]",
        "rules": rules,
        "booking_url": f"https://book.acme.example/{slug}",
        "policy": encode(
            availability.Policy.model_validate(
                {"minutes": minutes, "hours": hours, "questions": questions}
            ).model_dump()
        ),
        "created_by": "human:ana",
        "created_at": at,
        "updated_at": at,
    }
    c.execute(
        f"INSERT INTO availability_endpoints({','.join(row)}) VALUES({','.join('?' * len(row))})", tuple(row.values())
    )
