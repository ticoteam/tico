"""Task #4976: a known Review bar with a paragraph a team added after it keeps its calibrated parts, and the paragraph is
asked as one more part that counts in the verdict. On Nov 28 Engineering's Review bar gained a no-spec paragraph, the
check no longer knew the text, and it was asked whole: 124 of 148 verdicts unsure and none met. QA's reviewer parts say
plainly which findings count as each reviewer's, and that an explicit clean outcome counts."""

from contextlib import contextmanager

from backend import pipeline_judges as P
from backend import pipeline_settings as PS

# The paragraph Engineering's Review bar has carried since settings v26 (Nov 28), after a blank line.
NO_SPEC = (
    "A bug or follow-up with no Product spec is reviewed against its own task text (the request and its Done when). Do "
    "not stop for a missing spec; flag in Review only if the task text is too thin to judge."
)
LIVE = PS.REVIEW_RUBRIC + "\n\n" + NO_SPEC
PAGE = {
    "id": "att-1",
    "source": "link",
    "digest": "d",
    "url": "https://x.example",
    "file_version": 0,
    "text": "Review 1 by GPT-6.1 Terra at d34ae47. Built by Claude Opus 5.5. Second review by GPT-6 Luna at d34ae47. No "
    "findings.",
}
# Task #5996: the makers are compared in code, so a second review by the builder's maker is one the page names.
SAME_MAKER = {**PAGE, "text": PAGE["text"].replace("GPT-6 Luna", "Claude Sonnet 5.5")}
PARTS = ["part_two", "part_names", "part_maker", "part_commit", "part_checked", "part_findings"]


def _parts_engine(ps, asked=None):
    """Jev answering each part question (`part_<key>`) with ps[key] (0.95 when not named), as live_engine reads it."""

    def ask(model, state, questions, label):
        if asked is not None:
            asked.append(questions)
        answers = {qid: {"noul": ps.get(qid.removeprefix("part_"), 0.95)} for qid in questions if qid != P.READ}
        return P._read({"answers": answers, "model": "tico-decide-low"}, list(questions), model)

    return ask


def _judge(ps, rubric=LIVE, asked=None, page=PAGE):
    return P.judge_once(
        None, {"id": "r", "name": "Review page", "rubric": rubric}, page, engine=_parts_engine(ps, asked)
    )


def test_the_live_review_bar_with_its_no_spec_paragraph_is_asked_as_its_parts_and_the_paragraph():
    assert P.check_of(LIVE) == "two_reviews"
    assert P.added_of(LIVE) == NO_SPEC
    asked = []
    good = _judge({}, asked=asked)
    assert sorted(asked[-1]) == sorted([*PARTS, "part_added"]), "the calibrated parts and the paragraph, nothing whole"
    assert (good["verdict"], good["reason"]) == ("met", "Every part is there.")
    added = asked[-1]["part_added"]["instructions"]
    assert NO_SPEC in added, "the paragraph is asked as the team wrote it"
    assert "does not apply" in added and "lacks" in added, "asked as a condition, and a thing it excuses never counts"
    assert P.explain_parts(LIVE) == () and P.near_bar(LIVE) is None, "not a company's own bar, and no save note"
    for rubric in (PS.REVIEW_RUBRIC, *PS.COMBINED_REVIEW_RUBRICS):
        assert P.added_of(rubric) == "", "a bar with nothing added asks its parts alone"


def test_the_added_paragraph_can_hold_a_page_back_and_the_builder_maker_rule_still_does():
    missed = _judge({"added": 0.1})
    assert missed["verdict"] == "not_met", missed
    assert missed["reason"].startswith("Doesn't meet the team's added paragraph:"), missed["reason"]
    assert "A bug or follow-up" in missed["reason"]
    hedged = _judge({"added": 0.45})
    assert hedged["verdict"] == "unsure" and "added paragraph" in hedged["reason"], hedged
    same_maker = _judge({}, page=SAME_MAKER)
    assert same_maker["verdict"] == "not_met" and "builder's maker" in same_maker["reason"], same_maker
    one_review = _judge({"two": 0.05, "maker": 0.05})
    assert one_review["reason"] == "No second review that names its model.", one_review["reason"]


