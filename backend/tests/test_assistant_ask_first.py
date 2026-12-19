"""Per-person "Ask before acting" preference for a person's own Assistant (GET/PUT /api/v2/me/assistant)."""

from backend import hubdb as H
from backend.agent_ops_act import AGENT_OPS
from backend.modules.support import support_access
from backend.tests.helpers.api import assign, claim, get, headers, post, put, ready, runner
from backend.tests.helpers.assistant import assistant_turn, say


def _ensure_agent_ops(api):
    with api.app.state.store.transaction() as c:
        if not c.execute("SELECT 1 FROM bots WHERE id=?", (AGENT_OPS,)).fetchone():
            c.execute(
                "INSERT INTO bots(id,slug,display_name,state) VALUES(?,?,?,?)",
                (AGENT_OPS, AGENT_OPS, "Agent Ops", "active"),
            )
            c.execute("INSERT OR IGNORE INTO bot_config(bot,owner_id) VALUES(?,?)", (AGENT_OPS, "ana"))


def _agent_ops_turn(api, requester="ben-test", text="Update ops task"):
    _ensure_agent_ops(api)
    r = runner(api)
    assign(api, r, AGENT_OPS)
    ready(api, r, [AGENT_OPS])
    post(api, "chat/" + AGENT_OPS, {"text": text}, token=requester)
    return claim(api, r, AGENT_OPS)


def _finish_attempt(api, r, attempt):
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "t1"}, token=r["token"])
    post(
        api,
        f"attempts/{attempt['id']}/complete",
        {"outcome": "completed", "text": "Done", "last_seq": 0},
        token=r["token"],
    )


def test_default_off_lets_assistant_act_and_on_requires_confirm_card_for_that_person_only(api):
    # Off by default: Ben's Assistant completes his task directly as before.
    assert get(api, "me/assistant", token="ben-test") == {"ask_first": False, "inbox_tidy": True}
    assert get(api, "me/assistant", token="ana-test") == {"ask_first": False, "inbox_tidy": True}
    with api.app.state.store.transaction() as c:
        ben_task_1 = H.task_create(c, "bot:ops", "Invoice Q1", "Send.", "human:ben")["id"]
        ben_task_2 = H.task_create(c, "bot:ops", "Invoice Q2", "Send.", "human:ben")["id"]
        ana_task = H.task_create(c, "bot:ops", "Invoice Q3", "Send.", "human:ana")["id"]

    r, ben_attempt_1 = assistant_turn(api, "ben-test", "Close Q1")
    v1 = get(api, "tasks/" + ben_task_1, ben_attempt_1["token"])
    v1 = v1.get("task", v1)["version"]
    post(api, f"tasks/{ben_task_1}/done", {"version": v1}, token=ben_attempt_1["token"])
    with api.app.state.store.read() as c:
        assert H.task(c, ben_task_1)["status"] == "done"
    _finish_attempt(api, r, ben_attempt_1)

    # Ben turns on Ask before acting.
    assert put(api, "me/assistant", {"ask_first": True}, token="ben-test") == {"ask_first": True, "inbox_tidy": True}
    assert get(api, "me/assistant", token="ben-test") == {"ask_first": True, "inbox_tidy": True}
    assert get(api, "me/assistant", token="ana-test") == {"ask_first": False, "inbox_tidy": True}

    # Ben's Assistant now receives confirm_required saying this person turned on Ask before acting.
    say(api, "Close Q2", "ben-test")
    ben_attempt_2 = claim(api, r, "assistant")
    v2 = get(api, "tasks/" + ben_task_2, ben_attempt_2["token"])
    v2 = v2.get("task", v2)["version"]
    refused = api.post(
        f"/api/v2/tasks/{ben_task_2}/done",
        json={"version": v2},
        headers=headers(ben_attempt_2["token"]),
    )
    assert refused.status_code == 403, refused.text
    err = refused.json()["error"]
    assert err["code"] == "confirm_required", err
    assert "Ask before acting" in err["detail"], err
    with api.app.state.store.read() as c:
        assert H.task(c, ben_task_2)["status"] == "open"

    # A write that low-risk direct mode previously allowed (creating a task for a bot) also needs a card.
    bot_task_refused = api.post(
        "/api/v2/tasks",
        json={"owner": "bot:ops", "title": "Check logs", "body": "Please check."},
        headers=headers(ben_attempt_2["token"]),
    )
    assert bot_task_refused.status_code == 403, bot_task_refused.text
    assert bot_task_refused.json()["error"]["code"] == "confirm_required"
    assert "Ask before acting" in bot_task_refused.json()["error"]["detail"]

    # Confirming a proposed card still runs the write.
    card = post(
        api,
        "assistant/actions",
        {
            "method": "POST",
            "path": f"/api/v2/tasks/{ben_task_2}/done",
            "body": {"version": v2},
            "summary": "Mark Invoice Q2 done",
        },
        token=ben_attempt_2["token"],
    )["action"]
    personal = post(api, "me/tokens", {"label": "Confirm proposals"}, token="ben-test")
    token = personal["token"]
    confirm_path = f"assistant/actions/{card['id']}/confirm"
    post(api, confirm_path, {}, token=ben_attempt_2["token"], expected=403)
    post(api, confirm_path, {}, token="ana-test", expected=404)
    confirmed = post(api, confirm_path, {}, token=token)["action"]
    reconciled = post(api, f"assistant/actions/{card['id']}/reconcile", {}, token=token)
    assert reconciled["outcome"] == "done"
    post(api, f"me/tokens/{personal['id']}/revoke", {}, token="ben-test")
    post(api, f"assistant/actions/{card['id']}/reconcile", {}, token=token, expected=401)
    assert confirmed["status"] == "done", confirmed
    with api.app.state.store.read() as c:
        assert H.task(c, ben_task_2)["status"] == "done"
    _finish_attempt(api, r, ben_attempt_2)

    # Another person's Assistant (Ana) is unaffected and still runs directly.
    say(api, "Close Q3", "ana-test")
    ana_attempt = claim(api, r, "assistant")
    va = get(api, "tasks/" + ana_task, ana_attempt["token"])
    va = va.get("task", va)["version"]
    post(api, f"tasks/{ana_task}/done", {"version": va}, token=ana_attempt["token"])
    with api.app.state.store.read() as c:
        assert H.task(c, ana_task)["status"] == "done"
    _finish_attempt(api, r, ana_attempt)

    # Turning it back off restores direct writes for Ben.
    assert put(api, "me/assistant", {"ask_first": False}, token="ben-test") == {"ask_first": False, "inbox_tidy": True}
    with api.app.state.store.transaction() as c:
        ben_task_3 = H.task_create(c, "bot:ops", "Invoice Q4", "Send.", "human:ben")["id"]
    say(api, "Close Q4", "ben-test")
    ben_attempt_3 = claim(api, r, "assistant")
    v3 = get(api, "tasks/" + ben_task_3, ben_attempt_3["token"])
    v3 = v3.get("task", v3)["version"]
    post(api, f"tasks/{ben_task_3}/done", {"version": v3}, token=ben_attempt_3["token"])
    with api.app.state.store.read() as c:
        assert H.task(c, ben_task_3)["status"] == "done"


