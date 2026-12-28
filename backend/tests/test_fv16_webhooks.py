"""FV-16 webhooks: an endpoint delivers what its maker (`created_by`) may read, so only the maker changes where or what it
delivers, and a send is checked again against the maker's standing and the subject at the moment it goes out."""

from backend import hubdb as H
from backend import webhooks as W
from backend.tests.helpers.tasks_board import api, get  # noqa: F401
from backend.tests.helpers.webhooks import URL, due, make, net, post, run, sends  # noqa: F401

OTHER = "https://other.acme.example/steal"


def _failed_send(api, hook_id, token):
    """One send to `hook_id` that gave up, so it can be retried or recovered."""
    post(api, f"webhooks/{hook_id}/send", {"type": "custom.order", "data": {"order": 1}}, token=token)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE webhook_sends SET state='failed', next_attempt_at=? WHERE webhook_id=?", (H.now(), hook_id))
    return sends(api, hook_id)[0]["id"]


def _queue(c, hook, event_id, subject, data):
    """A send journaled and queued for `hook` as publish makes one, without the read check publish makes first: the
    send its owner could read when it was built."""
    W._event_row(c, event_id, "custom.x", subject, data, H.TICO_ACTOR)
    W._queue(c, hook, event_id, "custom.x", subject, data)


# ------------------------------------------------------------------------------------- an admin who did not make it
def test_an_admin_who_did_not_make_an_endpoint_cannot_change_its_address(api, net):
    bens = make(api, events=["custom.*"], token="ben-test")
    post(api, f"webhooks/{bens['id']}/update", {"url": OTHER, "expected_revision": 1}, expected=403)
    assert get(api, f"webhooks/{bens['id']}", token="ben-test")["webhook"]["url"] == URL


def test_an_admin_who_did_not_make_an_endpoint_cannot_change_its_events_filter_or_headers(api, net):
    bens = make(api, events=["custom.*"], token="ben-test")
    path = f"webhooks/{bens['id']}/update"
    post(api, path, {"events": ["*"]}, expected=403)
    post(api, path, {"filter": {"bots": ["cpo"]}}, expected=403)
    post(api, path, {"headers": [{"name": "x-copy", "value": "1"}]}, expected=403)
    shown = get(api, f"webhooks/{bens['id']}", token="ben-test")["webhook"]
    assert shown["events"] == ["custom.*"] and shown["headers"] == [] and shown["filter"]["bots"] == []


def test_an_admin_who_did_not_make_an_endpoint_cannot_edit_it_at_all(api, net):
    bens = make(api, events=["custom.*"], token="ben-test")
    post(api, f"webhooks/{bens['id']}/update", {"name": "Renamed", "url": URL, "events": ["custom.*"]}, expected=403)
    assert get(api, f"webhooks/{bens['id']}", token="ben-test")["webhook"]["name"] == bens["name"]


def test_an_admin_who_did_not_make_an_endpoint_cannot_retry_a_send(api, net):
    bens = make(api, events=["custom.*"], token="ben-test")
    send_id = _failed_send(api, bens["id"], "ben-test")
    post(api, f"webhooks/{bens['id']}/sends/{send_id}/retry", {}, expected=403)
    assert sends(api, bens["id"])[0]["state"] == "failed"


def test_an_admin_who_did_not_make_an_endpoint_cannot_recover_or_replay_it(api, net):
    bens = make(api, events=["custom.*"], token="ben-test")
    _failed_send(api, bens["id"], "ben-test")
    post(api, f"webhooks/{bens['id']}/recover", {"since": "2020-01-01"}, expected=403)
    post(api, f"webhooks/{bens['id']}/replay", {"since": "2020-01-01"}, expected=403)
    assert [s["state"] for s in sends(api, bens["id"])] == ["failed"]


def test_an_admin_who_did_not_make_an_endpoint_may_only_pause_and_delete_it(api, net):
    bens = make(api, events=["custom.*"], token="ben-test")
    paused = post(api, f"webhooks/{bens['id']}/pause", {})["webhook"]
    assert paused["enabled"] is False and paused["paused_reason"] == "Paused by Ana"  # the name, not the id
    # Turning it back on, a new signing secret or an example send all act as Ben: only Ben does them.
    post(api, f"webhooks/{bens['id']}/resume", {}, expected=403)
    post(api, f"webhooks/{bens['id']}/enable", {}, expected=403)
    post(api, f"webhooks/{bens['id']}/rotate", {}, expected=403)
    assert get(api, f"webhooks/{bens['id']}", token="ben-test")["webhook"]["enabled"] is False
    assert post(api, f"webhooks/{bens['id']}/resume", {}, token="ben-test")["webhook"]["enabled"] is True
    post(api, f"webhooks/{bens['id']}/example", {"type": "task.done"}, expected=403)
    assert sends(api, bens["id"]) == []
    assert post(api, f"webhooks/{bens['id']}/delete", {})["deleted"] is True


