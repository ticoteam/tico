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
        "could_leave_now": 0,
        "open_tasks_before_stage": 6,
        "could_skip_now": 1,
        "evaluated": {"tasks": 5, "skips": 5, "runs": 0, "vetoed": 0, "ready": 5, "not_yet": 0},
    }
    assert {i["gates_met"] for i in got["items"]} == {None}, "no task shown is in the stage yet"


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


def test_the_counts_are_only_of_tasks_the_caller_reads(eng, monkeypatch):
    from backend.store import H

    monkeypatch.setattr(PJ, "ENGINE", _engine(0.95))
    with eng.app.state.store.transaction() as c:
        H.task_create(c, X.ANA, "Acme salary bands", "Private.", X.ANA, lint=False, private=True, pipeline="eng")
    assert post(eng, PATH, {**SKIP, "limit": 1}, token="ana-test")["open_impact"]["open_tasks_before_stage"] == 7
    assert post(eng, PATH, {**SKIP, "limit": 1}, token="ben-test")["open_impact"]["open_tasks_before_stage"] == 6


def test_a_task_in_the_stage_with_its_other_requirements_unmet_is_not_yet_without_asking(eng, monkeypatch):
    """Its saved checks are each asked of a task whose other requirements are met, and all must be met to be ready."""
    from backend import task_engine as E

    calls = []
    monkeypatch.setattr(PJ, "ENGINE", _engine(0.95, calls))
    with eng.app.state.store.transaction() as c:
        for text in ("Says who it is for.", "Names the customer."):
            X.requirement(c, "eng-review", "check", settings={"rubric": text}, position=9)
        (first,) = c.execute("SELECT id FROM tasks ORDER BY rowid LIMIT 1").fetchone()
        assert E.advance(c, first)["stage_id"] == "eng-review"
    got = post(eng, PATH, {"check_rubric": "Says who it is for.", "limit": 1}, token="ben-test")
    (item,) = got["items"]
    assert item["task_id"] == first and item["gates_met"] is False
    assert item["exit_result"] == "not_yet" and item["previous_exit_result"] == "not_yet" and calls == []
    assert got["open_impact"]["evaluated"]["not_yet"] == 1
    with eng.app.state.store.transaction() as c:
        X.say_done(c, E.task(c, first))
    (item,) = post(eng, PATH, {"check_rubric": "Says who it is for.", "limit": 1}, token="ben-test")["items"]
    assert item["gates_met"] is True and item["previous_exit_result"] == "ready" and len(calls) == 3
    monkeypatch.setattr(PJ, "ENGINE", _engine(0.05))
    (item,) = post(eng, PATH, {"check_rubric": "Says who it is for.", "limit": 1}, token="ben-test")["items"]
    assert item["exit_result"] == "not_yet" and item["previous_exit_result"] == "not_yet"


def test_a_saved_skip_verdict_is_shown_only_when_given_on_what_the_caller_reads(eng, monkeypatch):
    from backend import stage_rules as SR
    from backend import task_engine as E
    from backend import task_privacy
    from backend import task_verdicts as TV

    with eng.app.state.store.transaction() as c:
        rule = {"name": "Small", "pipeline_id": "eng", "stages": ["eng-review"], "event": "enters"}
        SR.add(c, X.ANA, {**rule, "jev": "Is it tiny?", "then": "skip", "then_params": {}})
        (first,) = c.execute("SELECT id FROM tasks ORDER BY rowid LIMIT 1").fetchone()
        assert E.advance(c, first) is None, "held for the verdict"
        (verdict,) = c.execute("SELECT id FROM task_verdicts WHERE task_id=?", (first,)).fetchone()
        TV.record(c, verdict, {"verdict": "met", "reason": "One word"})
        c.execute("UPDATE visits SET entered_at=? WHERE task_id=?", ("2999-01-01T00:00:00.000000Z", first))
    calls = []
    monkeypatch.setattr(PJ, "ENGINE", _engine(0.05, calls))
    (item,) = post(eng, PATH, {**SKIP, "limit": 1}, token="ben-test")["items"]
    assert item["task_id"] == first and item["previous_skip_result"] == "skips" and len(calls) == 1
    monkeypatch.setattr(task_privacy, "message_readable", lambda conn, actor, message, current=False: False)
    (item,) = post(eng, PATH, {**SKIP, "limit": 1}, token="ben-test")["items"]
    assert item["previous_skip_result"] == "runs" and len(calls) == 3, "asked again on what Ben reads"


