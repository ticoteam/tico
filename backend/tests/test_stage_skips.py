"""Skip this stage when (backend/stage_skips.py): a stage a ready task passes over when the decision model says its
question holds, checked in code first, never written as a visit, taken away by a move back, cleared on Done.

Synthetic rows only (backend/tests/helpers/engine.py). The decision model is a fake engine (pipeline_judges.ENGINE).
"""

import pytest

from backend import pipeline_judges as PJ
from backend import stage_rules as SR
from backend import stage_skips as SS
from backend import task_engine as E
from backend import task_verdicts as TV
from backend.store import H, Problem
from backend.tests.helpers import engine as X

OWNER = "bot:builder"
STAGES = (
    {"name": "Build", "owner": OWNER, "requirements": [{"kind": "owner_done"}]},
    {"name": "Review", "owner": OWNER, "requirements": [{"kind": "owner_done"}]},
    {"name": "Ship", "owner": OWNER, "requirements": [{"kind": "owner_done"}]},
)
BUILD, REVIEW, SHIP = "flow-build", "flow-review", "flow-ship"
QUESTION = "Is this a one-line copy fix with nothing to review?"


def _skip_rule(c, stage=REVIEW, **more):
    fields = {"name": "Copy fixes", "pipeline_id": "flow", "stages": [stage], "event": "enters", "jev": QUESTION}
    return SR.add(c, X.ANA, {**fields, "then": "skip", **more})


def _engine(p, calls=None):
    def ask(model, state, questions, label):
        if calls is not None:
            calls.append(state)
        return {"p": p, "reason": "One word changed", "model": model, "cost_usd": 0.01}

    return ask


@pytest.fixture
def store(company):
    with company.transaction() as c:
        X.bot(c, "builder")
        X.pipeline(c, "flow", "Flow", STAGES)
    return company


def _ready(store):
    """A task in Build with its work done, as the engine first reads it: the skip verdict owed and the task held."""
    with store.transaction() as c:
        rule = _skip_rule(c)
        row = X.new_task(c, OWNER, "Fix the typo on the pricing page", pipeline_id="flow")
        X.say_done(c, row)
        assert E.advance(c, row["id"]) is None, "held for the decision model's answer"
        return E.task(c, row["id"]), rule


def _visits(c, task_id):
    return [r[0] for r in c.execute("SELECT stage_id FROM visits WHERE task_id=? ORDER BY entered_at", (task_id,))]


def test_a_ready_task_waits_for_the_verdict_then_skips_the_stage_with_no_visit(store, monkeypatch):
    row, rule = _ready(store)
    with store.read() as c:
        (owed,) = c.execute("SELECT subject_id, verdict FROM task_verdicts WHERE task_id=?", (row["id"],)).fetchall()
        assert tuple(owed) == (rule["id"], "pending")
        assert E.task(c, row["id"])["stage_id"] == BUILD
    calls = []
    monkeypatch.setattr(PJ, "ENGINE", _engine(0.95, calls))
    assert TV.run(store, H.shift(H.now(), seconds=1)) == 1
    (state,) = calls
    assert state["requirement"]["rubric"] == QUESTION
    assert "BEGIN_UNTRUSTED" in state["attachment"]["text"], "the task's words reach the model fenced"
    with store.read() as c:
        moved = E.task(c, row["id"])
        assert moved["stage_id"] == SHIP
        assert REVIEW not in _visits(c, row["id"]), "a skip never writes a visit"
        (skip,) = c.execute("SELECT stage_id, kind, rule_id FROM stage_skips WHERE task_id=?", (row["id"],)).fetchall()
        assert tuple(skip) == (REVIEW, "skipped", rule["id"])
        assert "stage_skipped" in X.events(c, row["id"])


def test_a_no_or_an_unsure_enters_the_stage_as_usual(store, monkeypatch):
    row, _rule = _ready(store)
    monkeypatch.setattr(PJ, "ENGINE", _engine(0.05))
    TV.run(store, H.shift(H.now(), seconds=1))
    with store.read() as c:
        assert E.task(c, row["id"])["stage_id"] == REVIEW
        assert c.execute("SELECT count(*) FROM stage_skips").fetchone()[0] == 0


def test_a_verdict_not_given_in_time_lets_the_task_enter_the_stage(store):
    row, _rule = _ready(store)
    with store.transaction() as c:
        task = E.task(c, row["id"])
        assert SS.holds(c, task)
        later = H.shift(H.now(), seconds=SS.WAIT_S + 1)
        assert not SS.holds(c, task, later), "fails closed into the stage: it never waits forever"


