"""Wave 37A: the mailboxes page reads the Workspace key, every grant and the bots once, however many mailboxes there
are, and answers each mailbox as the one-mailbox rules (mailbox_access, google_workspace.covers) do."""

import json

import pytest

from backend import google_workspace
from backend.auth import Identity
from backend.modules.channels.mail import mailbox_access as MA
from backend.modules.channels.mail import mailboxes
from backend.tests.helpers.api import get, headers, post
from backend.tests.helpers.task_privacy_reads import traced

AT = "2026-01-10T10:00:00.000Z"
CARA, OPS, FINANCE = ("person", "cara"), ("bot", "ops"), ("bot", "finance")
# (address, kind, person, status, feeds_directory, grants); the first two reach every read a page does once.
FEW = (
    ("cara@acme.example", "personal", "cara", "active", 1, ()),
    ("support@works.example", "shared", None, "active", 0, ((*CARA, "read_write"), (*OPS, "read_write"))),
)
MORE = (
    ("ana@acme.example", "personal", "ana", "active", 1, ((*CARA, "read"),)),
    ("ben@works.example", "personal", "ben", "active", 0, ((*OPS, "read"),)),
    ("dan@works.example", "personal", None, "active", 0, ((*CARA, "read"), (*OPS, "read"))),
    ("old@works.example", "shared", None, "stopped", 1, ((*CARA, "read"),)),
    ("quiet@acme.example", "shared", None, "active", 1, ((*FINANCE, "read"),)),
    ("sales@other.example", "shared", None, "active", 0, ((*CARA, "read_write"),)),
)
# address: connection, state, feeds_directory, used_by (people, bots, names), Ana's level, Cara's level
EXPECTED = {
    "ana@acme.example": ("personal", "connected", True, (2, 0, ["Ana", "Cara"]), "read_write", "read"),
    "ben@works.example": ("workspace", "connected", False, (1, 1, ["Ben", "ops"]), "none", "none"),
    "cara@acme.example": ("personal", "connected", True, (1, 0, ["Cara"]), "none", "read_write"),
    "dan@works.example": ("workspace", "awaiting_person", True, (1, 1, ["Cara", "ops"]), "none", "none"),
    "old@works.example": ("workspace", "stopped", True, (1, 0, ["Cara"]), "none", "none"),
    "quiet@acme.example": ("personal", "not_connected", True, (0, 1, ["finance"]), "read_write", "none"),
    # Outside the company's domains, Read and write is Read.
    "sales@other.example": ("personal", "not_connected", False, (1, 0, ["Cara"]), "read", "read"),
    "support@works.example": ("workspace", "connected", True, (1, 1, ["Cara", "ops"]), "read_write", "read_write"),
}


def add(api, boxes):
    with api.app.state.store.transaction() as c:
        for address, kind, person, status, feeds, grants in boxes:
            c.execute(
                "INSERT INTO mailboxes(id,address,kind,person_id,status,feeds_directory,created_by,created_at,"
                "updated_at) VALUES(?,?,?,?,?,?,'human:ana',?,?)",
                (address, address, kind, person, status, feeds, AT, AT),
            )
            for n, (grantee_type, grantee, level) in enumerate(grants):
                c.execute(
                    "INSERT INTO mailbox_accesses(id,mailbox_id,grantee_type,grantee_id,level,granted_by,created_at,"
                    "updated_at) VALUES(?,?,?,?,?,'human:ana',?,?)",
                    (f"{address}:{grantee}", address, grantee_type, grantee, level, f"2026-01-10T10:00:0{n}.000Z", AT),
                )


@pytest.fixture
def few(api):
    """Two mailboxes, a connected Workspace key for works.example, Ana's and Cara's own Google grants and a routine."""
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO google_workspaces(id,domain,client_email,client_id,key_id,key_sealed,status,connected_at,"
            "created_by,created_at,updated_at) VALUES('w','works.example','s','1','k','x','connected',?,'ana',?,?)",
            (AT, AT, AT),
        )
        for person in ("ana", "cara"):
            c.execute(
                "INSERT INTO google_connects(person_id,mailbox,status,grant_sealed,created_at,updated_at) "
                "VALUES(?,?,'connected','sealed',?,?)",
                (person, person.title() + "@acme.example", AT, AT),
            )
        flow = {"owner": "person:ana", "trigger": {"type": "message", "inbox": "Support@works.example"}, "steps": []}
        c.execute(
            "INSERT INTO automations(id,name,owner_id,trigger_type,enabled,flow,version,created_at,created_by_id,"
            "updated_at) VALUES('triage','Triage','ana','message',1,?,1,?,'ana',?)",
            (json.dumps(flow), AT, AT),
        )
    add(api, FEW)
    return api


