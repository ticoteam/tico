"""The one rate limiter (backend/limits.py) and the runs it defers: windows, all-or-nothing takes, idempotent charges,
exact readmit times, a person's own act, the claim's deferral behind a visible `limited` hold, and its way out.

Synthetic rows only (backend/tests/helpers/engine.py, helpers/api.py): the fictional company Acme.
"""

import importlib
import sqlite3
from datetime import datetime, timezone

import pytest

from backend import holds, limits, task_wakes, turn_budgets, wake_presets
from backend.item_sources import github
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import assign, claim, get, post, ready, runner
from backend.tests.helpers.run_failures import at, complete, setup as budget_setup

ANA = X.ANA
BUILDER = "bot:builder"
START = datetime(2030, 1, 7, 9, 0, tzinfo=timezone.utc)
T0 = 1_900_000_000_000  # ms
ACT = "test.act"  # an action with no ceilings of its own: each test names its windows


@pytest.fixture
def c(company, time_machine):
    time_machine.move_to(START, tick=False)
    with company.transaction() as conn:
        yield conn


@pytest.fixture
def general(c):
    X.bot(c, "builder")
    return X.pipeline(c)


def _hits(c, scope, action=ACT):
    return [
        r[0] for r in c.execute("SELECT at FROM limit_hits WHERE scope=? AND action=? ORDER BY at", (scope, action))
    ]


def test_each_window_fills_and_opens_again_exactly_when_its_oldest_hit_leaves(c):
    for window, seconds in limits.WINDOWS.items():
        scope, size = f"w:{window}", seconds * 1000
        caps = {ACT: {window: 2}}
        for n in range(2):
            assert isinstance(limits.take(c, f"{window}{n}", {scope: ACT}, overrides=caps, now_ms=T0 + n), limits.Admit)
        full = limits.take(c, f"{window}x", {scope: ACT}, overrides=caps, now_ms=T0 + 2)
        assert isinstance(full, limits.Limited) and full.readmit_at == T0 + size, window
        assert len(_hits(c, scope)) == 2  # a refused take records nothing
        assert isinstance(
            limits.take(c, f"{window}x", {scope: ACT}, overrides=caps, now_ms=T0 + size - 1), limits.Limited
        )
        assert isinstance(limits.take(c, f"{window}x", {scope: ACT}, overrides=caps, now_ms=T0 + size), limits.Admit)


def test_a_take_is_all_or_nothing_and_the_latest_window_sets_readmit(c):
    caps = {ACT: {"min": 1, "hr": 2}, "test.other": {"min": 5}}
    limits.take(c, "a", {"s:1": ACT}, overrides=caps, now_ms=T0)
    limits.take(c, "b", {"s:1": ACT}, overrides=caps, now_ms=T0 + 120_000)
    both = {"s:1": ACT, "s:2": "test.other"}
    held = limits.take(c, "c", both, overrides=caps, now_ms=T0 + 130_000)
    assert isinstance(held, limits.Limited)
    # The minute opens at b + 60s, the hour at a + 3600s: the run waits for both.
    assert {(o.window, o.readmit_at) for o in held.over} == {("min", T0 + 180_000), ("hr", T0 + 3_600_000)}
    assert held.readmit_at == T0 + 3_600_000 and held.first.window == "hr"
    assert "; room again from Mar 17, 18:47 UTC" in held.words()  # 18:46:40, to the minute it is surely open
    assert _hits(c, "s:2", "test.other") == []  # the free pair was not charged either


