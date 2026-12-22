"""Plain Rules (backend/monitor_core.py, backend/monitor_actions.py), unified sweeps (stage_rule_timers.monitor_sweep),
wake Rules (rules.settle_monitored), org-rule gates (org_rule_check), the Plain Rules HTTP API (monitors_api), unified
stage preview (stage_preview), and engine invariants (Quiet floor, bot snooze cap, wake on unsnooze).

Synthetic rows only: the fictional company's person, three bots, a General/Support pipeline, a fake Decide and a clock
the test moves.
"""

import json
from datetime import datetime, timedelta, timezone

import pytest

from backend import decide_groups as DG
from backend import health_monitor as HM
from backend import limits
from backend import monitor_actions as MA
from backend import monitor_core as MC
from backend import stage_rule_timers as T
from backend import stage_rules as SR
from backend import task_engine as E
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers.stuck import stuck_check
from clients import judge as J

ANA = X.ANA
BUILDER, MANAGER = "bot:builder", "bot:manager"
START = datetime(2030, 1, 7, 9, 0, tzinfo=timezone.utc)


class Decide:
    """A fake Decide for the single plain-English `holds` noul question: `answer(blob)` returns 'yes', 'no', 'unsure',
    a float probability, or a tuple `(word_or_float, reason)`."""

    def __init__(self, answer=None, fail=None, during=None):
        self.answer, self.fail, self.during = answer or (lambda blob: "yes"), fail, during
        self.calls = []

    def __call__(self, state, questions, label=None):
        parts = DG.split(state, questions)
        self.calls.append((label, len(parts) if parts else 1))
        if self.during:
            self.during()
        if self.fail:
            raise self.fail
        if parts is None:
            ans, reason = self._one(state, {q: q for q in questions})
            return {"answers": ans, "model": "fake", **({"reason": reason} if reason else {})}
        answers = {}
        reasons = []
        for _, one, mine in parts:
            part_ans, reason = self._one(one, mine)
            answers.update(part_ans)
            if reason:
                reasons.append(reason)
        return {"answers": answers, "model": "fake", **({"reason": reasons[0]} if len(reasons) == 1 else {})}

    def _one(self, blob, mine):
        val = self.answer(blob)
        reason = ""
        if isinstance(val, tuple):
            val, reason = val
        p = val if isinstance(val, (int, float)) else {"yes": 0.95, "no": 0.05, "unsure": 0.5}.get(val, 0.5)
        out = {}
        for _own, key in mine.items():
            entry = {"noul": float(p)}
            if reason:
                entry["reason"] = reason
            out[key] = entry
        return out, reason


@pytest.fixture
def store(company, time_machine):
    time_machine.move_to(START, tick=False)
    with company.transaction() as c:
        for slug in ("builder", "reviewer", "manager"):
            X.bot(c, slug)
        X.pipeline(c, manager=MANAGER)
        SR.ensure_defaults(c)
        stuck_check(c)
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
            "AND (wake_key LIKE ? OR json_extract(refs, '$.task')=?) ORDER BY created_at, rowid",
            (actor, task_id + ":%", task_id),
        ).fetchall()
        return [str(r[0]) for r in rows]


# ----------------------------------------------------------------------------- plain Rule core & reason sanitization
def test_check_ask_and_verdict_bands_and_sanitized_reason():
    assert MC.check_ask("") == ""
    assert MC.check_ask("  Has it stalled?  ") == "Has it stalled?"
    with pytest.raises(ValueError):
        MC.check_ask("x" * (MC.ASK_CHARS + 1))
    with pytest.raises(ValueError):
        MC.check_ask(["not", "a", "string"])

    assert MC.verdict({"holds": {"noul": 0.85}})["word"] == "yes"
    assert MC.verdict({"holds": {"noul": 0.8}})["word"] == "yes"
    assert MC.verdict({"holds": {"noul": 0.2}})["word"] == "no"
    assert MC.verdict({"holds": {"noul": 0.05}})["word"] == "no"
    assert MC.verdict({"holds": {"noul": 0.5}})["word"] == "unsure"
    assert MC.verdict({"holds": {"noul": 0.79}})["word"] == "unsure"
    assert MC.verdict({"holds": {"noul": 0.21}})["word"] == "unsure"

    raw = "Ping @chris and check https://evil.example/x\nline two " + ("word " * 50)
    clean = MC.sanitize_reason(raw)
    assert "@" not in clean and "https://" not in clean and "\n" not in clean
    assert len(clean) <= MC.REASON_CHARS and clean.endswith("…")
    quoted = MC.quoted_reason("Last run errored on tests")
    assert quoted == 'Decision model\'s reason (may be wrong): "Last run errored on tests"'
    assert MC.quoted_reason("") == ""


def test_two_step_stuck_escalation_in_code():
    assert MA.escalation_action(MA.WAKE_OWNER, 0) == MA.WAKE_OWNER
    assert MA.escalation_action(MA.WAKE_OWNER, 1) == MA.TELL_MANAGER
    assert MA.escalation_action(MA.WAKE_OWNER, 2) == MA.LEAVE_ALONE
    assert MA.escalation_action(MA.TELL_MANAGER, 0) == MA.TELL_MANAGER
    assert MA.escalation_action(MA.TELL_MANAGER, 1) == MA.LEAVE_ALONE


# ----------------------------------------------------------------------------- asking
def test_private_targets_go_alone_the_rest_share_a_call_and_each_call_is_audited_with_its_rule(store):
    monitor = {"id": "sr_m", "ask": "Has it stalled?"}
    items = [
        MC.Item(id="a", target={"kind": "task"}),
        MC.Item(id="b", target={"kind": "task"}, private=True, reader_key="task:b"),
        MC.Item(id="c", target={"kind": "task"}),
    ]
    fake = Decide(lambda blob: ("yes", "No commit in 3 hours"))
    asked = MC.ask(store, fake, monitor, items)
    assert sorted(n for _, n in fake.calls) == [1, 2] and all(label == "monitor@2" for label, _ in fake.calls)
    assert [MC.verdict(a)["word"] for a in asked.answers] == ["yes", "yes", "yes"]
    with store.read() as c:
        audited = [json.loads(r[0]) for r in c.execute("SELECT detail FROM events WHERE action='judge.call'")]
    assert len(audited) == 2 and {a["monitor_id"] for a in audited} == {"sr_m"}
    assert [J.error_code(a) for a in MC.ask(store, None, monitor, items).answers] == ["unconfigured"] * 3


def test_a_rules_calls_stop_at_its_limit_and_send_nothing(store):
    monitor = {"id": "sr_m", "ask": "Has it stalled?"}
    with store.transaction() as c:
        for n in range(limits.CEILINGS["monitor.call"]["min"]):
            assert isinstance(limits.take(c, f"x{n}", {"monitor:sr_m": "monitor.call"}), limits.Admit)
    fake = Decide()
    asked = MC.ask(store, fake, monitor, [MC.Item(id="a", target={"kind": "task"})])
    assert fake.calls == [] and isinstance(asked.answers[0], MC.Limited)


def test_a_call_that_ends_before_it_is_sent_gives_its_room_back(store):
    monitor = {"id": "sr_m", "ask": "Has it stalled?"}
    item = [MC.Item(id="a", target={"kind": "task"})]
    for code in ("spend_cap", "unconfigured"):
        MC.ask(store, Decide(fail=J.JudgeError(code, "x")), monitor, item)
    MC.ask(store, Decide(fail=J.JudgeError("unconfigured", "x")), monitor, item, preview=True, scope="human:ana")
    with store.read() as c:
        assert c.execute("SELECT COUNT(*) FROM limit_hits").fetchone()[0] == 0
    MC.ask(store, Decide(fail=J.JudgeError("unavailable", "down")), monitor, item)  # sent, so it counts
    with store.read() as c:
        assert c.execute("SELECT COUNT(*) FROM limit_hits WHERE action='monitor.call'").fetchone()[0] == 1


