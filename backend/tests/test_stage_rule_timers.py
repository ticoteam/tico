"""Stage rules whose When is a timer (backend/stage_rule_timers.py) on the never-stuck pass: a quiet rule tells each
manager once for all its tasks, with no model call; Move back moves the task with no owner and sets off no other rule
(Stage rules spec, criteria 5 and 6). No stage has a timer of its own any more (the per-stage Late rules and Quiet bot
tasks retired): the timers here are ones a company adds, Quiet (`QUIET`) and Late (`_late`).

Synthetic rows only (backend/tests/helpers/engine.py): two pipelines, each with its own manager bot, and a clock the
test moves.
"""

import json
from datetime import datetime, timedelta, timezone

import pytest

from backend import never_stuck as NS
from backend import stage_rule_timers as T
from backend import stage_rules as SR
from backend import task_depends
from backend import task_engine as E
from backend import task_wakes
from backend.store import H
from backend.tests.helpers import engine as X

ANA = X.ANA
QUIET = "sr_quiet"  # a company's own quiet rule, every stage: 6 h quiet on the bot's turn tells the manager
START = datetime(2030, 1, 7, 9, 0, tzinfo=timezone.utc)
STAGES = (
    {"name": "On deck", "owner": "assignee"},
    {"name": "Build", "owner": "assignee", "requirements": [{"kind": "owner_done"}]},
    {"name": "Review", "owner": "assignee", "requirements": [{"kind": "ok", "person": ANA, "line": "OK it"}]},
)


@pytest.fixture
def c(company, time_machine):
    time_machine.move_to(START, tick=False)
    with company.transaction() as conn:
        for slug in ("builder", "fixer", "lead", "chief"):
            X.bot(conn, slug)
        X.pipeline(conn, "eng", "Eng", STAGES, manager="bot:lead")
        X.pipeline(conn, "ops", "Ops", STAGES, manager="bot:chief")
        _rule(
            conn,
            id=QUIET,
            name="Quiet",
            timer={"kind": "quiet", "hours": 6},
            cond={"owner_kind": "bot", "turn": "bot"},
            then="tell_manager",
            reason="6 h quiet on the bot's turn, blocked tasks included",
        )
        yield conn


@pytest.fixture
def model_calls(monkeypatch):
    """Every ask for the decision model. Timers never make one."""
    from backend import judge

    calls = []
    monkeypatch.setattr(judge, "server_engine", lambda *args, **kwargs: calls.append(args))
    monkeypatch.setattr(judge, "primary_engine", lambda *args, **kwargs: calls.append(args))
    return calls


def _task(c, pipeline, stage, owner, title):
    row = X.new_task(c, owner, title, pipeline_id=pipeline, assignee=owner)
    if stage != "On deck":
        H.task_move(c, ANA, row["id"], f"{pipeline}-{stage.lower().replace(' ', '-')}", "set up for the test")
    return row["id"]


def _title(c, task_id):
    return f"- {H.task(c, task_id)['title']} ("


def _ran(c, task_id):
    """Task Trigger runs on the task, not counting those skipped as a rule's own change."""
    rows = c.execute(
        "SELECT note FROM history_events WHERE subject_id=? AND kind='rule' AND note NOT LIKE '%Skipped%'", (task_id,)
    ).fetchall()
    return len(rows)


def _told(c):
    """The managers' Stage rules wakes: (recipient, body)."""
    rows = c.execute(
        "SELECT recipient_id, body FROM messages WHERE json_extract(refs, '$.wake') = 'stage_rules' ORDER BY rowid"
    ).fetchall()
    return [(r[0], r[1]) for r in rows]


def _owner_told(c, task_id, rule_name):
    """The wakes a task's owner bot was sent for one stage rule: (recipient, body)."""
    rows = c.execute(
        "SELECT recipient_id, body FROM messages WHERE json_extract(refs, '$.task') = ? AND body LIKE ? ORDER BY rowid",
        (task_id, f"%Rule {rule_name}%"),
    ).fetchall()
    return [(r[0], r[1]) for r in rows]


def _history(c, task_id):
    """The Stage rules lines on a task's history, as a person reads them."""
    return [
        r[0]
        for r in c.execute(
            "SELECT note FROM history_events WHERE subject_id=? AND kind='stage_rule' ORDER BY rowid", (task_id,)
        )
    ]


def _rule(c, **fields):
    rule = {
        "id": fields.pop("id", "test-rule"),
        "name": fields.pop("name", "Test rule"),
        "pipeline_id": fields.pop("pipeline_id", ""),
        "stages": json.dumps(fields.pop("stages", [])),
        "event": "timer",
        "timer": json.dumps(fields.pop("timer")),
        "cond": json.dumps(fields.pop("cond", {})),
        "then_do": fields.pop("then"),
        "then_params": json.dumps(fields.pop("then_params", {})),
        "reason": fields.pop("reason", ""),
        "created_by": ANA,
        "created_at": H.now(),
        "updated_at": H.now(),
    }
    assert not fields
    c.execute(
        f"INSERT INTO stage_rules ({', '.join(rule)}) VALUES ({', '.join('?' * len(rule))})", tuple(rule.values())
    )


