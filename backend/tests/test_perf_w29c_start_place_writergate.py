"""What a start-place ask writes and reads under the single write lock. A runner asks for a waiting turn again and
again, each time under a new key: a refusal that changes nothing keeps no receipt and rewrites no row, and the order
of the waiters is read only when it can decide the answer."""

from backend import start_places
from backend.store import H
from backend.tests.helpers.api import post
from backend.tests.helpers.claim_statements import traced
from backend.tests.helpers.start_places import waiters

LONG_AGO = "2026-01-01T00:00:00Z"
BUSY = {"reserved": False, "waiting": "computer busy"}


def fleet(api, turns, capacity, people=()):
    """A computer with one running turn and `turns` leased ones that wait; only the turns in `people` answer a person.
    With a `capacity` of 2 or more the others may use one place fewer (start_places.routine_limit)."""
    computer = waiters(api, n=turns, running=1)
    limit(api, computer, capacity)
    with api.app.state.store.transaction() as c:
        for i in set(range(turns)) - set(people):
            c.execute("UPDATE messages SET sender_id=? WHERE id=?", (H.TICO_ACTOR, f"message-{i}"))
    return computer


def limit(api, computer, capacity):
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE runner_states SET capacity=? WHERE runner_id=?", (capacity, computer["runner_id"]))


def ask(api, computer, i, body=None, key=None, expected=200):
    return post(api, f"attempts/attempt-{i}/start-place", body or {}, computer["token"], key, expected)


def receipts(api, key):
    with api.app.state.store.read() as c:
        return c.execute("SELECT count(*) FROM idempotency WHERE key=?", (key,)).fetchone()[0]


def place(c, i):
    return tuple(
        c.execute(
            "SELECT start_until,wait_reason,waiting_since FROM start_places WHERE attempt_id=?", (f"attempt-{i}",)
        ).fetchone()
    )


def reserve(c, api, i):
    attempt = c.execute("SELECT * FROM attempts WHERE id=?", (f"attempt-{i}",)).fetchone()
    return start_places.reserve(c, attempt, api.app.state.store.settings)


def order_reads(seen):
    return [s for s in seen if "(a.created_at,a.id)<(" in s]


def test_a_refused_ask_keeps_no_receipt_and_its_key_can_still_win_the_place(api):
    computer = fleet(api, turns=1, capacity=1)
    assert ask(api, computer, 0, key="ask") == BUSY
    assert ask(api, computer, 0, {"waiting": "shared login"}, key="report") == {"reserved": False}
    assert receipts(api, "ask") == receipts(api, "report") == 0
    limit(api, computer, 3)
    assert ask(api, computer, 0, key="ask")["reserved"] is True
    assert receipts(api, "ask") == 1


def test_a_stopped_turns_ask_keeps_no_receipt(api):
    computer = fleet(api, turns=1, capacity=2)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE attempts SET stop_requested_at=? WHERE id='attempt-0'", (H.now(),))
    assert ask(api, computer, 0, key="stopped") == {"reserved": False, "stop": True}
    assert receipts(api, "stopped") == 0


def test_a_grant_keeps_its_receipt_and_replays_after_the_turn_started(api):
    computer = fleet(api, turns=1, capacity=3)
    grant = ask(api, computer, 0, key="grant")
    assert grant["reserved"] is True and grant["start_until"]
    assert receipts(api, "grant") == 1
    post(api, "attempts/attempt-0/started", {"thread_id": "synthetic-thread"}, computer["token"])
    assert ask(api, computer, 0, key="grant") == grant
    ask(api, computer, 0, key="another", expected=409)


def test_a_repeated_refusal_writes_nothing_and_keeps_when_the_wait_began(api):
    computer = fleet(api, turns=1, capacity=1)
    assert ask(api, computer, 0) == BUSY
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE start_places SET waiting_since=? WHERE attempt_id='attempt-0'", (LONG_AGO,))
        before = c.total_changes
        assert reserve(c, api, 0) == BUSY
        assert c.total_changes == before
        assert place(c, 0) == (None, "computer busy", LONG_AGO)
    with traced(api) as seen:
        assert ask(api, computer, 0) == BUSY
    assert any("start_places" in s for s in seen)
    assert not [s for s in seen if s.startswith(("INSERT INTO start_places", "INSERT INTO idempotency"))]


def test_a_changed_wait_and_a_grant_let_go_are_still_written(api):
    fleet(api, turns=1, capacity=1)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE start_places SET waiting_since=? WHERE attempt_id='attempt-0'", (LONG_AGO,))
        assert place(c, 0) == (None, "shared login", LONG_AGO)
        assert reserve(c, api, 0) == BUSY
        until, reason, since = place(c, 0)
        assert (until, reason) == (None, "computer busy") and since > LONG_AGO
        # The same reason beside a start: the start is let go, and the wait keeps when it began.
        c.execute(
            "UPDATE start_places SET start_until=?,waiting_since=? WHERE attempt_id='attempt-0'",
            (H.shift(H.now(), seconds=60), LONG_AGO),
        )
        row = c.execute("SELECT * FROM start_places WHERE attempt_id='attempt-0'").fetchone()
        start_places.waiting(c, "attempt-0", "computer busy", place=row)
        assert place(c, 0) == (None, "computer busy", LONG_AGO)
        # A wait with no beginning on record is given one.
        c.execute("UPDATE start_places SET waiting_since=NULL WHERE attempt_id='attempt-0'")
        assert reserve(c, api, 0) == BUSY
        assert place(c, 0)[2] > LONG_AGO


def test_a_repeated_reported_wait_writes_nothing_and_a_changed_one_is_written(api):
    fleet(api, turns=1, capacity=2)
    settings = api.app.state.store.settings
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE start_places SET waiting_since=? WHERE attempt_id='attempt-0'", (LONG_AGO,))
        before = c.total_changes
        start_places.reported_wait(c, "attempt-0", "shared login", settings)
        assert c.total_changes == before
        assert place(c, 0) == (None, "shared login", LONG_AGO)
        start_places.reported_wait(c, "attempt-0", "Docker turn user", settings)
        until, reason, since = place(c, 0)
        assert (until, reason) == (None, "Docker turn user") and since > LONG_AGO


def test_the_waiters_order_is_read_only_when_it_can_decide(api):
    computer = fleet(api, turns=3, capacity=1, people=(2,))
    with traced(api) as seen:
        assert ask(api, computer, 0) == BUSY  # a full computer refuses whoever is ahead
    assert any("start_places" in s for s in seen) and order_reads(seen) == []

    limit(api, computer, 4)
    with traced(api) as seen:
        assert ask(api, computer, 1) == BUSY  # attempt-0 waits ahead of it
    assert len(order_reads(seen)) == 1

    with traced(api) as seen:
        assert ask(api, computer, 2)["reserved"] is True  # a person's turn passes both waiters
    assert order_reads(seen) == []

    assert ask(api, computer, 0)["reserved"] is True  # the first waiter takes the routine place left
