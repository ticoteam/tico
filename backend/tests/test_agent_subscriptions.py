from datetime import datetime, timedelta, timezone
from importlib import import_module

import pytest

from backend import agent_subscriptions as paid_by
from backend import model_subscriptions as MS
from backend import claude_login, providers
from backend import subscription_refresh as refresh
from backend.auth import Identity
from backend.models import Claim
from backend.gateway_connection import MODEL_PREFIX
from backend.store import H, Problem, encode
from backend.tests.helpers.api import assign, claim, get, headers, post, put, runner
from backend.tests.helpers.claude_login import full
from backend.tests.helpers.credentials import setup
from backend.tests.helpers.model_subscriptions import TOKEN, add, codex_file, company, machine, on

MIGRATION = import_module("backend.migrations.20261122220441_agent_subscriptions")


def bot_id(c, slug):
    return H.resolve_bot(c, slug)["id"]


def secret(c, cid, env, actor):
    c.execute(
        "INSERT INTO credentials(id,name,kind,env,ciphertext,created_at,updated_at,updated_by,created_by) "
        "VALUES(?,?,'api_key',?,X'FF',?,?,?,?)",
        (cid, cid, env, H.now(), H.now(), actor, actor),
    )


def test_migration_copies_pools_exact_choices_and_effective_grants_for_placed_agents(api):
    setup(api)
    on(api, "ops", "claude", "claude-sonnet-5-5")
    box = machine(api, signed_in=True)
    assign(api, box, "cpo")
    assign(api, box, "doc-updater")
    report(api, box, ["ops"])
    post(api, "chat/ops", {"text": "Work already leased at cutover."})
    live = claim(api, box, "ops")
    signed_out = machine(api, bot="finance", label="Signed out")
    plan = add(api)["id"]
    old_key = add(api, "openai_key", "sk-acme-fake-test-key-123456")["id"]
    exact = add(api, "codex_login", codex_file(), name="Exact plan")["id"]
    orphan = add(api, "cursor_key", "csr-acme-fake-test-key-123456")["id"]
    lost = add(api, name="Former member's plan")["id"]
    with api.app.state.store.transaction() as c:
        c.execute("DROP TABLE agent_subscriptions")
        c.execute("DROP INDEX model_subscriptions_pool")
        bot, coworker, out, ownerless, unplaced = (
            bot_id(c, slug) for slug in ("ops", "cpo", "finance", "doc-updater", "product-design")
        )
        c.execute("UPDATE bot_config SET owner_id='' WHERE bot=?", (ownerless,))
        # A kept vault key follows the computer, with a per-agent grant taking precedence.
        secret(c, "box-key", "OPENAI_API_KEY", "human:ana")
        c.execute("UPDATE model_subscriptions SET credential_id=?,owner_id='' WHERE id=?", ("box-key", old_key))
        c.execute("UPDATE model_subscriptions SET added_by='bot:ops',owner_id='' WHERE id=?", (orphan,))
        MS._set(c, box["runner_id"], "claude", "", "human:ana", "human:ana")
        MS._set(c, box["runner_id"], "codex", old_key, "human:ana")
        MS._set(c, signed_out["runner_id"], "claude", plan, "human:ana")
        MS._set(c, signed_out["runner_id"], "codex", exact, "human:ana")
        MS._set(c, box["runner_id"], "cursor", orphan, "human:ana")
        c.execute("UPDATE model_subscriptions SET owner_id='human:gone' WHERE id=?", (lost,))
        MS._set(c, signed_out["runner_id"], "claude", lost, "human:ana")
        # This local logout must not clear a different saved plan.
        MS._set(c, box["runner_id"], "claude", plan, "human:ana", "human:ana")
        c.execute("UPDATE model_subscriptions SET owner_id='' WHERE id=?", (plan,))
        c.execute(
            "INSERT INTO model_login_cleared(runner_id,runtime,cleared_at,cleared_by) VALUES(?,'claude',?,'human:ana')",
            (signed_out["runner_id"], H.now()),
        )
        secret(c, "agent-key", "OPENAI_API_KEY", "human:ben")
        secret(c, "revoked-key", "OPENAI_API_KEY", "human:ana")
        secret(c, "a-shadowed-key", "OPENAI_API_KEY", "human:ana")
        secret(c, "oauth-plan", "CLAUDE_CODE_OAUTH_TOKEN", "human:ben")
        secret(c, "lost-oauth", "CLAUDE_CODE_OAUTH_TOKEN", "human:gone")
        for name, subject, revoked in (
            ("agent-key", bot, None),
            ("revoked-key", bot, H.now()),
            ("a-shadowed-key", bot, None),
            ("agent-key", unplaced, None),
            ("oauth-plan", unplaced, None),
            ("lost-oauth", out, None),
            ("agent-key", ownerless, None),
        ):
            c.execute(
                "INSERT INTO credential_grants(id,credential_id,subject,granted_by,created_at,revoked_at) "
                "VALUES(?,?,?,'human:ana',?,?)",
                (H.new_id(), name, "bot:" + subject, H.now(), revoked),
            )
        MIGRATION.up(c)
        chosen = paid_by.picks(c, bot)
        assert (chosen["claude"]["kind"], chosen["claude"]["person"], chosen["claude"]["subscription_id"]) == (
            "pool",
            "human:ana",
            "",
        )
        grant = MS.row(c, chosen["codex"]["subscription_id"])
        assert chosen["codex"]["kind"] == "key" and chosen["codex"]["person"] == "human:ben"
        assert grant["credential_id"] == "agent-key"
        other = paid_by.picks(c, coworker)
        assert other["codex"]["kind"] == "key" and other["codex"]["subscription_id"] == old_key
        assert MS.row(c, old_key)["owner_id"] == "human:ana"
        assert MS.row(c, orphan)["owner_id"] == ""
        assert other["cursor"]["subscription_id"] == orphan
        selected = paid_by.picks(c, out)
        assert "claude" not in selected and MS.row(c, lost)
        assert MS.row(c, plan)["owner_id"] == "human:ana"
        assert c.execute(
            "SELECT 1 FROM events WHERE target=? AND action='agent_subscription.owner_left'", (out,)
        ).fetchone()
        assert selected["codex"]["kind"] == "plan" and selected["codex"]["subscription_id"] == exact
        assert not c.execute(
            "SELECT 1 FROM credential_grants WHERE subject LIKE 'bot:%' AND revoked_at IS NULL"
        ).fetchone()
        assert not paid_by.picks(c, ownerless)
        explicit = paid_by.picks(c, unplaced)
        assert set(explicit) == {"claude", "codex"}
        assert explicit["claude"]["kind"] == "plan"
        assert MS.row(c, explicit["claude"]["subscription_id"])["credential_id"] == "oauth-plan"
        assert c.execute("SELECT 1 FROM model_subscriptions WHERE credential_id='a-shadowed-key'").fetchone()
        assert (
            c.execute("SELECT stop_requested_at FROM attempts WHERE id=?", (live["id"],)).fetchone()[0] == H.TICO_ACTOR
        )


def test_saving_check_rights_only_for_changed_tools(api):
    setup(api)
    plan = add(api)["id"]
    store, auth = api.app.state.store, api.app.state.auth
    owner = Identity("human:ana", "owner")
    admin = Identity("human:ben", "human", email="ben@acme.example")
    member = Identity("human:cara", "human", email="cara@acme.example")
    with store.transaction() as c:
        bot = bot_id(c, "ops")
        c.execute("UPDATE bot_config SET owner_id='cara' WHERE bot=?", (bot,))
        claude = paid_by.Pick(kind="plan", subscription_id=plan)
        # Admins can choose another person's provider. The member may retain it while changing their own tool.
        original = paid_by.save(c, auth, admin, bot, {"claude": claude})["claude"]
        own = paid_by.Pick(kind="pool", person="cara")
        saved = paid_by.save(c, auth, member, bot, {"claude": claude, "codex": own})
        assert saved["claude"] == original and saved["codex"]["person"] == "human:cara"
        elsewhere = paid_by.Pick(kind="pool", person="ana")
        with pytest.raises(Problem) as refused:
            paid_by.save(c, auth, member, bot, {"claude": elsewhere})
        assert refused.value.status == 403
        with pytest.raises(Problem) as refused:
            paid_by.save(c, auth, Identity("bot:" + bot, "bot"), bot, {"claude": None})
        assert refused.value.status == 403
        assert paid_by.save(c, auth, owner, bot, {"claude": elsewhere})["claude"]["person"] == "human:ana"
        with pytest.raises(Problem) as no_plans:
            paid_by.save(c, auth, member, bot, {"cursor": own})
        assert no_plans.value.code == "wrong_runtime"


def reading(c, sid, used, reset):
    key = refresh.plan_key(sid)
    now = H.now()
    c.execute(
        "INSERT OR REPLACE INTO registry_metadata(key,value) VALUES(?,?)",
        (key, encode({"reading": {"used_percent": used, "resets_at": reset.isoformat(), "reported_at": now}})),
    )


