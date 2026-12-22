"""Four indexes that a wider one already covers are gone, and the event sweep, which named one of them, still deletes
what it should. Synthetic rows only."""

import sqlite3
from contextlib import closing

from backend.store import EVENT_NOISE_ACTIONS, EVENT_NOISE_RETENTION_DAYS, H, sweep_events
from backend.tests.helpers.migrations import at_floor, boot

DROPPED = {"events_action_ts", "history_events_kind", "attempts_created", "assistant_actions_owner"}
KEPT = {
    "events_action_created_id",
    "history_events_kind_created_id",
    "attempts_created_id",
    "assistant_actions_owner_status_created",
}


def _indexes(c):
    return {row[0] for row in c.execute("SELECT name FROM sqlite_master WHERE type='index'")}


def test_an_upgrade_drops_the_covered_indexes_and_keeps_the_ones_that_cover_them(tmp_path):
    path = tmp_path / "hub.sqlite"
    with closing(at_floor(path)) as c:
        assert DROPPED <= _indexes(c)
    boot(path)
    with closing(sqlite3.connect(path)) as c:
        found = _indexes(c)
    assert not DROPPED & found and KEPT <= found


def test_the_event_sweep_still_deletes_only_old_bookkeeping(api):
    store, now = api.app.state.store, H.now()
    old = H.shift(now, days=-(EVENT_NOISE_RETENTION_DAYS + 1))
    fresh = H.shift(now, days=-(EVENT_NOISE_RETENTION_DAYS - 1))
    noise = EVENT_NOISE_ACTIONS[0]
    rows = [
        *((f"old-{n}", old, noise) for n in range(5)),  # one timestamp, across batches of two
        ("fresh", fresh, noise),
        ("kept", old, "task.create"),
    ]
    with store.transaction() as c:
        c.executemany("INSERT INTO events(id,created_at,actor,action) VALUES(?,?,'human:ana',?)", rows)
    assert sweep_events(store, now, batch=2) == 5
    with store.read() as c:
        left = {r[0] for r in c.execute("SELECT id FROM events WHERE id LIKE 'old-%' OR id IN ('fresh','kept')")}
    assert left == {"fresh", "kept"}