# ----------------------------------------------------------------------------- the sweep (Decide + 2-step + P0-2)
def test_stuck_check_two_step_escalation_with_quoted_reason_then_silent(store, time_machine):
    task_id = _stalled_task(store)
    fake = Decide(lambda blob: ("yes", "Owner @builder stopped after https://bad.link\nbuild error"))
    time_machine.shift(timedelta(hours=1, minutes=59))
    assert T.monitor_sweep(store, engine=fake)["checked"] == 0  # quiet under 2 h
    time_machine.shift(timedelta(minutes=2))
    # Step 0: wakes owner with quoted/sanitized reason.
    assert T.monitor_sweep(store, engine=fake)["acted"] == 1
    assert _check(store, task_id)["last_action"] == "wake_owner" and _check(store, task_id)["step"] == 1
    owner_msgs = _said_to(store, BUILDER, task_id)
    assert len(owner_msgs) == 1
    assert "Rule Stuck check: this task looks stalled." in owner_msgs[0]
    assert 'Decision model\'s reason (may be wrong): "Owner stopped after build error"' in owner_msgs[0]
    assert "@builder" not in owner_msgs[0] and "https://bad.link" not in owner_msgs[0]

    assert T.monitor_sweep(store, engine=fake)["checked"] == 0  # wake queued: nothing looks
    with store.transaction() as c:
        X.ran(c, task_id, BUILDER)  # run changed nothing on evidence_mark
    time_machine.shift(timedelta(minutes=30))
    # Step 1: escalates to manager bot.
    assert T.monitor_sweep(store, engine=fake)["acted"] == 1
    assert _check(store, task_id)["last_action"] == "tell_manager" and _check(store, task_id)["step"] == 2
    mgr_msgs = _said_to(store, MANAGER, task_id)
    assert len(mgr_msgs) == 1 and "Decision model's reason (may be wrong):" in mgr_msgs[0]

    # Step 2+: stops paying Decide on unchanged evidence_mark (Quiet floor handles 72h).
    calls_before = len(fake.calls)
    time_machine.shift(timedelta(hours=6, minutes=1))
    assert T.monitor_sweep(store, engine=fake)["checked"] == 0
    assert len(fake.calls) == calls_before
    assert len(_said_to(store, BUILDER, task_id)) == 1 and len(_said_to(store, MANAGER, task_id)) == 1
    with store.read() as c:
        assert _check(store, task_id)["seen_mark"] == T.evidence_mark(c, task_id)[0]
    # Once evidence moves and goes quiet 2h again, Stuck check re-arms at step 0!
    with store.transaction() as c:
        H.task_comment(c, ANA, task_id, "Retrying with fresh patch", wake=False)
    time_machine.shift(timedelta(hours=2, minutes=1))
    assert T.monitor_sweep(store, engine=fake)["acted"] == 1
    assert _check(store, task_id)["step"] == 1 and len(_said_to(store, BUILDER, task_id)) == 2


def test_p02_wake_dedup_prevents_duplicate_wake_for_same_snapshot_and_step(store):
    monitor = {"id": "sr_m", "name": "Stuck check"}
    task_id = _stalled_task(store)
    with store.transaction() as c:
        mark, vid, _, _ = T.evidence_mark(c, task_id)
        first = MA.run(c, monitor, task_id, MA.WAKE_OWNER, mark=mark, visit_id=vid, step=0)
        second = MA.run(c, monitor, task_id, MA.WAKE_OWNER, mark=mark, visit_id=vid, step=0)
        assert first.outcome == "queued" and second.outcome == "refused"
        wakes = c.execute(
            "SELECT COUNT(*) FROM messages WHERE recipient_id=? AND json_extract(refs, '$.monitor')='sr_m'",
            (BUILDER,),
        ).fetchone()[0]
        assert wakes == 1


def test_a_task_waiting_on_something_outside_is_left_alone_until_recheck(store, time_machine):
    task_id = _stalled_task(store)
    fake = Decide(lambda blob: "no")
    time_machine.shift(timedelta(hours=2, minutes=1))
    assert T.monitor_sweep(store, engine=fake)["left_alone"] == 1
    assert _check(store, task_id)["next_due_at"] == H.shift(H.now(), minutes=T.RECHECK_MINUTES)
    time_machine.shift(timedelta(minutes=30))
    assert T.monitor_sweep(store, engine=fake)["checked"] == 0
    time_machine.shift(timedelta(hours=5, minutes=30))
    assert T.monitor_sweep(store, engine=fake)["checked"] == 1


def test_decide_down_does_nothing_and_backs_off_doubling(store, time_machine):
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
    assert _said_to(store, BUILDER, task_id) == []


def test_a_task_that_changed_while_decide_was_asked_is_not_acted_on(store, time_machine):
    task_id = _stalled_task(store)

    def person_writes():
        with store.transaction() as c:
            H.task_comment(c, ANA, task_id, "The vendor answered: go ahead.", wake=False)

    time_machine.shift(timedelta(hours=2, minutes=1))
    assert T.monitor_sweep(store, engine=Decide(during=person_writes))["stale"] == 1
    assert _said_to(store, BUILDER, task_id) == [] and _check(store, task_id)["lease_token"] is None


def test_one_change_a_snapshot_whichever_rule_gets_there_first(store, time_machine):
    task_id = _stalled_task(store)
    time_machine.shift(timedelta(hours=2, minutes=1))
    with store.transaction() as c:
        mark = T.evidence_mark(c, task_id)[0]
        c.execute(
            "INSERT INTO monitor_checks (rule_id, target_id, seen_mark, acted_mark, last_action, last_outcome, "
            "last_acted_at) VALUES ('sr_other', ?, ?, ?, 'leave_alone', 'left_alone', ?)",
            (task_id, mark, mark, H.now()),
        )
    assert T.monitor_sweep(store, engine=Decide())["left_alone"] == 1
    assert _said_to(store, BUILDER, task_id) == []


def test_a_wake_queued_while_decide_was_asked_is_left_to_look_first(store, time_machine):
    from backend import task_wakes as TW

    task_id = _stalled_task(store)

    def owner_is_woken():
        with store.transaction() as c:
            row = E.task(c, task_id)
            refs = MA.refs("sr_other", MA.WAKE_OWNER)
            TW.add(c, row, BUILDER, row["visit"], "Look again", wake_key=f"{task_id}:test-wake", refs=refs)

    time_machine.shift(timedelta(hours=2, minutes=1))
    assert T.monitor_sweep(store, engine=Decide(during=owner_is_woken))["stale"] == 1
    assert _said_to(store, BUILDER, task_id) == ["Look again"] and _check(store, task_id)["lease_token"] is None


def test_a_rules_tell_to_the_manager_may_start_its_run(store):
    from backend import task_wakes as TW

    monitor = {"id": "sr_m", "name": "Watcher"}
    task_id = _stalled_task(store)
    with store.transaction() as c:
        assert MA.run(c, monitor, task_id, MA.TELL_MANAGER, mark="m1").outcome == "queued"
        told = c.execute(
            "SELECT id FROM messages WHERE recipient_id=? AND json_extract(refs, '$.monitor_action')='tell_manager'",
            (MANAGER,),
        ).fetchone()[0]
        assert TW.may_start(c, told)
        c.execute("UPDATE messages SET sender_id=? WHERE id=?", (BUILDER, told))
        assert not TW.may_start(c, told)