def test_a_quiet_rule_tells_each_manager_once_for_all_its_tasks_with_no_model_call(c, time_machine, model_calls):
    eng = [_task(c, "eng", "Build", "bot:builder", f"Eng {n}") for n in range(5)]
    ops = [_task(c, "ops", "Build", "bot:fixer", f"Ops {n}") for n in range(2)]
    persons_turn = _task(c, "eng", "Review", "bot:builder", "Waits on Ana's OK")
    persons_own = _task(c, "eng", "Build", ANA, "Ana's own")
    X.settled(c)

    time_machine.shift(timedelta(hours=5, minutes=59))
    NS.check(c)
    assert _told(c) == []  # not 6 h quiet yet

    time_machine.shift(timedelta(minutes=1))
    NS.check(c)
    told = _told(c)
    assert [who for who, _ in told] == ["bot:lead", "bot:chief"] or [who for who, _ in told] == [
        "bot:chief",
        "bot:lead",
    ]
    bodies = dict(told)
    assert bodies["bot:lead"].startswith("Stage rules: 5 tasks.")
    assert bodies["bot:chief"].startswith("Stage rules: 2 tasks.")
    for task_id in eng:
        assert _title(c, task_id) in bodies["bot:lead"]
    for task_id in (persons_turn, persons_own):
        assert _title(c, task_id) not in bodies["bot:lead"]
    assert model_calls == []

    history = c.execute(
        "SELECT note FROM history_events WHERE subject_id=? AND kind='stage_rule'", (ops[0],)
    ).fetchall()
    assert [r[0] for r in history] == ["Rule Quiet: chief was told"]  # no display name, so the slug
    events = c.execute("SELECT count(*) FROM events WHERE action='stage_rule.told'").fetchone()[0]
    assert events == 7

    time_machine.shift(timedelta(minutes=10))
    NS.check(c)
    assert len(_told(c)) == 2  # the same quiet stretch is told once


def test_matches_in_the_same_hour_wait_for_the_managers_next_wake(c, time_machine):
    first = _task(c, "eng", "Build", "bot:builder", "First")
    time_machine.shift(timedelta(minutes=20))
    second = _task(c, "eng", "Build", "bot:builder", "Second")
    time_machine.shift(timedelta(hours=5, minutes=40))
    T.sweep(c)
    assert len(_told(c)) == 1  # the first one only: the second is not quiet yet
    time_machine.shift(timedelta(minutes=20))
    T.sweep(c)
    assert len(_told(c)) == 1  # the second matched, and waits: the manager was told less than an hour ago
    time_machine.shift(timedelta(minutes=40))
    T.sweep(c)
    told = _told(c)
    assert len(told) == 2 and told[1][1].startswith("Stage rules: 1 task.")
    assert _title(c, second) in told[1][1] and _title(c, first) not in told[1][1]


def test_a_comment_starts_the_quiet_timer_again(c, time_machine):
    task_id = _task(c, "eng", "Build", "bot:builder", "Talked about")
    time_machine.shift(timedelta(hours=5))
    H.task_comment(c, ANA, task_id, "How is it going?")
    time_machine.shift(timedelta(hours=2))
    T.sweep(c)
    assert _told(c) == []
    time_machine.shift(timedelta(hours=4))
    T.sweep(c)
    assert len(_told(c)) == 1


def test_move_back_puts_the_task_in_on_deck_with_no_owner_tells_the_manager_and_sets_off_no_other_rule(c, time_machine):
    c.execute("UPDATE stage_rules SET retired_at=? WHERE id=?", (H.now(), QUIET))  # this rule alone
    _rule(
        c,
        name="Quiet in Build",
        pipeline_id="eng",
        stages=["eng-build"],
        timer={"kind": "quiet", "hours": 12},
        then="move_back",
        then_params={"stage": "eng-on-deck"},
    )
    # A Task Trigger on every stage change, which a person's move would set off.
    c.execute(
        "INSERT INTO rules (id, scope_kind, scope_id, event, condition, then_outcome, params, created_by, action_by, "
        "created_at, updated_at) VALUES ('on-move','team','','task.step_changed','{}','action',?,?,?,?,?)",
        (json.dumps({"action": "note", "text": "moved"}), ANA, ANA, H.now(), H.now()),
    )
    task_id = _task(c, "eng", "Build", "bot:builder", "Stalled build")
    assert _ran(c, task_id) == 1  # the trigger runs on a person's move
    time_machine.shift(timedelta(hours=11, minutes=59))
    T.sweep(c)
    assert H.task(c, task_id)["stage_id"] == "eng-build"

    time_machine.shift(timedelta(minutes=1))
    done = T.sweep(c)
    row = H.task(c, task_id)
    assert done["moved"] == 1
    assert row["stage_id"] == "eng-on-deck" and not row["owner_id"]
    notes = [
        r[0] for r in c.execute("SELECT note FROM history_events WHERE subject_id=? AND kind='stage_rule'", (task_id,))
    ]
    assert notes[0].startswith("Rule Quiet in Build:")
    ((who, body),) = _told(c)
    assert who == "bot:lead" and _title(c, task_id) in body
    assert _ran(c, task_id) == 1  # and not on the rule's move
    assert c.execute("SELECT count(*) FROM events WHERE action='stage_rule.moved_back'").fetchone()[0] == 1


def test_a_task_a_rule_moved_is_not_judged_again_in_the_same_pass_on_its_old_clock(c, time_machine):
    c.execute("UPDATE stage_rules SET retired_at=? WHERE id=?", (H.now(), QUIET))
    _rule(
        c,
        id="quiet-build",
        name="Quiet in Build",
        pipeline_id="eng",
        stages=["eng-build"],
        timer={"kind": "quiet", "hours": 12},
        then="move_back",
        then_params={"stage": "eng-on-deck"},
    )
    _rule(
        c,
        id="quiet-deck",
        name="Quiet on deck",
        pipeline_id="eng",
        stages=["eng-on-deck"],
        timer={"kind": "quiet", "hours": 1},
        then="tell_manager",
    )
    task_id = _task(c, "eng", "Build", "bot:builder", "Stalled build")
    time_machine.shift(timedelta(hours=12))
    done = T.sweep(c)
    assert done["moved"] == 1 and H.task(c, task_id)["stage_id"] == "eng-on-deck"
    # 0 h on deck, not the 12 h it spent in Build: the on-deck rule has not judged it.
    assert c.execute("SELECT count(*) FROM stage_rule_marks WHERE rule_id='quiet-deck'").fetchone()[0] == 0


