"""Outgoing webhooks (backend/webhooks.py, backend/webhook_delivery.py, backend/egress.py): who hears of what, the exact
bytes and signature that leave, how a failure is retried, and what the network guard refuses."""

import ipaddress
import json
import time

import httpx
import pytest

from backend import egress
from backend import hubdb as H
from backend import webhook_delivery as D
from backend import webhooks as W
from backend.tests.helpers.tasks_board import api, bot_token, get, headers  # noqa: F401
from backend.tests.helpers.tasks_board import post as _post
from backend.tests.helpers.webhooks import PUBLIC, URL, due, make, net, post, publish, run, sends, verify


def test_the_standard_webhooks_vector_and_our_signature_verify_with_an_independent_verifier():
    published = {
        "webhook-id": "msg_p5jXN8AQM9LWM0D4loKWxJek",
        "webhook-timestamp": "1614265330",
        "webhook-signature": "v1,g0hM9SsE+OTPJTGt/tmIKtSyZlE3uFJELVlNIOLJ1OE=",
    }
    secret, body = "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw", b'{"test": 2432232314}'
    assert verify(secret, published, body, now=1614265330)
    assert D.signature(secret, published["webhook-id"], 1614265330, body) == published["webhook-signature"]
    assert not verify(secret, published, body + b" ", now=1614265330)


def test_a_delivery_carries_a_fresh_timestamp_a_stable_id_and_a_signature_the_receiver_verifies(api, net, monkeypatch):
    made = make(api, events=["custom.*"])
    assert made["secret"].startswith("whsec_") and made["replayed"] is False
    post(api, f"webhooks/{made['id']}/send", {"type": "custom.order", "data": {"order": 42}})
    stamp = [int(time.time())]
    monkeypatch.setattr(D, "_now", lambda: stamp[0])  # the clock each attempt's webhook-timestamp is read from
    net.reply = lambda request: httpx.Response(500)
    assert run(api, net) == 1
    first = net.seen[0]
    due(api)
    stamp[0] += 2  # a later attempt, two seconds on
    assert run(api, net) == 1
    second = net.seen[1]
    assert first.headers["webhook-id"] == second.headers["webhook-id"] == sends(api)[0]["id"]
    assert first.headers["webhook-timestamp"] != second.headers["webhook-timestamp"]
    assert first.content == second.content
    for request in (first, second):
        assert verify(made["secret"], dict(request.headers), request.content)
    envelope = json.loads(first.content)
    assert set(envelope) == {"type", "version", "timestamp", "data", "links"}
    assert envelope["type"] == "custom.order" and envelope["data"] == {"order": 42} and envelope["version"] == 1
    attempts = get(api, f"webhooks/{made['id']}")["recent_attempts"]
    assert [a["status"] for a in attempts] == [500, 500]
    # The request went to the checked address, with the name kept for Host.
    assert first.url.host == "93.184.216.34" and first.headers["host"] == "hooks.acme.example"


def test_the_secret_is_shown_once_and_a_rotation_signs_with_both_for_a_day(api, net):
    made = make(api)
    again = post(api, "webhooks", {"name": "Acme hook", "url": URL, "events": ["*"]}, key="same")["webhook"]
    replay = post(api, "webhooks", {"name": "Acme hook", "url": URL, "events": ["*"]}, key="same")["webhook"]
    assert again["secret"] and replay["replayed"] is True and "secret" not in replay
    assert "secret" not in get(api, f"webhooks/{made['id']}")["webhook"]
    new = post(api, f"webhooks/{made['id']}/rotate", {})["webhook"]["secret"]
    post(api, f"webhooks/{made['id']}/send", {"type": "custom.x"})
    run(api, net)
    request = net.seen[-1]
    assert request.headers["webhook-signature"].count("v1,") == 2
    assert verify(new, dict(request.headers), request.content) and verify(
        made["secret"], dict(request.headers), request.content
    )
    with api.app.state.store.transaction() as c:  # past the day, only the new one signs
        c.execute("UPDATE webhooks SET secret_prev_until=? WHERE id=?", (H.shift(H.now(), hours=-1), made["id"]))
    post(api, f"webhooks/{made['id']}/send", {"type": "custom.y"})
    run(api, net)
    late = net.seen[-1]
    assert late.headers["webhook-signature"].count("v1,") == 1 and not verify(
        made["secret"], dict(late.headers), late.content
    )