def test_a_manual_jump_records_no_skip_and_a_move_back_takes_the_skip_away_until_done(store, monkeypatch):
    row, _rule = _ready(store)
    monkeypatch.setattr(PJ, "ENGINE", _engine(0.95))
    TV.run(store, H.shift(H.now(), seconds=1))
    with store.transaction() as c:
        task = E.task(c, row["id"])
        assert task["stage_id"] == SHIP
        E.move(c, row["id"], BUILD, X.ANA, "Needs another look")
        rows = c.execute("SELECT stage_id, kind, cleared_at IS NULL FROM stage_skips WHERE task_id=?", (row["id"],))
        live = {(r[0], r[1]) for r in rows if r[2]}
        assert (REVIEW, "skipped") not in live, "the stage it goes back over runs this time"
        assert {(BUILD, "revoked"), (REVIEW, "revoked"), (SHIP, "revoked")} <= live
        back = E.task(c, row["id"])
        assert SS.assess(c, back, E.stage(c, REVIEW)).state == SS.VETOED
        assert SS.resolve_next(c, back)[0]["id"] == REVIEW
        E.move(c, row["id"], E.DONE, X.ANA, "Shipped")
        assert c.execute("SELECT count(*) FROM stage_skips WHERE cleared_at IS NULL").fetchone()[0] == 0


def test_a_jump_past_the_stage_by_hand_is_held_to_it(store, monkeypatch):
    """Only NEXT or the engine's own move takes a skip: a jump to Ship by name is held to Review like any jump."""
    row, _rule = _ready(store)
    monkeypatch.setattr(PJ, "ENGINE", _engine(0.95))
    with store.transaction() as c:
        verdict = c.execute("SELECT id FROM task_verdicts WHERE task_id=?", (row["id"],)).fetchone()[0]
        TV.record(c, verdict, {"verdict": "met", "reason": "yes"})
        task = E.task(c, row["id"])
        assert SS.resolve_next(c, task)[0]["id"] == SHIP
        assert SS.verified(c, task, E.stage(c, SHIP)), "NEXT would pass over Review"
        with pytest.raises(H.Refused):
            E.move(c, row["id"], SHIP, OWNER)
        assert c.execute("SELECT count(*) FROM stage_skips").fetchone()[0] == 0


def test_code_work_is_vetoed_in_code_before_the_model_is_asked(store):
    """A pipeline that asks GitHub of its PRs is code work: no open PR (or no fresh facts) stops the skip, and no
    verdict is owed."""
    with store.transaction() as c:
        X.requirement(c, BUILD, **X.github("checks_pass"))
        _skip_rule(c)
        row = X.new_task(c, OWNER, "Change the deploy script", pipeline_id="flow")
        found = SS.assess(c, row, E.stage(c, REVIEW))
        assert (found.state, found.reason) == (SS.VETOED, "No open pull request is linked")
        assert SS.owe(c, row).state == SS.VETOED
        assert c.execute("SELECT count(*) FROM task_verdicts").fetchone()[0] == 0


def _refused(match):
    return pytest.raises(Problem, match=match)


def test_a_skip_rule_is_refused_where_a_skip_would_leave_work_undone(store):
    with store.transaction() as c:
        with _refused("first stage"):
            _skip_rule(c, stage=BUILD)
        with _refused("enters"):
            SR.add(
                c,
                X.ANA,
                {
                    "name": "x",
                    "pipeline_id": "flow",
                    "stages": [REVIEW],
                    "event": "timer",
                    "timer": {"kind": "quiet", "hours": 1},
                    "jev": QUESTION,
                    "then": "skip",
                },
            )
        with _refused("question"):
            _skip_rule(c, jev="")
        c.execute("UPDATE stages SET on_enter=? WHERE id=?", ('{"file": "Report"}', SHIP))
        with _refused("does something when a task enters"):
            _skip_rule(c, stage=SHIP)
        rule = _skip_rule(c)
        with _refused("already has a Skip"):
            _skip_rule(c, name="Twice")
        assert SR.skip_problem(c, "flow", REVIEW, rule["id"]) == ""
        X.requirement(c, REVIEW, "ok", who_oks="people_only")
        assert "only a person OKs" in SR.skip_problem(c, "flow", REVIEW, rule["id"])
        with _refused("only a person OKs"):
            SR.edit(c, X.ANA, rule["id"], {"jev": "Is it tiny?"})


