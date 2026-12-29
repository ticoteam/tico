"""A stored Jev verdict holds an active page requirement only under the check that produced it (task #5994, decision
G5993): the verdict key (backend/page_verdicts.py `rubric_hash`) carries a fingerprint of the questions Jev is asked
for the requirement and the scoring that turns its answers into a verdict (backend/pipeline_judges.py `fingerprint`).
A pinned page whose check changed since it was judged is owed one new verdict through the Jev step's own queue, with no
page edit or attach; a left visit, its verdict and a person's OK stay as they were.

Synthetic rows only (backend/tests/helpers/engine.py). Jev is a fake engine (pipeline_judges.ENGINE); never a model.
"""

from contextlib import contextmanager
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
from backend.item_sources import github as F
from backend.tests.helpers import engine as X
from backend.tests.helpers import stage_inputs as T
from backend.tests.helpers.page_requirement import _page, _v
from backend.tests.helpers.page_requirement import _pipeline as _spec_pipeline, _task as _spec_task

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


def _engine(calls, p=0.95):
    """Jev answering p. Each call's page and asked question ids go in `calls`."""

    def ask(model, state, questions, label):
        calls.append((state["attachment"]["source"], sorted(questions)))
        return {"p": p, "model": model, "cost_usd": 0.01}

    return ask


def _jev(store, monkeypatch, p=0.95):
    """Two beats of the Jev step: the first owes what a changed check made stale, the second judges it."""
    calls = []
    monkeypatch.setattr(PJ, "ENGINE", _engine(calls, p))
    for _ in range(2):
        V.run(store, H.shift(H.now(), seconds=1))
    return calls


def _standing(store, row, name):
    with store.read() as c:
        task = E.task(c, row["id"])
        found = next(s for s in R.standings(c, task) if R.name_of(s.requirement) == name)
        return found.state, found.on, found.line


def _tighten(monkeypatch):
    """A stricter bar: what a deploy that changes how answers are scored does."""
    monkeypatch.setattr(PJ, "MET_AT", 0.97)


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


def test_the_key_moves_with_the_rubric_questions_and_scoring_and_with_nothing_else():
    """The key is the same whenever the rubric, the questions and the scoring are; the rubric's text, the bar or the
    shared question set changes it."""
    qa = V.rubric_hash(S.QA_RUBRIC, {"task": "t"})
    assert V.rubric_hash(S.QA_RUBRIC, {"task": "t"}) == qa, "deterministic"
    assert V.rubric_hash(S.SPEC_RUBRIC, {"task": "t"}) != qa, "another rubric"
    mp = pytest.MonkeyPatch()
    try:
        _tighten(mp)
        assert V.rubric_hash(S.QA_RUBRIC, {"task": "t"}) != qa, "the bar"
    finally:
        mp.undo()
    assert V.rubric_hash(S.QA_RUBRIC, {"task": "t"}) == qa, "back to the same scoring, the same key"
    with pytest.MonkeyPatch.context() as mp:
        _reword(mp)
        assert V.rubric_hash(S.QA_RUBRIC, {"task": "t"}) != qa, "the shared question"
        assert V.rubric_hash("A rubric of our own.", {"task": "t"}) != V.rubric_hash(
            "A rubric of our own.", {"task": "t"}, questions=""
        )


def test_tightening_the_bar_replaces_an_old_pass_with_one_new_verdict(store, monkeypatch):
    row, pinned = _setup(store, pages=(QA,))
    _jev(store, monkeypatch)
    assert _standing(store, row, QA) == PASSED

    _tighten(monkeypatch)
    assert _standing(store, row, QA) == CHECKING, "the old pass no longer holds, with no edit or attach"
    calls = _jev(store, monkeypatch, p=0.05)
    assert [ref for ref, _ in calls] == [f"page:{pinned[QA]['file_id']}@{pinned[QA]['version']}"], "one call"
    state, on, _line = _standing(store, row, QA)
    assert (state, on) == (R.NOT_MET, WRITER)
    old, new = _verdicts(store, pinned[QA])
    assert old["verdict"] == "met" and new["verdict"] == "not_met", "the old verdict is kept as it was"
    with store.read() as c:
        pin = H._one(c, "SELECT * FROM requirement_pages WHERE id=?", (pinned[QA]["id"],))
    assert (pin["rubric_hash"], pin["replaced_at"]) == (pinned[QA]["rubric_hash"], None), "the pin is as attached"


