"""A settled server's background loops take no write lock. Each loop polls every few seconds; a pass that finds nothing
to do and still opens store.transaction() (BEGIN IMMEDIATE) queues every request's write behind it for nothing, all day.
On a settled company (no active issue-sync pair, no webhook send due, no GitHub wake due and the check recompute done,
no queued automation run, planner statistics already taken) one pass of each loop, after a first pass that settles it,
begins no write transaction. Each guard also shows the loop still writes once there is work, so a loop that stopped
working cannot pass for an idle one.

Writes are counted twice over: each store.transaction() entered, and each BEGIN IMMEDIATE on any connection the store
lends (a write begun without store.transaction too), both for the calling thread's measured block only
(helpers/statement_scope), not the app's own background threads. Fictional company only (Acme)."""

import sqlite3
from collections.abc import Generator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from backend import github as G
from backend import heartbeat as HB
from backend import issue_sync as S
from backend import planner_stats
from backend import repositories as R
from backend import webhook_delivery as D
from backend.store import H
from backend.tests.helpers.statement_scope import belongs, measuring, recorder
from backend.tests.helpers.webhooks import make as make_hook, post as hook_post, sends


class Writes:
    """The statements and write transactions of one measured block, on any connection `store` lends."""

    def __init__(self, store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        self.statements: list[str] = []
        self.transactions = 0
        take, give, real = store._take, store._give, store.transaction  # noqa: SLF001 - every lent connection

        def traced() -> sqlite3.Connection:
            c = take()
            c.set_trace_callback(recorder(self.statements))
            return c

        def untraced(c: sqlite3.Connection) -> None:
            c.set_trace_callback(None)
            give(c)

        def transaction(*args: Any, **kwargs: Any) -> Any:
            if belongs(self.statements):
                self.transactions += 1
            return real(*args, **kwargs)

        monkeypatch.setattr(store, "_take", traced)
        monkeypatch.setattr(store, "_give", untraced)
        monkeypatch.setattr(store, "transaction", transaction)

    @contextmanager
    def measured(self) -> Generator["Writes"]:
        self.statements.clear()
        self.transactions = 0
        with measuring(self.statements):
            yield self

    def begun(self) -> int:
        return sum(1 for s in self.statements if s.lstrip().upper().startswith("BEGIN IMMEDIATE"))

    def none(self, loop: str, instead: str) -> None:
        assert self.transactions == 0 and self.begun() == 0, (
            f"Idle zero-write invariant: one idle pass of {loop} began {self.begun()} write transactions "
            f"({self.transactions} through store.transaction()) on a settled company. {instead}"
        )


def _fresh_issue_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    """The engine's worker state as after a start: its first turn sweeps from the first pair."""
    monkeypatch.setattr(S, "_state", {"store": None, "swept": None, "sweeping": False})


def test_an_idle_issue_sync_turn_and_sweep_write_nothing_and_a_moved_log_still_moves_the_cursor(api, monkeypatch):
    store = api.app.state.store
    _fresh_issue_sync(monkeypatch)
    S.step(store, clock=lambda: 0.0)  # the first turn: the cursor and a fresh sweep's
    writes = Writes(store, monkeypatch)
    with writes.measured():
        S.step(store, clock=lambda: 1.0)  # a turn between sweeps
        S.step(store, clock=lambda: 1.0 + S.SWEEP_S)  # a turn with its sweep page due
    writes.none(
        "issue_sync.step (wake, rung, settled and a sweep page)",
        "With no active pair, a change log the cursor already covers and a sweep page that ends where it began, read "
        "the cursor and the log's bounds and return: issue_sync.wake writes only when the cursor would move, "
        "issue_sync.sweep only when its stored page would change.",
    )
    with store.transaction() as c:  # any write to the log
        c.execute("INSERT INTO changes(topic, kind, created_at) VALUES ('threads', 'x', ?)", (H.now(),))
    with writes.measured():
        S.wake(store)
    assert writes.transactions == 1, "a moved change log still carries the cursor forward"


def _wake_statements(api: Any, monkeypatch: pytest.MonkeyPatch, rows: int) -> list[str]:
    """The statements of one idle issue_sync.wake over a change log of about `rows` rows the cursor already covers."""
    store = api.app.state.store
    with store.transaction() as c:
        c.executemany("INSERT INTO changes(topic, kind, created_at) VALUES ('threads', 'x', ?)", [(H.now(),)] * rows)
    S.wake(store)  # the cursor to the log's end
    writes = Writes(store, monkeypatch)
    with writes.measured():
        assert S.wake(store) == ([], False)
    writes.none(
        "issue_sync.wake",
        "An idle wake whose cursor is at the log's end returns before store.transaction().",
    )
    monkeypatch.undo()
    return writes.statements


def _scans(api: Any, statements: list[str]) -> list[str]:
    with api.app.state.store.read() as c:
        return [
            f"{sql} -> {row[3]}"
            for sql in statements
            if "changes" in sql and sql.lstrip().upper().startswith("SELECT")
            for row in c.execute("EXPLAIN QUERY PLAN " + sql)
            if str(row[3]).startswith("SCAN") and "changes" in str(row[3])
        ]


def test_an_idle_issue_sync_wake_seeks_the_change_logs_bounds_however_long_the_log(api, monkeypatch):
    small = _wake_statements(api, monkeypatch, 10)
    large = _wake_statements(api, monkeypatch, 600)
    assert len(large) == len(small), (
        f"Idle issue_sync.wake took {len(large)} statements over a 610-row change log against {len(small)} over 10: "
        "an idle wake reads the cursor, the log's two bounds and whether a pair is live, the same few statements "
        "however long the log."
    )
    scanned = _scans(api, large)
    assert not scanned, (
        "Idle issue_sync.wake walked the whole change log: read its bounds as two rowid seeks "
        "((SELECT MIN(seq) FROM changes), (SELECT MAX(seq) FROM changes)), never MIN and MAX in one aggregate, which "
        f"scans every row on each idle turn. Plans: {scanned}"
    )


def test_an_idle_webhook_queue_takes_no_write_lock_and_a_due_send_is_still_claimed(api, monkeypatch):
    store = api.app.state.store
    hook = make_hook(api, events=["custom.*"])
    hook_post(api, f"webhooks/{hook['id']}/send", {"type": "custom.acme"})
    (send,) = sends(api, hook["id"])
    early = H.shift(send["next_attempt_at"], seconds=-60)
    writes = Writes(store, monkeypatch)
    with writes.measured():
        assert D.claim(store, early) is None
        assert D.recover(store, early) == 0
        assert D.withhold(store, early) == 0
    writes.none(
        "webhook_delivery (claim, recover, withhold) with no send due",
        "Read the queue first and open store.transaction() only when a send is due, a claim is stale or a rehearsal "
        "withholds one (webhook_delivery.claim/recover/withhold).",
    )
    with writes.measured():
        claimed = D.claim(store, H.now())
    assert claimed and claimed.id == send["id"] and writes.transactions == 1, "a due send is still claimed"


def test_an_idle_github_sync_takes_no_write_lock_and_a_due_wake_still_flushes(api, monkeypatch):
    for name in (
        "refresh_deployed_tasks",
        "refresh_pending_checks",
        "refresh_queue_removals",
        "refresh_conflicts",
        "refresh_finished_task_prs",
        "reconcile_worktree_prs",
    ):
        monkeypatch.setattr(G, name, lambda app: None)  # GitHub's own API: nothing to call here
    store = api.app.state.store
    ctx: Any = SimpleNamespace(app=api.app, store=store)  # the two fields github_sync reads of a beat's Context
    HB.github_sync(ctx)  # the first poll runs the once-only check recompute
    with store.transaction() as c:  # a burst not due yet
        R.save_metadata(c, "github-task-wake:t-later", {"due": H.shift(H.now(), minutes=5), "items": ["x"]})
    writes = Writes(store, monkeypatch)
    with writes.measured():
        HB.github_sync(ctx)
    writes.none(
        "heartbeat.github_sync",
        "Read github.wakes_due and github.checks_recomputed first; open store.transaction() only to flush a due "
        "burst or run the once-only recompute.",
    )
    with store.transaction() as c:
        R.save_metadata(c, "github-task-wake:t-now", {"due": H.shift(H.now(), minutes=-1), "items": ["x"]})
    with writes.measured():
        HB.github_sync(ctx)
    assert writes.transactions == 1, "a due burst is still flushed, in one write"


def test_an_idle_automation_drain_takes_no_write_lock_and_a_queued_run_is_still_claimed(api, monkeypatch):
    store = api.app.state.store
    hub = store.automations
    with store.read() as c:
        assert not c.execute("SELECT 1 FROM automation_runs WHERE status='queued'").fetchone()
    hub.drain()
    writes = Writes(store, monkeypatch)
    with writes.measured():
        assert hub.drain() == 0
    writes.none(
        "the automations drain (Automations.drain: claim and Workspace mail)",
        "See an empty queue on a read (SELECT 1 FROM automation_runs WHERE status='queued' LIMIT 1) and take the "
        "write lock only to claim a run; automations.tick's own write is the scheduler's, not the drain's.",
    )
    with store.transaction() as c:  # a run queued for an automation that does not exist claims and ends at once
        c.execute(
            "INSERT INTO automation_runs(id, automation_id, version, status, started_at) VALUES ('run-guard', 'gone', 1, 'queued', ?)",
            (H.now(),),
        )
    with writes.measured():
        hub.claim()
    assert writes.transactions >= 1, "a queued run is still claimed under the write lock"


def _full_pass_due(store: Any) -> None:
    """The weekly full pass last ran eight days ago: an hourly pass would run it now."""
    with store.transaction() as c:
        c.execute(
            "INSERT OR REPLACE INTO registry_metadata(key, value) VALUES(?, ?)",
            (planner_stats.FULL_KEY, (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()),
        )


def test_a_start_analyses_only_what_is_stale_and_never_the_full_pass_due(api, monkeypatch):
    store = api.app.state.store
    planner_stats.refresh(store, min_bytes=0, start=True)  # a first start: what was never analysed
    _full_pass_due(store)
    with store.read() as c:
        # What this SQLite still names after a pass: nothing on 3.50 and later (the images run 3.54). SQLite 3.45
        # (Ubuntu 24.04's) gives an empty partial index no sqlite_stat1 row, so its table is named on every pass.
        left = planner_stats.stale(c)
    writes = Writes(store, monkeypatch)
    with writes.measured():
        analysed = planner_stats.refresh(store, min_bytes=0, start=True)
    assert analysed == len(left) and writes.transactions == writes.begun() == len(left), (
        f"Idle zero-write invariant: planner_stats.refresh(start=True) with the weekly full pass due analysed "
        f"{analysed} tables in {writes.begun()} write transactions ({writes.transactions} through store.transaction()) "
        f"where only {len(left)} were stale ({left}). A start analyses only stale tables (never analysed, an index "
        "with no sqlite_stat1 row, or PRAGMA optimize's tenfold change); the weekly full pass waits for an hourly "
        "pass and never runs on a start (planner_stats.refresh: `every = every or (not start and _full_due(...))`)."
    )
    with writes.measured():
        assert planner_stats.refresh(store, min_bytes=0) > 0
    assert writes.transactions > 0, "the hourly pass still runs the full pass when it is due"