def test_an_edited_rule_judges_again_a_task_it_passed_over(c, time_machine):
    rule_id = _late(c, minutes=6 * 60)
    SR.edit(c, ANA, rule_id, {"cond": {"owner_kind": "person"}})  # it passes the bot's task over
    task_id = _task(c, "eng", "Build", "bot:builder", "Quiet build")
    X.settled(c)
    time_machine.shift(timedelta(hours=7))
    T.sweep(c)
    assert _owner_told(c, task_id, "Late") == []
    SR.edit(c, ANA, rule_id, {"cond": {"owner_kind": "bot", "turn": "bot"}})
    time_machine.shift(timedelta(minutes=5))
    T.sweep(c)
    assert len(_owner_told(c, task_id, "Late")) == 1


def test_a_snooze_is_not_quiet_time_the_timer_starts_when_it_ends(c, time_machine):
    task_id = _task(c, "eng", "Build", "bot:builder", "Snoozed one")
    X.settled(c)
    time_machine.shift(timedelta(hours=1))
    until = H.shift(H.now(), hours=24)
    E.snooze(c, task_id, "bot:builder", "waiting for the v0.6.0 release", until, H.task(c, task_id)["version"])
    time_machine.shift(timedelta(hours=24, minutes=1))
    NS.check(c)  # the snooze's date came: it ends and the owner is woken
    NS.check(c)
    assert _told(c) == []  # the bot was just woken to pick it up: not quiet
    time_machine.shift(timedelta(hours=6))
    NS.check(c)
    assert len(_told(c)) == 1


def test_a_block_that_ends_starts_the_quiet_hours_again(c, time_machine):
    """A task blocked by a blocker that is not quiet yet is left alone; when the block ends its owner is woken, and the
    quiet hours start again from there."""
    from backend import task_relations as TR

    _rule(c, timer={"kind": "quiet", "hours": 6}, then="tell_manager")

    blocker = _task(c, "eng", "Build", "bot:fixer", "The fix")
    task_id = _task(c, "eng", "Build", "bot:builder", "Blocked one")
    TR.relate(c, ANA, task_id, blocker, "depends_on")
    X.settled(c)
    time_machine.shift(timedelta(hours=5))
    NS.check(c)
    assert not any(_title(c, task_id) in body for _, body in _told(c))  # its blocker is not quiet for 6 h yet
    E.move(c, blocker, E.DONE, ANA, "Fixed")
    NS.check(c)
    assert not any(_title(c, task_id) in body for _, body in _told(c))  # just woken to pick it up: not quiet
    time_machine.shift(timedelta(hours=6, minutes=1))
    NS.check(c)
    assert any(_title(c, task_id) in body for _, body in _told(c))


def test_a_manager_who_cannot_be_woken_is_not_said_to_be_told(c, time_machine):
    task_id = _task(c, "eng", "Build", "bot:builder", "Nobody hears")
    c.execute("UPDATE bots SET state='archived' WHERE slug='lead'")
    time_machine.shift(timedelta(hours=6))
    T.sweep(c)
    assert _told(c) == []
    notes = [
        r[0] for r in c.execute("SELECT note FROM history_events WHERE subject_id=? AND kind='stage_rule'", (task_id,))
    ]
    assert not any("was told" in n for n in notes)
    assert c.execute("SELECT count(*) FROM events WHERE action='stage_rule.told'").fetchone()[0] == 0


def test_a_quiet_task_the_manager_owns_is_not_reported_to_that_manager(c, time_machine):
    _task(c, "eng", "Build", "bot:lead", "The manager's own")
    time_machine.shift(timedelta(hours=6))
    T.sweep(c)
    assert _told(c) == []


def test_waiting_on_a_person_tells_the_owner_once(c, time_machine):
    c.execute("UPDATE stage_rules SET retired_at=? WHERE id=?", (H.now(), QUIET))  # this rule alone
    _rule(
        c,
        name="Chase the OK",
        pipeline_id="eng",
        stages=["eng-review", "eng-build"],
        timer={"kind": "waiting_person", "hours": 2},
        then="tell_owner",
    )
    waiting = _task(c, "eng", "Review", "bot:builder", "Waits on Ana")
    working = _task(c, "eng", "Build", "bot:builder", "Bot's own work")  # in the rule's stages, waits on no person
    X.settled(c)
    time_machine.shift(timedelta(hours=1, minutes=59))
    assert T.sweep(c)["told"] == 0
    time_machine.shift(timedelta(minutes=1))
    assert T.sweep(c)["told"] == 1
    told = _owner_told(c, waiting, "Chase the OK")
    assert [who for who, _ in told] == ["bot:builder"] and "Rule Chase the OK" in told[0][1]
    assert _owner_told(c, working, "Chase the OK") == []
    time_machine.shift(timedelta(hours=1))
    assert T.sweep(c)["told"] == 0  # the same wait is told once
    assert len(_owner_told(c, waiting, "Chase the OK")) == 1


