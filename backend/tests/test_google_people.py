"""Tools' team list (GET /api/v2/google/people, backend/google_workspace.py team_statuses): an admin, Agent Ops and
the Tools Owner only, people and never bots, and each mailbox's state by the same rule the server uses to pick a
credential: a live personal grant, then the Workspace key's domain, then a Connect Google attempt. Google is never asked
(`google_call` replaced); the key is a throwaway RSA key and the domain is acme.example."""

import contextlib
import json

from backend import bot_settings as BS
from backend import google_workspace as W
from backend import page_owners, routines
from backend.auth import Identity
from backend.store import H, encode
from backend.tests.helpers.api import headers  # noqa: F401
from backend.tests.helpers.company import bot
from backend.tests.helpers.google_workspace import MAILBOX, connected, fresh_state, google, keys, personal, private

PEOPLE = "/api/v2/google/people"
AGENT_OPS = H.FLEET_MAINTAINER


def set_roster(api, people):
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE registry_metadata SET value=? WHERE key='people'", (encode({"people": people}),))


def bot_mailboxes(monkeypatch, *boxes):
    """The message bot mailboxes the roster would list: (address, person_id, bot)."""
    monkeypatch.setattr(
        routines,
        "message_bot_mailboxes",
        lambda c, roster=None: [
            {"address": address, "person_id": person, "bot": bot, "declared": True} for address, person, bot in boxes
        ],
    )


def test_an_admin_agent_ops_and_the_tools_owner_read_the_team_list_and_no_one_else(api):
    # The built-ins that look after people's connections read the statuses too, on their own or acting for a person.
    api.app.state.store.settings.test_identities["cara-ops-test"] = Identity("human:cara", "human", via="botops")
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO bots(id,slug,display_name,state) VALUES(?,?,'Agent Ops','active')", (AGENT_OPS, AGENT_OPS)
        )
        page_owners.save(c, "human:ana", "tools", "ops")  # ops looks after Tools here
    for reader in ("ana-test", bot(api, AGENT_OPS), "cara-ops-test", bot(api, "ops")):
        answer = api.get(PEOPLE, headers=headers(reader))
        assert answer.status_code == 200, (reader, answer.text)
        assert {p["person_id"] for p in answer.json()["people"]} == {"ana", "ben", "cara"}
    for refused in ("cara-test", bot(api, "cpo")):
        assert api.get(PEOPLE, headers=headers(refused)).status_code == 403
    with api.app.state.store.transaction() as c:  # the Tools page moved on: its former owner reads no more
        page_owners.save(c, "human:ana", "tools", "cpo")
    assert api.get(PEOPLE, headers=headers("ops-test")).status_code == 403


def test_each_person_has_one_state_and_bots_hidden_and_gone_people_are_left_out(api, private, google, monkeypatch):
    # The Workspace key covers acme.example; Ben's message bot declares his acme.example mailbox though he signs in
    # elsewhere, and the company inbox bot's mailbox belongs to no person.
    bot_mailboxes(monkeypatch, (MAILBOX, "inbox", "inbox"), ("ben@acme.example", "ben", "inbox-ben"))
    set_roster(
        api,
        [
            {"id": "ana", "email": "ana@acme.example", "primary_for": ["*"]},
            {"id": "ben", "name": "Ben", "email": "ben@other.example"},
            {"id": "cara", "email": "cara@other.example"},
            {"id": "dan", "email": "dan@other.example"},
            {"id": "gus", "email": "gus@other.example"},
            {"id": "hal", "email": "hal@acme.example"},
            {"id": "ida", "email": "ida@other.example"},
            {"id": "jo", "email": "jo@acme.example", "hidden": True},
            {"id": "kim", "email": "kim@acme.example", "directory_left": True},
            {"id": "lee"},
        ],
    )
    connected(api, private)
    personal(api, "ana", "ana@acme.example")  # a live grant wins over the key
    personal(api, "cara", "cara@other.example", status="failed", grant=None)
    personal(api, "gus", "gus@other.example", status="signing_in", grant=None)
    personal(api, "hal", "hal@acme.example", status="failed", grant=None)  # covered: the key reads it
    personal(api, "ida", "old-ida@other.example")  # a grant for an address that is not hers now
    answer = api.get(PEOPLE, headers=headers("ana-test")).json()
    assert answer["more"] is False
    got = {p["person_id"]: (p["mailbox"], p["status"]) for p in answer["people"]}
    assert got == {
        "ana": ("ana@acme.example", "connected"),
        "ben": ("ben@acme.example", "workspace"),
        "cara": ("cara@other.example", "failing"),
        "dan": ("dan@other.example", "none"),
        "gus": ("gus@other.example", "pending"),
        "hal": ("hal@acme.example", "workspace"),
        "ida": ("ida@other.example", "none"),
    }


