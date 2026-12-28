"""The cloud pool's pressure ledger (backend/cloud_machines_pressure.py): the manager's one reading a minute of
saturated Bases, overflow machines running and busy, and turns out at once, in a week of hourly buckets. Observe only;
a quiet minute writes nothing. The manager runs on the fictional company's store with a fake HQ and a fake clock."""

import json

import pytest

from backend import cloud_machines as CM, cloud_machines_pressure as P, compute_pool
from backend.store import H
from backend.tests.helpers.cloud_machines import cloud_store  # noqa: F401

QUIET = {"sat": 0, "ovf": 0, "ovb": 0, "peak": 0}


@pytest.fixture(autouse=True)
def no_waits(monkeypatch):
    monkeypatch.setattr(compute_pool, "_BASE_WAITS", {})


def computer(c, runner_id):
    c.execute(
        "INSERT INTO runners(id,label,owner_id,token_hash,created_at) VALUES(?,?,?,?,?)",
        (runner_id, runner_id, "ana", "hash-" + runner_id, H.now()),
    )


def machine(c, key, runner_id, state="running"):
    computer(c, runner_id)
    c.execute("INSERT INTO cloud_machines(bot,state,runner_id) VALUES(?,?,?)", (key, state, runner_id))


def turn(c, runner_id, bot, state="running"):
    c.execute(
        "INSERT INTO attempts(id,bot_id,runner_id,state,created_at) VALUES(?,?,?,?,?)",
        (H.new_id(), bot, runner_id, state, H.now()),
    )


def stored(store):
    with store.read() as c:
        found = c.execute("SELECT value FROM registry_metadata WHERE key=?", (P.KEY,)).fetchone()
    return json.loads(found[0]) if found else None


def writes(store, monkeypatch):
    """How many write transactions the manager opens from here."""
    opened = [0]
    transaction = store.transaction

    def counted(*args, **kwargs):
        opened[0] += 1
        return transaction(*args, **kwargs)

    monkeypatch.setattr(store, "transaction", counted)
    return opened


def test_each_minute_adds_saturation_overflow_and_peak_turns_to_its_hour(cloud_store, monkeypatch):  # noqa: F811
    store, manager = cloud_store.store, cloud_store.manager
    with store.transaction() as c:
        machine(c, CM.SHARED, "r-base")
        machine(c, "_burst:1", "r-b1")
        machine(c, "_burst:2", "r-b2")
        machine(c, "_burst:3", "r-b3", state="stopped")
        turn(c, "r-base", "ops")
        turn(c, "r-b1", "finance", state="leased")
        turn(c, "r-b1", "video")
        computer(c, "r-other")
        turn(c, "r-other", "growth")  # not a cloud machine's computer
    at = 3600 * 500_000 + 30
    compute_pool._BASE_WAITS["job"] = (at - CM.BURST_WAIT - 5, at - 1)  # a job Base could not take for 20 s
    manager.pressure(at)
    manager.pressure(at + 20)  # the same minute: no second reading
    assert stored(store) == [{"h": 500_000, "sat": 1, "ovf": 2, "ovb": 1, "peak": 3}]
    compute_pool._BASE_WAITS.clear()
    with store.transaction() as c:
        c.execute("UPDATE attempts SET state='completed' WHERE runner_id='r-base'")
    manager.pressure(at + 60)
    assert stored(store) == [{"h": 500_000, "sat": 1, "ovf": 4, "ovb": 2, "peak": 3}]
    manager.pressure(at + 3600)  # the next hour has its own bucket and its own peak
    with store.read() as c:
        assert P.ledger(c, at + 3600) == [
            {"h": 500_000, "sat": 1, "ovf": 4, "ovb": 2, "peak": 3},
            {"h": 500_001, "sat": 0, "ovf": 2, "ovb": 1, "peak": 2},
        ]


