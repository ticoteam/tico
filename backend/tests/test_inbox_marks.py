"""A person's Inbox marks (backend/inbox_marks.py) and the migration that made them the one store of Needs-you snoozes.

Guards: every `ask_snoozes` row moves to `inbox_marks` under the ref the Inbox and Needs you both read, with its version,
and the old table goes (no second store to drift from); the table refuses a row whose state and its fields disagree;
the garbage collection removes only rows that hold nothing now and never a pin or a current Done on a thread that
still mentions the person. Fictional people only."""

import importlib
import sqlite3

import pytest

from backend import inbox_marks as M
from backend import threads
from backend.store import H
from backend.tests.helpers.thread_attention import members_thread

MIGRATION = importlib.import_module("backend.migrations.20261205234103_inbox_marks")
ASK_SNOOZES = """
CREATE TABLE ask_snoozes (
  id INTEGER PRIMARY KEY, person_id TEXT NOT NULL, visit_id TEXT NOT NULL, requirement_id TEXT NOT NULL,
  task_id TEXT NOT NULL, asked_at TEXT NOT NULL, ask_version TEXT NOT NULL, snoozed_until TEXT NOT NULL,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL
)
"""
NOW = "2026-12-05T00:00:00.000000Z"
LATER = "2026-12-06T00:00:00.000000Z"


def test_the_migration_moves_every_snooze_under_the_inboxs_ref_and_drops_the_old_table():
    conn = sqlite3.connect(":memory:")
    conn.execute(ASK_SNOOZES)
    rows = [
        ("human:ben", "v1", "r1", "t1", NOW, "hash-1"),  # an ask on a task
        ("human:ben", "qmark", "mark-1", "t1", NOW, ""),  # a bot's ❓
        ("human:ana", "goal", "proposal:p1", "", NOW, NOW),  # a goal's decision
        ("human:ana", "tico_ok", "card-1", "", NOW, "card-1"),  # a Confirm card
    ]
    conn.executemany(
        "INSERT INTO ask_snoozes (person_id, visit_id, requirement_id, task_id, asked_at, ask_version, snoozed_until, "
        "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
        [(*r, LATER, NOW, NOW) for r in rows],
    )
    MIGRATION.up(conn)
    moved = conn.execute(
        "SELECT person_id, item_ref, state, until, at_version, state_at, pinned, by FROM inbox_marks ORDER BY item_ref"
    ).fetchall()
    # state_at is when it was snoozed (the old row's updated_at): Needs you's early wake reads it
    assert moved == [
        ("human:ben", "ask:v1:r1", "snoozed", LATER, f"{NOW}|hash-1", NOW, 0, "human:ben"),
        ("human:ana", "goal:proposal:p1", "snoozed", LATER, f"{NOW}|{NOW}", NOW, 0, "human:ana"),
        ("human:ben", "qmark:mark-1", "snoozed", LATER, f"{NOW}|", NOW, 0, "human:ben"),
        ("human:ana", "tico_ok:card-1", "snoozed", LATER, f"{NOW}|card-1", NOW, 0, "human:ana"),
    ]
    assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='ask_snoozes'").fetchone() is None
    MIGRATION.up(conn)
    assert conn.execute("SELECT count(*) FROM inbox_marks").fetchone()[0] == 4, "a second run changes nothing"


def test_the_table_refuses_a_state_without_its_fields():
    conn = sqlite3.connect(":memory:")
    MIGRATION.up(conn)
    insert = (
        "INSERT INTO inbox_marks (id, person_id, item_ref, state, until, at_version, state_at, pinned, by, created_at, "
        "updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)"
    )
    for bad in (
        ("snoozed", None, "v", NOW),
        ("done", LATER, "v", NOW),
        ("done", None, None, NOW),
        (None, None, "v", None),
        ("x", None, "v", NOW),
        ("done", None, "v", None),  # a state with no time it was set
        (None, None, None, NOW),
    ):
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(insert, ("id-" + str(bad), "human:ben", "thread:t", *bad, 0, "human:ben", NOW, NOW))
    conn.execute(
        insert, ("ok", "human:ben", "thread:t", None, None, None, None, 1, "human:ben", NOW, NOW)
    )  # a pin alone


def _mark(c, ref, state=None, until=None, version=None, pinned=0, person="human:ben"):
    c.execute(
        "INSERT INTO inbox_marks (id, person_id, item_ref, state, until, at_version, state_at, pinned, by, created_at, "
        "updated_at) VALUES (lower(hex(randomblob(16))),?,?,?,?,?,?,?,?,?,?)",
        (person, ref, state, until, version, H.now() if state else None, pinned, person, H.now(), H.now()),
    )


def test_collect_removes_only_what_holds_nothing_and_never_a_pin_or_a_current_done(api):
    current = members_thread(api, members=("human:ben",), title="Current")
    moved = members_thread(api, members=("human:ben",), title="Moved")
    closed = members_thread(api, members=("human:ben",), title="Closed")
    with api.app.state.store.transaction() as c:
        for tid in (current, moved, closed):
            threads.post(c, "human:cara", tid, "@ben the lease?")
    with api.app.state.store.transaction() as c:
        found = c.execute("SELECT id FROM conversations WHERE id IN (?,?,?)", (current, moved, closed)).fetchall()
        assert len(found) == 3
        from backend import inbox_threads

        now_at = inbox_threads.versions(c, [current, moved, closed])
        _mark(c, "thread:" + current, "done", None, now_at[current])
        _mark(c, "thread:" + moved, "done", None, now_at[moved])
        _mark(c, "thread:" + closed, "done", None, now_at[closed])
        _mark(c, "ask:v:old", "snoozed", H.shift(H.now(), minutes=-1), "a|b")  # its time came
        _mark(c, "ask:v:pinned", "snoozed", H.shift(H.now(), minutes=-1), "a|b", pinned=1)
        _mark(c, "ask:v:later", "snoozed", H.shift(H.now(), days=1), "a|b")
    with api.app.state.store.transaction() as c:
        threads.post(c, "human:cara", moved, "And the deposit?")  # a new version: the Done holds nothing now
        c.execute("UPDATE conversations SET closed_at=? WHERE id=?", (H.shift(H.now(), days=-31), closed))
    with api.app.state.store.transaction() as c:
        gone = M.collect(c, "human:ben")
        kept = sorted(r[0] for r in c.execute("SELECT item_ref FROM inbox_marks"))
    assert gone == 3
    assert kept == ["ask:v:later", "ask:v:pinned", "thread:" + current]