def test_without_a_workspace_key_a_covered_domain_is_just_not_connected(api, monkeypatch):
    bot_mailboxes(monkeypatch)
    personal(api, "ben", "ben@acme.example", status="failed")  # a live grant that Google refused
    answer = api.get(PEOPLE, headers=headers("ana-test")).json()
    got = {p["person_id"]: p["status"] for p in answer["people"]}
    assert got == {"ana": "none", "ben": "failing", "cara": "none"}


def test_a_reassigned_mailbox_shows_the_grant_on_it_as_the_server_picks_a_credential(api, private, google, monkeypatch):
    # Ana's old mailbox now belongs to Ben's message bot, and Ana's refused grant on it is still live: the server
    # reads that mailbox with her grant (authority 'personal'), so Ben is failing, not covered by the Workspace key.
    bot_mailboxes(monkeypatch, (MAILBOX, "inbox", "inbox"), ("old-ana@acme.example", "ben", "inbox-ben"))
    set_roster(
        api,
        [
            {"id": "ana", "email": "ana@acme.example", "primary_for": ["*"]},
            {"id": "ben", "email": "ben@other.example"},
            {"id": "cara", "email": "cara@acme.example"},
            {"id": "dan", "email": "dan@other.example"},
        ],
    )
    connected(api, private)
    personal(api, "ana", "Old-Ana@acme.example", status="failed")
    personal(api, "dan", "dan@other.example", status="signing_in", grant=None)
    people = api.get(PEOPLE, headers=headers("ana-test")).json()["people"]
    got = {p["person_id"]: p["status"] for p in people}
    assert got == {"ana": "workspace", "ben": "failing", "cara": "workspace", "dan": "pending"}
    with api.app.state.store.read() as c:
        for person in people:
            picked = W.authority(c, person["mailbox"])
            assert (person["status"] == "workspace") == (picked == "workspace"), person
            if picked == "personal":
                assert person["status"] in ("connected", "failing", "pending"), person


def people_statements(api, monkeypatch, after=""):
    """The team list as an admin gets it, and the statements it took, from cold roster and row caches."""
    from backend.tests.helpers.statement_scope import measuring, recorder

    store, seen = api.app.state.store, []
    store.roster_rows = {}
    store.row_cache = type(store.row_cache)()
    with monkeypatch.context() as patched:
        for name in ("read", "read_transaction"):

            def traced(opened=getattr(store, name)):
                @contextlib.contextmanager
                def borrowed():
                    with opened() as c:
                        c.set_trace_callback(recorder(seen))
                        try:
                            yield c
                        finally:
                            c.set_trace_callback(None)

                return borrowed()

            patched.setattr(store, name, traced)
        with measuring(seen):
            response = api.get(PEOPLE, params={"after": after} if after else None, headers=headers("ana-test"))
    assert response.status_code == 200, response.text
    return response.json(), len(seen)


def test_the_team_list_takes_the_same_statements_for_two_thousand_people(api, private, google, monkeypatch):
    """Each person's mailbox was found by scanning every bot mailbox, and each message bot cost two reads: 2000 people
    with 200 message bots must cost what 20 people with 5 do."""
    bots = {
        f"mb{n:03d}": {"name": f"mb{n:03d}", "runtime": "fake", "status": "archived" if n == 3 else "active"}
        for n in range(200)
    }
    with api.app.state.store.transaction() as c:
        H.sync_registry(c, bots, [])
        for n, slug in enumerate(bots):
            c.execute("INSERT INTO bot_config(bot,team,owner_id) VALUES(?,?,?)", (slug, None, "ana"))
            tools = [{"service": "gmail", "identity": f"box{n}@acme.example"}] if n % 2 == 0 else []
            BS.write(c, slug, {**bots[slug], "tools": tools})

    def roster(size, with_bots):
        people = [{"id": "ana", "email": "ana@acme.example", "primary_for": ["*"]}]
        for n in range(size):
            person = {"id": f"p{n:04d}", "name": f"P{n:04d}", "email": f"p{n}@other.example"}
            if n < with_bots:
                person["inbox_bot"] = f"mb{n:03d}"
            people.append(person)
        return people

    set_roster(api, roster(20, 5))
    connected(api, private, mailbox="box0@acme.example")
    personal(api, "p0001", "p1@other.example")
    small, few = people_statements(api, monkeypatch)
    set_roster(api, roster(2000, 200))
    big, many = people_statements(api, monkeypatch)
    assert len(small["people"]) == 21 and big["more"] is True and len(big["people"]) == W.PEOPLE_MAX
    got = {p["person_id"]: (p["mailbox"], p["status"]) for p in big["people"]}
    assert got["p0000"] == ("box0@acme.example", "workspace")  # the bot's declared mailbox
    assert got["p0001"] == ("p1@other.example", "connected")  # no declaration: the person's email
    assert got["p0003"] == ("p3@other.example", "none")  # an archived bot stands for nobody
    assert few > 0 and many == few, (few, many)


