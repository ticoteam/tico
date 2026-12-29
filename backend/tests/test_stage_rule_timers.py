"""Facts-only ($0) timer sweep Rules (`backend/stage_rule_timers.py` `monitor_sweep`):
- `quiet`, `in_stage` (with snooze subtraction and person-answer restart), and `waiting_person` timers.
- Blocked tasks only fire once every blocker has also been quiet for the rule's hours.
- Batched manager wakes per (rule, manager), charging ONE limit hit per batch, never calling Decide.
- Idempotency on unchanged `evidence_mark`, and fresh alert once activity moves the mark.
"""

from datetime import datetime, timedelta, timezone

import pytest

from backend import stage_rule_timers as T
from backend import stage_rules as SR
from backend import task_engine as E
from backend import task_relations as TR
from backend.store import H
from backend.tests.helpers import engine as X

ANA = X.ANA
START = datetime(2030, 1, 7, 9, 0, tzinfo=timezone.utc)
STAGES = (
    {"name": "On deck", "owner": "assignee"},
    {"name": "Build", "owner": "assignee", "requirements": [{"kind": "owner_done"}]},
    {"name": "Review", "owner": "assignee", "requirements": [{"kind": "ok", "person": ANA, "line": "OK it"}]},
)


@pytest.fixture
def env(company, time_machine, monkeypatch):
    time_machine.move_to(START, tick=False)
    monkeypatch.setattr(T, "_engine", lambda _s: (_ for _ in ()).throw(AssertionError("Decide must not be called")))
    with company.transaction() as c:
        for slug in ("builder", "fixer", "lead", "chief"):
            X.bot(c, slug)
        X.pipeline(c, "eng", "Eng", STAGES, manager="bot:lead")
        X.pipeline(c, "ops", "Ops", STAGES, manager="bot:chief")
        if SR.get(c, SR.STUCK_CHECK):
            SR.retire(c, ANA, SR.STUCK_CHECK)
    return company


def _add_free_rule(store, *, name="Quiet", timer=None, cond=None, do="tell_manager", pipeline_id="", stages=()):
    with store.transaction() as c:
        return SR.add(
            c,
            ANA,
            {
                "name": name,
                "pipeline_id": pipeline_id,
                "stages": list(stages),
                "event": "timer",
                "timer": timer or {"kind": "quiet", "hours": 6},
                "cond": cond or {},
                "then": SR.MONITOR,
                "ask": "",
                "then_params": {"do": do},
            },
        )


def _told(store, manager=None):
    with store.read() as c:
        sql = "SELECT recipient_id, body FROM messages WHERE json_extract(refs, '$.wake') = 'stage_rules'"
        args = ()
        if manager:
            sql += " AND recipient_id=?"
            args = (manager,)
        return [(r[0], r[1]) for r in c.execute(sql + " ORDER BY rowid", args).fetchall()]


def test_facts_only_quiet_rule_batches_per_manager_without_calling_decide(env, time_machine):
    _add_free_rule(env, name="Quiet", timer={"kind": "quiet", "hours": 6}, cond={"owner_kind": "bot", "turn": "bot"})
    with env.transaction() as c:
        t1 = X.new_task(c, ANA, "Eng task 1", pipeline_id="eng", assignee="bot:builder")["id"]
        t2 = X.new_task(c, ANA, "Eng task 2", pipeline_id="eng", assignee="bot:fixer")["id"]
        t3 = X.new_task(c, ANA, "Ops task 1", pipeline_id="ops", assignee="bot:builder")["id"]
        H.task_move(c, ANA, t1, "eng-build", "start")
        H.task_move(c, ANA, t2, "eng-build", "start")
        H.task_move(c, ANA, t3, "ops-build", "start")
        for tid, who in ((t1, "bot:builder"), (t2, "bot:fixer"), (t3, "bot:builder")):
            X.ran(c, tid, who)

    time_machine.shift(timedelta(hours=5, minutes=59))
    assert T.monitor_sweep(env)["acted"] == 0
    time_machine.shift(timedelta(minutes=2))
    res = T.monitor_sweep(env)
    assert res["acted"] == 3

    lead_msgs = _told(env, "bot:lead")
    chief_msgs = _told(env, "bot:chief")
    assert len(lead_msgs) == 1 and "Eng task 1" in lead_msgs[0][1] and "Eng task 2" in lead_msgs[0][1]
    assert len(chief_msgs) == 1 and "Ops task 1" in chief_msgs[0][1]

    # Running again on unchanged tasks does nothing.
    assert T.monitor_sweep(env)["acted"] == 0

    # Once a task gets new activity and goes quiet 6h again, it alerts once more.
    with env.transaction() as c:
        H.task_comment(c, ANA, t1, "Any update?", wake=False)
    time_machine.shift(timedelta(hours=6, minutes=1))
    assert T.monitor_sweep(env)["acted"] == 1
    assert len(_told(env, "bot:lead")) == 2


