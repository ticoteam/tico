"""A stored Jev verdict holds an active page requirement only under the check that produced it (task #5994, decision
G5993): the verdict key (backend/page_verdicts.py `rubric_hash`) carries a fingerprint of the questions Jev is asked
for the requirement and the scoring that turns its answers into a verdict (backend/pipeline_judges.py `fingerprint`).
A pinned page whose check changed since it was judged is owed one new verdict through the Jev step's own queue, with no
page edit or attach; a left visit, its verdict and a person's OK stay as they were.

Synthetic rows only (backend/tests/helpers/engine.py). Jev is a fake engine (pipeline_judges.ENGINE); never a model.
"""

import hashlib
import json

import pytest

from backend import answers as A
from backend import page_verdicts as V
from backend import pipeline_judges as PJ
from backend import pipeline_settings as S
from backend import task_engine as E
from backend import task_pages as P
from backend import task_requirements as R
from backend.blobs import Blobs
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers.page_requirement import _page

ANA, BEN = X.ANA, "human:ben"
WRITER = "bot:writer"
QA, SPEC = "QA report", "Spec page"


@pytest.fixture
def store(company):
    company.blobs = Blobs(company.settings)
    with company.transaction() as c:
        for slug in ("writer", "manager"):
            X.bot(c, slug)
    return company


def _pipeline(c, who_oks="none", person=None):
    """One stage holding a QA page (Tico's QA check), a Spec page (Tico's Spec check) and the owner's done, so a met
    page leaves the task in the stage: the page requirements stay active."""
    X.pipeline(
        c,
        "eng",
        "Engineering",
        (
            {
                "name": "QA",
                "owner": WRITER,
                "requirements": [
                    {
                        "kind": "page",
                        "line": QA,
                        "settings": {"rubric": S.QA_RUBRIC},
                        "who_oks": who_oks,
                        "person": person,
                    },
                    {"kind": "page", "line": SPEC, "settings": {"rubric": S.SPEC_RUBRIC}},
                    {"kind": "owner_done"},
                ],
            },
        ),
        manager="bot:manager",
    )


def _task(c):
    return X.new_task(c, ANA, "Importer", "eng", assignee=WRITER)


def _attach(c, row, requirement, ref):
    return P.attach(c, row["id"], requirement, ref, WRITER, seen_version=E.task(c, row["id"])["version"])


def _setup(store, who_oks="none", person=None, pages=(QA, SPEC)):
    with store.transaction() as c:
        _pipeline(c, who_oks, person)
        row = _task(c)
        pinned = {name: _attach(c, row, name, "page:" + _page(c, store)[0]) for name in pages}
    return row, pinned


def _engine(calls, low=()):
    """Jev: every part of a check is there (0.95) except the part keys in `low` (0.05). Each call's asked part keys go in
    `calls`."""

    def ask(model, state, questions, label):
        keys = sorted(q.removeprefix("part_") for q in questions if q.startswith("part_"))
        calls.append((state["attachment"]["source"], keys))
        parts = {key: (0.05 if key in low else 0.95) for key in keys}
        return {"p": min(parts.values(), default=0.95), "parts": parts, "model": model, "cost_usd": 0.01}

    return ask


def _jev(store, monkeypatch, low=()):
    """Two beats of the Jev step: the first owes what a changed check made stale, the second judges it."""
    calls = []
    monkeypatch.setattr(PJ, "ENGINE", _engine(calls, low))
    for _ in range(2):
        V.run(store, H.shift(H.now(), seconds=1))
    return calls


def _standing(store, row, name):
    with store.read() as c:
        task = E.task(c, row["id"])
        found = next(s for s in R.standings(c, task) if R.name_of(s.requirement) == name)
        return found.state, found.on, found.line


def _tighten(monkeypatch, check="qa"):
    """A part added to one of Tico's checks: what a deploy that changes the check's questions does."""
    extra = PJ.Part("canary", "says how the change was canaried", "No canary found.", "Can't tell the canary.")
    monkeypatch.setitem(PJ.CHECKS, check, (*PJ.CHECKS[check], extra))


def _verdicts(store, page):
    with store.read() as c:
        return [
            dict(r)
            for r in c.execute(
                "SELECT * FROM page_verdicts WHERE file_id=? AND version=? ORDER BY created_at, id",
                (page["file_id"], page["version"]),
            ).fetchall()
        ]


PASSED = (R.MET, None, "Decision model passed it")
CHECKING = (R.WAITING, R.JEV, "Decision model is checking")


