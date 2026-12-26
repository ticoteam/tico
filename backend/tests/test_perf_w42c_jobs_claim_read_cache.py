"""Wave 42C: enable read_cache snapshot in idle_claim, defer pre-queue reads in _candidate, and batch continuation checks."""

import json
from types import SimpleNamespace

from backend import execution, read_cache
from backend.auth import Identity
from backend.store import H
from backend.tests.helpers.api import headers, post
from backend.tests.helpers.claim_statements import seed, traced
from backend.tests.helpers.start_places import overload


def _runner_who(machine):
    return Identity(f"runner:{machine['runner_id']}", "runner", runner_id=machine["runner_id"])


def _trace(c, fn):
    seen = []
    c.set_trace_callback(seen.append)
    try:
        return fn(), seen
    finally:
        c.set_trace_callback(None)


def test_empty_queue_candidate_skips_pre_queue_reads(api):
    machine = seed(api, "empty", 2)
    store = api.app.state.store
    ex = api.app.state.execution
    with store.transaction() as c:
        bot_ids = [r[0] for r in c.execute("SELECT bot FROM assignments WHERE runner_id=?", (machine["runner_id"],))]
        c.execute("UPDATE jobs SET state='canceled' WHERE state='queued'")

    body = SimpleNamespace(bot=None, busy_lanes=[], busy_bots=[], start_places=True)
    with store.read_transaction() as c:
        who = _runner_who(machine)
        runner = ex.runner(c, who)
        # Empty queue: returns None before live_lanes, turns_here, usage_limits, subscriptions.context, claim_loads.
        found, seen = _trace(c, lambda: ex.candidate(c, who, body, runner))
        assert found is None
        for table in ("usage_limits", "model_subscriptions", "attempts"):
            assert not [s for s in seen if table in s], (table, seen)

    # Queued job exists, but bot_config row removed -> filtered out before pre-queue reads.
    machine2 = seed(api, "noconf", 1)
    with store.transaction() as c:
        cid_bot = c.execute("SELECT bot FROM assignments WHERE runner_id=?", (machine2["runner_id"],)).fetchone()[0]
        c.execute("DELETE FROM bot_config WHERE bot=?", (cid_bot,))
    with store.read_transaction() as c:
        who2 = _runner_who(machine2)
        runner2 = ex.runner(c, who2)
        found2, seen2 = _trace(c, lambda: ex.candidate(c, who2, body, runner2))
        assert found2 is None
        for table in ("usage_limits", "model_subscriptions", "attempts"):
            assert not [s for s in seen2 if table in s], (table, seen2)
    assert bot_ids


def test_idle_claim_runs_in_read_snapshot_and_rolls_back_on_return(api, monkeypatch):
    machine = seed(api, "snap", 2)
    store = api.app.state.store
    ex = api.app.state.execution
    seen_cache = []
    real_idle = ex._idle_claim

    def spy_idle(c, who, body, selected=None, failed=None):
        seen_cache.append((c.in_transaction, read_cache.cache(c) is not None))
        return real_idle(c, who, body, selected, failed)

    monkeypatch.setattr(ex, "_idle_claim", spy_idle)
    body = SimpleNamespace(bot=None, busy_lanes=[], busy_bots=[], start_places=True, capacity=None)

    # Case 1: queued work -> idle_claim opens snapshot, picks selected job, and rolls back before returning.
    selected = []
    with store.read() as c:
        who = _runner_who(machine)
        assert not c.in_transaction
        answer = ex.idle_claim(c, who, body, key="k-work", selected=selected)
        assert answer is None
        assert len(selected) == 1
        assert not c.in_transaction
    assert seen_cache[-1] == (True, True)

    # Case 2: empty queue -> idle_claim opens snapshot, returns idle answer, and rolls back before returning.
    with store.transaction() as c:
        c.execute("UPDATE jobs SET state='canceled' WHERE state='queued'")
    with store.read() as c:
        who = _runner_who(machine)
        assert not c.in_transaction
        answer = ex.idle_claim(c, who, body, key="k-empty")
        assert answer is not None and answer.get("attempt") is None
        assert not c.in_transaction
    assert seen_cache[-1] == (True, True)

    # End-to-end POST /api/v2/jobs/claim with queued work still succeeds cleanly.
    machine_e2e = seed(api, "e2e", 2)
    with traced(api):
        res = api.post(
            "/api/v2/jobs/claim",
            json={"bot": None, "start_places": True},
            headers=headers(machine_e2e["token"]),
        )
    assert res.status_code == 200 and res.json().get("attempt")


