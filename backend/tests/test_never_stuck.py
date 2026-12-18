"""The never-stuck check (backend/never_stuck.py, docs/dev/pipelines-v3.md "The never-stuck check").

Synthetic rows only (backend/tests/helpers/engine.py): the fictional company's person, three bots on one computer, a
General pipeline whose stage expects a bot to take a day, and a clock the test moves.
"""

import contextlib
from datetime import datetime, timedelta, timezone
import json

import pytest

from backend import answers as A
from backend import never_stuck as NS
from backend import person_asks
from backend import task_engine as E
from backend import task_wakes
from backend import waiting_on as W
from backend.store import H
from backend.tests.helpers import engine as X

ANA = X.ANA
BUILDER, MANAGER, REVIEWER = "bot:builder", "bot:manager", "bot:reviewer"
START = datetime(2030, 1, 7, 9, 0, tzinfo=timezone.utc)


def _asked(c, task_id):
    """(person asked, the bot asking) of each open comment on the task's chat that asks a person (person_asks.mention)."""
    rows = c.execute(
        "SELECT m.id, json_extract(m.refs, '$.asks'), m.sender_id FROM messages m JOIN tasks t "
        "ON t.conversation_id = m.conversation_id WHERE t.id=? AND json_valid(m.refs) "
        "AND json_extract(m.refs, '$.asks') IS NOT NULL ORDER BY m.rowid",
        (task_id,),
    ).fetchall()
    return [(r[1], r[2]) for r in rows if person_asks.open_mention(c, r[0])]


@pytest.fixture
def c(company, time_machine):
    time_machine.move_to(START, tick=False)
    with company.transaction() as conn:
        yield conn


@pytest.fixture
def general(c):
    for slug in ("builder", "reviewer", "manager"):
        X.bot(c, slug)
    return X.pipeline(c, manager=MANAGER)


@pytest.fixture
def later(c, time_machine):
    """Move the clock on and run one pass. The seven rules hold after every pass. Returns what the pass did, without
    the zeros."""

    def step(**delta):
        time_machine.shift(timedelta(**delta))
        done = NS.check(c)
        assert NS.rules_hold(c) == []
        return {key: n for key, n in done.items() if n}

    return step


def _visit(c, task_id):
    return dict(H._one(c, "SELECT * FROM visits WHERE task_id=? AND left_at IS NULL", (task_id,)))


def _settled(c):
    """Every wake so far has had its run, which ended: what is left queued is what a test adds. A run that never started
    is no run, so each wake gets one that did."""
    rows = c.execute(
        "SELECT DISTINCT substr(m.wake_key, 1, instr(m.wake_key, ':') - 1), j.bot_id FROM jobs j "
        "JOIN messages m ON m.id = j.message_id WHERE j.state='queued' AND m.wake_key IS NOT NULL"
    ).fetchall()
    for task_id, bot in rows:
        X.ran(c, task_id, H.bot_actor(bot))
    X.settled(c)


def _states(c, task_id):
    return [(wait.state, wait.who) for wait in W.waiting_on(c, task_id)]


def _queued(c, task_id):
    """Who has a wake for the task that no run has taken yet."""
    rows = c.execute(
        "SELECT j.bot_id FROM jobs j JOIN messages m ON m.id = j.message_id WHERE j.state='queued' AND m.wake_key LIKE ?",
        (task_id + ":%",),
    ).fetchall()
    return sorted(H.bot_actor(row[0]) for row in rows)


def _said(c, task_id, actor):
    """The first line of each wake a bot got for a task, oldest first."""
    rows = c.execute(
        "SELECT body FROM messages WHERE wake_key LIKE ? AND recipient_id=? ORDER BY created_at, rowid",
        (task_id + ":%", actor),
    ).fetchall()
    return [str(row[0]).split("\n")[0] for row in rows]


def test_a_bot_that_stops_early_is_left_to_its_monitors_and_the_quiet_floor_wakes_manager_bot_after_three_days(
    c, general, later
):
    """The pass counts no tries and climbs no ladder: a run that finished is the bot's word on where the task stands, and
    whether a stalled task needs its owner woken, its manager told or a person asked is its Monitors' to judge (the
    Stuck check). Under them is the Quiet floor: 72 hours with no activity and no Monitor action escalates once a week
    to a usable manager bot first (never pinging the human when a bot manager can take it)."""
    task_id = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)["id"]
    assert later(minutes=30) == {}  # its first wake still waits for a run: nothing more is sent
    X.ran(c, task_id, BUILDER)  # the run ended and nothing changed
    assert later(minutes=15) == {} and later(hours=6) == {} and later(days=2) == {}
    assert _said(c, task_id, BUILDER) == _said(c, task_id, BUILDER)[:1]  # its start only
    assert X.wakes(c, task_id, MANAGER) == []
    assert later(hours=17, minutes=14) == {} and _asked(c, task_id) == []
    assert later(minutes=1) == {"flagged": 1}  # 72 hours from its start: a run is no activity
    assert _asked(c, task_id) == []  # human was not pinged while a manager bot is available
    assert _queued(c, task_id) == [MANAGER] and len(X.wakes(c, task_id, MANAGER)) == 1
    [mgr_msg] = [
        r[0]
        for r in c.execute(
            "SELECT m.id FROM messages m JOIN jobs j ON j.message_id=m.id "
            "WHERE m.wake_key LIKE ? AND j.bot_id='manager' AND j.state='queued'",
            (f"{task_id}:%:quiet:%",),
        ).fetchall()
    ]
    assert task_wakes.may_start(c, mgr_msg) is True
    assert later(days=1) == {}  # same week: once
    # The manager bot runs and leaves the task untouched: it stays where it is, and no person is ever asked.
    X.ran(c, task_id, MANAGER)
    assert later(days=7) == {} and later(days=30) == {}
    assert _asked(c, task_id) == [] and _queued(c, task_id) == []


def test_quiet_floor_prefers_direct_org_chart_bot_manager_over_pipeline_manager(c, general, later):
    c.execute("UPDATE bot_config SET reports_to='reviewer' WHERE bot='builder'")
    task_id = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)["id"]
    X.ran(c, task_id, BUILDER)
    assert later(days=3, minutes=1) == {"flagged": 1}
    assert _asked(c, task_id) == []
    assert _queued(c, task_id) == [REVIEWER]
    # Real claim-time check: task_wakes.may_start admits the quiet-floor manager wake (not canceled as no_turn).
    [wake_msg] = [
        r[0]
        for r in c.execute(
            "SELECT m.id FROM messages m JOIN jobs j ON j.message_id=m.id "
            "WHERE m.wake_key LIKE ? AND j.bot_id='reviewer' AND j.state='queued'",
            (f"{task_id}:%:quiet:%",),
        ).fetchall()
    ]
    assert task_wakes.may_start(c, wake_msg) is True
    # A non-Tico sender cannot spoof a quiet-floor manager wake, and a person holding the turn blocks it.
    c.execute("UPDATE messages SET sender_id=? WHERE id=?", (BUILDER, wake_msg))
    assert task_wakes.may_start(c, wake_msg) is False
    c.execute("UPDATE messages SET sender_id=? WHERE id=?", (H.TICO_ACTOR, wake_msg))
    c.execute("UPDATE jobs SET state='queued' WHERE message_id=?", (wake_msg,))
    X.ok_ask(c, task_id, BUILDER, ANA, "Approve this?")
    assert task_wakes.may_start(c, wake_msg) is False


def test_quiet_floor_falls_back_to_general_manager_and_is_claimable(c, general, later):
    from backend import general_manager

    X.bot(c, general_manager.SLUG)
    c.execute("UPDATE bots SET state='paused' WHERE id='manager'")
    task_id = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)["id"]
    X.ran(c, task_id, BUILDER)
    assert later(days=3, minutes=1) == {"flagged": 1}
    gm = f"bot:{general_manager.SLUG}"
    assert _asked(c, task_id) == [] and _queued(c, task_id) == [gm]
    [wake_msg] = [
        r[0]
        for r in c.execute(
            "SELECT m.id FROM messages m JOIN jobs j ON j.message_id=m.id "
            "WHERE m.wake_key LIKE ? AND j.bot_id=? AND j.state='queued'",
            (f"{task_id}:%:quiet:%", general_manager.SLUG),
        ).fetchall()
    ]
    assert task_wakes.may_start(c, wake_msg) is True