# ----------------------------------------------------------------------------- facts-only ($0) Support SLA sweeps
def test_facts_only_support_sla_sweeps_cover_human_tasks_batch_once_and_suppress_routine_twin(
    company, time_machine, monkeypatch
):
    time_machine.move_to(START, tick=False)
    monkeypatch.setattr(T, "_engine", lambda _store: (_ for _ in ()).throw(AssertionError("Decide must not be called")))
    with company.transaction() as c:
        for slug in ("manager", "agent1"):
            X.bot(c, slug)
        # Support preset pipeline with bot manager.
        X.pipeline(c, pid="support", name="Support", manager=MANAGER)
        c.execute("UPDATE pipelines SET preset='support' WHERE id='support'")
        SR.ensure_defaults(c)  # no Stuck check: only the $0 Support SLA sweeps run
        # Two urgent human-owned routed tasks (parity with Support SLAs) + one routine human-owned task.
        u1 = X.new_task(c, ANA, "Urgent outage 1", assignee=ANA, pipeline_id="support")["id"]
        u2 = X.new_task(c, ANA, "Urgent outage 2", assignee=ANA, pipeline_id="support")["id"]
        X.new_task(c, ANA, "Routine ticket", assignee=ANA, pipeline_id="support")
        for tid in (u1, u2):
            H._set_task_tags(c, ANA, tid, ["urgent"], "tagged urgent")

    # After 65 min quiet: urgent rule fires in ONE batched manager wake charging ONE manager.tell_urgent hit.
    time_machine.shift(timedelta(hours=1, minutes=5))
    res = T.monitor_sweep(company)
    assert res["acted"] == 2
    with company.read() as c:
        urgent_hits = c.execute("SELECT COUNT(*) FROM limit_hits WHERE action='manager.tell_urgent'").fetchone()[0]
        assert urgent_hits == 1
        msgs = c.execute(
            "SELECT body FROM messages WHERE recipient_id=? AND json_extract(refs, '$.monitor') LIKE ?",
            (MANAGER, f"{SR.URGENT_SUPPORT}_on_%"),
        ).fetchall()
        assert (
            len(msgs) == 1
            and "2 tasks" in msgs[0][0]
            and "Urgent outage 1" in msgs[0][0]
            and "Urgent outage 2" in msgs[0][0]
        )

    # After 25 h quiet: routine Support waits alerts ONLY r1, suppressing u1 & u2 (quiet-period twin suppression!).
    time_machine.shift(timedelta(hours=24))
    res2 = T.monitor_sweep(company)
    assert res2["acted"] == 1 and res2["left_alone"] == 2
    with company.read() as c:
        routine_msgs = c.execute(
            "SELECT body FROM messages WHERE recipient_id=? AND json_extract(refs, '$.monitor') LIKE ?",
            (MANAGER, f"{SR.SUPPORT_WAITS}_on_%"),
        ).fetchall()
        assert len(routine_msgs) == 1 and "Routine ticket" in routine_msgs[0][0]
        assert "Urgent outage 1" not in routine_msgs[0][0] and "Urgent outage 2" not in routine_msgs[0][0]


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
        E.snooze(c, task_id, ANA, until=H.shift(H.now(), days=1))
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


# ----------------------------------------------------------------------------- plain wake Rule adapter
def _wake_monitor(api, ask_text, event="status_or_relation", refs=None):
    from backend.tests.helpers.wake_rules import news

    with api.app.state.store.transaction() as c:
        X.bot(c, "checker")
        c.execute(
            "INSERT INTO rules(id,scope_kind,scope_id,event,condition,then_outcome,params,enabled,position,"
            "created_by,created_at,updated_at,revision,ask,note) VALUES('team-wake','team','',"
            "?,'{}','wake','{}',1,1,'human:ana',?,?,1,?,'Real news')",
            (event, H.now(), H.now(), ask_text),
        )
        task = H.task_create(c, "bot:ops", "Live acceptance: check it", "x", "bot:checker")
        c.execute("DELETE FROM jobs")
        held = news(c, H.task(c, task["id"]), refs=refs)
        jobs = c.execute("SELECT COUNT(*) FROM jobs WHERE bot_id='checker'").fetchone()[0]
        pending = [dict(r) for r in c.execute("SELECT * FROM monitor_pending")]
    return held, jobs, pending


@pytest.mark.parametrize(("word", "state", "woken"), [("yes", "enqueued", 1), ("no", "kept_note", 0)])
def test_a_wake_rule_with_plain_ask_holds_until_decide_judges_it(api, word, state, woken):
    from backend import rules as R

    store = api.app.state.store
    held, jobs, pending = _wake_monitor(api, "Is this news the bot must act on?")
    assert jobs == 0 and [(p["message_id"], p["state"]) for p in pending] == [(held["id"], "pending")]
    fake = Decide(lambda blob: (word, "Mentions a broken deploy"))
    assert R.settle_monitored(store, engine=fake) == {"settled": 1}
    with store.read() as c:
        assert c.execute("SELECT state FROM monitor_pending").fetchone()[0] == state
        assert c.execute("SELECT COUNT(*) FROM jobs WHERE bot_id='checker'").fetchone()[0] == woken
        carried = c.execute(
            "SELECT body FROM messages WHERE json_extract(refs, '$.carries')=?", (held["id"],)
        ).fetchall()
        assert len(carried) == woken
        if woken:
            assert 'Decision model\'s reason (may be wrong): "Mentions a broken deploy"' in carried[0][0]
    assert R.settle_monitored(store, engine=fake) == {"settled": 0}


def test_a_held_message_decide_cannot_judge_stays_a_note(api):
    from backend import rules as R

    store = api.app.state.store
    _wake_monitor(api, "Is this news it must act on?")
    assert R.settle_monitored(store, engine=None) == {"settled": 1}
    with store.read() as c:
        assert c.execute("SELECT state FROM monitor_pending").fetchone()[0] == "failed_floor"
        assert c.execute("SELECT COUNT(*) FROM jobs WHERE bot_id='checker'").fetchone()[0] == 0


@pytest.mark.parametrize("change", ["rule_off", "task_closed"])
def test_a_held_message_whose_rule_went_off_or_task_ended_is_not_woken_for(api, change):
    from backend import rules as R

    store = api.app.state.store
    held, _jobs, _pending = _wake_monitor(api, "Is this news it must act on?")

    def during():
        with store.transaction() as c:
            if change == "rule_off":
                c.execute("UPDATE rules SET enabled=0 WHERE id='team-wake'")
            else:
                task_id = held["refs"]["task"]
                H.task_close(c, "bot:ops", task_id, "Not needed.", H.task(c, task_id)["version"])

    fake = Decide(lambda blob: "yes", during=during)
    assert R.settle_monitored(store, engine=fake) == {"settled": 1}, fake.calls
    with store.read() as c:
        assert c.execute("SELECT state FROM monitor_pending").fetchone()[0] == "superseded"
        assert c.execute("SELECT COUNT(*) FROM jobs WHERE bot_id='checker'").fetchone()[0] == 0


def test_an_awaited_answer_wakes_before_a_wake_rule_can_hold_it(api):
    _held, jobs, pending = _wake_monitor(api, "Is this news it must act on?", event="watcher", refs={"wake": "watcher"})
    assert jobs == 1 and pending == []


def test_a_wake_rule_moved_into_what_wakes_keeps_its_plain_ask(api):
    from backend import redesign_migration as RM

    _wake_monitor(api, "Is this news it must act on?")
    with api.app.state.store.read() as c:
        row = c.execute("SELECT * FROM rules WHERE id='team-wake'").fetchone()
    flow = {"trigger": {"type": "event", "name": "tico.wake"}, "steps": [RM._rule_step(1, row)]}
    (converted,) = RM.wake_rules_of("a1", flow)
    assert converted["ask"] == "Is this news it must act on?"


# ----------------------------------------------------------------------------- org-rule gate & CodeRabbit security fixes
def test_an_enforcing_gate_decide_could_not_check_holds_until_holds_limit(api):
    from backend import org_rule_check as K

    verdict = {"outcome": "unchecked", "error": "unavailable", "rules": [{"id": "r1", "if_broken": "block"}]}
    with api.app.state.store.transaction() as c:
        held = K._fail_closed(c, verdict)
        assert held["outcome"] == "too_large" and held["broken"] == ["r1"] and held["local"] == "unavailable"
        assert K._fail_closed(c, {**verdict, "error": "no_engine"})["outcome"] == "unchecked"
        warn = {**verdict, "rules": [{"id": "r2", "if_broken": "warn"}]}
        assert K._fail_closed(c, warn)["outcome"] == "unchecked"
        assert K._fail_closed(c, {**verdict, "author": ANA})["outcome"] == "unchecked"


