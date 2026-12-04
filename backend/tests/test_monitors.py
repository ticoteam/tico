"""Monitors (backend/monitor_core.py): typed Decide questions on three stores, their actions (backend/monitor_actions.py),
the sweep (stage_rule_timers.monitor_sweep), the wake adapter (rules.settle_monitored), the gate (org_rule_check), the
API (backend/monitors_api.py), and what the task engine keeps without its ladder: the Quiet floor's limit, the bot
snooze cap and one wake when a snooze ends.

Synthetic rows only: the fictional company's person, three bots, a General pipeline, a fake Decide and a clock the
test moves.
"""

import json
from datetime import datetime, timedelta, timezone

import pytest

from backend import decide_groups as DG
from backend import limits
from backend import monitor_actions as MA
from backend import monitor_core as MC
from backend import question_marks as QM
from backend import stage_rule_timers as T
from backend import stage_rules as SR
from backend import task_engine as E
from backend.store import H
from backend.tests.helpers import engine as X
from clients import judge as J

ANA = X.ANA
BUILDER, MANAGER = "bot:builder", "bot:manager"
START = datetime(2030, 1, 7, 9, 0, tzinfo=timezone.utc)
STALLED = {"waiting_external": "no", "progress": "stalled"}


class Decide:
    """A fake Decide: each target's answers are `answer(blob)`, a map of question id to a word ("yes"/"no", an option,
    a level). Notes each call's label and how many targets it held."""

    def __init__(self, answer=None, fail=None, during=None):
        self.answer, self.fail, self.during = answer or (lambda blob: STALLED), fail, during
        self.calls = []

    def __call__(self, state, questions, label=None):
        parts = DG.split(state, questions)
        self.calls.append((label, len(parts) if parts else 1))
        if self.during:
            self.during()
        if self.fail:
            raise self.fail
        if parts is None:
            return {"answers": self._answers(state, questions, {q: q for q in questions}), "model": "fake"}
        answers = {}
        for _, one, mine in parts:
            answers.update(self._answers(one, questions, mine))
        return {"answers": answers, "model": "fake"}

    def _answers(self, blob, questions, mine):
        words = self.answer(blob)
        out = {}
        for own, key in mine.items():
            q, word = questions[key], words.get(own)
            if q["type"] == "noul":
                out[key] = {"noul": {"yes": 0.95, "no": 0.05}.get(word, 0.5)}
            elif q["type"] == "choice":
                out[key] = {"choice": word or "unsure", "confidence": 0.9}
            else:
                out[key] = {"score": word or 0, "confidence": 0.9}
        return out


@pytest.fixture
def store(company, time_machine):
    time_machine.move_to(START, tick=False)
    with company.transaction() as c:
        for slug in ("builder", "reviewer", "manager"):
            X.bot(c, slug)
        X.pipeline(c, manager=MANAGER)
        SR.ensure_defaults(c)
    return company


def _stalled_task(store, title="Write the launch note"):
    with store.transaction() as c:
        task_id = X.new_task(c, ANA, title, assignee=BUILDER)["id"]
        X.ran(c, task_id, BUILDER)
    return task_id


def _check(store, task_id, rule_id=SR.STUCK_CHECK):
    with store.read() as c:
        found = c.execute("SELECT * FROM monitor_checks WHERE rule_id=? AND target_id=?", (rule_id, task_id)).fetchone()
        return dict(found) if found else None


def _said_to(store, actor, task_id):
    with store.read() as c:
        rows = c.execute(
            "SELECT body FROM messages WHERE recipient_id=? AND json_extract(refs, '$.monitor') IS NOT NULL "
            "AND (wake_key LIKE ? OR body LIKE ?) ORDER BY created_at, rowid",
            (actor, task_id + ":%", "%looks stalled%"),
        ).fetchall()
        return [str(r[0]).split("\n")[0] for r in rows]


# ----------------------------------------------------------------------------- the Monitor's shape
@pytest.mark.parametrize(
    "questions",
    [
        [{"id": "Bad id", "type": "yes_no", "ask": "Stalled?"}],
        [{"id": "a", "type": "essay", "ask": "Why?"}],
        [{"id": "a", "type": "pick", "ask": "Which?", "options": {"one": ""}}],
        [{"id": "a", "type": "pick", "ask": "Which?", "options": {"unsure": "", "sure": ""}}],
        [{"id": "a", "type": "yes_no", "ask": "x"}, {"id": "a", "type": "yes_no", "ask": "y"}],
        [{"id": f"q{n}", "type": "yes_no", "ask": "x"} for n in range(MC.MOST_QUESTIONS + 1)],
    ],
)
def test_a_question_that_cannot_be_asked_is_refused(questions):
    with pytest.raises(ValueError):
        MC.check_questions(questions)


def test_then_names_only_the_monitors_own_questions_answers_and_actions():
    questions = MC.check_questions([{"id": "stuck", "type": "yes_no", "ask": "Stalled?"}])
    for bad in (
        {"rules": [{"if": {"other": "yes"}, "do": "wake_owner"}]},
        {"rules": [{"if": {"stuck": "maybe"}, "do": "wake_owner"}]},
        {"rules": [{"if": {"stuck": "yes"}, "do": "close_task"}]},
        {"rules": [], "else": "move_back"},
        {"rules": [], "at": 0.2},
        # Its timing is refused as it is saved, not when an answer settles it.
        {"rules": [{"if": {"stuck": "yes"}, "do": "leave_alone", "recheck_minutes": 2}]},
        {"rules": [{"if": {"stuck": "yes"}, "do": "leave_alone", "days": 31}]},
    ):
        with pytest.raises(ValueError):
            MC.check_then_map(bad, questions, MA.SWEEP)


