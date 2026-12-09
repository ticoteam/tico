"""Wave 3b Permissions Simplification tests:
- 5 real company rules (`delegated_bots_direct`, `agent_ops_manages_bots`, `managers_manage_reports`,
  `members_add_bots_and_keys`, `support_access`) + strictest AND migration + `retired_overrides` enforcement & clearing
- Confirm-Card CAS (no double execution), atomic live authority & target revision invalidation, and `outcome_unknown`
  recovery via idempotency receipts & explicit reconcile
- Stamped `delegation_origin` (provenance only, always live-rechecked)
"""

from concurrent.futures import ThreadPoolExecutor
import importlib
import json
import httpx

from backend import assistant, team_rules
from backend.store import H
from backend.tests.helpers.api import get, headers, post, put
from backend.tests.helpers.member_bots import agent_ops, call, finish, register, turn  # noqa: F401
from backend.tests.helpers.retired_rules import store_retired


# ---------------------------------------------------------------------------
# 1. Company permission rules + strictest AND migration + retired_overrides
# ---------------------------------------------------------------------------
def test_company_rules_and_strictest_and_migration(api):
    assert tuple(team_rules.PERMISSION_RULES) == (
        "delegated_bots_direct",
        "agent_ops_manages_bots",
        "managers_manage_reports",
        "members_add_bots_and_keys",
        "support_access",
        "personal_token_approvals",
    )
    mig = importlib.import_module("backend.migrations.20261204235000_permissions_w3b_rules_and_delegation_origin")

    # Strictest AND of legacy direct-delegation keys + preserving retired False & operational numbers.
    legacy_payload = {
        "assistant_direct": True,
        "assistant_approvals": True,
        "agent_ops_direct": False,
        "members_store_credentials": False,
        "admin_sql": False,
        "member_tokens": True,  # redundant True is dropped
        "report_creates_per_week": 7,
        "task_stale_hours": 12,
        "topic_fresh": True,
    }
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO registry_metadata VALUES('rules',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (json.dumps(legacy_payload),),
        )
        mig.up(c)
        # Running migration twice is idempotent.
        mig.up(c)
        loaded = team_rules.load(c)
        overrides = team_rules.retired_overrides(c)

    assert loaded["delegated_bots_direct"] is False
    assert loaded["assistant_direct"] is False
    assert loaded["agent_ops_direct"] is False
    assert loaded["members_add_bots_and_keys"] is False
    assert loaded["members_store_credentials"] is False
    assert loaded["admin_sql"] is False
    assert loaded["member_tokens"] is True
    assert loaded["report_creates_per_week"] == 7
    assert loaded["task_stale_hours"] == 12
    assert loaded["topic_fresh"] is True
    assert [o["key"] for o in overrides] == ["admin_sql"]
    assert overrides[0]["removable"] is True and overrides[0]["value"] is False


def test_retired_overrides_enforced_surfaced_and_explicitly_cleared(api):
    # Overrides stored before the keys retired -> enforced + surfaced as visible removable rows.
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO registry_metadata VALUES('rules',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (json.dumps({"admin_sql": False, "member_tokens": False}),),
        )
    # A write never adds one, but may name one already stored as False (kept as it is).
    refused = api.put("/api/v2/access/rules", json={"admin_credentials": False}, headers=headers("ana-test"))
    assert refused.status_code == 422 and "admin_credentials" in refused.json()["error"]["detail"], refused.text
    saved = put(api, "access/rules", {"admin_sql": False, "member_tokens": False}, "ana-test")
    assert saved["admin_sql"] is False and saved["member_tokens"] is False and saved["admin_credentials"] is True
    assert {o["key"] for o in saved["retired_overrides"]} == {"admin_sql", "member_tokens"}

    # Saving an unrelated operational rule never silently widens stored False overrides.
    after_other = put(api, "access/rules", {"topic_fresh": True}, "ben-test")
    assert after_other["admin_sql"] is False and after_other["member_tokens"] is False
    assert {o["key"] for o in after_other["retired_overrides"]} == {"admin_sql", "member_tokens"}

    # Surfaced in GET /api/v2/access and actively enforced on live endpoints.
    view = get(api, "access", "ana-test")
    assert set(view["company_rules"]) == set(team_rules.PERMISSION_RULES)
    assert {o["key"] for o in view["retired_overrides"]} == {"admin_sql", "member_tokens"}
    assert api.get("/api/me", headers=headers("ben-test")).json()["can_see_sql"] is False
    assert call(api, "post", "me/tokens", "cara-test", {"label": "blocked"}).status_code == 403

    # Admin cannot clear a retired override; unknown key is 404.
    assert api.delete("/api/v2/access/rules/retired/admin_sql", headers=headers("ben-test")).status_code == 403
    assert api.delete("/api/v2/access/rules/retired/nonexistent", headers=headers("ana-test")).status_code == 404

    # Owner explicitly clears `admin_sql` via DELETE route -> gone from retired_overrides, admin sees SQL again.
    cleared = api.delete("/api/v2/access/rules/retired/admin_sql", headers=headers("ana-test"))
    assert cleared.status_code == 200, cleared.text
    assert [o["key"] for o in cleared.json()["retired_overrides"]] == ["member_tokens"]
    assert api.get("/api/me", headers=headers("ben-test")).json()["can_see_sql"] is True

    # Owner clears `member_tokens` via clear_retired on PUT /api/v2/access/rules.
    done = put(api, "access/rules", {"clear_retired": ["member_tokens"]}, "ana-test")
    assert done["retired_overrides"] == []
    assert done["member_tokens"] is True


def test_members_add_bots_and_keys_blocks_member_bot_creation(api, agent_ops):
    assert api.get("/api/me", headers=headers("cara-test")).json()["can_create_bots"] is True
    put(api, "access/rules", {"members_add_bots_and_keys": False}, "ana-test")
    assert api.get("/api/me", headers=headers("cara-test")).json()["can_create_bots"] is False
    # Owner and admin are unaffected.
    assert api.get("/api/me", headers=headers("ana-test")).json()["can_create_bots"] is True
    assert api.get("/api/me", headers=headers("ben-test")).json()["can_create_bots"] is True

    cara = turn(api, agent_ops, person="cara-test", text="Make me a bot")
    refused = register(api, cara, "blocked-member-bot")
    assert refused.status_code == 403, refused.text
    finish(api, agent_ops, cara)


