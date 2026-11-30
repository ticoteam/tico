"""Hub integration tests for Option C inbox automation:
- Mail actions (`archive`, `label`) on `find` mail items + enriched `_find_mail` metadata (`thread`, `labels`, `category`).
- `bot_turn` targeting `assistant:<pid>` permission boundary (owner allowed, cross-person refused).
- Unified `sweep` section on a `message` automation (receipt filters + scheduled sweep + overlap guard).
- `notify_person` action (Assistant room without wake, refuses non-person owner, thread dedupe, daily cap, Web Push).
"""

import json
from datetime import datetime, timezone

from backend import automation_actions as A
from backend import automations as AU
from backend import web_push
from backend.store import H
from backend.tests.helpers.api import post
from backend.tests.helpers.fake_gmail import fake_gmail  # noqa: F401 - pytest fixture


def sql(api, query, args=()):
    with api.app.state.store.read() as c:
        return [dict(r) for r in c.execute(query, args)]


def _person_auto(owner="person:ana", aid="auto_np", name="Inbox"):
    return {
        "id": aid,
        "flow": {"name": name, "owner": owner, "trigger": {"type": "message", "inbox": "ana@acme.example"}},
        "assistant_bot": "assistant",
    }


# ---------------------------------------------------------------------------- mail actions on find items & metadata
def test_mail_actions_work_on_find_mail_items_and_find_mail_keeps_metadata(api, fake_gmail):
    now = int(datetime.now(timezone.utc).timestamp())
    fake_gmail.add(
        "ana@acme.example",
        "m_find_1",
        sender="billing@vendor.example",
        subject="Invoice #42",
        snippet="s" * 600,
        labels=["INBOX", "CATEGORY_UPDATES"],
        epoch=now + 60,
    )
    with api.app.state.store.read() as c:
        found = A.find(c, {}, "mail", "Invoice", 10, ("", ""), mailboxes=["ana@acme.example"])
    assert len(found) == 1
    item = found[0]
    assert item["source"] == "mail"
    assert item["thread"]
    assert item["labels"] == ["INBOX", "CATEGORY_UPDATES"]
    assert item["category"] == "updates"
    assert len(item["snippet"]) == 400

    # Per-item archive and label work directly when values holds {"item": item} (as a find thread does)
    with api.app.state.store.transaction() as c:
        res_label = A.run(c, _person_auto(), "run_f1", "label", {"name": "Finance"}, {"item": item}, step="gate")
        res_arch = A.run(c, _person_auto(), "run_f1", "archive", {}, {"item": item}, step="gate")
    assert res_label["ok"] and res_label["queued"]
    assert res_arch["ok"] and res_arch["queued"]
    queued = sql(
        api, "SELECT action, mailbox, msg_id FROM automation_mail_actions WHERE run_id='run_f1' ORDER BY rowid"
    )
    assert queued == [
        {"action": "label", "mailbox": "ana@acme.example", "msg_id": "m_find_1"},
        {"action": "archive", "mailbox": "ana@acme.example", "msg_id": "m_find_1"},
    ]


# ---------------------------------------------------------------------------- bot_turn targeting assistant:<pid>
def test_bot_turn_assistant_allowed_for_owner_and_refused_cross_person(api):
    # Ana can save a bot_turn targeting assistant:ana
    own_flow = {
        "name": "Ana assistant turn",
        "owner": "person:ana",
        "trigger": {"type": "event", "name": "custom.ping"},
        "steps": [{"id": "t", "type": "bot_turn", "bot": "assistant:ana", "prompt": "Check this"}],
    }
    created = post(api, "automations", own_flow)
    assert created["steps"][0]["bot"] == "assistant:ana"

    # Ana cannot save a bot_turn targeting assistant:ben (cross-person refused)
    cross_flow = {
        **own_flow,
        "name": "Cross person",
        "steps": [{"id": "t", "type": "bot_turn", "bot": "assistant:ben", "prompt": "Steal"}],
    }
    refused = post(api, "automations", cross_flow, expected=403)
    assert refused["error"]["code"] == "forbidden"

    # Also refused inside sweep.steps
    cross_sweep = {
        "name": "Cross sweep",
        "owner": "person:ana",
        "trigger": {"type": "message", "inbox": "ana@acme.example"},
        "steps": [],
        "sweep": {
            "times": ["08:00"],
            "tz": "UTC",
            "steps": [
                {"id": "f", "type": "find", "source": "mail", "query": "in:inbox", "limit": 10},
                {"id": "g", "type": "gather"},
                {"id": "t", "type": "bot_turn", "bot": "assistant:ben", "prompt": "{{g.items}}"},
            ],
        },
    }
    refused_sweep = post(api, "automations", cross_sweep, expected=403)
    assert refused_sweep["error"]["code"] == "forbidden"

    # Running ana's own assistant:ana bot_turn opens a routine task on the assistant bot
    run = post(api, f"automations/{created['id']}/run", {})["run"]
    assert run["status"] == "ok"
    assert run["steps"][0]["outputs"]["turn"]["bot"] == api.app.state.store.settings.assistant_bot