def test_retries_follow_the_schedule_then_give_up_once_and_say_so_once_a_day(api, net):
    for failed in range(1, 8):
        low, high = D.RETRY_AFTER[failed - 1] * 0.9, D.RETRY_AFTER[failed - 1] * 1.1
        assert all(low <= D.retry_delay(failed) <= high for _ in range(20))
    assert D.retry_delay(8) is None and D.RETRY_AFTER == (5, 300, 1800, 7200, 18000, 36000, 36000)
    made = make(api, events=["custom.*"])  # not "*": the give-up notice is itself a task event
    post(api, f"webhooks/{made['id']}/send", {"type": "custom.a"})
    post(api, f"webhooks/{made['id']}/send", {"type": "custom.b"})
    net.reply = lambda request: httpx.Response(302, headers={"location": "https://elsewhere.example/"})
    for _ in range(8):
        run(api, net)
        due(api)
    rows = sends(api)
    assert [r["state"] for r in rows] == ["failed", "failed"] and all(r["attempts"] == 8 for r in rows)
    assert all(r["last_status"] == 302 for r in rows)  # a redirect is a failed try and is never followed
    assert {r.url.host for r in net.seen} == {"93.184.216.34"}
    with api.app.state.store.read() as c:
        events = c.execute("SELECT detail FROM events WHERE action='webhook.exhausted'").fetchall()
        notices = c.execute("SELECT id FROM tasks WHERE title LIKE 'Webhook % is not receiving events'").fetchall()
    assert len(events) == 2 and "order" not in events[0][0] and len(notices) == 1
    health = get(api, "health")["checks"]
    assert any(c["id"] == "webhooks" and "Acme hook" in c["summary"] for c in health)
    # A person retries one by hand: same id, tried again from the start.
    shown = get(api, f"webhooks/{made['id']}/sends")["items"]
    net.reply = lambda request: httpx.Response(204)
    post(api, f"webhooks/{made['id']}/sends/{shown[0]['id']}/retry", {})
    run(api, net)
    assert get(api, f"webhooks/{made['id']}/sends/{shown[0]['id']}")["send"]["state"] == "delivered"


def test_an_abort_answer_cancels_and_a_server_error_does_not(api, net):
    made = make(api)
    post(api, f"webhooks/{made['id']}/send", {"type": "custom.a"})
    net.reply = lambda request: httpx.Response(410, headers={"webhook-delivery": "abort-message"})
    run(api, net)
    assert sends(api)[0]["state"] == "canceled"
    post(api, f"webhooks/{made['id']}/send", {"type": "custom.b"})
    net.reply = lambda request: httpx.Response(503)
    run(api, net)
    assert sends(api)[1]["state"] == "ready" and sends(api)[1]["attempts"] == 1


REFUSED_BY_THE_GUARD = [
    "http://hooks.acme.example/x",
    "https://user:pw@hooks.acme.example/x",
    "ftp://hooks.acme.example/x",
]
NOT_PUBLIC_BY_ITS_SPELLING = [
    "https://10.0.0.1/",
    "https://169.254.169.254/latest",
    "https://192.168.1.10/x",
    "https://localhost/x",
    "https://[::1]/x",
    "https://[::ffff:10.0.0.5]/x",
    "https://2130706433/x",
    "https://127.1/x",
    "https://api.localhost/x",
    "https://printer.local/x",
    "https://db.internal/x",
    "https://localhost./x",
]


def _an_address_the_guard_refuses_or_that_is_not_public_by_its_spelling_cannot_be_saved_or_set(api, net):
    """No name lookup at save: an IP literal outside public space, or a local name, is refused like its http twin."""

    def refused(url, path, body):
        reply = api.post("/api/v2/" + path, json=body, headers=headers("ana-test"))
        assert reply.status_code == 422, (url, path, reply.status_code, reply.text)
        return reply.json()

    for url in REFUSED_BY_THE_GUARD:
        refused(url, "webhooks", {"name": "Bad", "url": url, "events": ["*"]})
    made = make(api)
    for url in NOT_PUBLIC_BY_ITS_SPELLING:
        refused(url, "webhooks", {"name": "Bad", "url": url, "events": ["*"]})
        refused(url, "webhooks", {"name": "Bad", "url": url, "events": ["*"], "allow_http": True})
        detail = refused(url, f"webhooks/{made['id']}/update", {"url": url})["error"]["detail"]
        assert "public" in detail or "local" in detail, (url, detail)
        assert get(api, f"webhooks/{made['id']}")["webhook"]["url"] == made["url"], url


def _a_public_ip_literal_and_a_name_that_only_looks_local_can_be_saved(api, net):
    make(api, "https://8.8.8.8/hook")
    make(api, "https://dead.beef/hook")


def _plain_http_is_for_localhost_and_the_owner_switch_alone(api, net):
    post(api, "webhooks", {"name": "Dev", "url": "http://localhost:9000/x", "events": ["*"]}, expected=422)
    post(
        api,
        "webhooks",
        {"name": "Dev", "url": "http://localhost:9000/x", "events": ["*"], "allow_http": True},
        token="ben-test",
        expected=403,
    )
    post(
        api,
        "webhooks",
        {"name": "Dev", "url": "http://hooks.acme.example/x", "events": ["*"], "allow_http": True},
        expected=422,
    )
    made = make(api, "http://localhost:9000/x", allow_http=True)
    assert made["allow_http"] is True
    post(api, f"webhooks/{made['id']}/update", {"allow_http": False}, token="ben-test", expected=403)