# ---------------------------------------------------------------------------
# 2. Confirm-Card CAS, Atomic Authority/Revision Check & outcome_unknown Recovery
# ---------------------------------------------------------------------------
def test_confirm_card_cas_double_tap_executes_once(api):
    with api.app.state.store.transaction() as c:
        task = H.task_create(c, "human:ana", "Double tap target", "Details.", "bot:ops")
    card = post(
        api,
        "assistant/actions",
        {
            "summary": "Comment once",
            "path": f"/api/v2/tasks/{task['id']}/comments",
            "body": {"text": "Confirmed once"},
        },
        "ana-test",
    )["action"]
    assert card.get("delegation_origin") is not None
    assert card["delegation_origin"]["principal"] == "human:ana"

    def tap():
        return api.post(f"/api/v2/assistant/actions/{card['id']}/confirm", json={}, headers=headers("ana-test"))

    with ThreadPoolExecutor(max_workers=2) as pool:
        r1, r2 = [f.result() for f in (pool.submit(tap), pool.submit(tap))]
    codes = sorted([r1.status_code, r2.status_code])
    assert codes == [200, 409], (r1.status_code, r1.text, r2.status_code, r2.text)

    with api.app.state.store.read() as c:
        comments = c.execute(
            "SELECT count(*) FROM messages WHERE body='Confirmed once' AND sender_id='human:ana'"
        ).fetchone()[0]
    assert comments == 1


def test_confirm_card_invalidates_on_live_authority_loss_before_execution(api):
    # Ben (admin) gets a Confirm card for an admin-only action (`PUT /api/v2/access/limits`).
    with api.app.state.store.transaction() as c:
        room = assistant.chat_room(
            c, api.app.state.store.settings, api.app.state.auth.identity_for_actor(c, "human:ben")
        )
        card = assistant.create_proposal(
            c,
            api.app.state.store.settings,
            api.app.state.auth.identity_for_actor(c, "human:ben"),
            room,
            "botops",
            "Raise member bot limit",
            "PUT",
            "/api/v2/access/limits",
            {"member_bot_limit": 40},
            routes=api.app.routes,
        )["action"]

    # Before Ben taps Confirm, Ana demotes Ben from admin to member!
    post(api, "access/humans/ben", {"role": "member"}, "ana-test")
    resp = api.post(f"/api/v2/assistant/actions/{card['id']}/confirm", json={}, headers=headers("ben-test"))
    assert resp.status_code == 403, resp.text
    assert resp.json()["error"]["code"] == "invalidated"

    # Card is atomically recorded as `invalidated` and member_bot_limit never changed.
    shown = get(api, f"assistant/actions/{card['id']}", "ben-test")["action"]
    assert shown["status"] == "invalidated"
    assert get(api, "access", "ana-test")["member_bot_limit"] != 40


def test_confirm_card_invalidates_on_stale_target_revision(api):
    with api.app.state.store.transaction() as c:
        task = H.task_create(c, "human:ana", "Original title", "Body.", "bot:ops")
    card = post(
        api,
        "assistant/actions",
        {
            "summary": "Rename task",
            "path": f"/api/v2/tasks/{task['id']}",
            "body": {"title": "Stale rename", "version": task["version"]},
        },
        "ana-test",
    )["action"]
    # Target task changes before Confirm tap.
    post(api, f"tasks/{task['id']}", {"title": "Newer title", "version": task["version"]}, "ana-test")

    resp = api.post(f"/api/v2/assistant/actions/{card['id']}/confirm", json={}, headers=headers("ana-test"))
    assert resp.status_code == 409, resp.text
    assert resp.json()["error"]["code"] == "version_conflict"
    shown = get(api, f"assistant/actions/{card['id']}", "ana-test")["action"]
    assert shown["status"] == "invalidated"
    with api.app.state.store.read() as c:
        assert H.task(c, task["id"])["title"] == "Newer title"


def test_confirm_card_outcome_unknown_recovery_without_and_with_receipt(api, monkeypatch):
    with api.app.state.store.transaction() as c:
        task = H.task_create(c, "human:ana", "Recovery test", "Body.", "bot:ops")

    # Case A: Interrupted during dispatch (httpx.HTTPError) with NO idempotency receipt -> `outcome_unknown` (never `failed`).
    card_a = post(
        api,
        "assistant/actions",
        {
            "summary": "Interrupted comment",
            "path": f"/api/v2/tasks/{task['id']}/comments",
            "body": {"text": "Should not guess failed"},
        },
        "ana-test",
    )["action"]

    async def drop_connection(self, method, path, body=None, params=None, key=None):
        raise httpx.ReadTimeout("simulated interruption after dispatch")

    monkeypatch.setattr(assistant.Internal, "call", drop_connection)
    interrupted = post(api, f"assistant/actions/{card_a['id']}/confirm", {}, "ana-test")["action"]
    assert interrupted["status"] == "outcome_unknown"
    assert interrupted["result"]["outcome_unknown"] is True

    # Re-confirming an `outcome_unknown` card is refused (never double-executes!).
    retry = api.post(f"/api/v2/assistant/actions/{card_a['id']}/confirm", json={}, headers=headers("ana-test"))
    assert retry.status_code == 409 and retry.json()["error"]["code"] == "outcome_unknown"

    # Reconcile with `check` never guesses rollback -> stays `outcome_unknown`.
    checked = post(api, f"assistant/actions/{card_a['id']}/reconcile", {"resolution": "check"}, "ana-test")
    assert checked["outcome"] == "outcome_unknown" and checked["recovered"] is False

    # Owner explicitly acknowledges after verifying -> transitions to `failed`.
    acked = post(api, f"assistant/actions/{card_a['id']}/reconcile", {"resolution": "acknowledge_failed"}, "ana-test")
    assert acked["outcome"] == "failed" and acked["action"]["status"] == "failed"

    # Case B: Stale running card WITH a committed idempotency receipt -> recovers cleanly to `done`.
    card_b = post(
        api,
        "assistant/actions",
        {
            "summary": "Committed before crash",
            "path": f"/api/v2/tasks/{task['id']}/comments",
            "body": {"text": "Already committed"},
        },
        "ana-test",
    )["action"]
    old_ts = H.shift(H.now(), seconds=-(assistant.RUNNING_TTL_S + 30))
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE assistant_actions SET status='running', running_since=? WHERE id=?",
            (old_ts, card_b["id"]),
        )
        c.execute(
            "INSERT INTO idempotency(actor,operation,key,request_hash,response,created_at) VALUES(?,?,?,?,?,?)",
            ("human:ana", card_b["path"], "assistant-" + card_b["id"], "h", "{}", H.now()),
        )
    rec = post(api, f"assistant/actions/{card_b['id']}/reconcile", {"resolution": "check"}, "ana-test")
    assert (
        rec["outcome"] == "done" and rec["action"]["status"] == "done" and rec["action"]["result"]["recovered"] is True
    )