def test_reverting_a_check_never_reuses_the_stricter_verdict(store, monkeypatch):
    with pytest.MonkeyPatch.context() as strict:
        _tighten(strict)
        row, pinned = _setup(store, pages=(QA,))
        _jev(store, monkeypatch, p=0.05)
        assert _standing(store, row, QA)[0] == R.NOT_MET
    assert _standing(store, row, QA) == CHECKING, "the stricter send-back does not hold under the looser bar"
    assert len(_jev(store, monkeypatch)) == 1
    assert _standing(store, row, QA) == PASSED


def test_going_back_to_the_same_questions_reuses_the_verdict_given_under_them(store, monkeypatch):
    row, pinned = _setup(store, pages=(QA,))
    _jev(store, monkeypatch)
    with pytest.MonkeyPatch.context() as strict:
        _tighten(strict)
        _jev(store, monkeypatch, p=0.05)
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
    for name in (QA, SPEC):
        owed = [v for v in _verdicts(store, pinned[name]) if v["verdict"] is None]
        assert len(owed) == 1, "one verdict owed for the new key, retried on the queue's own back-off"
        assert owed[0]["tries"] == 1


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
    _tighten(monkeypatch)
    assert _standing(store, row, QA)[0] == R.MET, "the person's OK stands"
    with store.transaction() as c:
        E.move(c, row["id"], "eng-done", ANA, why="Shipped")
        visit = H._one(c, "SELECT * FROM visits WHERE id=?", (pinned[QA]["visit_id"],))
    assert visit["left_at"]
    before = _verdicts(store, pinned[QA])
    assert _jev(store, monkeypatch) == [], "a left visit is not judged again"
    assert _verdicts(store, pinned[QA]) == before


def _reword(monkeypatch):
    """The shared question reworded: a change to every rubric's questions, not its scoring."""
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


def test_questions_changed_between_choosing_a_page_and_asking_jev_record_nothing(store, monkeypatch):
    """The shared question set is read again when the Jev call is built (a registry reload). A verdict asked under other
    questions than its row is keyed by is never saved under that key: the row stays owed, and once the set is back, it
    is judged under the questions its key names."""
    row, pinned = _setup(store, pages=(QA,))
    calls = []
    monkeypatch.setattr(PJ, "ENGINE", _engine(calls))
    judge = PJ.judge_many

    def reload_meanwhile(store_, jobs):
        with pytest.MonkeyPatch.context() as mp:
            _reword(mp)  # the set reloads after the rows were chosen, before the call is built
            return judge(store_, jobs)

    monkeypatch.setattr(PJ, "judge_many", reload_meanwhile)
    V.run(store, H.shift(H.now(), seconds=1))
    assert calls == [], "not asked under questions its key does not name"
    assert [v["verdict"] for v in _verdicts(store, pinned[QA])] == [None], "and nothing saved under that key"
    monkeypatch.setattr(PJ, "judge_many", judge)
    assert len(_jev(store, monkeypatch)) == 1, "the set back as it was: judged once"
    assert [v["verdict"] for v in _verdicts(store, pinned[QA])] == ["met"]
    assert _standing(store, row, QA) == PASSED


