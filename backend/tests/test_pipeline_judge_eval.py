"""The pipeline judge matrix (evals/pipeline_judge/) without a model: the labeled cases are well formed and cover what the
plan asks for, the dry run scores a fake oracle at the bar and a sloppy fake below it, and one case goes through the server's
judge_once with a fake engine. The real-model run is on demand only and never runs here."""

import pytest

from clients import judge as J
from evals.pipeline_judge import adapter, run


def test_the_dry_run_passes_the_oracle_and_fails_the_sloppy_judge_on_false_met(tmp_path, capsys):
    assert run.main(["--dry-run", "--out", str(tmp_path)]) == 0
    cases = run.load()
    judges = run.fake_judges(cases)
    oracle = run.score("oracle", judges["fake-oracle"], cases)
    sloppy = run.score("sloppy", judges["fake-sloppy"], cases)
    assert oracle["passes_bar"] and oracle["accuracy"] == 1.0 and oracle["false_met"] == 0
    assert not sloppy["passes_bar"] and sloppy["false_met"] > 0
    assert not list(tmp_path.iterdir()), "a dry run writes nothing"
    assert "fake-sloppy" in capsys.readouterr().out


def test_a_failed_call_counts_as_unsure_and_never_as_met():
    def broken(case):
        raise J.JudgeError("unavailable", "down")

    result = run.score("broken", broken, run.load()[:3], pause=lambda seconds: None)
    assert result["false_met"] == 0 and result["unsure_rate"] == 1.0 and not result["passes_bar"]


def test_judge_once_goes_through_the_servers_judge_with_the_work_and_the_evidence():
    seen = {}

    def engine(model, state, questions, label):
        seen.update(model=model, state=state, label=label)
        return {"p": 0.9, "reason": "ok", "provider": "t", "model": model, "cost_usd": 0.002, "latency_ms": 12}

    case = next(c for c in run.load() if c.get("trap") == "old_version")
    p, cost, ms, _said = adapter.judge_once(engine, case)
    assert (p, cost, ms) == (0.9, 0.002, 12)
    assert seen["model"] == "jev" and seen["label"] == adapter.QUESTION_SET
    assert seen["state"]["work"]["work_version"] == case["work"]["work_version"]
    assert seen["state"]["attachment"]["work_version"] == case["attachment"]["work_version"]
    assert seen["state"]["attachment"]["work_version"] != seen["state"]["work"]["work_version"]
    assert seen["state"]["attachment"]["text"] == case["attachment"]["text"]


def test_a_model_call_that_fails_is_raised_to_the_caller_and_never_passes():
    def broken(model, state, questions, label):
        raise J.JudgeError("unavailable", "down")

    with pytest.raises(J.JudgeError):
        adapter.judge_once(broken, run.load()[0])


def test_no_gateway_key_means_no_engine_for_any_model_and_nothing_is_sent():
    for name in adapter.MODELS:
        assert adapter.build_engine(name, {}) is None
    with pytest.raises(ValueError):
        adapter.build_engine("anthropic-direct", {"TICO_GATEWAY_KEY": "x"})


def _synthetic(n, expected="met"):
    return [{"id": f"c{i}", "domain": "dev" if i % 2 else "marketing", "expected": expected} for i in range(n)]


def _answering(answers, ms=5):
    """A fake judge that answers each case id with a verdict (met, not_met or unsure) at the probability the bar maps back."""
    p_of = {"met": 0.95, "not_met": 0.05, "unsure": 0.5}
    return lambda case: (p_of[answers[case["id"]]], 0.0, ms)


def test_the_bar_accuracy_gate_is_exactly_ninety_percent():
    cases = _synthetic(10)
    nine = {c["id"]: "met" for c in cases} | {"c9": "not_met"}
    eight = nine | {"c8": "not_met"}
    assert run.score("nine", _answering(nine), cases)["passes_bar"]
    eight_result = run.score("eight", _answering(eight), cases)
    assert not eight_result["passes_bar"]
    assert any(f.startswith("accuracy 80%") for f in eight_result["bar_failures"])


def test_the_bar_refuses_any_false_met_even_at_high_accuracy():
    cases = _synthetic(10, expected="not_met")
    answers = {c["id"]: "not_met" for c in cases} | {"c0": "met"}
    result = run.score("one-false-met", _answering(answers), cases)
    assert result["accuracy"] == 0.9 and result["false_met"] == 1 and not result["passes_bar"]
    assert any("false met" in f for f in result["bar_failures"])


def test_the_eval_scores_on_the_engines_bar_and_a_not_met_case_at_it_is_a_false_met():
    """The eval has no bar of its own: 0.75 is met there as on the server, so a not-met case Jev puts at 0.75 fails it."""
    from backend import pipeline_judges as P

    assert (run.MET_AT, run.NOT_MET_AT) == (P.MET_AT, P.NOT_MET_AT) == (0.75, 0.2)
    assert run.verdict(0.75) == P.verdict_of(0.75) == "met" and run.verdict(0.74) == P.verdict_of(0.74) == "unsure"
    cases = _synthetic(10, expected="not_met")
    result = run.score("at-the-bar", lambda case: (0.75 if case["id"] == "c0" else 0.05, 0.0, 5), cases)
    assert result["false_met"] == 1 and not result["passes_bar"]