def test_a_skip_that_no_longer_holds_takes_the_stage_away_from_the_engine(store, monkeypatch):
    """A stage that gains a gate after a pass: the engine re-reads the rule's problems and the task enters it."""
    row, rule = _ready(store)
    monkeypatch.setattr(PJ, "ENGINE", _engine(0.95))
    with store.transaction() as c:
        verdict = c.execute("SELECT id FROM task_verdicts WHERE task_id=?", (row["id"],)).fetchone()[0]
        TV.record(c, verdict, {"verdict": "met", "reason": "yes"})
        X.requirement(c, REVIEW, "ok", who_oks="people_only")
        task = E.task(c, row["id"])
        assert SS.assess(c, task, E.stage(c, REVIEW), rule).state == SS.VETOED
        assert E.advance(c, row["id"])["stage_id"] == REVIEW


def test_a_pipeline_save_that_puts_a_gate_on_a_skipped_stage_is_refused(store):
    from backend import pipeline_settings as PS

    with store.transaction() as c:
        _skip_rule(c)
        record = PS.read(c, "flow")
        record["stages"][1]["requirements"].append({"kind": "ok", "person_id": X.ANA, "who_oks": "people_only"})
        with pytest.raises(Exception, match=PS.SKIP_CONFLICT) as refused:
            PS.save(c, X.ANA, record)
        assert getattr(refused.value, "status", 422) == 422
        record = PS.read(c, "flow")
        record["stages"] = [record["stages"][1], record["stages"][0], record["stages"][2]]
        with pytest.raises(Exception, match="first stage"):
            PS.save(c, X.ANA, record)


PR = "acme/app#7"


def _pinned(c, row, head="a" * 40):
    """The task skipped Review at `head`, as record_skips writes it."""
    c.execute(
        "INSERT INTO stage_skips (id, task_id, stage_id, kind, rule_id, visit_id, heads_json, by_actor, created_at) "
        "VALUES (?,?,?,'skipped',?,?,?,?,?)",
        (
            H.new_id(),
            row["id"],
            REVIEW,
            _skip_rule(c)["id"],
            row["visit"]["id"],
            f'{{"{PR}": "{head}"}}',
            "tico",
            H.now(),
        ),
    )


@pytest.fixture
def prs(monkeypatch):
    """The task's open PRs and their facts as Tico reads them now."""
    from backend import task_snapshots as TS

    now = {"heads": {PR: "a" * 40}, "protected": False}
    monkeypatch.setattr(SS, "heads_of", lambda conn, row: dict(now["heads"]))
    monkeypatch.setattr(TS, "open_prs", lambda conn, task_id: [{"repo": "acme/app", "number": 7}])
    clean = {"trusted_reviewer": True, "fresh_for_head": True, "paths_truncated": False}
    monkeypatch.setattr(
        TS, "security", lambda conn, found, **kw: ({**clean, "protected_paths_touched": now["protected"]}, [])
    )
    return now


def test_a_skip_still_holds_when_only_a_label_changed_on_the_same_commit(store, prs):
    with store.transaction() as c:
        row = X.new_task(c, OWNER, "Fix copy", pipeline_id="flow")
        _pinned(c, row)
        assert SS.revalidate(c, row) is None
        prs["heads"] = {PR: "a" * 40, "acme/app#8": "c" * 40}
        assert "linked since" in SS.revalidate(c, row)[1]
        prs["heads"] = {PR: "a" * 40}
        prs["protected"] = True
        assert "protected path" in SS.revalidate(c, row)[1]


def test_a_new_commit_after_a_skip_sends_the_task_back_to_it_before_the_merge_queue(store, prs):
    with store.transaction() as c:
        c.execute("UPDATE stages SET on_enter=? WHERE id=?", ('{"act": "github.queue"}', SHIP))
        row = X.new_task(c, OWNER, "Fix copy", pipeline_id="flow")
        X.say_done(c, row)
        _pinned(c, row)
        prs["heads"] = {PR: "d" * 40}
        stage, why = SS.revalidate(c, row)
        assert stage["id"] == REVIEW and "new commits" in why
        moved = E.move(c, row["id"], SHIP, X.ANA, "Ready to merge")
        assert moved["stage_id"] == REVIEW, "the stage it skipped runs before the merge queue"
        live = c.execute(
            "SELECT kind FROM stage_skips WHERE task_id=? AND stage_id=? AND cleared_at IS NULL", (row["id"], REVIEW)
        ).fetchall()
        assert [r[0] for r in live] == ["revoked"], "its skip is over: the next move to Ship is not pulled again"
        assert SS.revalidate(c, E.task(c, row["id"])) is None