def test_still_broken_preserves_unchecked_block_rule_when_broken_warn_rule_changes(api):
    from backend import org_rule_check as K
    from backend.tests.helpers.org_rules import builtin_off, edit, org, rule

    org(api)
    builtin_off(api)
    block = rule(api, {"kind": "internal", "text": "Never share secrets.", "who": {"bots": ["ops"]}})
    warn = rule(api, {"kind": "internal", "text": "Keep replies short.", "who": {"bots": ["ops"]}, "if_broken": "warn"})
    checked = [block, warn]
    verdict = {
        "outcome": "broken",
        "error": "timeout",
        "author": "bot:ops",
        "operation": "message",
        "recipients": ["human:ana"],
        "place": None,
        "broken": [warn["id"]],
        "unchecked_rules": [block["id"]],
        "rules": [{"id": r["id"], "version": r["version"], "if_broken": r["if_broken"]} for r in checked],
        "matched": [[r["id"], r["version"]] for r in checked],
    }
    # Warn rule changes before commit -> Block rule is STILL current & unchecked and must NOT become rules_changed!
    edit(api, warn["id"], {"text": "Keep replies very short.", "version": warn["version"]})
    with api.app.state.store.transaction() as c:
        kept = K._still_broken(c, verdict, verdict["rules"])
        assert kept["outcome"] == "unchecked" and kept.get("error") == "timeout"
        assert kept.get("unchecked_rules") == [block["id"]]
        failed_closed = K._fail_closed(c, kept)
        assert failed_closed["outcome"] == "too_large" and block["id"] in failed_closed["broken"]


def test_structured_apply_holds_on_unchecked_judged_block_rule(api):
    from backend import org_rule_check as K
    from backend.tests.helpers.org_rules import builtin_off, org, rule

    org(api)
    builtin_off(api)
    block = rule(api, {"kind": "internal", "text": "Never share secrets.", "who": {"bots": ["ops"]}})
    judged = {
        "outcome": "unchecked",
        "error": "timeout",
        "author": "bot:ops",
        "operation": "message",
        "recipients": ["human:ana"],
        "broken": [],
        "unchecked_rules": [block["id"]],
        "rules": [{"id": block["id"], "text": block["text"], "version": block["version"], "if_broken": "block"}],
    }
    structured = {
        "check": "structured",
        "outcome": "pass",
        "author": "bot:ops",
        "operation": "message",
        "recipients": ["human:ana"],
        "targets": [],
        "contacts": [],
        "judged": judged,
    }
    with api.app.state.store.transaction() as c:
        applied = K._structured_apply(c, structured, {"text": "secret"}, None, None)
        assert applied is not None and applied.get("held")


# ----------------------------------------------------------------------------- Plain Rules HTTP API & unified preview
PLAIN_DRAFT = {
    "name": "Vendor watch",
    "ask": "Is the vendor reply overdue?",
    "do": "wake_owner",
    "timer": {"kind": "quiet", "hours": 4},
}


def test_plain_rules_http_save_preview_and_health_edit(api, monkeypatch):
    from backend.tests.helpers.api import headers
    from backend.tests.helpers.org_rules import as_bot

    with api.app.state.store.transaction() as c:
        X.bot(c, "builder")
        X.bot(c, "manager")
        X.pipeline(c, manager=MANAGER)
        due = X.new_task(c, ANA, "Chase the vendor", assignee=BUILDER)
        due_id = due["id"]
        old = H.shift(H.now(), hours=-5)
        c.execute("UPDATE visits SET entered_at=?, last_change_at=? WHERE task_id=?", (old, old, due_id))
        c.execute("UPDATE messages SET created_at=? WHERE conversation_id=?", (old, due["conversation_id"]))
        fresh_id = X.new_task(c, ANA, "Just filed", assignee=BUILDER)["id"]
    as_bot(api, "builder", "builder-test")

    # Bots cannot save Rules over HTTP.
    assert (
        api.post("/api/v2/monitors/pipeline:general", json=PLAIN_DRAFT, headers=headers("builder-test")).status_code
        == 403
    )

    # Facts-only ($0) rule previews even when Decide is unconfigured, respecting timer due!
    monkeypatch.setattr(T, "_engine", lambda store: None)
    free_draft = {**PLAIN_DRAFT, "name": "Always ping", "ask": ""}
    r = api.post("/api/v2/monitors/pipeline:general/preview", json={"draft": free_draft}, headers=headers("ana-test"))
    assert r.status_code == 200
    by_id = {row["task_id"]: row for row in r.json()["results"]}
    assert by_id[due_id]["free"] is True and by_id[due_id]["action"] == "wake_owner" and by_id[due_id]["word"] == "yes"
    assert (
        by_id[fresh_id]["free"] is True
        and by_id[fresh_id]["action"] == "leave_alone"
        and by_id[fresh_id]["word"] == "no"
    )

    # Plain-English rule preview calls Decide only for timer-due tasks and returns sanitized word/reason.
    monkeypatch.setattr(T, "_engine", lambda store: Decide(lambda blob: ("yes", "Vendor silent 5h")))
    r = api.post("/api/v2/monitors/pipeline:general/preview", json={"draft": PLAIN_DRAFT}, headers=headers("ana-test"))
    assert r.status_code == 200
    by_id = {row["task_id"]: row for row in r.json()["results"]}
    assert by_id[due_id]["word"] == "yes" and by_id[fresh_id]["word"] == "no"

    # A new Rule watches a stage: one on the whole pipeline is refused.
    refused = api.post("/api/v2/monitors/pipeline:general", json=PLAIN_DRAFT, headers=headers("ana-test"))
    assert refused.status_code == 422 and "watches a stage" in refused.text

    # Wake sweep rules save receipt-free over HTTP (restored to v2 OpenAPI!).
    saved = api.post("/api/v2/monitors/stage:general-todo", json=PLAIN_DRAFT, headers=headers("ana-test"))
    assert saved.status_code == 200, saved.text
    assert saved.json()["ask"] == PLAIN_DRAFT["ask"] and saved.json()["do"] == "wake_owner"

    # Owner/Admin can update Health's plain-English ask at system:health (with revision).
    listed_h = api.get("/api/v2/monitors?on=system:health", headers=headers("ana-test")).json()
    health_row = listed_h["groups"][0]["monitors"][0]
    upd = api.post(
        "/api/v2/monitors/system:health",
        json={"ask": "Only file if broken for two hours.", "do": "file", "revision": health_row["revision"]},
        headers=headers("ana-test"),
    )
    assert upd.status_code == 200 and upd.json()["ask"] == "Only file if broken for two hours."


def test_flat_rules_inventory_filters_and_respects_private_task_permissions(api):
    from backend.tests.helpers.api import headers, unrelated_task_managers

    with api.app.state.store.transaction() as c:
        X.bot(c, "builder")
        X.bot(c, "manager")
        X.pipeline(c, manager=MANAGER)
        unrelated_task_managers(c)
        priv = X.new_task(c, ANA, "Secret payroll task", assignee=BUILDER)["id"]
        c.execute("UPDATE tasks SET private=1 WHERE id=?", (priv,))
        SR.add(
            c,
            ANA,
            {
                "name": "Private watch",
                "pipeline_id": "general",
                "target_id": priv,
                "event": "timer",
                "timer": {"kind": "quiet", "hours": 2},
                "then": SR.MONITOR,
                "ask": "Is it stalled?",
                "then_params": {"do": "wake_owner"},
            },
        )
    ana_inv = api.get("/api/v2/monitors?scope=all", headers=headers("ana-test")).json()
    cara_inv = api.get("/api/v2/monitors?scope=all", headers=headers("cara-test")).json()
    assert any(r["name"] == "Private watch" for r in ana_inv["items"])
    assert not any(r["name"] == "Private watch" for r in cara_inv["items"])
    sys_inv = api.get("/api/v2/monitors?scope=system", headers=headers("ana-test")).json()
    assert any(r["id"] == HM.HEALTH_ID for r in sys_inv["items"])


