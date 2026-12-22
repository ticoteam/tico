"""An event batch and a lease renewal run under the single write lock, thousands of times an hour: neither pays for a
statement whose answer it does not use, and each still runs it when the answer matters."""

from backend import run_diagnostics
from backend.store import H
from backend.tests.helpers.api import post, setup_attempt
from backend.tests.helpers.claim_statements import traced

PLACE = "SELECT start_until FROM start_places"
LAST_SEQ = "SELECT last_seq FROM attempts"
STORED = "SELECT seq,kind,payload FROM attempt_events"
ENSURE = "INSERT OR IGNORE INTO attempt_diagnostics"


def ran(statements, prefix):
    return [s for s in statements if s.startswith(prefix)]


def text(seq, said="Synthetic output."):
    return {"seq": seq, "kind": "message", "payload": {"text": said}}


def skill(seq, tool_id):
    payload = {"tool": "Skill", "status": "started", "skill": "repo-own", "item_id": tool_id}
    return {"seq": seq, "kind": "tool", "payload": payload}


def running(api):
    machine, _, attempt = setup_attempt(api)
    path = f"attempts/{attempt['id']}/"
    post(api, path + "started", {"thread_id": "synthetic-thread"}, machine["token"])
    return machine["token"], attempt["id"], path


def send(api, path, token, events, expected=200):
    """The answer to one batch, and the statements it ran."""
    with traced(api) as seen:
        answer = post(api, path + "events", {"events": events}, token, expected=expected)
    return answer, seen


def lease_ends_soon(api, aid):
    """The next renewal is written under the lock, not answered from the read snapshot."""
    near = H.shift(H.now(), seconds=10)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE attempts SET lease_until=? WHERE id=?", (near, aid))
    return near


def stored(api, aid):
    with api.app.state.store.read() as c:
        rows = c.execute("SELECT seq,json_extract(payload,'$.text') FROM attempt_events WHERE attempt_id=?", (aid,))
        last = c.execute("SELECT last_seq FROM attempts WHERE id=?", (aid,)).fetchone()[0]
        return sorted(tuple(r) for r in rows), last


def test_a_running_turns_batch_and_renewal_skip_the_statements_they_do_not_use(api):
    token, aid, path = running(api)
    for first in (1, 3):
        answer, seen = send(api, path, token, [text(first), text(first + 1)])
        assert answer["ack_seq"] == first + 1
        assert ran(seen, "UPDATE attempt_diagnostics SET last_event_at"), seen
        for unused in (PLACE, LAST_SEQ, STORED, ENSURE):
            assert not ran(seen, unused), seen
    near = lease_ends_soon(api, aid)
    with traced(api) as seen:
        assert post(api, path + "renew", {}, token)["lease_until"] > near
    assert ran(seen, "UPDATE attempt_diagnostics SET heartbeat_at"), seen
    assert not ran(seen, PLACE) and not ran(seen, ENSURE), seen


def test_a_renewal_before_the_start_still_ends_with_its_start_reservation(api):
    machine, _, attempt = setup_attempt(api)
    aid, path = attempt["id"], f"attempts/{attempt['id']}/"
    lease_ends_soon(api, aid)
    with traced(api) as seen:
        post(api, path + "renew", {}, machine["token"])
    assert ran(seen, PLACE), seen
    lease_ends_soon(api, aid)
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO start_places(attempt_id,start_until,managed) VALUES(?,?,1) "
            "ON CONFLICT(attempt_id) DO UPDATE SET start_until=excluded.start_until",
            (aid, H.shift(H.now(), seconds=-1)),
        )
    refused = post(api, path + "renew", {}, machine["token"], expected=409)
    assert refused["error"]["code"] == "stale_lease"


def test_a_batch_with_a_skill_call_counts_it_once_however_often_it_is_sent(api):
    token, _, path = running(api)
    batch = [text(1), skill(2, "toolu_1")]
    _, seen = send(api, path, token, batch)
    assert ran(seen, LAST_SEQ), seen
    send(api, path, token, batch)
    send(api, path, token, [skill(3, "toolu_2")])
    with api.app.state.store.read() as c:
        counts = c.execute("SELECT name,uses_count FROM unlisted_skill_usage_dailies").fetchall()
    assert [tuple(r) for r in counts] == [("repo-own", 2)]


def test_a_resent_batch_is_checked_against_what_is_stored(api):
    token, aid, path = running(api)
    send(api, path, token, [text(1), text(2)])
    answer, seen = send(api, path, token, [text(1), text(2)])
    assert answer["ack_seq"] == 2 and ran(seen, STORED), seen
    answer, _ = send(api, path, token, [text(2), text(3)])  # part stored, part new
    assert answer["ack_seq"] == 3
    refused, _ = send(api, path, token, [text(3, "Something else."), text(4)], expected=409)
    assert refused["error"]["code"] == "event_conflict"
    refused, _ = send(api, path, token, [text(5)], expected=409)
    assert refused["error"]["code"] == "event_gap"
    assert stored(api, aid) == ([(n, "Synthetic output.") for n in (1, 2, 3)], 3)


def test_a_sequence_repeated_inside_a_new_batch_is_kept_once_or_refused(api):
    token, aid, path = running(api)
    answer, seen = send(api, path, token, [text(1), text(1), text(2)])
    assert answer["ack_seq"] == 2 and not ran(seen, STORED), seen
    refused, _ = send(api, path, token, [text(3), text(3, "Something else.")], expected=409)
    assert refused["error"]["code"] == "event_conflict"
    assert stored(api, aid) == ([(1, "Synthetic output."), (2, "Synthetic output.")], 2)


def test_the_first_touch_makes_the_row_and_an_unknown_attempt_gets_none(api):
    _, aid, _ = running(api)
    with api.app.state.store.transaction() as c:
        for touched, field in (((), "heartbeat_at"), (("tool", {"tool": "exec_command"}), "last_event_at")):
            c.execute("DELETE FROM attempt_diagnostics WHERE attempt_id=?", (aid,))
            run_diagnostics.touch(c, aid, *touched)
            row = c.execute("SELECT * FROM attempt_diagnostics WHERE attempt_id=?", (aid,)).fetchone()
            assert row[field] and row["last_event"] == ("exec_command" if touched else None)
            run_diagnostics.touch(c, "no-such-attempt", *touched)
        assert c.execute("SELECT count(*) FROM attempt_diagnostics").fetchone()[0] == 1