def test_pool_uses_next_reset_with_headroom_and_waits_without_falling_back(api):
    setup(api)
    first = add(api, name="First")["id"]
    second = add(api, name="Second")["id"]
    later = add(api, name="Later")["id"]
    add(api, "anthropic_key", "sk-ant-synthetic-test-key-0000")
    add(api, "codex_login", codex_file(), name="Another provider")
    store, auth = api.app.state.store, api.app.state.auth
    with store.transaction() as c:
        bot = bot_id(c, "ops")
        owner = Identity("human:ana", "owner")
        pool = paid_by.Pick(kind="pool", person="ana")
        soon = datetime.now(timezone.utc) + timedelta(hours=2)
        reading(c, first, 99.5, soon)
        reading(c, second, 99.49, soon + timedelta(hours=1))
        reading(c, later, 10, soon + timedelta(days=1))
        paid_by.save(c, auth, owner, bot, {"claude": pool})
        assert paid_by.resolve(c, bot, "claude", "sonnet").subscription["id"] == second
        reading(c, first, 90, soon)
        assert paid_by.resolve(c, bot, "claude", "sonnet").subscription["id"] == first
        # A shorter provider window is still the next reset.
        key = refresh.plan_key(later)
        c.execute(
            "UPDATE registry_metadata SET value=json_set(value,'$.turn_five_hour',json(?)) WHERE key=?",
            (
                encode(
                    {"used_percent": 20, "resets_at": (soon - timedelta(hours=1)).isoformat(), "reported_at": H.now()}
                ),
                key,
            ),
        )
        assert paid_by.resolve(c, bot, "claude", "sonnet").subscription["id"] == later
        for sid, hours in ((first, 0), (second, 1), (later, 2)):
            reading(c, sid, 99.5, soon + timedelta(hours=hours))
        wait = paid_by.resolve(c, bot, "claude", "sonnet")
        assert wait.subscription is None and wait.until == soon and "next reset" in wait.reason
        assert paid_by.resolve(c, bot, "claude", MODEL_PREFIX + "medium").subscription is None
        paid_by.save(c, auth, owner, bot, {"claude": paid_by.Pick(kind="plan", subscription_id=first)})
        assert paid_by.resolve(c, bot, "claude", "sonnet").subscription["id"] == first
        assert paid_by.resolve(c, bot, "claude", providers.recommended("openai")["id"]).subscription is None
        assert paid_by.resolve(c, bot, "codex", "") is None


def test_agents_on_one_pool_ask_each_provider_once_until_a_write(api, monkeypatch):
    """A claim resolves every agent's payer from one read: with most of a team's agents on one person's pool, each
    member's availability, probe and usage windows were worked out again for every agent (181 on TIDY). They are asked
    once a provider, give each agent the same answer, and are asked again after a write."""
    setup(api)
    first = add(api, name="First")["id"]
    second = add(api, name="Second")["id"]
    store, auth = api.app.state.store, api.app.state.auth
    calls = {"available": 0, "usage": 0}
    real_available, real_usage = MS.available, MS._plan_usage

    def available(*args, **kwargs):
        calls["available"] += 1
        return real_available(*args, **kwargs)

    def usage(*args, **kwargs):
        calls["usage"] += 1
        return real_usage(*args, **kwargs)

    monkeypatch.setattr(MS, "available", available)
    monkeypatch.setattr(MS, "_plan_usage", usage)
    with store.transaction() as c:
        bots = [bot_id(c, slug) for slug in ("ops", "cpo", "finance")]
        owner = Identity("human:ana", "owner")
        soon = datetime.now(timezone.utc) + timedelta(hours=2)
        reading(c, first, 99.5, soon)  # at its limit: the pool pays with the other
        reading(c, second, 10, soon + timedelta(days=1))
        for bot in bots:
            paid_by.save(c, auth, owner, bot, {"claude": paid_by.Pick(kind="pool", person="ana")})
        inputs = paid_by.read(c, bots)
        calls.update(available=0, usage=0)
        paid = [paid_by.resolve(c, bot, "claude", "sonnet", inputs=inputs).subscription["id"] for bot in bots]
        assert paid == [second] * 3
        assert calls == {"available": 2, "usage": 2}, calls
        # A write (another provider's hold, say) may change the answers: they are asked again.
        c.execute("INSERT OR REPLACE INTO registry_metadata(key,value) VALUES('test.write','1')")
        assert paid_by.resolve(c, bots[0], "claude", "sonnet", inputs=inputs).subscription["id"] == second
        assert calls == {"available": 4, "usage": 4}, calls


def test_removing_last_plan_confirms_and_clears_exact_and_pool_picks(api):
    setup(api)
    plan = add(api)["id"]
    store, auth = api.app.state.store, api.app.state.auth
    owner = Identity("human:ana", "owner")
    with store.transaction() as c:
        bot, other = (bot_id(c, slug) for slug in ("ops", "cpo"))
        paid_by.save(c, auth, owner, bot, {"claude": paid_by.Pick(kind="plan", subscription_id=plan)})
        paid_by.save(c, auth, owner, other, {"claude": paid_by.Pick(kind="pool", person="ana")})
        with pytest.raises(Problem) as refused:
            MS.remove(c, store.settings, owner, plan)
        assert refused.value.status == 409
        assert {a["bot"] for a in refused.value.extra["agents"]} == {bot, other}
        MS.remove(c, store.settings, owner, plan, confirm=True)
        assert paid_by.resolve(c, bot, "claude", "sonnet") is None
        assert paid_by.resolve(c, other, "claude", "sonnet") is None


def test_new_agent_defaults_to_owners_pool_and_leaving_removes_its_providers(api):
    setup(api)
    company(api)
    plan = add(api, token="ben-test")["id"]
    key = add(api, "openai_key", "sk-acme-fake-test-key-123456", token="ben-test")["id"]
    surviving = add(api, name="Someone else's plan")["id"]
    post(api, "bots", {"slug": "new-agent", "display_name": "New agent", "operator": "ben"})
    post(api, "bots", {"slug": "no-plans", "display_name": "No plans", "operator": "cara"})
    box = machine(api)
    store = api.app.state.store
    with store.transaction() as c:
        bot = bot_id(c, "new-agent")
        defaults = paid_by.picks(c, bot)
        assert set(defaults) == {"claude"}
        assert paid_by.picks(c, bot_id(c, "no-plans")) == {}
        assert {(p["kind"], p["person"]) for p in defaults.values()} == {("pool", "human:ben")}
        coworker = bot_id(c, "ops")
        secret(c, "departing-key", "OPENAI_API_KEY", "human:ben")
        c.execute("UPDATE model_subscriptions SET credential_id='departing-key' WHERE id=?", (key,))
        c.execute(
            "INSERT INTO credential_grants(id,credential_id,subject,granted_by,created_at) "
            "VALUES(?, 'departing-key', ?, 'human:ben', ?)",
            (H.new_id(), "bot:" + coworker, H.now()),
        )
        paid_by.save(
            c,
            api.app.state.auth,
            Identity("human:ana", "owner"),
            coworker,
            {"codex": paid_by.Pick(kind="key", subscription_id=key)},
        )
        c.execute(
            "INSERT INTO model_logins(id,runner_id,runtime,state,created_at,updated_at,expires_at,requested_by,kind) "
            "VALUES('ongoing',?,'claude','finishing',?,?,?,'human:ana','connect')",
            (box["runner_id"], H.now(), H.now(), H.shift(H.now(), minutes=10)),
        )
        c.execute(
            "INSERT INTO subscription_connects(login_id,kind,subscription_id) VALUES('ongoing','claude_token',?)",
            (plan,),
        )
    post(api, "humans/ben", {"left": True})
    with store.read() as c:
        assert MS.row(c, plan) is None and MS.row(c, key) is None
        assert MS.row(c, surviving) is not None
        assert not c.execute("SELECT 1 FROM credentials WHERE id='departing-key'").fetchone()
        assert paid_by.picks(c, bot) == paid_by.picks(c, coworker) == {}
        assert c.execute("SELECT state FROM model_logins WHERE id='ongoing'").fetchone()[0] == "canceled"
        assert not c.execute("SELECT 1 FROM subscription_connects WHERE login_id='ongoing'").fetchone()
        assert {
            row[0] for row in c.execute("SELECT target FROM events WHERE action='agent_subscription.owner_left'")
        } == {
            bot,
            coworker,
        }


def test_removing_an_exact_choice_restarts_only_that_agents_turn_and_lists_the_loss_for_admins(api):
    setup(api)
    company(api)
    for bot in ("ops", "cpo"):
        on(api, bot, "claude", "claude-sonnet-5-5")
    box = machine(api, signed_in=True)
    assign(api, box, "cpo")
    report(api, box, ["ops", "cpo"])
    sid = add(api, token="cara-test")["id"]
    store = api.app.state.store
    with store.transaction() as c:
        bot = bot_id(c, "ops")
        paid_by.save(
            c,
            api.app.state.auth,
            Identity("human:ana", "owner"),
            bot,
            {"claude": paid_by.Pick(kind="plan", subscription_id=sid)},
        )
    post(api, "chat/ops", {"text": "Summarize the account."})
    post(api, "chat/cpo", {"text": "List the open questions."})
    picked = claim(api, box, "ops")
    unaffected = claim(api, box, "cpo")
    assert picked and unaffected
    path = f"/api/v2/model-subscriptions/{sid}"
    response = api.delete(path, headers=headers("cara-test"))
    assert response.status_code == 409 and response.json()["error"]["running"] == 1
    response = api.delete(path, headers=headers("cara-test"), params={"confirm": True})
    assert response.status_code == 200 and response.json()["stopped"] == 1
    assert post(api, f"attempts/{picked['id']}/renew", {}, box["token"])["stop"]
    assert not post(api, f"attempts/{unaffected['id']}/renew", {}, box["token"]).get("stop")

    def lost(token):
        return [check for check in get(api, "health", token)["checks"] if check["id"] == "paid_by_unset"]

    assert [item["bot"] for item in lost("ben-test")[0]["items"]] == [bot]
    assert not lost("cara-test")
    with store.transaction() as c:
        owner = Identity("human:ana", "owner")
        paid_by.save(c, api.app.state.auth, owner, bot, {"claude": paid_by.Pick(kind="pool", person="ana")})
        paid_by.save(c, api.app.state.auth, owner, bot, {"claude": None})
    assert not lost("ben-test")