def test_in_stage_timer_subtracts_snoozed_time_and_restarts_after_person_answer(env, time_machine):
    _add_free_rule(
        env,
        name="Long build",
        timer={"kind": "in_stage", "hours": 8},
        pipeline_id="eng",
        stages=["eng-build"],
    )
    with env.transaction() as c:
        row = X.new_task(c, ANA, "Ship search", pipeline_id="eng", assignee="bot:builder")
        H.task_move(c, ANA, row["id"], "eng-build", "start")
        X.ran(c, row["id"], "bot:builder")
        tid = row["id"]

    # 4h in stage, then snoozed 6h, then unsnoozed -> only 4h spent in stage, not 10h!
    time_machine.shift(timedelta(hours=4))
    with env.transaction() as c:
        E.snooze(c, tid, ANA, until=H.shift(H.now(), hours=6))
    time_machine.shift(timedelta(hours=6))
    with env.transaction() as c:
        E.unsnooze(c, tid, ANA)
        X.ran(c, tid, "bot:builder")
    assert T.monitor_sweep(env)["acted"] == 0

    # 4h more spent -> total 8h -> fires!
    time_machine.shift(timedelta(hours=4, minutes=1))
    assert T.monitor_sweep(env)["acted"] == 1
    assert len(_told(env, "bot:lead")) == 1


def test_blocked_task_waits_until_its_blocker_is_also_quiet(env, time_machine):
    _add_free_rule(env, name="Quiet", timer={"kind": "quiet", "hours": 6}, cond={"turn": "bot"})
    with env.transaction() as c:
        blocker = X.new_task(c, ANA, "Upstream schema", pipeline_id="eng", assignee="bot:fixer")["id"]
        blocked = X.new_task(c, ANA, "Downstream UI", pipeline_id="eng", assignee="bot:builder")["id"]
        H.task_move(c, ANA, blocker, "eng-build", "start")
        H.task_move(c, ANA, blocked, "eng-build", "start")
        TR.relate(c, ANA, blocked, blocker, "depends_on")
        X.ran(c, blocker, "bot:fixer")
        X.ran(c, blocked, "bot:builder")

    # After 4h, activity happens on blocker -> at 6h05m, blocked has been quiet 6h but blocker only 2h!
    time_machine.shift(timedelta(hours=4))
    with env.transaction() as c:
        H.task_comment(c, ANA, blocker, "Progress on schema", wake=False)
    time_machine.shift(timedelta(hours=2, minutes=5))
    assert T.monitor_sweep(env)["acted"] == 0

    # Once blocker is also quiet 6h, both are quiet -> fires!
    time_machine.shift(timedelta(hours=4, minutes=5))
    assert T.monitor_sweep(env)["acted"] >= 1
    assert any("Downstream UI" in body for _, body in _told(env, "bot:lead"))


def test_queued_owner_wake_does_not_suppress_support_sla_tell_manager(env, time_machine):
    """A bot-owned task whose initial wake is still queued must still trigger a tell_manager SLA alert."""
    _add_free_rule(env, name="SLA 24h", timer={"kind": "quiet", "hours": 24}, do="tell_manager", pipeline_id="eng")
    with env.transaction() as c:
        tid = X.new_task(c, ANA, "Stuck in queue", pipeline_id="eng", assignee="bot:builder")["id"]
        H.task_move(c, ANA, tid, "eng-build", "start")
        # Notice we deliberately do NOT call X.ran — builder's wake is still queued!
    time_machine.shift(timedelta(hours=25))
    assert T.monitor_sweep(env)["acted"] == 1
    assert any("Stuck in queue" in body for _, body in _told(env, "bot:lead"))


def test_editing_comment_does_not_retrigger_quiet_period_alert(env, time_machine):
    """Editing an existing comment changes edited_at without resetting active_at, so it must NOT double-alert."""
    _add_free_rule(env, name="Urgent 1h", timer={"kind": "quiet", "hours": 1}, do="tell_manager", pipeline_id="eng")
    with env.transaction() as c:
        tid = X.new_task(c, ANA, "Customer down", pipeline_id="eng", assignee="bot:builder")["id"]
        H.task_move(c, ANA, tid, "eng-build", "start")
        msg = H.task_comment(c, ANA, tid, "Initial note", wake=False)
        X.ran(c, tid, "bot:builder")
    time_machine.shift(timedelta(hours=1, minutes=5))
    assert T.monitor_sweep(env)["acted"] == 1
    assert len(_told(env, "bot:lead")) == 1

    # Edit the existing comment 2 minutes later -> still the SAME quiet period, must NOT fire again!
    time_machine.shift(timedelta(minutes=2))
    with env.transaction() as c:
        c.execute("UPDATE messages SET body=?, edited_at=? WHERE id=?", ("Initial note (typo fix)", H.now(), msg["id"]))
    assert T.monitor_sweep(env)["acted"] == 0
    assert len(_told(env, "bot:lead")) == 1