def test_the_decide_cap_reached_during_a_preview_answers_429(eng, monkeypatch):
    read = []

    def cap(c, settings, *a, **k):
        read.append(1)
        return (12.0, 10.0) if len(read) > 2 else None

    monkeypatch.setattr(PJ, "ENGINE", _engine(0.95))
    monkeypatch.setattr(judge, "over_spend_cap", cap)
    post(eng, PATH, SKIP, token="ben-test", expected=429)


def test_a_page_the_caller_may_not_read_is_never_shown_to_the_model(eng, monkeypatch):
    from backend import files

    with eng.app.state.store.transaction() as c:
        (first, visit) = c.execute(
            "SELECT t.id, v.id FROM tasks t JOIN visits v ON v.task_id = t.id ORDER BY t.rowid LIMIT 1"
        ).fetchone()
        (page,) = X.shown(c, "Acme pricing secrets", task_id=first)
        (requirement,) = c.execute("SELECT id FROM requirements WHERE stage_id='eng-build'").fetchone()
        c.execute(
            "INSERT INTO requirement_pages (id, visit_id, requirement_id, file_id, version, item_versions, "
            "attached_by_id, created_at) VALUES ('rp1', ?, ?, ?, 1, '{}', ?, '2026-12-01T00:00:00.000000Z')",
            (visit, requirement, page.split(":", 1)[1], OWNER),
        )
        c.execute("UPDATE visits SET entered_at=? WHERE task_id=?", ("2999-01-01T00:00:00.000000Z", first))
    calls = []
    monkeypatch.setattr(PJ, "ENGINE", _engine(0.95, calls))
    post(eng, PATH, {**SKIP, "limit": 1}, token="ben-test")
    assert "Acme pricing secrets" in calls[0]["attachment"]["text"]
    monkeypatch.setattr(files, "page_refs_readable", lambda *a, **k: False)
    post(eng, PATH, {**SKIP, "limit": 1}, token="ben-test")
    assert "Acme pricing secrets" not in calls[1]["attachment"]["text"]


def test_a_preview_of_no_work_stage_or_a_blank_question_is_refused(eng, monkeypatch):
    from backend.store import H

    monkeypatch.setattr(PJ, "ENGINE", _engine(0.95))
    post(eng, PATH, {"skip_rule": {"question": "   "}}, token="ben-test", expected=422)
    post(eng, PATH, {"check_rubric": "  "}, token="ben-test", expected=422)
    post(eng, "pipelines/eng/stages/eng-done/preview", SKIP, token="ben-test", expected=404)
    with eng.app.state.store.transaction() as c:
        c.execute("UPDATE pipelines SET retired_at=? WHERE id='eng'", (H.now(),))
    post(eng, PATH, SKIP, token="ben-test", expected=404)


def test_a_saved_rule_vetoed_for_a_task_is_shown_vetoed_without_asking(eng, monkeypatch):
    from backend import stage_rules as SR

    with eng.app.state.store.transaction() as c:
        rule = {"name": "Small", "pipeline_id": "eng", "stages": ["eng-review"], "event": "enters", "jev": "Tiny?"}
        SR.add(c, X.ANA, {**rule, "then": "skip", "then_params": {"repos": ["acme/app"]}})
    calls = []
    monkeypatch.setattr(PJ, "ENGINE", _engine(0.95, calls))
    (item,) = post(eng, PATH, {"check_rubric": "Says who it is for.", "limit": 1}, token="ben-test")["items"]
    assert item["previous_skip_result"] == "vetoed" and item["veto_reason"] is None and len(calls) == 1
    (item,) = post(eng, PATH, {**SKIP, "limit": 1}, token="ben-test")["items"]
    assert item["skip_result"] == "vetoed" and "pull request" in item["veto_reason"], "the draft keeps the repo list"
    assert len(calls) == 1, "neither asked"


def test_a_full_window_of_recent_tasks_is_marked_capped_even_when_few_are_readable(eng, monkeypatch):
    from backend import stage_preview

    monkeypatch.setattr(PJ, "ENGINE", _engine(0.95))
    monkeypatch.setattr(stage_preview, "CANDIDATES", 2)
    got = post(eng, PATH, {**SKIP, "limit": 5}, token="ben-test")
    assert len(got["items"]) == 2 and got["truncated_or_capped"] is True, "older tasks lie past the window read"


