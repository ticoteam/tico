"""A completion runs under the single write lock, once a turn: a turn that completed pays for no statement whose answer
only a failed, interrupted or limited one uses, and each of those still gets it."""

import sys
from types import SimpleNamespace

import pytest

from backend import execution, execution_limits, limits, wake_rules
from backend.store import H
from backend.tests.helpers.api import claim, post, setup_attempt
from backend.tests.helpers.claim_statements import traced
from backend.tests.helpers.execution_review import job_state
from backend.tests.helpers.login_holds import RATE_LIMIT, at, limit, signed_in, two_bots
from backend.tests.helpers.task_lanes import new_task, task_bot

SHELL = ("tool", {"tool": "exec_command", "status": "started", "item_id": "shell", "summary": "ls"})
SAID = ("message", {"text": "Halfway there."})
CAPACITY = "Selected model is at capacity. Please try a different model."


def counted(monkeypatch, owner, name, result=None):
    """The calls `complete` itself makes to `owner.name`, which still answers (with `result` when one is given)."""
    calls, original = [], getattr(owner, name)

    def spy(*args, **kwargs):
        if sys._getframe(1).f_code.co_filename.endswith("execution_complete.py"):
            calls.append(args)
        return original(*args, **kwargs) if result is None else result

    monkeypatch.setattr(owner, name, spy)
    return calls


def finish(api, machine, attempt, events, **body):
    """Start the turn, upload `events` and complete it."""
    path = f"attempts/{attempt['id']}/"
    post(api, path + "started", {"thread_id": "saved-thread"}, machine["token"])
    rows = [{"seq": n, "kind": kind, "payload": payload} for n, (kind, payload) in enumerate(events, 1)]
    if rows:
        post(api, path + "events", {"events": rows}, machine["token"])
    return post(api, path + "complete", {"last_seq": len(rows), **body}, machine["token"])


def inside_complete(api, monkeypatch, seen):
    """The statements `Execution.complete` runs, cut out of all the request's (`seen`)."""
    ran, original = [], execution.Execution.complete

    def cut(self, *args, **kwargs):
        first = len(seen)
        try:
            return original(self, *args, **kwargs)
        finally:
            ran.extend(s for s in seen[first:] if not s.startswith("--"))  # a trigger's own lines are its statement's

    monkeypatch.setattr(execution.Execution, "complete", cut)
    return ran


def test_a_completed_turn_runs_none_of_the_statements_only_other_endings_use(api, monkeypatch):
    machine = task_bot(api, lanes=True)
    task = new_task(api, "Draft the price page")
    attempt = claim(api, machine)
    names = ("limit_errors", "continuation_thread", "run_limit_minutes")
    unused = [counted(monkeypatch, execution, name) for name in names]
    holds = []
    monkeypatch.setattr(execution, "own_login_hold", lambda *args: holds.append(args) or {})
    with traced(api) as seen:
        ran = inside_complete(api, monkeypatch, seen)
        finish(api, machine, attempt, [SHELL, SAID], outcome="completed", text="Drafted sections 1-2.")
    assert ran and unused == [[], [], []] and holds == []
    for start in (
        "SELECT payload FROM attempt_events",  # limit_errors
        "SELECT 1 FROM attempts WHERE id=",  # acted
        "SELECT state,stop_requested_at,result FROM attempts",  # run_limit_minutes
        execution_limits.CONTINUATION_SQL.split(" WHERE ")[0],
        "SELECT slot FROM jobs",
    ):
        assert not [s for s in ran if s.startswith(start)], start
    assert not [s for s in ran if s.startswith("SELECT created_at") and "trigger IS NOT NULL" in s]  # on `row` already
    assert not [s for s in ran if "FROM task_tags" in s]
    assert len([s for s in ran if s.startswith("SELECT") and "gateway-attempt:" in s]) == 1
    # The checkpoint and its state are the ones a tagged read of the task gives.
    with api.app.state.store.read() as c:
        kept = H.task(c, task["id"])
        assert kept["checkpoint"] == "Drafted sections 1-2." and kept["checkpoint_by_id"] == "bot:ops"
        assert kept["checkpoint_state"] and kept["checkpoint_state"] == wake_rules.state_of(c, kept)


