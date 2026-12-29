"""Plan upkeep uses the owner's exit even when it has no assigned agents."""

import base64
import json
from datetime import datetime, timedelta, timezone

import pytest

from backend import agent_subscriptions, login_holds
from backend import claude_login, model_subscriptions as MS, plan_exits, runner_states, subscription_refresh as SR
from backend.repositories import metadata, save_metadata
from backend.store import H
from backend.tests.helpers.api import assign, claim, get, post, put
from backend.tests.helpers.claude_login import access, full, refresh
from backend.tests.helpers.credentials import setup
from backend.tests.helpers.model_subscriptions import OTHER, TOKEN, add, codex_file, company, legacy_give, on, pick

EMPTY = {"refreshes": [], "tokens": [], "usage": []}
CONNECT = "model-subscriptions/connect"


def computer(api, label, platform="linux"):
    code = post(api, "enrollments", {"operator": "ana"})["code"]
    machine = post(api, "runners/enroll", {"code": code, "label": label, "platform": platform})
    machine["platform"] = platform
    heartbeat(api, machine)
    return machine


def heartbeat(api, machine, bot=None, *, legacy=False, profile=None, full_login=True, tool="claude", **runtime):
    claude = {"installed": True, **runtime}
    return post(
        api,
        "runners/heartbeat",
        {
            "version": "test",
            "platform": machine["platform"],
            "capabilities": ["model_subscriptions_v1"]
            if legacy
            else [
                "model_subscriptions_v1",
                "model_connect_v1",
                "computer_logins_v1",
                *(["claude_login_v1"] if full_login else []),
                "plan_usage_v1",
                "attempt_credentials_v1",
                "model_exit_v1",
                "model_exit_claude_v1",
                "model_exit_codex_v1",
            ],
            "readiness": {
                "schema_version": 1,
                "runtimes": {"claude": claude, "codex": {"installed": True}},
                "harnesses": {"codex": {"installed": True, "version": "0.170.0"}},
                "bots": {bot: {"runtime": tool, "ready": True}} if bot else {},
                **({"computer_profile": profile} if profile else {}),
            },
            **({"profiles": [{"name": profile, "runtimes": {"claude": runtime}}]} if profile else {}),
        },
        machine["token"],
    )


@pytest.fixture
def computers(api, monkeypatch):
    setup(api)
    company(api)
    non_exit = computer(api, "Non-exit")
    exit_runner = computer(api, "Exit")
    monkeypatch.setattr(api.app.state.store.screen_sessions, "healthy", True)
    put(api, "settings/plan-exit-routing", {"enabled": True})
    monkeypatch.setattr(api.app.state.store.screen_sessions, "model_online", lambda _: True)
    return exit_runner, non_exit


def select(api, machine):
    return put(api, "model-subscriptions/plan-exits/ana", {"runner_id": machine["runner_id"]})["generation"]


def agent_on(api, machine, bot, sid):
    on(api, bot, "claude", "")
    assign(api, machine, bot)
    heartbeat(api, machine, bot)
    pick(api, bot, "claude", sid)


def turn(api, machine, bot):
    post(api, f"chat/{bot}", {"text": "Summarize the account."})
    return claim(api, machine)["id"]


def poll(api, machine, sid, revision=1):
    return post(api, "runner-claude-logins", {"live": [{"subscription": sid, "revision": revision}]}, machine["token"])


def request_usage(api, sid):
    return post(api, f"model-subscriptions/{sid}/usage-refresh", {})