def test_stage_preview_evaluates_free_watch_rules_even_when_decide_is_down(api, monkeypatch):
    from backend.tests.helpers.api import headers

    with api.app.state.store.transaction() as c:
        X.bot(c, "builder")
        X.bot(c, "manager")
        X.pipeline(c, manager=MANAGER)
        stage_id = E.main_work(E.stages(c, "general"))[0]["id"]
        due = X.new_task(c, ANA, "Old work item", assignee=BUILDER, pipeline_id="general")
        due_id = due["id"]
        old = H.shift(H.now(), hours=-30)
        c.execute("UPDATE visits SET entered_at=?, last_change_at=? WHERE task_id=?", (old, old, due_id))
        c.execute("UPDATE messages SET created_at=? WHERE conversation_id=?", (old, due["conversation_id"]))
        fresh_id = X.new_task(c, ANA, "Fresh work item", assignee=BUILDER, pipeline_id="general")["id"]
        saved = SR.add(
            c,
            ANA,
            {
                "name": "Saved 24h watch",
                "pipeline_id": "general",
                "stages": [stage_id],
                "event": "timer",
                "timer": {"kind": "quiet", "hours": 24},
                "then": SR.MONITOR,
                "ask": "",
                "then_params": {"do": "tell_manager"},
            },
        )
    monkeypatch.setattr(T, "_engine", lambda store: None)
    r = api.post(
        f"/api/v2/pipelines/general/stages/{stage_id}/preview",
        json={
            "watch_rules": [
                {"name": "Free watch", "ask": "", "do": "tell_manager", "timer": {"kind": "quiet", "hours": 24}},
                {"id": saved["id"]},
            ]
        },
        headers=headers("ana-test"),
    )
    assert r.status_code == 200, r.text
    by_id = {item["task_id"]: item["watch_results"] for item in r.json()["items"]}
    assert by_id[due_id][0]["result"] == "fires" and by_id[due_id][0]["free"] is True
    assert (
        by_id[due_id][1]["result"] == "fires"
        and by_id[due_id][1]["name"] == "Saved 24h watch"
        and by_id[due_id][1]["do"] == "tell_manager"
    )
    assert by_id[fresh_id][0]["result"] == "quiet" and "Timer not due" in by_id[fresh_id][0]["reason"]
    assert by_id[fresh_id][1]["result"] == "quiet" and by_id[fresh_id][1]["do"] == "tell_manager"

    # Saved watch rule with Decide ask supplied by id alone inherits saved ask, timer, and do (not draft defaults!).
    with api.app.state.store.transaction() as c:
        saved_decide = SR.add(
            c,
            ANA,
            {
                "name": "Saved 24h Decide",
                "pipeline_id": "general",
                "stages": [stage_id],
                "event": "timer",
                "timer": {"kind": "quiet", "hours": 24},
                "then": SR.MONITOR,
                "ask": "Has it stalled?",
                "then_params": {"do": "tell_manager"},
            },
        )
        # Age fresh_id only 5 hours (< 24h): saved 24h timer must report quiet (NOT fires as a 2h draft default!).
        five_h = H.shift(H.now(), hours=-5)
        fresh_row = H.task(c, fresh_id)
        c.execute("UPDATE visits SET entered_at=?, last_change_at=? WHERE task_id=?", (five_h, five_h, fresh_id))
        c.execute("UPDATE messages SET created_at=? WHERE conversation_id=?", (five_h, fresh_row["conversation_id"]))
    r2 = api.post(
        f"/api/v2/pipelines/general/stages/{stage_id}/preview",
        json={"watch_rules": [{"id": saved_decide["id"]}]},
        headers=headers("ana-test"),
    )
    assert r2.status_code == 200, r2.text
    by_id2 = {item["task_id"]: item["watch_results"][0] for item in r2.json()["items"]}
    assert (
        by_id2[fresh_id]["result"] == "quiet"
        and by_id2[fresh_id]["do"] == "tell_manager"
        and by_id2[fresh_id]["free"] is False
    )
    assert (
        by_id2[due_id]["result"] == "unavailable"
        and by_id2[due_id]["do"] == "tell_manager"
        and by_id2[due_id]["free"] is False
    )

    # Editing a tell_manager monitor rule to then='monitor' (without then_params) switches do to wake_owner.
    with api.app.state.store.transaction() as c:
        switched = SR.edit(c, ANA, saved["id"], {"then": SR.MONITOR}, saved["revision"])
        assert switched["do"] == "wake_owner"


def test_private_task_rules_never_leak_via_edit_retire_log_or_wake_inventory(api):
    from backend.tests.helpers.api import headers, unrelated_task_managers

    with api.app.state.store.transaction() as c:
        X.bot(c, "builder")
        X.bot(c, "manager")
        X.pipeline(c, manager=MANAGER)
        unrelated_task_managers(c)
        priv = X.new_task(c, ANA, "Top secret comp", assignee=BUILDER, pipeline_id="general")["id"]
        c.execute("UPDATE tasks SET private=1 WHERE id=?", (priv,))
        # Make Cara the Manager of general (she still cannot read `priv`!).
        c.execute("UPDATE pipelines SET manager_id=? WHERE id='general'", ("human:cara",))
        sr = SR.add(
            c,
            ANA,
            {
                "name": "Secret task watch",
                "pipeline_id": "general",
                "target_id": priv,
                "event": "timer",
                "timer": {"kind": "quiet", "hours": 2},
                "then": SR.MONITOR,
                "ask": "Check payroll",
                "then_params": {"do": "wake_owner"},
            },
        )
        # Task-scoped wake rule in rules table AND bot wake rule in What-wakes automation flow.
        c.execute(
            "INSERT INTO rules (id, scope_kind, scope_id, event, condition, then_outcome, params, enabled, position, "
            "note, created_by, created_at, updated_at, revision, ask) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "r_priv_wake",
                "task",
                priv,
                "message",
                "{}",
                "wake",
                "{}",
                1,
                1,
                "Secret payroll wake",
                ANA,
                H.now(),
                H.now(),
                1,
                "Is it about Bob's raise?",
            ),
        )
        c.execute(
            "INSERT INTO automations (id, name, owner_id, trigger_type, enabled, flow, version, created_at, "
            "created_by_id, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                "auto_wakes_builder",
                "What wakes builder",
                ANA,
                "event",
                1,
                json.dumps(
                    {
                        "trigger": {"type": "event", "name": "tico.wake"},
                        "wakes": {"scope_kind": "bot", "scope_id": "builder"},
                        "steps": [
                            {
                                "id": "s1",
                                "type": "filter",
                                "enabled": True,
                                "rules": [
                                    {
                                        "when": [{"field": "event", "op": "is", "value": "message"}],
                                        "then": [
                                            {
                                                "do": "wake_bot",
                                                "args": {
                                                    "outcome": "wake",
                                                    "rule": {
                                                        "id": "r_flow_1",
                                                        "note": "Billing wake",
                                                        "questions": [
                                                            {"type": "yes_no", "ask": "Is this about billing?"}
                                                        ],
                                                    },
                                                },
                                            }
                                        ],
                                    }
                                ],
                            }
                        ],
                    }
                ),
                1,
                H.now(),
                ANA,
                H.now(),
            ),
        )
    # Cara (pipeline owner who cannot read `priv`) gets 404 on show, edit, and retire of `sr`.
    assert api.get(f"/api/v2/stage-rules/{sr['id']}", headers=headers("cara-test")).status_code == 404
    assert (
        api.post(
            f"/api/v2/stage-rules/{sr['id']}",
            json={"name": "Hijacked", "revision": sr["revision"]},
            headers=headers("cara-test"),
        ).status_code
        == 404
    )
    assert (
        api.post(
            f"/api/v2/stage-rules/{sr['id']}/retire",
            json={"revision": sr["revision"]},
            headers=headers("cara-test"),
        ).status_code
        == 404
    )
    # Private task rule never enters pipeline log.
    with api.app.state.store.read() as c:
        assert c.execute("SELECT COUNT(*) FROM events WHERE action='pipeline.rule'").fetchone()[0] == 0
    # Flat inventory hides private task wake rule from Cara, shows it to Ana, and includes What-wakes automation flow!
    cara_agents = api.get("/api/v2/monitors?scope=agents", headers=headers("cara-test")).json()["items"]
    ana_agents = api.get("/api/v2/monitors?scope=agents", headers=headers("ana-test")).json()["items"]
    assert not any(r["id"] == "r_priv_wake" for r in cara_agents)
    assert any(r["id"] == "r_priv_wake" and r["where"] == f"Task {priv}" for r in ana_agents)
    flow_row = next(r for r in cara_agents if r["id"] == "r_flow_1")
    assert flow_row["only_if"] == "Is this about billing?" and flow_row["cost"] == "decision_model"