# ---------------------------------------------------------------------------- notify_person action
def test_notify_person_posts_to_assistant_room_without_waking_and_refuses_non_person(api):
    # Non-person owners (bot and group) are refused both at runtime and on save
    for bad_owner in ("bot:ops", "group:engineering"):
        with api.app.state.store.transaction() as c:
            res = A.run(c, _person_auto(owner=bad_owner), "run_bad", "notify_person", {"text": "Hi"}, {})
        assert res["ok"] is False and "person-owned" in res["detail"]

    refused_save = post(
        api,
        "automations",
        {
            "name": "Bot notify",
            "owner": "bot:ops",
            "trigger": {"type": "event", "name": "custom.ping"},
            "steps": [{"id": "n", "type": "action", "do": "notify_person", "args": {"text": "Hi"}}],
        },
        expected=403,
    )
    assert refused_save["error"]["code"] == "forbidden"

    # Person-owned automation posts into Ana's Assistant room without queueing a wake job
    jobs_before = sql(api, "SELECT count(*) AS n FROM jobs")[0]["n"]
    with api.app.state.store.transaction() as c:
        res = A.run(c, _person_auto(owner="person:ana"), "run_ok", "notify_person", {"text": "Urgent from CEO"}, {})
    assert res["ok"] is True and res["room"] and res["pushed"] is False
    jobs_after = sql(api, "SELECT count(*) AS n FROM jobs")[0]["n"]
    assert jobs_after == jobs_before  # NO wake of the Assistant

    msgs = sql(
        api, "SELECT body, refs FROM messages WHERE conversation_id=? ORDER BY rowid DESC LIMIT 1", (res["room"],)
    )
    assert len(msgs) == 1 and msgs[0]["body"] == "Urgent from CEO"
    assert json.loads(msgs[0]["refs"])["notify_person"] is True


def test_notify_person_dedupes_by_thread_and_enforces_daily_cap(api):
    # Per-thread dedupe: second notification for the same mail thread is suppressed
    msg_val = {"message": {"source": "mail", "mailbox": "ana@acme.example", "id": "m1", "thread": "th_vip"}}
    with api.app.state.store.transaction() as c:
        first = A.run(c, _person_auto(aid="auto_dedupe"), "run_1", "notify_person", {"text": "First"}, msg_val)
        second = A.run(
            c,
            _person_auto(aid="auto_dedupe"),
            "run_2",
            "notify_person",
            {"text": "Second"},
            {"message": {**msg_val["message"], "id": "m2"}},
        )
    assert first["ok"] is True and first.get("deduped") is None
    assert second["ok"] is True and second.get("deduped") is True

    # Daily cap: 10 notifications succeed, 11th is capped
    results = []
    for i in range(A.NOTIFY_DAILY_CAP + 1):
        with api.app.state.store.transaction() as c:
            res = A.run(
                c,
                _person_auto(aid="auto_cap"),
                f"run_c{i}",
                "notify_person",
                {"text": f"Alert {i}"},
                {"message": {"source": "mail", "mailbox": "ana@acme.example", "id": f"mc{i}", "thread": f"th_{i}"}},
            )
            results.append(res)
    assert all(r["ok"] and not r.get("capped") for r in results[: A.NOTIFY_DAILY_CAP])
    assert results[-1]["ok"] is True and results[-1].get("capped") is True
    posted = sql(
        api,
        "SELECT count(*) AS n FROM events WHERE action='automation.notify_person' AND target='auto_cap'",
    )[0]["n"]
    assert posted == A.NOTIFY_DAILY_CAP


def test_notify_person_triggers_web_push_only_when_push_true(api, monkeypatch):
    sent = []
    monkeypatch.setattr(web_push, "transmit", lambda endpoint, body, headers: (sent.append(endpoint), 201)[1])

    # Enable browser notifications + register a push subscription for Ana
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    p256dh = web_push.b64u(
        key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    )
    auth_secret = web_push.b64u(b"0123456789abcdef")
    store = api.app.state.store
    vault = api.app.state.vault
    ans = post(api, "humans/ana", {"notify_browser": True})
    assert ans["notify_browser"] is True
    with store.transaction() as c:
        c.execute(
            "INSERT INTO push_subscriptions(id, actor, endpoint, p256dh, auth, created_at) VALUES(?,?,?,?,?,?)",
            ("sub_1", "human:ana", "https://push.example.com/sub1", p256dh, auth_secret, H.now()),
        )

    auto = {**_person_auto(aid="auto_push"), "store": store, "vault": vault}

    # push: false -> no Web Push transmitted
    with store.transaction() as c:
        r_no = A.run(c, auto, "run_p0", "notify_person", {"text": "Quiet digest", "push": False}, {})
    assert r_no["ok"] is True and r_no["pushed"] is False
    assert sent == []

    # push: true -> dispatches Web Push via web_push.send
    futures = []
    orig_send = web_push.send

    def capture_send(*args, **kwargs):
        futs = orig_send(*args, **kwargs)
        futures.extend(futs)
        return futs

    monkeypatch.setattr(web_push, "send", capture_send)
    with store.transaction() as c:
        r_yes = A.run(c, auto, "run_p1", "notify_person", {"text": "VIP urgent", "push": True}, {})
    assert r_yes["ok"] is True and r_yes["pushed"] is True
    for fut in futures:
        fut.result(timeout=5)
    assert sent == ["https://push.example.com/sub1"]


