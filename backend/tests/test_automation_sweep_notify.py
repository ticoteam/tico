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
from backend.tests.helpers.api import get, headers, post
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
        api,
        "SELECT body, sender_id, kind, refs FROM messages WHERE conversation_id=? ORDER BY rowid DESC LIMIT 1",
        (res["room"],),
    )
    assert len(msgs) == 1 and msgs[0]["body"] == "Urgent from CEO"
    assert msgs[0]["sender_id"] == "bot:assistant"
    assert msgs[0]["kind"] == "say"
    refs = json.loads(msgs[0]["refs"])
    assert refs["notify_person"] is True
    assert refs["assistant"] is True

    # The message is visible to ana via GET /api/v2/conversations/{room}/messages
    api_msgs = get(api, f"conversations/{res['room']}/messages")
    visible = [m for m in api_msgs if m["body"] == "Urgent from CEO"]
    assert len(visible) == 1
    assert visible[0]["sender_id"] == "bot:assistant"
    assert visible[0]["kind"] == "say"


def test_notify_person_dedupes_by_message_or_24h_thread_window_and_enforces_daily_cap(api):
    # Per-thread 24h rolling dedupe: second message in the same thread within 24h is suppressed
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

    # Audit/dedupe event is recorded with automation:<aid> actor (not human:<pid>)
    ev = sql(api, "SELECT actor, detail FROM events WHERE action='automation.notify_person' AND target='auto_dedupe'")
    assert len(ev) == 1 and ev[0]["actor"] == "automation:auto_dedupe"
    assert json.loads(ev[0]["detail"])["message_id"] == "m1"

    # Age the first event past 24h: same message_id is STILL deduped, but a new message in the same thread notifies!
    old_ts = H.shift(H.now(), hours=-(A.NOTIFY_THREAD_DEDUPE_HOURS + 1))
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE events SET created_at=? WHERE action='automation.notify_person' AND target='auto_dedupe'",
            (old_ts,),
        )
        same_msg = A.run(c, _person_auto(aid="auto_dedupe"), "run_3", "notify_person", {"text": "Replay m1"}, msg_val)
        later_reply = A.run(
            c,
            _person_auto(aid="auto_dedupe"),
            "run_4",
            "notify_person",
            {"text": "Urgent reply"},
            {"message": {**msg_val["message"], "id": "m3"}},
        )
    assert same_msg["ok"] is True and same_msg.get("deduped") is True
    assert later_reply["ok"] is True and later_reply.get("deduped") is None

    # Daily cap: yesterday's events do not count; 10 today succeed, 11th is capped
    yesterday = H.shift(H.now(), days=-1)
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO events(actor,action,target,detail,created_at) VALUES(?,?,?,?,?)",
            (
                "automation:auto_cap",
                "automation.notify_person",
                "auto_cap",
                json.dumps({"run": "old", "day": yesterday[:10], "push": False}),
                yesterday,
            ),
        )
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
        "SELECT count(*) AS n FROM events WHERE action='automation.notify_person' AND target='auto_cap' AND created_at>=?",
        (H.now()[:10] + "T00:00:00",),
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

    # push: true -> dispatches Web Push via web_push.send with url #/assistant
    futures = []
    captured_payloads = []
    orig_send = web_push.send

    def capture_send(st, vl, actors, payload, *args, **kwargs):
        captured_payloads.append(payload)
        futs = orig_send(st, vl, actors, payload, *args, **kwargs)
        futures.extend(futs)
        return futs

    monkeypatch.setattr(web_push, "send", capture_send)
    with store.transaction() as c:
        r_yes = A.run(c, auto, "run_p1", "notify_person", {"text": "VIP urgent", "push": True}, {})
    assert r_yes["ok"] is True and r_yes["pushed"] is True
    for fut in futures:
        fut.result(timeout=5)
    assert sent == ["https://push.example.com/sub1"]
    assert captured_payloads and captured_payloads[0]["url"] == "#/assistant"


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


