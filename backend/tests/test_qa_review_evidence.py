"""Task #6060, through the live Jev job: a QA page is judged against the task's accepted Review page and the second
reviews recorded on it (backend/qa_review_evidence.py), not on the QA page's word alone. The same QA page text meets the
check when the records agree with it, and not when a record contradicts it or is missing; the verdict key carries the
records, so a QA page judged before a record changed is judged again.

Synthetic rows only (backend/tests/helpers/engine.py). Jev is a fake engine (pipeline_judges.ENGINE) that reads the
records it is shown; never a model.
"""

import pytest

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

ANA = X.ANA
WRITER = "bot:writer"
QA, REVIEW = "QA report", "Review page"
QA_TEXT = (
    "<h1>QA</h1><p>Primary review, Reviewer 2 (Claude Opus 5.5): nothing blocking.</p>"
    "<p>Independent review (GPT-6.2 Sol): nothing blocking.</p>"
)
REVIEW_TEXT = "<h1>Review</h1><p>Reviewer 2, Claude Opus 5.5, primary review: nothing blocking.</p>"


@pytest.fixture
def store(company):
    company.blobs = Blobs(company.settings)
    with company.transaction() as c:
        for slug in ("writer", "manager"):
            X.bot(c, slug)
    return company


def _setup(store, second=None):
    """A stage holding the Review page and the QA report (and the owner's done, so the task stays): the Review page
    attached, then a recorded second review with `second` as its outcome (none when None), then the QA page."""
    with store.transaction() as c:
        X.pipeline(
            c,
            "eng",
            "Engineering",
            (
                {
                    "name": "QA",
                    "owner": WRITER,
                    "requirements": [
                        {"kind": "page", "line": REVIEW, "settings": {"rubric": S.REVIEW_RUBRIC}},
                        {"kind": "page", "line": QA, "settings": {"rubric": S.QA_RUBRIC}},
                        {"kind": "owner_done"},
                    ],
                },
            ),
            manager="bot:manager",
        )
        row = X.new_task(c, ANA, "Importer", "eng", assignee=WRITER)
        _attach(c, row, REVIEW, _page(c, store, REVIEW_TEXT)[0])
        child = None
        if second is not None:
            child = X.new_task(c, WRITER, "Second review: importer", parent=row["id"])
            c.execute(
                "INSERT INTO task_check_models (task_id, runtime, model, harness, role, created_at) "
                "VALUES (?,?,?,?,?,?)",
                (child["id"], "codex", "gpt-6.2-sol", "codex", "review", H.now()),
            )
            _outcome(c, child["id"], second)
        pin = _attach(c, row, QA, _page(c, store, QA_TEXT)[0])
    return row, pin, child


def _attach(c, row, requirement, fid):
    return P.attach(c, row["id"], requirement, "page:" + fid, WRITER, seen_version=E.task(c, row["id"])["version"])


def _outcome(c, task_id, text):
    c.execute("UPDATE tasks SET checkpoint=?, checkpoint_at=? WHERE id=?", (text, H.now(), task_id))


def _engine(seen):
    """Jev: the independent review part is there only when a recorded second review says nothing blocks, as the QA page
    claims; every other part is there. Each QA call's recorded reviews go in `seen`."""

    def ask(model, state, questions, label):
        keys = sorted(q.removeprefix("part_") for q in questions if q.startswith("part_"))
        parts = dict.fromkeys(keys, 0.95)
        if "reviewer_2" in keys:
            recorded = state["work"]["context"].get("recorded_reviews")
            seen.append(recorded)
            second = (recorded or {}).get("second_reviews") or []
            agrees = any("nothing blocking" in str(one.get("outcome") or "").lower() for one in second)
            parts["reviewer_2"] = 0.95 if agrees else 0.05
        return {"p": min(parts.values(), default=0.95), "parts": parts, "model": model, "cost_usd": 0.01}

    return ask


def _jev(store, monkeypatch):
    seen = []
    monkeypatch.setattr(PJ, "ENGINE", _engine(seen))
    for _ in range(2):
        V.run(store, H.shift(H.now(), seconds=1))
    return seen


def _qa(store, row):
    with store.read() as c:
        task = E.task(c, row["id"])
        found = next(s for s in R.standings(c, task) if R.name_of(s.requirement) == QA)
        return found.state, found.line


def _key(store, pin):
    with store.read() as c:
        return V.key_now(c, H._one(c, "SELECT * FROM requirement_pages WHERE id=?", (pin["id"],)))


@pytest.mark.parametrize(
    ("second", "state"),
    [
        ("Nothing blocking at the reviewed commit.", R.MET),
        ("Blocking: the importer drops the last row (importer.py:88).", R.NOT_MET),
        (None, R.NOT_MET),
    ],
    ids=["matching", "contradictory", "missing"],
)
def test_the_same_qa_page_is_judged_against_the_reviews_recorded_on_its_task(store, monkeypatch, second, state):
    row, pin, _child = _setup(store, second)
    seen = _jev(store, monkeypatch)
    assert _qa(store, row)[0] == state
    [recorded] = seen
    assert "primary review: nothing blocking" in recorded["review_page"], "the accepted Review page is shown"
    outcomes = [one["outcome"] for one in recorded["second_reviews"]]
    assert outcomes == ([second] if second else [])
    if second:
        assert recorded["second_reviews"][0]["model"] == "codex:gpt-6.2-sol"


def test_a_qa_verdict_holds_only_under_the_records_it_was_judged_against(store, monkeypatch):
    row, pin, child = _setup(store, "Nothing blocking at the reviewed commit.")
    _jev(store, monkeypatch)
    assert _qa(store, row)[0] == R.MET
    before = _key(store, pin)
    with store.transaction() as c:
        _outcome(c, child["id"], "Blocking: the importer drops the last row (importer.py:88).")
    assert _key(store, pin) != before, "the key moves with the recorded outcome"
    assert _qa(store, row)[0] == R.WAITING, "the pass no longer holds, with no edit or attach"
    _jev(store, monkeypatch)
    assert _qa(store, row)[0] == R.NOT_MET


def test_a_second_review_that_changes_state_with_the_same_outcome_judges_the_page_again(store, monkeypatch):
    """The judge reads each second review's state, so the key holds it too: a review closed (its outcome and its time
    unchanged) no longer vouches for a pass judged while it was open."""
    row, pin, child = _setup(store, "Nothing blocking at the reviewed commit.")
    _jev(store, monkeypatch)
    before = _key(store, pin)
    with store.transaction() as c:
        E.move(c, child["id"], E.CLOSED, WRITER, "Not needed", E.task(c, child["id"])["version"])
    assert _key(store, pin) != before
    assert _qa(store, row)[0] == R.WAITING


def test_a_page_with_no_recorded_reviews_on_its_task_is_shown_that_there_are_none(store, monkeypatch):
    with store.transaction() as c:
        X.pipeline(
            c,
            "eng",
            "Engineering",
            (
                {
                    "name": "QA",
                    "owner": WRITER,
                    "requirements": [
                        {"kind": "page", "line": QA, "settings": {"rubric": S.QA_RUBRIC}},
                        {"kind": "owner_done"},
                    ],
                },
            ),
            manager="bot:manager",
        )
        row = X.new_task(c, ANA, "Importer", "eng", assignee=WRITER)
        _attach(c, row, QA, _page(c, store, QA_TEXT)[0])
    seen = _jev(store, monkeypatch)
    assert seen == [{"review_page": None, "second_reviews": []}]
    assert _qa(store, row)[0] == R.NOT_MET