def test_the_key_moves_with_the_checks_questions_and_scoring_and_with_nothing_else():
    """The key of a check is the same whenever its questions and scoring are; a part, a part's bar, the check's bar
    or the shared question set changes it; another check's change leaves it."""
    qa = V.rubric_hash(S.QA_RUBRIC, {"task": "t"})
    assert V.rubric_hash(S.QA_RUBRIC, {"task": "t"}) == qa, "deterministic"
    spec = V.rubric_hash(S.SPEC_RUBRIC, {"task": "t"})
    mp = pytest.MonkeyPatch()
    try:
        _tighten(mp, "qa")
        assert V.rubric_hash(S.QA_RUBRIC, {"task": "t"}) != qa, "a part added"
        assert V.rubric_hash(S.SPEC_RUBRIC, {"task": "t"}) == spec, "another check keeps its key"
    finally:
        mp.undo()
    assert V.rubric_hash(S.QA_RUBRIC, {"task": "t"}) == qa, "back to the same questions, the same key"
    with pytest.MonkeyPatch.context() as mp:
        mp.setitem(PJ.BARS, "qa", (0.7, PJ.NOT_MET_AT))
        assert V.rubric_hash(S.QA_RUBRIC, {"task": "t"}) != qa, "the check's bar"
    with pytest.MonkeyPatch.context() as mp:
        first = PJ.CHECKS["qa"][0]
        stricter = PJ.Part(first.key, first.ask, first.missing, first.unclear, first.found, first.needs, 0.9)
        mp.setitem(PJ.CHECKS, "qa", (stricter, *PJ.CHECKS["qa"][1:]))
        assert V.rubric_hash(S.QA_RUBRIC, {"task": "t"}) != qa, "a part's own bar"
    with pytest.MonkeyPatch.context() as mp:
        _reword(mp)
        assert V.rubric_hash(S.QA_RUBRIC, {"task": "t"}) != qa, "the shared question every part is built from"
        assert V.rubric_hash("A rubric of our own.", {"task": "t"}) != V.rubric_hash(
            "A rubric of our own.", {"task": "t"}, questions=""
        )


def test_tightening_a_check_replaces_an_old_pass_with_one_new_verdict(store, monkeypatch):
    row, pinned = _setup(store)
    _jev(store, monkeypatch)
    assert _standing(store, row, QA) == PASSED
    assert _standing(store, row, SPEC) == PASSED

    _tighten(monkeypatch)
    assert _standing(store, row, QA) == CHECKING, "the old pass no longer holds, with no edit or attach"
    assert _standing(store, row, SPEC) == PASSED, "an unchanged check keeps its result"
    calls = _jev(store, monkeypatch, low=("canary",))
    assert calls == [
        (f"page:{pinned[QA]['file_id']}@{pinned[QA]['version']}", sorted([p.key for p in PJ.CHECKS["qa"]]))
    ], "one call, for the changed check only, asked the new part"
    state, on, line = _standing(store, row, QA)
    assert (state, on) == (R.NOT_MET, WRITER) and "No canary found." in line
    old, new = _verdicts(store, pinned[QA])
    assert old["verdict"] == "met" and new["verdict"] == "not_met", "the old verdict is kept as it was"
    with store.read() as c:
        pin = H._one(c, "SELECT * FROM requirement_pages WHERE id=?", (pinned[QA]["id"],))
    assert (pin["rubric_hash"], pin["replaced_at"]) == (pinned[QA]["rubric_hash"], None), "the pin is as attached"


def test_reverting_a_check_never_reuses_the_stricter_verdict(store, monkeypatch):
    with pytest.MonkeyPatch.context() as strict:
        _tighten(strict)
        row, pinned = _setup(store, pages=(QA,))
        _jev(store, monkeypatch, low=("canary",))
        assert _standing(store, row, QA)[0] == R.NOT_MET
    assert _standing(store, row, QA) == CHECKING, "the stricter send-back does not hold under the looser check"
    calls = _jev(store, monkeypatch, low=("canary",))
    assert [keys for _ref, keys in calls] == [sorted(p.key for p in PJ.CHECKS["qa"])]
    assert _standing(store, row, QA) == PASSED


def test_going_back_to_the_same_questions_reuses_the_verdict_given_under_them(store, monkeypatch):
    row, pinned = _setup(store, pages=(QA,))
    _jev(store, monkeypatch)
    with pytest.MonkeyPatch.context() as strict:
        _tighten(strict)
        _jev(store, monkeypatch, low=("canary",))
        assert _standing(store, row, QA)[0] == R.NOT_MET
    assert _standing(store, row, QA) == PASSED, "the verdict given under these exact questions stands"
    assert _jev(store, monkeypatch) == [], "and no call is made"
    assert len(_verdicts(store, pinned[QA])) == 2