def test_an_escalating_do_takes_one_step_a_look_on_one_snapshot_and_unsure_falls_to_else():
    monitor = {
        "questions": [{"id": "stuck", "type": "yes_no", "ask": "Stalled?"}],
        "then_map": {"rules": [{"if": {"stuck": "yes"}, "do": ["wake_owner", "tell_manager"]}], "else": "leave_alone"},
    }
    yes, unsure = {"stuck": {"noul": 0.9}}, {"stuck": {"noul": 0.5}}
    assert MC.decide(monitor, yes)["action"] == "wake_owner"
    assert MC.decide(monitor, yes, "wake_owner")["action"] == "tell_manager"
    assert MC.decide(monitor, yes, "tell_manager")["action"] == "tell_manager"  # it stays on its last
    assert MC.decide(monitor, unsure) == {
        "rule": None,
        "action": "leave_alone",
        "params": {},
        "words": {"stuck": "unsure"},
    }


# ----------------------------------------------------------------------------- asking
def test_private_targets_go_alone_the_rest_share_a_call_and_each_call_is_audited_with_its_monitor(store):
    monitor = {"id": "sr_m", "questions": [{"id": "stuck", "type": "yes_no", "ask": "Stalled?"}]}
    items = [
        MC.Item(id="a", target={"kind": "task"}),
        MC.Item(id="b", target={"kind": "task"}, private=True, reader_key="task:b"),
        MC.Item(id="c", target={"kind": "task"}),
    ]
    fake = Decide(lambda blob: {"stuck": "yes"})
    asked = MC.ask(store, fake, monitor, items)
    assert sorted(n for _, n in fake.calls) == [1, 2] and all(label == "monitor@1" for label, _ in fake.calls)
    assert [a["stuck"]["noul"] for a in asked.answers] == [0.95, 0.95, 0.95]
    with store.read() as c:
        audited = [json.loads(r[0]) for r in c.execute("SELECT detail FROM events WHERE action='judge.call'")]
    assert len(audited) == 2 and {a["monitor_id"] for a in audited} == {"sr_m"}
    # Decide not configured: nothing is asked and every target says so.
    assert [J.error_code(a) for a in MC.ask(store, None, monitor, items).answers] == ["unconfigured"] * 3


def test_a_monitors_calls_stop_at_its_limit_and_send_nothing(store):
    monitor = {"id": "sr_m", "questions": [{"id": "stuck", "type": "yes_no", "ask": "Stalled?"}]}
    with store.transaction() as c:
        for n in range(limits.CEILINGS["monitor.call"]["min"]):
            assert isinstance(limits.take(c, f"x{n}", {"monitor:sr_m": "monitor.call"}), limits.Admit)
    fake = Decide()
    asked = MC.ask(store, fake, monitor, [MC.Item(id="a", target={"kind": "task"})])
    assert fake.calls == [] and isinstance(asked.answers[0], MC.Limited)


# ----------------------------------------------------------------------------- the sweep
def test_the_stuck_check_wakes_the_owner_then_tells_the_manager_then_asks_a_person(store, time_machine):
    task_id = _stalled_task(store)
    fake = Decide()
    time_machine.shift(timedelta(hours=1, minutes=59))
    assert T.monitor_sweep(store, engine=fake)["checked"] == 0  # quiet under 2 h
    time_machine.shift(timedelta(minutes=2))
    assert T.monitor_sweep(store, engine=fake)["acted"] == 1
    assert _check(store, task_id)["last_action"] == "wake_owner"
    assert _said_to(store, BUILDER, task_id) == [
        "Monitor Stuck check: this task looks stalled. Move it on, or say what it waits on."
    ]
    assert T.monitor_sweep(store, engine=fake)["checked"] == 0  # its wake is on the way: nothing looks
    with store.transaction() as c:
        X.ran(c, task_id, BUILDER)  # the run changed nothing
    time_machine.shift(timedelta(minutes=30))
    assert T.monitor_sweep(store, engine=fake)["acted"] == 1 and _check(store, task_id)["last_action"] == "tell_manager"
    assert len(_said_to(store, MANAGER, task_id)) == 1
    time_machine.shift(timedelta(minutes=30))
    assert T.monitor_sweep(store, engine=fake)["acted"] == 1 and _check(store, task_id)["last_action"] == "ask_person"
    with store.read() as c:
        assert [(m["person_id"], m["bot_id"]) for m in QM.on_task(c, task_id)] == [(ANA, BUILDER)]
    time_machine.shift(timedelta(minutes=30))
    T.monitor_sweep(store, engine=fake)
    with store.read() as c:
        assert len(QM.on_task(c, task_id)) == 1  # a person already asked is not asked again
    # The Monitor's own notes are no activity: the task's evidence mark never moved.
    with store.read() as c:
        assert _check(store, task_id)["seen_mark"] == T.evidence_mark(c, task_id)[0]


def test_a_task_waiting_on_something_outside_is_left_alone_until_its_recheck(store, time_machine):
    task_id = _stalled_task(store)
    fake = Decide(lambda blob: {"waiting_external": "yes", "progress": "progress"})
    time_machine.shift(timedelta(hours=2, minutes=1))
    assert T.monitor_sweep(store, engine=fake)["left_alone"] == 1
    assert _check(store, task_id)["next_due_at"] == H.shift(H.now(), minutes=360)
    time_machine.shift(timedelta(minutes=30))
    assert T.monitor_sweep(store, engine=fake)["checked"] == 0
    time_machine.shift(timedelta(hours=5, minutes=30))
    assert T.monitor_sweep(store, engine=fake)["checked"] == 1


def test_decide_down_does_nothing_and_the_check_backs_off_doubling(store, time_machine):
    task_id = _stalled_task(store)
    fake = Decide(fail=J.JudgeError("unavailable", "down"))
    time_machine.shift(timedelta(hours=2, minutes=1))
    assert T.monitor_sweep(store, engine=fake)["waiting"] == 1
    assert _check(store, task_id)["retry_after"] == H.shift(H.now(), minutes=5)
    time_machine.shift(timedelta(minutes=4))
    assert T.monitor_sweep(store, engine=fake)["checked"] == 0
    time_machine.shift(timedelta(minutes=1))
    assert T.monitor_sweep(store, engine=fake)["waiting"] == 1
    assert _check(store, task_id)["retry_after"] == H.shift(H.now(), minutes=10)
    assert _said_to(store, BUILDER, task_id) == []  # nothing was done meanwhile