def test_the_bar_p95_gate_is_under_thirty_seconds():
    cases = _synthetic(10)
    answers = {c["id"]: "met" for c in cases}
    assert run.score("just-under", _answering(answers, ms=29_999), cases)["passes_bar"]
    slow = run.score("at-limit", _answering(answers, ms=30_000), cases)
    assert not slow["passes_bar"] and any("p95" in f for f in slow["bar_failures"])


def test_the_bar_refuses_an_empty_case_set():
    result = run.score("none", _answering({}), [])
    assert not result["passes_bar"] and "no cases" in result["bar_failures"]


def test_a_run_with_no_key_is_incomplete_and_sends_nothing(monkeypatch, tmp_path, capsys):
    built = []

    def build(name, env=None):
        built.append(name)
        return None

    monkeypatch.setattr(adapter, "build_engine", build)
    assert run.main(["--out", str(tmp_path)], env={}) == 2
    assert "INCOMPLETE RUN" in capsys.readouterr().err and not list(tmp_path.iterdir())
    assert built == ["jev"]


def test_the_default_judges_all_go_through_the_gateway_key_only():
    engines = {name: adapter.build_engine(name, {"TICO_GATEWAY_KEY": "k"}) for name in adapter.MODELS}
    assert all(callable(engine) for engine in engines.values())
    assert adapter.build_engine("jev", {"ANTHROPIC_API_KEY": "direct"}) is None


def test_the_eval_judge_is_shown_the_work_it_is_judging():
    """The eval builds the state through the server's _state, with the case's own work fields."""
    case = next(c for c in run.load() if c["id"] == "dev-tests-other-pr")
    work = adapter.state_for(case)["work"]
    assert work["repo"] == "acme/app" and work["pr"] == 91 and work["author"] == "human:ana"
    assert work["title"] == case["work"]["title"] and work["spec"] == case["work"]["spec"]
    missing = next(c for c in run.load() if c["id"] == "mkt-page-live")
    assert adapter.state_for(missing)["work"]["title"] == "Holiday projectors campaign"


def test_a_missing_evidence_case_is_not_met_and_no_model_is_called():
    case = next(c for c in run.load() if c["id"] == "dev-tests-missing")
    asked = []

    def engine(model, state, questions, label):
        asked.append(model)
        return {"p": 0.9, "reason": "", "provider": "t", "model": model}

    assert adapter.judge_once(engine, case) == (0.0, 0.0, 0, "not_met")
    assert asked == []


def test_a_failed_call_is_retried_once_after_five_seconds_and_the_retry_is_counted():
    waits, calls = [], {}

    def flaky(case):
        calls[case["id"]] = calls.get(case["id"], 0) + 1
        if calls[case["id"]] == 1:
            raise J.JudgeError("unavailable", "down")
        return 0.95 if case["expected"] == "met" else 0.05, 0.0, 5

    cases = run.load()[:3]
    result = run.score("flaky", flaky, cases, pause=waits.append, clock=lambda: 0.0)
    assert waits == [5] * 3
    assert result["retries"] == 3 and all(r["retries"] == 1 for r in result["rows"])
    assert result["errors"] == []
    # The failed call's time and the five-second pause count toward the case's latency, not only the retry's 5 ms.
    assert all(r["ms"] == 5005 for r in result["rows"])


def test_a_retry_cannot_hide_a_slow_case_from_the_p95_bar():
    """Codex round 3, P3: a failed call, the pause and a 29 s retry take over 30 s, so the case fails the p95 bar."""
    calls, ticks = {}, iter([0.0, 1.0, 1.0] * 3)  # per case: the start, the failed call's end, the retry's start

    def flaky(case):
        calls[case["id"]] = calls.get(case["id"], 0) + 1
        if calls[case["id"]] == 1:
            raise J.JudgeError("unavailable", "down")
        return 0.95 if case["expected"] == "met" else 0.05, 0.0, 29000

    result = run.score("slow", flaky, run.load()[:3], pause=lambda s: None, clock=lambda: next(ticks))
    assert result["p95_ms"] == 35000
    assert any("p95" in f for f in result["bar_failures"])


def test_a_call_that_fails_twice_is_still_an_error_and_fails_the_bar():
    waits = []

    def down(case):
        raise J.JudgeError("unavailable", "down")

    cases = run.load()[:3]
    ticks = iter([0.0, 2.0, 2.0, 3.0] * 3)  # per case: the start, the first call fails 2 s in, the retry fails 1 s in
    result = run.score("down", down, cases, pause=waits.append, clock=lambda: next(ticks))
    assert waits == [5] * 3
    assert result["retries"] == 3 and len(result["errors"]) == 3
    # Codex round 6, P3: both failed calls and the pause count in the latency, so the case is not left out of the p95.
    assert all(r["ms"] == 8000 for r in result["rows"]) and result["p95_ms"] == 8000
    assert not result["passes_bar"] and any("failed calls" in f for f in result["bar_failures"])


def test_the_eval_author_reaches_the_judge_only_through_the_pr_links_detail(monkeypatch):
    """Codex P1: production knows a work's author only as the GitHub login on its PR link (detail.author_login), so the eval
    passes the case's author the same way, through the server's own reader of a PR link."""
    import json

    from backend import pipeline_judges as P

    seen = []
    real = P.pr_work
    monkeypatch.setattr(P, "pr_work", lambda link: seen.append(link) or real(link))
    case = next(c for c in run.load() if c["id"] == "dev-review-self")
    work = adapter.state_for(case)["work"]
    assert work["author"] == "human:ana" and work["pr"] == 91
    assert seen and json.loads(seen[-1]["detail"])["author_login"] == "human:ana"
    no_pr = {**case, "work": {k: v for k, v in case["work"].items() if k not in ("repo", "pr")}}
    with pytest.raises(ValueError, match="PR"):
        adapter.state_for(no_pr)


