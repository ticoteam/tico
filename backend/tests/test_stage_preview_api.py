"""The dry-run preview of a stage's plain-English rules (`POST /api/v2/pipelines/{id}/stages/{sid}/preview`,
backend/stage_preview.py): who may ask, the Decide cap, only tasks the caller reads, at most five, and nothing written.

The org (backend/tests/helpers/org_rules.py): Ana owns the company, Ben manages Engineering, Cara is a plain member,
Ops is a bot. The decision model is a fake engine (pipeline_judges.ENGINE)."""

import pytest

from backend import judge
from backend import pipeline_judges as PJ
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import as_member, post
from backend.tests.helpers.org_rules import org

OWNER = "bot:builder"
STAGES = (
    {"name": "Build", "owner": OWNER, "requirements": [{"kind": "owner_done"}]},
    {"name": "Review", "owner": OWNER, "requirements": [{"kind": "owner_done"}]},
    {"name": "Ship", "owner": OWNER, "requirements": [{"kind": "owner_done"}]},
)
PATH = "pipelines/eng/stages/eng-review/preview"
SKIP = {"skip_rule": {"question": "Is this a one-line copy fix?"}}
TABLES = ("tasks", "visits", "stage_skips", "stage_rules", "requirements", "task_verdicts", "answers")


def _engine(p, calls=None):
    def ask(model, state, questions, label):
        if calls is not None:
            calls.append(state)
        return {"p": p, "reason": "One word changed", "model": model, "cost_usd": 0.01}

    return ask


@pytest.fixture
def eng(api, monkeypatch):
    org(api)
    as_member(api, "ben@acme.example")
    monkeypatch.setattr(judge, "over_spend_cap", lambda c, settings, *a, **k: None)
    with api.app.state.store.transaction() as c:
        X.bot(c, "builder")
        X.pipeline(c, "eng", "Engineering", STAGES, manager="human:ben")
        rows = [X.new_task(c, OWNER, f"Copy fix {n}", pipeline_id="eng") for n in range(6)]
        X.say_done(c, rows[0])
    return api


def _state(api):
    with api.app.state.store.read() as c:
        return {t: c.execute(f"SELECT count(*), max(rowid) FROM {t}").fetchone()[:] for t in TABLES} | {
            "versions": c.execute(
                "SELECT group_concat(version) FROM (SELECT version FROM tasks ORDER BY id)"
            ).fetchone()[0]
        }


def test_a_preview_asks_the_model_of_five_recent_tasks_counts_the_open_ones_and_writes_nothing(eng, monkeypatch):
    calls = []
    monkeypatch.setattr(PJ, "ENGINE", _engine(0.95, calls))
    before = _state(eng)
    got = post(eng, PATH, {**SKIP, "check_rubric": "Says who it is for."}, token="ben-test")
    assert _state(eng) == before, "a preview writes no task, visit, skip, rule, requirement or verdict"
    assert len(got["items"]) == 5 and got["truncated_or_capped"] is True
    assert {i["skip_result"] for i in got["items"]} == {"skips"}
    assert {i["exit_result"] for i in got["items"]} == {"ready"}
    assert all(i["previous_skip_result"] is None for i in got["items"]), "the stage has no saved skip rule"
    assert len(calls) == 10
    assert all("BEGIN_UNTRUSTED" in state["attachment"]["text"] for state in calls)
    assert got["open_impact"] == {
        "open_tasks_in_stage": 0,
        "would_leave_now": 0,
        "open_tasks_before_stage": 6,
        "would_skip_now": 1,
    }


def test_a_no_runs_the_stage_and_a_failed_call_is_null_with_its_reason(eng, monkeypatch):
    monkeypatch.setattr(PJ, "ENGINE", _engine(0.05))
    got = post(eng, PATH, {**SKIP, "limit": 1}, token="ben-test")
    (item,) = got["items"]
    assert item["skip_result"] == "runs"

    def broken(model, state, questions, label):
        raise PJ.JudgeError("The model is down")

    monkeypatch.setattr(PJ, "ENGINE", broken)
    (item,) = post(eng, PATH, {**SKIP, "limit": 1}, token="ben-test")["items"]
    assert item["skip_result"] is None and item["skip_reason"]


def test_only_a_person_who_may_change_the_pipeline_or_a_bot_may_preview(eng, monkeypatch):
    monkeypatch.setattr(PJ, "ENGINE", _engine(0.95))
    post(eng, PATH, SKIP, token="cara-test", expected=403)
    post(eng, PATH, {**SKIP, "limit": 1}, token="ops-test")
    post(eng, "pipelines/nope/stages/eng-review/preview", SKIP, token="ben-test", expected=404)
    post(eng, PATH, {}, token="ben-test", expected=422)


def test_the_decide_cap_answers_429_before_any_call(eng, monkeypatch):
    calls = []
    monkeypatch.setattr(PJ, "ENGINE", _engine(0.95, calls))
    monkeypatch.setattr(judge, "over_spend_cap", lambda c, settings, *a, **k: (12.0, 10.0))
    post(eng, PATH, SKIP, token="ben-test", expected=429)
    assert calls == []


def test_a_task_the_caller_may_not_read_is_never_a_candidate(eng, monkeypatch):
    from backend import task_privacy
    from backend.store import H

    monkeypatch.setattr(PJ, "ENGINE", _engine(0.95))
    with eng.app.state.store.transaction() as c:
        secret = H.task_create(
            c, X.ANA, "Acme salary bands", "Private.", X.ANA, lint=False, private=True, pipeline="eng"
        )["id"]
        c.execute("UPDATE visits SET entered_at=? WHERE task_id=?", ("2999-01-01T00:00:00.000000Z", secret))
        assert not task_privacy.task_readable(
            c, eng.app.state.store.settings.test_identities["ops-test"], {"id": secret}
        )
    got = post(eng, PATH, SKIP, token="ops-test")
    assert secret not in [i["task_id"] for i in got["items"]]


def test_a_draft_on_the_first_stage_is_vetoed_without_asking(eng, monkeypatch):
    calls = []
    monkeypatch.setattr(PJ, "ENGINE", _engine(0.95, calls))
    got = post(eng, "pipelines/eng/stages/eng-build/preview", {**SKIP, "limit": 2}, token="ben-test")
    assert {i["skip_result"] for i in got["items"]} == {"vetoed"}
    assert "first stage" in got["items"][0]["veto_reason"]
    assert calls == []