# ---------------------------------------------------------------------------
# 3. Stamped `delegation_origin` (Provenance Only, Live-Rechecked)
# ---------------------------------------------------------------------------
def test_delegation_origin_stamped_on_events_and_tasks_and_live_rechecked(api, agent_ops):
    from backend.tests.helpers.agent_ops_parity import act

    ben = turn(api, agent_ops, person="ben-test", text="Create a task for ops")
    created = act(api, ben, "POST", "tasks", {"title": "Origin stamped task", "body": "Body.", "owner": "bot:ops"})
    assert created.status_code == 200, created.text
    tid = created.json()["task"]["id"]

    with api.app.state.store.read() as c:
        task_row = c.execute("SELECT delegation_origin FROM tasks WHERE id=?", (tid,)).fetchone()
        origin = json.loads(task_row["delegation_origin"])
        assert origin["principal"] == "human:ben"
        assert origin["delegate"] == "bot:botops"
        assert origin["via"] == "botops"
        assert origin["confirmed"] is False

        ev_row = c.execute(
            "SELECT detail FROM events WHERE action='task.create' AND target=? ORDER BY created_at LIMIT 1", (tid,)
        ).fetchone()
        ev_detail = json.loads(ev_row["detail"])
        assert ev_detail["delegation_origin"]["principal"] == "human:ben"
        assert ev_detail["delegation_origin"]["via"] == "botops"

    # Disable Ben's sign-in: even with a valid turn & stamped origin, live recheck MUST refuse!
    post(api, "access/humans/ben", {"sign_in": False}, "ana-test")
    refused = act(api, ben, "POST", "tasks", {"title": "After disable", "body": "Body.", "owner": "bot:ops"})
    assert refused.status_code == 403, refused.text
    finish(api, agent_ops, ben)


def test_confirm_card_batch_receipt_recovery_and_target_revision_guards(api, monkeypatch):
    with api.app.state.store.transaction() as c:
        t1 = H.task_create(c, "human:ana", "Batch 1", "Body.", "bot:ops")
        t2 = H.task_create(c, "human:ana", "Batch 2", "Body.", "bot:ops")
        # Target revision checks across owner, allow, gateway, providers, and bot config.
        settings = api.app.state.store.settings
        assert assistant._check_target_revision(c, settings, "POST", "/api/v2/access/owner", {"expected_revision": 999})
        assert assistant._check_target_revision(c, settings, "PUT", "/api/v2/access/allow", {"expected_revision": 999})
        assert assistant._check_target_revision(
            c, settings, "PUT", "/api/v2/providers/gateway", {"expected_revision": 999}
        )
        assert assistant._check_target_revision(c, settings, "PUT", "/api/v2/providers", {"expected_revision": 999})
        assert assistant._check_target_revision(
            c, settings, "POST", "/api/v2/bots/ops/definition", {"expected_revision": 999}
        )
        assert (
            assistant._check_target_revision(c, settings, "POST", "/api/v2/providers", {"expected_revision": "bad"})
            is None
        )

        # Batch receipt recovery: empty/malformed, partial, and complete.
        assert (
            assistant._receipt_outcome(
                c, {"id": "b0", "owner": "human:ana", "path": assistant.BATCH_PATH, "body": "not-json"}
            )[0]
            == "outcome_unknown"
        )
        steps = [
            {"method": "POST", "path": f"/api/v2/tasks/{t1['id']}/comments", "body": {"text": "one"}},
            {"method": "POST", "path": f"/api/v2/tasks/{t2['id']}/comments", "body": {"text": "two"}},
        ]
        batch_row = {
            "id": "b1",
            "owner": "human:ana",
            "path": assistant.BATCH_PATH,
            "body": json.dumps({"actions": steps}),
        }
        c.execute(
            "INSERT INTO idempotency(actor,operation,key,request_hash,response,created_at) VALUES(?,?,?,?,?,?)",
            ("human:ana", steps[0]["path"], "assistant-b1-0", "h", "{}", H.now()),
        )
        st_partial, res_partial = assistant._receipt_outcome(c, batch_row)
        assert (
            st_partial == "outcome_unknown"
            and res_partial["completed_steps"] == [0]
            and res_partial["unknown_steps"] == [1]
        )
        c.execute(
            "INSERT INTO idempotency(actor,operation,key,request_hash,response,created_at) VALUES(?,?,?,?,?,?)",
            ("human:ana", steps[1]["path"], "assistant-b1-1", "h", "{}", H.now()),
        )
        st_done, res_done = assistant._receipt_outcome(c, batch_row)
        assert st_done == "done" and res_done["recovered"] is True

    # Cancel and withdraw CAS + reconcile on an already-settled card.
    c1 = post(
        api,
        "assistant/actions",
        {"summary": "Cancel me", "path": f"/api/v2/tasks/{t1['id']}/comments", "body": {"text": "c"}},
        "ana-test",
    )["action"]
    assert post(api, f"assistant/actions/{c1['id']}/cancel", {}, "ana-test")["action"]["status"] == "canceled"
    assert (
        post(api, f"assistant/actions/{c1['id']}/reconcile", {"resolution": "check"}, "ana-test")["outcome"]
        == "canceled"
    )

    c2 = post(
        api,
        "assistant/actions",
        {"summary": "Withdraw me", "path": f"/api/v2/tasks/{t2['id']}/comments", "body": {"text": "w"}},
        "ana-test",
    )["action"]
    assert (
        post(api, f"assistant/actions/{c2['id']}/withdraw", {"reason": "no longer needed"}, "ben-test")["action"][
            "status"
        ]
        == "withdrawn"
    )

    # Interrupted batch confirm settles to `outcome_unknown`.
    batch_card = post(
        api,
        "assistant/actions",
        {
            "summary": "Batch drop",
            "path": assistant.BATCH_PATH,
            "body": {
                "actions": [{"method": "POST", "path": f"/api/v2/tasks/{t1['id']}/comments", "body": {"text": "x"}}]
            },
        },
        "ana-test",
    )["action"]

    async def fail_batch(self, method, path, body=None, params=None, key=None, step=None):
        raise httpx.ReadTimeout("batch interrupted")

    monkeypatch.setattr(assistant.Internal, "call", fail_batch)
    res = post(api, f"assistant/actions/{batch_card['id']}/confirm", {}, "ana-test")["action"]
    assert res["status"] == "outcome_unknown" and res["result"]["outcome_unknown"] is True


