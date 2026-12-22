"""Wave 37B: the team chart reads its seats once, a bot's page reads no person, computer or schema row twice, and both
answer from one snapshot what they answered before."""

import contextlib

import pytest

from backend import bot_settings as BS
from backend import lifecycle
from backend.row_clock import BOTS
from backend.store import H, encode
from backend.tests.helpers.api import get, headers, restrict
from backend.tests.helpers.statement_scope import measuring, recorder

SEATS = (
    # id, reports_to, team, created_at, closed_at: written out of order, two at the same moment.
    ("late", "human:ben", "", "2026-01-03T00:00:00Z", None),
    ("b-under-seat", "seat:late", "", "2026-01-02T00:00:00Z", None),
    ("a-under-closed", "seat:closed", "", "2026-01-02T00:00:00Z", None),
    ("closed", "cpo", "", "2026-01-01T00:00:00Z", "2026-01-05T00:00:00Z"),
    ("under-private", "finance", "", "2026-01-04T00:00:00Z", None),
)


def answered(api, monkeypatch, path, token="ana-test"):
    """What `token` gets at `path`, and the statements the request ran."""
    store, seen = api.app.state.store, []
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
            body = get(api, path, token)
    return body, seen


def ran(seen, text):
    return [sql for sql in seen if text in sql]


@pytest.fixture
def chart(api):
    """Ben runs cpo, over finance (only Ana may see it), over ops; doc-updater answers to an archived bot under cpo."""
    managers = {
        "cpo": "human:ben",
        "finance": "cpo",
        "ops": "finance",
        "product-design": "cpo",
        "doc-updater": "product-design",
    }
    with api.app.state.store.transaction() as c:
        roster = {
            "default_user": "ana",
            "people": [{"id": p, "name": p.title(), "email": p + "@acme.example"} for p in ("ana", "ben", "cara")],
            "org_groups": {
                "money": {"name": "Money", "lead": "bot:finance"},
                "product": {"name": "Product", "lead": "bot:cpo"},
            },
        }
        c.execute("UPDATE registry_metadata SET value=? WHERE key='people'", (encode(roster),))
        for bot, manager in managers.items():
            c.execute("UPDATE bot_config SET reports_to=? WHERE bot=?", (manager, bot))
        for bot, team in (("cpo", "product"), ("finance", "money")):
            BS.update(c, bot, {"team": team})
        c.execute("UPDATE bots SET state='archived' WHERE id='product-design'")
        c.execute("UPDATE bots SET display_name='Product Chief' WHERE id='cpo'")
        c.execute("UPDATE bots SET display_name='Money Desk' WHERE id='finance'")
        restrict(c, "finance", people=["ana"])
        for sid, reports_to, team, created, closed in SEATS:
            c.execute(
                "INSERT INTO seats(id,title,reports_to,team,created_at,created_by,updated_at,updated_by,closed_at) "
                "VALUES(?,?,?,?,?,'human:ana',?,'human:ana',?)",
                (sid, sid.title(), reports_to, team, created, created, closed),
            )
    return api


def seats_of(body):
    return [(s["id"], s["org_parent"], s["reports_to"]) for s in body["seats"]]


def bots_of(body):
    return {b["id"]: (b["org_parent"], b["reports_to"], b.get("reports_to_name")) for b in body["bots"]}


def test_the_chart_reads_its_seats_and_bots_once(chart, monkeypatch):
    store = chart.app.state.store
    for token in ("ana-test", "cara-test"):
        store.roster_rows, store.row_cache = {}, type(store.row_cache)()
        for most in (1, 0):  # nothing shared yet, then every bot's row shared
            _, seen = answered(chart, monkeypatch, "org", token)
            assert len(ran(seen, "FROM seats")) == 1, token
            assert len(ran(seen, BOTS)) <= most, token


def test_the_owner_sees_every_open_seat_and_live_bot_in_place(chart):
    body = get(chart, "org")
    assert seats_of(body) == [
        ("a-under-closed", "b:cpo", "seat:closed"),
        ("b-under-seat", "s:late", "seat:late"),
        ("late", "p:ben", "human:ben"),
        ("under-private", "b:finance", "finance"),
    ]
    bots = bots_of(body)
    assert "product-design" not in bots
    assert bots["finance"] == ("b:cpo", "cpo", "Product Chief")
    assert bots["ops"] == ("b:finance", "finance", "Money Desk")
    assert bots["doc-updater"][:2] == ("b:cpo", "product-design")
    assert bots["cpo"][:2] == ("p:ben", "human:ben")
    assert {g["id"]: g["lead"] for g in body["org_groups"]} == {"money": "bot:finance", "product": "bot:cpo"}
    assert get(chart, "org") == body  # the shared roster and settings are left as they were read


def test_a_member_is_told_nothing_of_a_bot_they_may_not_see(chart):
    body = get(chart, "org", "cara-test")
    assert seats_of(body)[-1] == ("under-private", "b:cpo", "cpo")
    assert [s["id"] for s in body["seats"]] == ["a-under-closed", "b-under-seat", "late", "under-private"]
    bots = bots_of(body)
    assert "finance" not in bots and "product-design" not in bots
    assert bots["ops"] == ("b:cpo", "cpo", None)
    assert {g["id"]: g["lead"] for g in body["org_groups"]} == {"money": "", "product": "bot:cpo"}
    assert "Money Desk" not in str(body)


def test_a_filtered_chart_keeps_the_seats_of_its_branches(chart):
    def shown(query, token="ana-test"):
        return [s["id"] for s in get(chart, "org?" + query, token)["seats"]]

    assert shown("person=ben") == ["a-under-closed", "b-under-seat", "late", "under-private"]
    assert shown("person=cara") == []
    assert shown("team=product") == ["a-under-closed"]
    assert shown("team=money") == ["under-private"]
    assert shown("team=money", "cara-test") == []