def test_evaluating_again_and_again_owes_one_verdict_per_key(store, monkeypatch):
    row, pinned = _setup(store)
    _jev(store, monkeypatch)
    _tighten(monkeypatch)
    monkeypatch.setattr(PJ, "judge_many", lambda _store, jobs: [{"failed": True, "reason": "down"} for _ in jobs])
    for _ in range(3):
        V.run(store, H.shift(H.now(), seconds=1))
        _standing(store, row, QA)
    owed = [v for v in _verdicts(store, pinned[QA]) if v["verdict"] is None]
    assert len(owed) == 1, "one verdict owed for the new key, retried on the queue's own back-off"
    assert owed[0]["tries"] == 1
    assert len(_verdicts(store, pinned[SPEC])) == 1, "the unchanged check owes nothing"


def test_a_pin_from_before_the_fingerprint_is_checked_again_once(store, monkeypatch):
    """A page pinned and passed under the key without a question fingerprint is unverified on an active gate: one new
    verdict, then it holds."""
    row, pinned = _setup(store, pages=(QA,))
    page = pinned[QA]
    judged = json.loads(page["judged_against"])
    legacy = hashlib.sha256(
        json.dumps(
            {"rubric": judged["rubric"].strip(), "context": judged["context"]}, sort_keys=True, separators=(",", ":")
        ).encode()
    ).hexdigest()
    with store.transaction() as c:
        c.execute("DELETE FROM page_verdicts WHERE file_id=?", (page["file_id"],))
        c.execute("UPDATE requirement_pages SET rubric_hash=? WHERE id=?", (legacy, page["id"]))
        owed = V.owe(c, page["file_id"], page["version"], legacy)
        V.record(c, owed["id"], {"verdict": "met", "p": 0.9, "reason": "ok"})
    assert _standing(store, row, QA) == CHECKING
    assert len(_jev(store, monkeypatch)) == 1
    assert _standing(store, row, QA) == PASSED
    assert _jev(store, monkeypatch) == [], "once"


def test_a_left_visit_and_a_persons_ok_stay_as_they_were(store, monkeypatch):
    row, pinned = _setup(store, who_oks="people_only", pages=(QA,))
    rid = pinned[QA]["requirement_id"]
    _jev(store, monkeypatch)
    with store.transaction() as c:
        A.answer(c, row["id"], rid, BEN, "ok", "Looks right")
    assert _standing(store, row, QA)[0] == R.MET
    with store.read() as c:
        assert V.checks_of(c, pinned[QA]["file_id"], pinned[QA]["version"]), "a pass shows the parts it was asked"
    _tighten(monkeypatch)
    assert _standing(store, row, QA)[0] == R.MET, "the person's OK stands"
    with store.read() as c:
        assert V.checks_of(c, pinned[QA]["file_id"], pinned[QA]["version"]) == [], (
            "an old pass is not shown as passing a part added since"
        )
    with store.transaction() as c:
        E.move(c, row["id"], "eng-done", ANA, why="Shipped")
        visit = H._one(c, "SELECT * FROM visits WHERE id=?", (pinned[QA]["visit_id"],))
    assert visit["left_at"]
    before = _verdicts(store, pinned[QA])
    assert _jev(store, monkeypatch) == [], "a left visit is not judged again"
    assert _verdicts(store, pinned[QA]) == before


def _reword(monkeypatch):
    """The shared question every part is built from, reworded: a change to every check's questions, not its scoring."""
    shared = PJ.J.load_set(PJ.QUESTION_SET)
    reworded = {**shared, "questions": {"met": {**shared["questions"]["met"], "instructions": "Reworded."}}}
    monkeypatch.setattr(PJ.J, "load_set", lambda name, *a, **k: reworded)


def test_a_pass_in_flight_when_the_questions_change_does_not_hold_the_gate(store, monkeypatch):
    row, pinned = _setup(store, pages=(QA,))
    calls = []
    inner = _engine(calls)

    def deploy_meanwhile(model, state, questions, label):
        _reword(monkeypatch)  # the questions change while the call is out
        return inner(model, state, questions, label)

    monkeypatch.setattr(PJ, "ENGINE", deploy_meanwhile)
    V.run(store, H.shift(H.now(), seconds=1))
    assert [v["verdict"] for v in _verdicts(store, pinned[QA])] == ["met"], "recorded under the key it was asked"
    assert _standing(store, row, QA) == CHECKING, "but it does not pass the gate under the new questions"
    with store.read() as c:
        assert "jev_verdict" not in X.events(c, row["id"]), "nor nudge the task"
    assert len(_jev(store, monkeypatch)) == 1
    assert _standing(store, row, QA) == PASSED