def test_route_policy_helper_edge_cases():
    from backend import route_policy

    assert route_policy.matching_policies("POST", "/api/v2/../bad") == []
    assert route_policy.matching_policies("POST", "/api/v2/bots/ops/archive")
    assert route_policy.agent_ops_classify("GET", "/api/v2/me/tokens") is None
    assert route_policy.agent_ops_classify("GET", "/api/v2/bots") == "do"
    assert route_policy.agent_ops_person_only("POST", "/api/v2/credentials/c1/reveal")
    assert route_policy.agent_ops_person_only("POST", "/api/v2/../bad") == ""
    assert route_policy.agent_ops_owner_only("POST", "/api/v2/../bad") is False
    assert route_policy.agent_ops_card_for_person("GET", "/api/v2/bots") is False
    assert route_policy.agent_ops_card_for_person("POST", "/api/v2/bots", force_confirm=True) is True
    assert route_policy.agent_ops_threads("POST", "/api/v2/threads") is True
    assert route_policy.agent_ops_carried("POST", "/api/v2/tasks") is True
    assert route_policy.agent_ops_lifecycle("POST", "/api/v2/bots/ops/archive") is True
    assert route_policy.assistant_verdict("POST", "/api/v2/tasks", b"not-json") == "run"
    assert route_policy.assistant_verdict("GET", "/api/v2/tasks") == "person"
    assert route_policy.support_allowed("full", "GET", "/api/v2/%2e%2e/bad")[0] is False


# ---------------------------------------------------------------------------
# 4. Sol Round 1 Regression Tests (Blockers 1-7 & Should-fix 1-8)
# ---------------------------------------------------------------------------
def test_blocker1_delegated_and_token_callers_cannot_clear_retired_overrides(api, agent_ops):
    from backend.tests.helpers.agent_ops_parity import act
    from backend.tests.helpers.assistant import assistant_turn

    # A retired restriction the owner set before the keys retired.
    store_retired(api, "admin_sql", "member_tokens")

    # 1. Owner personal API token is refused on both PUT clear and DELETE retired/{key}.
    tok = post(api, "me/tokens", {"label": "owner-script"}, "ana-test")["token"]
    assert api.delete("/api/v2/access/rules/retired/admin_sql", headers=headers(tok)).status_code == 403
    assert (
        api.put("/api/v2/access/rules", json={"clear_retired": ["admin_sql"]}, headers=headers(tok)).status_code == 403
    )
    assert api.put("/api/v2/access/rules", json={"admin_sql": True}, headers=headers(tok)).status_code == 403

    # 2. Assistant turn cannot clear retired overrides directly OR propose a card for it.
    _, attempt = assistant_turn(api, "ana-test", "Let admins see SQL again")
    at = attempt["token"]
    assert (
        api.put(
            "/api/v2/access/rules",
            json={"admin_sql": True},
            headers={**headers(at), "X-Tico-On-Behalf-Of": "turn"},
        ).status_code
        == 403
    )
    assert (
        api.put(
            "/api/v2/access/rules",
            json={"clear_retired": ["admin_sql"]},
            headers={**headers(at), "X-Tico-On-Behalf-Of": "turn"},
        ).status_code
        == 403
    )
    assert (
        api.post(
            "/api/v2/assistant/actions",
            json={
                "summary": "Clear admin_sql",
                "method": "PUT",
                "path": "/api/v2/access/rules",
                "body": {"admin_sql": True},
            },
            headers=headers(at),
        ).status_code
        == 422
    )
    assert (
        api.delete(
            "/api/v2/access/rules/retired/admin_sql",
            headers={**headers(at), "X-Tico-On-Behalf-Of": "turn"},
        ).status_code
        == 403
    )

    # 3. Agent Ops acting for Ana is refused on both PUT clear and DELETE retired/{key}.
    ana = turn(api, agent_ops, person="ana-test", text="Clear admin_sql override")
    assert act(api, ana, "PUT", "access/rules", {"admin_sql": True}).status_code == 403
    assert act(api, ana, "PUT", "access/rules", {"clear_retired": ["admin_sql"]}).status_code == 403
    assert act(api, ana, "DELETE", "access/rules/retired/admin_sql").status_code == 403
    finish(api, agent_ops, ana)

    # Restrictions are still intact!
    assert {o["key"] for o in get(api, "access", "ana-test")["retired_overrides"]} == {"admin_sql", "member_tokens"}


def test_blocker2_legacy_and_own_power_rule_names_cannot_bypass_assistant_gate(api):
    from backend.tests.helpers.assistant import assistant_turn

    # Every own-power rule & legacy spelling maps to "person" on Assistant turns.
    for key in (
        "delegated_bots_direct",
        "assistant_direct",
        "assistant_approvals",
        "agent_ops_direct",
        "agent_ops_manages_bots",
        "managers_manage_reports",
        "support_access",
        "personal_token_approvals",
    ):
        assert assistant.allowed("PUT", "/api/v2/access/rules", {key: False}) == "person", key

    # Live cited Assistant turn is refused 403 person_only for legacy & current own-power rule keys.
    _, attempt = assistant_turn(api, "ana-test", "Change team rules")
    at = attempt["token"]
    for key in (
        "agent_ops_direct",
        "agent_ops_manages_bots",
        "managers_manage_reports",
        "delegated_bots_direct",
        "support_access",
        "personal_token_approvals",
    ):
        resp = api.put(
            "/api/v2/access/rules",
            json={key: False},
            headers={**headers(at), "X-Tico-On-Behalf-Of": "turn"},
        )
        assert resp.status_code == 403 and resp.json()["error"]["code"] == "person_only", (
            key,
            resp.status_code,
            resp.text,
        )


def test_blocker3_delegated_bots_direct_off_gates_ordinary_agent_ops_and_tools_owner(api, agent_ops):
    from backend import agent_ops_act, route_policy

    off = {"delegated_bots_direct": False}
    # Ordinary Agent Ops writes become confirm/cards when delegated_bots_direct is off.
    assert agent_ops_act.classify("POST", "bots/ops/model", {"model": "m"}, off) == "confirm"
    assert agent_ops_act.card_for_person("POST", "bots/ops/model", {"model": "m"}, off) is True
    assert agent_ops_act.classify("POST", "threads", {"subject": "s"}, off) == "confirm"
    assert agent_ops_act.card_for_person("POST", "threads", {"subject": "s"}, off) is True
    # Tools Owner mutating writes also require confirmation when delegated_bots_direct is off.
    assert route_policy.agent_ops_card_for_person("POST", "api-tools", {"name": "Stripe"}, off) is True
    assert route_policy.agent_ops_card_for_person("POST", "bots/ops/tools", {"tool": "t1"}, off) is True

    # Live test: turn delegated_bots_direct off, verify Agent Ops acting for Ana cards a bot model change instead of running directly.
    put(api, "access/rules", {"delegated_bots_direct": False}, "ana-test")
    from backend.tests.helpers.agent_ops_parity import act

    bot_rev = get(api, "bots/ops", "ana-test")["revision"]
    ana = turn(api, agent_ops, person="ana-test", text="Change ops model")
    res = act(api, ana, "POST", "bots/ops/model", {"model": "gpt-4o-mini", "expected_revision": bot_rev})
    assert res.status_code == 200 and res.json().get("needs_confirm") is True, res.text
    finish(api, agent_ops, ana)