def test_a_task_that_changed_while_decide_was_asked_is_not_acted_on(store, time_machine):
    task_id = _stalled_task(store)

    def person_writes():
        with store.transaction() as c:
            H.task_comment(c, ANA, task_id, "The vendor answered: go ahead.", wake=False)

    time_machine.shift(timedelta(hours=2, minutes=1))
    assert T.monitor_sweep(store, engine=Decide(during=person_writes))["stale"] == 1
    assert _said_to(store, BUILDER, task_id) == [] and _check(store, task_id)["lease_token"] is None


def test_one_change_a_snapshot_whichever_monitor_gets_there_first(store, time_machine):
    task_id = _stalled_task(store)
    time_machine.shift(timedelta(hours=2, minutes=1))
    with store.transaction() as c:
        mark = T.evidence_mark(c, task_id)[0]
        c.execute(
            "INSERT INTO monitor_checks (rule_id, target_id, seen_mark, acted_mark, last_action, last_outcome, "
            "last_acted_at) VALUES ('sr_other', ?, ?, ?, 'leave_alone', 'left_alone', ?)",
            (task_id, mark, mark, H.now()),
        )
    # The other Monitor acted on this snapshot and then left it alone on a later look: its action still counts.
    assert T.monitor_sweep(store, engine=Decide())["left_alone"] == 1
    assert _said_to(store, BUILDER, task_id) == []


def test_a_wake_queued_while_decide_was_asked_is_left_to_look_first(store, time_machine):
    from backend import task_wakes as TW

    task_id = _stalled_task(store)

    def owner_is_woken():
        with store.transaction() as c:
            row = E.task(c, task_id)
            # Another Monitor's wake: it moves no evidence mark, so only the fence sees it.
            refs = MA.refs("sr_other", "wake_owner")
            TW.add(c, row, BUILDER, row["visit"], "Look again", wake_key=f"{task_id}:test-wake", refs=refs)

    time_machine.shift(timedelta(hours=2, minutes=1))
    assert T.monitor_sweep(store, engine=Decide(during=owner_is_woken))["stale"] == 1
    assert _said_to(store, BUILDER, task_id) == ["Look again"] and _check(store, task_id)["lease_token"] is None


def test_only_a_monitor_that_may_unsnooze_reads_snoozed_tasks(store, time_machine):
    task_id = _stalled_task(store)
    with store.transaction() as c:
        E.snooze(c, task_id, ANA, until=H.shift(H.now(), days=3))
    time_machine.shift(timedelta(hours=2, minutes=1))
    assert T.monitor_sweep(store, engine=Decide())["checked"] == 0  # the Stuck check never takes one off snooze
    then = {"rules": [{"if": {"progress": "stalled"}, "do": "unsnooze"}], "else": "leave_alone"}
    with store.transaction() as c:
        c.execute("UPDATE stage_rules SET then_map=? WHERE id=?", (json.dumps(then), SR.STUCK_CHECK))
    assert T.monitor_sweep(store, engine=Decide())["acted"] == 1
    with store.read() as c:
        assert not E.task(c, task_id).get("snooze")


# ----------------------------------------------------------------------------- actions
def test_an_action_a_monitor_may_not_take_is_refused_and_nothing_changes(store):
    monitor = {"id": "sr_m", "name": "Watcher"}
    with store.transaction() as c:
        task_id = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)["id"]
        assert MA.run(c, monitor, task_id, "close_task").outcome == "refused"
        assert MA.run(c, monitor, task_id, "snooze", {"days": 31}).outcome == "refused"
        assert MA.run(c, monitor, task_id, "add_tag", {"tag": "no-such-tag"}).outcome == "refused"
        assert not E.task(c, task_id).get("snooze")
        assert MA.run(c, monitor, task_id, "snooze", {"days": 2}).outcome == "queued"
        assert E.task(c, task_id)["snooze"]["until_at"] == H.shift(H.now(), days=2)
        assert MA.run(c, monitor, task_id, "unsnooze").outcome == "queued" and not E.task(c, task_id).get("snooze")
        found = c.execute("SELECT COUNT(*) FROM events WHERE action='monitor.acted'").fetchone()[0]
        assert found == 2  # the snooze and the unsnooze; refusals are not actions


def test_a_monitors_actions_stop_at_its_limit_and_wait(store):
    monitor = {"id": "sr_m", "name": "Watcher"}
    with store.transaction() as c:
        task_id = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)["id"]
        for n in range(limits.CEILINGS["monitor.action"]["min"]):
            limits.take(c, f"x{n}", {"monitor:sr_m": "monitor.action"})
        done = MA.run(c, monitor, task_id, "snooze", {"days": 2})
        assert done.outcome == "deferred" and done.until and not E.task(c, task_id).get("snooze")


def test_a_monitor_action_is_charged_once_a_snapshot_and_only_when_it_changed_something(store):
    monitor = {"id": "sr_m", "name": "Watcher"}

    def charged(c):
        return c.execute("SELECT COUNT(*) FROM limit_hits WHERE scope='monitor:sr_m'").fetchone()[0]

    with store.transaction() as c:
        task_id = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)["id"]
        assert MA.run(c, monitor, task_id, "add_tag", {"tag": "no-such-tag"}, mark="m1").outcome == "refused"
        assert MA.run(c, monitor, task_id, "unsnooze", mark="m1").outcome == "left_alone"
        assert charged(c) == 0
        assert MA.run(c, monitor, task_id, "snooze", {"days": 2}, mark="m1").outcome == "queued"
        assert charged(c) == 1
        # The same action on the same snapshot again: no second charge, and its refusal keeps the first.
        assert MA.run(c, monitor, task_id, "snooze", {"days": 2}, mark="m1").outcome == "left_alone"
        assert charged(c) == 1