def test_a_task_that_ends_before_the_wake_is_dropped_not_told(c, time_machine):
    first = _task(c, "eng", "Build", "bot:builder", "Told")
    time_machine.shift(timedelta(minutes=30))
    gone = _task(c, "eng", "Build", "bot:builder", "Closed while waiting")
    named = _task(c, "eng", "Build", "bot:builder", "Still open")
    time_machine.shift(timedelta(hours=5, minutes=30))
    T.sweep(c)
    time_machine.shift(timedelta(minutes=30))
    T.sweep(c)  # gone and named wait for the next wake
    H.task_close(c, ANA, gone, "Not needed")
    time_machine.shift(timedelta(minutes=31))
    T.sweep(c)
    told = _told(c)
    assert len(told) == 2 and told[1][1].startswith("Stage rules: 1 task.") and _title(c, named) in told[1][1]
    assert any("was told" in note for note in _history(c, first))
    assert any("was told" in note for note in _history(c, named))
    assert not any("was told" in note for note in _history(c, gone))


# ----------------------------------------------------------------------------- Late, a company's in-stage timer
def _late(c, stage="Build", minutes=24 * 60, pipeline="eng"):
    """An in-stage timer a company adds on the stage, named Late: `minutes` on the bot's turn tells the owner bot."""
    stage_id = f"{pipeline}-{stage.lower()}"
    return X.stage_timer(c, stage_id, stage, pipeline, minutes, name="Late")


def _wake_refs(c, task_id, rule_name):
    rows = c.execute(
        "SELECT refs FROM messages WHERE json_extract(refs, '$.task') = ? AND body LIKE ? ORDER BY rowid",
        (task_id, f"%Rule {rule_name}%"),
    ).fetchall()
    return [json.loads(r[0]) for r in rows]


def _answer(c, task_id):
    """A person's answer on the task's open visit (an OK or a question answered)."""
    visit = E.task(c, task_id)["visit"]
    requirement = c.execute("SELECT id FROM requirements WHERE stage_id=? LIMIT 1", (visit["stage_id"],)).fetchone()[0]
    c.execute(
        "INSERT INTO answers (id, visit_id, requirement_id, by_id, answer, created_at) VALUES (?,?,?,?,?,?)",
        (H.new_id(), visit["id"], requirement, ANA, "ok", H.now()),
    )


def _block(c, task_id, blocker_id):
    from backend import task_relations as TR

    assert TR.relate(c, ANA, task_id, blocker_id, "depends_on")


def test_no_stage_has_a_late_rule_of_its_own_and_a_companys_timer_reads_the_same_everywhere(c):
    SR.ensure_defaults(c)
    assert not c.execute("SELECT 1 FROM stage_rules WHERE id LIKE 'sr_late_%' OR builtin='late'").fetchone()
    rule_id = _late(c)
    rule = SR.get(c, rule_id)
    assert (rule["name"], rule["pipeline_id"], rule["stages"], rule["status"]) == (
        "Late",
        "eng",
        ["eng-build"],
        "active",
    )
    assert rule["timer"] == {"kind": "in_stage", "hours": 24} and rule["then"] == "tell_owner"
    shown = {r["name"]: r["reason"] for r in SR.applying(c, "eng", "eng-build")}
    assert shown["Late"] == "24 h in Build on the bot's turn"  # the run header's "Rules on this stage" line
    assert "Late" not in {r["name"] for r in SR.applying(c, "eng", "eng-review")}


def test_an_edited_late_rule_wakes_the_owner_once_naming_the_rule(c, time_machine):
    rule_id = _late(c)
    SR.edit(c, ANA, rule_id, {"timer": {"kind": "in_stage", "hours": 2}, "reason": "2 h in Build on the bot's turn"})
    task_id = _task(c, "eng", "Build", "bot:builder", "Quick build")
    X.settled(c)
    time_machine.shift(timedelta(hours=1, minutes=59))
    T.sweep(c)
    assert _owner_told(c, task_id, "Late") == []
    time_machine.shift(timedelta(minutes=1))
    T.sweep(c)
    ((who, body),) = _owner_told(c, task_id, "Late")
    assert who == "bot:builder" and "Rule Late: 2 h in Build." in body
    (refs,) = _wake_refs(c, task_id, "Late")
    assert (refs["stage_rule"], refs["stage_rule_name"], refs["stage_rules"]) == (
        rule_id,
        "Late",
        [rule_id],
    )  # wakes count per rule
    assert _history(c, task_id) == ["Rule Late: 2 h in Build."]
    time_machine.shift(timedelta(hours=5))
    T.sweep(c)
    assert len(_owner_told(c, task_id, "Late")) == 1  # once per visit


def test_a_persons_answer_restarts_an_in_stage_monitors_clock(c, time_machine):
    monitor = SR.add(
        c,
        ANA,
        {
            "name": "Slow build",
            "pipeline_id": "eng",
            "event": "timer",
            "timer": {"kind": "in_stage", "hours": 2},
            "then": SR.MONITOR,
            "questions": [{"id": "stuck", "type": "yes_no", "ask": "Is the build stuck?"}],
            "then_map": {"rules": [{"if": {"stuck": "yes"}, "do": "wake_owner"}], "else": "leave_alone"},
        },
    )
    building = _task(c, "eng", "Build", "bot:builder", "Build with a question")
    X.settled(c)

    def caught():
        found = [r for r in T.monitor_rules(c) if r["id"] == monitor["id"]]
        return [task["id"] for _rule, task in T._candidates(c, found, H.now())]

    time_machine.shift(timedelta(hours=1, minutes=30))
    _answer(c, building)
    time_machine.shift(timedelta(hours=1))
    assert caught() == []  # 2.5 h in Build, but 1 h since the answer
    time_machine.shift(timedelta(hours=1))
    assert caught() == [building]