@pytest.fixture
def every(few):
    add(few, MORE)
    return few


def reads(statements, table):
    return sum(f"FROM {table}" in sql for sql in statements)


def told(row):
    used = row["used_by"]
    return row["connection"], row["state"], row["feeds_directory"], (used["people"], used["bots"], used["names"])


@pytest.mark.parametrize("token", ["ana-test", "cara-test"])
def test_eight_mailboxes_take_as_many_statements_as_two(few, token):
    get(few, "mailboxes", token)  # what the server keeps between requests is read now
    _, two = traced(few, lambda: get(few, "mailboxes", token))
    add(few, MORE)
    get(few, "mailboxes", token)
    _, eight = traced(few, lambda: get(few, "mailboxes", token))
    assert len(eight) == len(two), (two, eight)
    for table in ("mailboxes ORDER BY address", "mailbox_accesses", "google_workspaces"):
        assert reads(eight, table) == 1, (table, eight)


def test_an_admin_gets_every_mailbox_with_its_own_and_shared_ones_the_same(every):
    page = get(every, "mailboxes")
    rows = {row["address"]: row for row in page["mailboxes"]}
    assert (page["admin"], page["domain"]) == (True, "works.example")
    assert list(rows) == sorted(EXPECTED)
    for address, (*expected, level, _) in EXPECTED.items():
        assert (*told(rows[address]), rows[address]["level"]) == (*expected, level), address
        routines = [{"id": "triage", "name": "Triage"}] if address == "support@works.example" else []
        assert rows[address]["routines"] == routines
    assert page["mine"] == rows["ana@acme.example"]
    assert page["shared"] == [rows[a] for a in ("quiet@acme.example", "sales@other.example", "support@works.example")]


def test_a_member_gets_their_own_and_what_is_shared_with_them_only(every):
    page = get(every, "mailboxes", "cara-test")
    assert (page["admin"], page["mailboxes"], page["mine"]["address"]) == (False, [], "cara@acme.example")
    shown = [page["mine"], *page["shared"]]
    shared = ["ana@acme.example", "sales@other.example", "support@works.example"]
    assert [row["address"] for row in page["shared"]] == shared
    for row in shown:
        *expected, _, level = EXPECTED[row["address"]]
        assert (*told(row), row["level"]) == (*expected, level), row["address"]


@pytest.mark.parametrize("status", ["connected", "failing", "pending"])
def test_the_page_reads_each_mailbox_as_the_one_mailbox_rules_do(every, status):
    callers = [
        Identity("human:ana", "owner", "ana@acme.example"),
        Identity("human:cara", "human", "cara@acme.example"),
        Identity("human:cara", "human", "cara@acme.example", via=MA.ROUTINE_VIA),
        Identity("bot:ops", "bot"),
        Identity("runner:one", "runner"),
    ]
    with every.app.state.store.transaction() as c:
        c.execute("UPDATE google_workspaces SET status=?", (status,))
    held = set()
    with every.app.state.store.read_transaction() as c:
        boxes = [dict(row) for row in c.execute("SELECT * FROM mailboxes")]
        for who in callers:
            read = mailboxes._Reader(c, who)
            for box in boxes:
                row = read.row(box)
                assert row["level"] == MA.level(c, who, box["address"]), (who, box["address"])
                assert row["feeds_directory"] is MA.feeds_directory(c, box), box["address"]
                covered = google_workspace.covers(c, box["address"])
                assert row["connection"] == ("workspace" if covered else "personal"), box["address"]
                held.add((who.role, row["level"]))
        states = {box["address"]: read.row(box)["state"] for box in boxes}
        assert mailboxes.listing(c, callers[0])["domain"] == "works.example"  # a pending key names it too
    # A pending key's domain is not the company's yet, so Read and write on its mailbox is Read.
    assert (("bot", "read_write") in held) == (status != "pending")
    assert {("bot", "read"), ("human", "read"), ("human", "read_write"), ("runner", "none")} <= held
    # A failing key still covers its domain, but nothing connects through it.
    assert states["support@works.example"] == ("connected" if status == "connected" else "not_connected")
    assert states["cara@acme.example"] == "connected"