def test_quiet_floor_wakes_general_manager_itself_and_never_pages_human(c, general, later):
    """When General Manager itself owns a quiet task, quiet_floor nudges GM once instead of paging a person,
    and leaves it in GM's queue if still untouched the next week."""
    from backend import general_manager

    X.bot(c, general_manager.SLUG)
    c.execute("UPDATE bots SET state='paused' WHERE id='manager'")
    gm = f"bot:{general_manager.SLUG}"
    task_id = X.new_task(c, ANA, "Review automation failures", assignee=gm)["id"]
    X.ran(c, task_id, gm)
    assert later(days=3, minutes=1) == {"flagged": 1}
    assert _asked(c, task_id) == []
    assert _queued(c, task_id) == [gm]
    [wake_msg, wake_body] = c.execute(
        "SELECT m.id, m.body FROM messages m JOIN jobs j ON j.message_id=m.id "
        "WHERE m.wake_key LIKE ? AND j.bot_id=? AND j.state='queued'",
        (f"{task_id}:%:quiet:%", general_manager.SLUG),
    ).fetchone()
    assert task_wakes.may_start(c, wake_msg) is True
    assert "this task stopped without finishing it" in wake_body
    # Even if GM runs and leaves the task untouched, do not @mention a human next week.
    X.ran(c, task_id, gm)
    assert later(days=7) == {}
    assert _asked(c, task_id) == []


def test_quiet_floor_nudges_once_a_stall_and_again_only_after_the_task_changes(c, general, later):
    """One nudge a stall: the manager's own turn on it is no change, so it is never nudged in a loop; a change to the
    task (here a reassign back to the bot) starts a new stall, which gets its own nudge."""
    task_id = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)["id"]
    X.ran(c, task_id, BUILDER)
    assert later(days=3, minutes=1) == {"flagged": 1}
    X.ran(c, task_id, MANAGER)
    assert later(days=7) == {} and later(days=7) == {}
    E._mark_change(c, _visit(c, task_id), H.now(), ANA)
    assert later(days=2) == {}
    assert later(days=1, minutes=1) == {"flagged": 1}
    assert _asked(c, task_id) == [] and _queued(c, task_id) == [MANAGER]


def test_a_quiet_task_whose_bot_and_manager_bots_cannot_run_asks_no_person(c, general, later):
    """Agent Ops is there, but a stall is never a person's: with no bot that can run and read it, the task stays put."""
    X.bot(c, "botops")
    task_id = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)["id"]
    X.ran(c, task_id, BUILDER)
    c.execute("UPDATE bots SET state='paused' WHERE id IN ('builder', 'manager')")
    assert later(days=3, minutes=1) == {} and later(days=14) == {}
    assert _asked(c, task_id) == [] and _queued(c, task_id) == []


def test_a_queued_wake_keeps_the_quiet_floor_off_only_when_the_first_wait_is_a_running_bots(c, general, later):
    """A bot with a turn and a wake on its way is left to it; when the task's own work is a paused bot's, another
    bot's queued wake does not move it, so the Quiet floor still asks."""
    task_id = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)["id"]
    X.ran(c, task_id, BUILDER)
    later(days=3, minutes=-1)
    row = E.task(c, task_id)
    task_wakes.add(c, row, REVIEWER, row["visit"], "Look at it", wake_key=f"{task_id}:{row['visit']['id']}:x:reviewer")
    mark = _visit(c, task_id)["progress_mark"]
    reviewer = W.Wait(W.BOT, REVIEWER, "reviewer is asked")
    done = {"flagged": 0, "woken": 0}
    NS._keep(c, E.task(c, task_id), [reviewer], mark, H.now(), done, set())
    assert done["flagged"] == 0  # the reviewer's wake is its next go
    paused = W.Wait(W.PAUSED, BUILDER, "builder is paused")
    NS._keep(c, E.task(c, task_id), [paused, reviewer], mark, H.shift(H.now(), minutes=2), done, set())
    assert done["flagged"] == 1


def test_a_change_while_its_bot_is_still_running_waits_for_the_run(c, general, later):
    task_id = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)["id"]
    job_id, message_id = c.execute(
        "SELECT j.id, j.message_id FROM jobs j JOIN messages m ON m.id = j.message_id WHERE m.wake_key LIKE ?",
        (task_id + ":%",),
    ).fetchone()
    c.execute(
        "INSERT INTO attempts (id, job_id, bot_id, runner_id, generation, token_hash, state, lease_until, created_at, "
        "started_at, message_id, task_id) VALUES ('run1', ?, 'builder', 'r1', 1, 'run1', 'running', ?, ?, ?, ?, ?)",
        (job_id, H.shift(H.now(), days=1), H.now(), H.now(), message_id, task_id),
    )
    c.execute("UPDATE jobs SET state='running', attempt_id='run1' WHERE id=?", (job_id,))
    later(minutes=1)
    visit = _visit(c, task_id)
    c.execute("UPDATE visits SET progress_mark='an-older-mark' WHERE id=?", (visit["id"],))
    before = E.task(c, task_id)["version"]
    assert later(minutes=1) == {}
    assert _visit(c, task_id)["progress_mark"] == "an-older-mark" and E.task(c, task_id)["version"] == before


def test_progress_wake_waits_for_watched_background_work(c, general, later):
    task_id = X.new_task(c, ANA, "Build the release", assignee=BUILDER)["id"]
    _settled(c)
    aid = c.execute("SELECT id FROM attempts WHERE task_id=?", (task_id,)).fetchone()[0]
    later(minutes=1)
    c.execute(
        "INSERT INTO attempt_events(attempt_id,seq,kind,payload,created_at) VALUES (?,1,'diagnostic',?,?)",
        (aid, json.dumps({"background_wait": {"kept": 1, "until": START.timestamp() + 300}}), H.now()),
    )
    visit = _visit(c, task_id)
    c.execute("UPDATE visits SET progress_mark='an-older-mark' WHERE id=?", (visit["id"],))
    assert later(minutes=1) == {}
    assert _queued(c, task_id) == []
    assert later(minutes=4) == {"woken": 1}
    assert _queued(c, task_id) == [BUILDER]


def test_a_monitors_action_in_the_last_three_days_keeps_the_quiet_floor_off(c, general, later):
    task_id = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)["id"]
    X.ran(c, task_id, BUILDER)
    later(days=2)
    c.execute(
        "INSERT INTO monitor_checks (rule_id, target_id, last_action, last_acted_at) VALUES ('sr_x', ?, 'note_owner', ?)",
        (task_id, H.now()),
    )
    assert later(days=1, hours=1) == {}  # quiet for three days, but a Monitor looked and acted a day ago
    # A Monitor's own note is not the task's activity: it does not start the three days again.
    task_wakes.add(
        c,
        E.task(c, task_id),
        BUILDER,
        _visit(c, task_id),
        "Monitor x: looks stalled.",
        wake_key=f"{task_id}:{_visit(c, task_id)['id']}:monitor:sr_x:note",
        quiet=True,
        refs={"monitor": "sr_x", "monitor_action": "note_owner"},
    )
    assert later(days=2) == {"flagged": 1}


@pytest.mark.parametrize("state", ["interrupted", "failed", "expired"])
def test_a_run_cut_off_by_a_crash_or_a_limit_is_started_again_once_2_minutes_on(c, general, later, state):
    """A run that was cut off could not say where the task stands: it starts again once, after the first gap, and is
    told so, once its held job is let go (here: left, as POST jobs/{id}/reconcile does). Not a second time."""
    task_id = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)["id"]
    X.ran(c, task_id, BUILDER, state=state)
    c.execute("UPDATE jobs SET state='canceled' WHERE state='uncertain'")
    assert later(seconds=119) == {}
    assert later(seconds=1) == {"woken": 1}
    assert _said(c, task_id, BUILDER)[-1] == "Your last run on this task was cut off. Carry on."
    X.ran(c, task_id, BUILDER)  # that run finished
    assert later(minutes=10) == {} and later(hours=6) == {}


def test_a_run_cut_off_more_than_six_hours_ago_is_its_monitors_to_judge(c, general, later):
    task_id = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)["id"]
    X.ran(c, task_id, BUILDER, state="failed")
    job = c.execute("SELECT id FROM jobs WHERE state='uncertain'").fetchone()
    assert later(hours=6, seconds=1) == {}  # held for a person the whole time: paused, nobody woken
    if job:
        c.execute("UPDATE jobs SET state='canceled' WHERE id=?", (job[0],))
    assert later(seconds=10) == {}


def test_try_again_wakes_whoever_has_the_turn(c, general, later):
    task_id = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)["id"]
    _settled(c)
    assert _states(c, task_id) == [("bot", BUILDER)] and _queued(c, task_id) == []
    E.try_again(c, task_id, ANA)
    assert _states(c, task_id) == [("bot", BUILDER)] and _queued(c, task_id) == [BUILDER]
    assert _said(c, task_id, BUILDER)[-1] == "Try this task again."
    assert later(hours=1) == {}  # the wake waits for a run


def test_try_again_is_a_persons_and_a_bot_is_told_what_it_can_do(c, general, later):
    task_id = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)["id"]
    for bot in (MANAGER, BUILDER):
        with pytest.raises(H.Refused, match="task_needs_person") as refused:
            E.try_again(c, task_id, bot)
        assert "reassign it, ask a person, snooze it or close it" in str(refused.value)
    assert _states(c, task_id) == [("bot", BUILDER)]