def test_a_question_set_with_no_met_question_fails_through_the_retry_path(store, monkeypatch):
    """A broken shared set (no `met` question) keys a check as unreadable: attach and standings still read, a pass under
    the readable set no longer holds, and the Jev step fails its call and tries again later."""
    row, pinned = _setup(store, pages=(QA,))
    _jev(store, monkeypatch)
    monkeypatch.setattr(PJ.J, "load_set", lambda name, *a, **k: {"questions": {"unclear": {"instructions": "x"}}})
    assert _standing(store, row, QA) == CHECKING
    with store.transaction() as c:
        _attach(c, row, SPEC, "page:" + _page(c, store)[0])
    calls = _jev(store, monkeypatch)
    assert calls == [], "no call made with a set that has no question to ask"
    owed = [v for v in _verdicts(store, pinned[QA]) if v["verdict"] is None]
    assert len(owed) == 1 and owed[0]["tries"] == 1, "the call failed on the queue's own back-off"
    assert _standing(store, row, QA) == CHECKING


def test_a_rollback_before_the_pending_verdict_was_given_is_judged_at_once(store, monkeypatch):
    """A page owed a verdict, its check changed (its owed row put off as an orphan), then changed back before any
    verdict was given: the row it is keyed by again is due now, not a day later."""
    row, pinned = _setup(store, pages=(QA,))
    with pytest.MonkeyPatch.context() as strict:
        _tighten(strict)
        V.run(store, H.shift(H.now(), seconds=1))
    assert len(_verdicts(store, pinned[QA])) == 2, "the first key put off, the stricter one owed"
    assert len(_jev(store, monkeypatch)) == 1
    assert _standing(store, row, QA) == PASSED


def test_a_review_passed_on_its_recheck_still_counts_as_the_review_of_its_commit(company):
    """A Review page judged again because its check changed, and passed: it is the review of the commit it was attached
    at, so a commit pushed after it is one no bot reviewed (`_new_heads`), as after any passed review."""
    with company.transaction() as c:
        _product, eng = T._filed_engineering(c)
        T._move(c, eng, "engineering-build")
        T._link_pr(c, eng, 12, "aaa")
        T._push(c, 12, "aaa")
        T._move(c, eng, "engineering-review-2")
        task = E.task(c, eng)
        rid = c.execute(
            "SELECT id FROM requirements WHERE stage_id=? AND kind='page' AND withdrawn_at IS NULL", (task["stage_id"],)
        ).fetchone()[0]
        X.stub_document(c, eng, rid, "f-rev2", "bot:rev-b", 1)
        c.execute(
            "INSERT INTO requirement_pages (id, visit_id, requirement_id, file_id, version, item_versions, "
            "attached_by_id, rubric_hash, created_at) VALUES (?,?,?,'f-rev2',1,?,'bot:rev-b','before',?)",
            (H.new_id(), task["visit"]["id"], rid, json.dumps(F.heads(c, eng)), H.now()),
        )
        V.record(c, V.owe(c, "f-rev2", 1, "before")["id"], {"verdict": "not_met", "p": 0.1, "reason": "stale"})
    assert V.recheck(company) == 1
    with company.transaction() as c:
        owed = next(v for v in V.owed(c, H.shift(H.now(), seconds=1)) if v["file_id"] == "f-rev2")
        V.record(c, owed["id"], {"verdict": "met", "p": 0.9, "reason": "Reviewed"})
    with company.transaction() as c:
        T._push(c, 12, "bbb")
    with company.read_transaction() as c:
        assert R._new_heads(c, E.task(c, eng)) == [(f"{T.REPO}#12", "bbb")]