def test_a_persons_answer_restarts_the_late_clock_and_a_persons_turn_is_never_late(c, time_machine):
    _late(c, minutes=120)
    _late(c, stage="Review", minutes=120)
    building = _task(c, "eng", "Build", "bot:builder", "Build with a question")
    waiting = _task(c, "eng", "Review", "bot:builder", "Waits on Ana's OK")
    X.settled(c)
    time_machine.shift(timedelta(hours=1, minutes=30))
    _answer(c, building)  # the bot's whole time again from here
    time_machine.shift(timedelta(hours=1))
    T.sweep(c)
    assert _owner_told(c, building, "Late") == []  # 2.5 h in Build, but 1 h since the answer
    time_machine.shift(timedelta(hours=1))
    T.sweep(c)
    assert len(_owner_told(c, building, "Late")) == 1
    assert _owner_told(c, waiting, "Late") == []  # 3.5 h in Review, all of it Ana's turn


def test_a_dead_blocker_is_caught_once_a_live_one_is_left_alone(c, time_machine):
    _late(c, minutes=24 * 60)
    blocked = _task(c, "eng", "Build", "bot:builder", "Waits on the API")
    blocker = _task(c, "ops", "Build", "bot:fixer", "The API")
    live_blocked = _task(c, "eng", "Build", "bot:builder", "Waits on the schema")
    live_blocker = _task(c, "ops", "Build", "bot:fixer", "The schema")
    _block(c, blocked, blocker)
    _block(c, live_blocked, live_blocker)
    X.settled(c)
    time_machine.shift(timedelta(hours=35))
    E.changed(c, live_blocker, ANA)  # it moves within the rules' hours
    time_machine.shift(timedelta(hours=1))
    T.sweep(c)
    ((who, body),) = _owner_told(c, blocked, "Late")
    # Its waits name only the blocker, so nobody has a turn on it: the rule's wake starts its owner's run all the same.
    (wake,) = c.execute(
        "SELECT id FROM messages WHERE json_extract(refs, '$.task') = ? AND body LIKE '%Rule Late%'", (blocked,)
    ).fetchone()
    assert task_wakes.may_start(c, wake)
    named = task_depends.ref(E.task(c, blocker))
    assert who == "bot:builder" and f"Rule Late: 24 h in Build. Blocked by {named}, no change on it for 36 h." in body
    assert "Chase it, take the link off, reassign or re-plan." in body
    assert _owner_told(c, live_blocked, "Late") == []  # its blocker changed an hour ago
    # Quiet bot tasks sees blocked tasks too: the manager hears of the dead blocker, not of the live one.
    body = dict(_told(c))["bot:lead"]
    assert _title(c, blocked) in body and _title(c, live_blocked) not in body


def test_a_blocked_task_is_caught_once_per_visit_however_often_its_blocker_goes_quiet(c, time_machine):
    _late(c, minutes=6 * 60)
    blocked = _task(c, "eng", "Build", "bot:builder", "Waits on the API")
    blocker = _task(c, "ops", "Build", "bot:fixer", "The API")
    _block(c, blocked, blocker)
    X.settled(c)
    time_machine.shift(timedelta(hours=7))
    T.sweep(c)
    assert len(_owner_told(c, blocked, "Late")) == 1
    E.changed(c, blocker, ANA)
    time_machine.shift(timedelta(hours=7))
    T.sweep(c)
    assert len(_owner_told(c, blocked, "Late")) == 1  # its blocker went quiet again: not on this visit


@pytest.mark.parametrize("blocked", [False, True])
def test_a_persons_task_handed_to_a_bot_in_the_same_visit_is_still_late(c, time_machine, blocked):
    _late(c, minutes=6 * 60)
    task_id = _task(c, "eng", "Build", ANA, "Ana starts it")
    if blocked:
        _block(c, task_id, _task(c, "ops", "Build", "bot:fixer", "The API"))
    X.settled(c)
    time_machine.shift(timedelta(hours=7))
    T.sweep(c)  # due, but a person's: not the rule's to tell
    E.reassign(c, task_id, "bot:builder", ANA, "hand it to the bot")
    time_machine.shift(timedelta(hours=7))
    T.sweep(c)
    ((who, _),) = _owner_told(c, task_id, "Late")
    assert who == "bot:builder"


def test_a_blocked_task_waiting_on_a_persons_ok_is_not_late(c, time_machine):
    _late(c, stage="Review", minutes=6 * 60)
    waiting = _task(c, "eng", "Review", "bot:builder", "Waits on Ana's OK and on the API")
    _block(c, waiting, _task(c, "ops", "Build", "bot:fixer", "The API"))
    X.settled(c)
    time_machine.shift(timedelta(hours=7))
    T.sweep(c)
    assert _owner_told(c, waiting, "Late") == []  # the person's turn, blocked or not


def _ask_and_answer(c, task_id):
    """An OK asked of Ana now, and her answer to it, given when the returned call is made."""
    from backend import answers

    asked = X.ok_ask(c, task_id, "bot:builder", ANA, "OK the plan?")
    return lambda: answers.answer(c, task_id, asked["requirement_id"], ANA, "ok")


