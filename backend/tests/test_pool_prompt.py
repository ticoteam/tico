"""Behavioral tests for personal subscription pool eligibility and turn handoff (backend/pool_prompt.py)."""

import json
from datetime import datetime, timedelta, timezone

from backend import agent_subscriptions, pool_prompt, login_holds, plan_exits, providers, runner_online
from backend import subscription_refresh as SR
from backend.auth import Identity
from backend.store import H, encode
from backend.tests.helpers.api import post, put
from backend.tests.helpers.claude_login import access, full, refresh
from backend.tests.helpers.credentials import setup
from backend.tests.helpers.model_subscriptions import OTHER, TOKEN, add, codex_file, company

ANA, BEN = "human:ana", "human:ben"
MODEL = "claude-haiku-5-5"
CODEX_MODEL = "gpt-6-luna"
AGY_MODEL = "gemini-4-neon"
SYNTHETIC_API_KEY = "sk-ant-api03-synthetic-test-key-000000000000"
SYNTHETIC_OPENAI_KEY = "sk-proj-synthetic-openai-key-000000000000"
AGY_VALUE = json.dumps(
    {"token": {"access_token": "ya29.synthetic-access-token-0123456789", "expiry": "2099-01-01T00:00:00Z"}}
)
FULL_CAPS = [
    "attempt_credentials_v1",
    "claude_login_v1",
    "model_subscriptions_v1",
    pool_prompt.LEGACY_CLAUDE_CAPABILITY,
]
V2_CAPS = [*FULL_CAPS, pool_prompt.LEGACY_V2_CAPABILITY, "antigravity_acp_v1", "model_exit_codex_v1"]
TOKEN_ONLY_CAPS = ["attempt_credentials_v1", "model_subscriptions_v1", pool_prompt.LEGACY_CLAUDE_CAPABILITY]


def _enroll_personal(
    api,
    operator="ana",
    label="Mac",
    platform="linux",
    caps=FULL_CAPS,
    installed=True,
    *,
    runtimes=None,
    harnesses=None,
):
    code = post(api, "enrollments", {"operator": operator})["code"]
    m = post(api, "runners/enroll", {"code": code, "label": label, "platform": platform})
    readiness = {
        "schema_version": 1,
        "runtimes": runtimes
        if runtimes is not None
        else {"claude": {"installed": installed, "authenticated": "missing"}},
    }
    if harnesses is not None:
        readiness["harnesses"] = harnesses
    post(
        api,
        "runners/heartbeat",
        {"version": "test", "platform": platform, "capabilities": list(caps), "readiness": readiness},
        token=m["token"],
    )
    return m