def test_blocker4_former_owner_cannot_commit_confirmed_provider_write(api):
    from backend import auth as auth_mod

    # Ana creates a pending Confirm card for PUT /api/v2/providers, then transfers ownership to Ben.
    with api.app.state.store.transaction() as c:
        ana_id = api.app.state.auth.identity_for_actor(c, "human:ana")
        room = assistant.chat_room(c, api.app.state.store.settings, ana_id)
        card = assistant.create_proposal(
            c,
            api.app.state.store.settings,
            ana_id,
            room,
            "botops",
            "Update providers",
            "PUT",
            "/api/v2/providers",
            {"enabled": []},
            routes=api.app.routes,
        )["action"]

    rev = get(api, "access", "ana-test")["owner"]["revision"]
    post(
        api,
        "access/owner",
        {"person": "ben", "previous_owner_bot_admin": True, "expected_revision": rev, "confirm": True},
        "ana-test",
    )

    # 1. Confirm claim invalidates immediately because Ana is no longer the live owner.
    resp = api.post(f"/api/v2/assistant/actions/{card['id']}/confirm", json={}, headers=headers("ana-test"))
    assert resp.status_code == 403 and resp.json()["error"]["code"] == "invalidated", resp.text

    # 2. Even if an in-flight confirmed Identity already held role='owner', validate_identity fences it inside the write lock!
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE assistant_actions SET status='running', running_since=?, confirm_hash='h1' WHERE id=?",
            (H.now(), card["id"]),
        )
        stale_owner = auth_mod.Identity(
            "human:ana",
            "owner",
            email="ana@acme.example",
            via="botops",
            confirmed=True,
            action_id=card["id"],
            confirm_hash="h1",
        )
        try:
            auth_mod.validate_identity(c, stale_owner)
            raise AssertionError("Expected validate_identity to reject former owner")
        except Exception as exc:
            assert getattr(exc, "status", None) == 403


def test_blocker5_and_blocker6_refusal_receipt_is_failed_and_inflight_writes_are_fenced(api):
    from backend import auth as auth_mod

    with api.app.state.store.transaction() as c:
        task = H.task_create(c, "human:ana", "Refusal receipt target", "Body.", "bot:ops")

    # Blocker 5: A rolled-back _refusal receipt in idempotency MUST recover as `failed`, NEVER `done`!
    card = post(
        api,
        "assistant/actions",
        {"summary": "Refused write", "path": f"/api/v2/tasks/{task['id']}/comments", "body": {"text": "blocked"}},
        "ana-test",
    )["action"]
    old_ts = H.shift(H.now(), seconds=-(assistant.RUNNING_TTL_S + 30))
    refusal_payload = json.dumps(
        {"_refusal": {"code": "version", "detail": "Stale version", "status": 409, "extra": {}}}
    )
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE assistant_actions SET status='running', running_since=? WHERE id=?", (old_ts, card["id"]))
        c.execute(
            "INSERT INTO idempotency(actor,operation,key,request_hash,response,created_at) VALUES(?,?,?,?,?,?)",
            ("human:ana", card["path"], "assistant-" + card["id"], "h", refusal_payload, H.now()),
        )
    rec = post(api, f"assistant/actions/{card['id']}/reconcile", {"resolution": "check"}, "ana-test")
    assert rec["outcome"] == "failed" and rec["action"]["status"] == "failed", rec
    assert "Stale version" in (rec["action"]["result"]["error"] or "")

    # Blocker 6: Running card refuses acknowledge_failed (409), and late write after expiry is fenced in validate_identity!
    card2 = post(
        api,
        "assistant/actions",
        {"summary": "In-flight write", "path": f"/api/v2/tasks/{task['id']}/comments", "body": {"text": "late"}},
        "ana-test",
    )["action"]
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE assistant_actions SET status='running', running_since=?, confirm_hash='secret-h' WHERE id=?",
            (H.now(), card2["id"]),
        )
    # While still running, acknowledge_failed is refused 409.
    refused_ack = api.post(
        f"/api/v2/assistant/actions/{card2['id']}/reconcile",
        json={"resolution": "acknowledge_failed"},
        headers=headers("ana-test"),
    )
    assert refused_ack.status_code == 409, refused_ack.text

    # Once card leaves running (e.g. expired to outcome_unknown), in-flight confirmed identity is fenced with 409.
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE assistant_actions SET status='outcome_unknown', confirm_hash=NULL WHERE id=?", (card2["id"],))
        in_flight = auth_mod.Identity(
            "human:ana",
            "owner",
            email="ana@acme.example",
            via="assistant",
            confirmed=True,
            action_id=card2["id"],
            confirm_hash="secret-h",
        )
        try:
            auth_mod.validate_identity(c, in_flight)
            raise AssertionError("Expected validate_identity to fence non-running confirmed card")
        except Exception as exc:
            assert getattr(exc, "status", None) == 409

    # If a 2xx receipt exists on outcome_unknown, even acknowledge_failed resolves to `done` (never overwrites committed receipt).
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO idempotency(actor,operation,key,request_hash,response,created_at) VALUES(?,?,?,?,?,?)",
            ("human:ana", card2["path"], "assistant-" + card2["id"], "h", '{"ok": true}', H.now()),
        )
    late_done = post(
        api, f"assistant/actions/{card2['id']}/reconcile", {"resolution": "acknowledge_failed"}, "ana-test"
    )
    assert late_done["outcome"] == "done" and late_done["action"]["status"] == "done", late_done


def test_blocker7_tasks_delegation_origin_hidden_from_api_and_guarded_sql(api, agent_ops):
    from backend.tests.helpers.agent_ops_parity import act

    ben = turn(api, agent_ops, person="ben-test", text="Create a task")
    tid = act(api, ben, "POST", "tasks", {"title": "Private origin task", "body": "Body.", "owner": "bot:ops"}).json()[
        "task"
    ]["id"]
    finish(api, agent_ops, ben)

    # Task JSON endpoints never expose `delegation_origin`.
    shown = get(api, f"tasks/{tid}", "cara-test")["task"]
    assert "delegation_origin" not in shown
    listed = get(api, "tasks", "cara-test")["tasks"]
    match = next(t for t in listed if t["id"] == tid)
    assert "delegation_origin" not in match

    # Guarded SQL hides `tasks.delegation_origin` from both explicit SELECT and SELECT *.
    explicit_sql = api.post(
        "/api/v2/sql",
        json={"sql": f"SELECT delegation_origin FROM tasks WHERE id='{tid}'"},
        headers=headers("ben-test"),
    )
    assert explicit_sql.status_code in (400, 403, 422), explicit_sql.text
    star_sql = post(api, "sql", {"sql": f"SELECT * FROM tasks WHERE id='{tid}'"}, "ben-test")
    assert "delegation_origin" not in (star_sql.get("columns") or [])