def test_candidate_preparing_clears_bots_on_cached_readiness(api):
    machine = seed(api, "prep", 1)
    store = api.app.state.store
    ex = api.app.state.execution
    body = SimpleNamespace(bot=None, busy_lanes=[], busy_bots=[], start_places=True)
    with store.read_transaction() as c:
        who = _runner_who(machine)
        runner = ex.runner(c, who)
        before = read_cache.readiness(c, runner["id"], runner["readiness"])
        before_bots = dict(before.get("bots") or {})
        picked = ex._candidate(c, body, runner, None, False, None, (), who.runner_id, preparing=True)
        assert picked is not None
        # Cached readiness dict must NOT be mutated by preparing=True.
        assert read_cache.readiness(c, runner["id"], runner["readiness"]).get("bots") == before_bots


def test_cooling_off_claim_refusal_batches_continuation_reads(api, monkeypatch):
    machine = seed(api, "cool", 1)
    store = api.app.state.store
    ex = api.app.state.execution
    with store.read() as c:
        bot = c.execute("SELECT bot FROM assignments WHERE runner_id=?", (machine["runner_id"],)).fetchone()[0]
    for i in range(1, 6):
        post(api, "chat/" + bot, {"text": f"Queued ask {i}"})
    with store.read() as c:
        queued_ids = [r[0] for r in c.execute("SELECT id FROM jobs WHERE bot_id=? AND state='queued'", (bot,))]
    assert len(queued_ids) == 6

    def fake_login_refusal(c, settings, runner_id, b, config, job_id=None, **kwargs):
        return "cooling_off" if job_id is None else None

    monkeypatch.setattr(execution, "login_refusal", fake_login_refusal)

    with store.read_transaction() as c:
        who = _runner_who(machine)
        runner = ex.runner(c, who)
        config = {r["bot"]: r["config"] for r in read_cache.configs(c)}[bot]
        ready = read_cache.readiness(c, runner["id"], runner["readiness"])
        loads = execution.claim_loads.read(c, store.settings, {runner["id"]: runner}, [bot])
        (why, _), seen = _trace(
            c,
            lambda: execution.claim_refusal(
                c, store.settings, runner, bot, config, 0, ready, set(), None, None, loads=loads
            ),
        )
        assert why == "cooling_off"
        cont_queries = [s for s in seen if "FROM attempts" in s and "source" in s]
        assert len(cont_queries) == 1, cont_queries

    # Add a saved source_continuation on one queued job -> claim_refusal admits the bot in 1 batched continuation query.
    with store.transaction() as c:
        c.execute(
            "INSERT INTO attempts(id,job_id,bot_id,runner_id,generation,token_hash,state,lease_until,created_at,"
            "finished_at,result) VALUES('att-cont',?,?,?,0,'th-cont','failed',?,?,?,?)",
            (
                queued_ids[3],
                bot,
                machine["runner_id"],
                H.now(),
                H.now(),
                H.now(),
                json.dumps(
                    {"source_continue": True, "source_continuation": {"thread_id": "th-1", "model": "claude-opus-4-6"}}
                ),
            ),
        )

    with store.read_transaction() as c:
        who = _runner_who(machine)
        runner = ex.runner(c, who)
        config = {r["bot"]: r["config"] for r in read_cache.configs(c)}[bot]
        ready = read_cache.readiness(c, runner["id"], runner["readiness"])
        loads = execution.claim_loads.read(c, store.settings, {runner["id"]: runner}, [bot])
        (why2, cfg2), seen2 = _trace(
            c,
            lambda: execution.claim_refusal(
                c, store.settings, runner, bot, config, 0, ready, set(), None, None, loads=loads
            ),
        )
        assert why2 is None and cfg2 is not None
        cont_queries2 = [s for s in seen2 if "FROM attempts" in s and "source" in s]
        assert len(cont_queries2) == 1, cont_queries2


