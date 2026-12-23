"""Wave 43B: eliminate redundant runner hot-path queries in renew, inputs and task_quarantine."""

from __future__ import annotations

import pytest

from backend import fleet_runner_routes as FR
from backend import holds
from backend import hubdb as H
from backend import task_quarantine
from backend.execution import Execution
from backend.store import Problem
from backend.tests.helpers.api import post, setup_attempt


def test_fresh_renew_reads_attempt_once_and_records_contact_once(api, monkeypatch):
    machine, _, attempt = setup_attempt(api)
    aid = attempt["id"]
    post(api, f"attempts/{aid}/started", {"thread_id": "s-w43b-1"}, machine["token"])

    execution = api.app.state.execution
    contacts = 0
    orig_contact = execution.record_contact

    def counted_contact(now):
        nonlocal contacts
        contacts += 1
        return orig_contact(now)

    monkeypatch.setattr(execution, "record_contact", counted_contact)

    sql_seen: list[str] = []
    store = api.app.state.store
    orig_rt = store.read_transaction

    class _TracedRT:
        def __init__(self, inner):
            self._inner = inner
            self._c = None

        def __enter__(self):
            c = self._inner.__enter__()
            self._c = c
            c.set_trace_callback(sql_seen.append)
            return c

        def __exit__(self, exc_type, exc, tb):
            if self._c is not None:
                self._c.set_trace_callback(None)
            return self._inner.__exit__(exc_type, exc, tb)

    monkeypatch.setattr(store, "read_transaction", lambda *a, **kw: _TracedRT(orig_rt(*a, **kw)))

    res = post(api, f"attempts/{aid}/renew", {}, machine["token"], key="w43b-renew-fresh")
    assert not res.get("stop") and "lease_until" in res
    assert contacts == 1
    attempt_queries = [q for q in sql_seen if "FROM attempts a JOIN assignments" in q]
    assert len(attempt_queries) == 1, attempt_queries
    # Quarantine probe must not use a correlated subquery on attempts when row has bot_id.
    assert not any("bot_id=(SELECT bot_id FROM attempts" in q for q in sql_seen), sql_seen


def test_idle_inputs_empty_poll_reuses_cached_attempt_row(api, monkeypatch):
    machine, _, attempt = setup_attempt(api)
    aid = attempt["id"]
    post(api, f"attempts/{aid}/started", {"thread_id": "s-w43b-2"}, machine["token"])

    sql_seen: list[str] = []
    store = api.app.state.store
    orig_rt = store.read_transaction

    class _TracedRT:
        def __init__(self, inner):
            self._inner = inner
            self._c = None

        def __enter__(self):
            c = self._inner.__enter__()
            self._c = c
            c.set_trace_callback(sql_seen.append)
            return c

        def __exit__(self, exc_type, exc, tb):
            if self._c is not None:
                self._c.set_trace_callback(None)
            return self._inner.__exit__(exc_type, exc, tb)

    monkeypatch.setattr(store, "read_transaction", lambda *a, **kw: _TracedRT(orig_rt(*a, **kw)))

    res = post(api, f"attempts/{aid}/inputs", {}, machine["token"], key="w43b-inputs-idle")
    assert res["messages"] == []
    assert not any(q.startswith("SELECT bot_id FROM attempts") for q in sql_seen), sql_seen
    attempt_queries = [q for q in sql_seen if "FROM attempts a JOIN assignments" in q]
    assert len(attempt_queries) == 1, attempt_queries

    # _empty_poll with no attempt_id skips DB read and returns True.
    with store.read_transaction() as c:
        sql_seen.clear()
        assert FR._empty_poll(c, {"messages": []}) is True
        assert sql_seen == []


def test_task_quarantine_for_attempt_fast_path_and_id_only_fallback(api):
    machine, _, attempt = setup_attempt(api)
    aid = attempt["id"]
    store = api.app.state.store

    with store.read() as c:
        row = Execution._attempt_row(c, aid)
        assert row is not None

        seen: list[str] = []
        c.set_trace_callback(seen.append)
        try:
            assert task_quarantine.for_attempt(c, row) is None
        finally:
            c.set_trace_callback(None)
        assert len(seen) == 1
        assert "AND bot_id='" in seen[0]
        assert "(SELECT bot_id FROM attempts" not in seen[0]

        # Caller passing only {"id": aid} falls back to the subquery cleanly.
        seen.clear()
        c.set_trace_callback(seen.append)
        try:
            assert task_quarantine.for_attempt(c, {"id": aid}) is None
        finally:
            c.set_trace_callback(None)
        assert len(seen) == 1
        assert "(SELECT bot_id FROM attempts WHERE id=" in seen[0]


def test_renew_if_fresh_error_and_quarantine_stop_paths(api):
    machine, _, attempt = setup_attempt(api)
    aid = attempt["id"]
    post(api, f"attempts/{aid}/started", {"thread_id": "s-w43b-3"}, machine["token"])
    store = api.app.state.store
    execution = api.app.state.execution

    from backend.auth import Identity

    wrong_runner = Identity("runner:other", "runner", runner_id="other")
    with store.read_transaction() as c:
        with pytest.raises(Problem) as exc:
            execution.renew(c, wrong_runner, aid, if_fresh=True)
        assert exc.value.status == 403

    # Scoped quarantine on the attempt's conversation makes renew(if_fresh=True) return None so the write path records Stop.
    runner = Identity(f"runner:{machine['runner_id']}", "runner", runner_id=machine["runner_id"])
    with store.transaction() as c:
        row = Execution._attempt_row(c, aid)
        msg = H.message(c, row["job_message_id"])
        holds.put(
            c,
            holds.QUARANTINE,
            "conversation",
            msg["conversation_id"],
            actor="human:ana",
            bot_id=row["bot_id"],
            reason="test quarantine",
        )
    with store.read_transaction() as c:
        assert execution.renew(c, runner, aid, if_fresh=True) is None

    # Full renew under write transaction records stop and returns stop=True.
    ans = post(api, f"attempts/{aid}/renew", {}, machine["token"], key="w43b-renew-q")
    assert ans["stop"] is True