def test_should_fix_1_2_3_batch_precheck_partial_reconcile_and_body_step_binding(api, monkeypatch):
    with api.app.state.store.transaction() as c:
        t1 = H.task_create(c, "human:ana", "Batch SF 1", "Body.", "bot:ops")
        t2 = H.task_create(c, "human:ana", "Batch SF 2", "Body.", "bot:ops")

    # Should-fix 1: Batch claim invalidates BEFORE step 0 runs if step 1 has a stale target version!
    batch_stale = post(
        api,
        "assistant/actions",
        {
            "summary": "Batch with stale step 1",
            "path": assistant.BATCH_PATH,
            "body": {
                "actions": [
                    {"method": "POST", "path": f"/api/v2/tasks/{t1['id']}/comments", "body": {"text": "Must NOT run"}},
                    {
                        "method": "POST",
                        "path": f"/api/v2/tasks/{t2['id']}",
                        "body": {"title": "New", "version": t2["version"]},
                    },
                ]
            },
        },
        "ana-test",
    )["action"]
    post(api, f"tasks/{t2['id']}", {"title": "Bumped", "version": t2["version"]}, "ana-test")
    resp = api.post(f"/api/v2/assistant/actions/{batch_stale['id']}/confirm", json={}, headers=headers("ana-test"))
    assert resp.status_code == 409 and resp.json()["error"]["code"] == "version_conflict", resp.text
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM messages WHERE body='Must NOT run'").fetchone()[0] == 0, (
            "Step 0 should never have dispatched!"
        )

    # Should-fix 2: Batch _settle preserves known 4xx outcomes and reconcile(check) persists updated progress.
    batch_prog = post(
        api,
        "assistant/actions",
        {
            "summary": "Batch partial progress",
            "path": assistant.BATCH_PATH,
            "body": {
                "actions": [
                    {"method": "POST", "path": f"/api/v2/tasks/{t1['id']}/comments", "body": {"text": "s0"}},
                    {"method": "POST", "path": f"/api/v2/tasks/{t2['id']}/comments", "body": {"text": "s1"}},
                    {"method": "POST", "path": f"/api/v2/tasks/{t2['id']}/comments", "body": {"text": "s2"}},
                ]
            },
        },
        "ana-test",
    )["action"]
    calls = {"n": 0}

    async def partial_call(self, method, path, body=None, params=None, key=None, step=None):
        idx = calls["n"]
        calls["n"] += 1
        if idx == 0:
            return httpx.Response(422, json={"error": {"code": "bad", "detail": "Step 0 validation failed"}})
        if idx == 1:
            return httpx.Response(200, json={"ok": True})
        raise httpx.ReadTimeout("Step 2 dropped")

    monkeypatch.setattr(assistant.Internal, "call", partial_call)
    settled = post(api, f"assistant/actions/{batch_prog['id']}/confirm", {}, "ana-test")["action"]
    assert settled["status"] == "outcome_unknown"
    assert settled["result"]["failed_steps"] == [0]
    assert settled["result"]["completed_steps"] == [1]
    assert settled["result"]["unknown_steps"] == [2]

    # Step 2 later commits a receipt -> reconcile(check) discovers it and resolves to `done` while keeping step 0's error!
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO idempotency(actor,operation,key,request_hash,response,created_at) VALUES(?,?,?,?,?,?)",
            (
                "human:ana",
                f"/api/v2/tasks/{t2['id']}/comments",
                f"assistant-{batch_prog['id']}-2",
                "h",
                '{"ok":true}',
                H.now(),
            ),
        )
    rec = post(api, f"assistant/actions/{batch_prog['id']}/reconcile", {"resolution": "check"}, "ana-test")
    assert rec["outcome"] == "done" and rec["action"]["status"] == "done"
    assert rec["action"]["result"]["failed_steps"] == [0]
    assert rec["action"]["result"]["completed_steps"] == [1, 2]

    # Should-fix 3: Confirmed dispatch rejects mismatched JSON body or missing/wrong step index!
    single = post(
        api,
        "assistant/actions",
        {"summary": "Bound body", "path": f"/api/v2/tasks/{t1['id']}/comments", "body": {"text": "Exact text"}},
        "ana-test",
    )["action"]
    secret = "test-confirm-secret-12345"
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE assistant_actions SET status='running', running_since=?, confirm_hash=? WHERE id=?",
            (H.now(), assistant.digest(secret), single["id"]),
        )
    bad_body = api.post(
        f"/api/v2/tasks/{t1['id']}/comments",
        json={"text": "Tampered text"},
        headers={**headers("ana-test"), "x-tico-assistant-action": f"{single['id']}.{secret}"},
    )
    assert bad_body.status_code == 403, bad_body.text
    # Batch step mismatch rejected 403
    batch_bind = post(
        api,
        "assistant/actions",
        {
            "summary": "Two same-path steps",
            "path": assistant.BATCH_PATH,
            "body": {
                "actions": [
                    {"method": "POST", "path": f"/api/v2/tasks/{t1['id']}/comments", "body": {"text": "Step A"}},
                    {"method": "POST", "path": f"/api/v2/tasks/{t1['id']}/comments", "body": {"text": "Step B"}},
                ]
            },
        },
        "ana-test",
    )["action"]
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE assistant_actions SET status='running', running_since=?, confirm_hash=? WHERE id=?",
            (H.now(), assistant.digest(secret), batch_bind["id"]),
        )
    no_step = api.post(
        f"/api/v2/tasks/{t1['id']}/comments",
        json={"text": "Step A"},
        headers={**headers("ana-test"), "x-tico-assistant-action": f"{batch_bind['id']}.{secret}"},
    )
    assert no_step.status_code == 403, no_step.text
    wrong_step = api.post(
        f"/api/v2/tasks/{t1['id']}/comments",
        json={"text": "Step B"},
        headers={
            **headers("ana-test"),
            "x-tico-assistant-action": f"{batch_bind['id']}.{secret}",
            "x-tico-assistant-step": "0",
        },
    )
    assert wrong_step.status_code == 403, wrong_step.text