@pytest.mark.parametrize("readmit_at", [0, T0 // 1000], ids=["unset", "seconds"])
def test_limit_words_omit_an_invalid_retry_time(readmit_at):
    window = limits.Over("task:t1", "task.snooze", "day", 20, 20, readmit_at)
    limited = limits.Limited("snooze:t1", readmit_at, (window,))
    assert limited.words() == "20 snoozes in the last day (the limit is 20)"


def test_every_limited_action_has_a_name_its_words_use():
    assert limits.NAMES.keys() == limits.SEMANTICS.keys() == limits.CEILINGS.keys()


def test_the_same_action_id_is_never_charged_twice(c):
    caps = {ACT: {"hr": 1}}
    first = limits.take(c, "run-1", {"s:1": ACT}, overrides=caps, now_ms=T0)
    again = limits.take(c, "run-1", {"s:1": ACT}, overrides=caps, now_ms=T0 + 5)
    assert first.charged and isinstance(again, limits.Admit) and again.already  # admitted though the hour is full
    assert _hits(c, "s:1") == [T0]


def test_a_lowered_ceiling_waits_for_every_hit_above_it_to_leave(c):
    for n in range(5):
        limits.take(c, f"h{n}", {"s:1": ACT}, overrides={ACT: {"hr": 10}}, now_ms=T0 + n * 1000)
    held = limits.take(c, "next", {"s:1": ACT}, overrides={ACT: {"hr": 2}}, now_ms=T0 + 10_000)
    # 5 hits against 2: the fourth oldest (index 5 - 2) has to leave before there is room.
    assert isinstance(held, limits.Limited) and held.readmit_at == T0 + 3000 + 3_600_000
    assert held.first.count == 5 and held.first.limit == 2


def test_a_persons_own_act_always_passes_and_still_counts(c):
    caps = {ACT: {"hr": 2}}
    for n in range(2):
        limits.take(c, f"bot{n}", {"s:1": ACT}, overrides=caps, now_ms=T0 + n)
    mine = limits.take(c, "person", {"s:1": ACT}, person=True, overrides=caps, now_ms=T0 + 2)
    assert isinstance(mine, limits.Admit) and len(_hits(c, "s:1")) == 3  # counted, nothing wiped
    held = limits.take(c, "bot2", {"s:1": ACT}, overrides=caps, now_ms=T0 + 3)
    assert isinstance(held, limits.Limited) and held.readmit_at == T0 + 1 + 3_600_000


def test_an_unstarted_runs_hits_go_back_and_old_hits_are_pruned(c):
    limits.take(c, "old", {"s:1": ACT}, now_ms=T0 - (limits.KEEP_DAYS * 86_400_000) - 1)
    limits.take(c, "lease", {"s:1": ACT, "s:2": ACT}, now_ms=T0)
    assert limits.release_action(c, "lease") == 2
    assert limits.prune(c, T0) == 1 and _hits(c, "s:1") == []


def test_limits_prune_batches_deletes_across_short_store_transactions(api, monkeypatch):
    store = api.app.state.store
    old_ms = T0 - (limits.KEEP_DAYS * 86_400_000) - 1000
    with store.transaction() as c:
        for i in range(12):
            limits.take(c, f"old-{i}", {"s:batch": ACT}, now_ms=old_ms + i)
        limits.take(c, "keep-1", {"s:batch": ACT}, now_ms=T0)
    real_tx = store.transaction
    tx_count = 0

    def counting_tx(*a, **kw):
        nonlocal tx_count
        tx_count += 1
        return real_tx(*a, **kw)

    monkeypatch.setattr(store, "transaction", counting_tx)
    removed = limits.prune(store, T0, batch=5)
    assert removed == 12 and tx_count == 3
    with store.read() as c:
        assert _hits(c, "s:batch") == [T0]


def _start_job(c, task_id):
    return dict(
        c.execute(
            "SELECT j.* FROM jobs j JOIN messages m ON m.id=j.message_id WHERE m.wake_key LIKE ? AND j.state='queued'",
            (task_id + ":%",),
        ).fetchone()
    )


def _limited(until_ms, action="task.auto_run", scope="task:x"):
    return limits.Limited("a", until_ms, (limits.Over(scope, action, "min", 2, 2, until_ms),))


def test_a_deferred_run_is_never_the_batch_policys_and_comes_back_when_due(c, general, time_machine):
    row = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)
    job = _start_job(c, row["id"])
    until = limits.ms(H.now()) + 60_000
    hold = limits.defer_job(c, job, _limited(until), task_id=row["id"])
    assert (hold["kind"], hold["action"], hold["holdable_id"]) == ("limited", "task.auto_run", row["id"])
    kept = dict(
        c.execute("SELECT state, held, hold_until, hold_kind, wake_class FROM jobs WHERE id=?", (job["id"],)).fetchone()
    )
    assert kept["held"] == 1 and kept["hold_kind"] == "limited" and kept["hold_until"] == limits.iso(until)
    wake_presets.tick(c)
    wake_presets.replan(c, "builder")  # a profile change replans the batch holds: never this one
    assert (
        dict(
            c.execute(
                "SELECT state, held, hold_until, hold_kind, wake_class FROM jobs WHERE id=?", (job["id"],)
            ).fetchone()
        )
        == kept
    )
    time_machine.move_to(limits.iso(until), tick=False)
    wake_presets.tick(c)
    back = c.execute(
        "SELECT state, held, hold_until, hold_kind, wake_carrier FROM jobs WHERE id=?", (job["id"],)
    ).fetchone()
    assert tuple(back) == ("queued", 0, None, "", None)  # back to the claim, unbatched
    ended = c.execute("SELECT released_how FROM holds WHERE id=?", (hold["id"],)).fetchone()
    assert ended[0] == "expired"


@pytest.mark.parametrize("change", ["snoozed", "closed", "reassigned"])
def test_a_deferred_runs_limit_is_moot_once_its_task_snoozes_ends_or_changes_owner(c, general, change):
    from backend import task_engine as E

    X.bot(c, "reviewer")
    row = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)
    job = _start_job(c, row["id"])
    hold = limits.defer_job(c, job, _limited(limits.ms(H.now()) + 60_000), task_id=row["id"])
    if change == "snoozed":
        E.snooze(c, row["id"], ANA)
    elif change == "closed":
        E.move(c, row["id"], E.CLOSED, ANA, "Not needed")
    else:
        E.reassign(c, row["id"], "bot:reviewer", ANA)
    assert c.execute("SELECT released_how FROM holds WHERE id=?", (hold["id"],)).fetchone()[0] == "moot"
    # Back to the claim, whose engine check now drops it: never left held for a task that no longer wants it.
    assert c.execute("SELECT held, hold_kind FROM jobs WHERE id=?", (job["id"],)).fetchone()[:] == (0, "")
    assert not task_wakes.may_start(c, job["message_id"])
    if change == "snoozed":
        # The snooze's own drop canceled the engine's wake: the wake the snooze's end writes is the only one that runs.
        assert c.execute("SELECT state FROM jobs WHERE id=?", (job["id"],)).fetchone()[0] == "canceled"