def test_the_guard_refuses_private_addresses_proxies_and_follows_no_redirect(monkeypatch):
    seen = {}
    real = httpx.Client

    def spy(*args, **kw):
        seen.update(kw)
        return real(*args, **kw)

    monkeypatch.setattr(httpx, "Client", spy)
    transport = httpx.MockTransport(lambda request: httpx.Response(307, headers={"location": "http://127.0.0.1/"}))
    for address in ("10.0.0.5", "127.0.0.1", "169.254.169.254", "::1", "::ffff:10.0.0.5", "fd00::1"):
        monkeypatch.setattr(egress, "resolve", lambda host, a=address: [ipaddress.ip_address(a)])
        with pytest.raises(egress.Blocked):
            egress.post("https://hooks.acme.example/x", b"{}", {}, transport=transport)
    # A name with one private address among public ones is refused too.
    monkeypatch.setattr(egress, "resolve", lambda host: PUBLIC + [ipaddress.ip_address("10.1.1.1")])
    with pytest.raises(egress.Blocked):
        egress.post("https://hooks.acme.example/x", b"{}", {}, transport=transport)
    monkeypatch.setattr(egress, "resolve", lambda host: PUBLIC)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.acme.example:3128")
    answer = egress.post("https://hooks.acme.example/x", b"{}", {}, transport=transport)
    assert answer.status == 307
    assert seen["trust_env"] is False and seen["follow_redirects"] is False and seen["timeout"] == 30.0
    for url in ("https://user@hooks.acme.example/", "http://hooks.acme.example/", "https://hooks.acme.example:bad/"):
        with pytest.raises(egress.Blocked):
            egress.check(url)
    # Loopback http needs the endpoint's flag and a loopback address.
    monkeypatch.setattr(egress, "resolve", lambda host: [ipaddress.ip_address("127.0.0.1")])
    assert egress.post("http://localhost:9000/x", b"{}", {}, allow_http=True, transport=transport).status == 307
    with pytest.raises(egress.Blocked):
        egress.post("http://localhost:9000/x", b"{}", {}, allow_http=False, transport=transport)
    monkeypatch.setattr(egress, "resolve", lambda host: PUBLIC)
    with pytest.raises(egress.Blocked):
        egress.post("http://hooks.acme.example/x", b"{}", {}, allow_http=True, transport=transport)


def test_egress_keeps_a_kilobyte_by_default_and_clamps_negative_limits(monkeypatch):
    monkeypatch.setattr(egress, "resolve", lambda host: PUBLIC)
    url = "https://hooks.acme.example/x"
    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=b"x" * 2048))
    assert egress.post(url, b"", {}, transport=transport).head == "x" * 1024
    assert egress.post(url, b"", {}, transport=transport, response_bytes=-1).head == ""


def test_a_blocked_address_at_send_time_is_a_failed_attempt_with_the_reason(api, net, monkeypatch):
    made = make(api)
    post(api, f"webhooks/{made['id']}/send", {"type": "custom.a"})
    monkeypatch.setattr(egress, "resolve", lambda host: [ipaddress.ip_address("10.0.0.9")])
    run(api, net)
    row = sends(api)[0]
    assert row["state"] == "ready" and "not public" in row["last_error"] and not net.seen


def test_a_private_task_is_never_published_to_an_endpoint_whose_owner_cannot_read_it(api, net):
    ben, priya = make(api, events=["task.*"], token="ben-test"), make(api, events=["task.*"], token="priya-test")
    ana = make(api, events=["task.*"])
    with api.app.state.store.transaction() as c:
        private = H.task_create(
            c, "human:ben", "Review the sensitive packet", "Details.", "bot:cpo", private=True, lint=False
        )
        public = H.task_create(c, "human:ben", "Plan the launch", "Details.", "bot:cpo", lint=False)
    by_endpoint = {
        hook["id"]: {s["subject"] for s in sends(api, hook["id"]) if s["type"] == "task.created"}
        for hook in (ben, priya, ana)
    }
    assert by_endpoint[ben["id"]] == {private["id"], public["id"]}
    assert by_endpoint[priya["id"]] == {public["id"]}
    # Guard S4: manager/Owner org-chain visibility is live browser-only, never background webhooks.
    assert by_endpoint[ana["id"]] == {public["id"]}
    for hook in (priya, ana):
        for row in sends(api, hook["id"]):
            assert "sensitive" not in row["body"]
    envelope = json.loads(
        next(s for s in sends(api, ben["id"]) if s["subject"] == public["id"] and s["type"] == "task.created")["body"]
    )
    assert envelope["type"] == "task.created" and envelope["data"]["title"] == "Plan the launch"
    assert envelope["links"]["app"].endswith("#/task/" + public["id"])