def test_a_blocked_task_is_late_once_the_persons_ok_it_waited_on_is_answered(c, time_machine):
    _late(c, minutes=6 * 60)
    blocked = _task(c, "eng", "Build", "bot:builder", "Waits on Ana and on the API")
    _block(c, blocked, _task(c, "ops", "Build", "bot:fixer", "The API"))
    answer = _ask_and_answer(c, blocked)
    X.settled(c)
    time_machine.shift(timedelta(hours=7))
    T.sweep(c)
    assert _owner_told(c, blocked, "Late") == []  # Ana's turn
    answer()
    time_machine.shift(timedelta(hours=7))
    T.sweep(c)
    assert len(_owner_told(c, blocked, "Late")) == 1  # the bot's again, and its blocker still quiet


def test_late_is_told_once_per_visit_though_a_person_answers_after_it(c, time_machine):
    _late(c, minutes=2 * 60)
    task_id = _task(c, "eng", "Build", "bot:builder", "Build it")
    X.settled(c)
    time_machine.shift(timedelta(hours=3))
    T.sweep(c)
    assert len(_owner_told(c, task_id, "Late")) == 1
    _ask_and_answer(c, task_id)()  # restarts its clock, not its one catch
    time_machine.shift(timedelta(hours=3))
    T.sweep(c)
    assert len(_owner_told(c, task_id, "Late")) == 1


def test_a_rule_wake_waits_while_a_person_holds_the_turn(c, time_machine):
    _late(c, minutes=6 * 60)
    blocked = _task(c, "eng", "Build", "bot:builder", "Waits on the API")
    _block(c, blocked, _task(c, "ops", "Build", "bot:fixer", "The API"))
    X.settled(c)
    time_machine.shift(timedelta(hours=7))
    T.sweep(c)
    (wake,) = c.execute(
        "SELECT id FROM messages WHERE json_extract(refs, '$.task') = ? AND body LIKE '%Rule Late%'", (blocked,)
    ).fetchone()
    X.ok_ask(c, blocked, "bot:builder", ANA, "OK the plan?")  # asked after the wake was written
    assert not task_wakes.may_start(c, wake)


def test_a_private_blocker_the_owner_may_not_open_is_not_named(c, time_machine):
    _late(c, minutes=6 * 60)
    blocked = _task(c, "eng", "Build", "bot:builder", "Waits on the salaries")
    blocker = _task(c, "ops", "Build", "bot:fixer", "Salary numbers")
    _block(c, blocked, blocker)
    c.execute("UPDATE tasks SET private=1, readers=? WHERE id=?", (json.dumps([ANA]), blocker))
    X.settled(c)
    time_machine.shift(timedelta(hours=7))
    T.sweep(c)
    ((_, body),) = _owner_told(c, blocked, "Late")
    assert "Blocked by a private task" in body
    assert task_depends.ref(E.task(c, blocker)) not in body and "Salary" not in " ".join(_history(c, blocked))


def test_a_private_blocker_is_not_named_on_a_task_every_member_reads(c, time_machine):
    _late(c, minutes=6 * 60)
    blocked = _task(c, "eng", "Build", "bot:builder", "Waits on the salaries")
    blocker = _task(c, "ops", "Build", "bot:fixer", "Salary numbers")
    _block(c, blocked, blocker)
    # The owner bot may open the blocker; the members who read the company task may not.
    c.execute("UPDATE tasks SET private=1, readers=? WHERE id=?", (json.dumps(["bot:builder"]), blocker))
    c.execute("UPDATE tasks SET private=0 WHERE id=?", (blocked,))
    X.settled(c)
    time_machine.shift(timedelta(hours=7))
    T.sweep(c)
    ((_, body),) = _owner_told(c, blocked, "Late")
    assert "Blocked by a private task" in body
    assert task_depends.ref(E.task(c, blocker)) not in " ".join([body, *_history(c, blocked)])


def test_a_move_back_note_never_names_a_private_blocker_whoever_holds_the_task_next(c, time_machine):
    """Every party of the blocked task opens the blocker, but the note is kept in its history for whoever holds it
    after the move: a private blocker is "a private task" there (task_calls.may_name)."""
    c.execute("UPDATE stage_rules SET retired_at=? WHERE id=?", (H.now(), QUIET))
    _rule(
        c,
        name="Quiet in Build",
        pipeline_id="eng",
        stages=["eng-build"],
        timer={"kind": "quiet", "hours": 12},
        then="move_back",
        then_params={"stage": "eng-on-deck"},
    )
    blocked = _task(c, "eng", "Build", "bot:builder", "Waits on the salaries")
    blocker = _task(c, "ops", "Build", "bot:fixer", "Salary numbers")
    _block(c, blocked, blocker)
    readers = json.dumps([ANA, "bot:builder", "bot:lead"])
    c.execute("UPDATE tasks SET private=1, readers=? WHERE id IN (?,?)", (readers, blocked, blocker))
    X.settled(c)
    time_machine.shift(timedelta(hours=13))
    assert T.sweep(c)["moved"] == 1
    assert H.task(c, blocked)["stage_id"] == "eng-on-deck"
    said = " ".join([*_history(c, blocked), *(body for _, body in _told(c))])
    assert "Blocked by a private task" in said
    assert task_depends.ref(E.task(c, blocker)) not in said and blocker not in said


