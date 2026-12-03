"""Task #6060 (the decision on General #4686): QA is judged against the reviews that ran. The first reviewer part is the primary
review by the reviewer the Review stage was assigned to, whatever that reviewer is called; the second is the recorded
independent review by another model. On #4502, #4513, #4523 and #4520 Reviewer 2 held the Review stage and another model
ran the independent review; their QA pages said "Reviewer 1 did not review", and every verdict was unsure on Reviewer 1.
Each part also asks what became of each finding, and a missing review, outcome or attribution is not met. The QA bar
Engineering runs today (the line before this change) keeps the calibrated parts while the preset follows."""

import json
from pathlib import Path
from typing import Any

from backend import pipeline_judges as P
from backend import pipeline_settings as PS

PAGE = {
    "id": "att-1",
    "source": "link",
    "digest": "d",
    "url": "https://x.example",
    "file_version": 0,
    "text": "QA page",
}
REQ = {"id": "r", "name": "QA report", "rubric": PS.QA_RUBRIC}
NO_DB: Any = None  # judge_once reads no database when given an engine


def _live_qa_bar() -> str:
    """The QA report bar in the Engineering fixture: the line before task #6060, unedited."""
    shipped = json.loads((Path(__file__).parent / "fixtures" / "tico_team_pipelines.json").read_text())
    qa = next(s for s in shipped["engineering"]["stages"] if s["id"] == PS.QA_STAGE)
    return next(r for r in qa["requirements"] if r["kind"] == "page")["settings"]["rubric"]


def _parts_engine(ps):
    """Jev answering each part question (`part_<key>`) with ps[key] (0.95 when not named), as live_engine reads it."""

    def ask(model, state, questions, label):
        answers = {qid: {"noul": ps.get(qid.removeprefix("part_"), 0.95)} for qid in questions if qid != P.READ}
        return P._read({"answers": answers, "model": "tico-decide-low"}, list(questions), model)

    return ask


def test_the_reviewer_parts_are_the_primary_review_by_the_assigned_reviewer_and_the_independent_review():
    parts = {part.key: part for part in P.CHECKS["qa"]}
    primary, independent = parts["reviewer_1"].ask, parts["reviewer_2"].ask
    assert "the reviewer the task's Review stage was assigned to" in primary, primary
    # Role reversal: Reviewer 2 held the Review stage, and another model ran the independent review.
    assert "it is still the primary review when that reviewer is called Reviewer 2" in primary, primary
    assert "Reviewer 1 did not review because the Review stage went to Reviewer 2" in primary, primary
    assert "when Reviewer 2 led the Review stage, the independent review is the other model's review" in independent
    for ask in (primary, independent):
        # Each review's findings come with what became of them, or its clean outcome.
        assert "what became of each finding (fixed, declined with a reason, or still open)" in ask, ask
        assert "found nothing to fix or nothing blocking" in ask, ask
        # Shared findings and both reviews on one Review page count.
        assert "or to both reviews, also when both reviews are on one Review page" in ask, ask
        # A missing review, a missing outcome or disposition, and unattributed findings do not.
        assert "names no" in ask and "without saying what it found or that it found nothing" in ask, ask
        assert "lists its findings without what became of them" in ask, ask
        assert "lists findings without saying which review found them" in ask, ask
    assert parts["reviewer_1"].no_at == parts["reviewer_2"].no_at == P.PRESENT_NO_AT


def test_a_missing_review_or_disposition_is_not_met_and_the_reason_names_the_review():
    primary = P.judge_once(NO_DB, REQ, PAGE, engine=_parts_engine({"reviewer_1": 0.3}))
    assert (primary["verdict"], primary["reason"]) == (
        "not_met",
        "The primary review's findings, or what became of them, are missing.",
    ), primary
    unsure = P.judge_once(NO_DB, REQ, PAGE, engine=_parts_engine({"reviewer_2": 0.5}))
    assert (unsure["verdict"], unsure["reason"]) == (
        "unsure",
        "Can't tell what the independent second review found or what became of it.",
    ), unsure
    assert P.judge_once(NO_DB, REQ, PAGE, engine=_parts_engine({}))["verdict"] == "met"


def test_the_qa_bar_engineering_runs_today_is_asked_the_same_calibrated_parts_as_the_preset():
    live = _live_qa_bar()
    assert live != PS.QA_RUBRIC and live in PS.EARLIER["engineering-qa/page/rubric"]
    assert live in PS.EARLIER["product-qa/page/rubric"]
    assert P.check_of(live) == P.check_of(PS.QA_RUBRIC) == "qa"
    assert P._asked(live, "QA page") == P._asked(PS.QA_RUBRIC, "QA page")
    asked = json.dumps(P._asked(live, "QA page"))
    assert "primary review" in asked and "independent second review" in asked


def test_the_line_before_reads_as_todays_so_the_rollout_judges_by_the_new_wording():
    """The line before asks what "Reviewer 1 and Reviewer 2" found. Shown beside the new reviewer parts, it let a page
    crediting every finding to "Reviewer 2 with a second opinion" meet them (#4520, three asks); the judge reads today's
    line until the company's unedited line follows."""
    live = _live_qa_bar()
    shown = P._state({"name": "QA report", "rubric": live}, PAGE)["requirement"]["rubric"]
    assert shown == PS.QA_RUBRIC
    own = "A QA page of our own: what changed and what each reviewer found."
    assert P._state({"name": "QA report", "rubric": own}, PAGE)["requirement"]["rubric"] == own