def test_a_task_event_names_its_owner_and_requester_as_the_api_does_with_real_values(api, net):
    hook = make(api, events=["task.*"])
    with api.app.state.store.transaction() as c:
        task = H.task_create(c, "human:ben", "Plan the launch", "Details.", "bot:cpo", lint=False)
    data = json.loads(next(s for s in sends(api, hook["id"]) if s["type"] == "task.created")["body"])["data"]
    assert data["id"] == task["id"]
    assert data["owner_id"] == "bot:cpo" and data["requester_id"] == "human:ben"
    assert "owner" not in data and "requester" not in data  # the API names, nothing beside them


def test_task_changes_are_published_with_their_own_names_and_a_retried_write_sends_nothing_twice(api, net):
    made = make(api, events=["task.done", "task.assigned"])
    task = _post(api, "tasks", {"owner": "ops", "title": "Ship it", "body": "Ship it."})
    _post(api, f"tasks/{task['id']}/done", {"note": "Shipped."})
    kinds = [s["type"] for s in sends(api, made["id"])]
    assert kinds.count("task.done") == 1
    first = publish(api, "task.done", task["id"], {"id": task["id"], "title": "Ship it"}, "bot:ops", revision="r1")
    second = publish(api, "task.done", task["id"], {"id": task["id"], "title": "Ship it"}, "bot:ops", revision="r1")
    assert (first, second) == (1, 0)


def _a_bot_without_the_send_switch_is_refused(api, net):
    made = make(api)
    with api.app.state.store.transaction() as c:
        with pytest.raises(W.Refused, match="switch is off"):
            W.publish(c, "custom.x", "s", {}, "bot:ops", only=made["id"])
        with pytest.raises(W.Refused, match="does not exist"):
            W.publish(c, "custom.x", "s", {}, "human:ana", only="ep_missing")
        c.execute(
            "INSERT OR REPLACE INTO email_sending_policies VALUES('bot:ops','{\"mode\":\"on_their_own\"}',?,?)",
            (H.now(), "human:ana"),
        )
        assert W.publish(c, "custom.x", "s", {}, "bot:ops", only=made["id"]) == 1
    post(api, f"webhooks/{made['id']}/pause", {})
    with api.app.state.store.transaction() as c:
        with pytest.raises(W.Refused, match="paused"):
            W.publish(c, "custom.x", "s", {}, "human:ana", only=made["id"])


def test_a_bot_asks_a_person_approves_and_the_person_owns_the_endpoint(api, net):
    bot = bot_token(api, "ops")
    body = {"name": "Ops hook", "url": URL, "events": ["custom.*"]}
    asked = post(api, "webhooks", body, token=bot)
    assert asked["approval"]["status"] == "pending" and asked["webhook"] is None
    again = post(api, "webhooks", body, token=bot, key="another")
    assert again["approval"]["id"] == asked["approval"]["id"]
    assert get(api, "webhooks")["items"] == []
    rid, task = asked["approval"]["id"], asked["approval"]["task_id"]
    shown = get(api, f"oks/{rid}")["shown_hash"]  # Ana opens what it would make, and OKs it
    post(api, f"tasks/{task}/asks/{rid}/ok", {"shown_hash": shown})
    made = post(api, "webhooks", body, token=bot)["webhook"]
    assert made["created_by"] == "human:ana" and made["requested_by"] == "bot:ops" and made["url"].endswith("/…")
    assert [h["id"] for h in get(api, "webhooks")["items"]] == [made["id"]]
    again = post(api, "webhooks", body, token=bot, key="third")  # the OK was used: a new ask
    assert again["approval"]["id"] != asked["approval"]["id"]
    post(api, f"webhooks/{made['id']}/rotate", {}, token=bot, expected=403)  # a bot manages none
    post(api, f"webhooks/{made['id']}/send", {"type": "custom.x"}, token=bot, expected=403)  # switch off