@pytest.mark.parametrize("via", ["assistant", "botops", "token"])
def test_try_again_accepts_a_personal_token_or_agent_ops(c, general, later, via):
    task_id = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)["id"]
    _settled(c)
    context = H.BY_TOKEN if via == "token" else H.VIA
    mark = context.set(True if via == "token" else via)
    try:
        if via == "assistant":
            with pytest.raises(H.Refused, match="task_needs_person"):
                E.try_again(c, task_id, ANA)
            assert _queued(c, task_id) == []
        else:
            E.try_again(c, task_id, ANA)
            assert _queued(c, task_id) == [BUILDER]
    finally:
        context.reset(mark)


def test_a_new_version_alone_is_not_progress(c, general, later):
    task_id = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)["id"]
    X.ran(c, task_id, BUILDER)
    later(seconds=10)
    visit = _visit(c, task_id)
    c.execute("UPDATE tasks SET version = version + 1, title='Write the launch note today' WHERE id=?", (task_id,))
    assert E.progress_mark(c, visit["id"]) == visit["progress_mark"]
    assert later(seconds=10) == {}
    after = _visit(c, task_id)
    assert (after["progress_mark"], after["last_change_at"]) == (visit["progress_mark"], visit["last_change_at"])


def test_nothing_is_sent_while_the_bot_runs_and_a_run_that_was_cut_off_starts_again(c, general, later):
    task_id = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)["id"]
    job_id, message_id = c.execute(
        "SELECT j.id, j.message_id FROM jobs j JOIN messages m ON m.id = j.message_id WHERE m.wake_key LIKE ?",
        (task_id + ":%",),
    ).fetchone()
    c.execute(
        "INSERT INTO attempts (id, job_id, bot_id, runner_id, generation, token_hash, state, lease_until, created_at, "
        "started_at, message_id, task_id) VALUES ('run1', ?, 'builder', 'r1', 1, 'run1', 'running', ?, ?, ?, ?, ?)",
        (job_id, H.shift(H.now(), days=1), H.now(), H.now(), message_id, task_id),
    )
    c.execute("UPDATE jobs SET state='running', attempt_id='run1' WHERE id=?", (job_id,))
    assert later(hours=6) == {}  # its computer still checks in
    c.execute("UPDATE attempts SET state='expired', finished_at=?, lease_until=? WHERE id='run1'", (H.now(), H.now()))
    c.execute("UPDATE jobs SET state='uncertain' WHERE id=?", (job_id,))
    # Stopped partway after it may have acted: Paused from that moment (the claim holds the task's work for it), with
    # no wake the bot could not take, until someone runs it again or leaves it.
    assert [(w.state, w.line) for w in W.waiting_on(c, task_id)] == [("paused", "builder " + task_wakes.RUN_HELD)]
    assert later(minutes=10) == {} and _queued(c, task_id) == []
    c.execute("UPDATE jobs SET state='canceled' WHERE id=?", (job_id,))  # left (POST jobs/{id}/reconcile)
    assert later(seconds=10) == {"woken": 1}
    assert _said(c, task_id, BUILDER)[-1] == "Your last run on this task was cut off. Carry on."


def test_a_bot_that_cannot_run_is_not_woken_and_its_tasks_show_one_row_for_the_cause(c, general, later):
    first = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)["id"]
    X.ran(c, first, BUILDER)  # before the next task is made: making one settles every wake still queued
    second = X.new_task(c, ANA, "Fix the footer", assignee=BUILDER)["id"]
    X.ran(c, second, BUILDER)
    c.execute("UPDATE bots SET state='paused' WHERE id='builder'")
    assert later(days=2) == {}  # nobody is woken, and the tasks do not land in a list one by one
    assert [(w.state, w.line) for w in W.waiting_on(c, first)] == [("paused", "builder is paused")]
    paused = [n for n in W.needs(c, ANA) if n["kind"] == "paused"]
    assert [(n["line"], n["bots"], sorted(n["tasks"])) for n in paused] == [
        ("builder is paused", [BUILDER], sorted([first, second]))
    ]
    # Paused for three days is quiet for three days: the floor nudges the manager bot, once a task.
    assert later(days=3) == {"flagged": 2}
    c.execute("UPDATE bots SET state='active' WHERE id='builder'")
    assert later(seconds=10) == {}


def test_a_bots_queued_wake_on_its_task_is_dropped_once_it_waits_on_a_task_it_filed(c, general, later):
    """Filing a sub-task makes the parent wait on it, so the parent's owner has no turn: a wake it still had queued for
    the parent goes (task_engine._drop_stale), as on any other change of turn. Left queued, the claim would drop it
    then (task_wakes.may_start) and could answer nothing; Health would count it as work handed out."""
    parent = X.new_task(c, ANA, "Plan the launch", assignee=BUILDER)
    assert _queued(c, parent["id"]) == [BUILDER]
    X.new_task(c, BUILDER, "Draft the launch post", assignee=REVIEWER, parent=parent["id"])
    assert _states(c, parent["id"])[0][0] == W.TASKS
    assert _queued(c, parent["id"]) == []


def test_a_run_held_for_a_check_pauses_its_task_and_says_so_to_the_bots_owner(c, general, later):
    """A run whose lease lapsed after it may have acted (a tool call or a write, even before it started) is held for a
    check (execution.auto_reconcile, `job.held`), and the bot claims nothing more on that task until someone resumes or
    dismisses it (execution.unfenced_sql). The task said it was still the bot's turn, Needs you was empty and the
    never-stuck pass kept writing wakes the bot could not take: a silent hold for up to 4 hours. Now it is Paused with
    the cause, on the bot's owner's Needs you when no Agent Ops reviews it, and carries on once the run is settled."""
    task_id = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)["id"]
    X.ran(c, task_id, BUILDER, state="expired")  # its job is uncertain
    attempt, job = c.execute("SELECT id, job_id FROM attempts WHERE task_id=?", (task_id,)).fetchone()
    H.event(c, H.TICO_ACTOR, "job.held", attempt, {"job_id": job, "tools": ["Bash"]})
    line = "builder " + task_wakes.RUN_HELD
    assert [(w.state, w.line) for w in W.waiting_on(c, task_id)] == [("paused", line)]
    assert later(hours=2) == {} and _queued(c, task_id) == []  # nobody is woken meanwhile
    paused = [n for n in W.needs(c, ANA) if n["kind"] == "paused"]
    assert [(n["line"], n["bots"], n["tasks"]) for n in paused] == [(line, [BUILDER], [task_id])]
    X.bot(c, "botops")  # Agent Ops reviews held runs (its review task): no person row then
    assert [n for n in W.needs(c, ANA) if n["kind"] == "paused"] == []
    c.execute("UPDATE jobs SET state='canceled' WHERE id=?", (job,))  # dismissed (POST jobs/{id}/reconcile)
    assert _states(c, task_id) == [("bot", BUILDER)]
    assert later(seconds=10) == {"woken": 1}


def test_a_run_that_stopped_partway_is_never_a_silent_wait(c, general, later):
    from backend import health

    """Nov 12, Tico Team: a Codex reviewer's turn ended "interrupted" (a steer race) and its job was held for a person to
    run it again. For the quarter hour before auto_reconcile records `job.held`, the task still said it was the
    reviewer's turn, nothing was on Needs you and the never-stuck reading counted nothing. From the moment the run stops
    the task is Paused with the wait, the bot's owner has it on Needs you (no Agent Ops here) and the reading counts it."""
    task_id = X.new_task(c, ANA, "Review the footer fix", assignee=REVIEWER)["id"]
    X.ran(c, task_id, REVIEWER, state="interrupted")  # its job is uncertain, with no `job.held` yet
    line = "reviewer " + task_wakes.RUN_HELD
    assert line == "reviewer stopped partway: waiting on a person to run it again"
    assert W.headline(c, task_id).line == line and _states(c, task_id) == [("paused", REVIEWER)]
    paused = [n for n in W.needs(c, ANA) if n["kind"] == "paused"]
    assert [(n["line"], n["bots"], n["tasks"]) for n in paused] == [(line, [REVIEWER], [task_id])]
    reading = health.never_stuck_reading(c)
    assert reading["cant_run"] == 1 and task_id in reading["tasks"]["cant_run"]
    assert later(minutes=10) == {} and _queued(c, task_id) == []
    # Tico's own choice that waits only for the bot's lane (an update cut) runs by itself: nobody's wait.
    job, attempt = c.execute("SELECT id, attempt_id FROM jobs WHERE state='uncertain'").fetchone()
    c.execute(
        "INSERT INTO job_recovery(job_id, attempt_id, decision, note, actor, created_at) VALUES (?,?,?,?,?,?)",
        (job, attempt, "resume", "", H.TICO_ACTOR, H.now()),
    )
    assert _states(c, task_id) == [("bot", REVIEWER)]


def test_a_hand_over_takes_back_the_wakes_no_run_has_taken(c, general, later):
    task_id = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)["id"]
    assert _queued(c, task_id) == [BUILDER]
    X.ran(c, task_id, BUILDER)
    assert _queued(c, task_id) == []
    live = X.new_task(c, ANA, "Fix the footer", assignee=BUILDER)["id"]
    c.execute("UPDATE jobs SET state='running' WHERE state='queued'")
    assert task_wakes.drop(c, live) == 0  # a run already going is left alone
    assert c.execute("SELECT COUNT(*) FROM jobs WHERE state='running'").fetchone()[0] == 1