def _connect_antigravity(api, runner_info, *, token="ana-test"):
    login = post(api, "model-subscriptions/connect", {"kind": "antigravity_login"}, token=token)
    done = post(api, f"runner-logins/{login['id']}/subscription", {"value": AGY_VALUE}, runner_info["token"])
    assert done["state"] == "done"
    with api.app.state.store.read() as c:
        row = c.execute(
            "SELECT id FROM model_subscriptions WHERE kind='antigravity_login' ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
    return str(row["id"])


def _hold_plan(c, sid, until_iso, *, error="rate limit"):
    login_holds._save(
        c,
        {
            "runner_id": "",
            "profile": login_holds.subscription_login(sid),
            "runtime": "claude",
            "until": until_iso,
            "error": error,
            "streak": 1,
        },
    )


def _set_usage(c, sid, used, reset, *, window="reading"):
    key = SR.plan_key(sid)
    payload = {window: {"used_percent": used, "resets_at": reset.isoformat(), "reported_at": H.now()}}
    c.execute("INSERT OR REPLACE INTO registry_metadata(key,value) VALUES(?,?)", (key, encode(payload)))


def test_model_choices_stable_direct_all_subscription_runtimes_haiku_first():
    assert pool_prompt.PLAN_POOL == "claude-plan"
    assert pool_prompt.CAPABILITY == "pool_prompt_v1"
    assert pool_prompt.LEGACY_CLAUDE_CAPABILITY == "inbox_rewrites_v1"
    assert pool_prompt.LEGACY_V2_CAPABILITY == "inbox_rewrites_v2"
    choices = pool_prompt.model_choices()
    assert choices
    assert choices[0] == {"id": "claude-haiku-5-5", "name": "Claude Haiku 5.5", "runtime": "claude"}
    ids = [c["id"] for c in choices]
    runtimes = {c["runtime"] for c in choices}
    assert runtimes == {"claude", "codex", "antigravity"}
    assert "claude-haiku-4-5" not in ids
    assert "gpt-6-astra" not in ids
    assert "tico-low-1.0" not in ids
    assert CODEX_MODEL in ids and AGY_MODEL in ids

    for item in choices:
        row = providers.MODEL_BY_ID[item["id"]]
        assert row["runtime"] == item["runtime"]
        assert row["provider"] == providers.runtime_provider(item["runtime"])
        assert not row.get("deprecated") and not row.get("held") and not row.get("meeting")
        if item["runtime"] == "claude":
            assert item["name"].startswith("Claude ")
        elif item["runtime"] == "codex":
            assert item["name"].startswith("GPT ")
        else:
            assert item["name"].startswith("Gemini ")

    codex_only = pool_prompt.model_choices(runtimes=("codex",))
    assert codex_only and all(c["runtime"] == "codex" for c in codex_only)
    agy_only = pool_prompt.model_choices(runtimes=("antigravity",))
    assert agy_only and all(c["runtime"] == "antigravity" for c in agy_only)


def test_has_plan_personal_subscription_runtimes_pool_name_and_identity_boundaries(api):
    setup(api)
    company(api)
    store = api.app.state.store
    ana = Identity(ANA, "owner", email="ana@acme.example")
    ben = Identity(BEN, "human", email="ben@acme.example")

    # Non-plan API keys, company plans, and teammate plans never count.
    add(api, "anthropic_key", SYNTHETIC_API_KEY, name="Ben Key", token="ben-test")
    add(api, "openai_key", SYNTHETIC_OPENAI_KEY, name="Ben OpenAI Key", token="ben-test")
    company_sub = add(api, "claude_token", OTHER, name="Company Plan", token="ana-test")["id"]
    with store.transaction() as c:
        c.execute("UPDATE model_subscriptions SET owner_id='' WHERE id=?", (company_sub,))
        assert not pool_prompt.has_plan(c, ben)
        assert not pool_prompt.has_plan(c, ana)
        assert pool_prompt.connected_runtimes(c, ben) == frozenset()

    # Personal codex_login counts for codex only (not claude or antigravity).
    codex_sub = add(api, "codex_login", codex_file(email="ben@acme.example"), name="Ben Codex", token="ben-test")["id"]
    with store.transaction() as c:
        assert pool_prompt.has_plan(c, ben)
        assert pool_prompt.has_plan(c, ben, runtime="codex")
        assert not pool_prompt.has_plan(c, ben, runtime="claude")
        assert not pool_prompt.has_plan(c, ben, runtime="antigravity")
        assert pool_prompt.connected_runtimes(c, ben) == frozenset({"codex"})
        assert pool_prompt.pool_name(c, ana) == "Ana's pool"
        assert pool_prompt.pool_name(c, ben) == "Ben's pool"
        # Email stored as name never leaks into the pool display name.
        c.execute("UPDATE humans SET name='ben@acme.example' WHERE id='ben'")
        assert pool_prompt.pool_name(c, ben) == "A teammate's pool"
        c.execute("UPDATE humans SET name='Ben' WHERE id='ben'")
        c.execute("DELETE FROM model_subscriptions WHERE id=?", (codex_sub,))

    # Teammate's personal plan does not count for Ben, even if Ben is an admin.
    ana_plan = add(api, "claude_token", TOKEN, name="Ana Plan", token="ana-test")["id"]
    with store.read() as c:
        assert pool_prompt.has_plan(c, ana)
        assert not pool_prompt.has_plan(c, ben)
        # Ambient support, bot, view, runner, service, and delegated non-assistant identities excluded.
        assert not pool_prompt.has_plan(c, Identity("human:tico-support", "human", support="app"))
        assert not pool_prompt.has_plan(c, Identity(ANA, "owner", support="full"))
        assert not pool_prompt.has_plan(c, Identity("bot:ops", "bot"))
        assert not pool_prompt.has_plan(c, Identity(ANA, "owner", view="v1"))
        assert not pool_prompt.has_plan(c, Identity(ANA, "owner", via="botops"))
        assert not pool_prompt.has_plan(c, Identity(ANA, "owner", via="tools-owner"))
        assert not pool_prompt.has_plan(c, Identity(ANA, "owner", via="comment"))
        assert not pool_prompt.has_plan(c, Identity(ANA, "owner", task_actor="bot:ops"))
        assert not pool_prompt.has_plan(c, Identity(ANA, "owner", scope="tasks"))
        assert not pool_prompt.has_plan(c, Identity(ANA, "owner", agent_token=True))
        assert not pool_prompt.has_plan(c, Identity("runner:r1", "runner", runner_id="r1"))
        assert not pool_prompt.has_plan(c, None)
        assert not pool_prompt.has_plan(c, ANA)

    # Temporarily held plan still counts for has_plan; needs_reconnect or computer-local does not.
    with store.transaction() as c:
        until = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        _hold_plan(c, ana_plan, until)
        assert pool_prompt.has_plan(c, ana)
        c.execute("UPDATE model_subscriptions SET status='needs_reconnect' WHERE id=?", (ana_plan,))
        assert not pool_prompt.has_plan(c, ana)
        # Computer-local credential never counts as a portable personal plan.
        c.execute("UPDATE model_subscriptions SET status='working' WHERE id=?", (ana_plan,))
        cid = c.execute("SELECT credential_id FROM model_subscriptions WHERE id=?", (ana_plan,)).fetchone()[0]
        c.execute("UPDATE credentials SET source='computer:r-local' WHERE id=?", (cid,))
        assert not pool_prompt.has_plan(c, ana)

    # Personal claude_login counts even when temporarily expired (status still working).
    ben_login = add(
        api, "claude_login", full(email="ben@acme.example", minutes=60), name="Ben Login", token="ben-test"
    )["id"]
    with store.transaction() as c:
        c.execute(
            "UPDATE claude_logins SET access_expires_at=? WHERE subscription_id=?",
            (H.shift(H.now(), seconds=-300), ben_login),
        )
        assert pool_prompt.has_plan(c, ben)
        # Left / sign-in-off human excluded.
        c.execute(
            "INSERT OR REPLACE INTO registry_metadata(key,value) VALUES('people',?)",
            (encode({"people": [{"id": "ben", "sign_in": False}]}),),
        )
        assert not pool_prompt.has_plan(c, ben)
        c.execute(
            "INSERT OR REPLACE INTO registry_metadata(key,value) VALUES('people',?)",
            (encode({"people": [{"id": "ben", "hidden": True}]}),),
        )
        assert not pool_prompt.has_plan(c, ben)


def test_claude_token_and_claude_login_eligibility_and_lease_handoff(api):
    setup(api)
    company(api)
    store, vault = api.app.state.store, api.app.state.vault

    m_full = _enroll_personal(api, operator="ana", label="Full Runner", caps=FULL_CAPS)
    m_tok = _enroll_personal(api, operator="ana", label="Token Runner", caps=TOKEN_ONLY_CAPS)

    # Full claude_login: only runner with claude_login_v1 is eligible; lease strips refreshToken (no refresh).
    login_id = add(api, "claude_login", full(email="ana@acme.example", n=7, minutes=120), name="Ana Full")["id"]
    with store.read() as c:
        assert pool_prompt.eligible_runner_ids(c, ANA, MODEL) == [m_full["runner_id"]]
        assert pool_prompt.turn_subscription(c, vault, ANA, MODEL, m_tok["runner_id"]) is None
        leased = pool_prompt.turn_subscription(c, vault, ANA, MODEL, m_full["runner_id"])
        assert leased is not None
        assert leased["id"] == login_id
        assert leased["kind"] == "claude_login"
        assert leased["runtime"] == "claude"
        assert leased["billing"] == "subscription"
        assert leased["file"] == ".credentials.json"
        assert leased["home_env"] == "CLAUDE_CONFIG_DIR"
        parsed = json.loads(leased["value"])
        assert parsed["claudeAiOauth"]["accessToken"] == access(7)
        assert "refreshToken" not in parsed["claudeAiOauth"]
        assert refresh(7) not in leased["value"]
        # Gateway / non-Claude / deprecated / unconnected-runtime models are always refused (no substitution).
        for bad_model in ("tico-low-1.0", CODEX_MODEL, AGY_MODEL, "claude-haiku-4-5", "", "bogus"):
            assert pool_prompt.eligible_runner_ids(c, ANA, bad_model) == []
            assert pool_prompt.turn_subscription(c, vault, ANA, bad_model, m_full["runner_id"]) is None

    # Adding a claude_token makes the token-only runner eligible too, leasing the token for it.
    tok_id = add(api, "claude_token", TOKEN, name="Ana Token")["id"]
    with store.read() as c:
        eligible = set(pool_prompt.eligible_runner_ids(c, ANA, MODEL))
        assert eligible == {m_full["runner_id"], m_tok["runner_id"]}
        leased_tok = pool_prompt.turn_subscription(c, vault, ANA, MODEL, m_tok["runner_id"])
        assert leased_tok is not None
        assert leased_tok["id"] == tok_id
        assert leased_tok["kind"] == "claude_token"
        assert leased_tok["env"] == "CLAUDE_CODE_OAUTH_TOKEN"
        assert leased_tok["value"] == TOKEN
        assert pool_prompt.turn_subscription(c, None, ANA, MODEL, m_tok["runner_id"]) is None


def test_runner_boundaries_owned_preference_cloud_hosted_and_hard_denials(api):
    setup(api)
    company(api)
    store, vault = api.app.state.store, api.app.state.vault

    ana_plan = add(api, "claude_token", TOKEN, name="Ana Plan", token="ana-test")["id"]
    company_plan = add(api, "claude_token", OTHER, name="Company Plan", token="ana-test")["id"]
    add(api, "anthropic_key", SYNTHETIC_API_KEY, name="Ben Key", token="ben-test")
    with store.transaction() as c:
        c.execute("UPDATE model_subscriptions SET owner_id='' WHERE id=?", (company_plan,))

    m_ok = _enroll_personal(api, operator="ana", label="Owned Personal")
    m_no_cli = _enroll_personal(api, operator="ana", label="No Claude CLI", installed=False)
    m_no_cap = _enroll_personal(
        api, label="No Attempt Cap", caps=["model_subscriptions_v1", pool_prompt.LEGACY_CLAUDE_CAPABILITY]
    )
    m_no_sub_cap = _enroll_personal(
        api, label="No Sub Cap", caps=["attempt_credentials_v1", pool_prompt.LEGACY_CLAUDE_CAPABILITY]
    )
    m_no_rewrite_cap = _enroll_personal(
        api, label="No Rewrite Cap", caps=["attempt_credentials_v1", "model_subscriptions_v1"]
    )
    m_offline = _enroll_personal(api, operator="ana", label="Offline")
    m_revoked = _enroll_personal(api, operator="ana", label="Revoked")
    m_cloud_own = _enroll_personal(api, operator="ana", label="Dedicated Cloud")
    m_cloud_shared = _enroll_personal(api, operator="ana", label="Shared Cloud Base")
    m_cloud_stopped = _enroll_personal(api, operator="ana", label="Stopped Cloud")
    m_cloud_burst = _enroll_personal(api, operator="ana", label="Burst Cloud")
    m_cloud_replace = _enroll_personal(api, operator="ana", label="Cloud Replacement")
    m_hosted = _enroll_personal(api, operator="ana", label="Hosted Machine")
    m_ben = _enroll_personal(api, operator="ben", label="Ben Shared")

    with store.transaction() as c:
        stale = H.shift(runner_online.cutoff(), seconds=-30)
        c.execute("UPDATE runner_states SET last_seen_at=? WHERE runner_id=?", (stale, m_offline["runner_id"]))
        c.execute("UPDATE runners SET revoked_at=? WHERE id=?", (H.now(), m_revoked["runner_id"]))
        c.execute("UPDATE runners SET accepts_member_bots=0 WHERE id=?", (m_cloud_own["runner_id"],))
        c.execute(
            "UPDATE runners SET accepts_member_bots=1 WHERE id IN (?,?)",
            (m_cloud_shared["runner_id"], m_ben["runner_id"]),
        )
        c.execute(
            "INSERT INTO cloud_machines(bot,runner_id,state) VALUES('ops',?,'running')",
            (m_cloud_own["runner_id"],),
        )
        c.execute(
            "INSERT INTO cloud_machines(bot,runner_id,state) VALUES('_shared',?,'running')",
            (m_cloud_shared["runner_id"],),
        )
        c.execute(
            "INSERT INTO cloud_machine_codes(code_hash,bot,created_at) VALUES('shared-code','_shared',?)",
            (H.now(),),
        )
        c.execute(
            "INSERT INTO enrollments(code_hash,owner_id,expires_at,consumed_at,runner_id) "
            "VALUES('shared-code','ana',?,?,?)",
            (H.now(), H.now(), m_cloud_shared["runner_id"]),
        )
        c.execute(
            "INSERT INTO cloud_machines(bot,runner_id,state) VALUES('stopped-bot',?,'stopped')",
            (m_cloud_stopped["runner_id"],),
        )
        c.execute(
            "INSERT INTO cloud_machines(bot,runner_id,state) VALUES('_burst:1',?,'running')",
            (m_cloud_burst["runner_id"],),
        )
        c.execute(
            "INSERT INTO cloud_machine_codes(code_hash,bot,created_at) VALUES('cm-code','ops',?)",
            (H.now(),),
        )
        c.execute(
            "INSERT INTO enrollments(code_hash,owner_id,expires_at,consumed_at,runner_id) "
            "VALUES('cm-code','ana',?,?,?)",
            (H.now(), H.now(), m_cloud_replace["runner_id"]),
        )
        c.execute(
            "INSERT INTO hosting_enrollments(request_id,code_hash,label) VALUES('req-1','h-code','Hosted')",
        )
        c.execute(
            "INSERT INTO enrollments(code_hash,owner_id,expires_at,consumed_at,runner_id) VALUES('h-code','ana',?,?,?)",
            (H.now(), H.now(), m_hosted["runner_id"]),
        )

    # 1. Own personal runner is preferred over owned cloud/hosted; invalid/stale/teammate runners are denied.
    with store.read() as c:
        assert pool_prompt.eligible_runner_ids(c, ANA, MODEL) == [m_ok["runner_id"]]
        for denied in (
            m_no_cli,
            m_no_cap,
            m_no_sub_cap,
            m_no_rewrite_cap,
            m_offline,
            m_revoked,
            m_cloud_own,
            m_cloud_shared,
            m_cloud_stopped,
            m_cloud_burst,
            m_cloud_replace,
            m_hosted,
            m_ben,
        ):
            assert pool_prompt.turn_subscription(c, vault, ANA, MODEL, denied["runner_id"]) is None
        # Ben has no personal plan: neither company plan, Ben's API key, nor Ana's plan/shared cloud is ever used.
        assert pool_prompt.eligible_runner_ids(c, BEN, MODEL) == []
        assert pool_prompt.turn_subscription(c, vault, BEN, MODEL, m_ben["runner_id"]) is None
        assert pool_prompt.turn_subscription(c, vault, BEN, MODEL, m_cloud_shared["runner_id"]) is None
        # Canonical 'human:<id>' live identity enforced; support/bot/bare ids rejected.
        for bad_person in ("ana", "bot:ops", "human:tico-support", "human:missing", ""):
            assert pool_prompt.eligible_runner_ids(c, bad_person, MODEL) == []
            assert pool_prompt.turn_subscription(c, vault, bad_person, MODEL, m_ok["runner_id"]) is None

    # 2. When personal runner goes offline, dedicated owned cloud is preferred over shared cloud/hosted (conservative).
    with store.transaction() as c:
        c.execute("UPDATE runner_states SET last_seen_at=? WHERE runner_id=?", (stale, m_ok["runner_id"]))
        assert pool_prompt.eligible_runner_ids(c, ANA, MODEL) == [m_cloud_own["runner_id"]]
        assert pool_prompt.turn_subscription(c, vault, ANA, MODEL, m_cloud_shared["runner_id"]) is None
        leased = pool_prompt.turn_subscription(c, vault, ANA, MODEL, m_cloud_own["runner_id"])
        assert leased is not None and leased["id"] == ana_plan

        # 3. When dedicated cloud is also offline, owned shared cloud base and owned hosted are eligible;
        # stale replacement, stopped cloud, burst cloud, and teammate's shared runner stay denied.
        c.execute("UPDATE runner_states SET last_seen_at=? WHERE runner_id=?", (stale, m_cloud_own["runner_id"]))
        assert set(pool_prompt.eligible_runner_ids(c, ANA, MODEL)) == {
            m_cloud_shared["runner_id"],
            m_hosted["runner_id"],
        }
        leased_shared = pool_prompt.turn_subscription(c, vault, ANA, MODEL, m_cloud_shared["runner_id"])
        leased_hosted = pool_prompt.turn_subscription(c, vault, ANA, MODEL, m_hosted["runner_id"])
        assert leased_shared is not None and leased_shared["id"] == ana_plan
        assert leased_hosted is not None and leased_hosted["id"] == ana_plan
        for denied in (m_cloud_stopped, m_cloud_burst, m_cloud_replace, m_ben):
            assert pool_prompt.turn_subscription(c, vault, ANA, MODEL, denied["runner_id"]) is None

        # 4. Holding a cloud machine (stopping/resizing) excludes it conservatively.
        c.execute(
            "UPDATE cloud_machines SET stop_until=? WHERE runner_id=?",
            (datetime.now(timezone.utc).timestamp() + 120, m_cloud_shared["runner_id"]),
        )
        assert pool_prompt.eligible_runner_ids(c, ANA, MODEL) == [m_hosted["runner_id"]]
        assert pool_prompt.turn_subscription(c, vault, ANA, MODEL, m_cloud_shared["runner_id"]) is None


def test_holds_probing_usage_windows_expired_and_workload_limits(api):
    setup(api)
    company(api)
    store, vault = api.app.state.store, api.app.state.vault

    m = _enroll_personal(api, operator="ana", label="Ana Mac")
    p1 = add(api, "claude_token", TOKEN, name="Plan 1")["id"]
    p2 = add(api, "claude_login", full(email="ana@acme.example", n=2, minutes=120), name="Plan 2")["id"]
    post(api, "chat/ops", {"text": "Ping"})
    soon = datetime.now(timezone.utc) + timedelta(hours=2)

    # 1. Usage window block on p1 shifts selection to p2; blocking both makes runner ineligible.
    with store.transaction() as c:
        _set_usage(c, p1, 99.5, soon)
        _set_usage(c, p2, 40.0, soon + timedelta(hours=1))
        leased = pool_prompt.turn_subscription(c, vault, ANA, MODEL, m["runner_id"])
        assert leased is not None and leased["id"] == p2

        # Expire p2's access token -> both unavailable, no refresh lease created.
        c.execute(
            "UPDATE claude_logins SET access_expires_at=? WHERE subscription_id=?",
            (H.shift(H.now(), seconds=-60), p2),
        )
        assert pool_prompt.eligible_runner_ids(c, ANA, MODEL) == []
        assert pool_prompt.turn_subscription(c, vault, ANA, MODEL, m["runner_id"]) is None
        lease_row = c.execute("SELECT lease_id FROM claude_logins WHERE subscription_id=?", (p2,)).fetchone()
        assert not (lease_row and lease_row["lease_id"])

        # Clear p1 usage block, then hold p1 -> unavailable; move hold into past with active probe -> probing skips p1.
        _set_usage(c, p1, 10.0, soon)
        _hold_plan(c, p1, soon.isoformat())
        assert pool_prompt.eligible_runner_ids(c, ANA, MODEL) == []
        assert pool_prompt.turn_subscription(c, vault, ANA, MODEL, m["runner_id"]) is None

        past = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
        job_row = c.execute("SELECT id,bot_id FROM jobs LIMIT 1").fetchone()
        job_id, bot_id = job_row["id"], job_row["bot_id"]
        c.execute("UPDATE jobs SET state='running' WHERE id=?", (job_id,))
        _hold_plan(c, p1, past)
        login_holds.take_probe(c, "", login_holds.subscription_login(p1), "claude", job_id)
        assert pool_prompt.eligible_runner_ids(c, ANA, MODEL) == []
        assert pool_prompt.turn_subscription(c, vault, ANA, MODEL, m["runner_id"]) is None

        # Clear hold, then hit max_live_turns workload cap on p1 -> unavailable.
        login_holds.clear(c, "", login_holds.subscription_login(p1), "claude")
        c.execute("UPDATE model_subscriptions SET max_live_turns=1 WHERE id=?", (p1,))
        assert pool_prompt.eligible_runner_ids(c, ANA, MODEL) == [m["runner_id"]]
        c.execute(
            "INSERT INTO attempts(id,job_id,bot_id,runner_id,state,lease_until,generation,token_hash,created_at,"
            "handed_runtime) VALUES('a-live',?,?,?,'running',?,1,'tok-live',?,'claude')",
            (job_id, bot_id, m["runner_id"], H.shift(H.now(), seconds=300), H.now()),
        )
        c.execute(
            "INSERT INTO attempt_subscriptions(attempt_id,runtime,subscription_id,revision,delivery) "
            "VALUES('a-live','claude',?,1,'claim')",
            (p1,),
        )
        assert agent_subscriptions.live_turns(c, [p1]).get(p1) == 1
        assert pool_prompt.has_plan(c, Identity(ANA, "owner"))
        assert pool_prompt.eligible_runner_ids(c, ANA, MODEL) == []
        assert pool_prompt.turn_subscription(c, vault, ANA, MODEL, m["runner_id"]) is None


def test_plan_exit_routing_enforced_when_configured(api, monkeypatch):
    setup(api)
    company(api)
    store, vault = api.app.state.store, api.app.state.vault

    m_exit = _enroll_personal(api, operator="ana", label="Exit Box")
    m_other = _enroll_personal(api, operator="ana", label="Other Box")
    m_cloud = _enroll_personal(api, operator="ana", label="Shared Cloud Base")
    with store.transaction() as c:
        c.execute(
            "INSERT INTO cloud_machines(bot,runner_id,state) VALUES('_shared',?,'running')",
            (m_cloud["runner_id"],),
        )
    plan_id = add(api, "claude_token", TOKEN, name="Ana Plan")["id"]

    # With plan_exit_routing disabled, both owned personal runners are eligible (preferred over owned cloud).
    with store.read() as c:
        assert set(pool_prompt.eligible_runner_ids(c, ANA, MODEL)) == {m_exit["runner_id"], m_other["runner_id"]}
        assert pool_prompt.turn_subscription(c, vault, ANA, MODEL, m_cloud["runner_id"]) is None

    # Enable plan_exit_routing and pin Ana's exit to m_exit (only m_exit is eligible; non-exit and cloud get no lease).
    monkeypatch.setattr(store.screen_sessions, "healthy", True)
    monkeypatch.setattr(store.screen_sessions, "model_online", lambda _: True)
    put(api, "settings/plan-exit-routing", {"enabled": True})
    put(api, "model-subscriptions/plan-exits/ana", {"runner_id": m_exit["runner_id"]})

    with store.read() as c:
        assert pool_prompt.eligible_runner_ids(c, ANA, MODEL) == [m_exit["runner_id"]]
        assert pool_prompt.turn_subscription(c, vault, ANA, MODEL, m_other["runner_id"]) is None
        assert pool_prompt.turn_subscription(c, vault, ANA, MODEL, m_cloud["runner_id"]) is None
        leased = pool_prompt.turn_subscription(c, vault, ANA, MODEL, m_exit["runner_id"])
        assert leased is not None and leased["id"] == plan_id and leased["value"] == TOKEN

    # When the explicitly configured exit goes offline, neither non-exit personal nor cloud works around it.
    with store.transaction() as c:
        stale = H.shift(runner_online.cutoff(), seconds=-30)
        c.execute("UPDATE runner_states SET last_seen_at=? WHERE runner_id=?", (stale, m_exit["runner_id"]))
        assert pool_prompt.eligible_runner_ids(c, ANA, MODEL) == []
        assert pool_prompt.turn_subscription(c, vault, ANA, MODEL, m_exit["runner_id"]) is None
        assert pool_prompt.turn_subscription(c, vault, ANA, MODEL, m_other["runner_id"]) is None
        assert pool_prompt.turn_subscription(c, vault, ANA, MODEL, m_cloud["runner_id"]) is None

    # When the configured exit is cleared (runner_id = NULL) while routing is enabled, personal stays blocked
    # and owned cloud runs direct per docs/computers.md.
    with store.transaction() as c:
        plan_exits.clear(c, "ana")
        assert pool_prompt.eligible_runner_ids(c, ANA, MODEL) == [m_cloud["runner_id"]]
        assert pool_prompt.turn_subscription(c, vault, ANA, MODEL, m_other["runner_id"]) is None
        leased_cloud = pool_prompt.turn_subscription(c, vault, ANA, MODEL, m_cloud["runner_id"])
        assert leased_cloud is not None and leased_cloud["id"] == plan_id and leased_cloud["value"] == TOKEN


def test_owned_cloud_shared_base_with_plan_exit_routing_on_and_no_personal_exit(api, monkeypatch):
    """Regression: owned online Tico cloud shared base runs direct with plan-exit routing ON and no personal exit."""
    setup(api)
    company(api)
    store, vault = api.app.state.store, api.app.state.vault

    # Only runner in the workspace is Ana's registered online Tico cloud shared base (no personal computer / exit).
    m_shared = _enroll_personal(api, operator="ana", label="Shared cloud machine")
    with store.transaction() as c:
        c.execute("UPDATE runners SET accepts_member_bots=1 WHERE id=?", (m_shared["runner_id"],))
        c.execute(
            "INSERT INTO cloud_machines(bot,runner_id,state) VALUES('_shared',?,'running')",
            (m_shared["runner_id"],),
        )
        c.execute(
            "INSERT INTO cloud_machine_codes(code_hash,bot,created_at) VALUES('base-code','_shared',?)",
            (H.now(),),
        )
        c.execute(
            "INSERT INTO enrollments(code_hash,owner_id,expires_at,consumed_at,runner_id) "
            "VALUES('base-code','ana',?,?,?)",
            (H.now(), H.now(), m_shared["runner_id"]),
        )

    ana_plan = add(api, "claude_token", TOKEN, name="Ana Plan", token="ana-test")["id"]
    company_plan = add(api, "claude_token", OTHER, name="Company Plan", token="ana-test")["id"]
    add(api, "anthropic_key", SYNTHETIC_API_KEY, name="Company Key", token="ana-test")
    with store.transaction() as c:
        c.execute("UPDATE model_subscriptions SET owner_id='' WHERE id=?", (company_plan,))

    monkeypatch.setattr(store.screen_sessions, "healthy", True)
    put(api, "settings/plan-exit-routing", {"enabled": True})

    with store.read() as c:
        assert plan_exits.enabled(c) is True
        assert c.execute("SELECT runner_id FROM plan_exits WHERE person_id='ana'").fetchone() is None

        assert pool_prompt.eligible_runner_ids(c, ANA, MODEL) == [m_shared["runner_id"]]
        leased = pool_prompt.turn_subscription(c, vault, ANA, MODEL, m_shared["runner_id"])
        assert leased is not None
        assert leased["id"] == ana_plan
        assert leased["value"] == TOKEN

        # No Gateway fallback.
        assert pool_prompt.eligible_runner_ids(c, ANA, "tico-low-1.0") == []
        assert pool_prompt.turn_subscription(c, vault, ANA, "tico-low-1.0", m_shared["runner_id"]) is None

        # Admin teammate Ben gets zero access to Ana's shared cloud base and zero fallback to company plan / API key.
        assert pool_prompt.eligible_runner_ids(c, BEN, MODEL) == []
        assert pool_prompt.turn_subscription(c, vault, BEN, MODEL, m_shared["runner_id"]) is None

    # Even once admin Ben adds his own personal Claude plan, Ana's shared cloud base stays hard-denied to Ben.
    add(api, "claude_token", OTHER, name="Ben Plan", token="ben-test")
    with store.read() as c:
        assert pool_prompt.eligible_runner_ids(c, BEN, MODEL) == []
        assert pool_prompt.turn_subscription(c, vault, BEN, MODEL, m_shared["runner_id"]) is None


def test_rollout_older_runners_without_rewrite_or_subscription_cap_do_not_preempt_upgraded_computer(api, monkeypatch):
    """Older personal runners lacking `inbox_rewrites_v1` cannot preempt an upgraded computer or bypass via exit pin."""
    assert pool_prompt.LEGACY_CLAUDE_CAPABILITY == "inbox_rewrites_v1"
    setup(api)
    company(api)
    store, vault = api.app.state.store, api.app.state.vault
    plan_id = add(api, "claude_token", TOKEN, name="Ana Plan", token="ana-test")["id"]
    old = _enroll_personal(api, label="Old No Rewrite", caps=FULL_CAPS[:-1])
    upgraded = _enroll_personal(api, label="Upgraded Cloud", caps=FULL_CAPS)
    with store.transaction() as c:
        c.execute("UPDATE runners SET accepts_member_bots=0 WHERE id=?", (upgraded["runner_id"],))
        c.execute("INSERT INTO cloud_machines(bot,runner_id,state) VALUES('ops',?,'running')", (upgraded["runner_id"],))
        assert pool_prompt.eligible_runner_ids(c, ANA, MODEL) == [upgraded["runner_id"]]
        assert pool_prompt.turn_subscription(c, vault, ANA, MODEL, old["runner_id"]) is None
        assert (pool_prompt.turn_subscription(c, vault, ANA, MODEL, upgraded["runner_id"]) or {}).get("id") == plan_id

    monkeypatch.setattr(store.screen_sessions, "healthy", True)
    monkeypatch.setattr(store.screen_sessions, "model_online", lambda _: True)
    put(api, "settings/plan-exit-routing", {"enabled": True})
    put(api, "model-subscriptions/plan-exits/ana", {"runner_id": old["runner_id"]})
    with store.read() as c:
        assert pool_prompt.eligible_runner_ids(c, ANA, MODEL) == []
        assert pool_prompt.turn_subscription(c, vault, ANA, MODEL, old["runner_id"]) is None
        assert pool_prompt.turn_subscription(c, vault, ANA, MODEL, upgraded["runner_id"]) is None


def test_codex_and_antigravity_eligibility_v2_cap_lease_catalog_and_plan_exits(api, monkeypatch):
    setup(api)
    company(api, enabled=("anthropic", "openai", "google"))
    store, vault = api.app.state.store, api.app.state.vault
    all_runtimes = {
        "claude": {"installed": True, "authenticated": "missing"},
        "codex": {"installed": True, "authenticated": "missing"},
        "antigravity": {"installed": True, "authenticated": "missing"},
    }
    good_harnesses = {
        "codex": {"installed": True, "version": "0.170.0"},
        "antigravity": {"installed": True, "version": "1.6.1"},
    }
    # v1-only runner (has inbox_rewrites_v1 + antigravity_acp_v1, lacks inbox_rewrites_v2).
    m_v1 = _enroll_personal(
        api,
        label="V1 Personal",
        caps=[*FULL_CAPS, "antigravity_acp_v1", "model_exit_codex_v1"],
        runtimes=all_runtimes,
        harnesses=good_harnesses,
    )
    # Old Antigravity runners: headless-only cap or agy < 1.5.30.
    m_agy_old_cap = _enroll_personal(
        api,
        label="Agy Old Cap",
        caps=[*FULL_CAPS, pool_prompt.LEGACY_V2_CAPABILITY, "antigravity_plan_v1"],
        runtimes={"antigravity": {"installed": True, "authenticated": "missing"}},
        harnesses={"antigravity": {"installed": True, "version": "1.6.1"}},
    )
    m_agy_old_cli = _enroll_personal(
        api,
        label="Agy Old CLI",
        caps=V2_CAPS,
        runtimes={"antigravity": {"installed": True, "authenticated": "missing"}},
        harnesses={"antigravity": {"installed": True, "version": "1.5.29"}},
    )
    # Upgraded v2 cloud runner (less preferred than personal for Claude, but the ONLY eligible box for Codex/Agy).
    m_v2 = _enroll_personal(api, label="V2 Cloud", caps=V2_CAPS, runtimes=all_runtimes, harnesses=good_harnesses)
    with store.transaction() as c:
        c.execute("UPDATE runners SET accepts_member_bots=0 WHERE id=?", (m_v2["runner_id"],))
        c.execute("INSERT INTO cloud_machines(bot,runner_id,state) VALUES('ops',?,'running')", (m_v2["runner_id"],))

    codex_id = add(api, "codex_login", codex_file(account="acct-7", refresh="r-7"), name="Ana Codex")["id"]
    agy_id = _connect_antigravity(api, m_v2, token="ana-test")
    claude_id = add(api, "claude_token", TOKEN, name="Ana Claude")["id"]

    with store.read() as c:
        # Claude still prefers personal v1 runner; Codex and Antigravity strictly skip v1 and incompatible boxes.
        assert pool_prompt.eligible_runner_ids(c, ANA, MODEL) == [m_v1["runner_id"]]
        assert pool_prompt.eligible_runner_ids(c, ANA, CODEX_MODEL) == [m_v2["runner_id"]]
        assert pool_prompt.eligible_runner_ids(c, ANA, AGY_MODEL) == [m_v2["runner_id"]]
        for bad_box in (m_v1, m_agy_old_cap, m_agy_old_cli):
            assert pool_prompt.turn_subscription(c, vault, ANA, AGY_MODEL, bad_box["runner_id"]) is None
    # A runner advertising only `pool_prompt_v1` (without legacy `inbox_rewrites_v1`/`v2`) is eligible for all 3 runtimes.
    m_pp = _enroll_personal(
        api,
        label="Pool Prompt Only",
        caps=[
            "attempt_credentials_v1",
            "claude_login_v1",
            "model_subscriptions_v1",
            pool_prompt.CAPABILITY,
            "antigravity_acp_v1",
            "model_exit_codex_v1",
        ],
        runtimes=all_runtimes,
        harnesses=good_harnesses,
    )
    with store.read() as c:
        for mdl in (MODEL, CODEX_MODEL, AGY_MODEL):
            assert m_pp["runner_id"] in pool_prompt.eligible_runner_ids(c, ANA, mdl)
            assert pool_prompt.turn_subscription(c, vault, ANA, mdl, m_pp["runner_id"]) is not None
    # Remove m_pp so the rest of the test asserts the v1/v2 matrix cleanly.
    with store.transaction() as c:
        c.execute("UPDATE runners SET revoked_at=? WHERE id=?", (H.now(), m_pp["runner_id"]))
        assert pool_prompt.turn_subscription(c, vault, ANA, CODEX_MODEL, m_v1["runner_id"]) is None

        # Codex lease matches stock `_lease_value(..., 'claim')`: chatgptAuthTokens, no refresh_token.
        codex_leased = pool_prompt.turn_subscription(c, vault, ANA, CODEX_MODEL, m_v2["runner_id"])
        assert codex_leased is not None
        assert codex_leased["id"] == codex_id
        assert codex_leased["runtime"] == "codex"
        assert codex_leased["kind"] == "codex_login"
        assert codex_leased["billing"] == "subscription"
        assert codex_leased["file"] == "auth.json"
        parsed_codex = json.loads(codex_leased["value"])
        assert parsed_codex["auth_mode"] == "chatgptAuthTokens"
        assert parsed_codex["tokens"] == {"access_token": "a-r-7", "account_id": "acct-7"}
        assert "r-7" not in parsed_codex["tokens"].get("refresh_token", "")
        assert "refresh_token" not in parsed_codex["tokens"]

        # Antigravity lease matches stock `_lease_value(..., 'claim')` for ACP.
        agy_leased = pool_prompt.turn_subscription(c, vault, ANA, AGY_MODEL, m_v2["runner_id"])
        assert agy_leased is not None
        assert agy_leased["id"] == agy_id
        assert agy_leased["runtime"] == "antigravity"
        assert agy_leased["kind"] == "antigravity_login"
        assert agy_leased["billing"] == "subscription"
        assert agy_leased["file"] == "antigravity-cli/antigravity-oauth-token"
        assert json.loads(agy_leased["value"]) == json.loads(AGY_VALUE)

        # Cross-runtime binding rejection.
        assert pool_prompt.plan_exit_binding(c, ANA, claude_id, m_v1["runner_id"], runtime="codex") is None
        assert pool_prompt.plan_exit_binding(c, ANA, codex_id, m_v2["runner_id"], runtime="antigravity") is None

    # Canonical listed active bot catalog: valid harness-reported Codex models are offered, while IDs the Rust runner
    # rejects (bad prefix or syntax) are filtered out of both choices and runtime acceptance.
    with store.transaction() as c:
        c.execute(
            "INSERT OR REPLACE INTO registry_metadata(key,value) VALUES(?,?)",
            (
                SR.plan_key(codex_id),
                encode(
                    {
                        "codex_models": [
                            {"slug": CODEX_MODEL, "display_name": "gpt 6 luna", "efforts": ["low", "high"]},
                            {"slug": "gpt-9-custom", "display_name": "gpt 9 custom", "efforts": ["low", "high"]},
                            {"slug": "custom-bad-prefix", "display_name": "bad prefix", "efforts": ["low"]},
                            {"slug": "gpt-9/bad", "display_name": "bad chars", "efforts": ["low"]},
                        ]
                    }
                ),
            ),
        )
    with store.read() as c:
        offered_codex = pool_prompt.model_choices(c, runtimes=("codex",))
        offered_ids = {m["id"] for m in offered_codex}
        assert {"id": "gpt-9-custom", "name": "GPT 9 Custom", "runtime": "codex"} in offered_codex
        assert "custom-bad-prefix" not in offered_ids and "gpt-9/bad" not in offered_ids
        assert pool_prompt.model_runtime(c, "gpt-9-custom") == "codex"
        assert pool_prompt.model_runtime(c, "custom-bad-prefix") is None
        assert pool_prompt.model_runtime(c, "gpt-9/bad") is None
        assert pool_prompt.eligible_runner_ids(c, ANA, "gpt-9-custom") == [m_v2["runner_id"]]

    # Plan-exit routing enforces Codex exit + model_exit_codex_v1 + Codex >= 0.170.0, while Antigravity is unpinned.
    m_exit = _enroll_personal(
        api,
        label="Codex Exit",
        caps=[*FULL_CAPS, pool_prompt.LEGACY_V2_CAPABILITY, "model_exit_codex_v1"],
        runtimes={"codex": {"installed": True, "authenticated": "missing"}},
        harnesses={"codex": {"installed": True, "version": "0.169.0"}},
    )
    monkeypatch.setattr(store.screen_sessions, "healthy", True)
    monkeypatch.setattr(store.screen_sessions, "model_online", lambda _: True)
    put(api, "settings/plan-exit-routing", {"enabled": True})
    put(api, "model-subscriptions/plan-exits/ana", {"runner_id": m_exit["runner_id"]})
    with store.read() as c:
        # Codex 0.169.0 fails plan_exits.carries; cloud m_v2 cannot bypass the pinned exit.
        assert pool_prompt.eligible_runner_ids(c, ANA, CODEX_MODEL) == []
        # Antigravity is not in plan_exits.PLAN_KINDS, so m_v2 remains eligible for Antigravity.
        assert pool_prompt.eligible_runner_ids(c, ANA, AGY_MODEL) == [m_v2["runner_id"]]
        agy_bind = pool_prompt.plan_exit_binding(c, ANA, agy_id, m_v2["runner_id"], runtime="antigravity")
        assert agy_bind is not None
        assert pool_prompt.complete_binding_valid(c, ANA, m_v2["runner_id"], agy_bind, runtime="antigravity")

    # Upgrade exit Codex to 0.170.0 -> now eligible and bound.
    post(
        api,
        "runners/heartbeat",
        {
            "version": "test",
            "platform": "linux",
            "capabilities": [*FULL_CAPS, pool_prompt.LEGACY_V2_CAPABILITY, "model_exit_codex_v1"],
            "readiness": {
                "schema_version": 1,
                "runtimes": {"codex": {"installed": True, "authenticated": "missing"}},
                "harnesses": {"codex": {"installed": True, "version": "0.170.0"}},
            },
        },
        token=m_exit["token"],
    )
    with store.read() as c:
        assert pool_prompt.eligible_runner_ids(c, ANA, CODEX_MODEL) == [m_exit["runner_id"]]
        leased_exit = pool_prompt.turn_subscription(c, vault, ANA, CODEX_MODEL, m_exit["runner_id"])
        assert leased_exit is not None and leased_exit["id"] == codex_id
        codex_bind = pool_prompt.plan_exit_binding(c, ANA, codex_id, m_exit["runner_id"], runtime="codex")
        assert codex_bind is not None and codex_bind.enabled is True
        assert pool_prompt.complete_binding_valid(c, ANA, m_exit["runner_id"], codex_bind, runtime="codex")


def test_codex_min_version_native_format_and_antigravity_minimum(api):
    setup(api)
    company(api, enabled=("openai", "google"))
    store, vault = api.app.state.store, api.app.state.vault

    # Codex readiness uses native `codex-cli X.Y.Z` format in runtimes (and/or harnesses); unknown fails closed.
    m_codex_new = _enroll_personal(
        api,
        label="Codex 0.179",
        caps=V2_CAPS,
        runtimes={"codex": {"installed": True, "authenticated": "missing", "version": "codex-cli 0.179.0"}},
    )
    m_codex_old = _enroll_personal(
        api,
        label="Codex 0.176",
        caps=V2_CAPS,
        runtimes={"codex": {"installed": True, "authenticated": "missing", "version": "codex-cli 0.176.0"}},
    )
    m_codex_pre = _enroll_personal(
        api,
        label="Codex 0.177-pre",
        caps=V2_CAPS,
        runtimes={"codex": {"installed": True, "authenticated": "missing", "version": "codex-cli 0.177.0-alpha.1"}},
    )
    m_codex_unknown = _enroll_personal(
        api,
        label="Codex Unknown",
        caps=V2_CAPS,
        runtimes={"codex": {"installed": True, "authenticated": "missing", "version": ""}},
    )
    # Antigravity requires >= 1.5.30 (1.5.30 pinned floor and locally exercised 1.6.1 pass; 1.5.15/1.5.29/unknown fail).
    m_agy_161 = _enroll_personal(
        api,
        label="Agy 1.6.1",
        caps=V2_CAPS,
        runtimes={"antigravity": {"installed": True, "authenticated": "missing", "version": "1.6.1"}},
        harnesses={"antigravity": {"installed": True, "version": "1.6.1"}},
    )
    _connect_antigravity(api, m_agy_161, token="ana-test")
    m_agy_1530 = _enroll_personal(
        api,
        label="Agy 1.5.30",
        caps=V2_CAPS,
        runtimes={"antigravity": {"installed": True, "authenticated": "missing", "version": "1.5.30"}},
        harnesses={"antigravity": {"installed": True, "version": "1.5.30"}},
    )
    m_agy_1515 = _enroll_personal(
        api,
        label="Agy 1.5.15",
        caps=V2_CAPS,
        runtimes={"antigravity": {"installed": True, "authenticated": "missing", "version": "1.5.15"}},
        harnesses={"antigravity": {"installed": True, "version": "1.5.15"}},
    )
    m_agy_unknown = _enroll_personal(
        api,
        label="Agy Unknown",
        caps=V2_CAPS,
        runtimes={"antigravity": {"installed": True, "authenticated": "missing"}},
        harnesses={"antigravity": {"installed": True, "version": ""}},
    )

    add(api, "codex_login", codex_file(account="acct-9", refresh="r-9"), name="Ana Codex")

    with store.read() as c:
        # gpt-6.3-astra has codex_min_version 0.177.0 -> only codex-cli 0.179.0 qualifies.
        assert pool_prompt.eligible_runner_ids(c, ANA, "gpt-6.3-astra") == [m_codex_new["runner_id"]]
        for denied in (m_codex_old, m_codex_pre, m_codex_unknown):
            assert pool_prompt.turn_subscription(c, vault, ANA, "gpt-6.3-astra", denied["runner_id"]) is None
        # gpt-6-luna has codex_min_version 0.155.0 -> 0.176, 0.177-alpha.1, 0.179 qualify; unknown still fails closed.
        assert set(pool_prompt.eligible_runner_ids(c, ANA, CODEX_MODEL)) == {
            m_codex_new["runner_id"],
            m_codex_old["runner_id"],
            m_codex_pre["runner_id"],
        }
        assert pool_prompt.turn_subscription(c, vault, ANA, CODEX_MODEL, m_codex_unknown["runner_id"]) is None
        # Antigravity: 1.5.30 and 1.6.1 qualify; 1.5.15 and unknown fail closed.
        assert set(pool_prompt.eligible_runner_ids(c, ANA, AGY_MODEL)) == {
            m_agy_1530["runner_id"],
            m_agy_161["runner_id"],
        }
        for denied in (m_agy_1515, m_agy_unknown):
            assert pool_prompt.turn_subscription(c, vault, ANA, AGY_MODEL, denied["runner_id"]) is None
