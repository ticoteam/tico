"""Skip this stage when (backend/stage_skips.py): a stage a ready task passes over when the decision model says its
question holds, checked in code first, never written as a visit, taken away by a move back, cleared on Done.

Synthetic rows only (backend/tests/helpers/engine.py). The decision model is a fake engine (pipeline_judges.ENGINE).
"""

import json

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
        move_row = c.execute(
            "SELECT data FROM history_events WHERE subject_type='task' AND subject_id=? AND kind='move' "
            "ORDER BY rowid DESC LIMIT 1",
            (row["id"],),
        ).fetchone()
        (skip_reason,) = c.execute("SELECT reason FROM stage_skips WHERE task_id=?", (row["id"],)).fetchone()
        reasons = json.loads(move_row[0])["reasons"]
        assert reasons[0] == skip_reason[:200]
        assert reasons[0].startswith("Skipped Review: Copy fixes")
        assert "Owner says done" in reasons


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


def test_a_rule_that_names_its_repos_skips_nothing_without_a_pr_and_owes_no_verdict(store):
    with store.transaction() as c:
        _skip_rule(c, then_params={"repos": ["acme/app"]})
        row = X.new_task(c, OWNER, "Fix the typo", pipeline_id="flow")
        X.say_done(c, row)
        found = SS.owe(c, E.task(c, row["id"]))
        assert (found.state, found.reason) == (SS.VETOED, "No open pull request is linked")
        assert c.execute("SELECT count(*) FROM task_verdicts").fetchone()[0] == 0
        assert E.advance(c, row["id"])["stage_id"] == REVIEW


def test_a_pending_skip_whose_stage_can_no_longer_be_skipped_is_retired_unasked(store, monkeypatch):
    row, _rule = _ready(store)
    with store.transaction() as c:
        c.execute("UPDATE stages SET on_enter=? WHERE id=?", ('{"file": "Report"}', REVIEW))
    calls = []
    monkeypatch.setattr(PJ, "ENGINE", _engine(0.95, calls))
    assert TV.run(store, H.shift(H.now(), seconds=1)) == 0
    assert calls == []
    with store.read() as c:
        assert c.execute("SELECT count(*) FROM task_verdicts").fetchone()[0] == 0


def test_a_question_edited_while_owed_is_asked_as_it_is_now_and_never_answers_the_old_one(store, monkeypatch):
    row, rule = _ready(store)
    with store.transaction() as c:
        SR.edit(c, X.ANA, rule["id"], {"jev": "Is it a docs-only change?"})
    calls = []
    monkeypatch.setattr(PJ, "ENGINE", _engine(0.95, calls))
    TV.run(store, H.shift(H.now(), seconds=1))
    (state,) = calls
    assert state["requirement"]["rubric"] == "Is it a docs-only change?"
    with store.transaction() as c:
        assert E.task(c, row["id"])["stage_id"] == SHIP
        E.move(c, row["id"], BUILD, X.ANA, "Again")
        E.move(c, row["id"], E.DONE, X.ANA, "Done")
        E.move(c, row["id"], E.REOPEN, X.ANA, "Reopened")
        SR.edit(c, X.ANA, rule["id"], {"jev": QUESTION})
        task = E.task(c, row["id"])
        assert SS.assess(c, task, E.stage(c, REVIEW)).state == SS.PENDING, "no pass stands under the old question"


def test_a_ready_task_snoozed_by_its_own_bot_still_gets_its_verdict_and_moves_on(store, monkeypatch):
    with store.transaction() as c:
        _skip_rule(c)
        row = X.new_task(c, OWNER, "Fix the typo", pipeline_id="flow")
        E.snooze(c, row["id"], OWNER, "until checks pass", H.shift(H.now(), days=7), seen_version=row["version"])
        X.say_done(c, E.task(c, row["id"]))
        assert not E.move_on_past_own_snooze(c, row["id"], "Everything this stage asks is met")
        assert E.task(c, row["id"])["snooze"], "held for the verdict, still snoozed"
        assert c.execute("SELECT count(*) FROM task_verdicts").fetchone()[0] == 1, "owed outside the rolled-back move"
        c.execute("DELETE FROM task_verdicts")
        assert SS.scan(c, 50) == 1, "the Heartbeat owes it too"
    monkeypatch.setattr(PJ, "ENGINE", _engine(0.95))
    TV.run(store, H.shift(H.now(), seconds=1))
    with store.read() as c:
        moved = E.task(c, row["id"])
        assert moved["stage_id"] == SHIP and not moved.get("snooze")


