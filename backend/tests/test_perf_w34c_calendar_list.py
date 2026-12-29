"""Wave 34C: the calendars list reads what all its calendars need together, and gives each one as the single-calendar
path (`_view` with nothing read ahead) does, for every kind of caller."""

import json

import pytest

from backend import bot_settings
from backend.auth import Identity
from backend.modules.channels.calendar import calendar_api as A
from backend.modules.channels.calendar import calendar_store, gcal_live
from backend.store import H, encode
from backend.tests.helpers.api import headers
from backend.tests.helpers.automation_api import as_bot
from backend.tests.helpers.statement_scope import belongs, measuring
from backend.tests.helpers.task_privacy_reads import traced

AT = "2026-01-10T10:00:00.000Z"
READS_CALENDAR = json.dumps([gcal_live.google_connect.G + "calendar.events.readonly"])
READS_MAIL = json.dumps([gcal_live.google_connect.G + "gmail.readonly"])
CALLERS = ("ana-test", "ben-test", "cara-test", "ben-assistant", "cara-assistant", "caller-test")


def roster(c, change):
    doc = json.loads(c.execute("SELECT value FROM registry_metadata WHERE key='people'").fetchone()[0])
    change(doc)
    c.execute("UPDATE registry_metadata SET value=? WHERE key='people'", (encode(doc),))


def grant(c, person, mailbox, scopes, sealed="sealed"):
    c.execute(
        "INSERT INTO google_connects(person_id,mailbox,status,grant_sealed,grant_scopes,created_at,updated_at) "
        "VALUES(?,?,'connected',?,?,?,?)",
        (person, mailbox, sealed, scopes, AT, AT),
    )


def give(c, calendar_id, kind, ident, level="read_write"):
    calendar_store.set_access(c, calendar_id, kind, ident, level, "human:ana")


def company(api):
    """The callers, two teams (Cara and the caller bot are in Engineering) and a Workspace key for works.example."""
    ids = api.app.state.auth.settings.test_identities
    for name in ("ben", "cara"):
        ids[name + "-assistant"] = Identity("human:" + name, "human", name + "@acme.example", via="assistant")
    as_bot(api, "caller")

    def teams(doc):
        doc["org_groups"] = {"eng": {"name": "Engineering"}, "ops": {"name": "Operations", "parent": "eng"}}
        doc["people"] = [p for p in doc["people"] if p["id"] in ("ana", "ben", "cara")]
        for person in doc["people"]:
            person["team"] = "eng" if person["id"] == "cara" else "ops"

    with api.app.state.store.transaction() as c:
        roster(c, teams)
        for pid in ("ana", "ben", "cara"):
            c.execute(
                "INSERT OR IGNORE INTO humans(id,name,email) VALUES(?,?,?)", (pid, pid.title(), pid + "@acme.example")
            )
        bot_settings.write(c, "caller", {"runtime": "fake", "team": "eng"})
        c.execute(
            "INSERT INTO google_workspaces(id,domain,client_email,client_id,key_id,key_sealed,status,connected_at,"
            "created_by,created_at,updated_at) VALUES('w','works.example','s','1','k','x','connected',?,'ana',?,?)",
            (AT, AT, AT),
        )
        # Cara holds Read and write on one Google teammate's mailbox.
        c.execute(
            "INSERT INTO mailboxes(id,address,person_id,created_by,created_at,updated_at) "
            "VALUES('box','key0@works.example','key0','human:ana',?,?)",
            (AT, AT),
        )
        c.execute(
            "INSERT INTO mailbox_accesses(id,mailbox_id,grantee_type,grantee_id,level,granted_by,created_at,updated_at)"
            " VALUES('a','box','person','cara','read_write','human:ana',?,?)",
            (AT, AT),
        )