def test_people_manage_their_own_endpoints_and_the_owner_all(api, net):
    mine = make(api, token="ben-test")
    assert get(api, "webhooks", token="priya-test")["items"] == []
    get(api, f"webhooks/{mine['id']}", token="priya-test", expected=404)
    post(api, f"webhooks/{mine['id']}/pause", {}, token="priya-test", expected=403)
    listed = get(api, "webhooks")["items"]  # the owner sees it, and may pause or delete it, never edit it (FV-16)
    assert [h["id"] for h in listed] == [mine["id"]] and listed[0]["can_change"] is True
    assert listed[0]["can_edit"] is False
    post(api, f"webhooks/{mine['id']}/update", {"name": "Renamed"}, expected=403)
    renamed = post(api, f"webhooks/{mine['id']}/update", {"name": "Renamed"}, token="ben-test")["webhook"]
    assert renamed["name"] == "Renamed" and renamed["revision"] == 2 and renamed["can_edit"] is True
    # What it hears is Ben's to change: it is built from what Ben may read.
    post(api, f"webhooks/{mine['id']}/update", {"events": ["task.done"]}, expected=403)
    updated = post(api, f"webhooks/{mine['id']}/update", {"events": ["task.done"]}, token="ben-test")["webhook"]
    assert updated["events"] == ["task.done"] and updated["revision"] == 3
    post(api, f"webhooks/{mine['id']}/update", {"name": "x", "expected_revision": 1}, token="ben-test", expected=409)
    paused = post(api, f"webhooks/{mine['id']}/pause", {"reason": "Maintenance"})["webhook"]
    assert paused["enabled"] is False and paused["paused_reason"] == "Maintenance"
    post(api, f"webhooks/{mine['id']}/send", {"type": "custom.x"}, token="ben-test", expected=409)
    post(api, f"webhooks/{mine['id']}/resume", {}, expected=403)  # turning it on sends Ben's data: Ben's call
    post(api, f"webhooks/{mine['id']}/resume", {}, token="ben-test")
    post(api, f"webhooks/{mine['id']}/send", {"type": "custom.x"}, token="ben-test")
    post(api, f"webhooks/{mine['id']}/send", {"type": "task.done"}, token="ben-test", expected=422)  # custom names only
    post(api, f"webhooks/{mine['id']}/example", {"type": "task.done"}, token="ben-test")
    assert {s["type"] for s in sends(api, mine["id"])} == {"custom.x", "task.done"}
    gone = post(api, f"webhooks/{mine['id']}/delete", {}, token="ben-test")
    assert gone["canceled"] == 2 and {s["state"] for s in sends(api, mine["id"])} == {"canceled"}
    get(api, f"webhooks/{mine['id']}", token="ben-test", expected=404)


def test_the_list_counts_seven_days_and_the_send_log_shows_state_attempts_and_next_try(api, net):
    made = make(api)
    for name in ("a", "b", "c"):
        post(api, f"webhooks/{made['id']}/send", {"type": f"custom.{name}"})
    net.reply = lambda request: httpx.Response(200) if b"custom.a" in request.content else httpx.Response(500)
    run(api, net)
    listed = get(api, "webhooks")["items"][0]
    assert listed["last_7_days"] == {"delivered": 1, "failed": 0, "pending": 2}
    log = get(api, f"webhooks/{made['id']}/sends")
    states = {row["type"]: row for row in log["items"]}
    assert states["custom.a"]["state"] == "delivered" and states["custom.a"]["next_attempt_at"] is None
    assert states["custom.b"]["state"] == "ready" and states["custom.b"]["attempts"] == 1
    assert states["custom.b"]["last_status"] == 500 and states["custom.b"]["next_attempt_at"]
    assert log["more"] is False
    only = get(api, f"webhooks/{made['id']}/sends?state=delivered")["items"]
    assert [row["type"] for row in only] == ["custom.a"]


def test_at_most_two_sends_to_one_host_are_in_flight_and_a_crashed_worker_gives_its_send_back(api, net):
    first, second = make(api), make(api)
    for hook in (first, second):
        for n in range(2):
            post(api, f"webhooks/{hook['id']}/send", {"type": f"custom.n{n}"})
    store = api.app.state.store
    now = H.now()
    claimed = [D.claim(store, now) for _ in range(4)]
    assert len([c for c in claimed if c]) == 2  # the third waits for a free slot
    with store.transaction() as c:
        c.execute("UPDATE webhook_sends SET claimed_at=? WHERE state='sending'", (H.shift(now, seconds=-300),))
    assert D.recover(store, now) == 2
    assert {s["state"] for s in sends(api)} == {"ready"}
    # A second host is not held up by the first.
    other = make(api, "https://other.acme.example/tico")
    post(api, f"webhooks/{other['id']}/send", {"type": "custom.z"})
    with store.transaction() as c:
        c.execute(
            "UPDATE webhook_sends SET state='sending', claimed_at=? WHERE webhook_id IN (?,?)",
            (now, first["id"], second["id"]),
        )
    assert D.claim(store, H.now()) is not None and sends(api, other["id"])[0]["state"] == "sending"


def test_a_saturated_host_with_a_long_backlog_does_not_hold_up_a_due_send_to_another_host(api, net):
    busy, other = make(api), make(api, "https://other.acme.example/tico")
    for n in range(D.PER_HOST):
        post(api, f"webhooks/{busy['id']}/send", {"type": f"custom.n{n}"})
    post(api, f"webhooks/{other['id']}/send", {"type": "custom.z"})
    store = api.app.state.store
    now = H.now()
    with store.transaction() as c:
        c.execute("UPDATE webhook_sends SET state='sending', claimed_at=? WHERE webhook_id=?", (now, busy["id"]))
        c.execute("UPDATE webhook_sends SET next_attempt_at=? WHERE webhook_id=?", (now, other["id"]))
        # More ready sends to the busy host than one claim reads, every one older than the other host's.
        for n in range(150):
            c.execute(
                "INSERT INTO webhook_sends (id, event_id, webhook_id, type, body, next_attempt_at, created_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (f"backlog-{n}", f"backlog-{n}", busy["id"], "custom.b", "{}", H.shift(now, seconds=-600 + n), now),
            )
    assert D.claim(store, now) is not None
    assert sends(api, other["id"])[0]["state"] == "sending"
    assert D.claim(store, now) is None  # the busy host still holds no more than PER_HOST
    assert len([s for s in sends(api, busy["id"]) if s["state"] == "sending"]) == D.PER_HOST