def test_a_call_that_ends_before_it_is_sent_gives_its_room_back(store):
    monitor = {"id": "sr_m", "questions": [{"id": "stuck", "type": "yes_no", "ask": "Stalled?"}]}
    item = [MC.Item(id="a", target={"kind": "task"})]
    for code in ("spend_cap", "unconfigured"):
        MC.ask(store, Decide(fail=J.JudgeError(code, "x")), monitor, item)
    MC.ask(store, Decide(fail=J.JudgeError("unconfigured", "x")), monitor, item, preview=True, scope="human:ana")
    with store.read() as c:
        assert c.execute("SELECT COUNT(*) FROM limit_hits").fetchone()[0] == 0
    MC.ask(store, Decide(fail=J.JudgeError("unavailable", "down")), monitor, item)  # sent, so it counts
    with store.read() as c:
        assert c.execute("SELECT COUNT(*) FROM limit_hits WHERE action='monitor.call'").fetchone()[0] == 1


def test_a_monitors_tell_to_the_manager_may_start_its_run(store):
    from backend import task_wakes as TW

    monitor = {"id": "sr_m", "name": "Watcher"}
    task_id = _stalled_task(store)
    with store.transaction() as c:
        assert MA.run(c, monitor, task_id, "tell_manager", mark="m1").outcome == "queued"
        told = c.execute(
            "SELECT id FROM messages WHERE recipient_id=? AND json_extract(refs, '$.monitor_action')='tell_manager'",
            (MANAGER,),
        ).fetchone()[0]
        assert TW.may_start(c, told)
        # The same words from anyone but Tico are not the Monitor's.
        c.execute("UPDATE messages SET sender_id=? WHERE id=?", (BUILDER, told))
        assert not TW.may_start(c, told)


# ----------------------------------------------------------------------------- the engine without its ladder
def test_a_bots_snooze_with_no_end_is_a_week_and_one_past_thirty_days_is_refused(store):
    with store.transaction() as c:
        task_id = X.new_task(c, ANA, "Chase the vendor", assignee=BUILDER)["id"]
        with pytest.raises(H.Refused, match="30 days at most"):
            E.snooze(
                c, task_id, BUILDER, "Away", until=H.shift(H.now(), days=31), seen_version=E.task(c, task_id)["version"]
            )
        E.snooze(c, task_id, BUILDER, "The vendor is away", seen_version=E.task(c, task_id)["version"])
        assert E.task(c, task_id)["snooze"]["until_at"] == H.shift(H.now(), days=E.BOT_SNOOZE_DEFAULT_DAYS)


def test_a_tasks_snoozes_stop_at_its_limit_and_a_persons_own_always_pass(store):
    with store.transaction() as c:
        task_id = X.new_task(c, ANA, "Chase the vendor", assignee=BUILDER)["id"]
        for _ in range(limits.CEILINGS[E.SNOOZE_LIMIT]["day"]):
            E.snooze(c, task_id, BUILDER, "Away", seen_version=E.task(c, task_id)["version"])
            E.unsnooze(c, task_id, ANA)
        with pytest.raises(H.Refused, match="snoozed too often"):
            E.snooze(c, task_id, BUILDER, "Away", seen_version=E.task(c, task_id)["version"])
        assert not E.task(c, task_id).get("snooze")
        E.snooze(c, task_id, ANA, until=H.shift(H.now(), days=1))  # her own hand
        assert E.task(c, task_id).get("snooze")


def test_a_snooze_ended_by_hand_wakes_the_owner_once(store):
    with store.transaction() as c:
        task_id = X.new_task(c, ANA, "Chase the vendor", assignee=BUILDER)["id"]
        X.ran(c, task_id, BUILDER)
        E.snooze(c, task_id, BUILDER, "Away", seen_version=E.task(c, task_id)["version"])
        E.unsnooze(c, task_id, ANA)
        woken = c.execute(
            "SELECT body FROM messages WHERE recipient_id=? AND wake_key LIKE ?", (BUILDER, f"{task_id}:%:unsnoozed:%")
        ).fetchall()
        assert len(woken) == 1 and str(woken[0][0]).startswith("Your snooze on this task ended.")


# ----------------------------------------------------------------------------- the wake adapter
def _wake_monitor(api, questions, event="status_or_relation", refs=None):
    from backend.tests.helpers.wake_rules import news

    with api.app.state.store.transaction() as c:
        X.bot(c, "checker")
        c.execute(
            "INSERT INTO rules(id,scope_kind,scope_id,event,condition,then_outcome,params,enabled,position,"
            "created_by,created_at,updated_at,revision,questions,note) VALUES('team-wake','team','',"
            "?,'{}','wake','{}',1,1,'human:ana',?,?,1,?,'Real news')",
            (event, H.now(), H.now(), json.dumps(questions)),
        )
        task = H.task_create(c, "bot:ops", "Live acceptance: check it", "x", "bot:checker")
        c.execute("DELETE FROM jobs")
        held = news(c, H.task(c, task["id"]), refs=refs)
        jobs = c.execute("SELECT COUNT(*) FROM jobs WHERE bot_id='checker'").fetchone()[0]
        pending = [dict(r) for r in c.execute("SELECT * FROM monitor_pending")]
    return held, jobs, pending


@pytest.mark.parametrize(("word", "state", "woken"), [("yes", "enqueued", 1), ("no", "kept_note", 0)])
def test_a_wake_rule_with_questions_holds_the_message_as_a_note_until_decide_judges_it(api, word, state, woken):
    from backend import rules as R

    store = api.app.state.store
    held, jobs, pending = _wake_monitor(api, [{"id": "real", "type": "yes_no", "ask": "Is this news it must act on?"}])
    assert jobs == 0 and [(p["message_id"], p["state"]) for p in pending] == [(held["id"], "pending")]
    fake = Decide(lambda blob: {"real": word})
    assert R.settle_monitored(store, engine=fake) == {"settled": 1}
    with store.read() as c:
        assert c.execute("SELECT state FROM monitor_pending").fetchone()[0] == state
        assert c.execute("SELECT COUNT(*) FROM jobs WHERE bot_id='checker'").fetchone()[0] == woken
        carried = c.execute("SELECT COUNT(*) FROM messages WHERE json_extract(refs, '$.carries')=?", (held["id"],))
        assert carried.fetchone()[0] == woken
    assert R.settle_monitored(store, engine=fake) == {"settled": 0}  # once