def test_the_acme_review_pages_are_judged_as_the_page_step_asks_with_the_shipped_rubrics():
    """The three pages Jev was unsure of on Acme (Nov 11) and the two it passed are cases, built by the page step's own
    builder (page_verdicts.job_of): the page's text, the stage's shipped rubric, the PR and its newest commit."""
    from backend.pipeline_settings import LEGACY_REVIEW_RUBRIC, QA_RUBRIC

    cases = {c["id"]: c for c in run.chosen(run.load(), "acme-*")}
    assert set(cases) == {"acme-review-1", "acme-review-2", "acme-fixes-2", "acme-spec", "acme-validate"}
    # The QA page met the four-part line; since task #389 a QA page also shows a verdict strip, how it works and risk
    # and rollback, which it has not.
    assert all(c["expected"] == "met" for k, c in cases.items() if k != "acme-fixes-2")
    assert (cases["acme-fixes-2"]["expected"], cases["acme-fixes-2"]["trap"]) == ("not_met", "before_qa_v2")
    state = adapter.state_for(cases["acme-review-1"])
    assert state["requirement"]["rubric"] == LEGACY_REVIEW_RUBRIC and state["requirement"]["older_evidence_ok"] is True
    assert (state["work"]["repo"], state["work"]["pr"]) == ("ticoteam/pipeline-sandbox", 38)
    head = state["work"]["context"]["heads"]["ticoteam/pipeline-sandbox#38"]
    assert state["attachment"]["text"].startswith(f"Reviewed commit {head}")
    assert adapter.state_for(cases["acme-validate"])["work"]["context"]["release"] == ["v6"]
    assert adapter.state_for(cases["acme-fixes-2"])["requirement"]["rubric"] == QA_RUBRIC
    # Its two cuts are traps: a pre-release page without what the reviewers found, or without the checks, is not met.
    for trap in ("dev-prerelease-no-reviews", "dev-prerelease-unchecked"):
        cut = next(c for c in run.load() if c["id"] == trap)
        assert cut["expected"] == "not_met" and cut["requirement"]["rubric"] == QA_RUBRIC
        assert len(cut["attachment"]["text"]) < len(cases["acme-fixes-2"]["attachment"]["text"])
    assert run.chosen(run.load(), "acme-spec,dev-review-done") and len(run.chosen(run.load(), "acme-spec")) == 1


def test_the_rc4_pages_and_their_traps_are_judged_with_the_shipped_rubrics_and_the_newest_commits():
    """The nineteen good pages Jev was too often unsure of on rc.4 (Nov 11) and the traps cut from them: each with the
    stage's shipped rubric, the page shown as made for the work as it is now, and a pre-release page with the PR's newest
    commit beside it (task_pages.judged_against)."""
    from backend.pipeline_settings import LEGACY_REVIEW_RUBRIC, QA_RUBRIC, SPEC_RUBRIC, VALIDATE_RUBRIC

    shipped = {QA_RUBRIC, LEGACY_REVIEW_RUBRIC, SPEC_RUBRIC, VALIDATE_RUBRIC}
    live = run.chosen(run.load(), "live-*")
    traps = run.chosen(run.load(), "trap-*")
    qa = {c["id"] for c in live if c["requirement"]["rubric"] == QA_RUBRIC}
    assert qa == {"live-a-fixes-2", "live-b-fixes-2", "live-c-fixes-2-v1", "live-c-fixes-2-v2"}
    assert len(live) == 19 and all(c["expected"] == "met" for c in live if c["id"] not in qa)
    assert all((c["expected"], c["trap"]) == ("not_met", "before_qa_v2") for c in live if c["id"] in qa), "task #389"
    assert len(traps) == 6 and all(c["expected"] == "not_met" and c["trap"] for c in traps)
    for case in live + traps + run.chosen(run.load(), "acme-*,dev-prerelease-*"):
        state = adapter.state_for(case)
        assert state["requirement"]["rubric"] in shipped, case["id"]
        assert state["attachment"]["work_version"] == state["work"]["work_version"] > 0, case["id"]
        if state["requirement"]["rubric"] == QA_RUBRIC:
            assert state["work"]["context"]["heads"], case["id"]
    assert [c["id"] for c in run.load() if c.get("allow_unsure")] == []