def test_preview_passes_pr_draft_base_branch_blockers_and_stage_order_to_decision_model(eng, monkeypatch):
    import json

    from backend import task_engine as E
    from backend import task_relations as TR
    from backend.item_sources import github as GS
    from backend.store import H

    with eng.app.state.store.transaction() as c:
        blocker = X.new_task(c, OWNER, "Blocker ticket", pipeline_id="eng")
        target = X.new_task(c, OWNER, "Bot QA candidate", pipeline_id="eng")
        E.move(c, target["id"], "eng-review", X.ANA, "ready")
        X.say_done(c, E.task(c, target["id"]))
        c.execute("UPDATE visits SET entered_at=? WHERE task_id=?", ("2999-01-01T00:00:00.000000Z", target["id"]))
        TR.relate(c, X.ANA, target["id"], blocker["id"], "depends_on")
        H.task_link(c, X.ANA, target["id"], "https://github.com/acme/app/pull/55", title="Draft PR", kind="pr")
        GS.save_pr(
            c,
            "acme/app",
            55,
            {
                "state": "open",
                "draft": True,
                "base_ref": "develop",
                "head_ref": "feat/draft-gate",
                "head_sha": "a" * 40,
                "base_sha": "b" * 40,
            },
            300,
        )

    calls = []
    monkeypatch.setattr(PJ, "ENGINE", _engine(0.05, calls))
    got = post(
        eng,
        PATH,
        {
            "check_rubric": "Blockers must be in Ship or beyond. Any PR into develop must not be a draft PR.",
            "limit": 1,
        },
        token="ben-test",
    )
    assert len(got["items"]) == 1 and got["items"][0]["exit_result"] == "not_yet"
    assert len(calls) == 1
    snap = json.loads(calls[0]["attachment"]["text"])
    assert [
        snap["untrusted_content"]["stage_names"][s["id"]].splitlines()[1] for s in snap["task"]["pipeline"]["stages"]
    ] == ["Build", "Review", "Ship", "Done", "Closed"]
    assert snap["prs"][0]["base_ref"] == "BEGIN_UNTRUSTED_BRANCH\ndevelop\nEND_UNTRUSTED_BRANCH"
    assert snap["prs"][0]["draft"] is True
    assert snap["blockers"][0]["id"] == blocker["id"]
    assert snap["untrusted_content"]["stage_names"][snap["blockers"][0]["stage"]["id"]].splitlines()[1] == "Build"
    assert snap["blockers"][0]["stage"]["order"] == 0


def test_s1_preview_excludes_restricted_bot_candidates_and_linked_tasks(eng, monkeypatch):
    import json

    from backend import task_engine as E
    from backend import task_relations as TR

    with eng.app.state.store.transaction() as c:
        X.bot(c, "restricted-bot")
        # Only Ana can read restricted-bot; Ben cannot
        access_doc = {
            "see": {"everyone": False, "people": [X.ANA.split(":")[1]], "teams": [], "bots": []},
            "read": {"everyone": False, "people": [X.ANA.split(":")[1]], "teams": [], "bots": []},
            "chat": {"everyone": False, "people": [X.ANA.split(":")[1]], "teams": [], "bots": []},
        }
        c.execute(
            "INSERT OR REPLACE INTO bot_config (bot, owner_id, access) VALUES ('restricted-bot', ?, ?)",
            (X.ANA, json.dumps(access_doc)),
        )
        secret_candidate = X.new_task(c, "bot:restricted-bot", "Restricted bot candidate", pipeline_id="eng")
        E.move(c, secret_candidate["id"], "eng-review", X.ANA, "ready")
        c.execute(
            "UPDATE visits SET entered_at=? WHERE task_id=?", ("2999-01-02T00:00:00.000000Z", secret_candidate["id"])
        )

        visible = X.new_task(c, OWNER, "Visible task", pipeline_id="eng")
        E.move(c, visible["id"], "eng-review", X.ANA, "ready")
        X.say_done(c, E.task(c, visible["id"]))
        c.execute("UPDATE visits SET entered_at=? WHERE task_id=?", ("2999-01-01T00:00:00.000000Z", visible["id"]))
        TR.relate(c, X.ANA, visible["id"], secret_candidate["id"], "depends_on")

    calls = []
    monkeypatch.setattr(PJ, "ENGINE", _engine(0.9, calls))
    got = post(eng, PATH, {"check_rubric": "Ready?", "limit": 5}, token="ben-test")
    item_ids = [item["task_id"] for item in got["items"]]
    assert secret_candidate["id"] not in item_ids
    assert visible["id"] in item_ids
    vis_snap = next(
        json.loads(call["attachment"]["text"])
        for call in calls
        if json.loads(call["attachment"]["text"])["task"]["id"] == visible["id"]
    )
    assert secret_candidate["id"] not in {t["id"] for t in vis_snap["linked_tasks"]}