def test_a_limited_hold_always_has_an_end_and_an_action(c):
    with pytest.raises(sqlite3.IntegrityError):
        c.execute(
            "INSERT INTO holds(id,kind,holdable_type,holdable_id,created_by_id,created_at,updated_at,action) "
            "VALUES('h1','limited','task','t1','keeper','x','x','task.auto_run')"
        )


def test_a_message_in_a_persons_name_they_did_not_type_is_charged_like_any_automatic_run(c, monkeypatch):
    monkeypatch.setitem(limits.CEILINGS["task.auto_run"], "min", 1)
    job = {"bot_id": "builder"}
    delegated = {"sender_id": ANA, "refs": {"via": "assistant"}}
    assert isinstance(turn_budgets.charge(c, job, delegated, "run-1", "t1", now_ms=T0), limits.Admit)
    assert _hits(c, "bot:builder", "bot.run") == [T0] and _hits(c, "task:t1", "task.auto_run") == [T0]
    held = turn_budgets.charge(c, job, delegated, "run-2", "t1", now_ms=T0 + 1)
    assert isinstance(held, limits.Limited) and held.action == "task.auto_run"
    typed = {"sender_id": ANA, "refs": {}}
    assert isinstance(turn_budgets.charge(c, job, typed, "run-3", "t1", now_ms=T0 + 2), limits.Admit)
    assert len(_hits(c, "bot:builder", "bot.run")) == 2  # the person's own run passed and counts for the bot
    assert len(_hits(c, "task:t1", "task.auto_run")) == 1  # and takes none of the task's automatic runs


def test_work_that_arrives_after_a_task_ended_says_so_once_a_day_in_its_history(c, general, time_machine):
    from backend import task_engine as E

    row = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)
    E.move(c, row["id"], E.CLOSED, ANA, "Not needed")

    def late():
        said = H.say(c, H.TICO_ACTOR, BUILDER, "News about the task.", refs={"task": row["id"]})
        return task_wakes.may_start_decision(c, said["id"])

    def lines():
        return c.execute(
            "SELECT count(*) FROM history_events WHERE subject_id=? AND kind='arrived_after_end'", (row["id"],)
        ).fetchone()[0]

    first = late()
    assert isinstance(first, task_wakes.Refuse) and first.reason == "task_ended" and lines() == 1
    assert isinstance(late(), task_wakes.Refuse) and lines() == 1  # the same day: no second line
    time_machine.move_to(H.shift(H.now(), days=1, seconds=1), tick=False)
    late()
    assert lines() == 2