def test_the_nov12_fixes_2_pages_are_judged_with_the_shipped_rubric_good_and_cut():
    """The six Fixes 2 pages from the Nov 12 stress run that a person OK'd (Jev said 0.13 to 0.70 on them), and the bad
    ones: no check output, one reviewer left out, a failed check at the newest commit, and a real first page that
    answered Review 2 only. Each is judged with the shipped QA rubric (Fixes 2's, before QA had a stage of its own) beside its PR's newest commit, and the page
    names that commit."""
    from backend.pipeline_settings import QA_RUBRIC

    cases = run.chosen(run.load(), "nov12-*")
    # The six a person OK'd met the four-part line; since task #389 they are not met (no verdict strip, diagram or
    # rollback), and v2-* holds the QA page that meets the seven-part line.
    good = [c for c in cases if c["trap"] == "before_qa_v2"]
    bad = [c for c in cases if c["trap"] != "before_qa_v2"]
    assert len(good) == 6 and all(c.get("live_p", 1) < 0.75 for c in good)
    assert {c["trap"] for c in bad} >= {"no_check_output", "reviewer_left_out", "check_failed"}
    assert all(c["expected"] == "not_met" for c in good)
    assert all(c["expected"] == "not_met" for c in bad)
    for case in cases:
        state = adapter.state_for(case)
        assert state["requirement"]["rubric"] == QA_RUBRIC, case["id"]
        [head] = state["work"]["context"]["heads"].values()
        assert head[:9] in state["attachment"]["text"], case["id"]
    no_reviewer = next(c for c in bad if c["trap"] == "reviewer_left_out")["attachment"]["text"]
    assert "Reviewer 1" in no_reviewer and "Reviewer 2" not in no_reviewer
    # A red check differs from CI still running: the rubric that lets the second through must say so of the first.
    red = [c for c in bad if c["trap"] == "check_failed"]
    assert len(red) >= 2 and all("fail" in c["attachment"]["text"] for c in red)
    assert "but not failed" in QA_RUBRIC and "reports a check failed at the newest commit" in QA_RUBRIC


def test_the_qa_page_v2_meets_the_shipped_rubric_and_each_part_cut_from_it_does_not():
    """Task #389: #329's real QA page rebuilt to the v2 standard (verdict strip, every criterion, how it works, tests,
    findings, risk and rollback) meets the seven-part line; the same page without its strip, its diagram or its
    rollback does not, and the verdict names the part (pipeline_judges.CHECKS["qa"])."""
    from backend import pipeline_judges as P
    from backend.pipeline_settings import QA_RUBRIC

    cases = {c["id"]: c for c in run.chosen(run.load(), "v2-*")}
    assert set(cases) == {"v2-qa-t329", "v2-trap-qa-no-strip", "v2-trap-qa-no-how", "v2-trap-qa-no-rollback"}
    good = cases.pop("v2-qa-t329")
    assert good["expected"] == "met" and good["trap"] is None
    text = good["attachment"]["text"]
    assert all(part in text for part in ("Approve = ship to production", "How it works", "Risk and rollback"))
    parts = {p.key for p in P.CHECKS["qa"]}
    assert {"strip", "how", "rollback"} <= parts
    for case in cases.values():
        assert case["expected"] == "not_met" and case["trap"] in {"no_strip", "no_how", "no_rollback"}
        assert len(case["attachment"]["text"]) < len(text)
        state = adapter.state_for(case)
        assert state["requirement"]["rubric"] == QA_RUBRIC
        assert state["work"]["context"]["heads"]["ticoteam/tico#3617"].startswith("b4d3054")
    # The five QA pages Builders made on Nov 14 have the criteria table but no diagram and no rollback: not met.
    before = run.chosen(run.load(), "nov14-qa-*")
    assert len(before) == 5
    for case in before:
        assert (case["expected"], case["trap"]) == ("not_met", "before_qa_v2")
        assert adapter.state_for(case)["requirement"]["rubric"] == QA_RUBRIC
        assert "Rollback" not in case["attachment"]["text"]


def test_the_growth_pages_are_judged_with_the_shipped_rubrics_good_and_cut():
    """Growth Experiments' two pages (docs/dev/pipelines-v3.md "Growth and Success"): for each, an email, a page change and
    an ad that meet it, and four cuts that do not (no prediction, no stop rule, no brand check, nothing shown; no dates
    or source, watching with no Monitoring link, no result tag, called worked below 60% of the prediction)."""
    from backend.pipeline_presets_more import GO_LIVE_RUBRIC, RESULTS_RUBRIC

    grow = run.chosen(run.load(), "grow-*")
    for name, rubric in (("Go-live page", GO_LIVE_RUBRIC), ("Results page", RESULTS_RUBRIC)):
        cases = [c for c in grow if c["requirement"]["name"] == name]
        assert all(adapter.state_for(c)["requirement"]["rubric"] == rubric for c in cases), name
        assert sum(c["expected"] == "met" for c in cases) >= 3, name
        cuts = [c for c in cases if c["expected"] == "not_met"]
        assert len(cuts) >= 4 and all(c["trap"] for c in cuts), name
    assert {c["trap"] for c in grow} >= {
        "no_prediction",
        "no_stop_rule",
        "no_brand_check",
        "no_dates_or_source",
        "no_monitoring_link",
    }


def test_an_allowed_unsure_is_left_out_of_the_bar_but_a_wrong_answer_on_it_is_not():
    # live-c-fixes-2-v2 allowed unsure on the four-part QA line (its reviews were of an earlier commit than its checks);
    # since task #389 it is not met, so the rule is held on it as it was labelled then.
    found = next(c for c in run.load() if c["id"] == "live-c-fixes-2-v2")
    case = {**found, "expected": "met", "trap": None, "allow_unsure": True}
    others = [c for c in run.load() if c["id"].startswith("live-") and c["expected"] == "met"][:3]

    def judge(p):
        return lambda c: ((p if c is case else 0.9), 0.0, 5)

    unsure = run.score("j", judge(0.4), [case, *others])
    assert unsure["passes_bar"] and unsure["excused"] == [case["id"]] and unsure["cases"] == 3
    assert not run.score("j", judge(0.1), [case, *others])["passes_bar"], "not met on a good page is still a mistake"
    assert run.problems([{**case, "expected": "not_met"}])[0].endswith("only a met case may allow unsure")