def test_an_hourly_rate_makes_sends_wait_and_never_drops_them(api, net):
    made = make(api, rate_per_hour=2)
    for n in range(3):
        post(api, f"webhooks/{made['id']}/send", {"type": f"custom.n{n}"})
    assert run(api, net) == 2
    waiting = [s for s in sends(api) if s["state"] == "ready"]
    assert len(waiting) == 1 and waiting[0]["next_attempt_at"] > H.now()


def test_a_copy_for_rehearsal_sends_nothing_and_says_so(api, net):
    made = make(api)
    post(api, f"webhooks/{made['id']}/send", {"type": "custom.a"})
    assert run(api, net, rehearsal=True) == 0
    row = sends(api)[0]
    assert row["state"] == "withheld" and not net.seen
    post(api, f"webhooks/{made['id']}/sends/{row['id']}/retry", {}, expected=409)


def test_an_event_reaches_100_endpoints_and_warns_when_more_are_eligible(api, net, caplog):
    for token, count in (("ana-test", 50), ("ben-test", 50), ("priya-test", 2)):
        for _ in range(count):
            make(api, events=["custom.*"], token=token)
    assert publish(api, "custom.big", "s1", {"n": 1}, "human:ana", revision=1) == 100
    assert publish(api, "custom.big", "s1", {"n": 1}, "human:ana", revision=1) == 0
    warning = "Webhook event custom.big:s1:1 (custom.big) skipped 2 endpoints after reaching its cap of 100"
    assert caplog.messages.count(warning) == 1
    with api.app.state.store.read() as c:
        assert c.execute("SELECT skipped FROM webhook_events").fetchone()[0] == 2
    summary = [c for c in get(api, "health")["checks"] if c["id"] == "webhooks"]
    assert summary and "skipped" in summary[0]["summary"]


def test_the_hourly_cleanup_keeps_a_month_of_sends_and_two_hundred_attempts(api, net):
    made = make(api)
    old = H.shift(H.now(), days=-31)
    with api.app.state.store.transaction() as c:
        for n in range(3):
            c.execute(
                "INSERT INTO webhook_events(id,type,subject,created_at) VALUES(?,?,?,?)",
                (f"e{n}", "custom.x", "s", old if n < 2 else H.now()),
            )
        c.execute(
            "INSERT INTO webhook_sends(id,event_id,webhook_id,type,body,state,next_attempt_at,created_at) VALUES('old','e0',?,'custom.x','{}','delivered',?,?)",
            (made["id"], old, old),
        )
        c.execute(
            "INSERT INTO webhook_sends(id,event_id,webhook_id,type,body,state,next_attempt_at,created_at) VALUES('new','e2',?,'custom.x','{}','delivered',?,?)",
            (made["id"], H.now(), H.now()),
        )
        c.execute(
            "INSERT INTO webhook_sends(id,event_id,webhook_id,type,body,state,next_attempt_at,created_at) VALUES('wait','e1',?,'custom.x','{}','ready',?,?)",
            (made["id"], old, old),
        )
        for n in range(250):
            c.execute(
                "INSERT INTO webhook_attempts(send_id,webhook_id,n,created_at,timestamp_sent) VALUES('new',?,?,?,0)",
                (made["id"], n + 1, H.shift(H.now(), seconds=n)),
            )
        D.prune(c)
        assert [r[0] for r in c.execute("SELECT id FROM webhook_sends ORDER BY id")] == ["new", "wait"]
        assert c.execute("SELECT count(*) FROM webhook_events").fetchone()[0] == 1
        assert c.execute("SELECT count(*) FROM webhook_attempts").fetchone()[0] == 200
        assert c.execute("SELECT min(n) FROM webhook_attempts").fetchone()[0] == 51  # the newest 200 stay


def test_an_endpoint_cannot_subscribe_to_events_only_rules_see(api):
    for name in ("webhook.received", "tico.notice"):
        assert "rule with forward" in json.dumps(
            post(api, "webhooks", {"name": "x", "url": URL, "events": [name]}, expected=422)
        )
    make(api, events=["*"])  # a star still works: it means what is sent


