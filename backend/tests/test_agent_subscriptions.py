from datetime import datetime, timedelta, timezone

import pytest

from backend import agent_subscriptions as paid_by
from backend import bot_settings as BS
from backend import model_subscriptions as MS
from backend import claude_login, execution, login_holds, providers, start_places, views, wait_reasons
from backend import subscription_refresh as refresh
from backend.auth import Identity
from backend.models import Claim
from backend.gateway_connection import MODEL_PREFIX
from backend.store import H, Problem, encode
from backend.tests.helpers.api import assign, claim, get, headers, post, put, runner
from backend.tests.helpers.claude_login import full
from backend.tests.helpers.credentials import setup
from backend.tests.helpers.model_subscriptions import TOKEN, add, codex_file, company, machine, on


def bot_id(c, slug):
    return H.resolve_bot(c, slug)["id"]


def secret(c, cid, env, actor):
    c.execute(
        "INSERT INTO credentials(id,name,kind,env,ciphertext,created_at,updated_at,updated_by,created_by) "
        "VALUES(?,?,'api_key',?,X'FF',?,?,?,?)",
        (cid, cid, env, H.now(), H.now(), actor, actor),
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


def test_a_company_key_starts_only_the_agents_whose_owner_could_assign_it(api):
    """A member's agent can run on the member's own computer, which would then hold the company's key."""
    setup(api)
    with api.app.state.store.transaction() as c:
        for slug, owner in (("ops", "ana"), ("cpo", "ben")):  # ben is an admin
            c.execute("UPDATE bot_config SET owner_id=? WHERE bot=?", (owner, bot_id(c, slug)))
    made = post(api, "bots", {"slug": "early", "display_name": "Early"}, "cara-test")
    body = {"kind": "anthropic_key", "secret": "sk-ant-synthetic-test-key-0000", "owner_id": ""}
    key = post(api, "model-subscriptions", body)["id"]
    late = post(api, "bots", {"slug": "late", "display_name": "Late"}, "cara-test")
    with api.app.state.store.read() as c:
        for slug in ("ops", "cpo"):
            assert paid_by.picks(c, bot_id(c, slug))["claude"]["subscription_id"] == key
        assert paid_by.picks(c, made["id"]) == paid_by.picks(c, late["id"]) == {}


def test_picking_the_payer_tico_started_an_agent_on_makes_it_the_persons(api):
    """The same payer picked by a person is a choice: Tico no longer changes it by itself."""
    setup(api)
    body = {"kind": "anthropic_key", "secret": "sk-ant-synthetic-test-key-0000", "owner_id": ""}
    key = post(api, "model-subscriptions", body)["id"]
    store, auth = api.app.state.store, api.app.state.auth
    pick = {"claude": paid_by.Pick(kind="key", subscription_id=key)}
    with store.transaction() as c:
        bot = bot_id(c, "ops")
        paid_by.save(c, auth, Identity("human:ana", "owner"), bot, pick)
        c.execute("UPDATE agent_subscriptions SET set_by=? WHERE bot=?", (H.TICO_ACTOR, bot))
        c.execute("UPDATE bot_config SET owner_id='cara' WHERE bot='ops'")
        member = Identity("human:cara", "human", email="cara@acme.example")
        paid_by.save(c, auth, member, bot, pick)  # a member may not assign a company key
        assert paid_by.picks(c, bot)["claude"]["set_by"] == H.TICO_ACTOR
        paid_by.save(c, auth, Identity("human:ana", "owner"), bot, pick)
        assert paid_by.picks(c, bot)["claude"]["set_by"] == "human:ana"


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
        # Nobody picked a payer for Codex, and nothing else can run it: the ChatGPT plan pays (first_payer.py).
        assert paid_by.resolve(c, bot, "codex", "").subscription["name"] == "Another provider"


def test_reconnecting_plan_rotates_only_to_eligible_plans_in_its_pool_or_company(api):
    setup(api)
    first = add(api, name="Selected plan")["id"]
    other = add(api, name="Other person's plan", token="ben-test")["id"]
    shared = add(api, name="Company plan")["id"]
    second = add(api, name="Pool spare")["id"]
    add(api, "codex_login", codex_file(), name="Different runtime")
    add(api, "anthropic_key", "sk-ant-synthetic-test-key-0000")
    store = api.app.state.store
    with store.transaction() as c:
        bot = bot_id(c, "ops")
        c.execute("UPDATE model_subscriptions SET owner_id='' WHERE id=?", (shared,))
        c.execute("UPDATE model_subscriptions SET status='needs_reconnect' WHERE id=?", (first,))
    choose(api, "ops", {"kind": "plan", "subscription_id": first})
    with store.transaction() as c:
        assert paid_by.resolve(c, bot, "claude", "sonnet").subscription["id"] == second
        reading(c, second, 100, datetime.now(timezone.utc) + timedelta(hours=2))
        assert paid_by.resolve(c, bot, "claude", "sonnet").subscription["id"] == shared
    choose(api, "ops", {"kind": "pool", "person": "ana"})
    with store.transaction() as c:
        assert paid_by.resolve(c, bot, "claude", "sonnet").subscription["id"] == shared
        c.execute("UPDATE model_subscriptions SET status='needs_reconnect' WHERE id=?", (shared,))
        assert paid_by.resolve(c, bot, "claude", "sonnet").subscription is None
        assert MS.row(c, other)["status"] != "needs_reconnect"
    choose(api, "ops", {"kind": "plan", "subscription_id": first})
    with store.transaction() as c:
        c.execute("UPDATE model_subscriptions SET status='new' WHERE id=?", (first,))
        assert paid_by.resolve(c, bot, "claude", "sonnet").subscription["id"] == first


def test_removing_last_plan_confirms_and_clears_exact_and_pool_picks(api):
    setup(api)
    plan = add(api)["id"]
    store, auth = api.app.state.store, api.app.state.auth
    owner = Identity("human:ana", "owner")
    with store.transaction() as c:
        bot, other = (bot_id(c, slug) for slug in ("ops", "cpo"))
        paid_by.save(c, auth, owner, bot, {"claude": paid_by.Pick(kind="plan", subscription_id=plan)})
        paid_by.save(c, auth, owner, other, {"claude": paid_by.Pick(kind="pool", person="ana")})
        # The first plan also started Ana's other agents on her pool (first_payer.saved), so its removal names them too.
        started = {row[0] for row in c.execute("SELECT bot FROM agent_subscriptions WHERE set_by=?", (H.TICO_ACTOR,))}
        assert started and not started & {bot, other}
        with pytest.raises(Problem) as refused:
            MS.remove(c, store.settings, owner, plan)
        assert refused.value.status == 409
        assert {a["bot"] for a in refused.value.extra["agents"]} == {bot, other} | started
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
        # Ben's plan had also started the other agents he owns (first_payer.saved), so they lose it too.
        bens = {row[0] for row in c.execute("SELECT bot FROM agent_subscriptions WHERE person='human:ben'")}
        assert {bot, coworker} <= bens
    post(api, "humans/ben", {"left": True})
    with store.read() as c:
        assert MS.row(c, plan) is None and MS.row(c, key) is None
        assert MS.row(c, surviving) is not None
        assert not c.execute("SELECT 1 FROM credentials WHERE id='departing-key'").fetchone()
        assert paid_by.picks(c, bot) == {}
        assert {p["person"] for p in paid_by.picks(c, coworker).values()} == {"human:ana"}  # her own plan stays
        assert c.execute("SELECT state FROM model_logins WHERE id='ongoing'").fetchone()[0] == "canceled"
        assert not c.execute("SELECT 1 FROM subscription_connects WHERE login_id='ongoing'").fetchone()
        assert {
            row[0] for row in c.execute("SELECT target FROM events WHERE action='agent_subscription.owner_left'")
        } == bens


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
                    **(
                        {"codex": {"installed": True, "authenticated": "ready" if codex is True else codex}}
                        if codex
                        else {}
                    ),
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


def test_a_refusal_from_work_the_viewer_cannot_read_says_only_its_code_in_their_chat(api, monkeypatch):
    """#3967 review: the chat's wait reads the bot's oldest refused job, which can be another person's private chat.
    Its Paid by plan and where its session is saved are said only to someone who reads that work."""
    from backend import queue_refusals

    setup(api)
    company(api)
    on(api, "ops", "claude", "claude-sonnet-5-5")
    box = machine(api, signed_in=True)
    plan = add(api)["id"]
    choose(api, "ops", {"kind": "plan", "subscription_id": plan})
    report(api, box, ["ops"])
    post(api, "chat/ops", {"text": "Ana's private question."})
    post(api, "chat/ops", {"text": "Ben's question."}, "ben-test")
    store = api.app.state.store
    with store.transaction() as c:
        login_holds.record(c, "", login_holds.subscription_login(plan), "claude", H.now(), error="usage limit reached")
        jobs = c.execute(
            "SELECT j.id, j.message_id, m.sender_id, coalesce(t.root_id,t.id) AS root FROM jobs j JOIN messages m "
            "ON m.id=j.message_id JOIN conversations t ON t.id=m.conversation_id WHERE j.bot_id='ops'"
        ).fetchall()
    ben = next(j for j in jobs if j["sender_id"] == "human:ben")
    ana = next(j for j in jobs if j["sender_id"] == "human:ana")
    with store.transaction() as c:
        queue_refusals.observe(c, store.settings)
    until = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    refusal = {"reason": "payer_wait", "runner_id": box["runner_id"], "job": ana["id"]}
    refusal["payer"] = {"plan": "Ana's own plan", "until": until}
    monkeypatch.setattr(queue_refusals, "states", lambda c, bots: {"ops": refusal})
    [his] = get(api, f"threads/{ben['root']}/bot-status", "ben-test")["bots"]
    assert his["code"] == "payer_wait" and "Ana's own plan" not in his["detail"]
    [hers] = get(api, f"threads/{ana['root']}/bot-status")["bots"]
    assert "Ana's own plan" in hers["detail"]
    # Ben's own turn waits on a plan too: its label says so in plain words, the plan's name kept to the recorded turn's.
    with store.read() as c:
        assert queue_refusals.state(c, "ops")["job"] == ana["id"]
        job = c.execute("SELECT * FROM jobs WHERE id=?", (ben["id"],)).fetchone()
        label, _ = views.queued_label(c, "ops", views.machine(c, "ops"), store.settings, human=True, job=job)
    assert label == "Saved — waiting: " + wait_reasons.say("payer_wait")[0]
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


def test_each_queued_turn_shows_its_own_wait_beside_an_older_turn_its_plan_holds(api):
    """An agent's oldest queued turn waits on its full plan while the agent is at its turn limit. Its other turns run on
    a plan with room: their task, their chat and Health's counts say what each one waits for, never the plan's hold."""
    from backend import queue_refusals
    from backend.tests.helpers.check_models import parent_turn

    setup(api)
    box, _, running = parent_turn(api)
    company(api)
    plan = add(api)["id"]
    key = add(api, "openai_key", "sk-acme-fake-test-key-123456")["id"]
    picks = {
        "claude": {"kind": "plan", "subscription_id": plan},
        "codex": {"kind": "key", "subscription_id": key},
    }
    put(api, "bots/ops/subscriptions", {"subscriptions": picks})
    report(api, box, ["ops"], codex=True)
    post(api, "chat/ops", {"text": "This Claude turn must wait."})
    review = {"owner": "ops", "body": "Review it.", "check_model": "codex", "check_role": "review"}
    subs = [
        post(api, "tasks", {**review, "title": title, "parent": running["task"]["id"]}, running["token"])
        for title in ("Review the import", "Review the export")
    ]
    asked = post(api, f"tasks/{subs[1]['id']}/comments", {"text": "@ops please look at the totals first"})["comment"]
    store = api.app.state.store
    with store.transaction() as c:
        BS.write(c, "ops", {**BS.read(c, "ops"), "turns_at_once": 1})
        login_holds.record(c, "", login_holds.subscription_login(plan), "claude", H.now(), error="usage limit reached")
        c.execute(
            "UPDATE jobs SET created_at=? WHERE bot_id='ops' AND state='queued'", (H.shift(H.now(), minutes=-30),)
        )
        c.execute(
            "UPDATE jobs SET created_at=? WHERE message_id IN (SELECT id FROM messages WHERE body LIKE 'This Claude%')",
            (H.shift(H.now(), minutes=-40),),
        )
        queue_refusals.observe(c, store.settings)
        assert queue_refusals.state(c, "ops")["reason"] == "payer_wait"
        root = c.execute(
            "SELECT coalesce(root_id,id) FROM conversations WHERE id=?", (asked["conversation_id"],)
        ).fetchone()[0]

    assert get(api, f"tasks/{subs[0]['id']}")["waiting_for"] == "At its turn limit"
    [row] = get(api, f"threads/{root}/bot-status")["bots"]
    assert (row["state"], row["code"], row["fix"]) == ("up_next", None, None), row

    health = get(api, "health")
    [stuck] = [r for r in health["stuck"] if r["bot"] == "ops"]
    [item] = [i for check in health["checks"] if check["id"] == "queue" for i in check["items"]]
    for shown in (stuck, item):
        assert shown["queued"] == sum(r["queued"] for r in shown["queue_reasons"])
        counts = {r["reason"]: r["queued"] for r in shown["queue_reasons"]}
        assert counts["payer_wait"] == 1 and counts["bot_limit"] >= 1, counts

    # Health's Turns line, which asks the claim only about late agents, splits the same queue the same way.
    with store.read() as c:
        turns = start_places.summary(c, box["runner_id"], store.settings, classify=False)
    waits = {w.get("code"): w["count"] for w in turns["waits"]}
    assert (waits["payer_wait"], waits["bot_limit"]) == (counts["payer_wait"], counts["bot_limit"]), turns
    assert turns["waiting"] + turns["queued"] == shown["queued"], turns


def test_a_queued_turn_its_plan_holds_says_so_behind_an_older_turn_that_is_not_refused(api):
    """Nothing is recorded for the agent when its oldest queued turn is held on purpose (its task is snoozed) or can
    start. A later turn waiting on its own plan still says so, on its task and in its chat."""
    from backend import queue_refusals
    from backend.tests.helpers.check_models import parent_turn

    setup(api)
    box, _, running = parent_turn(api)
    company(api)
    free = add(api)["id"]
    held = add(api, "openai_key", "sk-acme-fake-test-key-123456")["id"]
    picks = {
        "claude": {"kind": "plan", "subscription_id": free},
        "codex": {"kind": "key", "subscription_id": held},
    }
    put(api, "bots/ops/subscriptions", {"subscriptions": picks})
    report(api, box, ["ops"], codex=True)
    oldest = post(api, "tasks", {"owner": "ops", "title": "Read the notes", "body": "Read them."})
    review = {"owner": "ops", "title": "Review the import", "body": "Review it.", "check_model": "codex"}
    check = post(api, "tasks", {**review, "parent": running["task"]["id"]}, running["token"])
    asked = post(api, f"tasks/{check['id']}/comments", {"text": "@ops please look at the totals first"})["comment"]
    store = api.app.state.store
    reset = (datetime.now(timezone.utc) + timedelta(hours=5)).isoformat()
    with store.transaction() as c:
        login_holds.record(
            c, "", login_holds.subscription_login(held), "codex", H.now(), reset=reset, error="usage limit"
        )
        first = c.execute(
            "SELECT j.id, j.message_id FROM jobs j JOIN messages m ON m.id=j.message_id "
            "WHERE json_extract(m.refs,'$.task')=? AND j.state='queued'",
            (oldest["id"],),
        ).fetchone()
        c.execute("UPDATE jobs SET created_at=? WHERE id=?", (H.shift(H.now(), minutes=-40), first["id"]))
        c.execute("UPDATE messages SET sender_id=? WHERE id=?", (H.TICO_ACTOR, first["message_id"]))
        root = c.execute(
            "SELECT coalesce(root_id,id) FROM conversations WHERE id=?", (asked["conversation_id"],)
        ).fetchone()[0]

    def says_its_plan():
        with store.transaction() as c:
            queue_refusals.observe(c, store.settings)
            assert queue_refusals.state(c, "ops") == {}, "the scheduler has no refusal to record"
        waits = "Waiting: " + wait_reasons.say("payer_wait")[0]
        assert get(api, f"tasks/{check['id']}")["waiting_for"] == waits
        [row] = get(api, f"threads/{root}/bot-status")["bots"]
        assert (row["state"], row["code"]) == ("cant_reply", "payer_wait"), row

    says_its_plan()
    with store.transaction() as c:
        H.task_snooze(c, "human:ana", oldest["id"], "Decide on the plan first.")
        # A job that exists anyway, as a deferred delivery's deadline does: the snooze took back the engine's wakes.
        c.execute("UPDATE jobs SET state='queued' WHERE id=?", (first["id"],))
        assert (
            next(
                w
                for j, w in execution.queued_reasons(c, store.settings, box["runner_id"], "ops")
                if j["id"] == first["id"]
            )
            == "task_wait"
        )
    says_its_plan()


def test_two_turns_waiting_on_two_logins_each_name_their_own_reset(api):
    """The agent's Claude login and the Codex login its check runs on are both at their limit: the same reason for both
    turns, but each task and chat names its own login, never the other turn's reset."""
    from backend import queue_refusals
    from backend.tests.helpers.check_models import parent_turn

    setup(api)
    box, _, running = parent_turn(api)
    company(api)
    # A pick for a third tool: the claim then judges each turn by its own login, not the agent's for all of them.
    put(api, "bots/ops/subscriptions", {"subscriptions": {"antigravity": {"kind": "pool", "person": "ana"}}})
    report(api, box, ["ops"], codex=True)
    review = {"owner": "ops", "title": "Review the import", "body": "Review it.", "check_model": "codex"}
    waiting = {
        "Claude Code": post(api, "tasks", {"owner": "ops", "title": "Read the notes", "body": "Read them."}),
        "Codex": post(api, "tasks", {**review, "parent": running["task"]["id"]}, running["token"]),
    }
    store, rooms = api.app.state.store, {}
    for name, task in waiting.items():
        rooms[name] = post(api, f"tasks/{task['id']}/comments", {"text": "@ops please start"})["comment"][
            "conversation_id"
        ]
    with store.transaction() as c:
        now = datetime.now(timezone.utc)
        for hours, runtime in ((3, "claude"), (5, "codex")):
            login_holds.record(
                c,
                box["runner_id"],
                "",
                runtime,
                H.now(),
                reset=(now + timedelta(hours=hours)).isoformat(),
                error="usage limit",
            )
        queue_refusals.observe(c, store.settings)
        assert queue_refusals.state(c, "ops")["reason"] == "cooling_off"
        roots = {
            name: c.execute("SELECT coalesce(root_id,id) FROM conversations WHERE id=?", (room,)).fetchone()[0]
            for name, room in rooms.items()
        }
    resets = set()
    for name, task in waiting.items():
        assert f"It hit its {name} usage limit" in get(api, f"tasks/{task['id']}")["waiting_for"]
        [row] = [r for r in get(api, f"threads/{roots[name]}/bot-status")["bots"] if r["actor"].startswith("bot:")]
        assert row["code"] == "cooling_off" and f"It hit its {name} usage limit" in row["detail"], row
        resets.add(row["until"])
    assert len(resets) == 2, resets


@pytest.mark.parametrize("signs_in", ["plan", "computer"])
def test_a_task_says_paused_only_when_the_agents_limit_holds_its_own_turn(api, signs_in):
    """The agent's Claude plan is at its usage limit and its Codex plan has room. A queued check on Codex and the task
    its running turn is on are not Paused; a task whose turn waits on the Claude plan is. Whether Tico wakes the agent
    or picks it for a stage still follows the agent's own limit. The same with the computer's own logins, which judge
    each turn by itself once the agent has a Paid by for any tool."""
    from backend import task_wakes, waiting_on
    from backend.tests.helpers.check_models import parent_turn

    setup(api)
    box, _, running = parent_turn(api)
    company(api)
    picks, paid = {"antigravity": {"kind": "pool", "person": "ana"}}, {}
    if signs_in == "plan":
        paid = {"claude": add(api)["id"], "codex": add(api, "openai_key", "sk-acme-fake-test-key-123456")["id"]}
        picks = {runtime: {"kind": "plan", "subscription_id": sub} for runtime, sub in paid.items()}
        picks["codex"]["kind"] = "key"
    put(api, "bots/ops/subscriptions", {"subscriptions": picks})
    report(api, box, ["ops"], codex=True)
    going = post(api, "tasks", {"owner": "ops", "title": "Write the summary", "body": "Write it."})["id"]
    assert claim(api, box, "ops")["task"]["id"] == going
    review = {"owner": "ops", "title": "Review the import", "body": "Review it.", "check_model": "codex"}
    check = post(api, "tasks", {**review, "parent": running["task"]["id"]}, running["token"])["id"]
    held = post(api, "tasks", {"owner": "ops", "title": "Read the notes", "body": "Read them."})["id"]
    store = api.app.state.store
    with store.transaction() as c:
        BS.write(c, "ops", {**BS.read(c, "ops"), "turns_at_once": 1, "fallback": {"off": True}})

    def limit(c, runtime):
        login = ("", login_holds.subscription_login(paid[runtime])) if paid else (box["runner_id"], "")
        login_holds.record(c, *login, runtime, H.now(), error="usage limit reached")

    def shown():
        """{task: its status line, and whose turn it says}, the same on its board card and in its own Details."""
        listed = {t["id"]: t for t in get(api, "tasks?brief=true")["tasks"]}
        out = {}
        for tid in (check, held, going):
            task = get(api, f"tasks/{tid}")
            task = task.get("task", task)
            out[tid] = (task["status_line"], task["turn"]["state"])
            assert (listed[tid]["status_line"], listed[tid]["turn"]["state"]) == out[tid]
            assert any("usage limit" in w["line"] for w in task["waits"]) == (out[tid][1] == "paused"), task["waits"]
        return out

    before = shown()
    assert before == {check: ("up_next", "bot"), held: ("up_next", "bot"), going: ("starting", "bot")}
    with store.transaction() as c:
        limit(c, "claude")
    assert shown() == {**before, held: ("paused", "paused")}
    with store.read() as c:
        assert task_wakes.cannot_run(c, "bot:ops") == task_wakes.USAGE_LIMIT
        assert [w.state for w in waiting_on.waiting_on(c, check)] == [waiting_on.PAUSED], "what the engine reads"

    # Anything else that stops the agent still shows on a task the limit does not hold.
    with store.transaction() as c:
        kept = c.execute("SELECT onboarding_state FROM bot_config WHERE bot='ops'").fetchone()[0]
        c.execute("UPDATE bot_config SET onboarding_state='needs_setup' WHERE bot='ops'")
    task = get(api, f"tasks/{check}")
    assert task_wakes.ONBOARDING in task.get("task", task)["turn"]["line"]
    with store.transaction() as c:
        c.execute("UPDATE bot_config SET onboarding_state=? WHERE bot='ops'", (kept,))

    # The check's own plan reaches its limit too: now it is held.
    with store.transaction() as c:
        limit(c, "codex")
    assert shown()[check] == ("paused", "paused")


def says(api, tid):
    """(status line, whose turn, its sentence) as Details says it, checked to be what the board card says."""
    task = get(api, f"tasks/{tid}")
    task = task.get("task", task)
    row = next(t for t in get(api, "tasks?brief=true")["tasks"] if t["id"] == tid)
    assert (row["status_line"], row["turn"]["state"]) == (task["status_line"], task["turn"]["state"])
    return task["status_line"], task["turn"]["state"], task["turn"]["line"]


def test_a_turn_saved_on_another_login_is_not_paused_by_the_agents_limit(api):
    """No Paid by: the agent's own login at its limit holds its whole queue, except a turn whose fallback session is
    saved on another login with room, which the claim continues there. That task is not Paused; its other one is."""
    from backend import queue_refusals, task_wakes

    setup(api)
    box = machine(api)
    on(api, "ops", "claude", "claude-sonnet-5-5")
    put(api, "bots/ops/subscriptions", {"subscriptions": {}})
    report(api, box, ["ops"], codex=True)
    saved, other = (
        post(api, "tasks", {"owner": "ops", "title": title, "body": "Do it."})["id"]
        for title in ("Write the summary", "Read the notes")
    )
    session = {"runtime": "codex", "profile": "", "thread_id": "th-1", "model": "synthetic"}
    with api.app.state.store.transaction() as c:
        BS.write(c, "ops", {**BS.read(c, "ops"), "fallback": {"off": True}})
        assert not paid_by.loaded_picks(c, "ops")
        login_holds.record(c, box["runner_id"], "", "claude", H.now(), error="usage limit reached")
        [job] = queue_refusals._task_jobs(c, "ops")[saved]
    assert says(api, saved)[1] == says(api, other)[1] == "paused"
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO attempts(id,job_id,bot_id,runner_id,generation,token_hash,state,lease_until,created_at,"
            "finished_at,result) VALUES('att-saved',?,'ops',?,0,'th-saved','failed',?,?,?,?)",
            (job, box["runner_id"], *[H.now()] * 3, encode({"source_continue": True, "source_continuation": session})),
        )
    assert says(api, saved)[:2] == ("up_next", "bot")
    assert says(api, other)[:2] == ("paused", "paused")
    with api.app.state.store.transaction() as c:
        assert task_wakes.cannot_run(c, "bot:ops") == task_wakes.USAGE_LIMIT
        login_holds.record(c, box["runner_id"], "", "codex", H.now(), error="usage limit reached")
    assert says(api, saved)[1] == "paused", "the login its session is saved on is at its limit too"


@pytest.mark.parametrize("broken", ["sign_in", "update"])
def test_a_turn_its_own_plan_cannot_take_says_that_and_not_the_agents_usage_limit(api, broken):
    """The agent's Claude plan is at its usage limit, and the Codex key its queued check runs on needs a reconnect or a
    newer computer: the check is Paused for that, never "at its usage limit", and names no plan."""
    from backend import task_wakes
    from backend.tests.helpers.check_models import parent_turn

    setup(api)
    box, _, running = parent_turn(api)
    company(api)
    claude, codex = add(api)["id"], add(api, "openai_key", "sk-acme-fake-test-key-123456")["id"]
    picks = {"claude": {"kind": "plan", "subscription_id": claude}, "codex": {"kind": "key", "subscription_id": codex}}
    put(api, "bots/ops/subscriptions", {"subscriptions": picks})
    report(api, box, ["ops"], codex=True)
    review = {"owner": "ops", "title": "Review the import", "body": "Review it.", "check_model": "codex"}
    check = post(api, "tasks", {**review, "parent": running["task"]["id"]}, running["token"])["id"]
    with api.app.state.store.transaction() as c:
        login_holds.record(
            c, "", login_holds.subscription_login(claude), "claude", H.now(), error="usage limit reached"
        )
        if broken == "sign_in":
            c.execute("UPDATE model_subscriptions SET status='needs_reconnect' WHERE id=?", (codex,))
    if broken == "update":
        report(api, box, ["ops"], codex=True, modern=False)
    cause = task_wakes.PAYER_WAIT if broken == "sign_in" else task_wakes.PAYER_UPDATE
    status, state, line = says(api, check)
    assert (status, state) == ("paused", "paused") and cause in line, line
    assert "usage limit" not in line


@pytest.mark.parametrize(
    "signs_in,held",
    [("computer", "usage_limit"), ("plan", "usage_limit"), ("plan", "sign_in")],
)
def test_a_check_whose_own_plan_is_held_is_paused_while_the_agent_has_room(api, signs_in, held):
    """The agent's Claude plan has room. Its check queued on Codex is Paused, for Codex's own reason, when Codex is at
    its usage limit or needs a reconnect, and its other queued task stays Up next. Whether Tico wakes the agent still follows the agent's own plan."""
    from backend import task_wakes, waiting_on
    from backend.tests.helpers.check_models import parent_turn

    setup(api)
    box, _, running = parent_turn(api)
    company(api)
    codex = None
    if signs_in == "plan":
        claude, codex = add(api)["id"], add(api, "openai_key", "sk-acme-fake-test-key-123456")["id"]
        picks = {
            "claude": {"kind": "plan", "subscription_id": claude},
            "codex": {"kind": "key", "subscription_id": codex},
        }
    else:
        picks = {}
    put(api, "bots/ops/subscriptions", {"subscriptions": picks})
    report(api, box, ["ops"], codex=True)
    review = {"owner": "ops", "title": "Review the import", "body": "Review it.", "check_model": "codex"}
    check = post(api, "tasks", {**review, "parent": running["task"]["id"]}, running["token"])["id"]
    other = post(api, "tasks", {"owner": "ops", "title": "Read the notes", "body": "Read them."})["id"]
    assert says(api, check)[:2] == says(api, other)[:2] == ("up_next", "bot")
    if signs_in == "plan":
        report(api, box, ["ops"], codex="missing")
        assert says(api, check)[:2] == ("up_next", "bot"), "its key pays, so the computer's own sign-in is not needed"

    with api.app.state.store.transaction() as c:
        if held == "usage_limit":
            login = ("", login_holds.subscription_login(codex)) if codex else (box["runner_id"], "")
            login_holds.record(c, *login, "codex", H.now(), error="usage limit reached")
        elif held == "sign_in":
            c.execute("UPDATE model_subscriptions SET status='needs_reconnect' WHERE id=?", (codex,))
    status, state, line = says(api, check)
    assert (status, state) == ("paused", "paused")
    assert {"usage_limit": task_wakes.USAGE_LIMIT, "sign_in": task_wakes.PAYER_WAIT}[held] in line
    assert says(api, other)[:2] == ("up_next", "bot"), "its own plan has room"
    with api.app.state.store.read() as c:
        assert task_wakes.cannot_run(c, "bot:ops") is None
        assert [w.state for w in waiting_on.waiting_on(c, check)] == [waiting_on.BOT], "what the engine reads"


@pytest.mark.parametrize("signs_in", ["plan", "computer"])
def test_a_list_reads_its_agents_queued_turns_together_and_says_the_same_as_task_by_task(api, signs_in):
    """A list asks of each task whether its agent's turn there is held. Ten more tasks, half of them with a model of
    their own, add only each check's read of its own model (check_models.prime), and each answer is the one its own
    page gives."""
    from backend.tests.helpers.check_models import parent_turn
    from backend.tests.helpers.statement_scope import measuring, recorder

    setup(api)
    box, _, running = parent_turn(api)
    company(api)
    assign(api, box, "cpo")
    picks = {}
    if signs_in == "plan":  # a company key would pay for the checks of a signed-out computer too
        claude, codex = add(api)["id"], add(api, "openai_key", "sk-acme-fake-test-key-123456")["id"]
        picks = {
            "claude": {"kind": "plan", "subscription_id": claude},
            "codex": {"kind": "key", "subscription_id": codex},
        }
    for bot in ("ops", "cpo"):
        put(api, f"bots/{bot}/subscriptions", {"subscriptions": picks})
    report(api, box, ["ops", "cpo"], codex=True)
    store = api.app.state.store
    checks, others = [], []
    for i in range(7):
        review = {"owner": "ops", "title": f"Review part {i}", "body": "Review it.", "check_model": "codex"}
        checks.append(post(api, "tasks", {**review, "parent": running["task"]["id"]}, running["token"])["id"])
        others.append(post(api, "tasks", {"owner": "cpo", "title": f"Read part {i}", "body": "Read."})["id"])
        post(api, f"tasks/{others[-1]}/model", {"model": "claude-haiku-5-5", "effort": "low", "harness": "claude"})
    if signs_in == "computer":
        report(api, box, ["ops", "cpo"], codex="missing")  # nothing is at a limit: only the sign-in holds the checks
    else:
        with store.transaction() as c:
            login_holds.record(c, "", login_holds.subscription_login(codex), "codex", H.now(), error="limit reached")

    def together(ids):
        with store.read_transaction() as c:
            seen = []
            c.set_trace_callback(recorder(seen))
            with measuring(seen):
                waits = H.task_waits(c, ids)
            c.set_trace_callback(None)
        return {tid: waits[tid][0].state for tid in ids}, [s for s in seen if "FROM task_check_models m" not in s]

    states, few = together([*checks[:2], *others[:2]])
    assert states == {**dict.fromkeys(checks[:2], "paused"), **dict.fromkeys(others[:2], "bot")}
    states, many = together([*checks, *others])
    assert states == {**dict.fromkeys(checks, "paused"), **dict.fromkeys(others, "bot")}
    assert few and len(many) == len(few)
    for tid, state in states.items():
        with store.read_transaction() as c:
            assert H.task_waits(c, [tid])[tid][0].state == state


def test_a_login_held_elsewhere_does_not_pause_an_agent_on_no_computer(api, caplog):
    """An agent that runs on its own host has no Tico computer: a usage limit on some computer's login says nothing of
    its queued turn."""
    from backend import queue_refusals

    setup(api)
    box = machine(api)
    task = post(api, "tasks", {"owner": "cpo", "title": "Read the notes", "body": "Read them."})["id"]
    with api.app.state.store.transaction() as c:
        login_holds.record(c, box["runner_id"], "", "claude", H.now(), error="usage limit reached")
        assert not c.execute("SELECT 1 FROM assignments WHERE bot='cpo'").fetchone()
        assert queue_refusals._task_jobs(c, "cpo").get(task), "its turn is queued"
        assert queue_refusals.task_hold(c, "cpo", task, limited=False) is None
    assert "task usage limit check" not in caplog.text, "answered, not failed"


def test_one_payers_hold_does_not_hide_a_different_review_queue(api, monkeypatch):
    from backend import execution, start_places

    setup(api)
    company(api)
    available = add(api)["id"]
    box = machine(api)
    assign(api, box, "cpo")
    for bot in ("ops", "cpo"):
        on(api, bot, "claude", "claude-sonnet-5-5")
    choose(api, "ops", {"kind": "pool", "person": "ben"})
    choose(api, "cpo", {"kind": "plan", "subscription_id": available})
    report(api, box, ["ops", "cpo"])
    for i in range(3):
        post(api, "chat/ops", {"text": f"Waiting on its own provider {i}"})
    post(api, "chat/cpo", {"text": "Independent review"})
    monkeypatch.setattr(execution, "PRIME_QUEUED", 2)
    store = api.app.state.store
    with store.read() as c:
        counts = start_places.summary(c, box["runner_id"], store.settings)
    assert counts["queued"] == 3, counts
    assert [(w["code"], w["count"]) for w in counts["waits"]] == [("payer_wait", 1)]
    assert claim(api, box)["bot"] == "cpo"


@pytest.mark.parametrize(
    "said, refused",
    [
        ("Invalid API key · Fix external API key", True),
        ("Incorrect API key provided: sk-proj-0000", True),
        ("unexpected status 401 Unauthorized: invalid_api_key", True),
        ("API key expired. Please renew the API key.", True),
        ("Invalid API key · Please run /login", False),
        ("You've hit your weekly limit · resets 3pm", False),
    ],
)
def test_a_refused_api_key_is_not_called_a_usage_limit(api, said, refused):
    setup(api)
    key = add(api, "anthropic_key", "sk-ant-synthetic-test-key-0000", name="Company key")["id"]
    choose(api, "ops", {"kind": "key", "subscription_id": key})
    with api.app.state.store.transaction() as c:
        login_holds.record(c, "", login_holds.subscription_login(key), "claude", H.now(), error=said)
        wait = paid_by.resolve(c, "ops", "claude", "sonnet")
    assert wait.subscription is None and wait.until
    assert ("the provider refused this API key" in wait.reason) is refused, wait.reason
    assert ("next reset" in wait.reason) is not refused


def test_a_computers_queued_work_is_read_together_and_says_the_same_as_job_by_job(api):
    """The computers page asks why each queued job waits. The jobs' messages, chats, sessions and payers are read once
    for all of them, so each job more adds its task's two one-row reads and nothing else."""
    from backend import start_places

    setup(api)
    company(api)
    available = add(api)["id"]
    box = machine(api)
    assign(api, box, "cpo")
    for bot in ("ops", "cpo"):
        on(api, bot, "claude", "claude-sonnet-5-5")
    choose(api, "ops", {"kind": "pool", "person": "ben"})
    choose(api, "cpo", {"kind": "plan", "subscription_id": available})
    report(api, box, ["ops", "cpo"])
    store = api.app.state.store

    def ask(n):
        for i in range(n):
            for bot in ("ops", "cpo"):
                task = post(api, "tasks", {"title": f"Check {bot} {i} of {n}", "body": "Check.", "owner": bot})["id"]
                post(api, f"tasks/{task}/comments", {"text": "Please look."})
        with store.read() as c:
            alone = start_places.summary(c, box["runner_id"], store.settings)
        with store.read_transaction() as c:
            seen = []
            c.set_trace_callback(seen.append)
            together = start_places.summary(c, box["runner_id"], store.settings)
            c.set_trace_callback(None)
        assert together == alone
        return together, len(seen)

    ask(1)
    few, statements = ask(1)
    many, more = ask(6)
    assert many["queued"] > few["queued"] and many["waits"][0]["count"] > few["waits"][0]["count"], (few, many)
    assert more - statements <= 2 * 12 + 2, (statements, more)  # 12 jobs more