def report(api, computer, bots, *, modern=True, codex=False, signed_in=True):
    caps = ["model_subscriptions_v1", "task_lanes_v2"]
    if modern:
        caps.append(paid_by.CAPABILITY)
    post(
        api,
        "runners/heartbeat",
        {
            "version": "test" if modern else "0.6.0",
            "platform": "test",
            "capabilities": caps,
            "readiness": {
                "schema_version": 1,
                "runtimes": {
                    "claude": {"installed": True, "authenticated": "ready" if signed_in else "missing"},
                    **({"codex": {"installed": True, "authenticated": "ready"}} if codex else {}),
                },
                "bots": {bot: {"runtime": "claude", "ready": True, "sign_in": "ready"} for bot in bots},
            },
        },
        token=computer["token"],
    )


def choose(api, bot, pick, token="ana-test", expected=200):
    return put(api, f"bots/{bot}/subscriptions", {"subscriptions": {"claude": pick}}, token, expected)


def test_claim_binds_each_agents_credential_and_keeps_it_out_of_receipts(api):
    setup(api)
    company(api)
    first = add(api, secret="sk-ant-oat01-first-acme-provider-secret")["id"]
    second = add(api, secret="sk-ant-oat01-second-acme-provider-secret")["id"]
    box = machine(api)
    assign(api, box, "cpo")
    for bot, sid in (("ops", first), ("cpo", second)):
        on(api, bot, "claude", "claude-sonnet-5-5")
        choose(api, bot, {"kind": "plan", "subscription_id": sid})
        post(api, f"chat/{bot}", {"text": "Check the provider."})
    report(api, box, ["ops", "cpo"])
    assert [r for r in get(api, "computer-subscriptions")["assignments"] if r["runtime"] == "claude"] == [
        {
            "runner_id": box["runner_id"],
            "runtime": "claude",
            "mixed": True,
            "subscription_id": "",
            "person": "",
            "set": None,
        }
    ]
    key = "paid-by-test-claim"
    first_turn = claim(api, box, "ops", key=key)
    second_turn = claim(api, box, "cpo")
    assert first_turn["attempt_credential"]["id"] == first
    assert second_turn["attempt_credential"]["id"] == second
    assert first_turn["attempt_credential"]["value"] != second_turn["attempt_credential"]["value"]
    assert first_turn["attempt_credential_required"] is True
    assert first_turn["config"]["fallback"] == {"off": True} and not first_turn["gateway"]
    assert not get(api, "credential-runtime", first_turn["token"]).get("subscriptions")
    choose(api, "ops", {"kind": "plan", "subscription_id": second})
    assert claim(api, box, "ops", key=key)["attempt_credential"]["id"] == first
    assert not post(api, f"attempts/{first_turn['id']}/renew", {}, box["token"]).get("stop")
    with api.app.state.store.read() as c:
        receipt = c.execute("SELECT * FROM idempotency WHERE key=?", (key,)).fetchone()
        assert receipt and "acme-provider-secret" not in str(dict(receipt))
    refused = put(api, "computer-subscriptions", {}, expected=410)
    assert "/api/v2/bots/{bot}/subscriptions" in refused["error"]["detail"]
    assert choose(api, "ops", None, token=first_turn["token"], expected=403)


@pytest.mark.parametrize("mismatch", [False, True])
def test_old_runner_admits_only_turns_that_match_its_current_payer(api, mismatch):
    from backend.readiness import can_run
    from backend.start_places import summaries

    setup(api)
    company(api)
    first = add(api)["id"]
    second = add(api, secret="sk-ant-oat01-acme-provider-other-secret")["id"] if mismatch else first
    box = machine(api, signed_in=True)
    assign(api, box, "cpo")
    report(api, box, ["ops", "cpo"], modern=False)
    with api.app.state.store.transaction() as c:
        MS._set(c, box["runner_id"], "claude", first, "human:ana")
        model = providers.load(c)["model"]
    choose(api, "ops", {"kind": "plan", "subscription_id": first})
    choose(api, "cpo", {"kind": "plan", "subscription_id": second})
    for bot in ("ops", "cpo"):
        on(api, bot, "claude", model)
        post(api, f"chat/{bot}", {"text": "Check the provider."})
    with api.app.state.store.read() as c:
        assert can_run(c, bot_id(c, "ops"), "claude")["can_run"] is True
        readiness = can_run(c, bot_id(c, "cpo"), "claude")
        if mismatch:
            assert readiness["problem"] == "Update Test Mac"
            counts = summaries(c, [box["runner_id"]], api.app.state.store.settings)
            [wait] = counts[box["runner_id"]]["waits"]
            assert wait["reason"] == "a runner update" and wait["count"] == 1
        else:
            assert readiness["can_run"] is True

    cpo = claim(api, box, "cpo")
    if mismatch:
        assert cpo is None
    else:
        assert cpo and cpo["subscriptions"][0]["id"] == first
    turn = claim(api, box, "ops")
    assert turn and turn["credential_vault"] and "attempt_credential" not in turn
    assert "attempt_credential_required" not in turn
    assert turn["config"]["fallback"] == {"off": True} and not turn["gateway"]
    assert turn["subscriptions"][0]["source"] == "computer"
    [sent] = get(api, "credential-runtime", turn["token"])["subscriptions"]
    assert sent["id"] == first and sent["value"] == TOKEN
    post(api, f"attempts/{turn['id']}/started", {"thread_id": "legacy-payer"}, box["token"])

    if mismatch:
        report(api, box, ["ops", "cpo"])
        assert claim(api, box, "cpo")["attempt_credential"]["id"] == second


def test_a_plan_at_its_usage_limit_is_named_in_the_chat_with_its_reset_and_switch_model(api):
    """#3967: the chat read "Waiting for the agent's Paid by" while the agent's plan was at its usage limit. It names
    the plan and its reset, with Switch model, and an agent reading the status gets the code too."""
    from backend import login_holds, queue_refusals

    setup(api)
    company(api)
    first = add(api, name="Antigravity")["id"]
    on(api, "ops", "claude", "claude-sonnet-5-5")
    box = machine(api, signed_in=True)
    report(api, box, ["ops"])
    choose(api, "ops", {"kind": "plan", "subscription_id": first})
    soon = (datetime.now(timezone.utc) + timedelta(hours=2)).replace(second=0, microsecond=0)
    with api.app.state.store.transaction() as c:
        held = login_holds.record(
            c, "", login_holds.subscription_login(first), "claude", H.now(), reset=soon.isoformat()
        )
    post(api, "chat/ops", {"text": "Check the plan."})
    assert claim(api, box, "ops") is None
    store = api.app.state.store
    with store.transaction() as c:
        queue_refusals.observe(c, store.settings)
        assert queue_refusals.state(c, "ops")["reason"] == "payer_wait"
        root = c.execute(
            "SELECT coalesce(t.root_id,t.id) FROM jobs j JOIN messages m ON m.id=j.message_id "
            "JOIN conversations t ON t.id=m.conversation_id WHERE j.bot_id='ops' AND j.state='queued'"
        ).fetchone()[0]
    [row] = get(api, f"threads/{root}/bot-status")["bots"]
    assert row["state"] == "cant_reply" and row["code"] == "payer_wait"
    assert row["detail"] == f"It hit its Antigravity usage limit (resets {MS._when(held['until'])})"
    assert row["fix"] == {"label": "Switch model", "href": "#/bot/ops/model"} and datetime.fromisoformat(
        row["until"]
    ) == datetime.fromisoformat(held["until"].replace("Z", "+00:00"))
    # AC-9: an agent reading its own status (tico bot show) gets the same words, the code and the fix.
    shown = get(api, "bots/ops")["wait"]
    assert (shown["detail"], shown["code"], shown["fix"]) == (row["detail"], "payer_wait", row["fix"])
    # AC-1 on Health: the stuck agent's row names the plan and its reset too.
    with store.transaction() as c:
        c.execute("UPDATE jobs SET created_at=? WHERE bot_id='ops'", (H.shift(H.now(), minutes=-20),))
    [stuck] = [r for r in get(api, "health")["stuck"] if r["bot"] == "ops"]
    assert stuck["why"] == row["detail"]
    # AC-2: switching to another plan starts the waiting message on it at the next claim.
    second = add(api, name="Second plan", secret="sk-ant-oat01-second-acme-provider-secret")["id"]
    choose(api, "ops", {"kind": "plan", "subscription_id": second})
    turn = claim(api, box, "ops")
    assert turn["attempt_credential"]["id"] == second
    assert "Check the plan." in str(turn)