def test_should_fix_4_5_7_8_unverified_citation_filed_for_bot_rules_replay_and_get_expire(api):
    from backend import agent_ops_act, store as store_mod
    from backend.tests.helpers.assistant import assistant_turn

    with api.app.state.store.transaction() as c:
        task = H.task_create(c, "human:ana", "SF4578 target", "Body.", "bot:ops")

    # Should-fix 4: Unverified X-Tico-On-Behalf-Of header is NEVER stamped into delegation_origin.cited!
    _, attempt = assistant_turn(api, "ana-test", "Propose a comment")
    forged = api.post(
        "/api/v2/assistant/actions",
        json={"summary": "Forged citation", "path": f"/api/v2/tasks/{task['id']}/comments", "body": {"text": "hi"}},
        headers={**headers(attempt["token"]), "X-Tico-On-Behalf-Of": "forged-private-msg-999"},
    )
    assert forged.status_code == 200, forged.text
    assert forged.json()["action"]["delegation_origin"]["cited"] == ""

    # Should-fix 5: Tampering with tasks.delegation_origin NEVER influences agent_ops_act authority (write-only provenance)!
    with api.app.state.store.transaction() as c:
        spoofed = json.dumps({"principal": "bot:ops", "delegate": "bot:botops", "via": "botops", "kind": "carried"})
        c.execute("UPDATE tasks SET delegation_origin=? WHERE id=?", (spoofed, task["id"]))
        import inspect

        src = inspect.getsource(agent_ops_act)
        assert "SELECT delegation_origin" not in src
        fb = src[src.index("def filed_for_bot") : src.index("def lending_carried")]
        assert "delegation_origin" not in fb

    # Should-fix 7: Pre-upgrade PUT /api/v2/access/rules idempotency receipt replays cleanly (200, not 409).
    pre_upgrade_body = {
        "assistant_direct": None,
        "assistant_approvals": None,
        "agent_ops_direct": None,
        "agent_ops_manages_bots": None,
        "admin_credentials": None,
        "members_store_credentials": None,
        "admin_sql": None,
        "member_tokens": None,
        "health_monitor_reports": None,
        "bot_reports_direct": None,
        "bots_go_ahead": None,
        "support_access": None,
        "topic_fresh": True,
        "managers_manage_reports": None,
        "org_rule_checks": None,
        "go_ahead_days": None,
        "task_stale_hours": None,
        "report_creates_per_week": None,
        "report_archives_per_week": None,
    }
    legacy_hash = store_mod.digest(store_mod.encode(pre_upgrade_body))
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO idempotency(actor,operation,key,request_hash,response,created_at) VALUES(?,?,?,?,?,?)",
            (
                "human:ana",
                "/api/v2/access/rules",
                "pre-upgrade-rules-key",
                legacy_hash,
                json.dumps({"replayed": True}),
                H.now(),
            ),
        )
    replay = api.put(
        "/api/v2/access/rules",
        json={"topic_fresh": True},
        headers={**headers("ana-test"), "Idempotency-Key": "pre-upgrade-rules-key"},
    )
    assert replay.status_code == 200 and replay.json() == {"replayed": True}, replay.text

    # Should-fix 8 (backend): GET /api/v2/assistant/actions/{aid} expires a stale running card to `outcome_unknown`.
    stale_card = post(
        api,
        "assistant/actions",
        {"summary": "Stuck running", "path": f"/api/v2/tasks/{task['id']}/comments", "body": {"text": "stuck"}},
        "ana-test",
    )["action"]
    old_ts = H.shift(H.now(), seconds=-(assistant.RUNNING_TTL_S + 30))
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE assistant_actions SET status='running', running_since=? WHERE id=?",
            (old_ts, stale_card["id"]),
        )
    shown = get(api, f"assistant/actions/{stale_card['id']}", "ana-test")["action"]
    assert shown["status"] == "outcome_unknown", shown


# ---------------------------------------------------------------------------
# 5. Opus Round 2 Regression Tests (raw transaction fence, >=500 recovery, acknowledge_done)
# ---------------------------------------------------------------------------
def test_opus_r2_raw_transaction_fence_for_confirmed_writes(api):
    from backend import auth as auth_mod

    with api.app.state.store.transaction() as c:
        task = H.task_create(c, "human:ana", "Fence raw tx", "Body.", "bot:ops")
    card = post(
        api,
        "assistant/actions",
        {"summary": "Raw tx fenced", "path": f"/api/v2/tasks/{task['id']}/comments", "body": {"text": "x"}},
        "ana-test",
    )["action"]
    secret_hash = assistant.digest("raw-tx-secret")
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE assistant_actions SET status='outcome_unknown', confirm_hash=NULL WHERE id=?",
            (card["id"],),
        )
    expired_confirmed = auth_mod.Identity(
        "human:ana",
        "owner",
        email="ana@acme.example",
        via="assistant",
        confirmed=True,
        action_id=card["id"],
        confirm_hash=secret_hash,
    )
    tok = auth_mod.CURRENT_CONFIRMED_IDENTITY.set(expired_confirmed)
    try:
        try:
            with api.app.state.store.transaction() as c:
                c.execute("UPDATE tasks SET title='Should never commit' WHERE id=?", (task["id"],))
            raise AssertionError("Expected Store.transaction() to fence expired confirmed identity")
        except Exception as exc:
            assert getattr(exc, "status", None) == 409
    finally:
        auth_mod.CURRENT_CONFIRMED_IDENTITY.reset(tok)

    with api.app.state.store.read() as c:
        assert H.task(c, task["id"])["title"] == "Fence raw tx"