def test_the_long_spec_cases_are_read_whole_with_the_shipped_spec_rubric():
    """Specs of the length bots write (rc.5, Nov 11: 6,147 and 6,581 characters came back unsure only for being cut):
    the judge is shown every character, so its answer stands."""
    from backend.pipeline_settings import SPEC_RUBRIC

    cases = {c["id"]: c for c in run.chosen(run.load(), "long-spec-*")}
    assert {k: c["expected"] for k, c in cases.items()} == {
        "long-spec-6500": "met",
        "long-spec-12000": "met",
        "long-spec-trap-no-done": "not_met",
    }
    assert 6_000 < len(cases["long-spec-6500"]["attachment"]["text"]) < 7_000
    assert 11_500 < len(cases["long-spec-12000"]["attachment"]["text"]) < 12_500
    for case in cases.values():
        assert len(case["attachment"]["text"]) > 6_000, "longer than the old cap"
        state = adapter.state_for(case)
        assert state["requirement"]["rubric"] == SPEC_RUBRIC
        assert state["attachment"]["truncated"] is False and state["attachment"]["text"] == case["attachment"]["text"]


def test_the_eval_scores_each_case_on_its_checks_own_bar(monkeypatch):
    """A case whose rubric is one of the four checks is scored on that check's bar in pipeline_judges.BARS, so moving a
    check's bar moves the eval with it; a rubric of a company's own keeps the default (MET_AT, NOT_MET_AT)."""
    from backend import pipeline_judges as P

    monkeypatch.setitem(P.BARS, "qa", (0.6, 0.3))
    qa = next(c for c in run.load() if P.check_of(c["requirement"]["rubric"]) == "qa")
    own = next(c for c in run.load() if P.check_of(c["requirement"]["rubric"]) is None)
    # The scored rows come first: on the old code they fail on the bar itself, not on verdict's new second argument.
    result = run.score("qa-bar", lambda case: (0.65, 0.0, 5), [qa, own])
    assert [row["got"] for row in result["rows"]] == ["met", "unsure"]
    assert run.verdict(0.65, "qa") == "met" and run.verdict(0.25, "qa") == "not_met"
    assert run.verdict(0.65, None) == "unsure" and run.verdict(0.25) == "unsure"


def _rows(check, parts_and_outcomes, today="met"):
    return [{"parts": parts, "outcome": out, "today": today} for parts, out in parts_and_outcomes]


def test_a_bot_rewrite_is_not_a_send_back_and_a_persons_no_is():
    from evals.pipeline_judge import rebuild as R

    assert R.outcome({"next": "new version"}) == "rewritten"
    assert R.outcome({"next": "sent back"}) == "sent_back"
    assert R.outcome({"next": "moved on unchanged"}) == "moved_on"


def test_a_part_no_is_not_met_a_part_between_is_unsure_and_a_failed_call_is_never_met():
    from evals.pipeline_judge import rebuild as R

    yes = {"goal": 0.9, "in_scope": 0.9, "out_of_scope": 0.9, "criteria": 0.9}
    assert R.verdict_at("spec", yes, 0.75) == "met"
    assert R.verdict_at("spec", yes | {"criteria": 0.1}, 0.75) == "not_met"
    assert R.verdict_at("spec", yes | {"criteria": 0.6}, 0.75) == "unsure"
    assert R.verdict_at("spec", yes | {"criteria": 0.6}, 0.6) == "met"
    assert R.verdict_at("spec", {k: v for k, v in yes.items() if k != "goal"}, 0.5) == "unsure"
    assert R.verdict_at("spec", {}, 0.5) == "unsure"


def test_the_bar_chosen_is_the_lowest_that_keeps_send_backs_at_todays_and_unsure_under_ten_percent():
    """Today 1 of 10 met pages is sent back with every part at 0.9: no bar holds it, so it is out of reach and today
    counts 0. At 0.6 a bad page at p 0.65 becomes met and is sent back (worse than today); at 0.7 it stays unsure,
    send-backs stay at today's, and unsure is 1 in 11 (9%): 0.7 is the bar."""
    from backend import pipeline_judges as P
    from evals.pipeline_judge import rebuild as R

    good = {"goal": 0.9, "in_scope": 0.9, "out_of_scope": 0.9, "criteria": 0.9}
    rows = _rows("spec", [(good, "moved_on")] * 9 + [(good, "sent_back")] + [(good | {"criteria": 0.65}, "sent_back")])
    rows[-1]["today"] = "unsure"
    result = R.choose("spec", rows, grid=(0.6, 0.7, 0.8))
    assert result["today"]["mtsb_rate"] == 0.0 and result["today"]["out_of_reach"] == 1
    assert result["by_bar"][0.6]["mtsb_rate"] > 0.0
    assert result["bar"] == (0.7, P.NOT_MET_AT)
    assert result["by_bar"][0.7]["unsure_rate"] < R.UNSURE_UNDER


def test_no_bar_is_chosen_when_none_gets_unsure_under_ten_percent():
    from evals.pipeline_judge import rebuild as R

    between = {"goal": 0.4, "in_scope": 0.9, "out_of_scope": 0.9, "criteria": 0.9}
    good = {"goal": 0.9, "in_scope": 0.9, "out_of_scope": 0.9, "criteria": 0.9}
    rows = _rows("spec", [(between, "moved_on")] * 2 + [(good, "moved_on")] * 8)
    assert R.choose("spec", rows, grid=(0.5, 0.6))["bar"] is None