def test_older_visits_that_owe_nothing_never_keep_a_ready_one_from_its_verdict(store):
    with store.transaction() as c:
        _skip_rule(c)
        rows = [X.new_task(c, OWNER, f"Task {n}", pipeline_id="flow") for n in range(55)]
        X.say_done(c, rows[50])
        assert SS.scan(c, 50) == 1
        (owed,) = c.execute("SELECT task_id FROM task_verdicts").fetchone()
        assert owed == rows[50]["id"]


def _side(c):
    X.pipeline(c, "side", "Side", STAGES + ({"name": "Park", "owner": OWNER},))
    c.execute("UPDATE stages SET side=1 WHERE id='side-park'")
    fields = {"name": "Copy", "pipeline_id": "side", "stages": ["side-review"], "event": "enters", "jev": QUESTION}
    SR.add(c, X.ANA, {**fields, "then": "skip"})
    row = X.new_task(c, OWNER, "Fix the typo", pipeline_id="side")
    X.say_done(c, row)
    E.advance(c, row["id"])
    (verdict,) = c.execute("SELECT id FROM task_verdicts WHERE task_id=?", (row["id"],)).fetchone()
    TV.record(c, verdict, {"verdict": "met", "reason": "yes"})
    assert E.advance(c, row["id"])["stage_id"] == "side-ship"
    return row["id"]


def test_going_back_through_a_side_stage_takes_the_skip_away_as_a_move_back_does(store):
    with store.transaction() as c:
        task_id = _side(c)
        E.move(c, task_id, "side-park", X.ANA, "Parked")
        E.move(c, task_id, "side-build", X.ANA, "Start over")
        live = {
            (r[0], r[1])
            for r in c.execute(
                "SELECT stage_id, kind FROM stage_skips WHERE task_id=? AND cleared_at IS NULL", (task_id,)
            )
        }
        assert ("side-review", "revoked") in live and ("side-review", "skipped") not in live
        assert SS.assess(c, E.task(c, task_id), E.stage(c, "side-review")).state == SS.VETOED


def test_a_side_stage_left_for_a_stage_past_the_furthest_reached_revokes_nothing(store):
    with store.transaction() as c:
        task_id = _side(c)
        row = E.task(c, task_id)
        c.execute("DELETE FROM stage_skips")
        assert SS.revoke(c, {**row, "stage_id": "side-park"}, E.stage(c, "side-build"), X.ANA, "x") == [
            "side-build",
            "side-review",
            "side-ship",
        ]
        c.execute("DELETE FROM stage_skips")
        c.execute("DELETE FROM visits WHERE task_id=? AND stage_id <> 'side-build'", (task_id,))
        assert SS.revoke(c, {**row, "stage_id": "side-park"}, E.stage(c, "side-ship"), X.ANA, "x") == []
        assert SS.revoke(c, row, {"id": "side-park"}, X.ANA, "x") == []


def _ideas(c):
    stages = (
        {"name": "Ideas", "by_hand": True, "requests_move_on": True},
        {"name": "Review", "owner": OWNER, "requirements": [{"kind": "owner_done"}]},
    )
    X.pipeline(c, "ideas", "Ideas", stages)
    fields = {"name": "Small", "pipeline_id": "ideas", "stages": ["ideas-review"], "event": "enters", "jev": QUESTION}
    SR.add(c, X.ANA, {**fields, "then": "skip"})
    return X.new_task(c, X.ANA, "A small idea", pipeline_id="ideas")