def test_opus_r2_http_5xx_recovery_and_acknowledge_done(api, monkeypatch):
    with api.app.state.store.transaction() as c:
        t1 = H.task_create(c, "human:ana", "5xx target 1", "Body.", "bot:ops")
        t2 = H.task_create(c, "human:ana", "5xx target 2", "Body.", "bot:ops")

    # 1. Single-step HTTP 500 without receipt -> `outcome_unknown` (never falsely `failed`).
    card_500 = post(
        api,
        "assistant/actions",
        {"summary": "500 no receipt", "path": f"/api/v2/tasks/{t1['id']}/comments", "body": {"text": "five hundred"}},
        "ana-test",
    )["action"]

    async def return_500(self, method, path, body=None, params=None, key=None, step=None):
        return httpx.Response(500, json={"error": {"code": "internal", "detail": "Crash after write?"}})

    monkeypatch.setattr(assistant.Internal, "call", return_500)
    res_500 = post(api, f"assistant/actions/{card_500['id']}/confirm", {}, "ana-test")["action"]
    assert res_500["status"] == "outcome_unknown" and res_500["result"]["outcome_unknown"] is True

    # Reconciling with `acknowledge_done` resolves to `done` (e.g. operator verified non-receipt route landed).
    acked = post(api, f"assistant/actions/{card_500['id']}/reconcile", {"resolution": "acknowledge_done"}, "ana-test")
    assert acked["outcome"] == "done" and acked["action"]["status"] == "done"
    assert acked["action"]["result"]["acknowledged_done"] is True

    # While still `running`, `acknowledge_done` is refused 409.
    card_run = post(
        api,
        "assistant/actions",
        {"summary": "Still running", "path": f"/api/v2/tasks/{t1['id']}/comments", "body": {"text": "running"}},
        "ana-test",
    )["action"]
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE assistant_actions SET status='running', running_since=?, confirm_hash='h' WHERE id=?",
            (H.now(), card_run["id"]),
        )
    assert (
        api.post(
            f"/api/v2/assistant/actions/{card_run['id']}/reconcile",
            json={"resolution": "acknowledge_done"},
            headers=headers("ana-test"),
        ).status_code
        == 409
    )

    # 2. Single-step HTTP 500 AFTER write committed (receipt exists) -> `_settle` recovers automatically to `done`!
    card_500_ok = post(
        api,
        "assistant/actions",
        {
            "summary": "500 with receipt",
            "path": f"/api/v2/tasks/{t1['id']}/comments",
            "body": {"text": "committed 500"},
        },
        "ana-test",
    )["action"]

    async def commit_then_500(self, method, path, body=None, params=None, key=None, step=None):
        with api.app.state.store.transaction() as c:
            c.execute(
                "INSERT INTO idempotency(actor,operation,key,request_hash,response,created_at) VALUES(?,?,?,?,?,?)",
                ("human:ana", path, key, "h", '{"ok":true}', H.now()),
            )
        return httpx.Response(500, json={"error": {"code": "internal", "detail": "Crash after commit"}})

    monkeypatch.setattr(assistant.Internal, "call", commit_then_500)
    recovered = post(api, f"assistant/actions/{card_500_ok['id']}/confirm", {}, "ana-test")["action"]
    assert recovered["status"] == "done" and recovered["result"]["recovered"] is True

    # 3. Partial batch with step 1 returning HTTP 502 -> `outcome_unknown`, then `acknowledge_done` preserves step evidence!
    batch = post(
        api,
        "assistant/actions",
        {
            "summary": "Batch 502 partial",
            "path": assistant.BATCH_PATH,
            "body": {
                "actions": [
                    {"method": "POST", "path": f"/api/v2/tasks/{t1['id']}/comments", "body": {"text": "b0"}},
                    {"method": "POST", "path": f"/api/v2/tasks/{t2['id']}/comments", "body": {"text": "b1"}},
                ]
            },
        },
        "ana-test",
    )["action"]
    n = {"i": 0}

    async def batch_200_then_502(self, method, path, body=None, params=None, key=None, step=None):
        idx = n["i"]
        n["i"] += 1
        if idx == 0:
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(502, json={"error": {"code": "bad_gateway", "detail": "Upstream 502"}})

    monkeypatch.setattr(assistant.Internal, "call", batch_200_then_502)
    b_res = post(api, f"assistant/actions/{batch['id']}/confirm", {}, "ana-test")["action"]
    assert b_res["status"] == "outcome_unknown"
    assert b_res["result"]["completed_steps"] == [0]
    assert b_res["result"]["unknown_steps"] == [1]

    b_done = post(api, f"assistant/actions/{batch['id']}/reconcile", {"resolution": "acknowledge_done"}, "ana-test")
    assert b_done["outcome"] == "done" and b_done["action"]["status"] == "done"
    assert b_done["action"]["result"]["completed_steps"] == [0]
    assert b_done["action"]["result"]["unknown_steps"] == [1]


def test_coderabbit_page_chat_batch_messages_card_permissions_view_and_claim_cancel(api, monkeypatch):
    """Regression coverage for CodeRabbit #4, #5, #9, #13."""
    import asyncio
    from backend import assistant, route_policy
    from backend.tests.helpers.api_tools import tool as add_tool

    # CR #4: Page-chat batch cards are proposable via page:<id> while ordinary bot proposers remain refused.
    assert route_policy.is_proposable("POST", "/api/v2/assistant/batch", proposer="page:pg-1") is True
    assert route_policy.is_proposable("POST", "/api/v2/assistant/batch", proposer="bot:finance") is False

    # CR #9: Human-directed POST /api/v2/messages stays carded even when delegated_bots_direct=True.
    to_bot = lambda target: str(target or "").startswith("bot:")  # noqa: E731
    assert (
        route_policy.agent_ops_card_for_person(
            "POST",
            "/api/v2/messages",
            {"to": "human:ana", "text": "Hi"},
            rules={"delegated_bots_direct": True},
            to_bot=to_bot,
        )
        is True
    )
    assert (
        route_policy.agent_ops_card_for_person(
            "POST",
            "/api/v2/messages",
            {"to": "bot:finance", "text": "Hi"},
            rules={"delegated_bots_direct": True},
            to_bot=to_bot,
        )
        is False
    )

    # CR #13: Tool request with no vault key stays visible to owner in permissions view with can_decide=False.
    tid = add_tool(api, name="CR13 Keyless Tool")["id"]
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO access_requests(id,subject,resource_type,resource_id,resource_name,level,kind,reason,"
            "requested_by,state,created_at) VALUES('ar-cr13','bot:finance','tool',?,'CR13 Keyless Tool',"
            "'read_write','tool_write','Need access','bot:finance','open',?)",
            (tid, H.now()),
        )
    pv = get(api, "permissions/requests", "ana-test")
    matched = [r for r in pv.get("requests") or [] if r["id"] == "ar-cr13"]
    assert len(matched) == 1 and matched[0]["can_decide"] is False

    # CR #5: Cancelling confirm_card while claim commits in worker thread settles the card as failed (never stuck).
    with api.app.state.store.transaction() as c:
        task = H.task_create(c, "human:ana", "CR5 cancel target", "Details.", "bot:ops")
    card = post(
        api,
        "assistant/actions",
        {
            "summary": "CR5 cancel race",
            "path": f"/api/v2/tasks/{task['id']}/comments",
            "body": {"text": "CR5 cancel race"},
        },
        "ana-test",
    )["action"]
    cid = card["id"]
    with api.app.state.store.read() as c:
        who = api.app.state.auth.identity_for_actor(c, "human:ana")
    entered = asyncio.Event()
    release = asyncio.Event()

    orig_to_thread = assistant.asyncio.to_thread

    async def slow_claim(fn, *args, **kwargs):
        result = await orig_to_thread(fn, *args, **kwargs)
        if isinstance(result, tuple) and result and result[0] == "claimed":
            entered.set()
            await release.wait()
        return result

    monkeypatch.setattr(assistant.asyncio, "to_thread", slow_claim)

    from types import SimpleNamespace

    fake_req = SimpleNamespace(state=SimpleNamespace(identity=who), app=api.app)
    fake_deps = SimpleNamespace(store=api.app.state.store, auth=api.app.state.auth)

    async def run_cancel():
        task = asyncio.create_task(assistant.action_confirm(fake_req, cid, fake_deps))
        await entered.wait()
        task.cancel()
        release.set()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(run_cancel())
    with api.app.state.store.read() as c:
        row = c.execute("SELECT status, result FROM assistant_actions WHERE id=?", (cid,)).fetchone()
    assert row["status"] == "failed"
    assert "Canceled before dispatch" in str(row["result"] or "")