def test_a_refusal_from_work_the_viewer_cannot_read_says_only_its_code_in_their_chat(api, monkeypatch):
    """#3967 review: the chat's wait reads the bot's oldest refused job, which can be another person's private chat.
    Its Paid by plan and where its session is saved are said only to someone who reads that work."""
    from backend import queue_refusals

    setup(api)
    company(api)
    on(api, "ops", "claude", "claude-sonnet-5-5")
    box = machine(api, signed_in=True)
    report(api, box, ["ops"])
    post(api, "chat/ops", {"text": "Ana's private question."})
    post(api, "chat/ops", {"text": "Ben's question."}, "ben-test")
    store = api.app.state.store
    with store.transaction() as c:
        jobs = c.execute(
            "SELECT j.id, j.message_id, m.sender_id, coalesce(t.root_id,t.id) AS root FROM jobs j JOIN messages m "
            "ON m.id=j.message_id JOIN conversations t ON t.id=m.conversation_id WHERE j.bot_id='ops'"
        ).fetchall()
    ben = next(j for j in jobs if j["sender_id"] == "human:ben")
    ana = next(j for j in jobs if j["sender_id"] == "human:ana")
    until = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    refusal = {"reason": "payer_wait", "runner_id": box["runner_id"], "job": ana["id"]}
    refusal["payer"] = {"plan": "Ana's own plan", "until": until}
    monkeypatch.setattr(queue_refusals, "states", lambda c, bots: {"ops": refusal})
    [his] = get(api, f"threads/{ben['root']}/bot-status", "ben-test")["bots"]
    assert his["code"] == "payer_wait" and "Ana's own plan" not in his["detail"]
    [hers] = get(api, f"threads/{ana['root']}/bot-status")["bots"]
    assert "Ana's own plan" in hers["detail"]
    # Review 2: inside a root its reader reads, the refused message itself can still be restricted (a sub-thread or a
    # message about work the reader may not see). The plan follows that message's own check, not the root's.
    from backend import task_privacy

    readable = task_privacy.message_readable
    monkeypatch.setattr(
        task_privacy,
        "message_readable",
        lambda c, actor, message, current=False: (
            message.get("id") != ana["message_id"] and readable(c, actor, message, current)
        ),
    )
    [hidden] = get(api, f"threads/{ana['root']}/bot-status")["bots"]
    assert hidden["code"] == "payer_wait" and "Ana's own plan" not in hidden["detail"]


def test_pool_wait_is_visible_in_health_and_rechecks_without_a_gateway_fallback(api):
    from backend.tests.helpers.check_models import finish

    setup(api)
    company(api)
    first = add(api)["id"]
    on(api, "ops", "claude", "claude-sonnet-5-5")
    box = machine(api, signed_in=True)
    report(api, box, ["ops"])
    choose(api, "ops", {"kind": "pool", "person": "ana"})
    with api.app.state.store.transaction() as c:
        soon = datetime.now(timezone.utc) + timedelta(hours=2)
        reading(c, first, 99.5, soon)
    post(api, "chat/ops", {"text": "Check the pool."})
    assert claim(api, box, "ops") is None
    health = get(api, "health")
    wait = next(check for check in health["checks"] if check["id"] == "paid_by_wait")
    assert any("next reset" in item["text"] and "admin" in item["text"] for item in wait["items"])
    detail = get(api, "bots/ops/subscriptions?last_turn=true")
    assert detail["can_edit"]
    [blocked] = detail["last_turn"]["waits"]
    assert "next reset" in blocked["reason"] and "admin" in blocked["fixer"]
    assert datetime.fromisoformat(blocked["until"]) == soon
    assert get(api, "bots/ops/subscriptions?last_turn=true", "ben-test")["last_turn"] is None
    with api.app.state.store.transaction() as c:
        reading(c, first, 99.49, soon)
    turn = claim(api, box, "ops")
    assert turn["attempt_credential"]["id"] == first
    finish(api, box, turn, {"runtime": "claude", "model": "claude-sonnet-5-5", "billing": "subscription"})
    post(api, "chat/ops", {"text": "Lease another turn without starting it."})
    unstarted = claim(api, box, "ops")
    assert unstarted["attempt_credential"]["id"] == first
    post(api, "bots/ops/stop", {"run_id": unstarted["id"]})
    refused = post(api, f"attempts/{unstarted['id']}/started", {"thread_id": "stopped"}, box["token"], expected=409)
    assert refused["error"]["code"] == "start_wait"
    post(
        api, f"attempts/{unstarted['id']}/complete", {"outcome": "interrupted", "text": "", "last_seq": 0}, box["token"]
    )
    with api.app.state.store.read() as c:
        assert c.execute("SELECT state FROM jobs WHERE id=?", (unstarted["job_id"],)).fetchone()[0] == "canceled"
        assert c.execute("SELECT settled_at FROM attempts WHERE id=?", (unstarted["id"],)).fetchone()[0]
    put(api, "bots/ops/subscriptions", {"subscriptions": {"claude": None}})
    detail = get(api, "bots/ops/subscriptions?last_turn=true")
    label = next(s["name"] for s in get(api, "model-subscriptions")["subscriptions"] if s["id"] == first)
    assert detail["last_turn"]["payers"] == [label]
    assert not detail["last_turn"]["waits"]
    assert detail["last_turn"]["at"] and not detail["subscriptions"]
    assert get(api, "bots/ops/subscriptions?last_turn=true", "ben-test")["last_turn"] is None


@pytest.mark.parametrize("legacy", [False, True])
def test_plan_live_turn_limit_across_computers_rotates_the_pool_and_waits_on_exact_picks(api, legacy):
    from backend import views
    from backend.tests.helpers.shared_bots import revision

    setup(api)
    company(api)
    first = add(api, name="First plan")["id"]
    spare = add(api, name="Spare plan")["id"]
    post(api, f"model-subscriptions/{first}", {"max_live_turns": 1})
    store = api.app.state.store
    with store.read() as c:
        model = providers.load(c)["model"]
    boxes = {}
    for bot in ("ops", "cpo", "finance"):
        box = boxes[bot] = machine(api, bot=bot, signed_in=bot != "finance")
        if bot == "finance":
            report(api, box, [bot], signed_in=False)
        elif legacy:
            report(api, box, [bot], modern=False)
        on(api, bot, "claude", model)
        choose(
            api, bot, {"kind": "pool", "person": "ana"} if bot == "cpo" else {"kind": "plan", "subscription_id": first}
        )
        post(api, f"chat/{bot}", {"text": "Check the provider."})
    with store.transaction() as c:
        now = datetime.now(timezone.utc)
        reading(c, first, 40, now + timedelta(hours=1))
        reading(c, spare, 40, now + timedelta(hours=2))
        if legacy:
            MS._set(c, boxes["ops"]["runner_id"], "claude", first, "human:ana")
            MS._set(c, boxes["cpo"]["runner_id"], "claude", first, "human:ana", "human:ana")

    ops = boxes["ops"]
    turn = claim(api, ops, "ops")
    assert turn["subscriptions"][0]["id"] == first
    if legacy:
        assert turn["subscriptions"][0]["source"] == "computer"
        assert get(api, "credential-runtime", turn["token"])["subscriptions"][0]["id"] == first

    finance = boxes["finance"]
    assert claim(api, finance, "finance") is None
    last_turn = "bots/finance/subscriptions?last_turn=true"
    [wait] = get(api, last_turn)["last_turn"]["waits"]
    assert wait["reason"] == "First plan is running 1 turn; waits for one to finish"

    cpo = boxes["cpo"]
    pooled = claim(api, cpo, "cpo")
    if legacy:
        assert pooled["subscriptions"][0]["id"] == first
        assert pooled["subscriptions"][0]["source"] == "computer"
        assert get(api, "credential-runtime", pooled["token"])["subscriptions"][0]["id"] == first
    else:
        assert pooled["attempt_credential"]["id"] == spare
        changed = post(
            api, "bots/finance/model", {"model": "claude-opus-5-5", "expected_revision": revision(api, "finance")}
        )
        assert changed["readiness"]["can_run"] is True
        [entry] = get(api, "runners/assignments", finance["token"])
        assert entry["subscriptions"] == {"claude": "claude_token"}
        tools = get(api, "bots/finance/tools")["tools"]
        assert next(tool for tool in tools if tool["id"] == "model")["status"] == "ready"
        with store.read() as c:
            assert views.machine(c, bot_id(c, "finance"))["ready"]
        with store.transaction() as c:
            cid = MS.row(c, first)["credential_id"]
            sealed = c.execute("SELECT ciphertext FROM credentials WHERE id=?", (cid,)).fetchone()[0]
            c.execute("UPDATE credentials SET ciphertext=X'FF' WHERE id=?", (cid,))
        [wait] = get(api, last_turn)["last_turn"]["waits"]
        assert wait["reason"] == MS.PAYER_UNAVAILABLE
        with store.transaction() as c:
            c.execute("UPDATE credentials SET ciphertext=? WHERE id=?", (sealed, cid))

    for box, attempt in ((ops, turn), (cpo, pooled)):
        post(api, f"attempts/{attempt['id']}/started", {"thread_id": "first-plan"}, box["token"])
        post(
            api,
            f"attempts/{attempt['id']}/complete",
            {"outcome": "completed", "last_seq": 0, "text": "Done."},
            box["token"],
        )
        if legacy and box == ops:
            assert claim(api, finance, "finance") is None
    assert claim(api, finance, "finance")["subscriptions"][0]["id"] == first


def test_paid_by_catalog_and_agent_report_the_same_assignment_rights_as_writes(api):
    setup(api)
    own = add(api, token="cara-test")["id"]
    other = add(api)["id"]
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_config SET owner_id='cara' WHERE bot='ops'")
    assert get(api, "bots/ops/subscriptions", "cara-test")["can_edit"]
    catalog = get(api, "model-subscriptions", "cara-test")
    assert {s["id"]: s["can_assign"] for s in catalog["subscriptions"]} == {own: True, other: False}
    assert all(s["can_assign"] for s in get(api, "model-subscriptions", "ben-test")["subscriptions"])