def test_the_chart_is_one_snapshot(chart, monkeypatch):
    """A seat closed while the chart is read is still on it, as everything read before it was."""
    store, read = chart.app.state.store, lifecycle.all_seats

    def closed_meanwhile(c):
        with store.transaction() as writer:
            writer.execute("UPDATE seats SET closed_at=? WHERE id='late'", (H.now(),))
        return read(c)

    with monkeypatch.context() as patched:
        patched.setattr(lifecycle, "all_seats", closed_meanwhile)
        assert "late" in [s["id"] for s in get(chart, "org")["seats"]]
    assert "late" not in [s["id"] for s in get(chart, "org")["seats"]]


@pytest.fixture
def ops(api):
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE humans SET name='Ana Ruiz' WHERE id='ana'")
        c.execute("UPDATE humans SET name='Ben Stone' WHERE id='ben'")
        c.execute("UPDATE humans SET name='Cara Lane' WHERE id='cara'")
        c.execute("UPDATE bots SET slug='ops-desk' WHERE id='ops'")
        c.execute("UPDATE bots SET display_name='Product Chief' WHERE id='cpo'")
        c.execute("UPDATE bot_config SET reports_to='human:ben',owner_id='cara',goals='Ship weekly' WHERE bot='ops'")
        restrict(c, "finance", people=["ana"])
    return api


def test_a_bots_page_names_its_people_from_the_rows_it_read(ops, monkeypatch):
    get(ops, "bots/ops")  # the tables a store has seen are known from here on
    body, seen = answered(ops, monkeypatch, "bots/ops")
    assert (body["id"], body["goals"], body["watchers"]) == ("ops", "Ship weekly", [])
    assert (body["reports_to_name"], body["owner_name"]) == ("Ben Stone", "Cara Lane")
    # Signing in reads the caller (ana) by id; nobody the page names is read that way.
    assert not [sql for sql in ran(seen, "SELECT * FROM humans WHERE id=") if "'ana'" not in sql]
    assert not ran(seen, "SELECT id, label FROM runners")
    assert not [sql for sql in ran(seen, "sqlite_master") if "watcher_runs" in sql]
    assert not ran(seen, "SELECT reports_to,owner_id,goals FROM bot_config")
    # Its id, its slug and its actor name the same bot.
    assert get(ops, "bots/ops-desk") == get(ops, "bots/bot:ops") == body


def test_a_bots_page_names_a_bot_manager_and_falls_back_to_a_missing_persons_id(ops):
    store = ops.app.state.store
    for reports_to, owner, names in (
        ("cpo", "ben", ("Product Chief", "Ben Stone")),
        ("human:gone", "left", ("gone", "left")),
        ("human:ana", "", ("Ana Ruiz", None)),
        ("", "ana", (None, "Ana Ruiz")),
    ):
        with store.transaction() as c:
            c.execute("UPDATE bot_config SET reports_to=?,owner_id=? WHERE bot='ops'", (reports_to, owner))
        body = get(ops, "bots/ops")
        assert (body.get("reports_to_name"), body.get("owner_name")) == names


def test_a_bots_page_lists_its_watchers(ops, monkeypatch):
    with ops.app.state.store.transaction() as c:
        for rid, label in (("mac", "Studio Mac"), ("plain", "")):
            c.execute(
                "INSERT INTO runners(id,label,owner_id,token_hash,created_at) VALUES(?,?,'ana',?,?)",
                (rid, label, "hash-" + rid, H.now()),
            )
        for bot, name, rid, code, late in (
            ("ops", "mail", "mac", 0, 0),
            ("ops", "alerts", "plain", 2, 1),
            ("ops-desk", "old", "gone", 1, 0),  # stored under its slug, on a computer since removed
            ("cpo", "other", "mac", 0, 0),
        ):
            c.execute(
                "INSERT INTO watcher_runs(bot,name,runner_id,started_at,finished_at,exit_code,timed_out,every) "
                "VALUES(?,?,?,?,?,?,?,600)",
                (bot, name, rid, "2026-01-01T00:00:00Z", "2026-01-01T00:00:05Z", code, late),
            )
    body, seen = answered(ops, monkeypatch, "bots/ops")

    def watcher(name, where, code, late):
        return {
            "name": name,
            "where": where,
            "last": "2026-01-01T00:00:05Z",
            "every": 600,
            "exit_code": code,
            "timed_out": late,
        }

    assert body["watchers"] == [
        watcher("alerts", "plain", 2, True),
        watcher("mail", "Studio Mac", 0, False),
        watcher("old", "gone", 1, False),
    ]
    assert len(ran(seen, "SELECT id, label FROM runners")) == 1
    known = H._has_table
    monkeypatch.setattr(H, "_has_table", lambda c, name: name != "watcher_runs" and known(c, name))
    assert get(ops, "bots/ops")["watchers"] == []  # a database from before watchers


def test_an_unknown_or_unseen_bot_is_not_found(ops):
    for name, token in (("nobody", "ana-test"), ("finance", "cara-test")):
        answer = ops.get("/api/v2/bots/" + name, headers=headers(token))
        assert answer.status_code == 404 and "Bot not found" in answer.text


def test_mentions_offer_whom_the_caller_may_see(ops):
    def offered(q, token="ana-test"):
        return [row["id"] for row in get(ops, "mentions?q=" + q, token)["candidates"]]

    assert offered("fin") == ["bot:finance"]
    assert offered("fin", "cara-test") == []
    assert offered("ops") == ["bot:ops"]
