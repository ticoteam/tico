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


# ---------------------------------------------------------------------------
# 1. Five real company rules + strictest AND migration + retired_overrides
# ---------------------------------------------------------------------------
def test_five_company_rules_and_strictest_and_migration(api):
    assert tuple(team_rules.PERMISSION_RULES) == (
        "delegated_bots_direct",
        "agent_ops_manages_bots",
        "managers_manage_reports",
        "members_add_bots_and_keys",
        "support_access",
    )
    mig = importlib.import_module("backend.migrations.20261204214500_permissions_w3b_rules_and_delegation_origin")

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
    # Owner sets retired restrictive keys to False -> enforced + surfaced as visible removable rows.
    saved = put(api, "access/rules", {"admin_sql": False, "member_tokens": False}, "ana-test")
    assert saved["admin_sql"] is False and saved["member_tokens"] is False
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

    async def fail_batch(self, method, path, body=None, params=None, key=None):
        raise httpx.ReadTimeout("batch interrupted")

    monkeypatch.setattr(assistant.Internal, "call", fail_batch)
    res = post(api, f"assistant/actions/{batch_card['id']}/confirm", {}, "ana-test")["action"]
    assert res["status"] == "outcome_unknown" and res["result"]["outcome_unknown"] is True


def test_route_policy_helper_edge_cases():
    from backend import route_policy

    assert route_policy.matching_policies("POST", "/api/v2/../bad") == []
    assert route_policy.classify_route("POST", "/api/v2/../bad") is None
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