def test_only_a_whole_known_review_bar_then_a_new_paragraph_keeps_the_parts():
    cut = PS.REVIEW_RUBRIC.rsplit(" Say when", 1)[0]
    for rubric, why in (
        (PS.REVIEW_RUBRIC + " " + NO_SPEC, "the same paragraph is a rewrite, not an addition"),
        (PS.REVIEW_RUBRIC + "\n" + NO_SPEC, "a line break is not a paragraph"),
        (cut + "\n\n" + NO_SPEC, "part of the bar and a paragraph is a company's own"),
        (NO_SPEC + "\n\n" + PS.REVIEW_RUBRIC, "only a paragraph after the bar"),
        (PS.SPEC_RUBRIC + "\n\n" + NO_SPEC, "the Product checks are unchanged"),
        (PS.VALIDATE_RUBRIC + "\n\n" + NO_SPEC, "the Product checks are unchanged"),
        (PS.QA_RUBRIC + "\n\n" + NO_SPEC, "QA's bar is unchanged"),
        (PS.LEGACY_REVIEW_RUBRIC + "\n\n" + NO_SPEC, "the single review before is unchanged"),
    ):
        assert P.check_of(rubric) is None and P.added_of(rubric) == "", why
    earlier = PS._REVIEW_RUBRIC_BEFORE_BUILDER + "\n \n" + NO_SPEC + "\n\nAnd one more paragraph."
    assert P.check_of(earlier) == "two_reviews", "an earlier Review text, a blank line with spaces, two paragraphs"
    assert P.added_of(earlier) == NO_SPEC + "\n\nAnd one more paragraph."
    assert P.check_of(PS.REVIEW_RUBRIC + "\n\n  \n") == "two_reviews" and P.added_of(PS.REVIEW_RUBRIC + "\n\n") == ""


def test_the_grouped_jev_step_asks_and_reads_the_added_paragraph_too(monkeypatch):
    calls = []

    def raw(state, questions, label):
        calls.append(sorted(questions))
        answers = {q: {"type": "noul", "noul": 0.1 if q == "part_added" else 0.9} for q in questions}
        return {"answers": answers, "model": "tico-decide-low", "provider": "gateway", "cost_usd": 0.001, "ms": 3}

    class Store:
        settings = None

        @contextmanager
        def read(self):
            yield None

    monkeypatch.setattr(P, "ASK", raw)
    monkeypatch.setattr(P.judge, "over_spend_cap", lambda c, s: None)
    (got,) = P.judge_many(Store(), [({"id": "r", "name": "Review page", "rubric": LIVE, "pipeline_id": None}, PAGE)])
    assert calls == [sorted([*PARTS, "part_added"])]
    assert got["verdict"] == "not_met" and "added paragraph" in got["reason"], got


def test_qa_reviewer_parts_count_attributed_or_clean_outcomes_and_never_silence():
    """Of the 35 QA verdicts unsure from Nov 27 to 29, 22 could not tell what a reviewer found: pages that gave findings
    to both reviewers, called Reviewer 2 the independent reviewer, or said a reviewer found nothing blocking. Each
    reviewer part says which of those count and that a page naming a reviewer without its outcome does not."""
    parts = {part.key: part for part in P.CHECKS["qa"]}
    for key, names in (("reviewer_1", "first, primary or lead review"), ("reviewer_2", "independent")):
        ask = parts[key].ask
        assert names in ask and "both reviews" in ask and "nothing blocking" in ask, ask
        assert "fixed, declined with a reason, or still open" in ask and "without saying what it found" in ask, ask
        assert parts[key].no_at == P.PRESENT_NO_AT, "a missing reviewer is still no under 0.4"
    assert [part.key for part in P.CHECKS["qa"]] == [
        "built",
        "output",
        "checks",
        "reviewer_1",
        "reviewer_2",
        "strip",
        "how",
        "rollback",
    ]