def test_a_bots_snooze_never_hides_an_ask_and_the_answer_ends_it(c, general, later):
    row = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)
    task_id = row["id"]
    X.ran(c, task_id, BUILDER)
    asked = X.ok_ask(c, task_id, BUILDER, ANA, "OK paying by card")  # answered below
    E.snooze(c, task_id, MANAGER, "Waiting on Ana", until=H.shift(H.now(), days=2), seen_version=asked["version"])
    assert _states(c, task_id) == [("snoozed", MANAGER), ("person", ANA)]
    assert [(n["kind"], n["line"]) for n in W.needs(c, ANA)] == [("ask", "OK paying by card")]
    assert later(hours=1) == {} and _queued(c, task_id) == []  # set aside: no wake, and the rules hold (rule 3)
    # Her answer is what the snooze waited for: it ends, and the task goes on now, not in two days.
    A.answer(c, task_id, asked["requirement_id"], ANA, "ok")
    assert not E.task(c, task_id).get("snooze") and _states(c, task_id) == [("bot", BUILDER)]
    assert _said(c, task_id, BUILDER)[-1] == 'Ana answered "OK paying by card": ok'
    # A person's own snooze still sets the task aside, asks and all.
    other = X.new_task(c, ANA, "Fix the footer", assignee=BUILDER)
    X.ran(c, other["id"], BUILDER)
    X.ok_ask(c, other["id"], BUILDER, ANA, "OK the new footer")
    E.snooze(c, other["id"], ANA, until=H.shift(H.now(), days=2))
    assert [n["task_id"] for n in W.needs(c, ANA)] == []
    assert later(hours=1) == {}


def test_a_bot_takes_back_only_an_ask_a_bot_added(c, general, later):
    task_id = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)["id"]
    mine = E.add_requirement(c, task_id, ANA, "ok", "human:ben", "OK the launch date")
    for bot in (BUILDER, MANAGER):
        with pytest.raises(H.Refused, match="task_needs_person"):
            E.withdraw_requirement(c, mine["requirement_id"], bot, "Not needed")
    asked = E.add_requirement(
        c,
        task_id,
        BUILDER,
        "ok",
        ANA,
        "OK the launch note",
        shows=X.shown(c),
        seen_version=E.task(c, task_id)["version"],
    )
    E.withdraw_requirement(c, asked["requirement_id"], MANAGER, "Found it in the docs")  # a bot's ask: a bot may
    E.withdraw_requirement(c, mine["requirement_id"], ANA)
    assert [n["kind"] for n in W.needs(c, ANA)] == []


def test_an_answer_wakes_the_bot_that_asked(c, general, later):
    row = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)
    task_id = row["id"]
    X.ran(c, task_id, BUILDER)
    asked = X.ok_ask(c, task_id, BUILDER, ANA, "OK paying by card")
    assert later(hours=3) == {}
    A.answer(c, task_id, asked["requirement_id"], ANA, "ok")
    assert _states(c, task_id) == [("bot", BUILDER)] and _queued(c, task_id) == [BUILDER]
    assert _said(c, task_id, BUILDER)[-1] == 'Ana answered "OK paying by card": ok'
    assert later(hours=1) == {}  # that wake waits for its run


def test_a_persons_hour_long_snooze_ends_at_the_hour(c, general, later):
    """Flow's Snooze, 1 hour, sends a time, not a date: the task is back once the hour is up, not the next day."""
    task_id = X.new_task(c, ANA, "Chase the vendor", assignee=BUILDER)["id"]
    X.ran(c, task_id, BUILDER)
    E.snooze(c, task_id, ANA, until=H.shift(H.now(), hours=1))
    assert later(minutes=59) == {}
    assert later(minutes=1) == {"snoozes_ended": 1}


def test_a_snooze_is_not_a_change_and_its_end_wakes_the_owner_once(c, general, later):
    task_id = X.new_task(c, ANA, "Chase the vendor", assignee=BUILDER)["id"]
    X.ran(c, task_id, BUILDER)  # its start: it stopped early
    mark = _visit(c, task_id)["progress_mark"]
    E.snooze(c, task_id, ANA, until=H.shift(H.now(), days=10))
    assert later(days=9) == {}  # set aside: no wake, and the Quiet floor does not read it
    assert later(days=1) == {"snoozes_ended": 1}
    assert _visit(c, task_id)["progress_mark"] in (None, mark)  # setting it aside was no change
    assert _states(c, task_id) == [("bot", BUILDER)] and _queued(c, task_id) == [BUILDER]
    assert _said(c, task_id, BUILDER)[-1] == "Your snooze on this task ended."
    X.ran(c, task_id, BUILDER)
    assert later(seconds=10) == {} and later(days=2) == {}  # once, and the snooze's end starts the three days again


def test_only_whoever_has_the_turn_is_woken_when_a_task_enters_a_stage(c, general, later):
    stages = (
        {"name": "Write", "owner": BUILDER, "requirements": [{"kind": "owner_done"}]},
        {"name": "Check", "owner": BUILDER, "requirements": [{"kind": "ok", "person": REVIEWER, "line": "OK it"}]},
    )
    X.pipeline(c, "copy", "Copy", stages, manager=MANAGER)
    row = X.new_task(c, ANA, "Write the launch note", "copy")
    done = c.execute("SELECT id FROM requirements WHERE stage_id='copy-write'").fetchone()[0]
    A.answer(c, row["id"], done, BUILDER, "done", seen_version=row["version"])
    moved = E.task(c, row["id"])
    assert moved["stage"]["name"] == "Check"
    # In Check the builder has nothing of its own to do: only the reviewer's OK is missing, so only it is woken.
    assert [key.split(":")[1] for key, _ in X.wakes(c, row["id"], BUILDER)] == [row["visit"]["id"]]  # Write only
    assert _queued(c, row["id"]) == [REVIEWER]
    assert _said(c, row["id"], REVIEWER)[-1] == "You are asked: OK it"


def test_an_answer_for_a_bot_with_no_turn_goes_to_whoever_has_it(c, general, later):
    row = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)
    task_id = row["id"]
    X.ran(c, task_id, BUILDER)
    asked = X.ok_ask(c, task_id, MANAGER, ANA, "OK paying by card")  # answered below
    _settled(c)
    A.answer(c, task_id, asked["requirement_id"], ANA, "ok")
    assert _queued(c, task_id) == [BUILDER]
    assert _said(c, task_id, BUILDER)[-1] == 'Ana answered "OK paying by card", asked by manager: ok'
    assert not any("paying by card" in line for line in _said(c, task_id, MANAGER))


def _lose(c, task_id):
    """Every wake still queued for the task goes missing, as a lost job does."""
    c.execute(
        "DELETE FROM jobs WHERE state='queued' AND message_id IN (SELECT id FROM messages WHERE wake_key LIKE ?)",
        (task_id + ":%",),
    )


def test_a_lost_wake_is_written_again_once_per_change(c, general, later):
    task_id = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)["id"]
    first = _said(c, task_id, BUILDER)
    _lose(c, task_id)
    assert later(seconds=10) == {"woken": 1}  # this pass, not after a gap
    assert _queued(c, task_id) == [BUILDER] and _said(c, task_id, BUILDER) == first * 2  # the same words
    assert later(seconds=10) == {}  # once: it is queued again
    _lose(c, task_id)  # lost again: nothing more until the task changes, and its Monitors see it stall
    assert later(seconds=10) == {} and later(hours=1) == {}
    # A wake that never queued a run (a bot that reads its own inbox) is not lost: nothing is written again.
    other = X.new_task(c, ANA, "Fix the footer", assignee=BUILDER)["id"]
    c.execute("UPDATE messages SET refs=json_remove(refs, '$.job') WHERE wake_key LIKE ?", (other + ":%",))
    _lose(c, other)
    assert later(seconds=10) == {}


def _never_started(c, task_id, actor, times=1):
    """The bot's queued wakes for a task are taken by its computer `times` times each and never start: every lease
    fails before the run begins, and then the job fails."""
    rows = c.execute(
        "SELECT j.id, j.message_id FROM jobs j JOIN messages m ON m.id = j.message_id "
        "WHERE j.state='queued' AND j.bot_id=? AND m.wake_key LIKE ?",
        (H.actor_id(actor), task_id + ":%"),
    ).fetchall()
    for job_id, message_id in rows:
        for _ in range(times):
            run = H.new_id()
            c.execute(
                "INSERT INTO attempts (id, job_id, bot_id, runner_id, generation, token_hash, state, lease_until, "
                "created_at, finished_at, message_id, task_id) VALUES (?,?,?,'r1',1,?,'failed',?,?,?,?,?)",
                (run, job_id, H.actor_id(actor), run, H.now(), H.now(), H.now(), message_id, task_id),
            )
        c.execute("UPDATE jobs SET state='failed', attempt_id=? WHERE id=?", (run, job_id))
    return len(rows)