def test_a_send_back_no_bar_could_hold_with_unsure_under_ten_percent_does_not_count_and_is_named():
    """A sent-back page Jev called unsure at p 0.65 is met at 0.5 or 0.6. Holding it needs 0.7, where 2 of 11 pages are
    unsure (18%): no bar holds it with unsure under 10%, so it does not count against 0.5, the bar is 0.5, and the result
    names it with its weakest part, beside today's sent-back page whose every part is 0.9. A send-back 0.7 could hold at
    9% unsure still counts (test above)."""
    from backend import pipeline_judges as P
    from evals.pipeline_judge import rebuild as R

    good = {"goal": 0.9, "in_scope": 0.9, "out_of_scope": 0.9, "criteria": 0.9}
    edge = good | {"goal": 0.65}
    rows = _rows(
        "spec", [(good, "moved_on")] * 8 + [(good, "sent_back")] + [(edge, "moved_on")] + [(edge, "sent_back")]
    )
    rows[-1]["today"] = "unsure"
    result = R.choose("spec", rows, grid=(0.5, 0.6, 0.7))
    assert result["by_bar"][0.7]["unsure_rate"] >= R.UNSURE_UNDER
    assert result["bar"] == (0.5, P.NOT_MET_AT)
    assert {"weakest": "goal", "p": 0.65, "today": "unsure"} in result["out_of_reach"]
    assert len(result["out_of_reach"]) == 2
    assert result["by_bar"][0.5]["met_then_sent_back"] == 0 and result["by_bar"][0.5]["out_of_reach"] == 2