def window(percent=42):
    return {"used_percent": percent, "resets_at": (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()}


def test_full_login_upkeep_and_token_acknowledgments_only_use_the_exit(api, computers):
    exit_runner, non_exit = computers
    sid = add(api, "claude_login", full(minutes=30))["id"]
    select(api, exit_runner)
    agent_on(api, non_exit, "ops", sid)
    assert poll(api, non_exit, sid) == EMPTY
    [job] = poll(api, exit_runner, sid)["refreshes"]
    assert json.loads(job["value"])["claudeAiOauth"]["refreshToken"] == refresh(1)

    agent_on(api, exit_runner, "cpo", sid)
    outside = turn(api, non_exit, "ops")
    local = turn(api, exit_runner, "cpo")
    result = {"lease": job["lease"], "revision": 1, "state": "succeeded", "value": full(n=2)}
    refreshed = f"runner-claude-logins/{sid}/refreshed"
    assert post(api, refreshed, result, non_exit["token"]) == {"stored": False}
    assert post(api, refreshed, result, exit_runner["token"]) == {"stored": True, "revision": 2}

    request_usage(api, sid)
    assert poll(api, non_exit, sid) == EMPTY
    answer = poll(api, exit_runner, sid)
    [token] = answer["tokens"]
    assert json.loads(token["value"])["claudeAiOauth"]["accessToken"] == access(2)
    [usage] = answer["usage"]
    assert usage["token"] == access(2)
    usage_body = {"id": usage["id"], "state": "succeeded", "seven_day": window()}
    post(api, f"runner-claude-logins/{sid}/usage", usage_body, non_exit["token"], expected=404)
    assert post(api, f"runner-claude-logins/{sid}/usage", usage_body, exit_runner["token"])["state"] == "succeeded"
    assert poll(api, non_exit, sid, 2) == EMPTY
    assert poll(api, exit_runner, sid, 2)["tokens"] == []
    store = api.app.state.store
    with store.transaction() as c:
        assert MS.handed(c, outside, "claude")["revision"] == 2
        assert MS.handed(c, local, "claude")["revision"] == 2
        c.execute("UPDATE attempt_subscriptions SET revision=1 WHERE attempt_id=?", (local,))

    select(api, non_exit)
    select(api, exit_runner)
    assert post(api, refreshed, result, exit_runner["token"]) == {"stored": True, "revision": 2}
    post(api, f"runner-claude-logins/{sid}/usage", usage_body, exit_runner["token"], expected=404)
    assert poll(api, exit_runner, sid)["tokens"] == []
    poll(api, exit_runner, sid, 2)
    with store.read() as c:
        assert MS.handed(c, local, "claude")["revision"] == 1


def test_only_a_successful_result_from_the_issued_runner_survives_the_exit_change(api, computers):
    exit_runner, non_exit = computers
    sid = add(api, "claude_login", full(minutes=30))["id"]
    select(api, exit_runner)
    [job] = poll(api, exit_runner, sid)["refreshes"]
    select(api, non_exit)
    path = f"runner-claude-logins/{sid}/refreshed"
    result = {"lease": job["lease"], "revision": job["revision"], "state": "succeeded", "value": full(n=2)}
    rejected = {"lease": job["lease"], "revision": job["revision"], "state": "rejected"}
    assert post(api, path, rejected, exit_runner["token"]) == {"stored": False}
    select(api, exit_runner)
    assert post(api, path, {**rejected, "state": "failed"}, exit_runner["token"]) == {"stored": False}
    with api.app.state.store.read() as c:
        assert MS.row(c, sid)["status"] == "needs_reconnect"
        lease = claude_login._lease(c, sid)
        assert lease["lease_id"] == job["lease"] and lease["failures"] == 0
        assert lease["lease_runner"] == exit_runner["runner_id"]
    select(api, non_exit)
    assert poll(api, non_exit, sid)["refreshes"] == []
    assert post(api, path, result, non_exit["token"]) == {"stored": False}
    assert post(api, path, result, exit_runner["token"]) == {"stored": True, "revision": 2}


def test_refresh_failure_releases_the_lease_after_exit_readiness_drops(api, computers):
    exit_runner, _ = computers
    sid = add(api, "claude_login", full(minutes=30))["id"]
    select(api, exit_runner)
    [job] = poll(api, exit_runner, sid)["refreshes"]
    heartbeat(api, exit_runner, installed=False)

    result = {"lease": job["lease"], "revision": job["revision"], "state": "failed"}
    assert post(api, f"runner-claude-logins/{sid}/refreshed", result, exit_runner["token"]) == {"stored": False}
    with api.app.state.store.read() as c:
        lease = claude_login._lease(c, sid)
        assert lease["lease_id"] == lease["lease_runner"] == ""
        assert lease["lease_until"] is None and lease["failures"] == 1
        assert lease["retry_at"] > H.now()
    heartbeat(api, exit_runner)
    assert poll(api, exit_runner, sid)["refreshes"] == []


def test_scheduled_usage_uses_the_exit_even_without_attempts(api, computers):
    exit_runner, non_exit = computers
    sid = add(api, "claude_login", full())["id"]
    select(api, exit_runner)
    agent_on(api, non_exit, "ops", sid)
    with api.app.state.store.transaction() as c:
        runner_states.save(c, exit_runner["runner_id"], last_seen_at=H.shift(H.now(), hours=-1))
    assert poll(api, non_exit, sid) == EMPTY
    post(api, f"model-subscriptions/{sid}/usage-refresh", {}, expected=409)
    [plan] = get(api, "model-subscriptions")["subscriptions"]
    assert plan["usage"]["reason"] == "Waiting for the plan's exit computer"

    heartbeat(api, exit_runner)
    [plan] = get(api, "model-subscriptions")["subscriptions"]
    assert plan["usage"]["reason"] == "Waiting for the exit's first usage reading"
    [job] = poll(api, exit_runner, sid)["usage"]
    assert job["subscription"] == sid and job["token"] == access(1)
    idle = add(api, "claude_login", full(n=2, email="idle@acme.example"), name="Idle")["id"]
    with api.app.state.store.transaction() as c:
        save_metadata(c, SR.plan_key(idle), {"schedule": {"read_at": H.shift(H.now(), hours=-1)}})
    assert all(job["subscription"] != idle for job in poll(api, exit_runner, idle)["usage"])


def test_claude_poll_reads_exit_selections_once_per_snapshot(api, computers, monkeypatch):
    exit_runner, other = computers
    select_ids = [
        add(api, "claude_login", full(minutes=30, email=email), name=email)["id"]
        for email in ("first@acme.example", "second@acme.example")
    ]
    select(api, exit_runner)
    body = claude_login.Poll.model_validate({"live": [{"subscription": sid, "revision": 1} for sid in select_ids]})
    app = api.app.state
    for enabled, expected in ((True, 1), (False, 0)):
        monkeypatch.setattr(plan_exits, "enabled", lambda _: enabled)
        with app.store.read_transaction() as c:
            statements = []
            c.set_trace_callback(statements.append)
            try:
                assert claude_login.poll(c, app.vault, other["runner_id"], body, write=False) == EMPTY
            finally:
                c.set_trace_callback(None)
        assert sum("FROM plan_exits" in statement for statement in statements) == expected


def test_rotation_advances_the_tunnel_lease_atomically(api, computers):
    exit_runner, non_exit = computers
    sid = add(api, "claude_login", full(minutes=30))["id"]
    select(api, exit_runner)
    agent_on(api, non_exit, "ops", sid)
    attempt = turn(api, non_exit, "ops")
    store = api.app.state.store
    [job] = poll(api, exit_runner, sid)["refreshes"]
    heartbeat(api, exit_runner, installed=False)
    result = {"lease": job["lease"], "revision": job["revision"], "state": "succeeded", "value": full(n=2)}
    assert post(api, f"runner-claude-logins/{sid}/refreshed", result, exit_runner["token"])["stored"]
    heartbeat(api, exit_runner)
    with store.read() as c:
        assert MS.handed(c, attempt, "claude")["revision"] == 2
        sub, _ = MS.model_exit_payer(c, non_exit["runner_id"], attempt)
        assert sub["id"] == sid
        assert MS.model_exit_credential(c, api.app.state.vault, sub) == {"access_token": access(2)}


def live_bindings(api, computers):
    """A run's, a connect's and a lease's plan exit bindings, each still in use: the rows, as (kind, ref_id, generation)."""
    exit_runner, _ = computers
    sid = add(api, "claude_login", full(minutes=30))["id"]
    generation = select(api, exit_runner)
    agent_on(api, exit_runner, "ops", sid)
    attempt_id = turn(api, exit_runner, "ops")
    [lease] = poll(api, exit_runner, sid)["refreshes"]
    login_id = post(api, CONNECT, {"subscription": sid, "confirm": True})["id"]
    return [
        ("attempt", attempt_id, generation),
        ("connect", login_id, generation),
        ("lease", lease["lease"], generation),
    ]


def bind(store, rows):
    with store.transaction() as c:
        c.executemany("INSERT INTO plan_exit_bindings(kind,ref_id,exit_generation) VALUES(?,?,?)", rows)


def bindings(store):
    with store.read() as c:
        return {tuple(row) for row in c.execute("SELECT kind,ref_id,exit_generation FROM plan_exit_bindings")}


def test_cleanup_prunes_orphaned_attempt_and_connect_bindings(api, computers):
    from backend.maintenance_steps import clean_up

    live = live_bindings(api, computers)
    (_, attempt_id, generation), (_, login_id, _), _ = live
    store = api.app.state.store
    bind(store, [("attempt", login_id, generation), ("connect", attempt_id, generation)])
    clean_up.run(None, {"store": store, "now": H.now()})
    assert bindings(store) == set(live)


def test_orphaned_bindings_go_in_short_writes_and_live_ones_stay(api, computers, monkeypatch):
    from backend import store as S
    from backend.maintenance_steps import clean_up

    live, store, writes = live_bindings(api, computers), api.app.state.store, []
    bind(store, [(kind, f"gone-{n}", 1) for n in range(25) for kind in ("attempt", "connect")])
    monkeypatch.setattr(S, "SWEEP_HOLD", 0)  # every write gives the lock back after one step
    monkeypatch.setattr(S, "_sleep", lambda seconds: None)
    transaction = store.transaction
    monkeypatch.setattr(store, "transaction", lambda *a, **k: writes.append(1) or transaction(*a, **k))
    assert clean_up._prune_plan_exits(store) == 50
    assert len(writes) == 50 / S.SWEEP_STEP
    assert bindings(store) == set(live)


def test_setup_token_poll_and_report_fence_legacy_work_and_same_runner_reselection(api, computers, monkeypatch):
    exit_runner, non_exit = computers
    sid = add(api)["id"]
    select(api, exit_runner)
    agent_on(api, non_exit, "ops", sid)
    path = "runner-subscription-refreshes"
    report = {"subscription": sid, "runtime": "claude", "state": "succeeded", "plan": window()}

    with monkeypatch.context() as legacy:
        legacy.setattr(plan_exits, "enabled", lambda _: False)
        request_usage(api, sid)
        [old] = get(api, path, non_exit["token"])["refreshes"]
        assert old["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == TOKEN
    assert get(api, path, non_exit["token"])["refreshes"] == []
    post(api, f"{path}/{old['id']}/report", report, non_exit["token"], expected=404)

    request_usage(api, sid)
    [job] = get(api, path, exit_runner["token"])["refreshes"]
    with api.app.state.store.read() as c:
        assert [item["id"] for item in SR.pending(c, exit_runner["runner_id"])] == [job["id"]]
    assert job["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == TOKEN
    post(api, f"{path}/{job['id']}/report", report, non_exit["token"], expected=404)
    select(api, non_exit)
    select(api, exit_runner)
    assert get(api, path, exit_runner["token"])["refreshes"] == []
    post(api, f"{path}/{job['id']}/report", report, exit_runner["token"], expected=404)
    pending = {key: value for key, value in job.items() if key != "env"}
    with api.app.state.store.read() as c:
        assert SR.plan_with_value(c, api.app.state.vault, exit_runner["runner_id"], pending) == pending
    request_usage(api, sid)
    [current] = get(api, path, exit_runner["token"])["refreshes"]
    assert current["id"] != job["id"]
    assert post(api, f"{path}/{current['id']}/report", report, exit_runner["token"])["state"] == "succeeded"


def test_turn_windows_from_non_exit_computers_are_ignored(api, computers):
    exit_runner, non_exit = computers
    sid = add(api)["id"]
    select(api, exit_runner)
    agent_on(api, non_exit, "ops", sid)
    outside = turn(api, non_exit, "ops")
    agent_on(api, exit_runner, "cpo", sid)
    local = turn(api, exit_runner, "cpo")
    origin = {"origin": "subscription", "subscription_id": sid}
    assert heartbeat(
        api, exit_runner, "cpo", weekly={**window(42), "reported_at": H.now(), **origin, "attempt_id": local}
    )["subscription_usage_attempts"]
    heartbeat(api, non_exit, "ops", weekly={**window(95), "reported_at": H.now(), **origin, "attempt_id": outside})
    with api.app.state.store.read() as c:
        assert metadata(c, SR.plan_key(sid))["turn_weekly"]["used_percent"] == 42
    [plan] = get(api, "model-subscriptions")["subscriptions"]
    assert plan["usage"]["used_pct"] == 42


def test_enabling_routing_clears_legacy_turn_usage_and_pool_wait(api, monkeypatch):
    setup(api)
    company(api)
    machine = computer(api, "Plan computer")
    sid = add(api)["id"]
    agent_on(api, machine, "ops", sid)
    turn(api, machine, "ops")
    # Legacy reports can supply usage without naming the attempt.
    reading = {**window(100), "origin": "subscription", "subscription_id": sid, "reported_at": H.now()}
    heartbeat(api, machine, "ops", weekly=reading)
    pick(api, "ops", "claude", person="ana")

    [plan] = get(api, "model-subscriptions")["subscriptions"]
    assert plan["usage"]["used_pct"] == 100
    store = api.app.state.store
    with store.read() as c:
        saved = metadata(c, SR.plan_key(sid))
        assert saved["turn_weekly"]["used_percent"] == 100 and "turn_weekly_exit" not in saved
        payment = agent_subscriptions.resolve(c, "ops", "claude", "sonnet")
        assert payment.subscription is None and payment.until

    monkeypatch.setattr(store.screen_sessions, "healthy", True)
    put(api, "settings/plan-exit-routing", {"enabled": True})
    with store.read() as c:
        assert "turn_weekly" not in metadata(c, SR.plan_key(sid))
        payment = agent_subscriptions.resolve(c, "ops", "claude", "sonnet")
        assert payment.subscription["id"] == sid and payment.until is None
    [plan] = get(api, "model-subscriptions")["subscriptions"]
    assert plan["usage"]["used_pct"] is None


def test_toggling_routing_clears_exit_bound_turn_windows(api, computers):
    exit_runner, _ = computers
    sid = add(api)["id"]
    generation = select(api, exit_runner)
    agent_on(api, exit_runner, "ops", sid)
    attempt = turn(api, exit_runner, "ops")
    taken = H.now()
    reading = {
        **window(42),
        "origin": "subscription",
        "subscription_id": sid,
        "reported_at": taken,
        "attempt_id": attempt,
    }
    heartbeat(api, exit_runner, "ops", weekly=reading, five_hour={**reading, "resets_at": H.shift(taken, hours=2)})
    store = api.app.state.store
    key = SR.plan_key(sid)
    schedule = {"read_at": taken}
    with store.transaction() as c:
        saved = metadata(c, key)
        for field in ("turn_weekly", "turn_five_hour"):
            assert saved[field]["attempt_id"] == attempt
            assert saved[field + "_exit"] == [exit_runner["runner_id"], generation]
        save_metadata(c, key, {**saved, "schedule": schedule})

    for enabled in (False, True):
        put(api, "settings/plan-exit-routing", {"enabled": enabled})
        with store.read() as c:
            saved = metadata(c, key)
        assert saved.pop("turn_cutover_at") > taken
        assert saved == {"schedule": schedule}
        # A runner that sends the pre-cutover reading again doesn't bring it back, even once it runs a newer turn.
        heartbeat(api, exit_runner, "ops", weekly=reading, five_hour={**reading, "resets_at": H.shift(taken, hours=2)})
        with store.read() as c:
            assert "turn_weekly" not in metadata(c, key)
        if not enabled:
            agent_on(api, exit_runner, "cpo", sid)
            direct = turn(api, exit_runner, "cpo")
            post(api, f"attempts/{direct}/started", {"thread_id": "direct"}, exit_runner["token"])
            heartbeat(
                api, exit_runner, "ops", weekly=reading, five_hour={**reading, "resets_at": H.shift(taken, hours=2)}
            )
            heartbeat(api, exit_runner, "cpo", weekly={k: v for k, v in reading.items() if k != "attempt_id"})
            with store.read() as c:
                assert "turn_weekly" not in metadata(c, key)
        [plan] = get(api, "model-subscriptions")["subscriptions"]
        assert plan["usage"]["used_pct"] is None


def test_exit_bound_turn_usage_survives_readiness_loss_until_the_exit_changes(api, computers):
    exit_runner, other = computers
    sid = add(api)["id"]
    select(api, exit_runner)
    agent_on(api, exit_runner, "ops", sid)
    attempt = turn(api, exit_runner, "ops")
    heartbeat(
        api,
        exit_runner,
        "ops",
        weekly={
            **window(42),
            "origin": "subscription",
            "subscription_id": sid,
            "attempt_id": attempt,
            "reported_at": H.now(),
        },
    )
    heartbeat(api, exit_runner, installed=False)
    [plan] = get(api, "model-subscriptions")["subscriptions"]
    assert plan["usage"]["used_pct"] == 42

    store = api.app.state.store
    key = SR.plan_key(sid)
    with store.read() as c:
        saved = metadata(c, key)
    select(api, other)
    # A stale saved window must be rejected even if it is still present after the cutover.
    with store.transaction() as c:
        save_metadata(c, key, {**saved, **metadata(c, key)})
    [plan] = get(api, "model-subscriptions")["subscriptions"]
    assert plan["usage"]["used_pct"] is None


def test_cloud_turn_usage_survives_a_stale_model_exit_report(api, computers):
    exit_runner, personal = computers
    cloud = computer(api, "Cloud")
    store = api.app.state.store
    with store.transaction() as c:
        c.execute("INSERT INTO cloud_machines(bot,runner_id) VALUES('cpo',?)", (cloud["runner_id"],))
    sid = add(api)["id"]
    old_generation = select(api, exit_runner)
    agent_on(api, personal, "ops", sid)
    stale = turn(api, personal, "ops")
    assert select(api, personal) != old_generation
    agent_on(api, cloud, "cpo", sid)
    direct = turn(api, cloud, "cpo")
    origin = {"origin": "subscription", "subscription_id": sid}

    def report(machine, bot, attempt, percent):
        heartbeat(
            api, machine, bot, weekly={**window(percent), **origin, "reported_at": H.now(), "attempt_id": attempt}
        )

    with store.read() as c:
        assert MS.handed(c, direct, "claude")["delivery"] == "claim"
        assert MS.handed(c, stale, "claude")["delivery"] == "model_exit"
    report(cloud, "cpo", direct, 42)
    report(personal, "ops", stale, 95)
    with store.read() as c:
        assert metadata(c, SR.plan_key(sid))["turn_weekly"]["attempt_id"] == direct
    [plan] = get(api, "model-subscriptions")["subscriptions"]
    assert plan["usage"]["used_pct"] == 42


def test_routed_turn_windows_require_the_reporting_attempts_current_local_receipt(api, computers):
    exit_runner, other = computers
    sid = add(api)["id"]
    old_generation = select(api, exit_runner)
    agent_on(api, exit_runner, "ops", sid)
    attempt = turn(api, exit_runner, "ops")
    store = api.app.state.store
    key = SR.plan_key(sid)
    taken = H.now()

    def reading(pct, seconds, source):
        return {
            **window(pct),
            "origin": "subscription",
            "subscription_id": sid,
            "reported_at": H.shift(taken, seconds=seconds),
            **({"attempt_id": source} if source else {}),
        }

    def usage():
        [plan] = get(api, "model-subscriptions")["subscriptions"]
        return plan["usage"]["used_pct"]

    heartbeat(api, exit_runner, "ops", profile="own", weekly=reading(42, 1, attempt))
    assert usage() == 42
    with store.read() as c:
        assert metadata(c, key)["turn_weekly_exit"] == [exit_runner["runner_id"], old_generation]
    select(api, other)
    assert usage() is None
    with store.read() as c:
        assert set(metadata(c, key)) <= {"turn_cutover_at"}
    current = select(api, exit_runner)
    agent_on(api, exit_runner, "cpo", sid)
    current_attempt = turn(api, exit_runner, "cpo")
    taken = H.now()
    heartbeat(api, exit_runner, "cpo", profile="own", weekly=reading(93, 2, attempt))
    assert usage() is None
    heartbeat(api, exit_runner, "cpo", profile="own", weekly=reading(99, 3, None))
    assert usage() is None
    with store.transaction() as c:
        assert set(metadata(c, key)) <= {"turn_cutover_at"}
        delivery = MS.handed(c, current_attempt, "claude")["delivery"]
        c.execute("UPDATE attempt_subscriptions SET delivery='model_exit' WHERE attempt_id=?", (current_attempt,))
    heartbeat(api, exit_runner, "cpo", profile="own", weekly=reading(94, 4, current_attempt))
    assert usage() is None
    with store.transaction() as c:
        assert set(metadata(c, key)) <= {"turn_cutover_at"}
        c.execute("UPDATE attempt_subscriptions SET delivery=? WHERE attempt_id=?", (delivery, current_attempt))
        save_metadata(
            c,
            key,
            {
                "turn_weekly": reading(40, 6, attempt),
                "turn_weekly_exit": [exit_runner["runner_id"], old_generation],
            },
        )
    heartbeat(api, exit_runner, "cpo", profile="own", weekly=reading(45, 5, current_attempt))
    with store.read() as c:
        assert metadata(c, key)["turn_weekly_exit"] == [exit_runner["runner_id"], current]
        assert metadata(c, key)["turn_weekly"]["used_percent"] == 45
    assert usage() == 45
    heartbeat(api, exit_runner, "cpo", profile="own", weekly=reading(95, 4, current_attempt))
    assert usage() == 45
    heartbeat(api, exit_runner, "cpo", profile="own", weekly=reading(46, 7, current_attempt))
    with store.read() as c:
        assert metadata(c, key)["turn_weekly_exit"] == [exit_runner["runner_id"], current]
        assert metadata(c, key)["turn_weekly"]["used_percent"] == 46
    assert usage() == 46
    machine = next(m for m in get(api, "operations")["computers"] if m["id"] == exit_runner["runner_id"])
    assert "attempt_id" not in machine["readiness"]["runtimes"]["claude"]["weekly"]
    assert "attempt_id" not in machine["profiles"][0]["runtimes"]["claude"]["weekly"]


@pytest.mark.parametrize("waiting", ["cleared", "revoked", "not_ready"])
def test_waiting_routes_never_send_upkeep_to_legacy_computers(api, computers, monkeypatch, waiting):
    exit_runner, other = computers
    token_sid = add(api)["id"]
    full_sid = add(api, "claude_login", full(minutes=30), name="Full login")["id"]
    select(api, exit_runner)
    agent_on(api, other, "ops", token_sid)
    agent_on(api, other, "cpo", full_sid)
    path = "runner-subscription-refreshes"
    with monkeypatch.context() as legacy:
        legacy.setattr(plan_exits, "enabled", lambda _: False)
        request_usage(api, token_sid)
        [old] = get(api, path, other["token"])["refreshes"]
    store = api.app.state.store
    if waiting == "not_ready":
        heartbeat(api, exit_runner, installed=False)
    else:
        with store.transaction() as c:
            if waiting == "cleared":
                plan_exits.clear(c, "ana")
            else:
                c.execute("UPDATE runners SET revoked_at=? WHERE id=?", (H.now(), exit_runner["runner_id"]))
    with store.read() as c:
        for sid in (full_sid, token_sid):
            assert plan_exits.routed(c, MS.row(c, sid)).runner_id is None
    assert poll(api, other, full_sid) == EMPTY
    assert get(api, path, other["token"])["refreshes"] == []
    report = {"subscription": token_sid, "runtime": "claude", "state": "succeeded", "plan": window()}
    post(api, f"{path}/{old['id']}/report", report, other["token"], expected=404)
    for sid in (full_sid, token_sid):
        post(api, CONNECT, {"subscription": sid, "confirm": True}, expected=409)
        post(api, f"model-subscriptions/{sid}/usage-refresh", {}, expected=409)
    for plan in get(api, "model-subscriptions")["subscriptions"]:
        assert plan["usage"]["reason"] == "Waiting for the plan's exit computer"


def test_a_legacy_connect_cannot_poll_or_receive_a_code_after_routing_activates(api, computers, monkeypatch):
    _, other = computers
    exit_runner = computer(api, "Mac exit", "darwin")
    sid = add(api)["id"]
    select(api, exit_runner)
    heartbeat(api, other)
    request = {"subscription": sid, "confirm": True}
    with monkeypatch.context() as legacy:
        legacy.setattr(plan_exits, "enabled", lambda _: False)
        login = post(api, CONNECT, request)
        assert login["runner_id"] == other["runner_id"]
        post(api, f"runner-logins/{login['id']}/report", {"state": "waiting"}, other["token"])
    code_path = f"computers/{other['runner_id']}/logins/{login['id']}/code"
    post(api, code_path, {"code": "abcdef#ghijkl"}, expected=409)
    assert get(api, "runner-logins", other["token"])["logins"] == []
    assert post(api, CONNECT, request)["runner_id"] == exit_runner["runner_id"]


@pytest.mark.parametrize("old_kind,new_kind", [("claude_login", "claude_token"), ("claude_token", "claude_login")])
def test_pasting_a_different_plan_kind_invalidates_connect_on_the_same_exit(api, computers, old_kind, new_kind):
    linux, _ = computers
    sid = add(api, old_kind, full() if old_kind == "claude_login" else TOKEN)["id"]
    generation = select(api, linux)
    request = {"subscription": sid, "confirm": True}
    login = post(api, CONNECT, request)
    lid, rid = login["id"], login["runner_id"]
    assert rid == linux["runner_id"]
    code_path = f"computers/{rid}/logins/{lid}/code"
    post(api, f"runner-logins/{lid}/report", {"state": "waiting"}, linux["token"])
    post(api, code_path, {"code": "abcdef#ghijkl"})

    secret = full(n=2) if new_kind == "claude_login" else TOKEN
    post(api, f"model-subscriptions/{sid}", {"kind": new_kind, "secret": secret})
    with api.app.state.store.read() as c:
        assert tuple(c.execute("SELECT state,pending_code FROM model_logins WHERE id=?", (lid,)).fetchone()) == (
            "failed",
            None,
        )
        sub = MS.row(c, sid)
        assert sub["kind"] == new_kind
        assert plan_exits.routed(c, sub) == (rid, generation)
    post(api, code_path, {"code": "other#code"}, expected=409)
    post(api, f"runner-logins/{lid}/subscription", {"value": full(n=3)}, linux["token"], expected=409)
    assert get(api, "runner-logins", linux["token"])["logins"] == []
    current = post(api, CONNECT, request)
    assert current["id"] != lid and current["runner_id"] == rid


def test_connect_resumes_on_the_same_exit_after_a_readiness_drop(api, computers):
    exit_runner, _ = computers
    sid = add(api)["id"]
    select(api, exit_runner)
    request = {"subscription": sid, "confirm": True}
    login = post(api, CONNECT, request)
    lid, rid, token = login["id"], login["runner_id"], exit_runner["token"]
    path = f"runner-logins/{lid}"
    login_path = f"computers/{rid}/logins/{lid}"
    post(api, f"{path}/report", {"state": "waiting"}, token)

    heartbeat(api, exit_runner, installed=False)
    # The paused Connect stays listed (so the runner keeps its session) without a code; the poll itself succeeds.
    [paused] = get(api, "runner-logins", token)["logins"]
    assert paused["id"] == lid and "code" not in paused
    post(api, f"{login_path}/code", {"code": "abcdef#ghijkl"}, expected=409)
    post(api, f"{path}/subscription", {"value": full()}, token, expected=503)
    assert get(api, login_path)["state"] == "waiting"

    heartbeat(api, exit_runner)
    assert post(api, CONNECT, request)["id"] == lid
    post(api, f"{login_path}/code", {"code": "abcdef#ghijkl"})
    [pending] = get(api, "runner-logins", token)["logins"]
    assert pending["id"] == lid and pending["code"] == "abcdef#ghijkl"
    assert post(api, f"{path}/subscription", {"value": full()}, token)["state"] == "done"
    with api.app.state.store.read() as c:
        assert MS.row(c, sid)["kind"] == "claude_login"


def test_setup_token_reconnect_holds_the_code_when_the_exit_loses_full_login_capability(api, computers):
    exit_runner, _ = computers
    sid = add(api)["id"]
    select(api, exit_runner)
    login = post(api, CONNECT, {"subscription": sid, "confirm": True})
    lid, rid, token = login["id"], login["runner_id"], exit_runner["token"]
    path = f"runner-logins/{lid}"
    code_path = f"computers/{rid}/logins/{lid}/code"
    code = {"code": "abcdef#ghijkl"}
    [pending] = get(api, "runner-logins", token)["logins"]
    assert pending["subscription_kind"] == "claude_login"
    post(api, f"{path}/report", {"state": "waiting"}, token)

    heartbeat(api, exit_runner, full_login=False)
    assert post(api, code_path, code, expected=409)["error"]["code"] == "offline"
    post(api, f"{path}/subscription", {"value": full()}, token, expected=503)

    heartbeat(api, exit_runner)
    post(api, code_path, code)
    heartbeat(api, exit_runner, full_login=False)
    [paused] = get(api, "runner-logins", token)["logins"]
    assert paused["id"] == lid and "code" not in paused
    heartbeat(api, exit_runner)
    [pending] = get(api, "runner-logins", token)["logins"]
    assert pending["id"] == lid and pending["code"] == code["code"]


def test_reconnect_is_pinned_and_a_mac_exit_only_routes_setup_tokens(api, computers):
    _, linux = computers
    mac = computer(api, "Mac exit", "darwin")
    sid = add(api)["id"]
    full_id = add(api, "claude_login", full(), name="Full login")["id"]
    select(api, mac)
    with api.app.state.store.read() as c:
        assert plan_exits.routed(c, MS.row(c, full_id)) is None
    denied = post(
        api,
        f"model-subscriptions/{sid}",
        {"kind": "claude_login", "secret": full(n=2, email="other@acme.example")},
        expected=409,
    )
    assert denied["error"]["code"] == "exit_platform"
    request_usage(api, sid)
    assert get(api, "runner-subscription-refreshes", mac["token"])["refreshes"][0]["subscription"] == sid

    request = {"subscription": sid, "confirm": True}
    login = post(api, CONNECT, request)
    assert login["runner_id"] == mac["runner_id"]
    assert post(api, CONNECT, request)["id"] == login["id"]
    path = f"runner-logins/{login['id']}/subscription"
    post(api, path, {"value": OTHER}, linux["token"], expected=404)
    post(api, f"runner-logins/{login['id']}/report", {"state": "waiting"}, mac["token"])
    code_path = f"computers/{mac['runner_id']}/logins/{login['id']}/code"
    post(api, code_path, {"code": "abcdef#ghijkl"})
    select(api, linux)
    assert get(api, "runner-logins", mac["token"])["logins"] == []
    assert post(api, code_path, {"code": "abcdef#ghijkl"}, expected=409)["error"]["code"] == "state"
    with api.app.state.store.read() as c:
        assert c.execute("SELECT pending_code FROM model_logins WHERE id=?", (login["id"],)).fetchone()[0] is None
    select(api, mac)
    post(api, path, {"value": OTHER}, mac["token"], expected=409)
    current = post(api, CONNECT, request)
    assert current["id"] != login["id"] and current["runner_id"] == mac["runner_id"]
    assert post(api, f"runner-logins/{current['id']}/subscription", {"value": OTHER}, mac["token"])["state"] == "done"
    with api.app.state.store.read() as c:
        assert MS.row(c, sid)["kind"] == "claude_token"


def codex_value(n, minutes):
    auth = json.loads(codex_file(refresh=f"codex-refresh-{n}"))
    exp = int((datetime.now(timezone.utc) + timedelta(minutes=minutes)).timestamp())
    claims = base64.urlsafe_b64encode(json.dumps({"exp": exp, "nonce": n}).encode()).decode().rstrip("=")
    auth["tokens"]["access_token"] = f"h.{claims}.s"
    return json.dumps(auth)


def test_codex_owner_without_an_exit_keeps_direct_claims_connect_and_usage(api, computers):
    e, a = computers
    sid = add(api, "codex_login", codex_value(1, -30))["id"]
    store = api.app.state.store
    with store.transaction() as c:
        c.execute("DELETE FROM plan_exits WHERE person_id='ana'")
        sub = MS.row(c, sid)
        assert plan_exits.routed(c, sub) is None
        assert plan_exits.for_turn(c, sub, e["runner_id"]) is None
        assert MS.available(c, sub, "codex")
    assert poll(api, e, sid) == EMPTY
    assert post(api, f"model-subscriptions/{sid}/usage-refresh", {}, expected=409)["error"]["code"] == "unavailable"
    login = post(api, CONNECT, {"subscription": sid})
    assert login["runner_id"] in (e["runner_id"], a["runner_id"])


def test_codex_paid_job_waits_for_its_in_flight_exit_refresh(api, computers):
    e, _ = computers
    sid = add(api, "codex_login", codex_value(1, 30))["id"]
    select(api, e)
    on(api, "ops", "codex", "")
    assign(api, e, "ops")
    heartbeat(api, e, "ops", tool="codex")
    pick(api, "ops", "codex", sid)
    attempt = turn(api, e, "ops")
    [job] = poll(api, e, sid)["refreshes"]
    post(api, f"attempts/{attempt}/started", {"thread_id": "codex-park"}, e["token"])
    post(
        api,
        f"attempts/{attempt}/complete",
        {"outcome": "failed", "last_seq": 0, "auth_rejected": {"runtime": "codex", "reason": "Access token revoked"}},
        e["token"],
    )
    assert claim(api, e) is None
    result = {"lease": job["lease"], "revision": 1, "state": "succeeded", "value": codex_value(2, 360)}
    post(api, f"runner-claude-logins/{sid}/refreshed", result, e["token"])
    assert claim(api, e)["attempt_credential"]["revision"] == 2


def test_expired_codex_exit_login_is_reported_in_providers_and_plan_holds(api, computers):
    e, _ = computers
    plan = add(api, "codex_login", codex_value(1, -30))
    sid = plan["id"]
    assert plan["expired"] and not plan["available"]
    legacy_give(api, {"runner_id": e["runner_id"], "runtime": "codex", "subscription": sid})
    with api.app.state.store.transaction() as c:
        login_holds._save(
            c,
            {
                "runner_id": "",
                "profile": login_holds.subscription_login(sid),
                "runtime": "codex",
                "until": H.shift(H.now(), hours=1),
                "since": H.now(),
                "error": "Weekly usage limit reached",
            },
        )
        assert MS.plan_hold(c, e["runner_id"], "codex")["reconnect"] == [plan["name"]]


def test_codex_add_and_reconnect_stamp_expiry_and_wake_the_exit(api, monkeypatch):
    setup(api)
    company(api)
    e = computer(api, "Codex exit")
    heartbeat(api, e, full_login=False)
    store = api.app.state.store
    monkeypatch.setattr(store.screen_sessions, "healthy", True)
    put(api, "settings/plan-exit-routing", {"enabled": True})

    def wakes(c):
        return c.execute(
            "SELECT count(*) FROM changes WHERE kind='subscription_refresh' AND subject_id=?", (e["runner_id"],)
        ).fetchone()[0]

    first = codex_value(1, 360)
    sid = add(api, "codex_login", first)["id"]
    with store.read() as c:
        assert MS.row(c, sid)["access_expires_at"] == MS.codex_access_expires(first)
        after_add = wakes(c)
        assert after_add == 1
    second = codex_value(2, 720)
    post(api, f"model-subscriptions/{sid}", {"secret": second})
    with store.read() as c:
        assert MS.row(c, sid)["access_expires_at"] == MS.codex_access_expires(second)
        assert wakes(c) == after_add + 1


def test_codex_exit_owns_refresh_and_usage_even_with_a_local_turn(api, computers):
    e, a = computers
    sid = add(api, "codex_login", codex_value(1, 30))["id"]
    select(api, e)
    on(api, "ops", "codex", "")
    assign(api, e, "ops")
    heartbeat(api, e, "ops", tool="codex")
    pick(api, "ops", "codex", sid)
    post(api, "chat/ops", {"text": "Use my plan."})
    local = claim(api, e)
    assert local["attempt_credential_required"]
    tokens = json.loads(local["attempt_credential"]["value"])["tokens"]
    assert set(tokens) == {"access_token", "account_id"}
    assert poll(api, a, sid) == EMPTY
    [job] = poll(api, e, sid)["refreshes"]
    lease = job["lease"]
    assert job["provider"] == "codex" and job["revision"] == 1
    assert json.loads(job["value"])["tokens"]["refresh_token"] == "codex-refresh-1"
    assert poll(api, e, sid)["refreshes"] == [job]

    refreshed = f"runner-claude-logins/{sid}/refreshed"
    result = {"lease": lease, "revision": 1, "state": "succeeded", "value": codex_value(2, 360)}
    assert post(api, refreshed, result, a["token"]) == {"stored": False}
    assert post(api, refreshed, result, e["token"]) == {"stored": True, "revision": 2}
    assert post(api, refreshed, result, e["token"]) == {"stored": True, "revision": 2}
    with api.app.state.store.transaction() as c:
        assert claude_login.gap(c, local["id"], "codex")
    request_usage(api, sid)
    assert poll(api, a, sid) == EMPTY
    [usage] = poll(api, e, sid)["usage"]
    assert usage == {
        "provider": "codex",
        "subscription": sid,
        "revision": 2,
        "id": usage["id"],
        "token": json.loads(result["value"])["tokens"]["access_token"],
        "account_id": "acct-1",
        "models": True,
        "display_names": True,
    }
    report = {"id": usage["id"], "state": "succeeded", "seven_day": window(42)}
    endpoint = f"runner-claude-logins/{sid}/usage"
    post(api, endpoint, report, a["token"], expected=404)
    assert post(api, endpoint, report, e["token"])["state"] == "succeeded"
    select(api, a)
    post(api, endpoint, report, e["token"], expected=404)


def test_a_running_codex_turn_on_the_exit_gets_the_plans_refreshed_access_token_only(api, computers):
    """A long Codex turn outlives its access token: Codex asks the runner for a new one, which the runner has from
    this poll once the exit refreshed the plan (runner-rs codex_plans.rs). The refresh token never goes to a turn."""
    e, a = computers
    sid = add(api, "codex_login", codex_value(1, 30))["id"]
    select(api, e)
    on(api, "ops", "codex", "")
    assign(api, e, "ops")
    heartbeat(api, e, "ops", tool="codex")
    pick(api, "ops", "codex", sid)
    post(api, "chat/ops", {"text": "Use my plan."})
    local = claim(api, e)
    post(api, f"attempts/{local['id']}/started", {"thread_id": "codex-long"}, e["token"])
    [job] = poll(api, e, sid)["refreshes"]
    assert poll(api, e, sid)["tokens"] == []
    value = codex_value(2, 360)
    result = {"lease": job["lease"], "revision": 1, "state": "succeeded", "value": value}
    assert post(api, f"runner-claude-logins/{sid}/refreshed", result, e["token"]) == {"stored": True, "revision": 2}
    [token] = poll(api, e, sid)["tokens"]
    assert token["subscription"] == sid and token["revision"] == 2
    assert json.loads(token["value"]) == {
        "auth_mode": "chatgptAuthTokens",
        "tokens": {"access_token": json.loads(value)["tokens"]["access_token"], "account_id": "acct-1"},
    }
    assert poll(api, e, sid, revision=2)["tokens"] == []
    assert poll(api, a, sid)["tokens"] == []


def codex_turn_on(api, machine, bot, sid):
    on(api, bot, "codex", "")
    assign(api, machine, bot)
    heartbeat(api, machine, bot, tool="codex")
    pick(api, bot, "codex", sid)
    post(api, f"chat/{bot}", {"text": "Use my plan."})
    turn = claim(api, machine)
    post(api, f"attempts/{turn['id']}/started", {"thread_id": f"codex-{bot}"}, machine["token"])
    return turn


def test_two_computers_on_a_plan_without_an_exit_hold_its_access_token_and_one_refreshes(api, computers):
    """With no exit for the plan, every computer running it used to get the whole login and could refresh it at the
    same time as another (a refresh token works once, and a second use may revoke the login). Now each turn holds the
    access token alone and one computer at a time refreshes the plan, the others getting the new token from it."""
    e, a = computers
    sid = add(api, "codex_login", codex_value(1, 30))["id"]
    with api.app.state.store.transaction() as c:
        c.execute("DELETE FROM plan_exits WHERE person_id='ana'")
        assert plan_exits.routed(c, MS.row(c, sid)) is None
    turns = {m["runner_id"]: codex_turn_on(api, m, bot, sid) for m, bot in ((e, "ops"), (a, "cpo"))}
    for turn in turns.values():
        handed = json.loads(turn["attempt_credential"]["value"])
        assert handed["auth_mode"] == "chatgptAuthTokens"
        assert set(handed["tokens"]) == {"access_token", "account_id"}
    jobs = {m["runner_id"]: poll(api, m, sid)["refreshes"] for m in (e, a, e, a)}
    leased = [rid for rid, got in jobs.items() if got]
    assert len(leased) == 1, jobs
    [job] = jobs[leased[0]]
    assert job["provider"] == "codex" and json.loads(job["value"])["tokens"]["refresh_token"] == "codex-refresh-1"
    owner, other = (e, a) if leased[0] == e["runner_id"] else (a, e)
    value = codex_value(2, 360)
    result = {"lease": job["lease"], "revision": 1, "state": "succeeded", "value": value}
    assert post(api, f"runner-claude-logins/{sid}/refreshed", result, other["token"]) == {"stored": False}
    assert post(api, f"runner-claude-logins/{sid}/refreshed", result, owner["token"]) == {"stored": True, "revision": 2}
    for machine in (e, a):
        [token] = poll(api, machine, sid)["tokens"]
        assert json.loads(token["value"]) == {
            "auth_mode": "chatgptAuthTokens",
            "tokens": {"access_token": json.loads(value)["tokens"]["access_token"], "account_id": "acct-1"},
        }


def test_a_plan_login_kept_for_shell_commands_carries_no_refresh_token(api, computers):
    """A ChatGPT plan a turn on another runtime keeps for its `codex` commands cannot rotate the plan either."""
    _, a = computers
    sid = add(api, "codex_login", codex_value(1, 30))["id"]
    with api.app.state.store.read() as c:
        sub = MS.row(c, sid)
        given = {"runtime": "codex", "exit_generation": None, "capabilities": "[]"}
        shell = json.loads(MS._lease_value(c, api.app.state.vault, given, sub, "shell")["value"])
    assert shell["tokens"]["refresh_token"] == ""
    assert shell["tokens"]["access_token"].startswith("h.") and shell["tokens"]["account_id"] == "acct-1"
    assert shell["tokens"]["id_token"] and shell["last_refresh"]


def codex_rows(api):
    return {m["id"]: m for m in get(api, "models")["models"] if m["runtime"] == "codex"}


def test_the_model_list_shows_the_codex_models_a_chatgpt_plan_lists_with_their_efforts(api, computers):
    """T3 Code lists a ChatGPT login's models through Codex's model/list (hidden ones left out) with their efforts.
    The plan's usage read brings that list, and the model pickers offer those Codex models with the plan's efforts."""
    e, _ = computers
    sid = add(api, "codex_login", codex_value(1, 360))["id"]
    select(api, e)
    everything = codex_rows(api)
    assert {"gpt-6.2-sol", "gpt-6.2-astra", "gpt-6.1-terra"} <= set(everything), "no plan has said: the whole table"
    request_usage(api, sid)
    [usage] = poll(api, e, sid)["usage"]
    assert usage["models"] is True, "the job asks the computer for the plan's model list"
    assert usage["display_names"] is True, "and each one's name"
    report = {
        "id": usage["id"],
        "state": "succeeded",
        "seven_day": window(42),
        "codex_models": [
            {"slug": "gpt-6.2-sol", "efforts": ["low", "medium", "high"], "default_effort": "low"},
            # An effort Tico's table does not have: the plan's list is what Codex runs.
            {"slug": "gpt-6.1-terra", "efforts": ["low", "high", "ultra"], "default_effort": "ultra"},
            {"slug": "gpt-9-unknown", "efforts": ["low"], "default_effort": "low", "display_name": "GPT-9-Unknown"},
        ],
    }
    assert post(api, f"runner-claude-logins/{sid}/usage", report, e["token"])["state"] == "succeeded"
    rows = codex_rows(api)
    assert {slug for slug, m in rows.items() if not m.get("deprecated")} == {
        "gpt-6.2-sol",
        "gpt-6.1-terra",
        "gpt-9-unknown",
    }
    # One the plan does not list is not offered, but stays for a bot already on it to show.
    assert rows["gpt-6.2-astra"]["deprecated"] is True
    assert list(rows["gpt-6.2-sol"]["efforts"]) == ["low", "medium", "high"]
    assert rows["gpt-6.2-sol"]["default_effort"] == "low"
    assert list(rows["gpt-6.1-terra"]["efforts"]) == ["low", "high", "ultra"]
    assert rows["gpt-6.1-terra"]["default_effort"] == "ultra"
    # One Tico has no row for gets one, named as Codex names it, with no price (so no cost estimate).
    unknown = rows["gpt-9-unknown"]
    assert (unknown["label"], unknown["provider"], list(unknown["efforts"])) == ("gpt 9 unknown", "openai", ["low"])
    assert "codex" in unknown["harnesses"] and "context_tokens" not in unknown
    # Other providers' rows are untouched.
    assert any(m["runtime"] == "claude" for m in get(api, "models")["models"])


def test_a_plan_that_lists_no_model_it_can_run_offers_no_codex_model(api, computers):
    """An empty list is the plan's answer, not a missing one: neither the full table nor the last list comes back."""
    e, _ = computers
    sid = add(api, "codex_login", codex_value(1, 360))["id"]
    select(api, e)

    def offered():
        return {slug for slug, m in codex_rows(api).items() if not m.get("deprecated")}

    with api.app.state.store.transaction() as c:
        claude_login._save_usage_meta(c, sid, {"codex_models": []})
    assert offered() == set(), "an empty first list"
    with api.app.state.store.transaction() as c:
        claude_login._save_usage_meta(c, sid, {"codex_models": [{"slug": "gpt-6.2-sol", "efforts": ["low"]}]})
    assert offered() == {"gpt-6.2-sol"}
    request_usage(api, sid)
    [usage] = poll(api, e, sid)["usage"]
    body = {"id": usage["id"], "state": "succeeded", "seven_day": window(42), "codex_models": []}
    assert post(api, f"runner-claude-logins/{sid}/usage", body, e["token"])["state"] == "succeeded"
    assert offered() == set(), "an empty list after one that named a model"


def test_an_older_runner_without_a_model_list_leaves_the_codex_table_whole(api, computers):
    e, _ = computers
    sid = add(api, "codex_login", codex_value(1, 360))["id"]
    select(api, e)
    everything = codex_rows(api)
    request_usage(api, sid)
    [usage] = poll(api, e, sid)["usage"]
    report = {"id": usage["id"], "state": "succeeded", "seven_day": window(42)}
    assert post(api, f"runner-claude-logins/{sid}/usage", report, e["token"])["state"] == "succeeded"
    assert codex_rows(api) == everything


def test_only_connected_plans_decide_and_a_model_takes_the_efforts_its_plan_lists(api, computers):
    """Only connected plans decide what is offered, and a row takes the efforts the plan lists, even ones the table
    does not have."""
    store = api.app.state.store
    live = add(api, "codex_login", codex_value(1, 360))["id"]
    gone = add(api, "codex_login", codex_value(2, 360))["id"]
    with store.transaction() as c:
        claude_login._save_usage_meta(
            c,
            live,
            {
                "codex_models": [
                    {"slug": "gpt-6.2-sol", "efforts": ["minimal"], "default_effort": "minimal"},
                    {"slug": "gpt-6-luna", "efforts": ["low", "max"], "default_effort": "max"},
                ]
            },
        )
        claude_login._save_usage_meta(
            c, gone, {"codex_models": [{"slug": "gpt-6.2-astra", "efforts": ["low"], "default_effort": "low"}]}
        )
        c.execute("UPDATE model_subscriptions SET status='needs_reconnect' WHERE id=?", (gone,))
    rows = codex_rows(api)
    assert {slug for slug, m in rows.items() if not m.get("deprecated")} == {"gpt-6-luna", "gpt-6.2-sol"}
    assert rows["gpt-6.2-astra"]["deprecated"] is True, "a plan that needs reconnecting offers nothing"
    assert list(rows["gpt-6.2-sol"]["efforts"]) == ["minimal"] and rows["gpt-6.2-sol"]["default_effort"] == "minimal"
    assert list(rows["gpt-6-luna"]["efforts"]) == ["low", "max"] and rows["gpt-6-luna"]["default_effort"] == "max"


def claude_rows(api):
    return {m["id"]: m for m in get(api, "models")["models"] if m["runtime"] == "claude"}


def test_a_claude_plans_usage_read_brings_the_models_its_claude_code_lists(api, computers):
    """A cloud computer that runs only on a company Claude plan has no Claude login of its own, so its readiness lists
    no models. The plan's usage read asks its Claude Code instead (`initialize` signed in with the plan's token), and the
    pickers offer a model Claude Code lists that the table has no row for yet."""
    e, _ = computers
    sid = add(api, "claude_login", full(minutes=360))["id"]
    select(api, e)
    everything = claude_rows(api)
    request_usage(api, sid)
    [usage] = poll(api, e, sid)["usage"]
    assert usage["models"] is True, "the job asks the computer for the plan's model list"
    listed = [
        {"slug": slug, "efforts": ["high", "max"]} for slug in everything if not everything[slug].get("deprecated")
    ]
    new = {"slug": "claude-opus-9-9", "efforts": ["low", "high", "max"], "display_name": "Opus 9.9"}
    report = {"id": usage["id"], "state": "succeeded", "seven_day": window(42), "claude_models": [*listed, new]}
    assert post(api, f"runner-claude-logins/{sid}/usage", report, e["token"])["state"] == "succeeded"
    rows = claude_rows(api)
    added = rows["claude-opus-9-9"]
    assert (added["label"], added["provider"], list(added["efforts"])) == (
        "opus 9.9",
        "anthropic",
        ["low", "high", "max"],
    )
    assert added["default_effort"] == "high", "Claude Code names no default: high where it can"
    assert all(not rows[m["slug"]].get("deprecated") for m in listed), "what it lists stays offered"
    # Needs reconnecting: its list no longer decides.
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE model_subscriptions SET status='needs_reconnect' WHERE id=?", (sid,))
    assert "claude-opus-9-9" not in claude_rows(api)


def test_an_empty_claude_plan_list_is_neither_sent_nor_read(api, computers):
    """None would take every Claude model off the pickers: an empty list is refused as no list, and one kept as empty
    is not read."""
    e, _ = computers
    sid = add(api, "claude_login", full(minutes=360))["id"]
    select(api, e)
    everything = claude_rows(api)
    request_usage(api, sid)
    [usage] = poll(api, e, sid)["usage"]
    body = {"id": usage["id"], "state": "succeeded", "seven_day": window(42), "claude_models": []}
    assert post(api, f"runner-claude-logins/{sid}/usage", body, e["token"])["state"] == "succeeded"
    with api.app.state.store.transaction() as c:
        assert "claude_models" not in claude_login._usage_meta(c, sid)
        claude_login._save_usage_meta(c, sid, {"claude_models": []})
    assert claude_rows(api) == everything


def test_a_turns_model_week_shows_on_the_model_row_the_plans_read_named(api):
    """A turn's model-scoped weekly window (Claude Code's `seven_day_overage_included`, runner-rs claude.rs
    `rate_limit_windows`) is the week of one model: the first model-scoped limit the plan's last usage read listed
    (`scoped_model`). Settings > Providers shows that row at the turn's percentage while the turn is newer than the read,
    never as the plan's week, never on another model, and holds keep reading the read's own figure."""
    setup(api)
    company(api)
    machine = computer(api, "Plan computer")
    sid = add(api, "claude_login", full())["id"]
    agent_on(api, machine, "ops", sid)
    turn(api, machine, "ops")
    read_at = H.now()
    past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()

    def read(models, scoped="Opus", at=read_at):
        with api.app.state.store.transaction() as c:
            meta = claude_login._usage_meta(c, sid)
            mark = {"reported_at": at, "status": None, "origin": "subscription", "subscription_id": sid}
            meta.update(reading={**window(40), **mark}, models=models, scoped_model=scoped)
            claude_login._save_usage_meta(c, sid, meta)

    def rows():
        [plan] = get(api, "model-subscriptions")["subscriptions"]
        return [(m["model"], m["used_percent"]) for m in plan["usage"].get("models", [])], plan["usage"]

    def hold_windows():
        found = []
        with api.app.state.store.read() as c:
            sub = dict(c.execute("SELECT * FROM model_subscriptions WHERE id=?", (sid,)).fetchone())
            ctx = {"runners": {}, "grants": {}, "meta": {SR.plan_key(sid): claude_login._usage_meta(c, sid)}}
            MS._plan_usage(c, sub, "claude", ctx, windows=found)
        return [(name, used) for kind, name, used, *_ in found if kind == "model"]

    read([{"model": "Opus", **window(70)}, {"model": "Sonnet", **window(10)}])
    origin = {"origin": "subscription", "subscription_id": sid}
    answer = heartbeat(
        api, machine, "ops", model_weekly={**window(100), "reported_at": H.shift(read_at, seconds=2), **origin}
    )
    assert answer["subscription_usage_models"] is True
    with api.app.state.store.read() as c:
        assert metadata(c, SR.plan_key(sid))["turn_model_weekly"]["used_percent"] == 100
    shown, usage = rows()
    assert shown == [("Opus", 100), ("Sonnet", 10)]
    assert (usage["window"], usage["used_pct"], usage["weekly_used_pct"]) == ("week", 40, 40)
    # Shown only: a hold on Opus still reads the read's 70, not the turn's 100.
    assert hold_windows() == [("Opus", 70), ("Sonnet", 10)]
    # The model the read named first has reset since: the turn's figure lands on no other model.
    read([{"model": "Opus", "used_percent": 70, "resets_at": past}, {"model": "Sonnet", **window(10)}])
    assert rows()[0] == [("Sonnet", 10)]
    # A read that named no model-scoped limit (an older computer) moves no row.
    read([{"model": "Opus", **window(70)}, {"model": "Sonnet", **window(10)}], scoped=None)
    assert rows()[0] == [("Opus", 70), ("Sonnet", 10)]
    # A read taken after the turn is the model's newer figure again.
    read([{"model": "Opus", **window(70)}, {"model": "Sonnet", **window(10)}], at=H.shift(read_at, seconds=5))
    assert rows()[0] == [("Opus", 70), ("Sonnet", 10)]