def test_patch_adding_sweep_resets_found_since_to_now(api):
    """Adding `sweep` to an existing message automation resets `found_since` so old history is not swept;
    changing the sweep's find query also resets it, while changing sweep times alone preserves it."""
    created = post(
        api,
        "automations",
        {
            "name": "Existing inbox",
            "owner": "person:ana",
            "trigger": {"type": "message", "inbox": "ana@acme.example"},
            "steps": [],
        },
    )
    aid = created["id"]
    old_ts = "2025-01-01T00:00:00.000000Z"
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE automations SET found_since=? WHERE id=?", (old_ts, aid))

    sweep = {
        "times": ["08:00"],
        "tz": "UTC",
        "steps": [
            {"id": "sw_find", "type": "find", "source": "mail", "query": "in:inbox", "limit": 20},
            {"id": "sw_gather", "type": "gather"},
        ],
    }

    def _patch(body):
        res = api.patch(f"/api/v2/automations/{aid}", json=body, headers=headers())
        assert res.status_code == 200, res.text
        return res.json()

    _patch({"sweep": sweep})
    after_add = sql(api, "SELECT found_since FROM automations WHERE id=?", (aid,))[0]["found_since"]
    assert after_add > old_ts

    # Changing only sweep times keeps the existing found_since
    sentinel = "2026-11-29T12:00:00.000000Z"
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE automations SET found_since=? WHERE id=?", (sentinel, aid))
    _patch({"sweep": {**sweep, "times": ["08:00", "16:00"]}})
    after_times = sql(api, "SELECT found_since FROM automations WHERE id=?", (aid,))[0]["found_since"]
    assert after_times == sentinel

    # Changing the sweep find query resets found_since again
    _patch(
        {
            "sweep": {
                **sweep,
                "steps": [
                    {"id": "sw_find", "type": "find", "source": "mail", "query": "in:inbox is:unread", "limit": 20},
                    {"id": "sw_gather", "type": "gather"},
                ],
            }
        }
    )
    after_query = sql(api, "SELECT found_since FROM automations WHERE id=?", (aid,))[0]["found_since"]
    assert after_query > sentinel


def test_sweep_run_ignores_automation_batch_and_does_not_deadlock(api, fake_gmail):
    """A message automation with both `batch` and `sweep` runs its scheduled sweep immediately without parking in
    `waiting` on the batch gate, so subsequent sweeps are not blocked by the overlap guard."""
    now_epoch = int(datetime.now(timezone.utc).timestamp())
    fake_gmail.add(
        "ana@acme.example",
        "m_batch_1",
        sender="client@external.example",
        subject="Hello",
        snippet="Checking in",
        labels=["INBOX"],
        epoch=now_epoch + 120,
    )
    created = post(
        api,
        "automations",
        {
            "name": "Batched + Swept Inbox",
            "owner": "person:ana",
            "trigger": {"type": "message", "inbox": "ana@acme.example"},
            "batch": {"times": ["17:00"], "tz": "UTC"},
            "steps": [],
            "sweep": {
                "times": ["08:00", "16:00"],
                "tz": "UTC",
                "steps": [
                    {"id": "sw_find", "type": "find", "source": "mail", "query": "in:inbox", "limit": 20},
                    {"id": "sw_gather", "type": "gather", "out": "digest"},
                    {
                        "id": "sw_notify",
                        "type": "action",
                        "do": "notify_person",
                        "args": {"text": "Found {{digest.count}}"},
                    },
                ],
            },
        },
    )
    aid = created["id"]
    store = api.app.state.store
    due1 = "2026-11-30T08:00:00.000000Z"
    with store.transaction() as c:
        c.execute("UPDATE automations SET next_due_at=? WHERE id=?", (due1, aid))
    AU.tick(store, at=datetime(2026, 11, 30, 8, 1, tzinfo=timezone.utc), drain=True)

    runs = sql(
        api,
        "SELECT id, status, trigger_ref FROM automation_runs WHERE automation_id=? AND trigger_ref LIKE 'sweep:%'",
        (aid,),
    )
    assert len(runs) == 1 and runs[0]["status"] == "ok"

    # A second sweep is NOT blocked by overlap guard because the first finished cleanly
    with store.transaction() as c:
        row = AU._row(c, aid)
        second = AU.queue_sweep(c, row, "2026-11-30T16:00:00.000000Z")
    assert second is not None