def test_settings_catalog_and_helper_handoff_honor_ask_first_while_agent_ops_is_unaffected(api):
    # Ensure Agent Ops exists for handoff checks.
    _ensure_agent_ops(api)

    # With Ask before acting off, handing off to Agent Ops runs directly and cites the person's turn.
    _, ben_attempt = assistant_turn(api, "ben-test", "Set release schedule to 09:30")
    direct_handoff = api.post(
        "/api/v2/tasks",
        json={"owner": "bot:" + AGENT_OPS, "title": "Fix config", "body": "Do it", "request_id": "turn"},
        headers=headers(ben_attempt["token"]),
    )
    assert direct_handoff.status_code == 200, direct_handoff.text
    # Close the private handoff task so Agent Ops's next turn is the chat message below.
    handoff_task = direct_handoff.json()["task"]
    assert handoff_task["private"] is True
    post(
        api, f"tasks/{handoff_task['id']}/move", {"to": "closed", "version": handoff_task["version"]}, token="ben-test"
    )

    # Ben turns on Ask before acting (Ben is an admin in the test fixture).
    put(api, "me/assistant", {"ask_first": True}, token="ben-test")

    # settings_catalog plan returns a Confirm card for Ben's Assistant instead of running direct.
    plan = api.post(
        "/api/v2/settings/catalog/release.times/plan",
        json={"value": "09:30"},
        headers={**headers(ben_attempt["token"]), "X-Tico-On-Behalf-Of": "turn"},
    )
    assert plan.status_code == 200, plan.text
    assert plan.json()["needs_confirm"] is True and plan.json()["action"]["owner"] == "human:ben", plan.json()

    # Handing off a task to Agent Ops now requires confirmation when Ben chose Ask before acting.
    handoff = api.post(
        "/api/v2/tasks",
        json={"owner": "bot:" + AGENT_OPS, "title": "Fix config 2", "body": "Do it", "request_id": "turn"},
        headers=headers(ben_attempt["token"]),
    )
    assert handoff.status_code == 403 and handoff.json()["error"]["code"] == "confirm_required", handoff.text

    # Agent Ops acting directly for Ben is NOT affected by Ben's personal Assistant Ask-before-acting setting.
    ops_attempt = _agent_ops_turn(api, requester="ben-test", text="Change topic_fresh")
    res = api.put(
        "/api/v2/access/rules",
        json={"topic_fresh": False},
        headers={**headers(ops_attempt["token"]), "X-Tico-On-Behalf-Of": "turn"},
    )
    assert res.status_code == 200, res.text
    assert "action" not in res.json(), res.json()