def test_a_persons_request_waits_for_its_skip_verdict_then_skips_into_done_and_reopens_clean(store):
    from backend import never_stuck as NS

    with store.transaction() as c:
        row = _ideas(c)
        assert NS._requests(c) == 0, "held for the decision model's answer"
        assert E.task(c, row["id"])["stage_id"] == "ideas-ideas"
        (verdict,) = c.execute("SELECT id FROM task_verdicts WHERE task_id=?", (row["id"],)).fetchone()
        TV.record(c, verdict, {"verdict": "met", "reason": "yes"})
        assert NS._requests(c) == 1
        done = E.task(c, row["id"])
        assert done["status"] == "done" and "ideas-review" not in _visits(c, row["id"])
        assert c.execute("SELECT count(*) FROM stage_skips WHERE kind='skipped'").fetchone()[0] == 1
        assert c.execute("SELECT count(*) FROM stage_skips WHERE cleared_at IS NULL").fetchone()[0] == 0, (
            "the skip into Done is cleared with the cycle"
        )


def test_a_skip_rule_takes_only_its_own_shape_and_no_gate_a_model_never_opens(store):
    """A rule that would skip more than it says, or a stage whose gate no skip opens, is refused before it is saved."""
    with store.transaction() as c:
        with _refused("one stage of one pipeline"):
            _skip_rule(c, stages=[REVIEW, SHIP])
        with _refused("fixed conditions"):
            _skip_rule(c, cond={"snooze_hours_over": 1})
        with _refused("no setting"):
            _skip_rule(c, then_params={"reviewers": ["Ana"]})
        with _refused("list of names"):
            _skip_rule(c, then_params={"repos": "acme/app"})
        assert "main work stage" in SR.skip_problem(c, "flow", "flow-done")
        assert SR.acts_on_enter({"on_enter": "{not json"}), "a stage action that cannot be read is taken to act"
        c.execute("UPDATE stages SET on_enter=? WHERE id=?", ('"file the report"', SHIP))  # unreadable: it acts
        with _refused("does something when a task enters"):
            _skip_rule(c, stage=SHIP)
        X.requirement(c, REVIEW, "item", source="github", condition="pr_merged", can_push_past=0)
        with _refused("nobody moves a task past"):
            _skip_rule(c)


def test_a_pipeline_save_refuses_a_check_with_no_question_or_an_action_on_a_skipped_stage(store):
    from backend import pipeline_settings as PS

    with store.transaction() as c:
        record = PS.read(c, "flow")
        record["stages"][2]["requirements"].append({"kind": "check", "settings": {"rubric": " "}})
        with pytest.raises(Exception, match="decision model check needs its question"):
            PS.save(c, X.ANA, record)
        _skip_rule(c)
        record = PS.read(c, "flow")
        record["stages"][1]["on_enter"] = {"file": "Report"}
        with pytest.raises(Exception, match="do something when a task enters"):
            PS.save(c, X.ANA, record)


def test_a_skip_taken_before_the_task_had_a_pr_or_off_the_main_line_never_pulls_it_back(store, monkeypatch):
    """Only a skip pinned to PR heads can have gone stale; a done task skips nothing more, and pulling back a task
    that is not open does nothing."""
    row, _rule = _ready(store)
    monkeypatch.setattr(PJ, "ENGINE", _engine(0.95))
    TV.run(store, H.shift(H.now(), seconds=1))
    with store.transaction() as c:
        assert E.task(c, row["id"])["stage_id"] == SHIP
        task = E.task(c, row["id"])
        assert SS.revalidate(c, task) is None, "skipped with no PR: nothing to have changed"
        c.execute("UPDATE stage_skips SET heads_json=? WHERE task_id=?", (f'{{"{PR}": "{"a" * 40}"}}', row["id"]))
        c.execute("UPDATE stages SET side=1 WHERE id=?", (REVIEW,))
        assert SS.revalidate(c, E.task(c, row["id"])) is None, "a stage off the main line is not run again"
        E.move(c, row["id"], E.DONE, X.ANA, "Shipped")
        done = E.task(c, row["id"])
        assert SS.resolve_next(c, done)[1] == [] and SS.pull_back(c, row["id"]) is False
        c.execute("DROP TABLE stage_rules")  # a schema from before the rules, as an upgrade's own moves read it
        c.tables_seen.clear()  # and the connection of that upgrade never saw the table
        assert SS.skip_rules(c) == [] and SS.rule_on(c, "flow", REVIEW) is None


