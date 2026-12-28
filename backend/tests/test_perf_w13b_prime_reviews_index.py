"""Needs you reads what a task's PRs' reviews covered only for the tasks whose ask can turn on it, together, and gives the
list each task read on its own gives; and it finds whom a page asks again from an index alone, not from every old answer.

Synthetic rows only; Jev is never a model."""

import re

import pytest

from backend import answers as A
from backend import read_cache
from backend import task_engine as E
from backend import task_pages as P
from backend import task_requirements as R
from backend import task_wakes as TW
from backend import waiting_on as W
from backend.blobs import Blobs
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers import stage_inputs as T
from backend.tests.helpers.page_requirement import _page, _say

ANA, BEN = X.ANA, "human:ben"
WRITER, REVIEWER = "bot:writer", "bot:reviewer"
READS = (R.REVIEWED_MANY_SQL, R.NEW_REVIEWED_MANY_SQL, R.REVIEWED_SQL, R.NEW_REVIEWED_SQL)


@pytest.fixture
def store(company):
    company.blobs = Blobs(company.settings)
    return company


def _pipeline(c, signoff):
    for slug in ("writer", "reviewer", "manager"):
        X.bot(c, slug)
    head = {"kind": "page", "line": "Review", "settings": {"at_head": True}}
    stages = (
        {"name": "Review", "owner": REVIEWER, "requirements": [head]},
        {"name": "QA", "owner": WRITER, "requirements": [{"kind": "page", "line": "QA page", **signoff}]},
        {"name": "Signed review", "owner": REVIEWER, "requirements": [{**head, "person": BEN}]},
    )
    X.pipeline(c, "eng", "Engineering", stages, manager="bot:manager")


def _attach(c, store, task_id, line, by):
    fid, _ = _page(c, store)
    seen = E.task(c, task_id)["version"]
    made = P.attach(c, task_id, line, "page:" + fid, by, seen_version=seen)
    _say(c, made, "met")
    return made["requirement_id"]


def _task(c, store, case, number):
    """A task whose page asks a person, by what its PR's reviews can say of it."""
    task_id = X.new_task(c, ANA, case, "eng", assignee=REVIEWER)["id"]
    if case != "no PR":
        T._link_pr(c, task_id, number, "aaa")
    if case == "review at head":
        E.move(c, task_id, "Signed review", ANA, "for the test")
        _attach(c, store, task_id, "Review", REVIEWER)
        return task_id
    if case in ("new commits", "new commits read"):
        _attach(c, store, task_id, "Review", REVIEWER)
        E.advance(c, task_id)
        T._push(c, number, "bbb")
    else:
        E.move(c, task_id, "QA", ANA, "for the test")
    rid = _attach(c, store, task_id, "QA page", WRITER)
    if case == "new commits read":
        A.answer(c, task_id, rid, REVIEWER, "ok", "Read bbb.", seen_version=E.task(c, task_id)["version"])
    return task_id


def _shape(statement):
    return re.sub(r"'(?:[^']|'')*'|\b\d+\b|\?", "?", " ".join(statement.split()))


def _read(store, task_ids, primed=False):
    """(everyone's Needs you, then each task's standings and unreviewed line; how often each of READS ran). `primed`:
    the snapshot read the tasks' waits without their reviews first."""
    seen: list[str] = []
    with store.read_transaction() as c:
        c.set_trace_callback(seen.append)
        if primed:
            W.prime(c, task_ids)
            assert not {_shape(s) for s in seen} & {_shape(sql) for sql in READS}
        needs = W.needs_by_person(c)
        rows = [E.task(c, task_id) for task_id in task_ids]
        standings = [R.standings(c, row) for row in rows]
        fresh = [TW._unreviewed(c, row, found) for row, found in zip(rows, standings, strict=True)]
        c.set_trace_callback(None)
    shapes = [_shape(s) for s in seen]
    return (needs, standings, fresh), [shapes.count(_shape(sql)) for sql in READS]