def test_publish_to_one_endpoint_checks_the_actor_against_that_endpoint(api):
    bens = make(api, events=["custom.*"], token="ben-test")
    api.app.state.auth.owner_email = "ana@acme.example"  # the roster's owner, as a rule's maker is rebuilt from it
    with api.app.state.store.transaction() as c:
        with pytest.raises(W.Refused, match="may send to it"):
            W.publish(c, "custom.x", "s", {}, "human:priya", only=bens["id"])
        assert W.publish(c, "custom.x", "s", {}, "human:ben", only=bens["id"]) == 1
        assert W.publish(c, "custom.y", "s", {}, "human:ana", only=bens["id"]) == 1  # an admin may
        assert W.publish(c, "custom.z", "s", {}, H.TICO_ACTOR, only=bens["id"]) == 1
        c.execute(
            "INSERT OR REPLACE INTO email_sending_policies VALUES('bot:ops','{\"mode\":\"on_their_own\"}',?,?)",
            (H.now(), "human:ana"),
        )
        narrow = W.publish(c, "custom.w", "s", {}, "bot:ops", only=bens["id"])
        assert narrow == 1
        c.execute("UPDATE webhooks SET events='[\"task.*\"]' WHERE id=?", (bens["id"],))
        with pytest.raises(W.Refused, match="does not listen"):
            W.publish(c, "custom.v", "s", {}, "bot:ops", only=bens["id"])


def test_a_custom_event_about_a_private_task_is_refused_to_an_endpoint_whose_owner_cannot_read_it(api):
    priyas = make(api, events=["custom.*"], token="priya-test")
    bens = make(api, events=["custom.*"], token="ben-test")
    with api.app.state.store.transaction() as c:
        private = H.task_create(
            c, "human:ben", "Review the sensitive packet", "Details.", "bot:cpo", private=True, lint=False
        )
        with pytest.raises(W.Refused, match="may not read this"):
            W.publish(c, "custom.x", private["id"], {"text": "sensitive"}, H.TICO_ACTOR, only=priyas["id"])
        assert W.publish(c, "custom.x", private["id"], {"text": "sensitive"}, H.TICO_ACTOR, only=bens["id"]) == 1
        assert W.publish(c, "custom.x", "not-a-task", {"text": "fine"}, H.TICO_ACTOR, only=priyas["id"]) == 1


def test_an_endpoint_whose_owner_has_left_hears_nothing(api, net, monkeypatch):
    from backend import auth as A

    ben, ana = make(api, events=["task.*", "custom.*"], token="ben-test"), make(api, events=["task.*", "custom.*"])
    monkeypatch.setattr(A, "standing", lambda c, pid: "left" if pid == "ben" else "")
    with api.app.state.store.transaction() as c:
        public = H.task_create(
            c, "human:ben", "Plan the launch", "Details.", "bot:cpo", lint=False
        )  # Ben is still a party
    publish(api, "custom.note", "n1", {"text": "company news"}, H.TICO_ACTOR)
    assert sends(api, ben["id"]) == []
    assert {s["subject"] for s in sends(api, ana["id"])} >= {public["id"], "n1"}


def test_a_paused_endpoint_has_the_events_of_its_pause_kept_for_send_missed(api, net):
    only = make(api, events=["custom.*"])
    post(api, f"webhooks/{only['id']}/pause", {})
    assert publish(api, "custom.a", "during", {"n": 1}, "human:ana") == 0
    post(api, f"webhooks/{only['id']}/resume", {})
    assert sends(api, only["id"]) == []
    assert post(api, f"webhooks/{only['id']}/replay", {"since": "2020-01-01"})["queued"] == 1
    assert [s["subject"] for s in sends(api, only["id"])] == ["during"]
    with api.app.state.store.transaction() as c:  # no endpoint at all: nothing is journaled
        c.execute("UPDATE webhooks SET deleted_at=?", (H.now(),))
        before = c.execute("SELECT count(*) FROM webhook_events").fetchone()[0]
        W.publish(c, "custom.a", "none", {"n": 2}, "human:ana")
        assert c.execute("SELECT count(*) FROM webhook_events").fetchone()[0] == before


def test_endpoints_that_cannot_read_an_event_do_not_use_up_its_fan_out_places(api, net, monkeypatch):
    monkeypatch.setattr(W, "MAX_PER_EVENT", 2)
    blind = [
        make(api, events=["task.*"], token="priya-test") for _ in range(2)
    ]  # older, and cannot read a private task
    ben = make(api, events=["task.*"], token="ben-test")
    with api.app.state.store.transaction() as c:
        private = H.task_create(
            c, "human:ben", "Review the sensitive packet", "Details.", "bot:cpo", private=True, lint=False
        )
    assert [s["subject"] for s in sends(api, ben["id"]) if s["type"] == "task.created"] == [private["id"]]
    assert all(sends(api, b["id"]) == [] for b in blind)