def test_a_page_carried_from_a_finished_visit_is_read_under_the_key_it_was_judged_by(store, monkeypatch):
    """A page brought back from Merge counts from the visit that finished with it (task_requirements.page_for), and the
    Jev step never judges a finished visit again: its verdict is read under the key it was judged by, not one it can
    never be owed. A pin of the open visit is read under its check now."""
    row, pinned = _setup(store, pages=(QA,))
    _jev(store, monkeypatch)
    page = pinned[QA]
    with store.transaction() as c:
        requirement = R.get(c, page["requirement_id"])
    _tighten(monkeypatch)
    with store.read_transaction() as c:
        assert R._verdict_key(c, page, requirement, "a later visit") == page["rubric_hash"]
        assert V.get(c, page["file_id"], page["version"], page["rubric_hash"])["verdict"] == "met"
        assert R._verdict_key(c, page, requirement, page["visit_id"]) == V.key_now(c, page, requirement)
        assert R._verdict_key(c, page, requirement, page["visit_id"]) != page["rubric_hash"]


def test_a_review_waiting_on_its_recheck_still_counts_as_the_review_of_its_commit(company):
    """A Review page passed, then owed again because its check changed: until the new verdict comes, the pass it had is
    still the review of the commit it was attached at."""
    with company.transaction() as c:
        _product, eng = T._filed_engineering(c)
        T._move(c, eng, "engineering-build")
        T._link_pr(c, eng, 12, "aaa")
        T._push(c, 12, "aaa")
        T._move(c, eng, "engineering-review-2")
        task = E.task(c, eng)
        rid = c.execute(
            "SELECT id FROM requirements WHERE stage_id=? AND kind='page' AND withdrawn_at IS NULL", (task["stage_id"],)
        ).fetchone()[0]
        X.stub_document(c, eng, rid, "f-rev2", "bot:rev-b", 1)
        c.execute(
            "INSERT INTO requirement_pages (id, visit_id, requirement_id, file_id, version, item_versions, "
            "attached_by_id, rubric_hash, created_at) VALUES (?,?,?,'f-rev2',1,?,'bot:rev-b','before',?)",
            (H.new_id(), task["visit"]["id"], rid, json.dumps(F.heads(c, eng)), H.now()),
        )
        V.record(c, V.owe(c, "f-rev2", 1, "before")["id"], {"verdict": "met", "p": 0.9, "reason": "Reviewed"})
    assert V.recheck(company) == 1
    with company.transaction() as c:
        T._push(c, 12, "bbb")
    with company.read_transaction() as c:
        assert R._new_heads(c, E.task(c, eng)) == [(f"{T.REPO}#12", "bbb")]


def test_a_verdict_given_while_its_page_waited_on_another_key_moves_the_task_once_the_check_is_back(store, monkeypatch):
    """A verdict recorded under the key a page had (a call already out when its check changed), then the check rolled
    back: the page is owed that key again, finds the verdict given, and its task is nudged as when a verdict comes."""
    row, pinned = _setup(store, pages=(QA,))
    page = pinned[QA]
    with pytest.MonkeyPatch.context() as strict:
        _tighten(strict)
        V.run(store, H.shift(H.now(), seconds=1))  # the page now waits on the stricter key
        with store.transaction() as c:
            first = V.get(c, page["file_id"], page["version"], page["rubric_hash"])
            V.record(c, first["id"], {"verdict": "met", "p": 0.9, "reason": "Passed"})
            assert "jev_verdict" not in X.events(c, row["id"])
    V.run(store, H.shift(H.now(), seconds=1))
    with store.read() as c:
        assert "jev_verdict" in X.events(c, row["id"])
    assert _standing(store, row, QA) == PASSED


def test_a_rollback_between_the_orphan_write_and_the_recheck_leaves_the_page_due(store, monkeypatch):
    """The Jev step puts a row off as an orphan while the check differs, and the check is back before its recheck
    write: the row a page waits on is due again, not a day later."""
    row, pinned = _setup(store, pages=(QA,))
    strict = pytest.MonkeyPatch()
    _tighten(strict)
    recheck = V.recheck

    def rolled_back_first(store_):
        strict.undo()
        return recheck(store_)

    monkeypatch.setattr(V, "recheck", rolled_back_first)
    V.run(store, H.shift(H.now(), seconds=1))
    monkeypatch.setattr(V, "recheck", recheck)
    assert len(_jev(store, monkeypatch)) == 1
    assert _standing(store, row, QA) == PASSED