def test_a_held_message_decide_cannot_judge_stays_a_note(api):
    from backend import rules as R

    store = api.app.state.store
    _wake_monitor(api, [{"id": "real", "type": "yes_no", "ask": "Is this news it must act on?"}])
    assert R.settle_monitored(store, engine=None) == {"settled": 1}
    with store.read() as c:
        assert c.execute("SELECT state FROM monitor_pending").fetchone()[0] == "failed_floor"
        assert c.execute("SELECT COUNT(*) FROM jobs WHERE bot_id='checker'").fetchone()[0] == 0


def test_a_wake_rule_whose_stored_questions_no_longer_read_leaves_its_message_a_note(api):
    from backend import rules as R

    store = api.app.state.store
    _wake_monitor(api, [{"id": "real", "type": "yes_no", "ask": "Is this news it must act on?"}])
    broken = {"questions": [{"id": "real", "type": "yes_no", "ask": "News?"}], "then_map": {"rules": "every"}}
    with store.transaction() as c:
        c.execute("UPDATE rules SET questions=? WHERE id='team-wake'", (json.dumps(broken),))
    fake = Decide(lambda blob: {"real": "yes"})
    assert R.settle_monitored(store, engine=fake) == {"settled": 1}
    assert fake.calls == []
    with store.read() as c:
        assert c.execute("SELECT state FROM monitor_pending").fetchone()[0] == "failed_floor"


@pytest.mark.parametrize("change", ["rule_off", "task_closed"])
def test_a_held_message_whose_rule_went_off_or_task_ended_is_not_woken_for(api, change):
    from backend import rules as R

    store = api.app.state.store
    held, _jobs, _pending = _wake_monitor(
        api, [{"id": "real", "type": "yes_no", "ask": "Is this news it must act on?"}]
    )

    def during():
        with store.transaction() as c:
            if change == "rule_off":
                c.execute("UPDATE rules SET enabled=0 WHERE id='team-wake'")
            else:
                task_id = held["refs"]["task"]
                H.task_close(c, "bot:ops", task_id, "Not needed.", H.task(c, task_id)["version"])

    fake = Decide(lambda blob: {"real": "yes"}, during=during)
    assert R.settle_monitored(store, engine=fake) == {"settled": 1}, fake.calls
    with store.read() as c:
        assert c.execute("SELECT state FROM monitor_pending").fetchone()[0] == "superseded"
        assert c.execute("SELECT COUNT(*) FROM jobs WHERE bot_id='checker'").fetchone()[0] == 0


def test_an_awaited_answer_wakes_before_a_wake_monitor_can_hold_it(api):
    asked = [{"id": "real", "type": "yes_no", "ask": "Is this news it must act on?"}]
    _held, jobs, pending = _wake_monitor(api, asked, event="watcher", refs={"wake": "watcher"})
    assert jobs == 1 and pending == []


def test_a_thread_delivery_a_wake_monitor_defers_is_held_for_its_pass(api):
    from backend import rules as R

    asked = [{"id": "real", "type": "yes_no", "ask": "Is this news it must act on?"}]
    held, _jobs, _pending = _wake_monitor(api, asked)
    with api.app.state.store.transaction() as c:
        c.execute("DELETE FROM monitor_pending")
        message = {**H.message(c, held["id"]), "id": "msg-thread-1"}
        # The refs as the writer sent them, before the engine stamped its hold.
        message["refs"] = {"task": message["refs"]["task"], "trigger": "status_or_relation"}
        conv = H.conversation(c, message["conversation_id"])
        mode, _rule = R.thread_wake(c, message, "bot:checker", conv)
        assert mode == "defer"
        assert [tuple(r) for r in c.execute("SELECT message_id, recipient_id FROM monitor_pending")] == [
            ("msg-thread-1", "bot:checker")
        ]


def test_a_wake_monitor_moved_into_what_wakes_keeps_its_questions(api):
    from backend import redesign_migration as RM

    asked = [{"id": "real", "type": "yes_no", "ask": "Is this news it must act on?"}]
    _wake_monitor(api, asked)
    with api.app.state.store.read() as c:
        row = c.execute("SELECT * FROM rules WHERE id='team-wake'").fetchone()
    flow = {"trigger": {"type": "event", "name": "tico.wake"}, "steps": [RM._rule_step(1, row)]}
    (converted,) = RM.wake_rules_of("a1", flow)
    assert json.loads(converted["questions"]) == asked


# ----------------------------------------------------------------------------- the gate
def test_an_enforcing_gate_decide_could_not_check_holds_the_write_until_the_holds_limit(api, monkeypatch):
    from backend import org_rule_check as K

    verdict = {"outcome": "unchecked", "error": "unavailable", "rules": [{"id": "r1", "if_broken": "block"}]}
    with api.app.state.store.transaction() as c:
        held = K._fail_closed(c, verdict)
        assert held["outcome"] == "too_large" and held["broken"] == ["r1"] and held["local"] == "unavailable"
        assert K._fail_closed(c, {**verdict, "error": "no_engine"})["outcome"] == "unchecked"  # not configured at all
        warn = {**verdict, "rules": [{"id": "r2", "if_broken": "warn"}]}
        assert K._fail_closed(c, warn)["outcome"] == "unchecked"  # advisory
        for n in range(limits.CEILINGS[K.GATE_HOLD]["hr"] - 1):
            limits.take(c, f"x{n}", {"rule:r1": K.GATE_HOLD})
        with pytest.raises(Exception) as refused:
            K._fail_closed(c, verdict)
        assert getattr(refused.value, "status", None) == 503
        # The room is the rule's and the bot's, never the company's: another rule still holds.
        other = {**verdict, "rules": [{"id": "r3", "if_broken": "block"}]}
        assert K._fail_closed(c, other)["outcome"] == "too_large"
        for n in range(limits.CEILINGS[K.GATE_HOLD]["hr"]):
            limits.take(c, f"y{n}", {"bot:builder": K.GATE_HOLD})
        with pytest.raises(Exception):
            K._fail_closed(c, {**other, "author": BUILDER})
        assert K._fail_closed(c, {**other, "author": MANAGER})["outcome"] == "too_large"
        # A person's own write is never held for a check that failed.
        assert K._fail_closed(c, {**other, "author": ANA})["outcome"] == "unchecked"
        # A write held because the day's calls were spent is charged the same way.
        capped = {"outcome": "too_large", "local": "day_cap", "broken": ["r3"], "rules": other["rules"]}
        with pytest.raises(Exception):
            K._fail_closed(c, {**capped, "author": BUILDER})


