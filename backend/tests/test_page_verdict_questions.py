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
from backend.item_sources import github as F
from backend.tests.helpers import engine as X
from backend.tests.helpers import stage_inputs as T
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
    calls = _jev(store, monkeypatch)
    assert [keys for _ref, keys in calls] == [sorted(p.key for p in PJ.CHECKS["qa"])]
    assert _standing(store, row, QA) == PASSED


def test_an_ok_shows_the_parts_of_the_check_its_pass_was_judged_by(store, monkeypatch):
    """A requirement edited to another check after its page passed: the pass, judged by the pinned rubric, still shows
    that rubric's parts, never parts of the check the requirement has now."""
    row, pinned = _setup(store, pages=(QA,))
    _jev(store, monkeypatch)
    page = pinned[QA]
    qa = [part.found for part in PJ.CHECKS["qa"] if part.found]
    with store.transaction() as c:
        assert V.checks_of(c, page["file_id"], page["version"]) == qa
        c.execute(
            "UPDATE requirements SET settings=json_set(settings, '$.rubric', ?) WHERE id=?",
            (S.SPEC_RUBRIC, page["requirement_id"]),
        )
    with store.read_transaction() as c:
        assert V.checks_of(c, page["file_id"], page["version"]) == qa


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