def test_legacy_pool_keeps_its_usable_binding_and_rotates_with_scoped_reads(api):
    from backend import bot_settings, login_holds
    from backend.execution import fallback_choice, limit_lifted

    setup(api)
    company(api)
    current, soon, later = [add(api, name=name)["id"] for name in ("Current", "Soon", "Later")]
    box = machine(api, signed_in=True)
    report(api, box, ["ops"], modern=False, codex=True)
    on(api, "ops", "claude", "claude-sonnet-5-5")
    choose(api, "ops", {"kind": "pool", "person": "ana"})
    job = post(api, "chat/ops", {"text": "Check the legacy pool."})["id"]
    store, execution = api.app.state.store, api.app.state.execution
    who = Identity("runner:" + box["runner_id"], "runner", runner_id=box["runner_id"])
    with store.transaction() as c:
        MS._set(c, box["runner_id"], "claude", current, "human:ana", "human:ana")
        now = datetime.now(timezone.utc)
        for hours, sid in enumerate((soon, later, current), 1):
            reading(c, sid, 40, now + timedelta(hours=hours))
        runner_row = execution.runner(c, who)
        config = {"runtime": "claude", "model": "claude-sonnet-5-5"}
        assert paid_by.resolve(c, "ops", **config).subscription["id"] == soon
        assert paid_by.for_runner(c, runner_row, "ops", config).subscription["id"] == current
        c.execute("UPDATE model_subscriptions SET status='needs_reconnect' WHERE id=?", (current,))
        traces = []
        c.set_trace_callback(traces.append)
        try:
            assert execution.candidate(c, who, Claim(), runner_row)["id"] == job
        finally:
            c.set_trace_callback(None)
        assert sum("AS payer_usage FROM model_subscriptions" in query for query in traces) == 1
        assert not any("AS granted_at FROM computer_subscriptions" in query for query in traces)
    turn = claim(api, box, "ops")
    assert turn["subscriptions"][0]["id"] == soon
    assert get(api, "credential-runtime", turn["token"])["subscriptions"][0]["id"] == soon
    with store.transaction() as c:
        bot_settings.update(c, "ops", {"fallback": {"harness": "codex", "model": "gpt-5.5"}})
        now = H.now()
        for sid in (soon, later):
            login_holds.record(c, "", login_holds.subscription_login(sid), "claude", now, reset=H.shift(now, hours=2))
        config = bot_settings.read(c, "ops")
        assert fallback_choice(c, store.settings, box["runner_id"], "ops", config) == ("", "codex")
        assert limit_lifted(c, store.settings, "ops", turn["id"], now) is None


def test_a_fallback_saved_on_retired_muse_code_leaves_the_company_fallbacks(api):
    """A bot whose named fallback is Muse Code, which no computer runs, falls back as one that names none: on the
    company's next provider signed in here (Codex), never waiting on Muse."""
    from backend import bot_settings, harnesses, login_holds
    from backend.execution import fallback_choice

    setup(api)
    company(api)
    plan = add(api)["id"]
    box = machine(api, signed_in=True)
    report(api, box, ["ops"], codex=True)
    on(api, "ops", "claude", "claude-sonnet-5-5")
    choose(api, "ops", {"kind": "plan", "subscription_id": plan})
    saved = {"harness": "musecode", "model": "muse-spark-1.3"}
    assert harnesses.normalize_fallback(saved) is None
    store = api.app.state.store
    with store.transaction() as c:
        bot_settings.update(c, "ops", {"fallback": saved})
        now = H.now()
        login_holds.record(c, "", login_holds.subscription_login(plan), "claude", now, reset=H.shift(now, hours=2))
        config = bot_settings.read(c, "ops")
        assert fallback_choice(c, store.settings, box["runner_id"], "ops", config) == ("", "codex")


def test_pool_uses_next_readable_plan_and_health_reports_only_an_exhausted_pool(api):
    setup(api)
    company(api)
    first = add(api, name="First")["id"]
    next_plan = add(api, name="Next")["id"]
    box = machine(api)
    report(api, box, ["ops"])
    on(api, "ops", "claude", "claude-sonnet-5-5")
    choose(api, "ops", {"kind": "pool", "person": "ana"})
    post(api, "chat/ops", {"text": "Find a readable credential."})
    store = api.app.state.store
    with store.transaction() as c:
        now = datetime.now(timezone.utc)
        first_credential, next_credential = (MS.row(c, sid)["credential_id"] for sid in (first, next_plan))
        for hours, sid in enumerate((first, next_plan), 1):
            reading(c, sid, 40, now + timedelta(hours=hours))
        saved = c.execute("SELECT ciphertext FROM credentials WHERE id=?", (next_credential,)).fetchone()[0]
        c.execute("UPDATE credentials SET ciphertext=X'FF' WHERE id IN (?,?)", (first_credential, next_credential))
    assert claim(api, box, "ops") is None
    wait = next(check for check in get(api, "health")["checks"] if check["id"] == "paid_by_wait")
    assert any(MS.PAYER_UNAVAILABLE in item["text"] for item in wait["items"])
    with store.transaction() as c:
        c.execute("UPDATE credentials SET ciphertext=? WHERE id=?", (saved, next_credential))
    assert not any(check["id"] == "paid_by_wait" for check in get(api, "health")["checks"])
    assert claim(api, box, "ops")["attempt_credential"]["id"] == next_plan


@pytest.mark.parametrize("modern", [False, True])
def test_unset_tool_does_not_fall_back_to_a_paid_tool(api, modern):
    from backend import bot_settings

    setup(api)
    company(api, enabled=["anthropic", "openai"])
    key = add(api, "openai_key", "sk-acme-fake-test-key-123456")["id"]
    box = machine(api, signed_in=True)
    report(api, box, ["ops"], modern=modern, codex=True)
    on(api, "ops", "claude", "claude-sonnet-5-5")
    put(api, "bots/ops/subscriptions", {"subscriptions": {"codex": {"kind": "key", "subscription_id": key}}})
    with api.app.state.store.transaction() as c:
        bot_settings.update(c, "ops", {"fallback": {"harness": "codex", "model": "gpt-5.5"}})
    post(api, "chat/ops", {"text": "Run the unset Claude tool."})
    config = claim(api, box, "ops")["config"]
    assert config["runtime"] == "claude"
    assert config["blocked_fallback_runtimes"] == ["codex"]
    assert config.get("fallback", {}).get("harness") != "codex"
    if not modern:
        assert config["fallback"] == {"off": True}


def test_saved_fallback_session_waits_when_its_tool_gets_a_paid_by(api, monkeypatch):
    from backend.tests.helpers.login_holds import at, events
    from backend.tests.helpers.model_subscriptions import pick

    setup(api)
    company(api, enabled=["anthropic", "openai"])
    key = add(api, "openai_key", "sk-acme-fake-test-key-123456")["id"]
    at(monkeypatch, "2026-10-19T01:46:47.000000Z")
    box = machine(api, signed_in=True, caps=(paid_by.CAPABILITY, "source_continue_v1", "capacity_continue_v1"))
    on(api, "ops", "claude", "claude-sonnet-5-5")
    post(api, "chat/ops", {"text": "Finish the saved work."})
    first = claim(api, box, "ops")
    post(api, f"attempts/{first['id']}/started", {"thread_id": "primary-thread"}, box["token"])
    saved = {
        "thread_id": "fallback-thread",
        "runtime": "codex",
        "harness": "codex",
        "model": "gpt-5.5",
        "reasoning_effort": "",
        "profile": "",
        "epoch": None,
    }
    seq = events(api, box, first, [("tool", "Read"), ("error", "Usage limit; resets at 2026-10-19T07:00:00Z")])
    post(
        api,
        f"attempts/{first['id']}/complete",
        {"outcome": "failed", "limited": True, "fallback": "codex", "source_continuation": saved, "last_seq": seq},
        box["token"],
    )
    pick(api, "ops", "codex", key, kind="key")
    at(monkeypatch, "2026-10-19T07:01:00.000000Z", api)
    assert claim(api, box, "ops") is None
    wait = next(check for check in get(api, "health")["checks"] if check["id"] == "paid_by_wait")
    assert [item["bot"] for item in wait["items"]] == ["ops"]

    pick(api, "ops", "codex")
    again = claim(api, box, "ops")
    assert again["job_id"] == first["job_id"] and again["source_continuation"] == saved


def test_moving_preserves_payers(api):
    setup(api)
    owner_plan = add(api)["id"]
    member_key = add(api, "openai_key", "sk-acme-fake-test-key-654321", token="cara-test")["id"]
    machine(api)
    other = runner(api, operator="ben", label="Other Mac")
    with api.app.state.store.transaction() as c:
        bot = bot_id(c, "ops")
        c.execute("UPDATE bot_config SET owner_id='cara',created_by='human:cara' WHERE bot=?", (bot,))
        c.execute("UPDATE runners SET accepts_member_bots=1 WHERE id=?", (other["runner_id"],))
    choose(api, "ops", {"kind": "plan", "subscription_id": owner_plan})
    put(
        api,
        "bots/ops/subscriptions",
        {
            "subscriptions": {
                "codex": {"kind": "key", "subscription_id": member_key},
            }
        },
        "cara-test",
    )
    assert assign(api, other, "ops", generation=1, operator="cara-test")["runner_id"] == other["runner_id"]
    with api.app.state.store.read() as c:
        assert {tool: pick["subscription_id"] for tool, pick in paid_by.picks(c, bot).items()} == {
            "claude": owner_plan,
            "codex": member_key,
        }