def _both(store, monkeypatch, task_ids):
    """`_read`, checked against the same read with nothing kept for the snapshot: each task's rows read on their own."""
    found, counts = _read(store, task_ids)
    with monkeypatch.context() as patched:
        patched.setattr(read_cache, "cache", lambda c: None)
        alone, _ = _read(store, task_ids)
    assert found == alone
    return found, counts


@pytest.mark.parametrize("signoff", [{"who_oks": "people_only"}, {"person": BEN}], ids=["people only", "named"])
@pytest.mark.parametrize(
    ("case", "counts", "on", "notices"),
    [
        ("no PR", [0, 0, 0, 0], "person", ()),
        ("review at head", [0, 0, 0, 0], "person", ()),
        ("never reviewed", [1, 0, 0, 0], "person", ()),
        ("new commits", [1, 1, 0, 0], REVIEWER, ()),
        (
            "new commits read",
            [1, 1, 0, 0],
            "person",
            ("reviewer reviewed the commits since the reviews: Read bbb.",),
        ),
    ],
)
def test_reviews_are_read_only_for_an_ask_that_turns_on_them(store, monkeypatch, signoff, case, counts, on, notices):
    with store.transaction() as c:
        _pipeline(c, signoff)
        task_id = _task(c, store, case, 12)
    (needs, ((standing,),), _), ran = _both(store, monkeypatch, [task_id])
    assert ran == counts
    assert (standing.state, standing.notices) == (R.WAITING, notices)
    asked = [n["task_id"] for items in needs.values() for n in items if n["kind"] == "ask"]
    if on == "person":
        assert standing.on in (None, BEN) and asked == [task_id]
    else:
        assert standing.on == on and asked == []


def test_a_mixed_list_reads_its_reviews_together_primed_before_or_not(store, monkeypatch):
    with store.transaction() as c:
        _pipeline(c, {"who_oks": "people_only"})
        cases = ("no PR", "review at head", "never reviewed", "new commits", "new commits read", "new commits read")
        ids = [_task(c, store, case, 20 + n) for n, case in enumerate(cases)]
    found, ran = _both(store, monkeypatch, ids)
    assert ran == [1, 1, 0, 0]
    assert _read(store, ids, primed=True) == (found, [1, 1, 0, 0])


def test_whom_a_page_asks_again_is_found_without_reading_old_answers(store):
    """The steps of `candidates`' own statement, over a task with a long history of others' answers."""
    seen: list[str] = []
    with store.transaction() as c:
        _pipeline(c, {"who_oks": "people_only"})
        task_id = _task(c, store, "new commits", 12)
        visit_id, rid = c.execute(
            "SELECT v.id, r.id FROM visits v JOIN requirements r ON r.stage_id=v.stage_id "
            "WHERE v.task_id=? AND v.left_at IS NOT NULL",
            (task_id,),
        ).fetchone()
        c.executemany(
            "INSERT INTO answers (id, visit_id, requirement_id, by_id, answer, notes, created_at) VALUES (?,?,?,?,?,?,?)",
            [(H.new_id(), visit_id, rid, WRITER if n else BEN, "no", "x" * 2000, H.now()) for n in range(120)],
        )
        c.set_trace_callback(seen.append)
        assert task_id in W.candidates(c, BEN)
        c.set_trace_callback(None)
        (sql,) = [s for s in seen if s.startswith("SELECT DISTINCT v.task_id FROM visits v JOIN answers a")]
        found, steps = _measured(c, sql)
        c.execute("DROP INDEX answers_visit_by")
        without, steps_without = _measured(c, sql)
    assert found == without == [(task_id,)]
    assert steps * 4 < steps_without, (steps, steps_without)


def _measured(c, sql):
    """(the rows of `sql`, the virtual machine steps it ran)."""
    steps = [0]

    def tick():
        steps[0] += 1

    c.set_progress_handler(tick, 1)
    try:
        return [tuple(row) for row in c.execute(sql).fetchall()], steps[0]
    finally:
        c.set_progress_handler(None, 0)