def test_a_gates_typed_questions_are_asked_alone_and_any_yes_holds():
    from backend import org_rule_check as K

    rule = {
        "id": "r1",
        "text": "Never share a customer's address.",
        "questions": json.dumps([{"id": "address", "type": "yes_no", "ask": "Does it share a customer's address?"}]),
    }
    monitor = K.gate_monitor(rule)
    assert monitor["then_map"]["rules"] == [{"if": {"address": "yes"}, "do": "hold"}]
    assert MC.decide(monitor, {"address": {"noul": 0.9}})["action"] == "hold"
    assert MC.decide(monitor, {"address": {"noul": 0.1}})["action"] == "pass"
    assert K.gate_monitor({**rule, "questions": "[]"}) is None


def test_a_typed_gate_reads_a_long_write_whole_not_its_first_quote(store):
    from backend import org_rule_check as K

    rule = {
        "id": "r1",
        "text": "Never share a customer's address.",
        "questions": json.dumps([{"id": "address", "type": "yes_no", "ask": "Does it share a customer's address?"}]),
    }
    output = "Routine status. " * 300 + "The customer lives at 1 Acme Way."
    assert len(output) > MC.QUOTE_CHARS
    fake = Decide(lambda blob: {"address": "yes" if "1 Acme Way" in json.dumps(blob) else "no"})
    assert K._typed(store, fake, rule, "message", output, "ops", ["ana"]) == (True, None)


def test_a_bots_typed_gate_spends_its_reserved_call_not_monitor_call(store, monkeypatch):
    from backend import limits
    from backend import org_rule_check as K

    rule = {
        "id": "r1",
        "text": "Never share a customer's address.",
        "questions": json.dumps([{"id": "address", "type": "yes_no", "ask": "Does it share a customer's address?"}]),
    }
    monkeypatch.setitem(limits.CEILINGS, "monitor.call", {"day": 1})
    with store.transaction() as c:
        limits.record(c, "flood", {"monitor:r1": "monitor.call"})
    fake = Decide(lambda blob: {"address": "yes"})
    assert K._typed(store, fake, rule, "message", "1 Acme Way", "ops", ["ana"], gate=True) == (True, None)
    assert K._typed(store, fake, rule, "message", "1 Acme Way", "ops", ["ana"])[0] is None  # not a gate: limited


def test_a_task_write_that_met_no_rule_looks_again_as_it_commits(api):
    from backend.tests.helpers.org_rules import org, rule

    gate = api.app.state.task_rules
    nothing = {"outcome": "no_rules", "none_in_force": True, "asking": False}
    org(api)
    with api.app.state.store.transaction() as c:
        assert gate.apply(c, None, "t1", nothing, None, None) is None
    rule(api, {"kind": "internal", "text": "Never name the launch date.", "who": {"bots": ["ops"]}})
    with api.app.state.store.transaction() as c:
        with pytest.raises(Exception) as moved:
            gate.apply(c, None, "t1", nothing, None, None)
        assert getattr(moved.value, "status", None) == 409


def test_a_write_left_to_a_late_warn_check_meets_a_block_rule_added_since(api):
    from backend import org_rule_check as K
    from backend.tests.helpers.org_rules import org, rule

    org(api)
    warn = rule(api, {"kind": "internal", "text": "Keep replies short.", "who": {"bots": ["ops"]}, "if_broken": "warn"})
    late = {
        "late": True,
        "outcome": "pass",
        "author": "bot:ops",
        "operation": "message",
        "recipients": ["human:ana"],
        "place": None,
        "rules": [{"id": warn["id"], "version": warn["version"], "if_broken": "warn"}],
        "matched": [[warn["id"], warn["version"]]],
    }
    rule(api, {"kind": "internal", "text": "Never name the launch date.", "who": {"bots": ["ops"]}})
    with api.app.state.store.transaction() as c:
        assert K.apply(c, late) == {"moved": True}


def test_a_write_that_met_no_rule_goes_back_when_its_audience_changed(api):
    from backend import org_rule_check as K
    from backend.tests.helpers.org_rules import builtin_off, org

    org(api)
    builtin_off(api)
    nothing = {
        "outcome": "no_rules",
        "author": "bot:ops",
        "operation": "message",
        "recipients": ["human:ana"],
        "place": None,
    }
    with api.app.state.store.transaction() as c:
        assert K.apply(c, nothing, audience_now=["human:ana", "bot:ops"]) is None
        assert K.apply(c, nothing, audience_now=["human:ana", "human:ben"]) == {"moved": True}


