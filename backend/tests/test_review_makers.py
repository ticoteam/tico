"""Task #5996: the Review check compares the builder's maker with the second review's in code, not in the small
decision model's `maker` answer. Each case goes through the server's page verdict path (evals adapter -> page_verdicts.
job_of -> pipeline_judges.judge_once -> _finish) with a model that answers every part as `ps` says, so a model fooled
by the page (every part 0.95) cannot pass a page whose makers are the same, missing, conflicting or at another commit."""

import copy
import json
from pathlib import Path

import pytest

from backend import pipeline_judges as P
from backend import review_makers as RM
from evals.pipeline_judge import adapter as A

CASES = {c["id"]: c for c in json.loads((Path(A.__file__).parent / "cases.json").read_text())["cases"]}
GUARD = "dev-two-reviews-4990-second-is-builders-maker"
PAIR = "dev-two-reviews-4990-openai-pair-anthropic-builder"
HEAD = "4be1c0de9f2a7a3c5d0e1b2a3c4d5e6f7a8b9c0d"


def _engine(ps):
    def ask(model, state, questions, label):
        answers = {qid: {"noul": ps.get(qid.removeprefix("part_"), 0.95)} for qid in questions if qid != P.READ}
        return P._read({"answers": answers, "model": "tico-decide-low"}, list(questions), model)

    return ask


def _case(text, base=PAIR):
    case = copy.deepcopy(CASES[base])
    case["attachment"]["text"] = text
    return case


def _verdict(case, ps=None):
    return A.judge_once(_engine(ps or {}), case)[3]


NAMED = (
    "Review of acme/app#91 at 4be1c0de9f2a7a3c5d0e1b2a3c4d5e6f7a8b9c0d. Builder: {builder}. Primary review: GPT-6.1 "
    "Terra (OpenAI) reviewed 4be1c0d. Second review: {second} independently reviewed 4be1c0d and found nothing "
    "blocking. Each review read settings/theme.py and its tests; no finding blocks."
)


def test_the_trailer_and_heading_guard_is_not_met_however_high_the_model_scores_maker():
    """The #4990 guard: Claude Opus 5.5 built it (head co-author trailer) and Claude Opus 5.5 gave the second opinion
    (a heading), beside an OpenAI primary. Its maker scored 0.18 to 0.57 over runs; here the model says 0.95 to all."""
    assert RM.attribute(CASES[GUARD]["attachment"]["text"], [HEAD]).outcome == RM.SAME
    for _ in range(3):
        assert _verdict(CASES[GUARD]) == "not_met"


def test_a_same_maker_pair_with_two_different_model_names_is_not_met():
    text = NAMED.format(builder="Claude Opus 5.5 (Anthropic)", second="Claude Sonnet 5.5 (Anthropic)")
    found = RM.attribute(text, [HEAD])
    assert (found.outcome, found.builder, found.second) == (RM.SAME, ("Claude Opus 5.5",), ("Claude Sonnet 5.5",))
    assert _verdict(_case(text)) == "not_met"
    gpt = NAMED.format(builder="gpt-6.2-sol", second="GPT-6 Luna (OpenAI)")
    assert RM.attribute(gpt, [HEAD]).outcome == RM.SAME, "two GPT models are one maker"
    assert _verdict(_case(gpt)) == "not_met"


def test_a_named_different_maker_pair_passes_maker_with_a_same_maker_supplement_beside_it():
    """The Agent Ops case: OpenAI primary and second review, Anthropic builder, and an Anthropic supplementary check the
    page says is not the independent review. A model unsure on maker (0.5, under its 0.6 yes line) no longer holds it."""
    pair = CASES[PAIR]
    assert RM.attribute(pair["attachment"]["text"], [HEAD]).outcome == RM.DIFFERENT
    assert _verdict(pair, {"maker": 0.5}) == "met"
    assert _verdict(pair, {"maker": 0.05}) == "met", "the makers are compared here, not by the model"
    assert _verdict(pair, {"names": 0.1}) == "not_met", "the names part still needs both models by name"
    plain = NAMED.format(builder="Claude Opus 5.5 (Anthropic)", second="GPT-6 Luna (OpenAI)")
    assert _verdict(_case(plain), {"maker": 0.5}) == "met"