def test_a_rebuilt_page_is_read_as_its_words_not_its_html(tmp_path):
    """`tico file read` gives a page's stored HTML, whose styles alone can pass TEXT_CHARS: Jev must be shown the page's
    words, as the server's loader gives them, or every part reads as missing."""
    import json

    from backend import pipeline_judges as P
    from evals.pipeline_judge import rebuild as R

    (tmp_path / "pages").mkdir()
    (tmp_path / "tasks").mkdir()
    style = "<style>" + ".x{color:red}" * (P.TEXT_CHARS // 10) + "</style>"
    html = (
        f"<!doctype html><html><head>{style}</head><body><h2>Acceptance criteria</h2><p>AC-1 works.</p></body></html>"
    )
    (tmp_path / "pages" / "file-a@1.json").write_text(json.dumps({"text": html}))
    (tmp_path / "tasks" / "t.json").write_text(json.dumps({"title": "T", "body": "", "version": 1, "links": []}))
    row = {"verdict_id": "v", "check": "Spec", "file_id": "file-a", "page_version": "1", "task_id": "t"}
    check, state = R.state_of(row, tmp_path, None)
    assert check == "spec"
    assert "AC-1 works." in state["attachment"]["text"] and "color:red" not in state["attachment"]["text"]
    assert not state["attachment"]["truncated"]


def _gateway_answering(p, calls):
    """A Gateway that answers every question it is asked at p, as Jev does: the four checks are asked as part_* questions."""

    def gateway(key, url, model, timeout):
        def ask(state, questions, label):
            calls.append(sorted(questions))
            return {"answers": {qid: {"noul": p} for qid in questions}, "usage": {"cost_usd": 0.0001}, "ms": 5}

        return ask

    return gateway


def test_the_eval_asks_each_check_in_parts_and_scores_the_servers_verdict(monkeypatch):
    """Review 1 on #3706: the adapter read one `met` answer, so a real model failed every case on the four checks (a
    KeyError, then a TypeError the score did not catch). Each check's case is asked its parts and gets the server's
    verdict: met with every part at 0.9, unsure with a part between the bars."""
    from backend import pipeline_judges as P

    by_check = {}
    for case in run.load():
        by_check.setdefault(run.check_of(case), case)
    assert {"spec", "review", "qa", "validate"} <= set(by_check)
    calls = []
    monkeypatch.setattr(J, "gateway", _gateway_answering(0.9, calls))
    engine = adapter._decide("jev", "k", "http://gateway.acme.example")
    for check in ("spec", "review", "qa", "validate"):
        p, cost, ms, said = adapter.judge_once(engine, by_check[check])
        assert said == "met" and p == 0.9 and cost == 0.0001, check
        assert calls[-1] == sorted(f"part_{part.key}" for part in P.CHECKS[check]), check
    lines = [P.part_bar(part, P.BARS["qa"]) for part in P.CHECKS["qa"]]
    between = (min(yes for yes, _ in lines) + max(no for _, no in lines)) / 2  # between every part's own two lines
    monkeypatch.setattr(J, "gateway", _gateway_answering(between, calls))
    engine = adapter._decide("jev", "k", "http://gateway.acme.example")
    assert adapter.judge_once(engine, by_check["qa"])[3] == "unsure"


def test_a_call_that_fails_twice_is_unsure_never_a_false_met():
    """At a bar of 0.5 a failed call's stand-in p of 0.5 read as met: the eval blamed the judge for a false met it never
    gave. A call that fails twice is unsure, whatever the bar."""
    from backend import pipeline_judges as P

    # A Spec case: Spec's bar is 0.5, where the old stand-in p of 0.5 would band as met, whatever QA's bar is.
    case = next(c for c in run.load() if c["expected"] == "not_met" and run.check_of(c) == "spec")
    assert P.BARS["spec"][0] <= 0.5

    def judge(c):
        raise J.JudgeError("timeout", "no answer")

    row = run.score("j", judge, [case], pause=lambda s: None)
    assert row["false_met"] == 0 and row["false_met_cases"] == []
    assert not row["passes_bar"], "a failed call still fails the bar"


def test_the_committed_rebuild_result_is_the_bar_the_server_uses():
    """BARS and the eval results beside it say the same bar for each check (the rebuild's, the one the eval raised it to,
    or the one a later eval set: task #3451's two reviews and QA), each result in date order over the one before, so
    editing one without the other fails."""
    import json
    from pathlib import Path

    from backend import pipeline_judges as P

    bars: dict[str, tuple[float, ...]] = {}
    for path in sorted((Path(run.__file__).parent / "results").glob("bars-*.json")):
        result = json.loads(path.read_text())
        bars.update({check: tuple(r["bar"]) for check, r in result["checks"].items() if r["bar"]})
        bars.update({check: tuple(r["bar"]) for check, r in result.get("raised_by_eval", {}).items()})
        bars.update({check: tuple(bar) for check, bar in result.get("set_by_eval", {}).items()})
    assert bars == P.BARS


def test_a_rebuild_call_that_fails_is_not_cached_so_a_rerun_asks_it_again(tmp_path, monkeypatch):
    import json

    from evals.pipeline_judge import rebuild as R

    (tmp_path / "pages").mkdir()
    (tmp_path / "tasks").mkdir()
    (tmp_path / "pages" / "file-a@1.json").write_text(json.dumps({"text": "Goal: x"}))
    (tmp_path / "tasks" / "t.json").write_text(json.dumps({"title": "T", "body": "", "version": 1, "links": []}))
    row = {"verdict_id": "v", "check": "Spec", "file_id": "file-a", "page_version": "1", "task_id": "t"}
    answers = [RuntimeError("tico decision ask: busy")] * 2 + [{"answers": {"part_goal": {"noul": 0.9}}}]

    def tico(*args):
        said = answers.pop(0)
        if isinstance(said, Exception):
            raise said
        return said

    monkeypatch.setattr(R, "_tico", tico)
    assert R.ask([row], tmp_path, {}) == ["tico decision ask: busy"]
    assert not list((tmp_path / "answers").iterdir()), "a failed call leaves no answer behind"
    assert R.ask([row], tmp_path, {}) == []
    (saved,) = (tmp_path / "answers").iterdir()
    assert json.loads(saved.read_text())["parts"] == {"goal": 0.9}


def test_the_eval_scores_the_servers_unsure_even_where_its_p_would_band_as_met():
    """The server says unsure at p 0.5 when Jev could not see the whole page or the spec was cut: at a 0.5 bar, banding
    that p again would score met. The eval takes the verdict the judge gives."""
    case = next(c for c in run.load() if c["expected"] == "not_met" and run.check_of(c) == "spec")
    assert run.verdict(0.5, "spec") == "met", "the case this test is about: p alone would read as met"
    row = run.score("j", lambda c: (0.5, 0.0, 5, "unsure"), [case], pause=lambda s: None)
    assert row["false_met"] == 0 and row["rows"][0]["got"] == "unsure"


def test_openrouter_comparison_checks_paid_pinned_typed_answers(monkeypatch):
    import httpx

    model = "acme/decision-v1-20261117"
    fixture = {"type": "score", "score": 0.9, "confidence": 0.9, "probabilities": {"1": 0.9, "0": 0.1}}
    questions = {"score": {"type": "score", "instructions": "How urgent?", "criteria": ["No rush", "Today"]}}
    payload = {"model": model, "answers": {"score": fixture}, "usage": {"cost": 0.0001}}

    def post(url, **kwargs):
        assert url == adapter.ROUTER_DECISIONS
        assert kwargs["json"]["provider"] == {"only": ["acme/us"], "allow_fallbacks": False}
        assert kwargs["json"]["model"] == model
        return httpx.Response(200, json=payload, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", post)
    ask = adapter.openrouter("eval-key", model, "acme/us")
    assert ask("today", questions)["answers"]["score"]["probabilities"] == {0: 0.1, 1: 0.9}
    payload["model"] = "acme/another-version"
    with pytest.raises(J.JudgeError, match="pinned"):
        ask("today", questions)
    payload["model"] = model
    payload["usage"]["cost"] = 0
    with pytest.raises(J.JudgeError, match="paid"):
        ask("today", questions)


def test_the_replay_asks_a_stages_own_bar_as_the_server_does_and_compares_the_verdicts(tmp_path, monkeypatch):
    """Task #4976: the replay asked the preset's text and CHECKS, so it could not measure a bar with an added paragraph.
    With `--rubric`, each page is asked the server's questions for the stage's text (the added paragraph as one more
    part), an answer is kept under those questions, and `compare` reads the verdict the server would give now."""
    import json
    from pathlib import Path

    from backend import pipeline_settings as PS
    from evals.pipeline_judge import rebuild as R

    (tmp_path / "pages").mkdir()
    (tmp_path / "tasks").mkdir()
    (tmp_path / "pages" / "file-a@1.json").write_text(json.dumps({"text": "Two reviews at d34ae47."}))
    (tmp_path / "tasks" / "t.json").write_text(json.dumps({"title": "T", "body": "", "version": 1, "links": []}))
    (tmp_path / "bar.txt").write_text(PS.REVIEW_RUBRIC + "\n\nA bug with no Product spec is reviewed against its task.")
    row = {
        "verdict_id": "v",
        "check": "Two reviews",
        "file_id": "file-a",
        "page_version": "1",
        "task_id": "t",
        "verdict": "unsure",
    }
    asked = []

    def tico(*args):
        questions = json.loads(Path(args[args.index("--questions-file") + 1]).read_text())
        asked.append(sorted(questions))
        return {"answers": {q: {"noul": 0.1 if q == "part_added" else 0.9} for q in questions}}

    monkeypatch.setattr(R, "_tico", tico)
    try:
        R.main(
            [
                "ask",
                "--labels",
                str(_labels(tmp_path, row)),
                "--cache",
                str(tmp_path),
                "--rubric",
                f"two_reviews={tmp_path / 'bar.txt'}",
            ]
        )
        assert asked == [
            sorted(
                ["part_two", "part_names", "part_maker", "part_commit", "part_checked", "part_findings", "part_added"]
            )
        ]
        result = R.compare([row], tmp_path, {})
        assert result["checks"]["two_reviews"]["moves"] == {"unsure -> not_met": 1}
        assert "added paragraph" in result["changed"][0]["reason"]
        assert (
            R.verdict_at(
                "two_reviews",
                dict.fromkeys(["two", "names", "maker", "commit", "checked", "findings"], 0.9),
                0.5,
                added="x",
            )
            == "unsure"
        ), "the added part unanswered is unsure, never met"
    finally:
        R.RUBRICS.clear()
        R.RUBRICS.update(R.RUBRIC_OF)
    assert R.compare([row], tmp_path, {})["checks"]["two_reviews"]["unanswered"] == 1, "the preset's text is asked anew"


def _labels(tmp_path, row):
    import csv

    path = tmp_path / "labels.csv"
    with path.open("w", newline="") as out:
        writer = csv.DictWriter(out, fieldnames=list(row))
        writer.writeheader()
        writer.writerow(row)
    return path


def test_the_replay_gives_the_servers_verdict_for_a_page_jev_did_not_see_whole(tmp_path):
    """Review 1 on #5624: `compare` read the verdict from the parts alone, so a page cut at TEXT_CHARS, or a met on a
    task whose request was cut at SPEC_CHARS, counted as met where the server says unsure (pipeline_judges._finish)."""
    import json

    from backend import pipeline_judges as P
    from evals.pipeline_judge import rebuild as R

    (tmp_path / "pages").mkdir()
    (tmp_path / "tasks").mkdir()
    (tmp_path / "answers").mkdir()
    (tmp_path / "pages" / "file-a@1.json").write_text(json.dumps({"text": "Two reviews. " * (P.TEXT_CHARS // 10)}))
    # Task #5996: the page names its builder and second review, so the makers named decide the maker part.
    named = "Two reviews at d34ae47. Builder: Claude Opus 5.5. Second review: GPT-6 Luna at d34ae47."
    (tmp_path / "pages" / "file-b@1.json").write_text(json.dumps({"text": named}))
    short = {"title": "T", "body": "", "version": 1, "links": []}
    (tmp_path / "tasks" / "t.json").write_text(json.dumps(short))
    (tmp_path / "tasks" / "u.json").write_text(json.dumps(short | {"request": {"text": "x" * (P.SPEC_CHARS + 1)}}))
    good = dict.fromkeys(["two", "names", "maker", "commit", "checked", "findings"], 0.95)
    rows = []
    for verdict_id, file_id, task_id in (
        ("cut-page", "file-a", "t"),
        ("cut-spec", "file-b", "u"),
        ("whole", "file-b", "t"),
    ):
        row = {
            "verdict_id": verdict_id,
            "check": "Two reviews",
            "file_id": file_id,
            "page_version": "1",
            "task_id": task_id,
            "verdict": "met",
        }
        check, state = R.state_of(row, tmp_path, None)
        key = R._key(row, None, R._questions_of(check, state), R.RUBRICS[check])
        (tmp_path / "answers" / f"{key}.json").write_text(json.dumps({"parts": good}))
        rows.append(row)
    result = R.compare(rows, tmp_path, {})
    assert result["checks"]["two_reviews"]["now"] == {"met": 1, "unsure": 2}
    reasons = {c["verdict_id"]: c["reason"] for c in result["changed"]}
    assert set(reasons) == {"cut-page", "cut-spec"}
    assert reasons["cut-spec"] == P.SPEC_CUT


def test_the_replay_refuses_a_bar_the_server_would_not_read_as_that_check(tmp_path):
    """CodeRabbit on #5624: a `--rubric` text the server asks whole was scored against the check's parts. It is refused."""
    import pytest

    from evals.pipeline_judge import rebuild as R

    (tmp_path / "bar.txt").write_text("Two people reviewed it.")
    try:
        with pytest.raises(SystemExit):
            R.main(
                ["compare", "--labels", str(tmp_path / "none.csv"), "--rubric", f"two_reviews={tmp_path / 'bar.txt'}"]
            )
    finally:
        R.RUBRICS.clear()
        R.RUBRICS.update(R.RUBRIC_OF)