def test_a_run_that_never_started_is_not_a_run_and_its_wake_is_written_again_once(c, general, later):
    task_id = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)["id"]
    first = _said(c, task_id, BUILDER)
    assert _never_started(c, task_id, BUILDER, times=4) == 1  # four leases, and none of them started
    assert later(seconds=10) == {"woken": 1}  # the same words
    assert _said(c, task_id, BUILDER) == first * 2
    _never_started(c, task_id, BUILDER)  # the replacement never starts either
    assert later(seconds=10) == {} and later(minutes=10) == {}  # nothing loops: its Monitors see it stall


def _reads_its_inbox(c, slug):
    """The bot is run by an outside agent that reads its own inbox: its wakes queue no job."""
    c.execute("UPDATE bot_settings SET harness='hermes' WHERE bot_id=?", (slug,))


def _read(c, task_id, actor):
    """The bot reads its wakes about the task, as an outside agent does through its inbox."""
    c.execute(
        "UPDATE messages SET read_at=? WHERE wake_key LIKE ? AND recipient_id=? AND read_at IS NULL",
        (H.now(), task_id + ":%", actor),
    )


def test_a_bot_that_reads_its_own_inbox_is_on_its_way_until_it_reads_its_wake(c, general, later):
    _reads_its_inbox(c, "builder")
    task_id = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)["id"]
    assert _queued(c, task_id) == [] and len(_said(c, task_id, BUILDER)) == 1  # its start, in its inbox
    assert later(minutes=30) == {}  # not read yet: nothing more is sent
    assert len(_said(c, task_id, BUILDER)) == 1
    _read(c, task_id, BUILDER)  # it read its wake, and did nothing
    assert later(minutes=10) == {} and len(_said(c, task_id, BUILDER)) == 1


def test_an_outside_agent_that_stops_reading_its_inbox_is_escalated_to_manager_bot_by_quiet_floor(c, general, later):
    """While its start sits unread it is on its way, as a queued wake is; three days with nothing and the Quiet floor
    escalates to its manager bot first (falling back to a person only if no manager bot is usable)."""
    _reads_its_inbox(c, "builder")
    task_id = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)["id"]
    assert later(hours=71, minutes=59) == {} and _asked(c, task_id) == []
    assert later(minutes=1) == {"flagged": 1}
    assert _asked(c, task_id) == [] and _queued(c, task_id) == [MANAGER]
    assert later(days=1) == {}  # once, not every pass


def test_every_bot_with_a_turn_gets_back_a_wake_it_lost_not_only_the_owner(c, general, later):
    task_id = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)["id"]
    X.ok_ask(c, task_id, ANA, REVIEWER, "OK the wording")  # an older ask of a bot; the builder has its own work
    asked = _said(c, task_id, REVIEWER)
    c.execute("DELETE FROM jobs WHERE bot_id='reviewer' AND state='queued'")  # the reviewer's wake goes missing
    assert later(seconds=10) == {"woken": 1} and _queued(c, task_id) == [BUILDER, REVIEWER]
    assert _said(c, task_id, REVIEWER) == asked * 2  # the same words
    assert later(seconds=10) == {}  # once


def test_a_second_wake_for_one_bot_and_task_folds_into_one(c, general):
    row = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)
    first = task_wakes.add(c, row, BUILDER, row["visit"], "First words.", wake_key=f"{row['id']}:a")
    second = task_wakes.add(c, row, BUILDER, row["visit"], "Second words.", wake_key=f"{row['id']}:b")
    assert first and second and _queued(c, row["id"]) == [BUILDER]  # one run starts
    body = c.execute("SELECT body FROM messages WHERE id=?", (second,)).fetchone()[0]
    assert body.index("First words.") < body.index("Second words.")  # nothing said is lost, in order
    assert task_wakes.add(c, row, BUILDER, row["visit"], "Again.", wake_key=f"{row['id']}:b") is None
    quiet = task_wakes.add(c, row, BUILDER, row["visit"], "A note.", wake_key=f"{row['id']}:c", quiet=True)
    assert quiet and _queued(c, row["id"]) == [BUILDER]  # a quiet note folds nothing and starts nothing


def test_a_task_with_everything_met_moves_on_the_next_pass(c, general, later, time_machine):
    stages = (
        {"name": "On deck"},
        {"name": "Build", "owner": BUILDER, "requirements": [{"kind": "owner_done"}]},
    )
    X.pipeline(c, "eng", "Engineering", stages, manager=MANAGER)
    first = X.new_task(c, ANA, "Build the importer", "eng")["id"]
    time_machine.shift(timedelta(seconds=1))
    second = X.new_task(c, ANA, "Build the exporter", "eng")["id"]
    assert later(seconds=10) == {"moved": 2}  # On deck needs nothing: both enter Build
    assert E.task(c, first)["stage"]["name"] == "Build" and E.task(c, second)["stage"]["name"] == "Build"
    assert _states(c, second) == [("bot", BUILDER)] and X.wakes(c, second, BUILDER)
    X.say_done(c, E.task(c, first))  # written straight into the table: nothing told the engine
    assert later(seconds=10) == {"moved": 1}
    assert E.task(c, first)["status"] == "done"


def test_a_task_the_check_cannot_work_out_is_left_as_it_was_and_the_rest_still_happen(c, general, later, monkeypatch):
    broken = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)["id"]
    fine = X.new_task(c, ANA, "Fix the footer", assignee=BUILDER)["id"]
    for task_id in (broken, fine):
        _lose(c, task_id)
    real = NS.W.of

    def of(conn, row, *rest):
        if row["id"] == broken:
            conn.execute("UPDATE visits SET progress_mark='half' WHERE task_id=?", (broken,))
            raise ValueError("no such column")
        return real(conn, row, *rest)

    monkeypatch.setattr(NS.W, "of", of)
    failures = []
    later_at = H.shift(H.now(), seconds=10)
    mark = _visit(c, broken)["progress_mark"]
    done = NS.check(c, later_at, failures)
    assert [(task_id, type(error).__name__) for task_id, error in failures] == [(broken, "ValueError")]
    assert done["woken"] == 1 and _queued(c, fine) == [BUILDER]
    assert _visit(c, broken)["progress_mark"] == mark and _queued(c, broken) == []  # what it half did was rolled back
    with pytest.raises(ValueError):
        NS.check(c, later_at)  # with nowhere to report it, the error is raised


def test_a_deleted_snoozed_task_leaves_nothing_the_check_trips_on(c, general, later):
    from backend import task_delete

    task_id = X.new_task(c, ANA, "Chase the vendor", assignee=BUILDER)["id"]
    X.ran(c, task_id, BUILDER)
    E.snooze(c, task_id, ANA, until=H.shift(H.now(), minutes=10))
    assert task_delete.delete_tasks(c, [task_id], apply=True, keep_work=True)["applied"]
    assert c.execute("SELECT COUNT(*) FROM snoozes WHERE task_id=? AND ended_at IS NULL", (task_id,)).fetchone()[0] == 0
    failures: list[tuple[str, Exception]] = []
    assert NS.check(c, H.shift(H.now(), minutes=11), failures) == dict.fromkeys(
        ("snoozes_ended", "moved", "woken", "flagged"), 0
    )
    assert failures == []
    # A snooze a delete left open before it ended them, and the deleted task's open visit, are no task's: every read
    # passes them by.
    c.execute("UPDATE snoozes SET ended_at=NULL, ended_by_id=NULL WHERE task_id=?", (task_id,))
    assert later(minutes=11) == {} and NS.rules_hold(c) == []