def test_the_maker_still_changes_retries_recovers_and_replays_their_own_endpoint(api, net):
    bens = make(api, events=["custom.*"], token="ben-test")
    path = f"webhooks/{bens['id']}"
    send_id = _failed_send(api, bens["id"], "ben-test")
    moved = post(
        api, f"{path}/update", {"url": OTHER, "expected_revision": 1, "events": ["custom.a"]}, token="ben-test"
    )
    assert moved["webhook"]["url"] == OTHER and moved["webhook"]["events"] == ["custom.a"]
    post(api, f"{path}/update", {"events": ["custom.*"], "headers": [{"name": "x-a", "value": "1"}]}, token="ben-test")
    assert post(api, f"{path}/sends/{send_id}/retry", {}, token="ben-test")["send"]["state"] == "ready"
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE webhook_sends SET state='failed', next_attempt_at=? WHERE id=?", (H.now(), send_id))
    assert post(api, f"{path}/recover", {"since": "2020-01-01"}, token="ben-test")["recovered"] == 1
    assert post(api, f"{path}/replay", {"since": "2020-01-01"}, token="ben-test")["webhook"] == bens["id"]


# --------------------------------------------------------------------------------------- the maker leaves or is off
def _queued(api, token):
    hook = make(api, events=["custom.*"], token=token)
    post(api, f"webhooks/{hook['id']}/send", {"type": "custom.order", "data": {"order": 1}}, token=token)
    assert [s["state"] for s in sends(api, hook["id"])] == ["ready"]
    return hook


def _hook_row(api, hook_id):
    with api.app.state.store.read() as c:
        return dict(c.execute("SELECT * FROM webhooks WHERE id=?", (hook_id,)).fetchone())


def test_leaving_turns_off_the_persons_endpoints_and_cancels_their_queued_sends(api, net):
    bens, anas = _queued(api, "ben-test"), _queued(api, "ana-test")
    post(api, "humans/ben", {"left": True})
    assert _hook_row(api, bens["id"])["enabled"] == 0
    assert [s["state"] for s in sends(api, bens["id"])] == ["canceled"]
    assert _hook_row(api, anas["id"])["enabled"] == 1 and [s["state"] for s in sends(api, anas["id"])] == ["ready"]


def test_turning_sign_in_off_turns_off_the_persons_endpoints_and_cancels_their_queued_sends(api, net):
    bens, anas = _queued(api, "ben-test"), _queued(api, "ana-test")
    post(api, "access/humans/ben", {"sign_in": False})
    assert _hook_row(api, bens["id"])["enabled"] == 0
    assert [s["state"] for s in sends(api, bens["id"])] == ["canceled"]
    assert _hook_row(api, anas["id"])["enabled"] == 1 and [s["state"] for s in sends(api, anas["id"])] == ["ready"]


# -------------------------------------------------------------------------------------------- checked at delivery
def test_delivery_cancels_a_queued_send_whose_endpoint_owner_has_left(api, net, monkeypatch):
    from backend import auth as A

    bens = _queued(api, "ben-test")
    monkeypatch.setattr(A, "standing", lambda c, pid: "left" if pid == "ben" else "")
    run(api, net)
    assert net.seen == []
    assert [s["state"] for s in sends(api, bens["id"])] == ["canceled"]


def test_delivery_cancels_a_queued_send_whose_subject_the_owner_can_no_longer_read(api, net):
    priyas = make(api, events=["custom.*"], token="priya-test")
    with api.app.state.store.transaction() as c:
        private = H.task_create(c, "human:ben", "Review the packet", "Details.", "bot:cpo", private=True, lint=False)
        # A send built while Priya could read the task; she can not any more.
        hook = c.execute("SELECT * FROM webhooks WHERE id=?", (priyas["id"],)).fetchone()
        _queue(c, hook, "we_gone", private["id"], {"text": "packet"})
    run(api, net)
    assert net.seen == []
    assert [s["state"] for s in sends(api, priyas["id"])] == ["canceled"]


def test_delivery_checks_the_subject_even_when_the_events_journal_row_was_pruned(api, net):
    priyas = make(api, events=["custom.*"], token="priya-test")
    with api.app.state.store.transaction() as c:
        private = H.task_create(c, "human:ben", "Review the packet", "Details.", "bot:cpo", private=True, lint=False)
        hook = c.execute("SELECT * FROM webhooks WHERE id=?", (priyas["id"],)).fetchone()
        _queue(c, hook, "we_pruned", private["id"], {"text": "packet"})
        c.execute("DELETE FROM webhook_events WHERE id='we_pruned'")  # as prune does after KEEP_DAYS
    run(api, net)
    assert net.seen == []
    assert [s["state"] for s in sends(api, priyas["id"])] == ["canceled"]