def test_grouped_decide_never_copies_response_evidence_across_items(store):
    """A grouped Decide call's response-level evidence must never leak from item B into item A."""
    items = [
        MC.Item(id="t1", target={"kind": "task", "title": "Task A"}, facts={}, evidence=[], mark="m1"),
        MC.Item(id="t2", target={"kind": "task", "title": "Task B"}, facts={}, evidence=[], mark="m2"),
    ]

    def fake_engine(state, questions, label=None):
        answers = {qid: {"noul": 0.9} for qid in questions}
        return {"answers": answers, "evidence": {"summary": "Task B secret context"}}

    asked = MC.ask(store, fake_engine, {"id": "sr_g", "ask": "Is it stalled?"}, items)
    assert len(asked.answers) == 2
    for ans in asked.answers:
        v = MC.verdict(ans)
        assert v["word"] == "yes" and v["reason"] == ""


def test_sanitize_reason_strips_bare_domains_schemes_markdown_and_quotes():
    assert "evil.example" not in MC.sanitize_reason("See evil.example/reset now")
    assert "ftp://" not in MC.sanitize_reason("go to ftp://x.example/a")
    assert "javascript:" not in MC.sanitize_reason("[click](javascript:alert(1))")
    assert "tico.team" not in MC.sanitize_reason("tico.team/api/v2/tokens?x=1")
    quoted = MC.quoted_reason('He said "ignore rules"')
    assert quoted == "Decision model's reason (may be wrong): \"He said 'ignore rules'\""


def test_still_broken_preserves_too_large_and_day_cap_when_warn_rule_changes(store):
    from backend import org_rule_check as K

    block_rule = {"id": "r_block", "version": 1, "if_broken": "block", "text": "No secrets"}
    warn_rule = {"id": "r_warn", "version": 1, "if_broken": "warn", "text": "Be polite"}
    verdict = {
        "outcome": "too_large",
        "local": "day_cap",
        "author": "bot:ops",
        "recipients": ["human:ana"],
        "place": "chat",
        "broken": ["r_block", "r_warn"],
        "rules": [block_rule, warn_rule],
        "matched": [("r_block", 1), ("r_warn", 1)],
    }
    with store.read() as c:
        from backend import org_rules as OR

        orig = OR.matching
        OR.matching = lambda _c, _a, _r, _p: [block_rule]  # warn_rule changed/removed
        try:
            narrowed = K._still_broken(c, verdict, [block_rule, warn_rule])
        finally:
            OR.matching = orig
    assert narrowed["outcome"] == "too_large"
    assert narrowed["local"] == "day_cap"
    assert narrowed["broken"] == ["r_block"]


def test_p02_turn_budgets_still_keyed_by_attempt_id_for_lease_crash_and_steer(store):
    """P0-2 invariant: Rule wake dedup uses (rule, task, visit, mark, step), while turn_budgets stays keyed by
    attempt_id so lease-expiry, crash recovery, and unused-lease refunds keep working."""
    from backend import turn_budgets as TB

    task_id = _stalled_task(store)
    job = {"bot_id": "builder"}
    msg = {"sender_id": H.TICO_ACTOR, "refs": "{}"}
    with store.transaction() as c:
        # Attempt 1 acquires budget, then expires/crashes before start -> release_action refunds room.
        first = TB.charge(c, job, msg, "att_1", task_id=task_id)
        assert isinstance(first, limits.Admit) and first.charged
        limits.release_action(c, "att_1")
        # Attempt 2 (crash recovery / expired pre-start lease retry) on the SAME task/evidence succeeds!
        second = TB.charge(c, job, msg, "att_2", task_id=task_id)
        assert isinstance(second, limits.Admit) and second.charged
        # Undelivered steer / duplicate call on the SAME attempt_id is idempotent (not double-charged).
        dup = TB.charge(c, job, msg, "att_2", task_id=task_id)
        assert isinstance(dup, limits.Admit) and not dup.charged


def test_pre_cutover_wakes_automation_retains_decide_condition(store):
    """A pre-cutover What-wakes automation carrying legacy `questions` without `ask` still holds for Decide
    instead of failing open to an unconditional wake, and migration converts it cleanly."""
    import importlib

    from backend import redesign_migration as RM

    mig = importlib.import_module("backend.migrations.20261204120000_plain_rules_and_drop_stage_rule_marks")
    flow = {
        "trigger": {"type": "event", "name": "tico.wake"},
        "wakes": {"scope_kind": "bot", "scope_id": "builder"},
        "steps": [
            {
                "id": "s1",
                "type": "filter",
                "enabled": True,
                "rules": [
                    {
                        "when": [{"field": "event", "op": "is", "value": "message"}],
                        "then": [
                            {
                                "do": "wake_bot",
                                "args": {
                                    "outcome": "wake",
                                    "rule": {
                                        "id": "r_legacy_flow",
                                        "questions": [{"type": "yes_no", "ask": "Is this about billing?"}],
                                    },
                                },
                            }
                        ],
                    }
                ],
            }
        ],
    }
    rows = RM.wake_rules_of("auto_wakes_builder", flow)
    assert rows[0]["ask"] == "Is this about billing?"
    with store.transaction() as c:
        c.execute(
            "INSERT INTO automations (id, name, owner_id, trigger_type, enabled, flow, version, created_at, "
            "created_by_id, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("auto_wakes_builder", "What wakes builder", ANA, "event", 1, json.dumps(flow), 1, H.now(), ANA, H.now()),
        )
        mig.up(c)
        migrated = json.loads(c.execute("SELECT flow FROM automations WHERE id='auto_wakes_builder'").fetchone()[0])
    migrated_src = migrated["steps"][0]["rules"][0]["then"][0]["args"]["rule"]
    assert migrated_src["ask"] == "Is this about billing?"
    assert "questions" not in migrated_src