def test_each_rule_that_breaks_is_named(c, general, later, monkeypatch):
    stages = ({"name": "Build", "owner": BUILDER, "requirements": [{"kind": "owner_done"}]},)
    X.pipeline(c, "eng", "Engineering", stages, manager=MANAGER)
    task_id = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)["id"]
    mine = X.new_task(c, ANA, "Call the bank", assignee=ANA)["id"]
    built = X.new_task(c, ANA, "Build the importer", "eng")["id"]
    other = X.new_task(c, ANA, "Build the exporter", "eng")["id"]
    assert NS.rules_hold(c) == []

    def broken():
        return sorted({line.split(":")[0] for line in NS.rules_hold(c)})

    # 2: a bot's turn it was never told of, with no run and no wake waiting.
    _settled(c)
    told = "SELECT id FROM messages WHERE recipient_id=? AND wake_key LIKE ?"
    for table in ("attempts", "jobs"):
        c.execute(f"DELETE FROM {table} WHERE message_id IN ({told})", (BUILDER, task_id + ":%"))
    c.execute(f"DELETE FROM messages WHERE id IN ({told})", (BUILDER, task_id + ":%"))
    assert NS.rules_hold(c) == [f"2: task {task_id} is {BUILDER}'s turn with no run and no wake"]
    E.try_again(c, task_id, ANA)
    assert NS.rules_hold(c) == []
    # 7: a wake waiting for a snoozed task.
    E.snooze(c, task_id, ANA)
    c.execute(
        "UPDATE jobs SET state='queued' WHERE message_id IN (SELECT id FROM messages WHERE wake_key LIKE ?)",
        (task_id + ":%",),
    )
    assert broken() == ["7"]
    _settled(c)
    # 4: the guard left open, and a second open visit cannot exist at all.
    c.execute("UPDATE task_move_guards SET open=1, task_id=? WHERE id=1", (mine,))
    assert broken() == ["4"]
    c.execute("UPDATE task_move_guards SET open=0, task_id=NULL WHERE id=1")
    # 3: an ask of a person that is not in their list exactly once (a task of hers with nothing asked is in none).
    assert NS.rules_hold(c) == []
    E.add_requirement(
        c,
        mine,
        BUILDER,
        "ok",
        ANA,
        "OK the letter to the bank",
        shows=X.shown(c),
        seen_version=E.task(c, mine)["version"],
    )
    monkeypatch.setattr(NS.W, "needs_by_person", lambda conn: {})
    assert NS.rules_hold(c) == [f"3: task {mine} shows 0 times in {ANA}'s Needs you, not 1"]
    monkeypatch.undo()
    # 1: an open task that waits on nothing.
    monkeypatch.setattr(NS.W, "of", lambda conn, row, *rest: [])
    assert "1" in broken()
    monkeypatch.undo()
    # 5: two handoffs from one visit.
    visit = _visit(c, built)["id"]
    for n, to in enumerate((mine, other)):
        c.execute(
            "INSERT INTO links (id, from_task_id, to_task_id, visit_id, kind, created_at) VALUES (?,?,?,?,?,?)",
            (f"link{n}", built, to, visit, "handoff", H.now()),
        )
    assert broken() == ["5"]


def test_the_heartbeat_runs_the_check_and_reports_a_task_it_could_not_check(api, time_machine, monkeypatch):
    from backend import heartbeat as HB
    from backend import scheduler as S
    from backend.scheduler import Scheduler

    time_machine.move_to(START, tick=False)
    with api.app.state.store.transaction() as c:
        X.bot(c, "builder")
        X.pipeline(c)
        task_id = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)["id"]
        _lose(c, task_id)
    scheduler = Scheduler(api.app.state.store, api.app.state.execution)
    at = START + timedelta(seconds=10)
    time_machine.move_to(at, tick=False)
    words, quiet = S.step_never_stuck(HB.Context(scheduler, at))
    assert (words, quiet) == ("1 woken", False)
    words, quiet = S.step_never_stuck(HB.Context(scheduler, at))
    assert quiet  # doing it twice is harmless
    monkeypatch.setattr(NS.W, "of", lambda *a: (_ for _ in ()).throw(ValueError("no such column")))
    ctx = HB.Context(scheduler, at)
    with pytest.raises(HB.Failed, match="1 task could not be checked"):
        S.step_never_stuck(ctx)
    # The pass's failures reach service_health, which everyone reads: the error type and a count, never the task's id.
    assert ctx.failures == [{"never_stuck": "ValueError", "tasks": "1"}]
    assert task_id not in repr(ctx.failures)


def test_a_pass_with_nothing_to_write_takes_no_write_lock_and_one_that_writes_runs_under_it(api, time_machine):
    """Nearly every pass writes nothing: it runs in a read snapshot and never takes the write lock, which held every
    writer behind it for the whole pass. A pass with something to do is run again under the lock, with the same result."""
    from backend import heartbeat as HB
    from backend import scheduler as S
    from backend.scheduler import Scheduler

    time_machine.move_to(START, tick=False)
    with api.app.state.store.transaction() as c:
        X.bot(c, "builder")
        X.pipeline(c)
        task_id = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)["id"]
        _lose(c, task_id)
    scheduler = Scheduler(api.app.state.store, api.app.state.execution)
    at = START + timedelta(seconds=10)
    time_machine.move_to(at, tick=False)
    first, second = HB.Context(scheduler, at), HB.Context(scheduler, at)

    def wakes():
        with api.app.state.store.read() as c:
            return c.execute("SELECT count(*) FROM messages WHERE wake_key IS NOT NULL").fetchone()[0]

    assert S.step_never_stuck(first) == ("1 woken", False)
    assert [hold[2] for hold in first.holds] == ["never_stuck"]
    woken = wakes()
    assert S.step_never_stuck(second)[1]
    assert second.holds == [] and wakes() == woken


def test_a_write_the_engine_catches_still_sends_the_pass_to_the_write_lock_and_its_logs_are_not_doubled(
    api, monkeypatch, caplog
):
    """A refused write may surface as a task's own error, which the pass records and goes past: the refusal is
    remembered all the same, and the pass runs again under the lock. The thrown-away pass's log lines are dropped, so
    nothing is logged twice and no refused write reads as a failure."""
    import logging

    store = api.app.state.store
    with store.transaction() as c:
        X.bot(c, "builder")
        X.pipeline(c)
        task_id = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)["id"]

    def touch(conn, tid, *rest):
        logging.getLogger("tico.task_engine").warning("touched %s", tid)
        conn.execute("UPDATE tasks SET note='checked' WHERE id=?", (tid,))

    monkeypatch.setattr(NS, "_one", touch)
    holds, failures = [], []

    @contextlib.contextmanager
    def locked():
        with store.transaction() as c:
            holds.append(1)
            yield c

    with caplog.at_level(logging.WARNING, logger="tico.task_engine"):
        NS.check_read_first(store, locked, H.now(), failures)
    assert holds == [1] and failures == []
    assert [r.getMessage() for r in caplog.records if r.name == "tico.task_engine"] == [f"touched {task_id}"]
    with store.read() as c:
        assert c.execute("SELECT note FROM tasks WHERE id=?", (task_id,)).fetchone()[0] == "checked"


def test_a_pass_where_one_task_writes_reads_only_that_task_under_the_write_lock(api, time_machine, monkeypatch):
    """The read pass finds the one task with work (a bot to wake). Only that task is read again under the write lock:
    the quiet task and the snoozed one are never read for their waits there, as running the whole pass again under
    the lock did (TIDY: 10-49 s holds in waiting_on.prime)."""
    store = api.app.state.store
    time_machine.move_to(START, tick=False)
    with store.transaction() as c:
        X.bot(c, "builder")
        X.bot(c, "reviewer")
        X.pipeline(c)
        due = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)["id"]
        aside = X.new_task(c, ANA, "Plan the offsite", assignee=REVIEWER)["id"]
        E.snooze(c, aside, ANA, "After the launch")
    time_machine.move_to(START + timedelta(seconds=600), tick=False)
    with store.transaction() as c:
        quiet = X.new_task(c, ANA, "Draft the FAQ", assignee=REVIEWER)["id"]
        X.ran(c, quiet, REVIEWER)
        NS.check(c)  # the first pass keeps each visit's progress mark; nobody is due yet
        _lose(c, due)
    time_machine.move_to(START + timedelta(seconds=900), tick=False)
    primed, under_lock = [], []
    real_prime = W.prime

    def prime(conn, task_ids, **kw):
        task_ids = list(task_ids)
        primed.append((bool(under_lock), set(task_ids)))
        return real_prime(conn, task_ids, **kw)

    monkeypatch.setattr(W, "prime", prime)

    @contextlib.contextmanager
    def locked():
        with store.transaction() as c:
            under_lock.append(1)
            try:
                yield c
            finally:
                under_lock.clear()

    def wakes():
        with store.read() as c:
            sql = "SELECT recipient_id, count(*) FROM messages WHERE wake_key IS NOT NULL GROUP BY recipient_id"
            return dict(c.execute(sql).fetchall())

    before, failures = wakes(), []
    done = NS.check_read_first(store, locked, H.now(), failures)
    assert failures == [] and done["woken"] == 1
    assert set().union(*(ids for held, ids in primed if held)) <= {due}
    assert {due, quiet, aside} <= set().union(*(ids for held, ids in primed if not held))
    after = wakes()
    assert after.get(BUILDER, 0) == before.get(BUILDER, 0) + 1 and after.get(REVIEWER, 0) == before.get(REVIEWER, 0)


def test_a_pass_with_many_tasks_to_write_takes_the_lock_a_few_tasks_at_a_time(api, monkeypatch):
    """Tasks with work are run again a CHUNK at a time, each chunk its own short write transaction; every task is done
    once and a quiet task is never run under the lock."""
    store = api.app.state.store
    with store.transaction() as c:
        X.bot(c, "builder")
        X.pipeline(c)
        ids = [X.new_task(c, ANA, f"Write note {n}", assignee=BUILDER)["id"] for n in range(6)]
    busy, holds, touched = set(ids[:5]), [], []

    def touch(conn, tid, *rest):
        touched.append((len(holds), tid))
        if tid in busy:
            conn.execute("UPDATE tasks SET note='checked' WHERE id=?", (tid,))

    monkeypatch.setattr(NS, "_one", touch)
    monkeypatch.setattr(NS, "CHUNK", 2)

    @contextlib.contextmanager
    def locked():
        holds.append(1)
        with store.transaction() as c:
            yield c

    NS.check_read_first(store, locked, H.now(), [])
    assert len(holds) == 3
    under_lock = [tid for held, tid in touched if held]
    assert sorted(under_lock) == sorted(busy)
    with store.read() as c:
        noted = {row[0] for row in c.execute("SELECT id FROM tasks WHERE note='checked'")}
    assert noted == busy