def test_fallback_snapshot_preserves_machine_and_people_only(api, monkeypatch):
    """The claim's own read snapshot plans by the rules its write rechecks, so on 127 bots the write lock never covers
    a scan of the queue: neither for the job planned, a person's pick on a held computer included, nor for one that
    went stale in between, which is planned again outside the lock."""
    machine = seed(api, "plan", 127)
    store, ex = api.app.state.store, api.app.state.execution
    # Expiry runs in its own write first, so every claim here takes the fallback snapshot.
    monkeypatch.setattr(ex, "idle_claim", lambda *args, **kwargs: None)
    calls = []
    real = ex.candidate
    real_plan, planning, after_plan = ex.plan_claim, [], []

    def spy(c, who, body, runner, **kwargs):
        calls.append((bool(planning), bool(kwargs.get("job_id")), kwargs.get("people_only"), kwargs.get("machine")))
        return real(c, who, body, runner, **kwargs)

    def plan(*args, **kwargs):
        planning.append(True)
        try:
            found = real_plan(*args, **kwargs)
        finally:
            planning.pop()
        if after_plan:
            after_plan.pop()(found)
        return found

    monkeypatch.setattr(ex, "candidate", spy)
    monkeypatch.setattr(ex, "plan_claim", plan)

    def claimed():
        calls.clear()
        answer = api.post(
            "/api/v2/jobs/claim", json={"bot": None, "start_places": True}, headers=headers(machine["token"])
        )
        assert answer.status_code == 200, answer.text
        return answer.json()["attempt"]

    with store.transaction() as c:
        c.execute("UPDATE runners SET turns_at_once=20 WHERE id=?", (machine["runner_id"],))
        c.execute("UPDATE messages SET sender_id='bot:plan-00' WHERE recipient_id<>'bot:plan-00'")
        c.execute("UPDATE jobs SET state='canceled' WHERE bot_id='plan-00'")

    # A routine winner that stays put: one scan in the snapshot, one recheck by ID under the lock.
    assert claimed()
    assert [(planned, by_id) for planned, by_id, *_ in calls] == [(True, False), (False, True)]
    assert calls[0][2:] == calls[1][2:]

    # An overloaded computer takes only a person's message: planned as one, and kept through the recheck.
    with store.transaction() as c:
        for n in (90, 91, 92):
            c.execute("UPDATE messages SET sender_id='human:ana' WHERE recipient_id=?", (f"bot:plan-{n}",))
    overload(api, machine)
    assert claimed()["bot"] in ("plan-90", "plan-91", "plan-92")
    assert [call[:3] for call in calls] == [(True, False, True), (False, True, True)]

    # The planned job is canceled before the write: the next one is planned in a new snapshot.
    gone = []

    def cancel(found):
        gone.append(found["id"])
        with store.transaction() as c:
            c.execute("UPDATE jobs SET state='canceled' WHERE id=?", (found["id"],))

    after_plan.append(cancel)
    again = claimed()
    assert again["bot"] in ("plan-90", "plan-91", "plan-92") and again["job_id"] not in gone
    assert [call[:3] for call in calls] == [
        (True, False, True),
        (False, True, True),
        (True, False, True),
        (False, True, True),
    ]