def test_delivery_still_posts_a_send_whose_owner_may_read_it(api, net):
    bens = _queued(api, "ben-test")
    assert run(api, net) == 1
    assert [s["state"] for s in sends(api, bens["id"])] == ["delivered"]


def test_retry_refuses_a_send_whose_subject_the_owner_can_no_longer_read(api, net):
    priyas = make(api, events=["custom.*"], token="priya-test")
    with api.app.state.store.transaction() as c:
        private = H.task_create(c, "human:ben", "Review the packet", "Details.", "bot:cpo", private=True, lint=False)
        hook = c.execute("SELECT * FROM webhooks WHERE id=?", (priyas["id"],)).fetchone()
        _queue(c, hook, "we_gone", private["id"], {"text": "packet"})
        c.execute("UPDATE webhook_sends SET state='failed' WHERE webhook_id=?", (priyas["id"],))
    send_id = sends(api, priyas["id"])[0]["id"]
    post(api, f"webhooks/{priyas['id']}/sends/{send_id}/retry", {}, token="priya-test", expected=409)
    # Canceled for good, so no later recover offers it again.
    shown = sends(api, priyas["id"])[0]
    assert (shown["state"], shown["last_error"]) == ("canceled", W.GONE)
    assert post(api, f"webhooks/{priyas['id']}/recover", {"since": "2020-01-01"}, token="priya-test")["recovered"] == 0


def test_retry_refuses_a_delivered_send_the_owner_can_no_longer_read_and_keeps_its_record(api, net):
    priyas = make(api, events=["custom.*"], token="priya-test")
    with api.app.state.store.transaction() as c:
        private = H.task_create(c, "human:ben", "Review the packet", "Details.", "bot:cpo", private=True, lint=False)
        hook = c.execute("SELECT * FROM webhooks WHERE id=?", (priyas["id"],)).fetchone()
        _queue(c, hook, "we_sent", private["id"], {"text": "packet"})
        c.execute(
            "UPDATE webhook_sends SET state='delivered', delivered_at=? WHERE webhook_id=?", (H.now(), hook["id"])
        )
    send_id = sends(api, priyas["id"])[0]["id"]
    post(api, f"webhooks/{priyas['id']}/sends/{send_id}/retry", {}, token="priya-test", expected=409)
    assert sends(api, priyas["id"])[0]["state"] == "delivered"


def test_recover_cancels_failed_sends_whose_subject_the_owner_can_no_longer_read(api, net):
    priyas = make(api, events=["custom.*"], token="priya-test")
    with api.app.state.store.transaction() as c:
        private = H.task_create(c, "human:ben", "Review the packet", "Details.", "bot:cpo", private=True, lint=False)
        hook = c.execute("SELECT * FROM webhooks WHERE id=?", (priyas["id"],)).fetchone()
        _queue(c, hook, "we_gone", private["id"], {"text": "packet"})
        _queue(c, hook, "we_fine", "not-a-task", {"text": "fine"})
        c.execute(
            "UPDATE webhook_sends SET state='failed', next_attempt_at=? WHERE webhook_id=?", (H.now(), hook["id"])
        )
    shown = post(api, f"webhooks/{priyas['id']}/recover", {"since": "2020-01-01"}, token="priya-test")
    assert shown["recovered"] == 1
    states = {s["subject"]: s["state"] for s in sends(api, priyas["id"])}
    assert states == {private["id"]: "canceled", "not-a-task": "ready"}


def test_an_example_send_is_still_delivered(api, net):
    bens = make(api, events=["task.*"], token="ben-test")
    post(api, f"webhooks/{bens['id']}/example", {"type": "task.done"}, token="ben-test")
    assert run(api, net) == 1
    assert [s["state"] for s in sends(api, bens["id"])] == ["delivered"]


# ------------------------------------------------------------------------------------------------- message.held
def test_a_held_message_is_not_delivered_to_a_non_admin_endpoint_owner(api):
    from backend import threads

    api.app.state.auth.owner_email = "ana@acme.example"  # the roster's owner, as an endpoint's owner is rebuilt from it
    with api.app.state.store.transaction() as c:
        room = threads.create(c, "human:ana", title="Pricing", audience="members", members=["human:ben"])
        data = {"thread_id": room["id"], "id": "m-held", "from_actor": "human:ben", "rule": "r", "hold": "h-1"}
        assert W.view_for(c, "human:ben", "message.held", "m-held", data, {}) is None
        assert W.view_for(c, "human:ana", "message.held", "m-held", data, {}) is not None
        # A thread event other than a hold still reaches a member who reads the thread.
        assert W.view_for(c, "human:ben", "thread.created", room["id"], {"id": room["id"]}, {}) is not None