def test_a_held_message_reaches_only_the_people_who_can_read_its_thread(api):
    """An owner or admin hears of a held message only where they could read its thread (docs/webhooks.md). Ana owns the
    company and is in neither the room nor the DM, so she hears of neither; Ben, an admin, is in both and hears of
    both; Priya reads both but is not an admin, so she hears of neither."""
    from backend import threads

    api.app.state.auth.owner_email = "ana@acme.example"
    api.app.state.auth.bot_admins = {"ben@acme.example"}
    with api.app.state.store.transaction() as c:
        room = threads.create(c, "human:ben", title="Launch", audience="members", members=["human:priya"])
        dm = threads.dm(c, "human:ben", ["human:priya"], title="")
        for thread in (room, dm):
            data = {
                "thread_id": thread["id"],
                "id": "m-held",
                "from_actor": "human:ben",
                "rule": "no-prices",
                "hold": "h-1",
            }
            heard = {
                who: W.view_for(c, who, "message.held", "m-held", data, {}) is not None
                for who in ("human:ana", "human:ben", "human:priya")
            }
            assert heard == {"human:ana": False, "human:ben": True, "human:priya": False}, thread["audience"]


# ----------------------------------------------------------------------------- thread producers (backend/thread_webhooks.py)
def test_a_committed_thread_write_queues_its_event_once_and_a_rolled_back_one_queues_none(api, net):
    from backend import threads

    ben = make(api, events=["thread.*", "message.*"], token="ben-test")
    with api.app.state.store.transaction() as c:
        room = threads.create(c, "human:ben", title="Launch", audience="members", members=["human:priya"])
        said = threads.post(c, "human:ben", room["id"], "Kickoff at noon")
    kinds = [(s["type"], s["subject"]) for s in sends(api, ben["id"])]
    assert kinds == [("thread.created", room["id"]), ("message.created", said["id"])]
    with pytest.raises(RuntimeError):
        with api.app.state.store.transaction() as c:
            threads.post(c, "human:ben", room["id"], "Never sent")
            threads.create(c, "human:ben", title="Gone", audience="members", members=[])
            raise RuntimeError("rolled back")
    assert len(sends(api, ben["id"])) == 2, "a rolled-back write queues nothing"


def test_a_held_post_tells_only_the_people_who_can_read_its_thread(api, net, monkeypatch):
    from backend import org_rule_check, threads

    ben = make(api, events=["message.*"], token="ben-test")
    priya = make(api, events=["message.*"], token="priya-test")  # reads the thread, is not an admin
    owner = make(api, events=["message.*"])  # Ana owns the company and is not in the thread
    api.app.state.auth.bot_admins = {"ben@acme.example"}  # a held message is for owners and admins
    with api.app.state.store.transaction() as c:
        room = threads.create(c, "human:ben", title="Pricing", audience="members", members=["human:priya"])
    gate = {"held": {"id": "hold-1"}, "rule": {"id": "no-prices", "text": "No prices"}, "hold_id": "hold-1"}
    monkeypatch.setattr(org_rule_check, "apply", lambda c, v, p=None, r=None, **_: gate)
    with api.app.state.store.transaction() as c:
        threads.post(c, "human:ben", room["id"], "The price is $10", checked={"outcome": "broken"})
        threads.post(
            c,
            "human:ben",
            None,
            "$10",
            checked={"outcome": "broken"},
            start={"title": "New", "audience": "members", "members": ["human:priya"]},
        )
    held = [s for s in sends(api, ben["id"]) if s["type"] == "message.held"]
    assert [s["subject"] for s in held] == ["hold-1"], "a held first message has no thread readers to tell"
    body = json.loads(held[0]["body"])
    assert body["data"]["rule"] == "no-prices" and body["data"]["thread_id"] == room["id"]
    assert "$10" not in held[0]["body"], "a held event never carries the words"
    assert [s for s in sends(api, owner["id"]) if s["type"] == "message.held"] == []
    assert [s for s in sends(api, priya["id"]) if s["type"] == "message.held"] == []


def test_endpoint_addresses_plain_http_and_refused_senders_story(api, net, subtests):
    """Endpoint addresses and the senders the rules refuse, on one app: each check makes its own endpoints and reads
    only its own rows, and every privacy, permission and guard assertion runs as it did on its own."""
    for check in (
        _an_address_the_guard_refuses_or_that_is_not_public_by_its_spelling_cannot_be_saved_or_set,
        _a_public_ip_literal_and_a_name_that_only_looks_local_can_be_saved,
        _plain_http_is_for_localhost_and_the_owner_switch_alone,
        _a_bot_without_the_send_switch_is_refused,
    ):
        with subtests.test(check.__name__):
            check(api, net)


# FV-16 webhooks: an endpoint delivers what its maker (`created_by`) may read, so only the maker changes where or what
# it delivers, and a send is checked again against the maker's standing and the subject at the moment it goes out.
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
    assert post(api, f"webhooks/{bens['id']}/pause", {})["webhook"]["enabled"] is False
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
