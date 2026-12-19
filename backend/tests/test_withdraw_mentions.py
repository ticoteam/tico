"""An author takes back the @s of a message they wrote once it was answered elsewhere (threads.withdraw_mentions): the
message stays in its thread, marked `withdrawn_at`, and stops waiting on anyone, so it leaves every Inbox it was in,
by every route an @ reaches the Inbox (the walk, and the open @s on task threads). Only its author may; a new @ or
message raises the thread again as any post does. Fictional people only: ana (the reader), ben, cara; finance (a
bot)."""

from backend import hubdb as H
from backend import threads
from backend.auth import Identity
from backend.tests.helpers.api import get, headers, post, setup_attempt
from backend.tests.helpers.thread_seed import members_thread, say
from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401  (each bot's id is its slug)


def lane(api):
    body = get(api, "inbox?lane=threads", token="ana-test")
    return {i["thread_id"] for i in body["items"] if i["lane"] == "threads"}


def lane_count(api):
    return get(api, "inbox/count", token="ana-test")["lanes"]["threads"]


def hidden(api):
    body = get(api, "inbox?lane=threads&section=hidden", token="ana-test")
    return {i["thread_id"] for i in body["items"] if i["lane"] == "threads"}


def withdraw(api, mid, token, expected=200):
    return post(api, f"messages/{mid}/withdraw", {}, token=token, expected=expected)


def stored(api, mid):
    with api.app.state.store.read() as c:
        return dict(c.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone())


def test_an_agent_withdraws_its_at_on_a_task_it_stays_in_the_thread_and_leaves_the_inbox(api):
    _, _, attempt = setup_attempt(api, "finance")
    task = post(api, "tasks", {"owner": "finance", "title": "Budget review", "body": "Check the totals."})
    said = post(api, f"tasks/{task['id']}/comments", {"text": "@ana is the Q3 total final?"}, token=attempt["token"])
    mid = (said.get("comment") or said)["id"]
    root = task["conversation_id"]
    assert root in lane(api) and lane_count(api) == 1

    # Ana is not its author.
    post(api, f"tasks/{task['id']}/comments/{mid}/withdraw", {}, token="ana-test", expected=403)
    out = post(api, f"tasks/{task['id']}/comments/{mid}/withdraw", {}, token=attempt["token"])
    assert out["comment"]["id"] == mid and out["comment"]["withdrawn_at"]
    assert out["comment"]["body"] == "@ana is the Q3 total final?", "its words stay as written"
    listed = {c["id"]: c for c in out["comments"]}
    assert listed[mid]["withdrawn_at"], "it stays listed on the task, marked withdrawn"

    assert root not in lane(api) and root not in hidden(api) and lane_count(api) == 0
    # Again changes nothing.
    again = post(api, f"tasks/{task['id']}/comments/{mid}/withdraw", {}, token=attempt["token"])
    assert again["comment"]["withdrawn_at"] == out["comment"]["withdrawn_at"]

    post(api, f"tasks/{task['id']}/comments", {"text": "@ana one more: the Q4 plan?"}, token=attempt["token"])
    assert root in lane(api), "a new @ raises the thread as usual"


def test_a_persons_withdrawn_at_leaves_the_inbox_and_is_no_longer_unread(api):
    root = members_thread(api, members=("human:ana", "human:ben"), title="Lease")
    said = say(api, root, "@ana can you sign the lease?", actor="human:cara")
    assert root in lane(api)

    withdraw(api, said["id"], token="ben-test", expected=403)  # only its author
    out = withdraw(api, said["id"], token="cara-test")
    assert out["id"] == said["id"] and out["withdrawn_at"] and out["thread_id"] == root
    assert root not in lane(api) and lane_count(api) == 0

    timeline = get(api, f"threads/{root}/timeline", token="ana-test")
    shown = next(m for m in timeline["messages"] if m["id"] == said["id"])
    assert shown["withdrawn_at"] and shown["body"] == "@ana can you sign the lease?"
    with api.app.state.store.read() as c:
        states = {
            r["recipient"]: r["state"]
            for r in c.execute("SELECT recipient, state FROM message_deliveries WHERE message_id=?", (said["id"],))
        }
    assert states["human:ana"] == "moot"

    say(api, root, "Signed copy is in the folder.", actor="human:cara")
    assert root in lane(api), "a new message raises the thread as usual"


def test_withdrawing_an_at_on_a_task_sub_thread_clears_the_task_at_route(api):
    """A person's @ of Ana in a task's sub-thread with everything read reaches the Inbox only through the open @s on task
    threads (`extra`): withdrawn, it is in no section at all."""
    with api.app.state.store.transaction() as c:
        task = H.task_create(
            c, "human:ben", "Budget review", "Details.", "human:ben", requester_actor="human:ana", lint=False
        )
    root = task["conversation_id"]
    first = say(api, root, "Draft is up.", actor="human:ben")
    with api.app.state.store.transaction() as c:
        sub = threads.sub_thread(c, "human:ben", first["id"])["id"]
    asked = say(api, sub, "@ana can you approve?", actor="human:ben")
    with api.app.state.store.transaction() as c:
        v = threads.viewer(api.app.state.auth, Identity("human:ana", "owner", "ana@acme.example"))
        threads.mark_all_read(c, v, root)
    assert root in lane(api)

    withdraw(api, asked["id"], token="ben-test")
    assert root not in lane(api) and root not in hidden(api) and lane_count(api) == 0


def test_a_message_naming_no_one_or_not_a_plain_message_has_nothing_to_withdraw(api):
    root = members_thread(api, members=("human:ana",), title="Notes")
    plain = say(api, root, "Notes are up.", actor="human:cara")
    withdraw(api, plain["id"], token="cara-test", expected=422)
    assert stored(api, plain["id"])["withdrawn_at"] is None
    withdraw(api, "nope", token="cara-test", expected=404)


def test_withdrawing_an_at_of_an_agent_stops_the_run_it_would_start(api):
    """An @ of an agent whose run has not started: its delivery goes moot, its queued job is cancelled, and its carrier
    no longer passes the check a deferred wake or a claim makes (threads.carrier_current), so no run carries the words."""
    setup_attempt(api, "finance")
    root = members_thread(api, members=("human:ana", "bot:finance"), title="Numbers")
    said = say(api, root, "@finance can you pull the Q3 numbers?", actor="human:ana")
    with api.app.state.store.read() as c:
        wake = c.execute(
            "SELECT state, carrier_id FROM message_deliveries WHERE message_id=? AND recipient='bot:finance'",
            (said["id"],),
        ).fetchone()
        assert wake["state"] == "pending" and wake["carrier_id"]
        carrier = H.message(c, wake["carrier_id"])
        assert threads.carrier_current(c, carrier, "bot:finance")

    withdraw(api, said["id"], token="ana-test")
    with api.app.state.store.read() as c:
        state = c.execute(
            "SELECT state FROM message_deliveries WHERE message_id=? AND recipient='bot:finance'", (said["id"],)
        ).fetchone()["state"]
        jobs = {r["state"] for r in c.execute("SELECT state FROM jobs WHERE message_id=?", (wake["carrier_id"],))}
        assert state == "moot" and jobs == {"canceled"}
        assert not threads.carrier_current(c, carrier, "bot:finance")


def test_an_edit_raises_a_withdrawn_message_again_and_its_new_at_can_be_withdrawn(api):
    root = members_thread(api, members=("human:ana", "human:ben"), title="Lease")
    said = say(api, root, "@ana can you sign the lease?", actor="human:cara")
    withdraw(api, said["id"], token="cara-test")
    assert root not in lane(api)

    edited = api.patch(
        f"/api/v2/messages/{said['id']}",
        json={"text": "@ana @ben can you both sign the lease?"},
        headers=headers("cara-test"),
    )
    assert edited.status_code == 200, edited.text
    assert stored(api, said["id"])["withdrawn_at"] is None
    withdraw(api, said["id"], token="cara-test")
    assert stored(api, said["id"])["withdrawn_at"]
    with api.app.state.store.read() as c:
        waiting = c.execute(
            "SELECT 1 FROM message_deliveries WHERE message_id=? AND recipient LIKE 'human:%' "
            "AND state IN ('pending','delivered','read')",
            (said["id"],),
        ).fetchone()
    assert waiting is None
    assert root not in lane(api)


def test_the_assistant_cannot_withdraw_for_its_person(api, monkeypatch):
    root = members_thread(api, members=("human:ana",), title="Lease")
    said = say(api, root, "@ana can you sign the lease?", actor="human:cara")
    via = Identity("human:cara", "human", "cara@acme.example", via="assistant")
    monkeypatch.setitem(api.app.state.auth.settings.test_identities, "cara-assist", via)
    r = api.post(f"/api/v2/messages/{said['id']}/withdraw", json={}, headers=headers("cara-assist"))
    assert r.status_code == 403, r.text
    assert stored(api, said["id"])["withdrawn_at"] is None