def test_the_claim_defers_a_run_over_the_bots_pace_and_starts_it_when_the_minute_has_room(api, monkeypatch):
    monkeypatch.setitem(limits.CEILINGS["bot.run"], "min", 2)
    machine = budget_setup(api, monkeypatch, tasks=3)
    for _ in range(2):
        complete(api, machine, claim(api, machine))
    assert claim(api, machine) is None  # the third run waits for the minute
    with api.app.state.store.read() as c:
        waiting = c.execute("SELECT * FROM jobs WHERE bot_id='ops' AND state='queued'").fetchall()
        assert waiting and all(j["held"] == 1 and j["hold_kind"] == "limited" for j in waiting)  # kept, not canceled
        hold = c.execute("SELECT * FROM holds WHERE kind='limited' AND released_at IS NULL").fetchone()
        assert hold["action"] == "bot.run" and hold["until_at"] == H.shift(H.now(), seconds=60)
        assert c.execute("SELECT count(*) FROM attempts WHERE bot_id='ops'").fetchone()[0] == 2
    at(monkeypatch, api, H.shift(H.now(), seconds=61))
    with api.app.state.store.transaction() as c:
        wake_presets.tick(c)
    assert claim(api, machine)  # the deferred run starts


def test_a_bot_message_over_the_hour_is_refused_and_the_refused_one_is_not_counted(c, general):
    X.bot(c, "reviewer")
    conv = H.open_conversation(c, BUILDER, [BUILDER, "bot:reviewer"], subject="the blog")
    sent = [
        H.say(c, BUILDER, "bot:reviewer", f"line {n}", conversation_id=conv["id"])["id"] for n in range(H.CAP_PER_HOUR)
    ]
    with pytest.raises(H.Refused):
        H.say(c, BUILDER, "bot:reviewer", "one more", conversation_id=conv["id"])
    found = c.execute(
        "SELECT action_id FROM limit_hits WHERE scope=? AND action='bot.message'", (f"conv:{conv['id']}",)
    )
    assert sorted(r[0] for r in found) == sorted(sent)  # one hit per message written, by its id


def test_queue_again_is_paused_by_a_visible_limit_after_ten_a_day_and_a_person_still_passes(c, general):
    row = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)
    for _ in range(10):
        assert not github.paused_by_limit(c, row, BUILDER)
    assert github.paused_by_limit(c, row, BUILDER)
    hold = holds.get(c, holds.LIMITED, "task", row["id"], action="pr.requeue")
    assert hold and hold["until_at"] and "paused by a limit" in hold["reason"]
    assert not github.paused_by_limit(c, row, ANA)  # a person's own Queue again


def test_the_migration_carries_the_last_days_runs_into_the_bots_run_count(c, general):
    migration = importlib.import_module("backend.migrations.20261204081402_universal_rate_limits")
    for run, created in (("recent", H.now()), ("stale", "2000-01-01T00:00:00.000000Z")):
        c.execute(
            "INSERT INTO attempts(id, bot_id, created_at, state) VALUES (?, 'builder', ?, 'completed')", (run, created)
        )
    migration.up(c)
    migration.up(c)  # again: nothing twice
    found = c.execute("SELECT action_id, at FROM limit_hits WHERE scope='bot:builder' AND action='bot.run'").fetchall()
    assert [tuple(r) for r in found] == [("recent", limits.ms(H.now()))]


def _hits_of(c, action_id):
    return c.execute("SELECT scope, action FROM limit_hits WHERE action_id=?", (action_id,)).fetchall()


def test_a_run_refused_before_it_started_gives_both_its_limits_back(api):
    from backend import task_engine as E

    machine = runner(api, "ana")
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    tid = post(api, "tasks", {"owner": "ops", "title": "Plan the week", "body": "Draft it."})["id"]
    aid = claim(api, machine)["id"]
    with api.app.state.store.transaction() as c:
        assert {r[1] for r in _hits_of(c, aid)} == {"bot.run", "task.auto_run"}
        E.snooze(c, tid, ANA)
    post(api, f"attempts/{aid}/started", {"thread_id": "t-" + aid}, machine["token"], expected=409)
    post(api, f"attempts/{aid}/complete", {"outcome": "interrupted", "last_seq": 0}, machine["token"])
    with api.app.state.store.read() as c:
        assert c.execute("SELECT started_at FROM attempts WHERE id=?", (aid,)).fetchone()[0] is None
        assert _hits_of(c, aid) == []  # skipped before it started: nothing ran, nothing counts


