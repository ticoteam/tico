"""A task write holds the single write lock, so it asks for what it needs once: a done judges the stage's needs only after
the owner's own "done" is written, the checks around a done, a move or a hand-over read no tags (their answer does), and
a retry finds the tasks its saved answer names, and checks who may read them now, without a tag."""

import sys
from pathlib import Path

import pytest

from backend import answers as A
from backend import task_calls as TC
from backend import task_engine as E
from backend import task_requirements as R
from backend.auth import Identity
from backend.store import H, Problem
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import headers, post
from backend.tests.helpers.claim_statements import traced
from backend.tests.helpers.task_moves_routes import as_bot

ANA, BEN = X.ANA, "human:ben"
BUILD = (
    {
        "name": "Build",
        "owner": "bot:builder",
        "requirements": [{"kind": "owner_done"}, {"kind": "ok", "person": BEN, "line": "OK the build"}],
    },
    {"name": "Review", "owner": "bot:reviewer", "requirements": [{"kind": "ok", "person": ANA, "line": "OK it"}]},
)


@pytest.fixture
def c(company):
    with company.transaction() as conn:
        for slug in ("builder", "reviewer", "filer"):
            X.bot(conn, slug)
        yield conn


@pytest.fixture
def build(c):
    """(a task in Build, its owner's "done", Ben's OK)"""
    done, ok = X.pipeline(c, "eng", "Engineering", BUILD)["requirements"]["Build"]
    return X.new_task(c, ANA, "Build the importer", "eng"), done, ok


def _answers(c, row):
    return [
        tuple(r)
        for r in c.execute(
            "SELECT requirement_id, by_id, answer FROM answers WHERE visit_id=? ORDER BY rowid", (row["visit"]["id"],)
        )
    ]


@pytest.mark.parametrize("ok_first,stage", [(False, "Build"), (True, "Review")])
def test_a_done_judges_the_stage_only_once_the_done_is_written(c, build, monkeypatch, ok_first, stage):
    row, done, ok = build
    if ok_first:
        A.answer(c, row["id"], ok, BEN, "ok")
    said, original = [], R.standings  # for each time Build is judged: whether the owner had said done by then

    def judged(conn, task):
        if task["visit"] and task["visit"]["id"] == row["visit"]["id"]:
            said.append((done, "bot:builder", "done") in _answers(conn, row))
        return original(conn, task)

    monkeypatch.setattr(R, "standings", judged)
    out = TC.task_done(c, "bot:builder", row["id"], "", row["version"])
    assert said and all(said)
    assert (out["status"], out["stage"]["name"]) == ("open", stage)
    assert _answers(c, row).count((done, "bot:builder", "done")) == 1
    if not ok_first:
        assert [s.state for s in original(c, out)] == [R.MET, R.WAITING]


@pytest.mark.parametrize("value,by", [("done", "bot:builder"), ("pushed_past", ANA)])
def test_a_done_already_met_moves_on_and_is_not_written_again(c, build, value, by):
    row, done, ok = build
    X.answer(c, row, done, value, by)
    X.answer(c, row, ok, "ok", BEN)
    before = _answers(c, row)
    out = TC.task_done(c, "bot:builder", row["id"], "", row["version"])
    assert out["stage"]["name"] == "Review" and _answers(c, row) == before


def test_a_done_by_someone_who_may_not_say_it_is_refused_with_what_is_missing(c, build):
    row, _, _ = build
    c.execute("UPDATE tasks SET requester_id='bot:filer' WHERE id=?", (row["id"],))  # works the task, does not own it
    with pytest.raises(H.Refused, match="task_not_met") as refused:
        TC.task_done(c, "bot:filer", row["id"], "", row["version"])
    assert len(refused.value.extra["missing"]) == 2
    assert _answers(c, row) == [] and E.task(c, row["id"])["stage"]["name"] == "Build"


def test_only_the_answer_of_a_task_write_reads_its_tags(api, monkeypatch):
    bot = as_bot(api)
    made = [post(api, "tasks", {"owner": o, "title": "Plan " + o, "body": "Pick a date."}) for o in ("ops", "ben")]
    asked, original = set(), H.hydrate_task_tags

    def hydrate(conn, rows):
        caller = sys._getframe(2).f_code  # who called H.task
        asked.add((Path(caller.co_filename).name, caller.co_name))
        return original(conn, rows)

    monkeypatch.setattr(H, "hydrate_task_tags", hydrate)

    def write(task, call, body, token):
        r = api.post(f"/api/v2/tasks/{task['id']}/{call}", json=body, headers=headers(token))
        assert r.status_code == 200, r.text
        return r.json()

    done = write(made[0], "done", {"note": "Booked the barn.", "version": made[0]["version"]}, bot)
    assert done["task"]["status"] == "done"
    given = write(made[1], "owner", {"owner": "cara", "why": "Cara runs offsites"}, "ana-test")
    assert given["task"]["owner_id"] == "human:cara"
    moved = write(made[1], "move", {"to": "closed", "why": "Not needed"}, "ana-test")
    assert moved["moved"] is True and moved["version"] == moved["task"]["version"] > given["task"]["version"]
    with api.app.state.store.read() as conn:  # the bot's done note went through its own check of the task
        notes = conn.execute("SELECT COUNT(*) FROM messages WHERE wake_key LIKE ?", (made[0]["id"] + ":%:done:%",))
        assert notes.fetchone()[0] == 1
    here = {name for file, name in asked if file in ("task_calls.py", "task_moves_routes.py")}
    assert "_answer" in here
    assert not here & {"run", "_open", "done_note", "_version", "_reassign"}  # `run`: task_calls._task_write


@pytest.mark.parametrize("named", ["url", "field", "row"])
def test_a_retry_checks_every_task_it_names_and_reads_no_tags(api, named):
    store = api.app.state.store
    tid = post(api, "tasks", {"owner": "cara", "title": "Plan the offsite", "body": "Pick a date."})["id"]
    ben, key = Identity(BEN, "human", "ben@acme.example"), H.new_id()
    operation = f"/api/v2/tasks/{tid}/done" if named == "url" else "/api/v2/made-up"
    result = {
        "url": {"ok": True},
        "field": {"made": [{"parent_id": tid}]},
        "row": {"task": {"id": tid, "owner_id": "human:cara", "requester_id": ANA}},
    }[named]

    def mutate():
        return store.mutate(ben, operation, key, {}, lambda c: writes.append(1) or result)

    writes = []
    assert mutate() == result
    with traced(api) as seen:
        assert mutate() == result
    assert writes == [1]
    assert [s for s in seen if "FROM idempotency" in s] and not [s for s in seen if "FROM task_tags" in s]
    with store.transaction() as c:
        c.execute("UPDATE tasks SET private=1 WHERE id=?", (tid,))
    with pytest.raises(Problem) as gone:
        mutate()
    assert (gone.value.code, gone.value.status) == ("not_found", 404) and writes == [1]