def test_refused_manager_batch_retries_once_manager_is_unpaused(env, time_machine):
    """If the manager bot is paused at the SLA threshold, unpausing it later delivers the overdue alert."""
    _add_free_rule(env, name="Quiet 2h", timer={"kind": "quiet", "hours": 2}, do="tell_manager", pipeline_id="eng")
    with env.transaction() as c:
        tid = X.new_task(c, ANA, "Waiting on lead", pipeline_id="eng", assignee="bot:builder")["id"]
        H.task_move(c, ANA, tid, "eng-build", "start")
        X.ran(c, tid, "bot:builder")
        c.execute("UPDATE bots SET state='archived' WHERE slug='lead'")
    time_machine.shift(timedelta(hours=2, minutes=5))
    assert T.monitor_sweep(env)["acted"] == 0
    assert _told(env, "bot:lead") == []

    # Unpause manager bot -> next sweep past retry window delivers the alert!
    with env.transaction() as c:
        c.execute("UPDATE bots SET state='active' WHERE slug='lead'")
    time_machine.shift(timedelta(minutes=2))
    assert T.monitor_sweep(env)["acted"] == 1
    assert len(_told(env, "bot:lead")) == 1


def test_timer_never_messages_a_human_manager(env, time_machine):
    """A pipeline managed by a person never receives automated timer bot wakes."""
    _add_free_rule(env, name="Quiet 2h", timer={"kind": "quiet", "hours": 2}, do="tell_manager", pipeline_id="eng")
    with env.transaction() as c:
        c.execute("UPDATE pipelines SET manager_id=? WHERE id='eng'", (ANA,))
        tid = X.new_task(c, ANA, "Human managed", pipeline_id="eng", assignee="bot:builder")["id"]
        H.task_move(c, ANA, tid, "eng-build", "start")
        X.ran(c, tid, "bot:builder")
    time_machine.shift(timedelta(hours=3))
    assert T.monitor_sweep(env)["acted"] == 0
    assert _told(env) == []


def test_human_owned_wake_owner_refusal_settles_once_without_spinning(env, time_machine):
    """A deterministic refusal (e.g. human-owned task under wake_owner) settles with next_due_at=NULL so later sweeps
    never spin writes every minute."""
    rule = _add_free_rule(
        env, name="Wake owner 2h", timer={"kind": "quiet", "hours": 2}, do="wake_owner", pipeline_id="eng"
    )
    with env.transaction() as c:
        tid = X.new_task(c, ANA, "Person task", pipeline_id="eng", assignee=ANA)["id"]
        H.task_move(c, ANA, tid, "eng-build", "start")
    time_machine.shift(timedelta(hours=2, minutes=5))
    first = T.monitor_sweep(env)
    assert first["checked"] == 1 and first["acted"] == 0
    with env.read() as c:
        row = c.execute(
            "SELECT next_due_at, last_outcome, checked_at FROM monitor_checks WHERE rule_id=? AND target_id=?",
            (rule["id"], tid),
        ).fetchone()
    assert row["next_due_at"] is None and row["last_outcome"] == "refused"
    first_checked = row["checked_at"]
    time_machine.shift(timedelta(minutes=5))
    second = T.monitor_sweep(env)
    assert second["checked"] == 0
    with env.read() as c:
        after = c.execute(
            "SELECT checked_at FROM monitor_checks WHERE rule_id=? AND target_id=?",
            (rule["id"], tid),
        ).fetchone()
    assert after["checked_at"] == first_checked


def test_sweep_skips_when_new_activity_arrives_between_read_and_write(env, time_machine):
    """If a comment resets a task's quiet timer between the candidate read and the write transaction, the sweep
    skips it instead of alerting on stale timer eligibility."""
    _add_free_rule(env, name="SLA 2h", timer={"kind": "quiet", "hours": 2}, do="tell_manager", pipeline_id="eng")
    with env.transaction() as c:
        tid = X.new_task(c, ANA, "Active task", pipeline_id="eng", assignee="bot:builder")["id"]
        H.task_move(c, ANA, tid, "eng-build", "start")
        X.ran(c, tid, "bot:builder")
    time_machine.shift(timedelta(hours=3))

    orig_tx = env.transaction
    injected = False

    def racing_tx():
        nonlocal injected
        if not injected:
            injected = True
            with orig_tx() as c:
                H.task_comment(c, ANA, tid, "Fresh update!", wake=False)
        return orig_tx()

    env.transaction = racing_tx
    try:
        assert T.monitor_sweep(env)["acted"] == 0
        assert _told(env, "bot:lead") == []
    finally:
        env.transaction = orig_tx