def test_a_run_limit_cut_is_reconciled_and_never_requeued_by_its_own_flags(api, monkeypatch):
    machine = task_bot(api, lanes=True)
    new_task(api, "Finish the saved branch")
    attempt = claim(api, machine)
    seen, original = [], execution.Execution.auto_reconcile

    def reconcile(self, c, **kwargs):
        state = c.execute("SELECT state FROM jobs WHERE id=?", (attempt["job_id"],)).fetchone()[0]
        seen.append((kwargs.get("attempt_id"), state))
        return original(self, c, **kwargs)

    monkeypatch.setattr(execution.Execution, "auto_reconcile", reconcile)
    cut = ("diagnostic", {"end_reason": "Timeout: max_run_minutes (60 minutes)"})
    # `yielded` alone would put the job straight back in the queue.
    finish(api, machine, attempt, [SHELL, SAID, cut], outcome="interrupted", text="Halfway there.", yielded=True)
    assert seen == [(attempt["id"], "uncertain")]


@pytest.mark.parametrize("acted", [False, True])
def test_a_limited_turn_gives_its_run_back_only_when_it_did_nothing(api, monkeypatch, acted):
    machine, _, attempt = setup_attempt(api)
    errors = counted(monkeypatch, execution, "limit_errors")
    threads = counted(monkeypatch, execution, "continuation_thread")
    given_back = counted(monkeypatch, limits, "release_action")
    events = [*([SHELL] if acted else []), ("error", {"error": "Usage limit", "limit": True})]
    finish(api, machine, attempt, events, outcome="failed", limited=True, failure=RATE_LIMIT, text="")
    assert job_state(api, attempt["job_id"]) == "queued"
    assert len(given_back) == (0 if acted else 1)
    assert len(errors) == 1 and len(threads) == 1  # read once, however many rules ask


@pytest.mark.parametrize("continued,expected", [(None, "queued"), ("saved-thread", "uncertain")])
def test_a_busy_model_holds_only_a_turn_that_was_already_a_continuation(api, monkeypatch, continued, expected):
    machine, _, attempt = setup_attempt(api)
    counted(monkeypatch, execution, "continuation_thread", continued)
    events = [("error", {"error": CAPACITY, "limit": True})]
    finish(api, machine, attempt, events, outcome="failed", limited=True, text="")
    assert job_state(api, attempt["job_id"]) == expected


def test_an_empty_interrupted_fallback_waits_for_the_reset(api, monkeypatch):
    machine = two_bots(api, monkeypatch)
    post(api, "chat/ops", {"text": "Work to finish"})
    limit(
        api,
        machine,
        claim(api, machine, bot="ops"),
        errors=("Usage limit",),
        limit_resets_at="2026-10-19T02:15:00Z",
    )
    at(monkeypatch, "2026-10-19T02:00:00.000000Z", api)
    signed_in(api, machine, ["ops", "finance"], ["codex"])
    fallback = claim(api, machine, bot="ops")
    events = [("status", {"tool_events": True}), ("diagnostic", {"interruption_complete": True})]
    finish(api, machine, fallback, events, outcome="interrupted", primary_held=True, fallback="codex", text="")
    assert job_state(api, fallback["job_id"]) == "queued"


def test_only_an_empty_interrupted_fallback_reads_the_logins_hold(monkeypatch):
    holds = []
    monkeypatch.setattr(execution, "own_login_hold", lambda *args: holds.append(args) or {})
    empty = {"outcome": "interrupted", "primary_held": True, "fallback": "codex", "text": ""}
    row = {"id": "a", "bot_id": "ops", "job_id": "j", "started_at": None}
    for other in ({"outcome": "completed"}, {"primary_held": False}, {"fallback": None}, {"text": "Partial work"}):
        result = SimpleNamespace(**{**empty, **other})
        assert execution.empty_fallback_interruption(None, None, row, result) is False
    assert holds == []
    assert execution.empty_fallback_interruption(None, None, row, SimpleNamespace(**empty)) is False  # no hold stands
    assert len(holds) == 1


def test_a_checkpoint_is_refused_only_over_another_private_task(api, monkeypatch):
    mine, other = new_task(api, "Draft the price page"), new_task(api, "Read the budget")
    carried = {mine["id"], other["id"], "deleted-task"}
    monkeypatch.setattr(execution.privacy, "attempt_tasks", lambda c, aid: set(carried))
    with api.app.state.store.transaction() as c:
        for private, safe in ((0, True), (1, False)):
            c.execute("UPDATE tasks SET private=? WHERE id=?", (private, other["id"]))
            assert execution.checkpoint_safe(c, "attempt", mine) is safe