def test_the_team_list_pages_on_to_person_501_at_the_same_statements(api, monkeypatch):
    people = [{"id": "ana", "name": "Ana", "email": "ana@acme.example", "primary_for": ["*"]}]
    people += [{"id": f"p{n:04d}", "name": f"P{n:04d}", "email": f"p{n}@acme.example"} for n in range(W.PEOPLE_MAX + 1)]
    people.append({"id": "gone", "name": "P0499x", "email": "gone@acme.example", "directory_left": True})
    set_roster(api, people)
    people_statements(api, monkeypatch)  # the first request also sets up the admin's sign-in
    first, one = people_statements(api, monkeypatch)
    assert len(first["people"]) == W.PEOPLE_MAX and first["more"] is True
    assert first["next"] == first["people"][-1]["person_id"] == "p0498"  # Ana sorts first
    second, two = people_statements(api, monkeypatch, after=first["next"])
    assert [p["person_id"] for p in second["people"]] == ["p0499", "p0500"]  # person 501 and the one after
    assert second["more"] is False and second["next"] is None
    assert one == two, (one, two)
    # A cursor on someone hidden or gone since keeps its place by name; one off the roster is refused.
    third, _ = people_statements(api, monkeypatch, after="gone")
    assert [p["person_id"] for p in third["people"]] == ["p0500"]
    r = api.get(PEOPLE, params={"after": "nobody"}, headers=headers("ana-test"))
    assert r.status_code == 422 and r.json()["error"]["code"] == "after"


def test_a_page_stops_at_its_byte_budget_and_long_names_are_cut(api):
    """Names come from the directory, unbounded: each row's name and mailbox are cut at CELL_MAX characters, and a
    page stops at PAGE_BYTES of rows as well as at PEOPLE_MAX, with `next` its last row."""
    people = [{"id": "ana", "name": "Ana", "email": "ana@acme.example", "primary_for": ["*"]}]
    people += [
        {"id": f"p{n:04d}", "name": f"P{n:04d} " + "名" * 5000, "email": f"p{n}@acme.example"} for n in range(400)
    ]
    set_roster(api, people)
    first = api.get(PEOPLE, headers=headers("ana-test")).json()
    rows = first["people"]
    assert all(len(p["name"]) <= W.CELL_MAX and len(p["mailbox"]) <= W.CELL_MAX for p in rows)
    assert len(rows[1]["name"]) == W.CELL_MAX
    assert sum(len(json.dumps(p, ensure_ascii=False).encode()) + 1 for p in rows) <= W.PAGE_BYTES
    assert 1 < len(rows) < 401 and first["more"] is True and first["next"] == rows[-1]["person_id"]
    second = api.get(PEOPLE, params={"after": first["next"]}, headers=headers("ana-test")).json()
    assert second["more"] is False and second["next"] is None
    assert [p["person_id"] for p in rows + second["people"]] == ["ana"] + [f"p{n:04d}" for n in range(400)]


def test_a_person_id_too_long_to_be_a_cursor_is_left_out_and_the_whole_answer_fits_the_budget(api, caplog):
    """The person id is the page cursor and is never cut, so one over CELL_MAX characters stays off the list (and the
    log says so); the byte budget holds the whole answer, the first row and `next` included."""
    long_id = "x" * (W.CELL_MAX + 1)
    people = [
        {"id": "ana", "name": "Ana", "email": "ana@acme.example", "primary_for": ["*"]},
        {"id": long_id, "name": "Long", "email": "long@acme.example"},
    ]
    people += [
        {"id": f"p{n:04d}" + "名" * (W.CELL_MAX - 5), "name": "名" * 5000, "email": f"p{n}@acme.example"}
        for n in range(400)
    ]
    set_roster(api, people)
    seen, after = [], None
    with caplog.at_level("WARNING", logger="tico.google"):
        while True:
            r = api.get(PEOPLE, params={"after": after} if after else {}, headers=headers("ana-test"))
            assert r.status_code == 200, r.text
            assert len(r.content) <= W.PAGE_BYTES
            page = r.json()
            seen += [p["person_id"] for p in page["people"]]
            if not page["more"]:
                break
            after = page["next"]
    assert long_id not in seen and len(seen) == 401 and seen[0] == "ana"
    assert "201 characters" in caplog.text