def test_one_mailbox_names_archived_bots_offers_active_ones_and_reads_the_bots_and_key_once(every):
    with every.app.state.store.transaction() as c:
        c.execute("UPDATE bots SET state='archived' WHERE id IN ('finance','cpo')")
        active = [row[0] for row in c.execute("SELECT id FROM bots WHERE state='active' ORDER BY slug")]
    support = "mailboxes/support@works.example"
    get(every, support)
    admin, statements = traced(every, lambda: get(every, support))
    assert reads(statements, "google_workspaces") == 1
    assert reads(statements, "mailbox_accesses") == 2  # every grant for the page, then this mailbox's rows
    assert reads(statements, "bots ORDER BY slug") == 0  # shared between requests until a bot changes
    assert told(admin["mailbox"]) == EXPECTED["support@works.example"][:4]
    assert [(a["grantee_type"], a["name"], a["level"], a["implicit"]) for a in admin["accesses"]] == [
        ("admins", "Admins", "read_write", True),
        ("person", "Cara", "read_write", False),
        ("bot", "ops", "read_write", False),
    ]
    assert admin["routines"] == [{"id": "triage", "name": "Triage", "enabled": True, "can_edit": True}]
    assert (admin["can_manage"], admin["can_stop"]) == (True, True)
    assert admin["may"] == {"read": True, "organize": True, "send": True, "change_calendar": True}
    assert "cpo" not in active and "finance" not in active
    assert [(x["type"], x["id"]) for x in admin["candidates"]] == [
        ("person", "ana"),
        ("person", "ben"),
        *(("bot", bot) for bot in active if bot != "ops"),
    ]
    quiet = get(every, "mailboxes/quiet@acme.example")
    assert [a["name"] for a in quiet["accesses"]] == ["Admins", "finance"]

    member = get(every, support, "cara-test")
    assert (member["can_manage"], member["can_stop"], member["candidates"]) == (False, False, [])
    assert (member["mailbox"], member["accesses"]) == (admin["mailbox"], admin["accesses"])
    own = get(every, "mailboxes/cara@acme.example", "cara-test")
    assert (own["can_manage"], own["can_stop"], own["mailbox"]["level"]) == (True, True, "read_write")
    # An admin who holds nothing on a personal mailbox reads it and may stop it, no more.
    theirs = get(every, "mailboxes/cara@acme.example")
    assert (theirs["can_manage"], theirs["can_stop"], theirs["mailbox"]["level"]) == (False, True, "none")
    for hidden in ("quiet@acme.example", "ben@works.example", "dan@works.example", "old@works.example", "nope"):
        get(every, "mailboxes/" + hidden, "cara-test", expected=404)


def test_the_contacts_switch_answers_what_the_mailbox_does(every):
    def switch(address, on, token="ana-test"):
        r = every.patch(f"/api/v2/mailboxes/{address}/contacts", json={"on": on}, headers=headers(token))
        assert r.status_code == 200, r.text
        assert r.json()["mailbox"]["address"] == address
        return r.json()["feeds_directory"], r.json()["mailbox"]["feeds_directory"]

    for address, token in (("cara@acme.example", "cara-test"), ("sales@other.example", "ana-test")):
        assert switch(address, True, token) == (True, True)
        assert switch(address, False, token) == (False, False)
    # A bot's inbox feeds Contacts whatever its switch says.
    assert switch("support@works.example", True) == (True, True)
    assert switch("support@works.example", False) == (True, True)


def test_each_write_answers_with_what_it_wrote(few):
    def call(method, path, body=None):
        r = few.request(method, "/api/v2/mailboxes/" + path, json=body, headers=headers("ana-test"))
        assert r.status_code == 200, r.text
        return r.json()

    made = post(few, "mailboxes", {"address": "eve@works.example"})["mailbox"]
    assert (made["connection"], made["state"], made["level"]) == ("workspace", "awaiting_person", "none")
    mid = made["id"]
    shared = call("POST", mid + "/share")
    assert (shared["mailbox"]["kind"], shared["mailbox"]["level"]) == ("shared", "read_write")
    given = call("POST", mid + "/accesses", {"grantee_type": "person", "grantee_id": "cara", "level": "read"})
    access = given["accesses"][-1]
    assert (access["grantee_id"], access["level"]) == ("cara", "read")
    assert given["mailbox"]["used_by"] == {"people": 1, "bots": 0, "names": ["Cara"]}
    changed = call("PATCH", f"{mid}/accesses/{access['id']}", {"level": "read_write"})
    assert changed["accesses"][-1]["level"] == "read_write"
    assert len(call("DELETE", f"{mid}/accesses/{access['id']}")["accesses"]) == 1
    assert call("DELETE", mid)["mailbox"]["state"] == "stopped"