def test_a_set_that_breaks_after_a_row_was_chosen_spends_none_of_its_tries(store, monkeypatch):
    """The question set becomes unreadable between choosing an owed row and asking Jev: that row's tries are untouched
    (its questions were never asked); the row owed under the unreadable set is the one that fails."""
    row, pinned = _setup(store, pages=(QA,))
    calls = []
    monkeypatch.setattr(PJ, "ENGINE", _engine(calls))
    judge = PJ.judge_many

    def broken_meanwhile(store_, jobs):
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(PJ.J, "load_set", lambda name, *a, **k: {"questions": {}})
            return judge(store_, jobs)

    monkeypatch.setattr(PJ, "judge_many", broken_meanwhile)
    V.run(store, H.shift(H.now(), seconds=1))
    (owed,) = _verdicts(store, pinned[QA])
    assert (owed["verdict"], owed["tries"], calls) == (None, 0, [])
    monkeypatch.setattr(PJ, "judge_many", judge)
    assert len(_jev(store, monkeypatch)) == 1
    assert _standing(store, row, QA) == PASSED


def test_a_review_passed_on_one_recheck_stays_the_review_after_the_next(company, monkeypatch):
    """A Review page sent back under the key it was attached at, passed on a recheck, then owed again under a third
    check: the pass in between is still the review of its commit, though it holds nothing for the check now."""
    with company.transaction() as c:
        _product, eng = T._filed_engineering(c)
        T._move(c, eng, "engineering-build")
        T._link_pr(c, eng, 12, "aaa")
        T._push(c, 12, "aaa")
        T._move(c, eng, "engineering-review-2")
        task = E.task(c, eng)
        rid = c.execute(
            "SELECT id FROM requirements WHERE stage_id=? AND kind='page' AND withdrawn_at IS NULL", (task["stage_id"],)
        ).fetchone()[0]
        X.stub_document(c, eng, rid, "f-rev2", "bot:rev-b", 1)
        c.execute(
            "INSERT INTO requirement_pages (id, visit_id, requirement_id, file_id, version, item_versions, "
            "attached_by_id, rubric_hash, created_at) VALUES (?,?,?,'f-rev2',1,?,'bot:rev-b','before',?)",
            (H.new_id(), task["visit"]["id"], rid, json.dumps(F.heads(c, eng)), H.now()),
        )
        V.record(c, V.owe(c, "f-rev2", 1, "before")["id"], {"verdict": "not_met", "p": 0.1, "reason": "stale"})
    assert V.recheck(company) == 1
    with company.transaction() as c:
        owed = next(v for v in V.owed(c, H.shift(H.now(), seconds=1)) if v["file_id"] == "f-rev2")
        V.record(c, owed["id"], {"verdict": "met", "p": 0.9, "reason": "Reviewed"})
    _reword(monkeypatch)
    assert V.recheck(company) == 1, "owed again under the reworded questions"
    with company.transaction() as c:
        T._push(c, 12, "bbb")
    with company.read_transaction() as c:
        assert R._new_heads(c, E.task(c, eng)) == [(f"{T.REPO}#12", "bbb")]


# A page verdict put off for a day as an orphan (no open task waited on it) is due again at once when the page is
# attached again, and the Jev step re-checks inside its write that nothing waits on a verdict before putting it off.


def _attached(store):
    """A page attached to a task's page requirement: its requirement_pages row, with the verdict owed on it."""
    with store.transaction() as c:
        _spec_pipeline(c)
        row = _spec_task(c)
        fid, _ = _page(c, store)
        page = P.attach(c, row["id"], "Spec page", "page:" + fid, WRITER, seen_version=_v(c, row))
    return page


def _verdict(store, page):
    with store.read() as c:
        found = V.get(c, page["file_id"], page["version"], page["rubric_hash"])
    assert found is not None
    return found


