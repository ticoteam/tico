"""Wave 40B: Health's computers and the model picker prime one-column statements with rows of that one column, Health's
queue read asks for each whole table once, and the running turns a computer waits for are read together. Every answer
is the one the statement gives on its own."""

import contextlib
import json
import re
import sqlite3
from types import SimpleNamespace

import pytest

from backend import auth, health, read_cache, readiness, row_clock, runner_online, views
from backend import bot_settings as BS
from backend.auth import Identity
from backend.store import H
from backend.task_privacy import attempt_tasks
from backend.tests.helpers.api import assign, ready, runner
from backend.tests.helpers.pins import task

ANA = Identity("human:ana", "owner", "ana@acme.example")
CARA = Identity("human:cara", "human", email="cara@acme.example")
FLEET = re.compile(r"FROM runners_with_state WHERE (revoked_at|restart_since)")  # every computer, not one by id
OLD, NEW = "2026-01-01T00:00:00Z", "2026-02-01T00:00:00Z"


@pytest.fixture
def app(api):
    """The company with ops and finance ready on one computer; `ghost`, there too, has no bot_config row."""
    computer = runner(api)
    for bot in ("ops", "finance"):
        assign(api, computer, bot)
    ready(api, computer, ["ops", "finance"])
    store, rid = api.app.state.store, computer["runner_id"]
    with store.transaction() as c:
        c.execute("INSERT INTO conversations(id,kind,created_at) VALUES('room','dm',?)", (H.now(),))
        c.execute("INSERT INTO bots(id,slug,display_name,state) VALUES('ghost','ghost','Ghost','active')")
        c.execute(
            "INSERT INTO assignments(bot,runner_id,generation,updated_at,updated_by) VALUES('ghost',?,1,?,'human:ana')",
            (rid, H.now()),
        )
    return SimpleNamespace(api=api, store=store, auth=api.app.state.auth, settings=store.settings, rid=rid)


def traced(c, call):
    """What `call` answers and the statements it ran on `c`. Setting a trace empties the snapshot's cache."""
    seen = []
    c.set_trace_callback(seen.append)
    try:
        return call(), seen
    finally:
        c.set_trace_callback(None)


@contextlib.contextmanager
def snapshot(app):
    """A read snapshot traced from its start, so its cache keeps what is primed in it, and the statements it runs."""
    seen = []
    with app.store.read_transaction() as c:
        c.set_trace_callback(seen.append)
        try:
            yield c, seen
        finally:
            c.set_trace_callback(None)


def assert_primed(c, seen, statement, key, column):
    """`key`'s row was primed, not read, and is the row `statement` answers whether read by position or by name."""
    before = len(seen)
    row = read_cache.one(c, statement, (key,))
    assert seen[before:] == [] and not isinstance(row, sqlite3.Row)
    stored = c.execute(statement, (key,)).fetchone()
    if stored is None:
        assert row is None
        return
    assert row[0] == row[column] == stored[0]
    assert dict(row) == {column: stored[0]} and tuple(row) == tuple(stored)


# --------------------------------------------------------------------------------------------- the primed rows
def test_the_queue_primes_each_computers_readiness_as_its_own_row(app):
    with snapshot(app) as (c, seen):
        health._waiting(c, {app.rid})
        assert_primed(c, seen, health.RUNNER_READINESS_SQL, app.rid, "readiness")


@pytest.mark.parametrize("shares", [True, False])
def test_stuck_bots_prime_a_declaration_and_an_owner_as_their_own_rows(app, shares):
    rows = [
        {"bot": bot, "slug": bot, "name": bot, "queued": 1, "oldest": H.now(), "computer": "Test Mac"}
        | {"reason": "no_computer", "runtime": ""}
        for bot in ("ops", "ghost")
    ]
    with snapshot(app) as (c, seen):
        if not shares:
            c.roster_rows = None
        assert [row["bot"] for row in health._stuck(c, rows, set(), ANA, False)] == ["ops", "ghost"]
        for bot in ("ops", "ghost"):
            assert_primed(c, seen, auth.OPERATOR_SQL, bot, "owner_id")
            assert_primed(c, seen, readiness.CONFIG_SQL, bot, "config")
        assert read_cache.one(c, auth.OPERATOR_SQL, ("ghost",)) is None
        assert read_cache.one(c, readiness.CONFIG_SQL, ("ghost",)) is None


def test_the_model_picker_primes_a_declaration_as_its_own_row(app):
    with snapshot(app) as (c, seen):
        c.roster_rows = None  # a connection that shares nothing builds each declaration in SQL
        views.runnable_choices(c, ANA, app.auth, app.settings)
        assert_primed(c, seen, readiness.CONFIG_SQL, "ops", "config")
        assert_primed(c, seen, readiness.CONFIG_SQL, "ghost", "config")
        assert read_cache.one(c, readiness.CONFIG_SQL, ("ghost",)) is None