def test_a_late_notice_the_claim_sweeps_away_says_so_in_the_tasks_history(api):
    from backend import task_engine as E

    machine = runner(api, "ana")
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    tid = post(api, "tasks", {"owner": "ops", "title": "Plan the week", "body": "Draft it."})["id"]
    with api.app.state.store.transaction() as c:
        E.move(c, tid, E.CLOSED, ANA, "Not needed")
        # A Tico notice about the task, written and queued after it ended (as a late reply's wake would be).
        late = H.new_id()
        c.execute(
            "INSERT INTO messages (id, conversation_id, sender_id, recipient_id, kind, body, refs, created_at) "
            "VALUES (?,?,?,'bot:ops','notice','Checks finished.',?,?)",
            (
                late,
                H.task(c, tid)["conversation_id"],
                H.TICO_ACTOR,
                '{"task": "%s", "wake_immediate": 1}' % tid,
                H.now(),
            ),
        )
        c.execute("INSERT INTO jobs (id, message_id, bot_id, created_at) VALUES (?,?,'ops',?)", (late, late, H.now()))
    assert claim(api, machine) is None
    with api.app.state.store.read() as c:
        swept = c.execute(
            "SELECT count(*) FROM events WHERE action='job.suppress' AND json_extract(detail,'$.task_id')=?", (tid,)
        ).fetchone()[0]
        lines = c.execute(
            "SELECT count(*) FROM history_events WHERE subject_id=? AND kind='arrived_after_end'", (tid,)
        ).fetchone()[0]
        assert swept and lines == 1


def test_messages_through_threads_count_without_being_refused_and_the_migration_keeps_the_last_hour(c, general):
    from backend import threads

    X.bot(c, "reviewer")
    conv = H.open_conversation(c, BUILDER, [BUILDER, "bot:reviewer"], subject="the blog")
    for n in range(H.CAP_PER_HOUR + 1):
        threads.post(c, BUILDER, conv["id"], f"line {n}", to_actor="bot:reviewer")
    scope = f"conv:{conv['id']}"
    assert len(_hits(c, scope, "bot.message")) == H.CAP_PER_HOUR + 1  # counted, and none refused
    c.execute("DELETE FROM limit_hits WHERE scope=?", (scope,))
    importlib.import_module("backend.migrations.20261204081402_universal_rate_limits").up(c)
    assert len(_hits(c, scope, "bot.message")) == H.CAP_PER_HOUR + 1  # the upgrade keeps the hour's count


def test_a_deferred_run_shows_its_rate_limit_and_when_it_starts_on_the_run_and_the_task(c, general):
    row = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)
    job = _start_job(c, row["id"])
    until = limits.ms(H.now()) + 600_000
    limits.defer_job(c, job, _limited(until), task_id=row["id"])
    held = dict(c.execute("SELECT * FROM jobs WHERE id=?", (job["id"],)).fetchone())
    assert holds.why(c, "builder", kinds=holds.SAVED, job=held) == holds.RATE_LIMITED
    label = holds.queued_reason(c, "builder", job=held)
    assert "rate limit" in label and limits.iso(until)[11:16] in label  # the run's label says until when
    assert task_wakes.task_cause(c, row["id"], BUILDER) == task_wakes.RATE_LIMITED  # the task card says why


def test_a_hold_with_jobs_past_one_ticks_share_stays_until_they_all_go_back(c, general, time_machine):
    from backend import task_engine as E

    row = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)
    first = _start_job(c, row["id"])
    until = limits.ms(H.now()) + 60_000
    hold = limits.defer_job(c, first, _limited(until), task_id=row["id"])
    for n in range(limits.READMIT_AT_MOST):
        message, at = H.new_id(), H.shift(H.now(), seconds=n + 1)
        c.execute(
            "INSERT INTO messages (id, conversation_id, sender_id, recipient_id, kind, body, refs, created_at) "
            "VALUES (?,?,?,?,'say',?,?,?)",
            (message, row["conversation_id"], ANA, BUILDER, f"More {n}", '{"task": "%s"}' % row["id"], at),
        )
        c.execute(
            "INSERT OR IGNORE INTO jobs (id, message_id, bot_id, state, created_at) VALUES (?,?,'builder','queued',?)",
            (message, message, at),
        )
        limits.defer_job(c, {"id": message, "bot_id": "builder"}, _limited(until), task_id=row["id"])
    time_machine.move_to(limits.iso(until), tick=False)
    assert len(limits.readmit_due(c)) == limits.READMIT_AT_MOST
    assert c.execute("SELECT released_at FROM holds WHERE id=?", (hold["id"],)).fetchone()[0] is None  # one still held
    # The one left for the next tick is still paused by the limit, on its run and on its task, though its time passed.
    left = dict(c.execute("SELECT * FROM jobs WHERE held=1 AND hold_kind='limited'").fetchone())
    assert "rate limit" in (holds.queued_reason(c, "builder", job=left) or "")
    assert task_wakes.task_cause(c, row["id"], BUILDER) == task_wakes.RATE_LIMITED
    E.snooze(c, row["id"], ANA)
    assert c.execute("SELECT released_how FROM holds WHERE id=?", (hold["id"],)).fetchone()[0] == "moot"
    assert not c.execute("SELECT 1 FROM jobs WHERE held=1 AND hold_kind='limited'").fetchone()  # none left stuck