def test_owing_again_a_verdict_put_off_as_an_orphan_makes_it_due_now(store):
    page = _attached(store)
    later = H.shift(H.now(), hours=V.ORPHAN_WAIT_H)
    with store.transaction() as c:
        c.execute("UPDATE page_verdicts SET next_try_at=? WHERE id=?", (later, _verdict(store, page)["id"]))
        again = V.owe(c, page["file_id"], page["version"], page["rubric_hash"])
    assert again["next_try_at"] <= H.now(), "re-attached, it is judged now, not after the orphan's day"
    with store.read() as c:
        assert [r["id"] for r in V.owed(c, H.now())] == [again["id"]]


def test_owing_again_keeps_the_backoff_of_a_verdict_whose_call_failed(store):
    page = _attached(store)
    verdict = _verdict(store, page)
    with store.transaction() as c:
        V.record(c, verdict["id"], {"reason": "model down"}, failed=True)
        waited = V.get(c, page["file_id"], page["version"], page["rubric_hash"])
        assert waited["tries"] == 1 and waited["next_try_at"] > H.now()
        again = V.owe(c, page["file_id"], page["version"], page["rubric_hash"])
    assert again["next_try_at"] == waited["next_try_at"], "a failed call's retry wait is not cut short"


def test_owing_again_a_failed_verdict_put_off_as_an_orphan_waits_only_its_retry(store, monkeypatch):
    page = _attached(store)
    verdict = _verdict(store, page)
    frozen = H.now()
    monkeypatch.setattr(H, "now", lambda: frozen)  # owe clamps to now: one instant for record and owe
    with store.transaction() as c:
        V.record(c, verdict["id"], {"reason": "model down"}, failed=True)
        retry = V.get(c, page["file_id"], page["version"], page["rubric_hash"])["next_try_at"]
        later = H.shift(H.now(), hours=V.ORPHAN_WAIT_H)
        c.execute("UPDATE page_verdicts SET next_try_at=? WHERE id=?", (later, verdict["id"]))  # run's deferral
        again = V.owe(c, page["file_id"], page["version"], page["rubric_hash"])
    assert again["next_try_at"] == retry, "re-attached, it waits out its retry, not the orphan's day"


def test_a_page_attached_again_between_the_read_and_the_write_is_not_put_off(store, monkeypatch):
    """The Jev step reads an owed verdict nobody waits on, then a task attaches the page again before its write: the
    verdict stays due, so the task is not stalled for a day."""
    page = _attached(store)
    with store.transaction() as c:
        c.execute("UPDATE requirement_pages SET replaced_at=? WHERE id=?", (H.now(), page["id"]))
    real_read = store.read

    @contextmanager
    def read_then_attach():
        with real_read() as c:
            yield c
        monkeypatch.setattr(store, "read", real_read)  # once: the transaction below reads through it too
        with store.transaction() as c:  # the attach lands after the read, before the orphan write
            c.execute("UPDATE requirement_pages SET replaced_at=NULL WHERE id=?", (page["id"],))

    monkeypatch.setattr(store, "read", read_then_attach)
    monkeypatch.setattr(PJ, "judge_many", lambda _store, jobs: [{} for _ in jobs])
    now = H.now()
    assert V.run(store, now) == 0
    assert _verdict(store, page)["next_try_at"] <= now


def test_a_verdict_nobody_waits_on_is_put_off_for_a_day(store, monkeypatch):
    page = _attached(store)
    with store.transaction() as c:
        c.execute("UPDATE requirement_pages SET replaced_at=? WHERE id=?", (H.now(), page["id"]))
    monkeypatch.setattr(PJ, "judge_many", lambda _store, jobs: [{} for _ in jobs])
    now = H.now()
    assert V.run(store, now) == 0
    assert _verdict(store, page)["next_try_at"] == H.shift(now, hours=V.ORPHAN_WAIT_H)