def test_a_timer_never_messages_a_person(c, time_machine):
    _rule(c, id="tell-anyone", name="Tell anyone", timer={"kind": "quiet", "hours": 1}, then="tell_owner")
    _rule(c, id="tell-boss", name="Tell the boss", timer={"kind": "quiet", "hours": 1}, then="tell_manager")
    c.execute("UPDATE pipelines SET manager_id=? WHERE id='ops'", (ANA,))  # a person manages Ops
    mine = _task(c, "eng", "Build", ANA, "Ana's own")
    managed = _task(c, "ops", "Build", "bot:fixer", "Managed by a person")
    X.settled(c)
    before = c.execute("SELECT count(*) FROM messages WHERE recipient_id=?", (ANA,)).fetchone()[0]
    time_machine.shift(timedelta(hours=2))
    T.sweep(c)
    time_machine.shift(timedelta(hours=2))
    T.sweep(c)
    assert c.execute("SELECT count(*) FROM messages WHERE recipient_id=?", (ANA,)).fetchone()[0] == before
    assert _owner_told(c, mine, "Tell anyone") == []
    assert [who for who, _ in _owner_told(c, managed, "Tell anyone")] == ["bot:fixer"]  # the owner bot still hears


def test_late_shows_while_nothing_changed_since_a_rule_caught_it(c, time_machine):
    from backend import task_reads

    rule_id = _late(c, minutes=60)
    task_id = _task(c, "eng", "Build", "bot:builder", "Slow build")
    X.settled(c)
    time_machine.shift(timedelta(minutes=30))
    assert T.caught(c, [task_id]) == {}
    other = _task(c, "eng", "Build", "bot:builder", "Fresh build")
    X.settled(c)
    time_machine.shift(timedelta(minutes=31))
    T.sweep(c)
    assert T.caught(c, [task_id, other]) == {task_id: {"since": H.now(), "rule": "Late"}}
    (row,) = task_reads.brief(c, [{"id": task_id, "owner_id": "bot:builder", "status": "open"}])
    assert row["late"] == {"since": H.now(), "rule": "Late"}
    assert H.task_view(c, task_id, ANA)["late"]["rule"] == "Late"
    matched = c.execute(f"SELECT id FROM tasks t WHERE {T.CAUGHT_SQL % 't'}").fetchall()
    assert [r[0] for r in matched] == [task_id]  # the Late filter
    time_machine.shift(timedelta(minutes=5))
    E.changed(c, task_id, "bot:builder")  # the bot moved it on
    assert T.caught(c, [task_id]) == {}
    assert SR.get(c, rule_id)["name"] == "Late"


def test_a_retired_rules_catch_no_longer_shows_late(c, time_machine):
    """The per-stage Late rules retired with their catches standing: a catch of a rule retired since is not Late."""
    rule_id = _late(c, minutes=60)
    task_id = _task(c, "eng", "Build", "bot:builder", "Slow build")
    X.settled(c)
    time_machine.shift(timedelta(minutes=61))
    T.sweep(c)
    assert T.caught(c, [task_id])[task_id]["rule"] == "Late"
    c.execute("UPDATE stage_rules SET retired_at=? WHERE id=?", (H.now(), rule_id))
    assert T.caught(c, [task_id]) == {}
    assert not c.execute(f"SELECT 1 FROM tasks t WHERE {T.CAUGHT_SQL % 't'}").fetchone()


@pytest.mark.parametrize("since", ["retired", "moved", "snoozed", "changed"])
def test_a_tell_that_no_longer_holds_by_the_wake_is_dropped_not_told(c, time_machine, since):
    """FV-14 bug 5. A match waits for the manager's next wake (one an hour). By then the rule may be retired, or the task
    moved on, snoozed or changed since the match (its never-stuck clock started again): the manager is not told of it.
    The wake used to name every pending match whose task was still open."""
    first = _task(c, "eng", "Build", "bot:builder", "Told")
    time_machine.shift(timedelta(minutes=30))
    stale = _task(c, "eng", "Build", "bot:builder", "Stale by the wake")
    time_machine.shift(timedelta(hours=5, minutes=30))
    T.sweep(c)
    time_machine.shift(timedelta(minutes=30))
    T.sweep(c)  # stale matched and waits for the next wake
    [rule_id] = {
        r[0] for r in c.execute("SELECT rule_id FROM stage_rule_marks WHERE task_id=? AND outcome='pending'", (stale,))
    }
    time_machine.shift(timedelta(minutes=5))
    if since == "retired":
        c.execute("UPDATE stage_rules SET retired_at=? WHERE id=?", (H.now(), rule_id))
    elif since == "moved":
        H.task_move(c, ANA, stale, "eng-review", "on to review")
    elif since == "snoozed":
        E.snooze(c, stale, ANA, why="Waiting on the vendor", until=H.shift(H.now(), days=2))
    else:
        E.changed(c, stale, ANA)
    time_machine.shift(timedelta(minutes=26))
    T.flush(c)
    told = _told(c)
    assert len(told) == 1 and _title(c, first) in told[0][1]
    assert not any("was told" in note for note in _history(c, stale))
    left = c.execute("SELECT outcome FROM stage_rule_marks WHERE task_id=? AND rule_id=?", (stale, rule_id)).fetchone()
    # A retired rule or a visit left ends the match; a snooze or a change lets it go, to be judged afresh.
    assert (left[0] if left else None) == ("dropped" if since in ("retired", "moved") else None)