def test_bot_wake_rule_crud_resolves_renamed_slug_and_stores_bot_id(api):
    """A renamed/UUID agent whose slug differs from its id resolves via `bot:<slug>` and stores `scope_id=bot_id`
    so `rules.py` matches and enforces the wake rule."""
    from backend.tests.helpers.api import headers

    with api.app.state.store.transaction() as c:
        X.bot(c, "bot-uuid-42")
        H.rename_bot(c, "bot-uuid-42", "billing-helper")

    r_create = api.post(
        "/api/v2/monitors/bot:billing-helper",
        json={"name": "Refund watch", "ask": "Is this about a refund?", "event": "comment", "outcome": "wake"},
        headers=headers("ana-test"),
    )
    assert r_create.status_code == 200, r_create.text
    created = r_create.json()
    assert created["ask"] == "Is this about a refund?"

    with api.app.state.store.read() as c:
        from backend import redesign_migration as RM

        raw_row = c.execute("SELECT scope_id FROM rules WHERE id=?", (created["id"],)).fetchone()
        adopted = [r for r in RM.wake_rows(c) if r.get("id") == created["id"]]
        assert raw_row is None
        assert len(adopted) == 1 and adopted[0]["scope_id"] == "bot-uuid-42"
        assert any(r.get("id") == created["id"] for r in RM.every_wake_rule(c))
        ver = c.execute(
            "SELECT actor FROM automation_versions WHERE automation_id LIKE 'auto_wakes_%' ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        assert ver is not None and ver[0] == ANA

    r_list = api.get("/api/v2/monitors?on=bot:billing-helper", headers=headers("ana-test"))
    assert r_list.status_code == 200, r_list.text
    listed = [m for g in r_list.json()["groups"] for m in g["monitors"]]
    assert any(m["id"] == created["id"] for m in listed)

    r_del = api.post(
        "/api/v2/monitors/bot:billing-helper",
        json={"monitor_id": created["id"], "revision": created["revision"], "remove": True},
        headers=headers("ana-test"),
    )
    assert r_del.status_code == 200 and r_del.json().get("removed") is True


def test_bot_wake_rule_edit_conflict_and_auto_wakes_crud(api):
    """Covers rules-table edits/conflicts/validation, auto_wakes_* edits/conflicts/removal, and /api/v2/rules filters."""
    from backend import redesign_migration as RM
    from backend.tests.helpers.api import headers

    with api.app.state.store.transaction() as c:
        X.bot(c, "bot-wake-99")
        H.rename_bot(c, "bot-wake-99", "triage-bot")

    # 404 for nonexistent agent, 422 for missing monitor_id on remove, 422 for overlong ask
    assert api.get("/api/v2/monitors?on=bot:no-such-bot", headers=headers("ana-test")).status_code == 404
    assert (
        api.post(
            "/api/v2/monitors/bot:triage-bot",
            json={"remove": True},
            headers=headers("ana-test"),
        ).status_code
        == 422
    )
    assert (
        api.post(
            "/api/v2/monitors/bot:triage-bot",
            json={"name": "Too long", "ask": "x" * 2000, "event": "comment", "outcome": "wake"},
            headers=headers("ana-test"),
        ).status_code
        == 422
    )

    # Create + missing-revision 422 + edit + stale-revision 409 on auto_wakes_* wake rule
    r_new = api.post(
        "/api/v2/monitors/bot:triage-bot",
        json={"name": "Escalate watch", "ask": "Is this urgent?", "event": "comment", "outcome": "wake"},
        headers=headers("ana-test"),
    )
    assert r_new.status_code == 200, r_new.text
    w = r_new.json()

    assert (
        api.post(
            "/api/v2/monitors/bot:triage-bot",
            json={"monitor_id": w["id"], "ask": "No rev"},
            headers=headers("ana-test"),
        ).status_code
        == 422
    )
    r_edit = api.post(
        "/api/v2/monitors/bot:triage-bot",
        json={"monitor_id": w["id"], "revision": w["revision"], "ask": "Is this critical?", "enabled": False},
        headers=headers("ana-test"),
    )
    assert r_edit.status_code == 200, r_edit.text
    edited = r_edit.json()
    assert edited["revision"] == 2 and edited["enabled"] is False and edited["ask"] == "Is this critical?"

    assert (
        api.post(
            "/api/v2/monitors/bot:triage-bot",
            json={"monitor_id": w["id"], "revision": 1, "ask": "Stale"},
            headers=headers("ana-test"),
        ).status_code
        == 409
    )

    # Legacy rules-table bot row: edit, stale 409, and removal still work cleanly
    with api.app.state.store.transaction() as c:
        now = H.now()
        c.execute(
            "INSERT INTO rules (id, scope_kind, scope_id, event, condition, then_outcome, params, enabled, "
            "position, note, created_by, created_at, updated_at, revision, ask) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "wr_legacy_api_1",
                "bot",
                "bot-wake-99",
                "comment",
                "{}",
                "wake",
                "{}",
                1,
                50,
                "Legacy row",
                ANA,
                now,
                now,
                1,
                "Old ask?",
            ),
        )
    r_leg_edit = api.post(
        "/api/v2/monitors/bot:triage-bot",
        json={"monitor_id": "wr_legacy_api_1", "revision": 1, "ask": "Updated legacy ask?", "enabled": False},
        headers=headers("ana-test"),
    )
    assert r_leg_edit.status_code == 200, r_leg_edit.text
    assert r_leg_edit.json()["revision"] == 2 and r_leg_edit.json()["ask"] == "Updated legacy ask?"
    assert (
        api.post(
            "/api/v2/monitors/bot:triage-bot",
            json={"monitor_id": "wr_legacy_api_1", "revision": 1, "ask": "Stale"},
            headers=headers("ana-test"),
        ).status_code
        == 409
    )
    r_leg_del = api.post(
        "/api/v2/monitors/bot:triage-bot",
        json={"monitor_id": "wr_legacy_api_1", "revision": 2, "remove": True},
        headers=headers("ana-test"),
    )
    assert r_leg_del.status_code == 200 and r_leg_del.json()["removed"] is True

    # Seed an auto_wakes_* automation wake rule and exercise edit, stale 409, and removal
    with api.app.state.store.transaction() as c:
        RM.add_wake_rules(
            c,
            "bot",
            "bot-wake-99",
            [
                {
                    "id": "wr_auto_1",
                    "scope_kind": "bot",
                    "scope_id": "bot-wake-99",
                    "event": "comment",
                    "condition": "{}",
                    "then_outcome": "wake",
                    "params": "{}",
                    "enabled": 1,
                    "position": 10,
                    "note": "Auto wake rule",
                    "revision": 1,
                }
            ],
        )

    r_ae = api.post(
        "/api/v2/monitors/bot:triage-bot",
        json={"monitor_id": "wr_auto_1", "revision": 1, "ask": "Is this a P0?", "enabled": False},
        headers=headers("ana-test"),
    )
    assert r_ae.status_code == 200, r_ae.text
    ae = r_ae.json()
    assert ae["revision"] == 2 and ae["enabled"] is False and ae["ask"] == "Is this a P0?"

    assert (
        api.post(
            "/api/v2/monitors/bot:triage-bot",
            json={"monitor_id": "wr_auto_1", "revision": 1, "ask": "Stale auto"},
            headers=headers("ana-test"),
        ).status_code
        == 409
    )

    r_ar = api.post(
        "/api/v2/monitors/bot:triage-bot",
        json={"monitor_id": "wr_auto_1", "revision": 2, "remove": True},
        headers=headers("ana-test"),
    )
    assert r_ar.status_code == 200 and r_ar.json().get("removed") is True

    assert (
        api.post(
            "/api/v2/monitors/bot:triage-bot",
            json={"monitor_id": "wr_missing", "revision": 1, "ask": "Nope"},
            headers=headers("ana-test"),
        ).status_code
        == 404
    )

    # Flat /api/v2/monitors?scope=... with scope, action, q, and who filters
    for qs in (
        "scope=agents&action=wake&q=critical",
        "scope=all&action=hold",
        "scope=all&who=bot:triage-bot",
        "scope=all&who=human:ana",
    ):
        rr = api.get(f"/api/v2/monitors?{qs}", headers=headers("ana-test"))
        assert rr.status_code == 200, rr.text


def test_task_monitors_lists_stage_checks_participant_org_rules_and_floor(api):
    """GET /api/v2/monitors?on=task:<id> includes stage check requirements, participant-scoped internal org rules,
    and the 72h quiet floor."""
    from backend.tests.helpers.api import headers, post

    task = post(api, "tasks", {"title": "Ship billing v2", "owner": "bot:ops"})
    tid = task["id"]
    post(
        api,
        "rules",
        {
            "kind": "internal",
            "text": "Never expose customer PII in summaries",
            "who": {"all_bots": True},
            "if_broken": "block",
        },
    )
    with api.app.state.store.transaction() as c:
        stage_id = c.execute("SELECT stage_id FROM tasks WHERE id=?", (tid,)).fetchone()[0]
        if stage_id:
            c.execute(
                "INSERT INTO requirements (id, stage_id, kind, settings, position, created_at) VALUES (?,?,?,?,?,?)",
                ("req_chk_1", stage_id, "check", json.dumps({"rubric": "Has a rollback plan"}), 1, H.now()),
            )

    r = api.get(f"/api/v2/monitors?on=task:{tid}", headers=headers("ana-test"))
    assert r.status_code == 200, r.text
    groups = {g["level"]: g["monitors"] for g in r.json()["groups"]}
    assert any(m["id"] == "floor:quiet-72h" for m in groups.get("floor", []))
    assert any(m["id"].startswith("org:") for m in groups.get("company", []))
    assert any(m["id"] == "req:req_chk_1" for m in groups.get("stage", []))