# --------------------------------------------------------------------------------------------- the queue's scans
def test_the_queue_reads_the_fleet_once_and_warm_bots_and_settings_never(app):
    with app.store.transaction() as c:
        for bot in ("ops", "finance"):
            chat = H.open_conversation(c, "human:ana", ["human:ana", "bot:" + bot], kind="chat")
            H._write_message(c, "human:ana", "bot:" + bot, "hello?", chat, "say", {}, None, None)
        c.execute("UPDATE jobs SET created_at=?", (H.shift(H.now(), minutes=-30),))
        c.execute("UPDATE bot_config SET onboarding_state='needs_setup' WHERE bot='finance'")  # held on purpose
        c.execute("UPDATE runner_states SET restart_since=? WHERE runner_id=?", (H.now(), app.rid))

    def stuck():
        with app.store.read_transaction() as c:
            online = {row["id"] for row in runner_online.online_rows(c)}
            found, seen = traced(c, lambda: health._waiting(c, online)[2])
            return {row["bot"]: row["reason"] for row in found}, seen

    assert stuck()[0] == {"ops": "restarting"}
    found, seen = stuck()  # warm, as every poll after the first
    assert found == {"ops": "restarting"}
    assert len([sql for sql in seen if FLEET.search(sql)]) == 1
    assert not [sql for sql in seen if sql in ("SELECT id FROM bots", row_clock.BOTS, BS.ROW_SQL)]
    assert not [sql for sql in seen if sql.startswith("SELECT bot FROM bot_config")]

    with app.store.transaction() as c:
        c.execute("UPDATE runner_states SET restart_since=NULL WHERE runner_id=?", (app.rid,))
        c.execute("UPDATE bot_config SET onboarding_state='onboarded' WHERE bot='finance'")
    found, _ = stuck()  # a later snapshot sees both changes
    assert found.keys() == {"ops", "finance"} and "restarting" not in found.values()


# --------------------------------------------------------------------------------------------- the running turns
def turn(app, n, own=None, read=(), bot="ops"):
    """The `n`th running turn, oldest first: on task `own`, begun by a message that names the tasks `read`."""
    now = H.now()
    with app.store.transaction() as c:
        c.execute(
            "INSERT INTO messages(id,conversation_id,sender_id,recipient_id,kind,body,refs,created_at) "
            "VALUES(?,'room','human:ana',?,'chat','Hello',?,?)",
            (f"m-{n}", "bot:" + bot, json.dumps({"tasks": list(read)}), now),
        )
        c.execute(
            "INSERT INTO jobs(id,message_id,bot_id,state,created_at) VALUES(?,?,?,'leased',?)",
            (f"j-{n}", f"m-{n}", bot, now),
        )
        c.execute(
            "INSERT INTO attempts(id,job_id,bot_id,runner_id,generation,token_hash,state,lease_until,created_at,"
            "task_id,lane) VALUES(?,?,?,?,1,?,'running',?,?,?,?)",
            (f"a-{n}", f"j-{n}", bot, app.rid, f"x-{n}", H.shift(now, hours=1), H.shift(now, minutes=n - 60), own)
            + (f"lane-{n}",),
        )


def running(c):
    """The running turns as Health's queue read passes them."""
    return c.execute(
        "SELECT id,bot_id,runner_id,task_id,created_at since FROM attempts WHERE state='running' ORDER BY since"
    ).fetchall()


def one_turn_at_a_time(c, attempts):
    """(run, task, title) of each turn, its task picked by SQL alone."""
    out = []
    for a in attempts:
        own = c.execute("SELECT task_id FROM attempts WHERE id=? AND task_id IS NOT NULL", (a["id"],)).fetchone()
        ids = sorted(attempt_tasks(c, a["id"]) | ({own[0]} if own else set()))
        found = c.execute(
            f"SELECT id,title FROM tasks WHERE id IN ({','.join('?' * len(ids))}) AND NOT private "
            "ORDER BY updated_at DESC LIMIT 1",
            ids,
        ).fetchone()
        out.append((a["id"], *(found or ("", ""))))
    return out


def held(app, call):
    """`call(c, attempts)` in a snapshot of its own over a warm roster, and the statements it ran."""
    with app.store.read_transaction() as c:
        H.bots(c)
    with app.store.read_transaction() as c:
        attempts = running(c)
        return traced(c, lambda: call(c, attempts))