def test_a_pending_skip_whose_rule_moved_to_another_stage_is_retired_unasked(store, monkeypatch):
    _ready(store)
    with store.transaction() as c:
        rule = SS.rule_on(c, "flow", REVIEW)
        SR.edit(c, X.ANA, rule["id"], {"stages": [SHIP]})
    calls = []
    monkeypatch.setattr(PJ, "ENGINE", _engine(0.95, calls))
    TV.run(store, H.shift(H.now(), seconds=1))
    with store.read() as c:
        assert calls == [] and c.execute("SELECT count(*) FROM task_verdicts").fetchone()[0] == 0


def test_a_pending_skip_whose_rule_was_retired_is_retired_unasked(store, monkeypatch):
    _row, rule = _ready(store)
    with store.transaction() as c:
        SR.retire(c, X.ANA, rule["id"], "Not needed")
    calls = []
    monkeypatch.setattr(PJ, "ENGINE", _engine(0.95, calls))
    TV.run(store, H.shift(H.now(), seconds=1))
    with store.read() as c:
        assert calls == [] and c.execute("SELECT count(*) FROM task_verdicts").fetchone()[0] == 0


def test_a_skip_verdict_on_a_task_a_person_snoozed_waits_with_it(store):
    row, _rule = _ready(store)
    with store.transaction() as c:
        E.snooze(
            c, row["id"], X.ANA, "waiting on Acme", "2099-01-01T00:00:00Z", seen_version=E.task(c, row["id"])["version"]
        )
        (verdict,) = c.execute("SELECT id FROM task_verdicts WHERE task_id=?", (row["id"],)).fetchone()
        saved = TV.record(c, verdict, {"verdict": "met", "reason": "yes"})
        assert TV.nudge(c, saved) == "" and E.task(c, row["id"])["stage_id"] == BUILD


def test_a_bot_may_suggest_retiring_a_skip_rule_and_a_person_accepting_it_retires_it(store):
    with store.transaction() as c:
        rule = _skip_rule(c)
        suggested = SR.retire(c, OWNER, rule["id"], "Reviews catch real bugs here")
        assert suggested["status"] == "suggested" and suggested["then_params"]["retire"]
        SR.accept(c, X.ANA, suggested["id"])
        assert SR.get(c, rule["id"])["retired_at"]
        with _refused("no setting retire"):
            _skip_rule(c, then_params={"retire": True})


def _live_skips(c, task_id):
    return c.execute(
        "SELECT count(*) FROM stage_skips WHERE task_id=? AND kind='skipped' AND cleared_at IS NULL", (task_id,)
    ).fetchone()[0]


def test_an_undone_close_gives_the_skip_back_with_its_visit_and_a_reopen_starts_clean(store, monkeypatch):
    """The Undo puts back the visit the close ended, and the skip of that cycle with it, so the skip is still checked
    before the merge queue; a plain reopen is a new cycle."""
    row, _rule = _ready(store)
    monkeypatch.setattr(PJ, "ENGINE", _engine(0.95))
    TV.run(store, H.shift(H.now(), seconds=1))
    with store.transaction() as c:
        assert E.task(c, row["id"])["stage_id"] == SHIP and _live_skips(c, row["id"]) == 1
        E.move(c, row["id"], E.CLOSED, X.ANA, "Not needed")
        assert _live_skips(c, row["id"]) == 0
        version = E.task(c, row["id"])["version"]
        E.move(c, row["id"], E.REOPEN, X.ANA, seen_version=version, undo_close=True)
        assert E.task(c, row["id"])["stage_id"] == SHIP and _live_skips(c, row["id"]) == 1
        E.move(c, row["id"], E.CLOSED, X.ANA, "Not needed after all")
        E.move(c, row["id"], E.REOPEN, X.ANA, "Needed again")
        assert _live_skips(c, row["id"]) == 0