def test_a_requeue_paused_by_its_limit_says_until_when_once(c, general):
    row = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)
    for _ in range(10):
        github.paused_by_limit(c, row, BUILDER)
    assert github.paused_by_limit(c, row, BUILDER) and github.paused_by_limit(c, row, BUILDER)
    limited = github.requeue_limit(c, row["id"])
    assert limited and limited["until"] == H.shift(H.now(), days=1) and "limit" in limited["reason"]
    lines = c.execute(
        "SELECT count(*) FROM history_events WHERE subject_id=? AND kind='pr_requeue_limited'", (row["id"],)
    ).fetchone()[0]
    assert lines == 1  # one line for the wait, not one per refused try


def test_the_prune_seeks_old_hits_by_time(c):
    plan = " ".join(str(r[3]) for r in c.execute("EXPLAIN QUERY PLAN DELETE FROM limit_hits WHERE at<?", (T0,)))
    assert "limit_hits_at" in plan, plan


@pytest.mark.parametrize("acted", [False, True])
def test_a_run_handed_back_before_it_started_gives_its_limits_back_only_if_it_did_nothing(api, acted):
    machine = runner(api, "ana")
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    post(api, "tasks", {"owner": "ops", "title": "Plan the week", "body": "Draft it."})
    aid = claim(api, machine)["id"]
    if acted:
        with api.app.state.store.transaction() as c:
            c.execute("UPDATE attempts SET writes=1 WHERE id=?", (aid,))  # it wrote before its start was acknowledged
    post(api, f"attempts/{aid}/complete", {"outcome": "interrupted", "last_seq": 0}, machine["token"])
    with api.app.state.store.read() as c:
        assert c.execute("SELECT state FROM attempts WHERE id=?", (aid,)).fetchone()[0] == "expired"  # handed back
        assert bool(_hits_of(c, aid)) is acted


def test_a_run_is_charged_to_its_engine_task_and_never_to_a_wake_keys_stray_prefix(c, general):
    row = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)
    assert task_wakes.charged_task(c, _start_job(c, row["id"])["message_id"]) == row["id"]
    stray = H.new_id()
    c.execute(
        "INSERT INTO messages (id, conversation_id, sender_id, recipient_id, kind, body, refs, created_at, wake_key) "
        "VALUES (?,?,?,?,'notice','News.','{}',?,?)",
        (stray, row["conversation_id"], H.TICO_ACTOR, BUILDER, H.now(), "not-a-task:x:owner:0"),
    )
    assert task_wakes.charged_task(c, stray) is None  # its key names no engine task: charged to none, as admitted
    assert task_wakes.charged_task(c, "no-such-message") is None