def test_a_block_found_broken_still_holds_when_only_another_rule_changed(api):
    from backend import org_rule_check as K
    from backend.tests.helpers.org_rules import builtin_off, edit, org, rule

    org(api)
    builtin_off(api)
    block = rule(api, {"kind": "internal", "text": "Never name the launch date.", "who": {"bots": ["ops"]}})
    warn = rule(api, {"kind": "internal", "text": "Keep replies short.", "who": {"bots": ["ops"]}, "if_broken": "warn"})
    checked = [block, warn]
    broken = {
        "outcome": "broken",
        "author": "bot:ops",
        "operation": "message",
        "recipients": ["human:ana"],
        "place": None,
        "broken": [block["id"], warn["id"]],
        "rules": [{"id": r["id"], "version": r["version"], "if_broken": r["if_broken"]} for r in checked],
        "matched": [[r["id"], r["version"]] for r in checked],
    }
    edit(api, warn["id"], {"text": "Keep replies very short.", "version": warn["version"]})
    with api.app.state.store.read() as c:
        kept = K._still_broken(c, broken, broken["rules"])
    assert (kept["outcome"], kept["broken"]) == ("broken", [block["id"]])
    edit(api, block["id"], {"text": "Never name the launch day.", "version": block["version"]})
    with api.app.state.store.read() as c:
        moved = K._still_broken(c, broken, broken["rules"])
    assert (moved["outcome"], moved["error"]) == ("unchecked", "rules_changed")


# ----------------------------------------------------------------------------- the API
DRAFT = {
    "name": "Vendor watch",
    "questions": [{"id": "stuck", "type": "yes_no", "ask": "Is the vendor reply overdue?"}],
    "then_map": {"rules": [{"if": {"stuck": "yes"}, "do": "wake_owner"}], "else": "leave_alone"},
    "timer": {"kind": "quiet", "hours": 4},
}


def _save(api, on, body, token="ana-test"):
    """Save a Monitor through the internal write (monitors_api.save) as the token's person: (status, code), 200 saved.
    HTTP takes no typed questions (`test_typed_monitor_authoring_is_refused_over_http`)."""
    from backend import monitors_api as MAPI
    from backend.store import Problem

    who = api.app.state.store.settings.test_identities[token]
    fields = MAPI.MonitorSave.model_validate(body).model_dump()
    try:
        with api.app.state.store.transaction() as c:
            MAPI.save(c, api.app.state.auth, who, on, fields)
    except Problem as refused:
        return refused.status, refused.code
    return 200, None


def test_a_monitor_that_acts_is_previewed_by_the_same_person_before_it_is_saved(api, monkeypatch):
    from backend.tests.helpers.api import headers

    with api.app.state.store.transaction() as c:
        X.bot(c, "builder")
        X.bot(c, "manager")
        X.pipeline(c, manager=MANAGER)
        X.new_task(c, ANA, "Chase the vendor", assignee=BUILDER)
    assert _save(api, "pipeline:general", DRAFT) == (409, "preview_first")
    monkeypatch.setattr(T, "_engine", lambda store: None)
    r = api.post("/api/v2/monitors/pipeline:general/preview", json={"draft": DRAFT}, headers=headers("ana-test"))
    assert r.status_code == 409 and r.json()["error"]["code"] == "decide_unconfigured", r.text
    fake = Decide(lambda blob: {"stuck": "yes"})
    monkeypatch.setattr(T, "_engine", lambda store: fake)
    r = api.post("/api/v2/monitors/pipeline:general/preview", json={"draft": DRAFT}, headers=headers("ana-test"))
    assert r.status_code == 200, r.text
    assert [(x["action"], x["words"]) for x in r.json()["results"]] == [("wake_owner", {"stuck": "yes"})]
    with api.app.state.store.read() as c:
        assert (
            c.execute("SELECT COUNT(*) FROM messages WHERE json_extract(refs, '$.monitor') IS NOT NULL").fetchone()[0]
            == 0
        )
    assert _save(api, "pipeline:general", DRAFT) == (200, None)
    listed = api.get("/api/v2/monitors?on=pipeline:general", headers=headers("ana-test"))
    assert listed.status_code == 200, listed.text
    assert "Vendor watch" in json.dumps(listed.json())


def test_typed_monitor_authoring_is_refused_over_http(api, monkeypatch):
    """No caller writes typed questions over HTTP, a person included: `tico api` forwards any /api/v2 path. Saving and
    previewing are not in the v2 document, a save with typed fields is refused even after a preview, and the stable
    stage-rule routes refuse the Monitor fields."""
    from backend.tests.helpers.api import headers
    from backend.tests.helpers.org_rules import as_bot

    with api.app.state.store.transaction() as c:
        X.bot(c, "builder")
        X.bot(c, "manager")
        X.pipeline(c, manager=MANAGER)
    as_bot(api, "builder", "builder-test")
    r = api.post("/api/v2/monitors/pipeline:general", json=DRAFT, headers=headers("builder-test"))
    assert r.status_code == 403, r.text
    monkeypatch.setattr(T, "_engine", lambda store: Decide(lambda blob: {"stuck": "yes"}))
    r = api.post("/api/v2/monitors/pipeline:general/preview", json={"draft": DRAFT}, headers=headers("ana-test"))
    assert r.status_code == 200, r.text
    for typed in (DRAFT, {**DRAFT, "questions": []}, {"name": "Vendor watch", "every_minutes": 30}):
        r = api.post("/api/v2/monitors/pipeline:general", json=typed, headers=headers("ana-test"))
        assert r.status_code == 422 and r.json()["error"]["code"] == "disabled", r.text
    paths = api.get("/api/v2/openapi.json", headers=headers()).json()["paths"]
    assert "/api/v2/monitors" in paths and not any(p.startswith("/api/v2/monitors/") for p in paths)
    timer = {"name": "Vendor watch", "pipeline": "general", "event": "timer", "timer": DRAFT["timer"]}
    for extra in (
        {"questions": DRAFT["questions"]},
        {"then_map": DRAFT["then_map"]},
        {"every_minutes": 30},
        {"recheck_minutes": 60},
        {"limits": {"hr": 1}},
        {"then": "monitor"},
    ):
        r = api.post("/api/v2/stage-rules", json={**timer, "then": "tell_owner", **extra}, headers=headers())
        assert r.status_code == 422, (extra, r.text)
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM stage_rules WHERE name='Vendor watch'").fetchone()[0] == 0