@pytest.mark.parametrize(("automatic", "runner_owner"), [(False, "cara"), (True, "cara"), (True, "ana")])
def test_first_placement_by_comanager_keeps_default_pool(api, automatic, runner_owner):
    from backend import placement

    setup(api)
    add(api)
    box = runner(api, operator=runner_owner)
    store = api.app.state.store
    with store.transaction() as c:
        c.execute(
            "UPDATE bot_config SET owner_id='ana',created_by='human:cara',bot_owners=? WHERE bot='ops'",
            (encode(["cara"]),),
        )
        paid_by.seed_owner_pool(c, "ops", "ana", "human:ana", H.now())
        if automatic:
            c.execute("UPDATE bots SET state='active' WHERE id='ops'")
            placed = placement.auto_place(c, api.app.state.execution, "ops", Identity("human:cara", "human"))
            assert placed["runner_id"] == box["runner_id"]
    if not automatic:
        assert assign(api, box, "ops", operator="cara-test")["runner_id"] == box["runner_id"]
    with store.read() as c:
        assert paid_by.picks(c, "ops")["claude"]["person"] == "human:ana"


@pytest.mark.parametrize(
    ("kind", "runner_owner"), [("pool", "ben"), ("plan", "ben"), ("key", "ben"), ("key", "ana"), ("plan", "cara")]
)
def test_placement_sweep_preserves_foreign_picks_on_other_computers(api, kind, runner_owner):
    from backend import placement
    from backend.tests.helpers.model_subscriptions import pick

    setup(api)
    tool = "codex" if kind == "key" else "claude"
    sid = add(api, "openai_key", "sk-acme-fake-test-key-654321")["id"] if kind == "key" else add(api)["id"]
    box = runner(api, operator=runner_owner)
    store = api.app.state.store
    with store.transaction() as c:
        c.execute("UPDATE bot_config SET owner_id='cara',created_by='human:cara' WHERE bot='ops'")
        c.execute("UPDATE runners SET accepts_member_bots=1 WHERE id=?", (box["runner_id"],))
    if kind == "pool":
        pick(api, "ops", tool, person="ana")
    else:
        pick(api, "ops", tool, sid, kind=kind)
    with store.transaction() as c:
        c.execute("UPDATE bots SET state='active' WHERE id='ops'")
        placed = dict(placement.sweep(c, api.app.state.execution))["ops"]
        assert placed["runner_id"] == box["runner_id"]
        choice = paid_by.picks(c, "ops")[tool]
        assert choice["kind"] == kind and choice["person"] == "human:ana"
        assert choice["subscription_id"] == ("" if kind == "pool" else sid)


def test_placement_sweep_keeps_the_owners_pool_on_a_third_party_computer(api):
    from backend import placement

    setup(api)
    box = runner(api, operator="ben")
    store = api.app.state.store
    with store.transaction() as c:
        c.execute("UPDATE bot_config SET owner_id='cara',created_by='human:cara' WHERE bot='ops'")
        c.execute("UPDATE runners SET accepts_member_bots=1 WHERE id=?", (box["runner_id"],))
        c.execute(
            "INSERT INTO agent_subscriptions(bot,runtime,kind,person,set_by,updated_at) "
            "VALUES('ops','claude','pool','human:cara','human:cara','2026-11-22T00:00:00Z')"
        )
        c.execute("UPDATE bots SET state='active' WHERE id='ops'")
        assert dict(placement.sweep(c, api.app.state.execution))["ops"]["runner_id"] == box["runner_id"]
        assert paid_by.picks(c, "ops")["claude"]["person"] == "human:cara"


def test_member_restore_keeps_a_foreign_plan_when_placing_the_agent(api):
    from backend import bot_settings
    from backend.tests.helpers.shared_bots import revision

    setup(api)
    plan = add(api)["id"]
    box = machine(api, signed_in=True)
    store = api.app.state.store
    with store.transaction() as c:
        c.execute("UPDATE bot_config SET owner_id='cara' WHERE bot='ops'")
        c.execute("UPDATE runners SET accepts_member_bots=1 WHERE id=?", (box["runner_id"],))
        bot_settings.update(c, "ops", {"materialize": True})
    choose(api, "ops", {"kind": "plan", "subscription_id": plan})
    post(api, "bots/ops/archive", {"expected_revision": revision(api, "ops")})
    post(api, "bots/ops/restore", {}, "cara-test")
    with store.read() as c:
        assert paid_by.picks(c, "ops")["claude"]["subscription_id"] == plan
        assert c.execute("SELECT runner_id FROM assignments WHERE bot='ops'").fetchone()[0] == box["runner_id"]


def test_a_comanager_can_place_an_agent_on_its_seeded_pool(api):
    setup(api)
    plan = add(api)["id"]
    store = api.app.state.store
    with store.transaction() as c:
        c.execute("UPDATE bot_config SET bot_owners=? WHERE bot='ops'", (encode(["cara"]),))
        paid_by.seed_owner_pool(c, "ops", "ana", "human:ana", H.now())
    box = runner(api)
    assign(api, box, "ops", operator="cara-test")
    with store.read() as c:
        assert paid_by.resolve(c, "ops", "claude", "").subscription["id"] == plan


@pytest.mark.parametrize("lost", ["cutover", "provider", "computer_binding"])
def test_lost_lease_payer_returns_the_job_without_a_failed_start(api, lost):
    from backend.execution import failed_starts

    setup(api)
    company(api)
    sid = add(api)["id"]
    on(api, "ops", "claude", "claude-sonnet-5-5")
    box = machine(api, signed_in=True)
    store = api.app.state.store
    report(api, box, ["ops"], modern=lost != "computer_binding")
    if lost == "computer_binding":
        with store.transaction() as c:
            MS._set(c, box["runner_id"], "claude", sid, "human:ana")
    choose(api, "ops", {"kind": "plan", "subscription_id": sid})
    post(api, "chat/ops", {"text": "Check the provider."})
    turn = claim(api, box, "ops", key="payer-lost")
    assert turn
    with store.transaction() as c:
        if lost == "provider":
            c.execute("UPDATE model_subscriptions SET status='needs_reconnect' WHERE id=?", (sid,))
        elif lost == "computer_binding":
            c.execute("DELETE FROM computer_subscriptions WHERE runner_id=?", (box["runner_id"],))
        else:
            c.execute("UPDATE attempt_subscriptions SET delivery='agent' WHERE attempt_id=?", (turn["id"],))
    if lost == "provider":
        assert claim(api, box, "ops", key="payer-lost") is None
    else:
        report(api, box, ["ops"], modern=False)
        response = api.get("/api/v2/credential-runtime", headers=headers(turn["token"]))
        assert response.status_code == 409 and response.json()["error"] == "payer_wait"
    with store.read() as c:
        assert c.execute("SELECT state FROM jobs WHERE id=?", (turn["job_id"],)).fetchone()[0] == "queued"
        assert failed_starts(c, turn["job_id"]) == 0
    assert claim(api, box, "ops") is None
    choose(api, "ops", None)
    retry = claim(api, box, "ops")
    assert retry["job_id"] == turn["job_id"] and not retry.get("subscriptions")


def test_pool_prefers_measured_plan_and_uses_the_latest_reading(api):
    setup(api)
    newer = add(api, name="Measured")["id"]
    unknown = add(api, name="Unmeasured")["id"]
    choose(api, "ops", {"kind": "pool", "person": "ana"})
    end = datetime.now(timezone.utc) + timedelta(days=3)
    with api.app.state.store.transaction() as c:
        bot = bot_id(c, "ops")
        reading(c, newer, 99.5, end)
        assert paid_by.resolve(c, bot, "claude", "").subscription["id"] == unknown
        key = refresh.plan_key(newer)
        meta = H._json(c.execute("SELECT value FROM registry_metadata WHERE key=?", (key,)).fetchone()[0], {})
        meta["turn_weekly"] = {**meta["reading"], "reported_at": H.shift(H.now(), seconds=1), "used_percent": 55}
        c.execute("UPDATE registry_metadata SET value=? WHERE key=?", (encode(meta), key))
        assert paid_by.resolve(c, bot, "claude", "").subscription["id"] == newer


def test_claim_batches_payer_and_refresh_park_rows_across_queued_agents(api):
    setup(api)
    company(api)
    plan = add(api, "claude_login", full())["id"]
    box = machine(api)
    bots = ["ops", "cpo", "finance"]
    jobs = {}
    for slug in bots:
        on(api, slug, "claude", "claude-sonnet-5-5")
        if slug != "ops":
            assign(api, box, slug)
        choose(api, slug, {"kind": "pool", "person": "ana"})
        jobs[slug] = post(api, f"chat/{slug}", {"text": "Check with the payer."})["id"]
    report(api, box, bots)
    store, execution = api.app.state.store, api.app.state.execution
    who = Identity("runner:" + box["runner_id"], "runner", runner_id=box["runner_id"])
    with store.transaction() as c:
        claude_login._put_lease(c, plan, lease_id="refresh")
        for slug in bots[:-1]:
            c.execute(
                "INSERT INTO claude_login_parks VALUES(?,'prior-attempt',?,1,?,?)",
                (jobs[slug], plan, H.shift(H.now(), minutes=5), H.now()),
            )
        traces = []
        c.set_trace_callback(traces.append)
        try:
            runner_row = execution.runner(c, who)
            assert execution.candidate(c, who, Claim(), runner_row)["id"] == jobs["finance"]
            assert execution.candidate(c, who, Claim(), runner_row, job_id=jobs["ops"]) is None
        finally:
            c.set_trace_callback(None)
        park_reads = [q for q in traces if q.startswith("SELECT p.job_id,p.subscription_id")]
        assert len(park_reads) == 2
        assert "j.bot_id IN" in park_reads[0] and "j.id=" in park_reads[1]
        assert all("attempts CROSS JOIN" not in query for query in traces)


