"""The decision model check (`requirements.kind` 'check', backend/task_verdicts.py): judged last, once the rest of the
visit is met, against the task's snapshot; met only on a pass for the task as it is now; a failure wakes the owner once
per set of failed parts; a failed call is tried again, then is an error a person can push past. page_verdicts is never
touched.

Synthetic rows only (backend/tests/helpers/engine.py). The decision model is a fake engine (pipeline_judges.ENGINE).
"""

import json

import pytest

from backend import pipeline_judges as PJ
from backend import task_engine as E
from backend import task_requirements as R
from backend import task_verdicts as TV
from backend.store import H
from backend.tests.helpers import engine as X

OWNER = "bot:builder"
RUBRIC = "The request says who the change is for and how to tell it worked."
STAGES = (
    {
        "name": "Spec",
        "owner": OWNER,
        "requirements": [{"kind": "owner_done"}, {"kind": "check", "settings": {"rubric": RUBRIC}}],
    },
    {"name": "Build", "owner": OWNER, "requirements": [{"kind": "owner_done"}]},
)
SPEC, BUILD = "flow-spec", "flow-build"


def _engine(p, calls=None):
    def ask(model, state, questions, label):
        if calls is not None:
            calls.append(state)
        return {"p": p, "reason": "Says who and how", "model": model, "cost_usd": 0.01}

    return ask


@pytest.fixture
def store(company):
    with company.transaction() as c:
        X.bot(c, "builder")
        X.pipeline(c, "flow", "Flow", STAGES)
    return company


def _check(c, row):
    return next(s for s in R.standings(c, E.task(c, row["id"])) if s.requirement["kind"] == "check")


def _task(store, done=True):
    with store.transaction() as c:
        row = X.new_task(c, OWNER, "Importer for Acme invoices", pipeline_id="flow")
        if done:
            X.say_done(c, row)
        return E.task(c, row["id"])


def test_a_check_waits_for_the_rest_then_the_model_and_a_pass_moves_the_task_on(store, monkeypatch):
    row = _task(store, done=False)
    with store.transaction() as c:
        standing = _check(c, row)
        assert (standing.state, standing.on, standing.line) == (R.WAITING, R.JEV, TV.AFTER_REST)
        assert TV.scan(c) == 0, "judged last: nothing is owed while the rest is not met"
        X.say_done(c, E.task(c, row["id"]))
        assert (_check(c, row).line) == TV.CHECKING
    calls = []
    monkeypatch.setattr(PJ, "ENGINE", _engine(0.95, calls))
    assert TV.run(store, H.shift(H.now(), seconds=1)) == 1
    (state,) = calls
    assert state["requirement"]["rubric"] == RUBRIC
    with store.read() as c:
        assert E.task(c, row["id"])["stage_id"] == BUILD
        assert "decision_check" in X.events(c, row["id"])
        assert c.execute("SELECT count(*) FROM page_verdicts").fetchone()[0] == 0, "page_verdicts is untouched"
    assert TV.run(store, H.shift(H.now(), seconds=2)) == 0, "judged once"


def test_a_pass_holds_only_for_the_task_as_it_was_judged(store, monkeypatch):
    row = _task(store)
    monkeypatch.setattr(PJ, "ENGINE", _engine(0.95))
    with store.transaction() as c:
        c.execute("UPDATE stages SET by_hand=1 WHERE id=?", (SPEC,))
    TV.run(store, H.shift(H.now(), seconds=1))
    with store.transaction() as c:
        assert _check(c, row).state == R.MET
        c.execute("UPDATE tasks SET title=? WHERE id=?", ("Importer for every customer", row["id"]))
        assert _check(c, row).line == TV.CHECKING, "a changed task is judged again"


def test_a_fail_wakes_the_owner_once_per_set_of_failed_parts(store):
    row = _task(store)
    with store.transaction() as c:
        c.execute("UPDATE stages SET by_hand=1 WHERE id=?", (SPEC,))
        requirement = _check(c, row).requirement
        visit = E.task(c, row["id"])["visit"]["id"]

        def failed(digest, parts):
            made = TV.owe(c, "requirement", requirement["id"], row["id"], visit, digest, "k", {})
            saved = TV.record(c, made["id"], {"verdict": "not_met", "failed_parts": parts, "reason": "Missing"})
            return TV.nudge(c, saved)

        assert failed("d1", ["who"]) == "wake"
        assert failed("d2", ["who"]) == "note", "the same failure again is a quiet note"
        assert failed("d3", ["how", "who"]) == "wake", "a new set of failed parts wakes again"
        kinds = c.execute("SELECT failed_key, kind FROM task_verdict_wakes ORDER BY created_at, failed_key").fetchall()
        assert {tuple(k) for k in kinds} == {("who", "wake"), ("who", "note"), ("how,who", "wake")}


def test_a_failed_call_is_tried_again_then_is_an_error_on_the_owner(store):
    row = _task(store)
    with store.transaction() as c:
        c.execute("UPDATE stages SET by_hand=1 WHERE id=?", (SPEC,))
        TV.scan(c)
        (verdict_id,) = c.execute("SELECT id FROM task_verdicts WHERE task_id=?", (row["id"],)).fetchone()
        for n in range(TV.TRIES):
            saved = TV.record(c, verdict_id, {"failed": True, "reason": "Timed out"})
            assert saved["verdict"] == ("error" if n == TV.TRIES - 1 else "pending")
            assert saved["due_at"] is None or saved["due_at"] > H.now(), "tried again later, never at once"
        standing = _check(c, row)
        assert (standing.state, standing.on, standing.line) == (R.NOT_MET, OWNER, TV.COULD_NOT)


def test_a_check_with_no_question_is_on_the_owner_and_owes_nothing(store):
    with store.transaction() as c:
        c.execute("UPDATE requirements SET settings=? WHERE kind='check'", (json.dumps({}),))
    row = _task(store)
    with store.transaction() as c:
        standing = _check(c, row)
        assert (standing.state, standing.line) == (R.NOT_MET, TV.NO_RUBRIC)
        assert TV.scan(c) == 0