def test_a_conditioned_draft_previews_only_the_tasks_its_if_holds_for(api, monkeypatch):
    from backend.tests.helpers.api import headers

    with api.app.state.store.transaction() as c:
        X.bot(c, "builder")
        X.bot(c, "manager")
        X.pipeline(c, manager=MANAGER)
        X.new_task(c, ANA, "Chase the vendor", assignee=BUILDER)
        mine = X.new_task(c, ANA, "Call the vendor", assignee=ANA)
    monkeypatch.setattr(T, "_engine", lambda store: Decide(lambda blob: {"stuck": "no"}))
    draft = {**DRAFT, "cond": {"owner_kind": "person"}}
    r = api.post("/api/v2/monitors/pipeline:general/preview", json={"draft": draft}, headers=headers("ana-test"))
    assert r.status_code == 200, r.text
    assert [x["task_id"] for x in r.json()["results"]] == [mine["id"]]


def _api_company(api):
    from backend.tests.helpers.api import unrelated_task_managers

    with api.app.state.store.transaction() as c:
        X.bot(c, "builder")
        X.bot(c, "manager")
        X.pipeline(c, manager=MANAGER)
        unrelated_task_managers(c)
        return X.new_task(c, ANA, "Chase the vendor", assignee=BUILDER)["id"]


def _monitor_rule(c, by, **place):
    fields = {
        "name": "Company watch",
        "event": "timer",
        "timer": DRAFT["timer"],
        "then": SR.MONITOR,
        "questions": DRAFT["questions"],
        "then_map": DRAFT["then_map"],
        **place,
    }
    return SR.add(c, by, fields)


def test_a_monitor_is_previewed_and_changed_only_at_its_own_place(api, monkeypatch):
    from backend.tests.helpers.api import headers

    _api_company(api)
    with api.app.state.store.transaction() as c:
        other = _monitor_rule(c, ANA)  # the company's
    monkeypatch.setattr(T, "_engine", lambda store: Decide(lambda blob: {"stuck": "yes"}))
    r = api.post(
        "/api/v2/monitors/pipeline:general/preview", json={"monitor_id": other["id"]}, headers=headers("ana-test")
    )
    assert r.status_code == 404, r.text
    change = {**DRAFT, "monitor_id": other["id"]}
    assert _save(api, "pipeline:general", change)[0] == 422  # no revision
    r = api.post("/api/v2/monitors/pipeline:general/preview", json={"draft": DRAFT}, headers=headers("ana-test"))
    assert r.status_code == 200, r.text
    assert _save(api, "pipeline:general", {**change, "revision": other["revision"]})[0] == 403
    with api.app.state.store.read() as c:
        assert SR.get(c, other["id"])["pipeline_id"] == ""


def test_a_preview_unlocks_only_the_same_monitor_at_the_same_place_and_only_when_decide_answered(api, monkeypatch):
    from backend.tests.helpers.api import headers

    _api_company(api)
    monkeypatch.setattr(T, "_engine", lambda store: Decide(fail=J.JudgeError("unavailable", "down")))
    r = api.post("/api/v2/monitors/pipeline:general/preview", json={"draft": DRAFT}, headers=headers("ana-test"))
    assert r.status_code == 200 and r.json()["event"] is None, r.text
    assert _save(api, "pipeline:general", DRAFT)[0] == 409  # every answer was an error: nothing was seen
    monkeypatch.setattr(T, "_engine", lambda store: Decide(lambda blob: {"stuck": "yes"}))
    r = api.post("/api/v2/monitors/pipeline:general/preview", json={"draft": DRAFT}, headers=headers("ana-test"))
    assert r.status_code == 200 and r.json()["event"], r.text
    for on, changed in (
        ("company:", DRAFT),
        ("pipeline:general", {**DRAFT, "timer": {"kind": "quiet", "hours": 1}}),
        ("pipeline:general", {**DRAFT, "every_minutes": 60}),
    ):
        assert _save(api, on, changed) == (409, "preview_first"), on
    assert _save(api, "pipeline:general", DRAFT) == (200, None)


def test_a_bots_suggested_monitor_that_acts_is_previewed_before_a_person_accepts_it(api, monkeypatch):
    from backend.tests.helpers.api import headers

    _api_company(api)
    with api.app.state.store.transaction() as c:
        suggested = _monitor_rule(c, BUILDER, pipeline_id="general")
        assert suggested["status"] == "suggested"
        with pytest.raises(Exception) as refused:
            SR.accept(c, ANA, suggested["id"])
        assert getattr(refused.value, "code", None) == "preview_first" or "preview" in str(refused.value).lower()
    monkeypatch.setattr(T, "_engine", lambda store: Decide(lambda blob: {"stuck": "yes"}))
    r = api.post(
        "/api/v2/monitors/pipeline:general/preview", json={"monitor_id": suggested["id"]}, headers=headers("ana-test")
    )
    assert r.status_code == 200 and r.json()["event"], r.text
    with api.app.state.store.transaction() as c:
        SR.accept(c, ANA, suggested["id"])
        assert SR.get(c, suggested["id"])["status"] == "active"


def test_a_tasks_own_rule_is_shown_only_to_whoever_reads_the_task(api):
    from backend.tests.helpers.api import headers

    task_id = _api_company(api)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE tasks SET private=1 WHERE id=?", (task_id,))
        assert not H.task_private_readable(c, "human:cara", H.task(c, task_id))
        mine = _monitor_rule(c, ANA, pipeline_id="general", target_id=task_id)
    assert api.get(f"/api/v2/stage-rules/{mine['id']}", headers=headers("ana-test")).status_code == 200
    assert api.get(f"/api/v2/stage-rules/{mine['id']}", headers=headers("cara-test")).status_code in (403, 404)
    for token, shown in (("ana-test", True), ("cara-test", False)):
        listed = api.get("/api/v2/stage-rules?status=any", headers=headers(token))
        assert listed.status_code == 200, listed.text
        assert (mine["id"] in json.dumps(listed.json())) is shown, token