def test_unreadable_payer_does_not_block_the_next_job(api):
    setup(api)
    company(api)
    broken = add(api)["id"]
    ready = add(api, secret="sk-ant-oat01-working-acme-provider-secret")["id"]
    box = machine(api)
    assign(api, box, "cpo")
    for bot, sid in (("ops", broken), ("cpo", ready)):
        on(api, bot, "claude", "claude-sonnet-5-5")
        choose(api, bot, {"kind": "plan", "subscription_id": sid})
        post(api, f"chat/{bot}", {"text": "Check the provider."})
    report(api, box, ["ops", "cpo"])
    store = api.app.state.store
    with store.transaction() as c:
        c.execute("UPDATE credentials SET ciphertext=X'FF' WHERE id=?", (MS.row(c, broken)["credential_id"],))
        c.execute("UPDATE jobs SET redirect=1 WHERE bot_id='ops' AND state='queued'")
    assert claim(api, box)["attempt_credential"]["id"] == ready
    with store.read() as c:
        assert c.execute("SELECT state FROM jobs WHERE bot_id='ops'").fetchone()[0] == "queued"
        assert not c.execute("SELECT 1 FROM attempts WHERE bot_id='ops'").fetchone()


def test_check_job_uses_its_payer_even_when_the_default_waits(api):
    from backend.tests.helpers.check_models import finish, parent_turn

    setup(api)
    box, parent, original = parent_turn(api)
    company(api)
    report(api, box, ["ops"], codex=True)
    key = add(api, "openai_key", "sk-acme-fake-test-key-123456")["id"]
    put(
        api,
        "bots/ops/subscriptions",
        {
            "subscriptions": {
                "claude": {"kind": "pool", "person": "ana"},
                "codex": {"kind": "key", "subscription_id": key},
            }
        },
    )
    sub = post(
        api,
        "tasks",
        {
            "owner": "ops",
            "title": "Review the import",
            "body": "Review it.",
            "parent": parent["id"],
            "check_model": "codex",
            "check_role": "review",
        },
        original["token"],
    )
    finish(api, box, original)
    post(api, "chat/ops", {"text": "This Claude turn must wait."})
    turn = claim(api, box, "ops")
    assert turn["task"]["id"] == sub["id"]
    assert turn["config"]["runtime"] == "codex" and turn["config"]["fallback"] == {"off": True}
    assert turn["attempt_credential"]["id"] == key


@pytest.mark.parametrize("gateway", [True, False])
def test_an_unset_tool_uses_its_own_readiness(api, gateway, monkeypatch):
    from backend import gateway_connection
    from backend.tests.helpers.check_models import finish, parent_turn

    setup(api)
    box, parent, original = parent_turn(api)
    company(api, enabled=["anthropic", "openai", "tico"])
    monkeypatch.setattr(gateway_connection, "connected", lambda c, settings=None: True)
    choose(api, "ops", {"kind": "pool", "person": "ana"})
    report(api, box, ["ops"], codex=True)
    task = post(
        api,
        "tasks",
        {
            "owner": "ops",
            "title": "Check",
            "body": "Review it.",
            "parent": parent["id"],
            "check_model": "codex",
            "check_role": "review",
        },
        original["token"],
    )
    finish(api, box, original)
    if gateway:
        with api.app.state.store.transaction() as c:
            c.execute(
                "UPDATE task_check_models SET runtime='pi',model='tico-medium-1.0',harness='pi' WHERE task_id=?",
                (task["id"],),
            )
            c.execute("UPDATE registry_metadata SET value=json_set(value,'$.preset','gateway') WHERE key='providers'")
    runtime = "pi" if gateway else "codex"
    post(
        api,
        "runners/heartbeat",
        {
            "version": "test",
            "platform": "test",
            "capabilities": [paid_by.CAPABILITY, "task_lanes_v2"],
            "readiness": {
                "schema_version": 1,
                "isolated": True,
                "runtimes": {"claude": {"installed": True}, runtime: {"installed": True, "authenticated": "missing"}},
                "bots": {
                    "ops": {
                        "runtime": "claude",
                        "ready": not gateway,
                        "repository_present": True,
                        "configuration_valid": True,
                    }
                },
            },
        },
        token=box["token"],
    )
    turn = claim(api, box, "ops")
    if gateway:
        assert turn["config"]["runtime"] == "pi" and turn["task"]["id"] == task["id"]
    else:
        assert turn is None


def test_health_fills_its_limit_with_readable_payer_losses(api, monkeypatch):
    from backend import health

    store = api.app.state.store
    monkeypatch.setattr(health, "DIAGNOSTIC_LIMIT", 1)
    auth = api.app.state.auth
    monkeypatch.setattr(auth, "bot_accesses", lambda c, who, bots: {b: {"read": b == "ops"} for b in bots})
    with store.transaction() as c:
        for bot in ("ops", "inbox"):
            H.event(c, H.TICO_ACTOR, "agent_subscription.provider_removed", bot, {"runtime": "claude"})
        result = health._lost_payers(c, Identity("human:ana", "owner"), auth)
        assert [item["bot"] for item in result["items"]] == ["ops"]


@pytest.mark.parametrize("kind, broken", [("codex_login", False), ("codex_login", True), ("openai_key", False)])
def test_only_a_readable_codex_plan_reaches_its_agents_shell(api, kind, broken):
    setup(api)
    company(api)
    legacy = add(api, "codex_login", codex_file(), name="Old computer binding")["id"]
    value = codex_file() if kind == "codex_login" else "sk-acme-fake-test-key-123456"
    shell = add(api, kind, value)["id"]
    main = add(api)["id"]
    box = machine(api, signed_in=True)
    assign(api, box, "cpo")
    for bot in ("ops", "cpo"):
        on(api, bot, "claude", "claude-sonnet-5-5")
        choose(api, bot, {"kind": "plan", "subscription_id": main})
        post(api, f"chat/{bot}", {"text": "Check the shell."})
    report(api, box, ["ops", "cpo"], codex=True)
    with api.app.state.store.transaction() as c:
        MS._set(c, box["runner_id"], "codex", legacy, "human:ana")
        if broken:
            c.execute("UPDATE credentials SET ciphertext=X'FF' WHERE id=?", (MS.row(c, shell)["credential_id"],))
    put(
        api,
        "bots/ops/subscriptions",
        {
            "subscriptions": {
                "codex": {"kind": "plan" if kind == "codex_login" else "key", "subscription_id": shell},
            }
        },
    )
    ops = claim(api, box, "ops")
    cpo = claim(api, box, "cpo")
    assert ops["attempt_credential"]["id"] == main
    if kind == "codex_login" and not broken:
        delivered = ops["attempt_credential"]["shell"]
        assert (delivered["id"], delivered["runtime"]) == (shell, "codex")
    else:
        assert "shell" not in ops["attempt_credential"]
    assert "shell" not in cpo["attempt_credential"]
    assert not get(api, "credential-runtime", ops["token"]).get("subscriptions")
    assert not get(api, "credential-runtime", cpo["token"]).get("subscriptions")


def test_revoking_a_converted_parent_fences_a_lease_even_after_the_pick_changes(api):
    setup(api)
    company(api)
    first = add(api)["id"]
    on(api, "ops", "claude", "claude-sonnet-5-5")
    box = machine(api, signed_in=True)
    report(api, box, ["ops"])
    choose(api, "ops", {"kind": "plan", "subscription_id": first})
    store = api.app.state.store
    with store.transaction() as c:
        sid = MS.row(c, first)["credential_id"]
        bot = bot_id(c, "ops")
        c.execute(
            "INSERT INTO credential_grants(id,credential_id,subject,granted_by,created_at) "
            "VALUES('old-parent',?,'human:ana','human:ana',?)",
            (sid, H.now()),
        )
        c.execute("UPDATE agent_subscriptions SET parent_grant='old-parent' WHERE bot=?", (bot,))
    post(api, "chat/ops", {"text": "Check the provider."})
    turn = claim(api, box, "ops", key="parent-grant-attempt")
    assert turn["attempt_credential"]["id"] == first
    choose(api, "ops", None)
    with store.transaction() as c:
        c.execute("UPDATE credential_grants SET revoked_at=? WHERE id='old-parent'", (H.now(),))
        paid_by.revoke_parent(c, "human:ana", "old-parent")
    assert claim(api, box, "ops", key="parent-grant-attempt") is None
    assert post(api, f"attempts/{turn['id']}/renew", {}, box["token"])["stop"]
    post(api, f"attempts/{turn['id']}/complete", {"outcome": "interrupted", "text": "", "last_seq": 0}, box["token"])
    with store.read() as c:
        assert c.execute("SELECT state FROM jobs WHERE id=?", (turn["job_id"],)).fetchone()[0] == "queued"
        assert not paid_by.picks(c, bot)


def test_resolve_memo_accepts_unhashable_loads_namespace(api):
    from types import SimpleNamespace

    setup(api)
    company(api)
    first = add(api, name="First")["id"]
    second = add(api, name="Second")["id"]
    choose(api, "ops", {"kind": "pool", "person": "ana"})
    loads = SimpleNamespace(holds={})
    with api.app.state.store.read() as c:
        snap = paid_by.read(c, ["ops"])
        got = paid_by.resolve(c, "ops", "claude", "", inputs=snap, loads=loads)
        assert got.subscription["id"] in (first, second)
        again = paid_by.resolve(c, "ops", "claude", "", exclude=got.subscription["id"], inputs=snap, loads=loads)
        assert again.subscription["id"] in (first, second) and again.subscription["id"] != got.subscription["id"]