def test_a_pools_week_sums_its_own_hours_and_keeps_the_highest_peak(cloud_store):  # noqa: F811
    hour = int(CM.now() // 3600)
    with cloud_store.store.transaction() as c:
        for ago, sat, peak in ((P.HOURS, 50, 50), (30, 2, 7), (0, 1, 4)):  # the first is a week old, so out
            P.record(c, {"sat": sat, "ovf": 2 * sat, "ovb": sat, "peak": peak}, (hour - ago) * 3600)
        assert P.week(c, "default") == {
            "waiting_minutes": 3,
            "overflow_minutes": 6,
            "overflow_busy_minutes": 3,
            "peak_turns": 7,
        }
        assert not any(P.week(c, "another").values())


def test_the_overflow_scalers_own_wait_is_a_saturated_minute(cloud_store):  # noqa: F811
    at = 3600 * 500_000
    cloud_store.manager.burst_waiting = (("job", "attempt", 1), at - CM.BURST_WAIT)
    cloud_store.manager.pressure(at)
    assert stored(cloud_store.store) == [{"h": 500_000, **QUIET, "sat": 1}]


def test_a_quiet_minute_opens_no_write_and_a_quiet_hour_has_no_bucket(cloud_store, monkeypatch):  # noqa: F811
    store, manager = cloud_store.store, cloud_store.manager
    with store.transaction() as c:
        machine(c, CM.SHARED, "r-base")
        turn(c, "r-base", "ops")
    at = 3600 * 500_000
    opened = writes(store, monkeypatch)
    manager.pressure(at)
    assert opened[0] == 1
    for minute in range(1, 120):  # a turn still out, no higher than the hour's peak, then a quiet next hour
        manager.pressure(at + 60 * minute)
    assert opened[0] == 2  # the next hour's first reading of that same turn, and nothing else
    with store.transaction() as c:
        c.execute("UPDATE attempts SET state='completed'")
    opened[0] = 0
    for minute in range(120, 300):
        manager.pressure(at + 60 * minute)
    assert opened[0] == 0 and len(stored(store)) == 2


def test_an_idle_companys_first_look_records_when_the_ledger_began_and_then_writes_nothing(cloud_store, monkeypatch):  # noqa: F811
    store, manager = cloud_store.store, cloud_store.manager
    with store.transaction() as c:  # a company whose ledger has not begun
        c.execute("DELETE FROM registry_metadata WHERE key IN (?,?)", (P.KEY, P.SINCE_KEY))
    at = 3600 * 500_000
    opened = writes(store, monkeypatch)
    for minute in range(0, 180):
        manager.pressure(at + 60 * minute)
    assert opened[0] == 1 and stored(store) is None
    with store.read() as c:
        assert P.since(c) == 500_000 and P.ledger(c, at) == []


def test_the_ledger_keeps_one_week_and_reads_past_junk():
    at = 3600 * 500_000
    buckets = [{"h": 500_000 - n, **QUIET, "ovf": 1} for n in range(P.HOURS + 20, 0, -1)]
    kept = P.merged(buckets, {**QUIET, "ovf": 3}, at)
    assert (
        len(kept) == P.HOURS and kept[0]["h"] == 500_000 - P.HOURS + 1 and kept[-1] == {"h": 500_000, **QUIET, "ovf": 3}
    )
    assert len(json.dumps(kept, separators=(",", ":"))) < 20_000
    assert P.merged(kept, QUIET, at) is None
    assert P.merged(kept, {**QUIET, "peak": 0}, at + 3600) is None  # a quiet hour makes no bucket


def test_an_unreadable_ledger_reads_as_empty_and_is_written_over(cloud_store):  # noqa: F811
    store = cloud_store.store
    with store.transaction() as c:
        c.execute("INSERT INTO registry_metadata VALUES(?,?)", (P.KEY, '[{"h": "x"}, 3, {"h": 1, "sat": -1}'))
        assert P.ledger(c) == []
        assert P.record(c, {**QUIET, "sat": 1}, 3600 * 500_000)
        assert P.ledger(c, 3600 * 500_000) == [{"h": 500_000, **QUIET, "sat": 1}]
        c.execute("UPDATE registry_metadata SET value='[{\"h\":7,\"sat\":1}, \"junk\"]' WHERE key=?", (P.KEY,))
        assert P.ledger(c, 3600 * 7) == []