def test_a_step_that_asks_to_write_runs_alone_under_the_lock_without_the_tasks(api, monkeypatch):
    """A step after the tasks (here the room step) that has a write is run again under the lock on its own: the
    tasks, which wrote nothing, are not run there again."""
    store = api.app.state.store
    with store.transaction() as c:
        X.bot(c, "builder")
        X.pipeline(c)
        task_id = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)["id"]
    holds, ran = [], []
    monkeypatch.setattr(NS, "_one", lambda conn, tid, *rest: ran.append((len(holds), tid)))

    def room_step(conn):
        conn.execute("UPDATE tasks SET note='swept' WHERE id=?", (task_id,))
        return 1

    monkeypatch.setattr(NS, "_requests", room_step)

    @contextlib.contextmanager
    def locked():
        holds.append(1)
        with store.transaction() as c:
            yield c

    assert NS.check_read_first(store, locked, H.now(), []) is not None
    assert holds == [1] and [tid for held, tid in ran if held] == []
    with store.read() as c:
        assert c.execute("SELECT note FROM tasks WHERE id=?", (task_id,)).fetchone()[0] == "swept"


def test_a_private_rows_failure_keeps_its_id_and_words_out_of_service_health(c):
    """service_health is readable by everyone (sql.py). Work on a task (its id may be a private task's, its error may
    quote the title) records the error type only, under a digest of the row; the row clears it when it next works."""
    import json

    from backend.batch_work import isolated

    secret = "task-secret-id"
    failures: list[dict[str, str]] = []
    with isolated(c, "ship_deployed", secret, failures, private=True):
        raise ValueError("Acquire Initech: the title")
    rows = c.execute(
        "SELECT service, last_error, detail FROM service_health WHERE service LIKE 'background:%'"
    ).fetchall()
    assert len(rows) == 1 and failures == [{"ship_deployed": "ValueError"}]
    shown = json.dumps([tuple(row) for row in rows])
    assert secret not in shown and "Initech" not in shown and "ValueError" in shown
    with isolated(c, "ship_deployed", secret, failures, private=True):
        pass
    assert not c.execute("SELECT 1 FROM service_health WHERE service LIKE 'background:%'").fetchone()


def _private(c, title, owner, pipeline="general"):
    made = H.task_create(c, ANA, title, "Only us.", owner, pipeline=pipeline, private=True, lint=False)
    assert H.task_private(c, H.task(c, made["id"]))
    return made["id"]


def test_a_private_task_never_gains_a_reader_and_goes_to_a_person_who_reads_it_not_a_manager_bot_who_cannot(
    c, general, later
):
    """Escalation leaves the audience from filing intact. A task the manager bot cannot read is never its turn,
    and the Quiet floor nudges the bot that has it, never a person. Health names no task's title."""
    from backend import health

    stages = ({"name": "Draft", "owner": ANA, "requirements": [{"kind": "owner_done"}]},)
    X.pipeline(c, "ops", "Ops", stages, manager=MANAGER)
    hers = _private(c, "Sort the March invoices", ANA, "ops")
    assert H.task(c, hers)["owner_id"] == ANA
    assert later(minutes=61) == {}  # her own task is never chased ; no bot looks
    assert later(hours=3) == {}  # her own turn already: nothing is added
    assert H.task_readers(H.task(c, hers)) == [] and X.wakes(c, hers, MANAGER) == []
    X.pipeline(c, "intake", "Intake", ({"name": "Triage", "requirements": [{"kind": "owner_done"}]},), manager=MANAGER)
    nobodys = _private(c, "Sort the April invoices", ANA, "intake")  # no owner, and the manager bot cannot read it
    assert later(seconds=10) == {} and _states(c, nobodys)[0] == ("person", ANA)
    assert H.task_readers(H.task(c, nobodys)) == [] and X.wakes(c, nobodys, MANAGER) == []
    built = _private(c, "Draft the salary review", BUILDER)
    X.ran(c, built, BUILDER)
    assert later(days=3) == {"flagged": 1}  # its own bot, never the manager bot who cannot read it, nor a person
    assert _asked(c, built) == [] and _queued(c, built) == [BUILDER]
    assert H.task_readers(H.task(c, built)) == [BUILDER] and X.wakes(c, built, MANAGER) == []
    reading = repr(health.never_stuck_reading(c))
    assert not any(title in reading for title in ("invoices", "salary review"))


def test_a_bot_whose_ok_a_stage_needs_is_woken_beside_the_owner_and_a_lost_wake_of_it_breaks_a_rule(c, general, later):
    """A stage needs the owner's work and the reviewer's OK: both have a turn from the start, so both are woken, the
    reviewer once for the stage's ask (keyed by its requirement). The next pass writes a lost wake again, and a bot
    with a turn that was never told breaks rule 2 though the owner has a next try."""
    stages = (
        {
            "name": "Check",
            "owner": BUILDER,
            "requirements": [{"kind": "owner_done"}, {"kind": "ok", "person": REVIEWER, "line": "OK it"}],
        },
    )
    X.pipeline(c, "copy", "Copy", stages, manager=MANAGER)
    row = X.new_task(c, ANA, "Write the launch note", "copy")
    assert _queued(c, row["id"]) == [BUILDER, REVIEWER]
    assert _said(c, row["id"], REVIEWER) and _said(c, row["id"], REVIEWER)[-1] == "You are asked: OK it"
    asked = c.execute("SELECT id FROM requirements WHERE stage_id='copy-check' AND kind='ok'").fetchone()[0]
    assert [key for key, _ in X.wakes(c, row["id"], REVIEWER)] == [f"{row['id']}:{row['visit']['id']}:ask:{asked}"]
    lose = "DELETE FROM jobs WHERE state='queued' AND bot_id='reviewer' AND message_id IN (SELECT id FROM messages "
    lose += "WHERE wake_key LIKE ?)"
    c.execute(lose, (row["id"] + ":%",))
    later(seconds=10)
    assert _queued(c, row["id"]) == [BUILDER, REVIEWER]  # a lost wake is written again
    c.execute(lose, (row["id"] + ":%",))
    c.execute("DELETE FROM messages WHERE recipient_id=? AND wake_key LIKE ?", (REVIEWER, row["id"] + ":%"))
    # Never told at all (as before, when entry woke only the owner): the owner's own wake does not cover it.
    assert NS.rules_hold(c) == [f"2: task {row['id']} is {REVIEWER}'s turn with no run and no wake"]


def test_the_rules_check_reads_a_persons_needs_you_once_and_finds_each_task_in_it_by_its_id(c, general, monkeypatch):
    """Speed: one person with 5,000 tasks in Needs you. The check reads the list once per reading and indexes it by
    task, so each task is found by its id: a scan of the whole list for every task was 25 million looks."""
    tasks = [X.new_task(c, ANA, title, assignee=ANA)["id"] for title in ("Call the bank", "Sign the lease", "Pay rent")]
    assert NS.rules_hold(c) == []
    reads = {"needs": 0, "items": 0}

    class Item(dict):
        def get(self, key, default=None):
            reads["items"] += 1
            return super().get(key, default)

        def __getitem__(self, key):
            reads["items"] += 1
            return super().__getitem__(key)

    real = W.needs_by_person

    def needs(conn):
        reads["needs"] += 1
        found = [Item(item) for item in real(conn).get(ANA, [])]
        return {ANA: found + [Item(kind="task", task_id=f"other-{n}") for n in range(5_000 - len(found))]}

    monkeypatch.setattr(NS.W, "needs_by_person", needs)
    assert NS.rules_hold(c) == []
    assert reads["needs"] == 1
    assert reads["items"] <= 5_000 + 10 * len(tasks), reads  # each item looked at once, not once per task


def _company_where_only_a_group_reads(c):
    """A real company shape: every bot reports to Bo, who can no longer sign in. Ana owns the company and is above
    nobody's bots; Cy is in the Ops group. Neither reads a private task of the bots' until `group:ops` is on its reader
    list, and then Cy does, through the group only."""
    from backend import access as Access
    from backend.views import roster

    for slug, name in (("bo", "Bo"), ("cy", "Cy")):
        c.execute("INSERT INTO humans(id,name,email) VALUES(?,?,?)", (slug, name, f"{slug}@acme.example"))
    whole = roster(c)
    people = [*whole["people"], {"id": "bo", "name": "Bo"}, {"id": "cy", "name": "Cy", "team": "ops"}]
    Access.save_roster(c, {**whole, "people": people, "org_groups": {"ops": {"name": "Ops"}}})
    c.execute("UPDATE bot_config SET reports_to='human:bo'")
    X.no_sign_in(c, "human:bo")