def test_limit_overrides_precedence_revisions_and_no_limit(c):
    from backend.store import Problem

    # Default ceiling for bot.run is 30/min (no unused hr/day).
    assert limits.CEILINGS["bot.run"] == {"min": 30}
    assert limits.ceilings("bot.run", scope="bot:ops", conn=c) == {"min": 30}

    # Company override overrides code default; expected_revision=0 succeeds for first write.
    r1 = limits.set_override(c, "company", "bot.run", "min", 5, "human:ana", expected_revision=0)
    assert r1["revision"] == 1
    assert limits.ceilings("bot.run", scope="bot:ops", conn=c) == {"min": 5}

    # Stale revision fails with 409.
    with pytest.raises(Problem) as exc:
        limits.set_override(c, "company", "bot.run", "min", 8, "human:ana", expected_revision=0)
    assert exc.value.status == 409

    # Per-scope override beats company override, and 0 means no limit.
    limits.set_override(c, "bot:ops", "bot.run", "min", 2, "human:ana", expected_revision=0)
    assert limits.ceilings("bot.run", scope="bot:ops", conn=c) == {"min": 2}
    assert limits.ceilings("bot.run", scope="bot:other", conn=c) == {"min": 5}
    for n in range(2):
        assert isinstance(limits.take(c, f"r{n}", {"bot:ops": "bot.run"}, now_ms=T0 + n), limits.Admit)
    assert isinstance(limits.take(c, "r2", {"bot:ops": "bot.run"}, now_ms=T0 + 2), limits.Limited)

    # Explicit per-pair override beats DB override.
    assert isinstance(
        limits.take(c, "r2", {"bot:ops": "bot.run"}, overrides={("bot:ops", "bot.run"): {"min": 0}}, now_ms=T0 + 2),
        limits.Admit,
    )

    # Clear per-scope override falls back to company override (5).
    with pytest.raises(Problem) as exc2:
        limits.clear_override(c, "bot:ops", "bot.run", "min", expected_revision=99)
    assert exc2.value.status == 409
    assert limits.clear_override(c, "bot:ops", "bot.run", "min", expected_revision=1) is True
    assert limits.clear_override(c, "bot:ops", "bot.run", "min") is False
    assert limits.ceilings("bot.run", scope="bot:ops", conn=c) == {"min": 5}


def test_mixed_semantics_refuse_beats_defer(c):
    # Hit a defer action with a long wait (1 hour) AND a refuse action with a short wait (1 min).
    caps = {
        "task.auto_run": {"hr": 1},  # DEFER
        "bot.message": {"min": 1},  # REFUSE
    }
    assert isinstance(
        limits.take(c, "a", {"task:1": "task.auto_run", "conv:1": "bot.message"}, overrides=caps, now_ms=T0),
        limits.Admit,
    )
    res = limits.take(c, "b", {"task:1": "task.auto_run", "conv:1": "bot.message"}, overrides=caps, now_ms=T0 + 1000)
    assert isinstance(res, limits.Limited)
    assert res.semantics == limits.REFUSE
    assert res.action == "bot.message"
    assert res.readmit_at == T0 + 3_600_000  # overall readmit still covers all full windows


def test_readmit_raised_bounded_batch_and_durable_continuation(c, general, monkeypatch):
    # Create 3 deferred jobs on the same task limited hold, set READMIT_AT_MOST=2 to verify bounded continuation.
    monkeypatch.setattr(limits, "READMIT_AT_MOST", 2)
    row = X.new_task(c, ANA, "Bounded readmit task", assignee=BUILDER)
    j1 = _start_job(c, row["id"])
    bot_id = j1["bot_id"]
    extra_jobs = [j1]
    for k in range(2):
        mid = H.new_id()
        jid = H.new_id()
        c.execute(
            "INSERT INTO messages (id, conversation_id, sender_id, recipient_id, kind, body, refs, created_at) "
            "VALUES (?,?,?,?,'message',?,'{}',?)",
            (mid, row["conversation_id"], ANA, BUILDER, f"Auto {k}", H.shift(H.now(), seconds=k + 1)),
        )
        c.execute(
            "INSERT INTO jobs (id, bot_id, message_id, state, created_at) VALUES (?,?,?,'queued',?)",
            (jid, bot_id, mid, H.shift(H.now(), seconds=k + 1)),
        )
        extra_jobs.append({"id": jid, "bot_id": bot_id})

    until_ms = limits.ms(H.shift(H.now(), hours=1))
    lim = _limited(until_ms, action="task.auto_run", scope=f"task:{row['id']}")
    for j in extra_jobs:
        hold = limits.defer_job(c, j, lim, task_id=row["id"])
    assert len(limits.json.loads(hold["details"])["jobs"]) == 3, (
        hold["details"],
        c.execute("SELECT id, state, held, hold_kind FROM jobs").fetchall(),
    )

    # Raising releases at most 2 jobs immediately; 3rd stays held with hold_until=now, hold stays OPEN!
    released1 = limits.readmit_raised(c, f"task:{row['id']}", "task.auto_run", "human:ana")
    assert len(released1) == 2
    open_hold = c.execute("SELECT released_at, released_how FROM holds WHERE id=?", (hold["id"],)).fetchone()
    assert open_hold["released_at"] is None  # hold stays open while 3rd job is still deferred

    # Next readmit_due tick finishes draining the 3rd job and closes the hold as `raised` by `human:ana`!
    released2 = limits.readmit_due(c)
    assert len(released2) == 1
    closed_hold = c.execute(
        "SELECT released_at, released_how, released_by_id FROM holds WHERE id=?", (hold["id"],)
    ).fetchone()
    assert closed_hold["released_at"] is not None
    assert closed_hold["released_how"] == "raised"
    assert closed_hold["released_by_id"] == "human:ana"