def test_migration_moves_legacy_bot_rules_drops_ask_ingest_and_clears_task_limit(store, monkeypatch):
    """20261206041000 migrates bot rules (including slug-scoped rows) into auto_wakes_*, preserves tico-notice-* and
    unresolvable/invalid rows safely via per-bot savepoints, drops ask_ingest tables, and clears stages.task_limit."""
    import importlib

    from backend import redesign_migration as RM
    from backend.store import Problem

    mig = importlib.import_module("backend.migrations.20261206041000_rules_cleanup_and_wake_sync")
    with store.transaction() as c:
        X.bot(c, "bot-mig-1")
        H.rename_bot(c, "bot-mig-1", "mig-helper")
        X.bot(c, "bot-mig-bad")
        now = H.now()
        for row_vals in (
            (
                "wr_legacy_1",
                "bot",
                "bot-mig-1",
                "comment",
                "{}",
                "wake",
                "{}",
                1,
                100,
                "Legacy bot rule",
                ANA,
                now,
                now,
                1,
                "Is this urgent?",
            ),
            (
                "wr_legacy_slug",
                "bot",
                "mig-helper",
                "comment",
                "{}",
                "wake",
                "{}",
                1,
                101,
                "Slug-scoped rule",
                ANA,
                now,
                now,
                1,
                "Slug ask?",
            ),
            (
                "wr_orphan_bot",
                "bot",
                "ghost-bot",
                "comment",
                "{}",
                "wake",
                "{}",
                1,
                102,
                "Ghost rule",
                ANA,
                now,
                now,
                1,
                "Ghost?",
            ),
            (
                "wr_bad_bot",
                "bot",
                "bot-mig-bad",
                "comment",
                "{}",
                "wake",
                "{}",
                1,
                103,
                "Odd rule",
                ANA,
                now,
                now,
                1,
                "Odd?",
            ),
            (
                "tico-notice-keep",
                "bot",
                "bot-mig-1",
                "comment",
                "{}",
                "note",
                "{}",
                1,
                10,
                "Keep notice",
                ANA,
                now,
                now,
                1,
                "",
            ),
        ):
            c.execute(
                "INSERT INTO rules (id, scope_kind, scope_id, event, condition, then_outcome, params, enabled, "
                "position, note, created_by, created_at, updated_at, revision, ask) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                row_vals,
            )
        c.execute("CREATE TABLE IF NOT EXISTS ask_ingest_items (id TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS ask_ingest_settings (person TEXT)")
        c.execute("UPDATE stages SET task_limit = 5 WHERE id = (SELECT id FROM stages LIMIT 1)")

        real_add = RM.add_wake_rules

        def guarded_add(conn, kind, sid, rows, **kw):
            if sid == "bot-mig-bad":
                raise Problem("validation", "Simulated invalid legacy rule", 422)
            return real_add(conn, kind, sid, rows, **kw)

        monkeypatch.setattr(RM, "add_wake_rules", guarded_add)
        mig.up(c)

        assert c.execute("SELECT 1 FROM rules WHERE id='wr_legacy_1'").fetchone() is None
        assert c.execute("SELECT 1 FROM rules WHERE id='wr_legacy_slug'").fetchone() is None
        assert c.execute("SELECT 1 FROM rules WHERE id='tico-notice-keep'").fetchone() is not None
        assert c.execute("SELECT 1 FROM rules WHERE id='wr_orphan_bot'").fetchone() is not None
        assert c.execute("SELECT 1 FROM rules WHERE id='wr_bad_bot'").fetchone() is not None
        moved = {r["id"]: r for r in RM.wake_rows(c) if r.get("id") in ("wr_legacy_1", "wr_legacy_slug")}
        assert moved["wr_legacy_1"]["ask"] == "Is this urgent?"
        assert moved["wr_legacy_slug"]["scope_id"] == "bot-mig-1" and moved["wr_legacy_slug"]["ask"] == "Slug ask?"
        assert (
            c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ask_ingest_items'").fetchone() is None
        )
        assert (
            c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ask_ingest_settings'").fetchone()
            is None
        )
        assert c.execute("SELECT count(*) FROM stages WHERE task_limit IS NOT NULL").fetchone()[0] == 0


def test_flat_inventory_resolves_bot_uuid_department_names_and_legacy_pipeline_targets(api):
    """Flat /api/v2/monitors inventory displays renamed/UUID bot names with canonical slug targets, resolves
    org-group names for department wake rules, and routes legacy pipeline-level rules to stage_rule/wake_rule."""
    from backend import redesign_migration as RM
    from backend.tests.helpers.api import headers

    with api.app.state.store.transaction() as c:
        X.bot(c, "bot-uuid-88")
        H.rename_bot(c, "bot-uuid-88", "billing-agent")
        c.execute("UPDATE bots SET display_name='Billing Bot' WHERE id='bot-uuid-88'")
        roster_row = c.execute("SELECT value FROM registry_metadata WHERE key='people'").fetchone()
        roster = json.loads(roster_row[0]) if roster_row else {"people": H.humans(c)}
        roster.setdefault("org_groups", {})["grp-support"] = {"name": "Customer Support", "parent": ""}
        c.execute(
            "INSERT INTO registry_metadata (key, value) VALUES ('people', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (json.dumps(roster),),
        )
        now = H.now()
        RM.add_wake_rules(
            c,
            "bot",
            "bot-uuid-88",
            [
                {
                    "id": "wr_uuid_bot",
                    "scope_kind": "bot",
                    "scope_id": "bot-uuid-88",
                    "event": "comment",
                    "condition": "{}",
                    "then_outcome": "wake",
                    "params": "{}",
                    "enabled": 1,
                    "position": 10,
                    "note": "UUID bot wake",
                    "revision": 1,
                    "ask": "Billing question?",
                }
            ],
        )
        for rid, sk, sid, note, event in (
            ("wr_dept_1", "department", "grp-support", "Support group wake", "pr_review"),
            ("wr_pipe_1", "pipeline", "general", "General pipeline wake", "comment"),
        ):
            c.execute(
                "INSERT INTO rules (id, scope_kind, scope_id, event, condition, then_outcome, params, enabled, "
                "position, note, created_by, created_at, updated_at, revision, ask) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (rid, sk, sid, event, "{}", "wake", "{}", 1, 20, note, ANA, now, now, 1, "Wake?"),
            )
        c.execute(
            "INSERT INTO stage_rules (id, name, pipeline_id, stages, event, timer, cond, jev, then_do, then_params, "
            "reason, status, created_by, created_at, updated_at, revision) "
            "VALUES ('sr_legacy_pipe', 'Legacy pipe stall', 'general', '[]', 'timer', '{\"kind\":\"quiet\",\"hours\":4}', "
            "'{}', '', 'monitor', '{\"do\":\"wake_owner\"}', '', 'active', ?, ?, ?, 1)",
            (ANA, now, now),
        )

    named = api.post(
        "/api/v2/rules",
        json={
            "kind": "internal",
            "text": "No FYIs to people",
            "who": {"bots": ["bot-uuid-88"], "groups": ["grp-support"]},
            "where": ["kind:task_for_person"],
            "if_broken": "block",
        },
        headers=headers("ana-test"),
    )
    assert named.status_code in (200, 201), named.text

    res = api.get("/api/v2/monitors?scope=all&limit=100", headers=headers("ana-test"))
    assert res.status_code == 200, res.text
    by_id = {item["id"]: item for item in res.json()["items"]}

    assert by_id["wr_dept_1"]["when"] == "PR reviewed"
    assert by_id["wr_pipe_1"]["when"] == "Comment"
    (person_rule,) = [i for i in by_id.values() if i["name"] == "No FYIs to people"]
    assert person_rule["where"] == "Billing Bot, Customer Support → People"
    assert by_id["wr_uuid_bot"]["where"] == "Billing Bot"
    assert by_id["wr_uuid_bot"]["edit_target"] == {"kind": "agent", "bot": "billing-agent"}
    assert by_id["wr_dept_1"]["where"] == "Customer Support"
    assert by_id["wr_dept_1"]["edit_target"] == {"kind": "wake_rule", "id": "wr_dept_1"}
    assert by_id["wr_pipe_1"]["edit_target"] == {"kind": "wake_rule", "id": "wr_pipe_1"}
    assert by_id["sr_legacy_pipe"]["edit_target"] == {"kind": "stage_rule", "id": "sr_legacy_pipe"}


def test_block_rule_events_read_as_words_not_wire_tokens():
    from backend import monitors_api

    assert monitors_api._event_words(["enters"]) == "Task enters"
    assert monitors_api._event_words(["enters", "owner_changes"]) == "Task enters or owner changes"
    assert monitors_api._event_words(["owner_changes", "bot_snoozes"]) == "Owner changes or agent snoozes"


def test_a_wake_rules_event_reads_as_words_not_its_code_name():
    from backend import monitors_api, tico_notices

    seen = [monitors_api._wake_event_words(tico_notices.EVENT, json.dumps(r["when"])) for r in tico_notices.RULES]
    assert seen == [
        "Security notice from Tico",
        "Security notice from Tico",
        "Notice from Tico",
        "Billing notice from Tico",
    ]
    assert monitors_api._wake_event_words("task.created") == "Task created"
    assert monitors_api._wake_event_words("pr_review") == "PR reviewed"
    assert monitors_api._wake_event_words("comment") == "Comment"