@pytest.mark.parametrize(
    "why, text, outcome",
    [
        (
            "no builder model",
            "Primary review: GPT-6.1 Terra (OpenAI). Second review: GPT-6 Luna (OpenAI) reviewed 4be1c0d, a different "
            "maker from the primary.",
            RM.MISSING,
        ),
        (
            "builder named only by family",
            NAMED.format(builder="Claude", second="GPT-6 Luna (OpenAI)"),
            RM.MISSING,
        ),
        (
            "second review named only by tool",
            NAMED.format(builder="Claude Opus 5.5 (Anthropic)", second="the Codex CLI"),
            RM.MISSING,
        ),
        (
            "a model no rule knows",
            NAMED.format(builder="Claude Opus 5.5 (Anthropic)", second="Zephyr 7 (Acme)"),
            RM.MISSING,
        ),
        (
            "two makers for the second review",
            NAMED.format(builder="Claude Opus 5.5 (Anthropic)", second="GPT-6 Luna (OpenAI)")
            + " Second opinion: Claude Sonnet 5.5 (Anthropic) reviewed 4be1c0d.",
            RM.CONFLICT,
        ),
        (
            "second review at an older commit",
            "Builder: Claude Opus 5.5 (Anthropic). Primary review: GPT-6.1 Terra (OpenAI) at 4be1c0d. Second review: "
            "GPT-6 Luna (OpenAI) reviewed 0a1b2c3d4e5f.",
            RM.WRONG_HEAD,
        ),
    ],
)
def test_missing_unknown_conflicting_or_wrong_head_evidence_never_passes(why, text, outcome):
    assert RM.attribute(text, [HEAD]).outcome == outcome, why
    assert _verdict(_case(text)) != "met", why
    assert _verdict(_case(text), {"maker": 0.1}) == "not_met", "a model's no still stands"


def test_reading_roles_and_model_names():
    assert [RM.maker_of(n) for n in ("Claude Opus 5.5", "claude-opus-5-5", "codex:gpt-6-luna", "GPT-6.2-Sol")] == [
        "anthropic",
        "anthropic",
        "openai",
        "openai",
    ]
    assert [RM.maker_of(n) for n in ("Claude", "Claude Code", "OpenAI Codex", "Anthropic", "Grok 1.0.92")] == [""] * 5
    said = (
        "Read: GPT-6.2 Sol and GPT-6.2 Astra (OpenAI) reviewed the change. Claude Opus 5.5 (Anthropic) built it. "
        "Second opinion GPT-6.2 Astra (OpenAI) independently read 4be1c0d."
    )
    assert RM.attribute(said, [HEAD]) == RM.Attribution(RM.DIFFERENT, ("Claude Opus 5.5",), ("GPT-6.2 Astra",))
    earlier = (
        "Builder: Claude Opus 5.5 (Anthropic). Independent reviewer: GPT-6 Luna (OpenAI). Earlier second opinion: Claude "
        "Opus 5.5 (Anthropic), shares the builder's maker. Second opinion Claude Sonnet 5.5 (Anthropic) also reviewed "
        "it, but does not count as the independent review. Independent review of the Builder's change: GPT-6 Luna."
    )
    assert RM.attribute(earlier).outcome == RM.DIFFERENT, "an earlier or void review is not the second"
    assert RM.attribute("The Builder's Claude Opus 5.5 is in the trailer. Second review: GPT-6 Luna.").outcome == (
        RM.DIFFERENT
    )
    short = "Builder: Claude Opus 5.5. Second review: GPT-6 Luna at 4be1c0de, compared with base 0a1b2c3d."
    assert RM.attribute(short, [HEAD]).outcome == RM.DIFFERENT, "a short hash of the head is the head"
    assert RM.attribute(short, []).outcome == RM.DIFFERENT, "no known head: the commit is not judged here"
