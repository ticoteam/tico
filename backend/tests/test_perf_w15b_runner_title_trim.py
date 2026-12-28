"""Wave 15B: the computers' doorbell looks only past what it already rang, a title search finds what it did while reading
only the titles of the statuses asked for, and a task list and its delta are both trimmed."""

import sqlite3

import pytest

from backend import events as E
from backend import hubdb as H
from backend.tests.helpers.api import get

TITLES = {
    "t1": ("Fix the Login page", "open"),
    "t2": ("Login export for BILLING", "done"),
    "t3": ("Überblick: naïve report", "open"),
    "t4": ("100% _done_ x", "closed"),
    "t5": (None, "open"),
    "t6": ("billing", "open"),
}
STATUSES = (None, "", [], "open", "done", ["open", "done"], ("done", "closed"))


def steps(c, read):
    """(what `read` answers, how many SQLite VM steps it took)."""
    ran = [0]

    def tick():
        ran[0] += 1

    c.set_progress_handler(tick, 1)
    try:
        return read(), ran[0]
    finally:
        c.set_progress_handler(None, 0)


def add_tasks(c, rows):
    c.execute("DROP TRIGGER IF EXISTS tasks_enter_only")  # rows are born finished here
    c.executemany(
        "INSERT INTO tasks(id,title,status,requester_id,owner_id,private,created_at,updated_at) "
        "VALUES(?,?,?,'human:ana','human:ana',0,'2026-12-22T00:00:00Z','2026-12-22T00:00:00Z')",
        rows,
    )


@pytest.fixture
def log():
    """The change log: 2,000 runner rows this process has not looked at, the newest numbered 2000."""
    c = sqlite3.connect(":memory:")
    E.ensure(c)
    write(c, *["old"] * 2000)
    yield c
    c.close()


def write(c, *runners):
    c.executemany(
        "INSERT INTO changes(topic,subject_id,created_at) VALUES('runner',?,'2026-12-22')", [(r,) for r in runners]
    )


def test_a_streams_first_read_moves_the_shared_look_past_the_rows_it_rang_for(log):
    bell = E.RunnerDoorbell()
    everything, whole = steps(log, lambda: bell._news(log))
    assert everything == {"old": 2000}

    bell = E.RunnerDoorbell()
    bell.observe(E.runner_latest(log))
    assert bell.due("old", 1999) and bell.due("never-named", 1999), "every stream behind the ring is still due"
    found, few = steps(log, lambda: bell._news(log))
    assert found == {} and few * 20 < whole
    write(log, "b")
    assert bell._news(log) == {"b": 2001}, "another process's next write is found"


def test_a_ring_for_named_computers_leaves_another_processs_earlier_row_to_be_found(log):
    bell = E.RunnerDoorbell(subject_cap=2)
    bell.observe(2000)
    write(log, "theirs", "a", "b", "c")  # the first by another process, the rest rung here, past the cap of idle ones
    bell.ring_for({"a": 2002, "b": 2003, "c": 2004})
    assert len(bell._subjects) <= 2, "one was evicted"
    assert bell._news(log)["theirs"] == 2001


def test_a_title_search_finds_the_same_tasks_in_every_status_filter(api):
    with api.app.state.store.transaction() as c:
        add_tasks(c, [(tid, title, status) for tid, (title, status) in TITLES.items()])

    def lower(text):
        return "".join(ch.lower() if ch.isascii() else ch for ch in text)  # SQLite's lower() folds ASCII only

    with api.app.state.store.read() as c:
        for q in ("x", "in", "ogi", "LOGIN", "billing login", "Über", "über", "NAÏVE", "naïve", "%", "_", "zzz"):
            for status in STATUSES:
                named = [status] if status and isinstance(status, str) else list(status or ())
                expected = {
                    tid
                    for tid, (title, state) in TITLES.items()
                    if title is not None
                    and (not named or state in named)
                    and all(lower(word) in lower(title) for word in q.split())
                }
                for order in ("queue", "newest", "finished"):
                    found = {t["id"] for t in H.tasks(c, q=q, status=status, order=order)}
                    assert found & set(TITLES) == expected, (q, status, order)
                counts = H.tasks(c, q=q, status=status, per_stage=True, ids=list(TITLES))
                assert sum(counts.values()) == len(expected), (q, status)


def test_a_title_search_in_one_status_reads_no_other_statuss_titles(api):
    with api.app.state.store.transaction() as c:
        add_tasks(c, [(f"d{i}", f"Old work {i}", "done") for i in range(2000)] + [("o1", "Work now", "open")])
    with api.app.state.store.read() as c:
        assert H.tasks(c, q="warm", keys_only=True) == []
        found, few = steps(c, lambda: [r["id"] for r in H.tasks(c, q="work now", status="open", keys_only=True)])
        _, whole = steps(c, lambda: H.tasks(c, q="work now", keys_only=True))
    assert found == ["o1"] and few * 10 < whole


def test_a_list_and_its_delta_are_both_trimmed(api):
    start = get(api, "tasks")["cursor"]
    with api.app.state.store.transaction() as c:
        add_tasks(c, [("t1", "Trim me", "open")])

    def shown(query):
        return next(set(row) for row in get(api, "tasks?" + query)["tasks"] if row["id"] == "t1")

    for branch in ("", f"&changed_after={start}"):
        assert "links" in shown("limit=50" + branch)
        assert "links" not in shown("links=false" + branch)
        assert not {"public_title", "size", "done_at"} & shown("brief=true" + branch)


def test_a_title_search_with_no_match_reads_no_task_row_before_any_statistics(api):
    with api.app.state.store.transaction() as c:
        add_tasks(c, [(f"o{i}", f"Open work {i}", "open") for i in range(200)])
        c.execute("UPDATE tasks SET body=?", ("x" * 8000,))
    with api.app.state.store.read() as c:
        assert not c.execute("SELECT 1 FROM sqlite_schema WHERE name='sqlite_stat1'").fetchone()
        assert H.tasks(c, q="warm", keys_only=True) == []
        none, unnamed = steps(c, lambda: H.tasks(c, q="zzz", keys_only=True))
        same, named = steps(c, lambda: H.tasks(c, q="zzz", status="open", keys_only=True))
    # Every task is open, so naming the status must not add a walk of the open rows to the read of their titles.
    assert none == same == [] and named * 2 < unnamed * 3