def test_parked_and_expired_leases_do_not_hold_plan_live_turns_and_waking_respects_the_limit(api):
    """Parked managed starts and expired leases do not count toward max_live_turns, so other bots claim freely.
    When a parked turn wakes up, start_places.reserve enforces max_live_turns so waking waiters cannot burst past it."""
    from backend import execution, start_places

    setup(api)
    company(api)
    plan = add(api, name="Secret Owner Plan")["id"]
    post(api, f"model-subscriptions/{plan}", {"max_live_turns": 1})
    store = api.app.state.store
    with store.read() as c:
        model = providers.load(c)["model"]
    boxes = {}
    for bot in ("ops", "finance", "cpo"):
        box = boxes[bot] = machine(api, bot=bot)
        report(api, box, [bot])
        on(api, bot, "claude", model)
        choose(api, bot, {"kind": "plan", "subscription_id": plan})
    ops, finance, cpo = boxes["ops"], boxes["finance"], boxes["cpo"]

    # 1. Active starting turn (unexpired start_until) DOES count toward max_live_turns=1.
    post(api, "chat/ops", {"text": "First turn"})
    post(api, "chat/finance", {"text": "Second turn"})
    ops_turn = claim(api, ops, "ops")
    assert ops_turn["attempt_credential"]["id"] == plan and ops_turn["start_reserved"] is True
    assert claim(api, finance, "finance") is None

    # 2. Parking ops's turn releases its start place AND frees the plan's live_turns slot.
    parked = post(api, f"attempts/{ops_turn['id']}/start-place", {"waiting": "pre-start requirements"}, ops["token"])
    assert parked == {"reserved": False}
    fin_turn = claim(api, finance, "finance")
    assert fin_turn is not None and fin_turn["attempt_credential"]["id"] == plan
    post(api, f"attempts/{fin_turn['id']}/started", {"thread_id": "fin-live"}, finance["token"])

    # 3. While finance is running, waking ops's parked turn is held at max_live_turns (no bursting past 1).
    assert post(api, f"attempts/{ops_turn['id']}/start-place", {}, ops["token"]) == {
        "reserved": False,
        "waiting": start_places.PLAN_WAIT,
    }
    denied = post(api, f"attempts/{ops_turn['id']}/started", {"thread_id": "ops-too-soon"}, ops["token"], expected=409)
    assert denied["error"]["code"] == "start_wait"
    with store.read() as c:
        assert not execution.start_refused(c, ops_turn["id"])
        summary = start_places.describe(start_places.summary(c, ops["runner_id"], store.settings))
    assert start_places.PLAN_WAIT in summary and "Secret Owner Plan" not in summary

    # 4. Once finance finishes, ops's parked turn reserves its place without deadlocking itself and starts.
    post(
        api,
        f"attempts/{fin_turn['id']}/complete",
        {"outcome": "completed", "last_seq": 0, "text": "Done."},
        finance["token"],
    )
    assert post(api, f"attempts/{ops_turn['id']}/start-place", {}, ops["token"])["reserved"] is True
    assert post(api, f"attempts/{ops_turn['id']}/started", {"thread_id": "ops-live"}, ops["token"])["started"] is True
    post(
        api,
        f"attempts/{ops_turn['id']}/complete",
        {"outcome": "completed", "last_seq": 0, "text": "Done."},
        ops["token"],
    )

    # 5. Expired start_until and expired lease_until do not block another bot from claiming; unmanaged leases still do.
    post(api, "chat/ops", {"text": "Overdue start"})
    overdue = claim(api, ops, "ops")
    assert overdue is not None
    with store.transaction() as c:
        c.execute(
            "UPDATE start_places SET start_until=? WHERE attempt_id=?",
            (H.shift(H.now(), seconds=-5), overdue["id"]),
        )
    post(api, "chat/finance", {"text": "Claims past overdue start"})
    fin2 = claim(api, finance, "finance")
    assert fin2 is not None
    with store.transaction() as c:
        c.execute(
            "UPDATE attempts SET lease_until=? WHERE id=?",
            (H.shift(H.now(), seconds=-5), fin2["id"]),
        )
    post(api, "chat/cpo", {"text": "Claims past expired lease"})
    # Unmanaged claim (start_places=False) with unexpired lease still counts toward max_live_turns.
    cpo_unmanaged = post(api, "jobs/claim", {"bot": "cpo"}, cpo["token"])["attempt"]
    assert cpo_unmanaged is not None
    post(api, "chat/finance", {"text": "Blocked by unmanaged lease"})
    assert claim(api, finance, "finance") is None


def test_full_plan_and_pool_waits_name_live_turns_in_chat_without_leaking_to_non_readers(api):
    """When a plan or pool is at max_live_turns, the chat, own_wait(detailed=True), and Health stuck bots show the
    live-turn wait message, while non-readers of the refused work and non-detailed viewers see only generic words."""
    from backend import queue_refusals, thread_bot_status

    setup(api)
    company(api)
    first = add(api, name="Ana's Claude One")["id"]
    second = add(api, name="Ana's Claude Two", secret="sk-ant-oat01-second-acme-provider-secret")["id"]
    for sid in (first, second):
        post(api, f"model-subscriptions/{sid}", {"max_live_turns": 1})
    store = api.app.state.store
    with store.read() as c:
        model = providers.load(c)["model"]
    boxes = {}
    for bot in ("ops", "cpo", "finance", "doc-updater"):
        box = boxes[bot] = machine(api, bot=bot)
        report(api, box, [bot])
        on(api, bot, "claude", model)
    # Fill both plans in Ana's pool (1 turn each).
    choose(api, "ops", {"kind": "plan", "subscription_id": first})
    choose(api, "cpo", {"kind": "plan", "subscription_id": second})
    choose(api, "finance", {"kind": "plan", "subscription_id": first})
    choose(api, "doc-updater", {"kind": "pool", "person": "ana"})
    for bot in ("ops", "cpo"):
        post(api, f"chat/{bot}", {"text": "Occupy plan"})
        turn = claim(api, boxes[bot], bot)
        assert turn is not None
        post(api, f"attempts/{turn['id']}/started", {"thread_id": f"{bot}-live"}, boxes[bot]["token"])

    # Exact pick (finance on "Ana's Claude One") and pool pick (doc-updater on "Ana's pool") both wait.
    post(api, "chat/finance", {"text": "Ana's private finance question"})
    post(api, "chat/finance", {"text": "Ben's finance question"}, "ben-test")
    post(api, "chat/doc-updater", {"text": "Ana's private docs question"})
    post(api, "chat/doc-updater", {"text": "Ben's docs question"}, "ben-test")
    assert claim(api, boxes["finance"], "finance") is None
    assert claim(api, boxes["doc-updater"], "doc-updater") is None

    with store.transaction() as c:
        queue_refusals.observe(c, store.settings)
        roots = {}
        for bot in ("finance", "doc-updater"):
            for r in c.execute(
                "SELECT m.sender_id, coalesce(t.root_id,t.id) AS root FROM jobs j JOIN messages m ON m.id=j.message_id "
                "JOIN conversations t ON t.id=m.conversation_id WHERE j.bot_id=? AND j.state='queued'",
                (bot,),
            ):
                roots[(bot, r["sender_id"])] = r["root"]

    expected_exact = "Ana's Claude One is running 1 turn; waits for one to finish"
    expected_pool = "Ana's pool is running 2 turns; waits for one to finish"

    # Readers of the refused thread see the exact plan/pool live-turn message, with Switch model and until=None.
    [fin_ana] = get(api, f"threads/{roots[('finance', 'human:ana')]}/bot-status")["bots"]
    assert (fin_ana["state"], fin_ana["code"], fin_ana["detail"], fin_ana["until"]) == (
        "cant_reply",
        "payer_wait",
        expected_exact,
        None,
    )
    assert fin_ana["fix"] == {"label": "Switch model", "href": "#/bot/finance/model"}

    [doc_ana] = get(api, f"threads/{roots[('doc-updater', 'human:ana')]}/bot-status")["bots"]
    assert (doc_ana["state"], doc_ana["code"], doc_ana["detail"], doc_ana["until"]) == (
        "cant_reply",
        "payer_wait",
        expected_pool,
        None,
    )

    # Privacy: Ben cannot read Ana's older private chat, so neither plan nor pool name leaks to Ben's chat.
    [fin_ben] = get(api, f"threads/{roots[('finance', 'human:ben')]}/bot-status", "ben-test")["bots"]
    assert fin_ben["code"] == "payer_wait" and "Ana's Claude One" not in fin_ben["detail"]
    [doc_ben] = get(api, f"threads/{roots[('doc-updater', 'human:ben')]}/bot-status", "ben-test")["bots"]
    assert doc_ben["code"] == "payer_wait" and "Ana's pool" not in doc_ben["detail"]

    # own_wait(detailed=True) shows the plan/pool detail; own_wait(detailed=False) hides it.
    with store.read() as c:
        assert thread_bot_status.own_wait(c, "finance", detailed=True)["detail"] == expected_exact
        assert "Ana's Claude One" not in thread_bot_status.own_wait(c, "finance", detailed=False)["detail"]
        assert thread_bot_status.own_wait(c, "doc-updater", detailed=True)["detail"] == expected_pool
        assert "Ana's pool" not in thread_bot_status.own_wait(c, "doc-updater", detailed=False)["detail"]

    # Health stuck bots show the same exact/pool live-turn wording once queued work ages.
    with store.transaction() as c:
        c.execute(
            "UPDATE jobs SET created_at=? WHERE bot_id IN ('finance','doc-updater')", (H.shift(H.now(), minutes=-20),)
        )
    stuck = {r["bot"]: r["why"] for r in get(api, "health")["stuck"]}
    assert stuck["finance"] == expected_exact
    assert stuck["doc-updater"] == expected_pool

    # Privacy guard: limit_words ignores plain {'text'} (such as an exit computer wait) so private labels never leak.
    assert queue_refusals.limit_words({"text": "Waiting for Owner exit"}) == ""