def test_each_turn_names_its_newest_task_that_is_not_private(app):
    def filed(title, at, private=False):
        return task(app.api, "bot:ops", title, private, updated_at=at)

    old, new, secret = filed("Old", OLD), filed("New", NEW), filed("Secret", "2026-03-01T00:00:00Z", True)
    twins = sorted(filed(f"Twin {n}", NEW) for n in range(3))
    undated, blank = sorted(filed(f"Undated {n}", None) for n in range(2))
    with app.store.transaction() as c:
        c.execute("UPDATE tasks SET updated_at='' WHERE id=?", (blank,))
    turns = [
        (old, ()),  # its own task
        (None, (old,)),  # a task its message names
        (old, (new, secret)),  # the newest of them, the private one left out
        (secret, ()),  # only a private one: none is named
        (None, ()),  # a chat
        (None, reversed(twins)),  # the same time: the first id
        (undated, (blank,)),  # no time at all sorts after an empty one
    ]
    for n, (own, read) in enumerate(turns):
        turn(app, n, own, read)
    turn(app, len(turns), old, bot="ghost")

    found, _ = held(app, health.holding_turns)
    named = [row["task"] for row in found]
    assert named == [old, old, new, "", "", twins[0], blank, old]
    assert [(row["run"], row["task"], row["task_title"]) for row in found] == held(app, one_turn_at_a_time)[0]
    assert [(row["bot"], row["name"]) for row in found[-2:]] == [("ops", "ops"), ("ghost", "Ghost")]
    assert "Secret" not in json.dumps(found)

    # A caller that passes a run without its task gets the same answer for one statement more, whatever the number.
    def bare(c, attempts):
        return health.holding_turns(c, [{key: a[key] for key in ("id", "bot_id", "since")} for a in attempts])

    same, ran = held(app, bare)
    assert same == found
    assert len([sql for sql in ran if sql.startswith("SELECT id,task_id FROM attempts WHERE id IN (")]) == 1
    assert len(ran) == len(held(app, health.holding_turns)[1]) + 1
    assert held(app, lambda c, _: health.holding_turns(c, [])) == ([], [])


def test_more_turns_run_no_more_statements(app, monkeypatch):
    ruled, rule = [], app.auth.task_sql
    monkeypatch.setattr(app.auth, "task_sql", lambda c, who: ruled.append(who.actor) or rule(c, who))
    counts = []
    for numbers in (range(2), range(2, 6)):
        for n in numbers:
            tid = task(app.api, "bot:ops", f"Task {n}")
            turn(app, n, *((tid, ()) if n % 2 else (None, (tid,))))
        found, holding = held(app, health.holding_turns)
        assert [row["task_title"] for row in found] == [f"Task {n}" for n in range(numbers.stop)]

        def shown(c, _, found=found):
            return health.visible_turns(c, found, CARA, app.auth)

        assert held(app, shown)[0] == found  # and which bots she may read is shared from here on
        ruled.clear()
        same, visible = held(app, shown)
        assert same == found and ruled == [CARA.actor]
        assert len([sql for sql in holding if sql.startswith("SELECT id,title,updated_at FROM tasks")]) == 1
        assert len([sql for sql in visible if sql.startswith("SELECT id FROM tasks WHERE id IN (")]) == 1
        counts.append((len(holding), len(visible)))
    assert counts[0] == counts[1]


def test_a_reader_is_told_only_the_bots_and_tasks_they_may_read(app, monkeypatch):
    ours = task(app.api, "bot:ops", "Ours")
    hidden = task(app.api, "bot:inbox", "Inbox work")  # the inbox bot is Ana's alone
    secret = task(app.api, "bot:ops", "Secret", private=True)
    turns = [
        {"run": f"a-{n}", "bot": bot, "name": bot, "since": OLD, "task": tid, "task_title": title}
        for n, (bot, tid, title) in enumerate(
            [("ops", ours, "Ours"), ("ops", hidden, "Inbox work"), ("ops", secret, "Secret"), ("ops", "", "")]
            + [("inbox", ours, "Ours"), ("ops", "gone", "Gone")]
        )
    ]

    def said(who, app_auth, turns=turns):
        with app.store.read_transaction() as c:
            found, seen = traced(c, lambda: health.visible_turns(c, turns, who, app_auth))
        assert [(row["run"], row["bot"], row["since"]) for row in found] == [
            (row["run"], row["bot"], row["since"]) for row in turns
        ]
        return [(row["name"], row["task"], row["task_title"]) for row in found], seen

    none = ("ops", "", "")
    assert said(CARA, app.auth)[0] == [("ops", ours, "Ours"), none, none, none, ("", "", ""), none]
    assert said(CARA, None) == ([("", "", "")] * len(turns), [])

    def refused(*_):
        raise AssertionError("no turn she may read names a task")

    monkeypatch.setattr(app.auth, "task_sql", refused)
    assert said(CARA, app.auth, turns[3:5])[0] == [none, ("", "", "")]