def test_receipt_routed_message_gets_tico_routed_label_and_is_skipped_by_next_sweep(api, fake_gmail):
    """A message matched by a non-archiving receipt rule (e.g. invoice -> finance) is labelled Tico/Routed on arrival
    and excluded by the next sweep's find query (`in:inbox -label:Tico/Briefed -label:Tico/Routed`), preventing
    duplicate task creation."""
    from backend import automation_templates as T
    from backend import bot_settings as BS

    store = api.app.state.store
    with store.transaction() as c:
        BS.update(c, "finance", {"template": "finance-owner"})
    with store.read() as c:
        tpl = T.fill(c, "founder", "person:ana", "ana@acme.example", store.settings)
    # Keep the sweep deterministic for this test (find -> gather -> notify_person) while preserving the template's
    # exact receipt rules and sweep_find query.
    sweep_find = tpl["sweep"]["steps"][0]
    flow = {
        **tpl,
        "enabled": True,
        "sweep": {
            **tpl["sweep"],
            "tz": "UTC",
            "steps": [
                sweep_find,
                {"id": "sweep_gather", "type": "gather", "out": "digest"},
                {
                    "id": "sweep_notify",
                    "type": "action",
                    "do": "notify_person",
                    "args": {"text": "Sweep found {{digest.count}}"},
                },
            ],
        },
    }
    created = post(api, "automations", flow)
    aid = created["id"]

    now_dt = datetime.now(timezone.utc)
    now_epoch = int(now_dt.timestamp())
    fake_gmail.add(
        "ana@acme.example",
        "m_inv_1",
        sender="billing@vendor.example",
        subject="Invoice #99 due",
        snippet="Please pay invoice #99",
        labels=["INBOX"],
        epoch=now_epoch + 60,
    )
    fake_gmail.add(
        "ana@acme.example",
        "m_open_1",
        sender="investor@fund.example",
        subject="Quick catchup",
        snippet="Are you free next week?",
        labels=["INBOX"],
        epoch=now_epoch + 65,
    )

    class _InvoiceMail:
        msg_id = "m_inv_1"
        thread_id = "t-m_inv_1"
        from_addr = "billing@vendor.example"
        from_header = "Billing <billing@vendor.example>"
        to = ["ana@acme.example"]
        cc = []
        subject = "Invoice #99 due"
        snippet = "Please pay invoice #99"
        body = "Please pay invoice #99"
        labels = ["INBOX"]
        list_id = ""
        has_unsubscribe = False
        attachments = []
        known_sender = True
        is_internal = False
        date = now_dt.isoformat()
        epoch = now_epoch + 60

    # 1) Receipt rule fires on arrival: routes to Finance (creates task) AND queues Tico/Routed label.
    with store.transaction() as c:
        rids = AU.on_mail(c, "ana@acme.example", _InvoiceMail())
    assert len(rids) == 1
    store.automations.drain()
    AU.drain_workspace_mail(store)

    box = fake_gmail.box("ana@acme.example")
    routed_lid = fake_gmail.label("ana@acme.example", "Tico/Routed")
    assert routed_lid in box["messages"]["m_inv_1"]["labelIds"]
    finance_tasks = sql(api, "SELECT id, title FROM tasks WHERE title LIKE 'Money: Invoice #99 due%'")
    assert len(finance_tasks) == 1

    # 2) Next sweep runs with template's exact sweep_find query: m_inv_1 is excluded, m_open_1 is found.
    due_iso = "2026-11-30T16:00:00.000000Z"
    with store.transaction() as c:
        c.execute("UPDATE automations SET next_due_at=? WHERE id=?", (due_iso, aid))
    AU.tick(store, at=datetime(2026, 11, 30, 16, 1, tzinfo=timezone.utc), drain=True)

    sweep_runs = sql(
        api,
        "SELECT status, saved_state FROM automation_runs WHERE automation_id=? AND trigger_ref=?",
        (aid, f"sweep:{due_iso}"),
    )
    assert len(sweep_runs) == 1 and sweep_runs[0]["status"] == "ok"
    saved = json.loads(sweep_runs[0]["saved_state"])
    find_step = next(s for s in saved["steps"] if s["id"] == "sweep_find")
    found_ids = [item["id"] for item in find_step["outputs"]["items"]]
    assert found_ids == ["m_open_1"]
    assert len(sql(api, "SELECT id FROM tasks WHERE title LIKE 'Money: Invoice #99 due%'")) == 1