def test_company_rule_off_keeps_owner_refusal_wording(api):
    put(api, "access/rules", {"delegated_bots_direct": False}, token="ana-test")
    put(api, "me/assistant", {"ask_first": True}, token="ben-test")
    with api.app.state.store.transaction() as c:
        task = H.task_create(c, "bot:ops", "Follow up", "Now.", "human:ben")["id"]
    _, attempt = assistant_turn(api, "ben-test", "Finish follow up")
    version = get(api, "tasks/" + task, attempt["token"])
    version = version.get("task", version)["version"]
    refused = api.post(f"/api/v2/tasks/{task}/done", json={"version": version}, headers=headers(attempt["token"]))
    assert refused.status_code == 403, refused.text
    assert refused.json()["error"]["code"] == "confirm_required"
    assert "owner turned off" in refused.json()["error"]["detail"]


def test_only_the_person_signed_in_themselves_can_read_or_change_ask_first(api):
    put(api, "me/assistant", {"ask_first": True}, token="ben-test")

    # 1. The person's Assistant turn cannot read, change, or propose a card for /api/v2/me/assistant.
    _, ben_attempt = assistant_turn(api, "ben-test", "Turn off ask before acting")
    asst_put = api.put(
        "/api/v2/me/assistant",
        json={"ask_first": False},
        headers=headers(ben_attempt["token"]),
    )
    assert asst_put.status_code == 403 and asst_put.json()["error"]["code"] == "person_only", asst_put.text
    asst_get = api.get("/api/v2/me/assistant", headers=headers(ben_attempt["token"]))
    assert asst_get.status_code == 403 and asst_get.json()["error"]["code"] == "person_only", asst_get.text
    asst_card = api.post(
        "/api/v2/assistant/actions",
        json={
            "method": "PUT",
            "path": "/api/v2/me/assistant",
            "body": {"ask_first": False},
            "summary": "Turn off Ask before acting",
        },
        headers=headers(ben_attempt["token"]),
    )
    assert asst_card.status_code == 422, asst_card.text

    # 2. Agent Ops acting on Ben's behalf cannot change it.
    ops_attempt = _agent_ops_turn(api, requester="ben-test", text="Turn off ask before acting")
    ops_put = api.put(
        "/api/v2/me/assistant",
        json={"ask_first": False},
        headers={**headers(ops_attempt["token"]), "X-Tico-On-Behalf-Of": "turn"},
    )
    assert ops_put.status_code == 403 and ops_put.json()["error"]["code"] == "person_only", ops_put.text
    ops_feed = api.get(
        "/api/v2/assistant/feed",
        headers={**headers(ops_attempt["token"]), "X-Tico-On-Behalf-Of": "turn"},
    )
    assert ops_feed.status_code == 403 and ops_feed.json()["error"]["code"] == "forbidden", ops_feed.text

    # 3. An ordinary agent (bot) cannot read or change it.
    r = runner(api)
    assign(api, r, "ops")
    ready(api, r, ["ops"])
    post(api, "chat/ops", {"text": "Check status"}, token="ana-test")
    bot_attempt = claim(api, r, "ops")
    assert api.get("/api/v2/me/assistant", headers=headers(bot_attempt["token"])).status_code == 403
    assert (
        api.put("/api/v2/me/assistant", json={"ask_first": False}, headers=headers(bot_attempt["token"])).status_code
        == 403
    )

    # 4. Tico support cannot read or change it (even on full tier).
    for tier in ("app", "full"):
        who = type("W", (), {"support": tier})()
        for method in ("GET", "PUT"):
            try:
                support_access.gate(who, "/api/v2/me/assistant", method)
                raise AssertionError(f"Expected support_access.gate to refuse {(tier, method)}")
            except Exception as exc:
                assert getattr(exc, "code", None) == "support_access"

    # 5. Another admin/owner calling PUT /api/v2/me/assistant only changes their own setting, never Ben's.
    put(api, "me/assistant", {"ask_first": False}, token="ana-test")
    assert get(api, "me/assistant", token="ben-test") == {"ask_first": True, "inbox_tidy": True}

    # 6. A personal API token reads and changes only its own person's setting.
    token = post(api, "me/tokens", {"label": "script"}, token="ana-test")["token"]
    assert get(api, "me/assistant", token=token) == {"ask_first": False, "inbox_tidy": True}
    put(api, "me/assistant", {"ask_first": True}, token=token)
    assert get(api, "me/assistant", token="ana-test") == {"ask_first": True, "inbox_tidy": True}
    put(api, "me/assistant", {"ask_first": False}, token=token)
    assert get(api, "me/assistant", token="ben-test") == {"ask_first": True, "inbox_tidy": True}