def test_defer_job_prunes_stale_job_link_from_other_open_limited_hold(c, general):
    # If job j1 was deferred under bot.run and later deferred under task.auto_run while bot.run's hold is still open
    # (holding another job j2), raising bot.run must NOT unhold j1.
    row = X.new_task(c, ANA, "Cross-hold task", assignee=BUILDER)
    j1 = _start_job(c, row["id"])
    mid2, jid2 = H.new_id(), H.new_id()
    c.execute(
        "INSERT INTO messages (id, conversation_id, sender_id, recipient_id, kind, body, refs, created_at) "
        "VALUES (?,?,?,?,'message','Second','{}',?)",
        (mid2, row["conversation_id"], ANA, BUILDER, H.shift(H.now(), seconds=1)),
    )
    c.execute(
        "INSERT INTO jobs (id, bot_id, message_id, state, created_at) VALUES (?,?,?,'queued',?)",
        (jid2, j1["bot_id"], mid2, H.shift(H.now(), seconds=1)),
    )
    until_ms = limits.ms(H.shift(H.now(), hours=1))
    bot_lim = _limited(until_ms, action="bot.run", scope="bot:builder")
    task_lim = _limited(until_ms, action="task.auto_run", scope=f"task:{row['id']}")
    limits.defer_job(c, j1, bot_lim, task_id=None)
    limits.defer_job(c, {"id": jid2, "bot_id": j1["bot_id"]}, bot_lim, task_id=None)
    # j1 moves to a task.auto_run hold: it is pruned from the still-open bot.run hold.
    limits.defer_job(c, j1, task_lim, task_id=row["id"])
    released = limits.readmit_raised(c, "bot:builder", "bot.run", "human:ana")
    assert released == [jid2]
    assert c.execute("SELECT held, hold_kind FROM jobs WHERE id=?", (j1["id"],)).fetchone()[:] == (1, "limited")


def test_every_ceiling_action_has_a_live_backend_caller():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    sources = "\n".join(
        p.read_text(encoding="utf-8", errors="ignore")
        for p in root.rglob("*.py")
        if "tests" not in p.parts and p.name != "limits.py"
    )
    for action in limits.CEILINGS:
        assert f'"{action}"' in sources or f"'{action}'" in sources, (
            f"Dead CEILINGS entry with no live caller: {action}"
        )


def test_decide_actions_are_centralized_and_isolated_from_reserved_gates(c, monkeypatch):
    # Dead watcher.wake ceiling is gone; every Decide action has explicit ceilings & semantics.
    assert "watcher.wake" not in limits.CEILINGS and "watcher.wake" not in limits.SEMANTICS
    for action in ("decide.call", "decide.rules", "decide.draft", "decide.screen", "decide.rank"):
        assert action in limits.CEILINGS and action in limits.SEMANTICS
    assert limits.SEMANTICS["decide.rank"] == limits.DEFER
    assert limits.CEILINGS["decide.rank"] == {"hr": 500, "day": 5_000}

    # Exhausting non-gate Decide ceilings never affects decide.gate or decide.gate_author.
    for action in ("decide.call", "decide.rules", "decide.draft", "decide.screen", "decide.rank"):
        monkeypatch.setitem(limits.CEILINGS, action, {"day": 1})
    for scope, action in (
        ("bot:ops", "decide.call"),
        ("rules:bots", "decide.rules"),
        ("bot:ops", "decide.draft"),
        ("bot:ops", "decide.screen"),
        ("inbox:human:ana", "decide.rank"),
    ):
        assert isinstance(limits.take(c, f"first:{action}", {scope: action}, now_ms=T0), limits.Admit)
        assert isinstance(limits.take(c, f"second:{action}", {scope: action}, now_ms=T0 + 1), limits.Limited)
    gate = limits.take(c, "gate:1", {"company": "decide.gate", "bot:ops": "decide.gate_author"}, now_ms=T0 + 2)
    assert isinstance(gate, limits.Admit)