def test_an_in_stage_match_let_go_by_a_change_is_caught_again_while_its_timer_is_still_due(c, time_machine):
    """FV-14 bug 5, review. A person's comment moves the visit's `last_change_at` after an in-stage match: the pending
    tell is not told at the wake, as asked. Nor does it keep the visit's one catch: the in-stage clock was not
    restarted, so the next pass catches the task again and the manager is told."""
    _rule(c, id="in-build", name="Long in Build", timer={"kind": "in_stage", "hours": 6}, then="tell_manager")
    _task(c, "eng", "Build", "bot:builder", "Told first")  # its tell wakes the manager; the next waits an hour
    time_machine.shift(timedelta(minutes=30))
    slow = _task(c, "eng", "Build", "bot:builder", "Still in Build")
    time_machine.shift(timedelta(hours=5, minutes=30))
    T.sweep(c)
    time_machine.shift(timedelta(minutes=30))
    T.sweep(c)  # slow matched and waits for the next wake

    def outcome():
        row = c.execute(
            "SELECT outcome FROM stage_rule_marks WHERE task_id=? AND rule_id='in-build'", (slow,)
        ).fetchone()
        return row[0] if row else None

    assert outcome() == "pending"
    time_machine.shift(timedelta(minutes=5))
    E.person_spoke(c, slow, ANA)
    time_machine.shift(timedelta(minutes=26))
    T.flush(c)
    assert not any(_title(c, slow) in body for _, body in _told(c))
    assert outcome() is None
    T.sweep(c)  # caught again, the in-stage clock still running, and told: the manager's hour has passed
    assert any(_title(c, slow) in body for _, body in _told(c))
    assert outcome() == "told"


def test_an_urgent_match_judged_in_an_earlier_write_of_the_pass_still_wakes_its_manager_now(c, time_machine):
    """A redo's timers run a few tasks to a write transaction and the managers' wakes once, in the last
    (never_stuck.Redo.chunks): an Urgent support waits match judged in an earlier one wakes its manager in that pass,
    though the manager had its routine wake this hour."""
    _rule(
        c,
        id=SR.URGENT_SUPPORT,
        name="Urgent support waits",
        pipeline_id="eng",
        timer={"kind": "quiet", "hours": 1},
        then="tell_manager",
    )
    routine, urgent = (_task(c, "eng", "Build", "bot:builder", title) for title in ("Routine", "Urgent"))
    visit = c.execute("SELECT id FROM visits WHERE task_id=? AND left_at IS NULL", (urgent,)).fetchone()[0]
    time_machine.shift(timedelta(minutes=10))
    c.execute(
        "INSERT INTO stage_rule_marks(rule_id,task_id,mark,outcome,manager_id,matched_at,told_at) "
        "VALUES(?,?,?,'told','bot:lead',?,?)",
        (QUIET, routine, "earlier@1", H.now(), H.now()),
    )
    c.execute(
        "INSERT INTO stage_rule_marks(rule_id,task_id,mark,outcome,manager_id,matched_at) "
        "VALUES(?,?,?,'pending','bot:lead',?)",
        (SR.URGENT_SUPPORT, urgent, f"{visit}@{H.now()}", H.now()),
    )
    T.sweep(c, only=set())  # the last write of the redo: no timer of its own, the wakes
    told = _told(c)
    assert len(told) == 1 and told[0][0] == "bot:lead" and _title(c, urgent) in told[0][1], told


def test_a_managers_urgent_wakes_stop_at_their_limit_and_the_match_waits(c, time_machine):
    from backend import limits

    _rule(
        c,
        id=SR.URGENT_SUPPORT,
        name="Urgent support waits",
        pipeline_id="eng",
        timer={"kind": "quiet", "hours": 1},
        then="tell_manager",
    )
    urgent = _task(c, "eng", "Build", "bot:builder", "Urgent")
    visit = c.execute("SELECT id FROM visits WHERE task_id=? AND left_at IS NULL", (urgent,)).fetchone()[0]
    c.execute(
        "INSERT INTO stage_rule_marks(rule_id,task_id,mark,outcome,manager_id,matched_at) "
        "VALUES(?,?,?,'pending','bot:lead',?)",
        (SR.URGENT_SUPPORT, urgent, f"{visit}@{H.now()}", H.now()),
    )
    limits.take(c, "an-earlier-urgent-wake", {"bot:lead": T.URGENT_TELL})
    # Its routine hour is spent too: only the urgent limit could wake it now.
    c.execute(
        "INSERT INTO stage_rule_marks(rule_id,task_id,mark,outcome,manager_id,matched_at,told_at) "
        "VALUES('sr_routine',?,'earlier','told','bot:lead',?,?)",
        (urgent, H.now(), H.now()),
    )
    T.sweep(c, only=set())
    assert _told(c) == []
    assert c.execute("SELECT outcome FROM stage_rule_marks WHERE mark<>'earlier'").fetchone()[0] == "pending"
    time_machine.shift(timedelta(minutes=1, seconds=1))
    T.sweep(c, only=set())
    assert len(_told(c)) == 1


def test_a_manager_whose_urgent_limit_is_spent_still_gets_its_routine_hourly_wake(c):
    from backend import limits

    _rule(
        c,
        id=SR.URGENT_SUPPORT,
        name="Urgent support waits",
        pipeline_id="eng",
        timer={"kind": "quiet", "hours": 1},
        then="tell_manager",
    )
    urgent = _task(c, "eng", "Build", "bot:builder", "Urgent")
    visit = c.execute("SELECT id FROM visits WHERE task_id=? AND left_at IS NULL", (urgent,)).fetchone()[0]
    c.execute(
        "INSERT INTO stage_rule_marks(rule_id,task_id,mark,outcome,manager_id,matched_at) "
        "VALUES(?,?,?,'pending','bot:lead',?)",
        (SR.URGENT_SUPPORT, urgent, f"{visit}@{H.now()}", H.now()),
    )
    limits.take(c, "an-earlier-urgent-wake", {"bot:lead": T.URGENT_TELL})
    T.sweep(c, only=set())
    assert [who for who, _ in _told(c)] == ["bot:lead"]