def batch(c, n):
    """One calendar of each kind the list tells apart: six people, five bots, five shared calendars."""
    # The person's own grant wins over the Workspace key, also when it cannot read a calendar (`mail`).
    for kind, domain in (
        ("key", "works.example"),
        ("grant", "other.example"),
        ("old", "other.example"),
        ("mail", "works.example"),
        ("ended", "other.example"),
        ("tico", "acme.example"),
    ):
        pid = f"{kind}{n}"
        c.execute(
            "INSERT INTO humans(id,name,email,time_zone,work_starts,work_ends,work_days) VALUES(?,?,?,?,?,?,?)",
            (pid, None if kind == "old" else f"{kind.title()} {n}", f"{kind.title()}{n}@{domain}")
            + (("Europe/Lisbon", "09:00", "17:00", "mon,tue") if kind == "tico" else (None,) * 4),
        )
        roster(c, lambda doc, pid=pid: doc["people"].append({"id": pid, "name": pid, "email": pid + "@x.example"}))
    roster(c, lambda doc: doc["people"].append({"id": f"norow{n}", "name": "No row", "email": "n@x.example"}))
    grant(c, f"grant{n}", f"GRANT{n}@other.example", READS_CALENDAR)
    grant(c, f"old{n}", f"old{n}@other.example", None)
    grant(c, f"mail{n}", f"mail{n}@works.example", READS_MAIL)
    grant(c, f"ended{n}", f"ended{n}@other.example", READS_CALENDAR, sealed=None)
    give(c, calendar_store.calendar_for(c, "human", f"tico{n}")["id"], "human", "cara")

    # Names that are missing, equal and in both letter cases, so the order is the database's.
    for kind, name in (("direct", None), ("team", "Same"), ("read", "Same"), ("managed", "lower"), ("gone", "Gone")):
        bid = f"id-{kind}{n}"
        c.execute(
            "INSERT INTO bots(id,slug,display_name,state,created_at) VALUES(?,?,?,?,?)",
            (bid, f"{kind}{n}", name, "archived" if kind == "gone" else "active", AT),
        )
        owner = "cara" if kind == "managed" else "ana"
        c.execute("INSERT INTO bot_config(bot,owner_id,team) VALUES(?,?,'ops')", (bid, owner))
    for kind, to in (("direct", ("human", "cara")), ("team", ("group", "eng"))):
        give(c, calendar_store.calendar_for(c, "bot", f"id-{kind}{n}")["id"], *to)
    give(c, calendar_store.calendar_for(c, "bot", f"id-read{n}")["id"], "human", "cara", "read")

    for kind, to in (
        ("direct", ("human", "cara")),
        ("bot", ("bot", "caller")),
        ("team", ("group", "eng")),
        ("other team", ("group", "ops")),
        ("read", ("group", "eng", "read")),
    ):
        give(c, calendar_store.create_shared(c, f"{kind} {n}", "human:ana", "Asia/Tokyo")["id"], *to)


def listed(api, token, **query):
    r = api.get("/api/v2/calendar/calendars", params=query, headers=headers(token))
    assert r.status_code == 200, r.text
    assert r.json()["errors"] == []
    return r.json()["calendars"]


def one_by_one(api, token):
    """The list as the single-calendar path answers each calendar, one at a time."""
    store, auth = api.app.state.store, api.app.state.auth
    who = store.settings.test_identities[token]
    with store.read() as c:
        caller, people = A._caller(c, who), A.groups._roster(c)
        bots = c.execute("SELECT id FROM bots WHERE state<>'archived' ORDER BY display_name, slug").fetchall()
        cals = [("person", A._person(c, p["id"])) for p in A.people_mod.visible_people(people)]
        cals += [("bot", A._bot(c, row["id"])) for row in bots]
        cals += [("shared", A._shared(c, row["id"])) for row in calendar_store.shared(c)]
        return [{**A._view(c, auth, who, caller, cal), "kind": kind} for kind, cal in cals if cal]


def writable(rows):
    """The calendars that can be written, a shared one by its name."""
    return {row["name"] if row["type"] == "shared" else row["id"] for row in rows if row["can_write"]}


def may_write(rows, token):
    bots = {row["id"] for row in rows if row["type"] == "bot"} - {"assistant"}  # built in: the owner's alone
    return WRITES[token] | (bots if token == "ben-assistant" else set())


def each(*kinds):
    return {kind + end for kind in kinds for end in "01"}


# Who may write what, of two batches. Ben is an Admin: may_write adds the bots his Assistant changes.
GOOGLE = each("key", "grant", "old")
WRITES = {
    "ana-test": {"ana"},
    "ben-test": {"ben"},
    "cara-test": {"cara", "key0"},
    "ben-assistant": {"ben"} | each("direct ", "bot ", "team ", "other team ", "read "),
    "cara-assistant": {"cara", "key0"} | each("tico", "id-direct", "id-team", "id-managed", "direct ", "team "),
    "caller-test": {"ana", "ben", "cara", "caller"}
    | GOOGLE
    | each("mail", "ended", "tico", "id-team", "bot ", "team "),
}