# ---------------------------------------------------------------------------- unified sweep on message automation
def test_message_automation_with_sweep_runs_receipt_filter_and_scheduled_sweep(api, fake_gmail):
    now_dt = datetime.now(timezone.utc)
    now_epoch = int(now_dt.timestamp())
    flow = {
        "name": "Ana Inbox Option C",
        "owner": "person:ana",
        "trigger": {"type": "message", "inbox": "ana@acme.example"},
        "steps": [
            {
                "id": "receipt_gate",
                "type": "filter",
                "rules": [
                    {
                        "when": [{"field": "message.from", "op": "is", "value": "vip@acme.example"}],
                        "then": [{"do": "notify_person", "args": {"text": "VIP: {{message.subject}}", "push": True}}],
                        "stop": True,
                    }
                ],
            }
        ],
        "sweep": {
            "times": ["08:00", "16:00"],
            "tz": "UTC",
            "weekend_times": ["10:00"],
            "steps": [
                {"id": "sw_find", "type": "find", "source": "mail", "query": "in:inbox", "limit": 20},
                {"id": "sw_gather", "type": "gather", "out": "digest"},
                {
                    "id": "sw_notify",
                    "type": "action",
                    "do": "notify_person",
                    "args": {"text": "Sweep found {{digest.count}} items"},
                },
            ],
        },
    }
    created = post(api, "automations", flow)
    aid = created["id"]
    assert created["sweep"]["times"] == ["08:00", "16:00"]
    assert created["next_sweep"] is not None

    # 1) Receipt trigger fires immediate deterministic filter (zero LLM cost)
    class _Mail:
        msg_id = "m_vip"
        thread_id = "th_vip_1"
        from_addr = "vip@acme.example"
        from_header = "VIP <vip@acme.example>"
        to = ["ana@acme.example"]
        cc = []
        subject = "Call me"
        snippet = "Urgent"
        body = "Urgent"
        labels = ["INBOX"]
        list_id = ""
        has_unsubscribe = False
        attachments = []
        known_sender = True
        is_internal = True
        date = now_dt.isoformat()
        epoch = now_epoch + 10

    store = api.app.state.store
    with store.transaction() as c:
        rids = AU.on_mail(c, "ana@acme.example", _Mail())
    assert len(rids) == 1
    store.automations.drain()
    receipt_run = sql(api, "SELECT status, saved_state FROM automation_runs WHERE id=?", (rids[0],))[0]
    assert receipt_run["status"] == "ok"
    receipt_steps = json.loads(receipt_run["saved_state"])["steps"]
    assert [s["id"] for s in receipt_steps] == ["receipt_gate"]

    # 2) Scheduled sweep fires sweep.steps on tick when next_due_at is reached
    fake_gmail.add(
        "ana@acme.example",
        "m_sweep_1",
        sender="partner@external.example",
        subject="Partnership",
        snippet="Let us chat",
        labels=["INBOX"],
        epoch=now_epoch + 120,
    )
    due_iso = "2026-11-30T16:00:00.000000Z"
    with store.transaction() as c:
        c.execute("UPDATE automations SET next_due_at=? WHERE id=?", (due_iso, aid))
    AU.tick(store, at=datetime(2026, 11, 30, 16, 1, tzinfo=timezone.utc), drain=True)

    sweep_runs = sql(
        api,
        "SELECT id, trigger_ref, status, saved_state FROM automation_runs WHERE automation_id=? AND trigger_ref LIKE 'sweep:%'",
        (aid,),
    )
    assert len(sweep_runs) == 1
    assert sweep_runs[0]["status"] == "ok"
    assert sweep_runs[0]["trigger_ref"] == f"sweep:{due_iso}"
    sweep_step_ids = [s["id"] for s in json.loads(sweep_runs[0]["saved_state"])["steps"]]
    assert sweep_step_ids == ["sw_find", "sw_gather", "sw_notify"]

    # 3) Overlap guard: an in-flight sweep run blocks a second sweep from queueing
    with store.transaction() as c:
        row = AU._row(c, aid)
        c.execute("UPDATE automation_runs SET status='running' WHERE id=?", (sweep_runs[0]["id"],))
        blocked = AU.queue_sweep(c, row, "2026-12-01T08:00:00.000000Z")
    assert blocked is None