@pytest.mark.parametrize("paused", [False, True], ids=["its-bot-runs", "no-bot-can-run"])
def test_a_private_task_no_person_can_read_goes_to_no_one_and_health_counts_it_without_naming_it(
    c, general, time_machine, paused
):
    """A bot asked for it, a bot has it, and no person who can act reads it (the bots' person, Bo, cannot sign in).
    When the Quiet floor finds it it nudges its bot and stays with it: nobody is made a reader, it is in nobody's Needs you, and the
    rules check reports it held for that cause. Health tells company counts to admins and details to people who can read the task.
    Once the Ops group, Cy's, is on its reader list, someone reads it and it is held no more; nobody is asked."""
    from backend import health

    def step(**delta):
        time_machine.shift(timedelta(**delta))
        return {key: n for key, n in NS.check(c).items() if n}

    _company_where_only_a_group_reads(c)
    made = H.task_create(c, REVIEWER, "Draft the salary review", "Only us.", BUILDER, private=True, lint=False)
    task_id = made["id"]
    assert H.task_readers(H.task(c, task_id)) == [BUILDER] and not NS._reads(c, ANA, E.task(c, task_id))
    X.ran(c, task_id, BUILDER)
    if paused:  # no bot can run it either: nobody is woken, and Health still holds it
        c.execute("UPDATE bots SET state='paused' WHERE id IN ('builder', 'manager')")
    assert step(days=3) == ({} if paused else {"flagged": 1})  # quiet three days: its own bot is nudged, no person
    assert _asked(c, task_id) == []
    held = c.execute("SELECT COUNT(*) FROM events WHERE action=? AND target=?", (NS.QUIET_UNREACHABLE, task_id))
    assert held.fetchone()[0] == 1
    if paused:
        assert _queued(c, task_id) == [] and step(days=30) == {}
        assert getattr(NS.rules_hold(c)[0], "held", False)
        return
    assert H.task_readers(H.task(c, task_id)) == [BUILDER] and X.wakes(c, task_id, MANAGER) == []
    assert all(n.get("task_id") != task_id for n in W.needs(c, ANA))  # its title is in nobody's list
    assert _states(c, task_id)[0] == ("bot", BUILDER)  # it stays with its bot
    X.ran(c, task_id, BUILDER)
    assert step(days=30) == {}  # nudged and recorded once
    broken = NS.rules_hold(c)
    assert broken == [f"3: private task {task_id} has no one who reads it to move it"]
    assert getattr(broken[0], "held", False)  # held for a cause, not a broken rule
    health.record_never_stuck(_Store(c))
    check = health._never_stuck_check(c, "0", full=True, filing=False)
    assert check["counts"]["no_one"] == 1 and check["counts"]["broken"] == 0 and check["status"] == "warn"
    assert task_id not in repr(check)
    readable = health._never_stuck_check(c, "1", full=False, filing=False)
    assert any(item["kind"] == "no_one" and item["task"] == task_id for item in readable["items"])
    # A person who reads it only through a group: found through the group's members, on the next pass.
    c.execute("UPDATE tasks SET readers=? WHERE id=?", (H._dump(["group:ops"]), task_id))
    cy = "human:cy"
    assert NS._reads(c, cy, E.task(c, task_id)) and not NS._reads(c, ANA, E.task(c, task_id))
    assert W.person_for(c, E.task(c, task_id)) == cy
    assert step(minutes=10) == {}  # someone reads it now, but a stall still asks no person
    assert _asked(c, task_id) == []
    assert NS.rules_hold(c) == []
    assert H.task_readers(H.task(c, task_id)) == ["group:ops"]  # nobody was added
    # The reading is hourly: a task closed since it was taken no longer counts, and an old reading says when it was
    # read (Globex rc.4: "14 can't run" stood after all 14 were done).
    E.move(c, task_id, E.CLOSED, REVIEWER, "Not needed", seen_version=H.task(c, task_id)["version"])
    time_machine.shift(timedelta(minutes=1))
    closed = health._never_stuck_check(c, "0", full=True, filing=False)
    assert closed["counts"]["no_one"] == 0 and closed["status"] == "ok" and closed["at"] == check["at"]
    assert "Read at" in closed["summary"] and "Read at" not in check["summary"]


class _Store:
    """One open connection as a store, for a reading recorded inside a test's transaction."""

    def __init__(self, conn):
        self.conn = conn

    def read_transaction(self):
        return _Here(self.conn)

    transaction = read_transaction


class _Here:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self.conn

    def __exit__(self, *exc):
        return False


def test_a_private_task_that_waits_on_someone_who_cannot_read_it_is_stuck_at_once_and_goes_to_a_person_who_can(
    c, general, later
):
    """Codex review 5, after creation: a stage edited to ask Ben, or a private task Ben is taken off, waits on someone
    who may not open it. That is stuck now, with no time to wait out: a person who reads it (`person_for`) has it in
    Needs you, which says whom to add under Who can see. Ben is told nothing: no wake, no
    Needs you row, no title."""
    stages = ({"name": "Draft", "owner": "assignee", "requirements": [{"kind": "owner_done"}]},)
    payroll = X.pipeline(c, "payroll", "Payroll", stages, manager=MANAGER)
    ben = "human:ben"
    made = H.task_create(c, ANA, "Salary bands", "Only us.", ANA, pipeline="payroll", private=True, lint=False)
    hers = made["id"]
    assert later(seconds=10) == {}
    # The pipeline is edited: Draft now asks Ben for an OK. Nothing tells the editor a private task is there.
    X.requirement(c, payroll["stages"]["Draft"], "ok", person=ben, line="OK the bands", position=1)
    assert later(seconds=10) == {}
    line = next(n["line"] for n in W.needs(c, ANA) if n.get("task_id") == hers)
    assert line == "Ben can't see this task"
    assert all(n.get("task_id") != hers for n in W.needs(c, ben))
    assert X.wakes(c, hers, ben) == [] and H.task_readers(H.task(c, hers)) == []
    assert later(minutes=10) == {}  # once
    # A bot's private task Ben could read, until Ben is taken off it.
    asks = (
        {"name": "Check", "owner": BUILDER, "requirements": [{"kind": "owner_done"}, {"kind": "ok", "person": ben}]},
    )
    X.pipeline(c, "pay", "Pay", asks, manager=MANAGER)
    made = H.task_create(c, ANA, "Bonus pool", "Only us.", BUILDER, pipeline="pay", private=True, readers=[ben])
    shared = made["id"]
    assert any(n.get("task_id") == shared for n in W.needs(c, ben))
    later(seconds=10)
    H.set_task_readers(c, ANA, shared, remove=[ben])
    assert all(n.get("task_id") != shared for n in W.needs(c, ben))
    assert later(seconds=10) == {}
    line = next(n["line"] for n in W.needs(c, ANA) if n.get("task_id") == shared)
    assert line == "Ben can't see this task"
    assert NS.rules_hold(c) == []
    H.set_task_readers(c, ANA, shared, add=[ben])  # Ana shares it again: Ben's OK is his
    assert any(n.get("task_id") == shared and n["kind"] == "ask" for n in W.needs(c, ben))


def test_a_bot_whose_own_pr_checks_are_running_has_not_stopped_early(c, general, later):
    """Its PR's checks are running: the turn is GitHub's, so no wake is sent however long the checks run (under
    GitHub's 2-hour silence). Checks that finish failed give the turn back and the owner is woken, once."""
    from backend import item_metadata as IM
    from backend.tests.helpers import stage_inputs as T

    build = {"name": "Build", "owner": BUILDER, "requirements": [X.github("pr_open"), X.github("checks_pass")]}
    X.github_installed(c)
    X.pipeline(c, "eng", "Engineering", (build,), manager=MANAGER)
    task_id = X.new_task(c, ANA, "Add a login page", "eng")["id"]
    T._link_pr(c, task_id, 12, "a" * 40)  # the bot's run links its PR, whose checks are pending
    X.ran(c, task_id, BUILDER)
    for gap in (120, 900, 3000):
        assert later(seconds=gap) == {}
    assert _queued(c, task_id) == []
    assert _states(c, task_id) == [("source", "github")]
    key = f"{T.REPO}#12"
    IM.save(c, "github", "pr", key, {**IM.get(c, "github", "pr", key)["fields"], "checks_state": "failure"}, 1)
    assert _states(c, task_id) == [("bot", BUILDER)]
    assert later(seconds=1) == {"woken": 1} and _queued(c, task_id) == [BUILDER]  # the turn came back: told once
    assert _said(c, task_id, BUILDER)[-1] == "This task changed since your last run and is not finished. Carry on."
    X.ran(c, task_id, BUILDER)
    assert later(seconds=E.FIRST_TRY_S) == {} and later(hours=1) == {}


def test_a_redo_runs_its_tasks_in_chunks_with_before_and_after_steps():
    redo = NS.Redo()
    redo.tasks = ["t1", "t2", "t3"]
    redo.steps = {"close_stale", "room"}
    parts = redo.chunks(2)
    assert [p.tasks for p in parts] == [["t1", "t2"], ["t3"]]
    assert "close_stale" in parts[0].steps and "room" in parts[-1].steps