@pytest.fixture
def two(api):
    company(api)
    with api.app.state.store.transaction() as c:
        for n in range(2):
            batch(c, n)
    return api


@pytest.mark.parametrize("token", CALLERS)
def test_the_list_gives_each_calendar_as_reading_it_alone_does(two, token):
    rows = listed(two, token)
    assert [row for row in rows if row["type"] != "team"] == one_by_one(two, token)
    assert [(row["ref"], row["name"], row["can_write"]) for row in rows[-2:]] == [
        ("team:eng", "Engineering", False),
        ("team:ops", "Operations", False),
    ]
    assert {row["id"] for row in rows if row["home"] == "google"} == GOOGLE
    assert not {row["id"] for row in rows} & each("norow", "id-gone")
    assert writable(rows) == may_write(rows, token)
    hours = {row["id"] for row in rows if row["can_set_hours"]}
    everyone = {row["id"] for row in rows if row["type"] == "human"}
    assert hours == ({"cara"} if token.startswith("cara") else set() if token == "caller-test" else everyone)


@pytest.mark.parametrize("token", CALLERS)
def test_five_of_each_take_as_many_statements_as_two(two, token):
    listed(two, token)  # what the server keeps between requests is read now
    before, few = traced(two, lambda: listed(two, token))
    with two.app.state.store.transaction() as c:
        for n in range(2, 5):
            batch(c, n)
    listed(two, token)
    after, many = traced(two, lambda: listed(two, token))
    assert len(after) == len(before) + 3 * 15
    for table in ("humans", "bots", "calendars", "calendar_accesses", "google_connects", "mailboxes", "bot_config"):
        assert sum(table in sql for sql in many) == sum(table in sql for sql in few), table
    assert len(many) == len(few), (few, many)


def test_the_search_and_the_cap_keep_the_same_calendars(two, monkeypatch):
    every = listed(two, "cara-assistant")
    for q, found in {
        "TICO 1": {"tico1"},  # a name
        "key1@works": {"key1"},  # an address
        "id-read0": {"id-read0"},  # an id
        "managed1": {"id-managed1"},  # a slug (and an id)
        "engineering": {"eng"},
        "nothing": set(),
    }.items():
        rows = listed(two, "cara-assistant", q=q)
        assert {row["id"] for row in rows} == found, q
        assert rows == [row for row in every if row["id"] in found], q
    monkeypatch.setattr(A, "LIST_MAX", 11)
    assert listed(two, "cara-assistant") == every[:11]


def test_a_company_that_turned_calendar_changes_off_keeps_only_tico_writes(two):
    with two.app.state.store.transaction() as c:
        c.execute("INSERT INTO registry_metadata(key,value) VALUES('google_permissions','{\"change_calendar\":false}')")
    for token in CALLERS:
        rows = listed(two, token)
        assert writable(rows) == may_write(rows, token) - GOOGLE, token
        assert [row for row in rows if row["type"] != "team"] == one_by_one(two, token), token


def test_a_viewers_google_calendars_take_a_read_only_when_there_are_any(two, monkeypatch):
    with two.app.state.store.transaction() as c:
        grant(c, "cara", "cara@acme.example", READS_CALENDAR)
    google = []
    monkeypatch.setattr(gcal_live, "calendar_list", lambda c, address: list(google))
    store, read = two.app.state.store, two.app.state.store.read
    seen, opened = [], []

    def counted():
        if belongs(seen):
            opened.append(1)
        return read()

    def reads():
        opened.clear()
        monkeypatch.setattr(store, "read", counted)
        with measuring(seen):
            rows = listed(two, "cara-test")
        monkeypatch.setattr(store, "read", read)
        return len(opened), rows

    none, _ = reads()
    google += [
        {"id": "cara@acme.example", "name": "Cara", "primary": True},
        {"id": "Key0@works.example", "name": "Key", "primary": False},
        {"id": "family@group.example", "name": "Family", "primary": False},
    ]
    some, rows = reads()
    assert some == none + 1
    assert [(row["ref"], row["can_write"]) for row in rows if row["type"] == "google"] == [
        ("google:Key0@works.example", True),
        ("google:family@group.example", False),
    ]
