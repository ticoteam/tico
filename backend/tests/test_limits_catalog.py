"""Tests for the centralized Limits catalog facade, privacy guards, targeted runaway release, and call follow-up caps."""

import importlib
import uuid

import pytest

from backend import (
    agent_ops_act,
    area_hooks,
    holds,
    limits_catalog,
    run_failures,
    task_caps,
    turn_budgets,
)
from backend.auth import Identity
from backend.store import H
from backend.tests.helpers.api import get, post


def _patch(api, path, body, token="ana-test", expected=200):
    resp = api.patch(
        f"/api/v2/{path}",
        json=body,
        headers={"Authorization": f"Bearer {token}", "Idempotency-Key": str(uuid.uuid4())},
    )
    assert resp.status_code == expected, resp.text
    return resp.json() if resp.content else {}


def test_every_catalog_row_maps_to_a_live_runtime_enforcer(api):
    known = {entry[0] for entry in limits_catalog.LIVE_CATALOG}
    for row_id, _section, mod_name, symbol in limits_catalog.LIVE_CATALOG:
        mod = importlib.import_module(mod_name)
        assert hasattr(mod, symbol), f"{row_id} points to missing {mod_name}.{symbol}"

    data = get(api, "limits")
    for row in data["money"]["rows"]:
        base_id = row["id"].split(":", 1)[0]
        assert base_id in known, f"Money row {row['id']} missing from LIVE_CATALOG"
    for row in data["pace"]["rows"]:
        assert row["enforcer_id"] in known, f"Pace row {row['id']} missing from LIVE_CATALOG"


def test_limits_catalog_edits_delegate_to_existing_stores_and_enforce_rbac(api):
    after_default = _patch(api, "limits", {"target": "ai_default", "period": "monthly", "amount_usd": 75})
    default_row = next(r for r in after_default["money"]["rows"] if r["id"] == "ai.agent_default")
    assert default_row["cap_usd"] == 75.0

    after_sub = _patch(api, "limits", {"target": "count_subscription", "enabled": False})
    assert after_sub["money"]["count_subscription"] is False

    after_decide = _patch(api, "limits", {"target": "decide_monthly", "amount_usd": 120})
    decide_row = next(r for r in after_decide["money"]["rows"] if r["id"] == "decide.monthly")
    assert decide_row["cap_usd"] == 120.0

    after_letters = _patch(api, "limits", {"target": "letters_monthly", "amount_usd": 45})
    letters_row = next(r for r in after_letters["money"]["rows"] if r["id"] == "letters.monthly")
    assert letters_row["cap_usd"] == 45.0

    after_alerts = _patch(api, "limits", {"target": "alerts_company", "amount_usd": 80})
    alerts_row = next(r for r in after_alerts["money"]["rows"] if r["id"] == "alerts.monthly")
    assert alerts_row["cap_usd"] == 80.0

    # Alerts reject no_limit=True because 0 disables paid alerts instead of removing the cap.
    _patch(api, "limits", {"target": "alerts_company", "no_limit": True}, expected=422)

    after_runaway = _patch(api, "limits", {"target": "runaway_default", "turns_per_hour": 120, "turns_per_day": 900})
    assert after_runaway["safety"]["turns_per_hour"] == 120
    assert after_runaway["safety"]["turns_per_day"] == 900

    # Non-admin member cannot mutate company defaults or open a hidden scope.
    _patch(
        api,
        "limits",
        {"target": "ai_default", "period": "monthly", "amount_usd": 999},
        token="cara-test",
        expected=403,
    )
    _patch(api, "limits", {"target": "decide_monthly", "amount_usd": 999}, token="cara-test", expected=403)
    get(api, "limits?scope=bot:does-not-exist", token="cara-test", expected=404)

    # Agent Ops PATCH /api/v2/limits always requires human confirmation.
    assert agent_ops_act.card_for_person("PATCH", "/api/v2/limits", {"target": "ai_default", "amount_usd": 10}) is True


def test_finance_cutoff_redacts_name_and_link_without_finance_read_access(api, monkeypatch):
    class _Cut:
        name = "AI services"
        period = "month"
        budget_id = "fin-ai-1"
        until = "2026-11-01T00:00:00Z"

    class _Cuts:
        def of(self, bot):
            return _Cut() if bot == "ops" else None

    finance = area_hooks.finance()
    monkeypatch.setattr(finance, "cutoffs", lambda c, at=None: _Cuts())

    monkeypatch.setattr(finance, "can_read_budget", lambda c, actor, bid: actor == "human:ana" and bid == "fin-ai-1")
    owner_view = get(api, "limits")
    owner_fin = next(item for item in owner_view["active"] if item["kind"] == "finance" and item["subject_id"] == "ops")
    assert '"AI services"' in owner_fin["sentence"]
    assert owner_fin["href"] == "/company/finance?tab=budgets"

    monkeypatch.setattr(finance, "can_read_budget", lambda c, actor, bid: False)
    redacted_view = get(api, "limits")
    redacted_fin = next(
        item for item in redacted_view["active"] if item["kind"] == "finance" and item["subject_id"] == "ops"
    )
    assert "AI services" not in redacted_fin["sentence"]
    assert "paused by a Finance budget" in redacted_fin["sentence"]
    assert redacted_fin["href"] is None


def test_targeted_runaway_release_preserves_unrelated_failing_hold(api):
    store = api.app.state.store
    with store.transaction() as c:
        holds.put(
            c,
            holds.RUNAWAY,
            "bot",
            "ops",
            actor=H.TICO_ACTOR,
            reason="Tico stopped Ops: 300 runs in the last hour.",
            details={"window": "hour", "runs": 300, "budget": 300},
        )
        holds.put(
            c,
            holds.FAILING,
            "bot",
            "ops",
            actor=H.TICO_ACTOR,
            reason="Five failed runs in a row",
            details={"error_class": "timeout", "held_at": H.now()},
            streak=5,
        )

    res = post(api, "limits/release", {"bot": "ops"})
    assert res["released"] is True
    with store.read() as c:
        assert not turn_budgets.get(c, "ops").get("held_at")
        assert run_failures.is_held(run_failures.get(c, "ops"))


def test_call_follow_up_records_task_cap_and_trips_on_second_send(api, inside_one_half_hour):
    from backend.modules.channels.calls import call_follow_ups

    store = api.app.state.store
    auth = api.app.state.auth
    owner_who = Identity("human:ana", "owner", "ana@acme.example")
    # Put cara reporting to bot:ops so a human->bot call follow-up exercises task_caps.check + record directly.
    with store.transaction() as c:
        c.execute("UPDATE bot_config SET reports_to='bot:ops' WHERE bot='inbox'")
        task_caps.apply(c, owner_who.actor, "bot:inbox", "bot:ops", 1)
        row = {"id": "call-cap-test", "live_meeting_id": "mtg-cap-test", "thread_id": "thr-cap-test"}
        now = H.now()
        c.execute(
            "INSERT OR IGNORE INTO conversations(id, kind, subject, participants, created_at) "
            "VALUES(?, 'channel', 'Cap call', '[\"human:ana\",\"bot:inbox\",\"bot:ops\"]', ?)",
            (row["thread_id"], now),
        )
        c.execute(
            "INSERT INTO live_meetings(id, owner_actor, title, state, window_ms, created_at, updated_at, started_at) "
            "VALUES(?, 'human:ana', 'Cap test call', 'live', 30000, ?, ?, ?)",
            (row["live_meeting_id"], now, now, now),
        )
        c.execute(
            "INSERT INTO calls(id, thread_id, live_meeting_id, connector_actor, title, state, room_name, started_at, created_at, updated_at) "
            "VALUES(?, ?, ?, 'human:ana', 'Cap test call', 'live', 'room-cap-test', ?, ?, ?)",
            (row["id"], row["thread_id"], row["live_meeting_id"], now, now, now),
        )
        bot_who = Identity("bot:inbox", "bot", "inbox@acme.example")
        first = call_follow_ups.file_task(c, auth, bot_who, row, "ops", "First follow-up from call")
        assert first["task_id"]
        assert len(task_caps.counted(c, "bot:inbox", "bot:ops")) == 1
        with pytest.raises(task_caps.Capped):
            call_follow_ups.file_task(c, auth, bot_who, row, "ops", "Second follow-up hits cap")
    catalog = get(api, "limits?scope=bot:inbox")
    tc_row = next(r for r in catalog["pace"]["rows"] if r["id"] == "task_caps")
    assert tc_row["pairs"] and tc_row["pairs"][0]["used_today"] == 1


def test_input_validation_guards_against_accidental_clear_and_fractional_alerts(api):
    _patch(api, "limits", {"target": "ai_default", "period": "monthly", "amount_usd": 75})
    # Omitting amount_usd without no_limit/use_default must fail 422 and preserve $75.
    _patch(api, "limits", {"target": "ai_default", "period": "monthly"}, expected=422)
    after = get(api, "limits")
    default_row = next(r for r in after["money"]["rows"] if r["id"] == "ai.agent_default")
    assert default_row["cap_usd"] == 75.0

    # Fractional dollar on alerts must fail 422 instead of rounding $0.49 to $0 (disabling paid alerts).
    _patch(api, "limits", {"target": "alerts_company", "amount_usd": 0.49}, expected=422)
    _patch(api, "limits", {"target": "alerts_me", "amount_usd": 0.49}, expected=422)

    # Letters explicitly allows $0 (0 blocks postage) as well as no_limit=True.
    after_zero = _patch(api, "limits", {"target": "letters_monthly", "amount_usd": 0})
    letters_row = next(r for r in after_zero["money"]["rows"] if r["id"] == "letters.monthly")
    assert letters_row["cap_usd"] == 0.0


def test_idempotent_replay_rebuilds_catalog_under_current_permissions(api, monkeypatch):
    class _Cut:
        name = "Secret Finance Cap"
        period = "month"
        budget_id = "fin-secret-1"
        until = "2026-11-01T00:00:00Z"

    class _Cuts:
        def of(self, bot):
            return _Cut() if bot == "ops" else None

    finance = area_hooks.finance()
    monkeypatch.setattr(finance, "cutoffs", lambda c, at=None: _Cuts())
    monkeypatch.setattr(finance, "can_read_budget", lambda c, actor, bid: True)

    idem = str(uuid.uuid4())
    r1 = api.patch(
        "/api/v2/limits",
        json={"target": "decide_monthly", "amount_usd": 90},
        headers={"Authorization": "Bearer ana-test", "Idempotency-Key": idem},
    )
    assert r1.status_code == 200
    assert any("Secret Finance Cap" in item["sentence"] for item in r1.json()["active"])

    # Revoke Finance read access and replay the exact same Idempotency-Key: secret name must NOT replay.
    monkeypatch.setattr(finance, "can_read_budget", lambda c, actor, bid: False)
    r2 = api.patch(
        "/api/v2/limits",
        json={"target": "decide_monthly", "amount_usd": 90},
        headers={"Authorization": "Bearer ana-test", "Idempotency-Key": idem},
    )
    assert r2.status_code == 200
    assert not any("Secret Finance Cap" in item["sentence"] for item in r2.json()["active"])


def test_privacy_filtering_redacts_pools_tasks_routines_and_provider_ids(api, monkeypatch):
    from backend import assistant, usage_limits

    store = api.app.state.store
    # Assistant classifies PATCH /api/v2/limits as a Confirm card (never plain run).
    assert assistant.allowed("PATCH", "/api/v2/limits", {"target": "company"}) == "card"

    with store.transaction() as c:
        usage_limits.save_pool(c, usage_limits.COMPANY, {"monthly_usd": 1.0}, "human:ana")
        # Record $5 of real spend for ops in current month.
        now = H.now()
        c.execute(
            "INSERT INTO attempts(id, bot_id, created_at, started_at, settled_at, est_cost_usd, billing) "
            "VALUES('att-lim-spend', 'ops', ?, ?, ?, 5.0, 'api')",
            (now, now, now),
        )
        # Private task hold on a task cara cannot see.
        c.execute(
            "INSERT INTO tasks(id, title, requester_id, owner_id, status, visibility, created_at, updated_at) "
            "VALUES('task-priv-lim', 'Secret task', 'human:ana', 'bot:ops', 'open', 'private', ?, ?)",
            (now, now),
        )
        holds.put(
            c,
            holds.LIMITED,
            "task",
            "task-priv-lim",
            actor=H.TICO_ACTOR,
            action="pr.requeue",
            until_at=H.shift(now, seconds=3600),
            details={"count": 5, "limit": 5, "window": "day"},
        )
        # Provider quota hold with raw computer/login-profile id.
        holds.put(
            c,
            holds.LOGIN_LIMIT,
            "login",
            "runner-secret-42:prof-x:claude",
            actor=H.TICO_ACTOR,
            reason="Provider quota reached",
        )

    # Admin sees real $5 spend meter on company pool and clean provider label (no raw login-profile id).
    owner_view = get(api, "limits")
    comp_row = next(r for r in owner_view["money"]["rows"] if r["id"] == "ai.company_pool")
    assert comp_row["spent_usd"] == 5.0
    prov_items = [i for i in owner_view["active"] if i["kind"] == "provider_quota"]
    assert prov_items and "runner-secret-42" not in str(prov_items)

    # Restricted member who cannot see every bot must NOT see company pool amounts in Right now,
    # private task holds, or provider quota holds.
    monkeypatch.setattr(api.app.state.auth, "visible_bot", lambda c, who, slug: slug == "ops")
    member_view = get(api, "limits", token="cara-test")
    member_spend = [i for i in member_view["active"] if i["kind"] == "spend" and i["subject_id"] == "ops"]
    assert member_spend and "$5" not in member_spend[0]["sentence"] and "$1" not in member_spend[0]["sentence"]
    assert not any(i["subject_id"] == "task-priv-lim" for i in member_view["active"])
    assert not any(i["kind"] == "provider_quota" for i in member_view["active"])


def test_lapsed_provider_quota_hold_leaves_right_now_while_a_current_one_stays(api):
    store = api.app.state.store
    now = H.now()
    with store.transaction() as c:
        for login, until in (
            ("runner-a:prof:claude", H.shift(now, days=-30)),
            ("runner-b:prof:codex", H.shift(now, hours=2)),
        ):
            holds.put(c, holds.LOGIN_LIMIT, "login", login, actor=H.TICO_ACTOR, reason=f"{login} quota", until_at=until)
        lapsed_id, current_id = (
            str(c.execute("SELECT id FROM holds WHERE holdable_id=?", (login,)).fetchone()["id"])
            for login in ("runner-a:prof:claude", "runner-b:prof:codex")
        )
        assert c.execute("SELECT released_at FROM holds WHERE id=?", (lapsed_id,)).fetchone()["released_at"] is None

    shown = {i["id"] for i in get(api, "limits")["active"] if i["kind"] == "provider_quota"}
    assert f"provider:{current_id}" in shown
    assert f"provider:{lapsed_id}" not in shown


def test_autonomous_bot_cannot_patch_limits_and_release_checks_visibility(api, monkeypatch):
    # Autonomous bot identity cannot mutate via PATCH /api/v2/limits without human confirmation.
    from backend.store import Problem
    from backend.tests.helpers.groups_leads import as_bot

    token = "ops-lim-test"
    as_bot(api, "ops", token)
    _patch(
        api,
        "limits",
        {"target": "runaway_bot", "scope_id": "ops", "turns_per_hour": 0, "expected_revision": 1},
        token=token,
        expected=403,
    )

    # Hidden bot returns 404 on release via turn_budgets.check_release.
    def _deny(c, who, slug):
        raise Problem("not_found", "Bot not found", 404)

    monkeypatch.setattr(api.app.state.auth, "require_see", _deny)
    post(api, "limits/release", {"bot": "ops"}, token=token, expected=404)


def test_see_only_member_cannot_read_bot_spend_run_counts_or_pools_and_strict_bounds_hold(api):
    from backend import assistant, usage_limits

    store = api.app.state.store
    with store.transaction() as c:
        now = H.now()
        usage_limits.save_default(c, {"monthly_usd": 1.0}, True, "human:ana")
        c.execute(
            "INSERT INTO attempts(id, bot_id, created_at, started_at, settled_at, est_cost_usd, billing) "
            "VALUES('att-lim-see', 'ops', ?, ?, ?, 4.0, 'api')",
            (now, now, now),
        )

    # Admin sees ops blocked by inherited company default -> Raise targets ai_default (not ai_agent).
    owner_view = get(api, "limits")
    ops_spend = next(i for i in owner_view["active"] if i["kind"] == "spend" and i["subject_id"] == "ops")
    assert ops_spend["target"] == "ai_default" and ops_spend["scope_id"] == "company"

    # Non-admin member (cara) who can see ops (not manage/own it) must get redacted spend, pools, and run counts.
    cara_bot = get(api, "limits?scope=bot:ops", token="cara-test")
    comp_row = next(r for r in cara_bot["money"]["rows"] if r["id"] == "ai.company_pool")
    assert comp_row["redacted"] is True and comp_row["spent_usd"] is None
    bot_row = next(r for r in cara_bot["money"]["rows"] if r["id"] == "ai.agent:ops")
    assert bot_row["redacted"] is True and bot_row["spent_usd"] is None and bot_row["periods"] == []
    assert cara_bot["safety"]["runs_hour"] is None and cara_bot["safety"]["runs_day"] is None
    cara_active = [i for i in cara_bot["active"] if i["kind"] == "spend" and i["subject_id"] == "ops"]
    assert cara_active and "$4" not in cara_active[0]["sentence"] and "$1" not in cara_active[0]["sentence"]

    # Strict validation: ai_agent rejects no_limit=True; runaway rejects 0 without no_limit; Decide rejects <$0.01.
    _patch(api, "limits", {"target": "ai_agent", "scope_id": "ops", "no_limit": True}, expected=422)
    _patch(api, "limits", {"target": "runaway_default", "turns_per_hour": 0}, expected=422)
    _patch(api, "limits", {"target": "decide_monthly", "amount_usd": 0.004}, expected=422)
    assert assistant.allowed("PATCH", "/api/v2/limits", {"target": "alerts_company", "amount_usd": 10}) == "person"
    assert assistant.allowed("PATCH", "/api/v2/limits", {"target": "ai_default", "amount_usd": 50}) == "card"


def test_patch_all_targets_validation_team_scope_routines_and_finance_hook(api):
    from backend import company_pause

    store = api.app.state.store
    now = H.now()

    # Create a real org group with ops as member, a routine with spend_cap + runaway hold, and company pause.
    post(api, "groups", {"name": "Engineering", "add": {"people": ["ana"], "bots": ["ops"]}})
    with store.transaction() as c:
        c.execute(
            "INSERT INTO automations(id, name, owner_id, trigger_type, enabled, builtin, flow, version, "
            "created_at, created_by_id, updated_at, found_since) "
            "VALUES('auto-cap-1', 'Nightly sync', 'human:ana', 'manual', 1, 0, "
            '\'{"owner":"person:ana","spend_cap":{"per_30m":12.5}}\', '
            "1, ?, 'human:ana', ?, ?)",
            (now, now, now),
        )
        holds.put(
            c,
            holds.RUNAWAY,
            "automation",
            "auto-cap-1",
            actor=H.TICO_ACTOR,
            reason="Routine tripped flood guard",
        )
        holds.put(
            c,
            holds.LIMITED,
            "conversation",
            "misc-hold-1",
            actor=H.TICO_ACTOR,
            action="bot.run",
            until_at=H.shift(now, seconds=600),
            details={"count": 1, "limit": 1, "window": "min"},
        )
        company_pause.pause(c, api.app.state.auth, Identity("human:ana", "owner", "ana@acme.example"))

    # Company scope includes company pause, routine flood guard, routine spend cap, and non-bot hold for admin.
    comp = get(api, "limits")
    assert any(i["kind"] == "company_paused" for i in comp["active"])
    assert any(i["kind"] == "routine_guard" and i["subject_id"] == "auto-cap-1" for i in comp["active"])
    routine_row = next(r for r in comp["money"]["rows"] if r["id"] == "routine.per_30m")
    assert routine_row["overrides_count"] == 1
    # Non-admin member skips non-bot/non-task pace hold and hidden routines.
    member_comp = get(api, "limits", token="cara-test")
    assert not any(i["subject_id"] == "misc-hold-1" for i in member_comp["active"])

    # Team scope read + 404 on unknown team.
    team_view = get(api, "limits?scope=team:engineering")
    assert team_view["scope"]["kind"] == "team" and team_view["scope"]["id"] == "engineering"
    get(api, "limits?scope=team:does-not-exist", expected=404)
    get(api, "limits?scope=bad:scope", expected=422)

    # Company pool, team pool, agent cap, count_subscription, decide, letters, alerts_me validation & saves.
    _patch(api, "limits", {"target": "ai_company_pool", "period": "monthly", "amount_usd": 500})
    _patch(api, "limits", {"target": "ai_company_pool", "period": "monthly", "no_limit": True})
    _patch(api, "limits", {"target": "ai_team_pool", "period": "monthly", "amount_usd": 100}, expected=422)
    _patch(api, "limits", {"target": "ai_team_pool", "scope_id": "engineering", "period": "monthly", "amount_usd": 100})
    _patch(api, "limits", {"target": "ai_agent", "period": "monthly", "amount_usd": 25}, expected=422)
    _patch(api, "limits", {"target": "ai_agent", "scope_id": "ops", "period": "daily", "amount_usd": 10})
    _patch(api, "limits", {"target": "ai_agent", "scope_id": "ops", "period": "monthly", "amount_usd": 25})
    cleared_agent = _patch(
        api,
        "limits",
        {"target": "ai_agent", "scope_id": "ops", "scope": "bot:ops", "period": "monthly", "use_default": True},
    )
    ops_row = next(r for r in cleared_agent["money"]["rows"] if r["id"] == "ai.agent:ops")
    daily_p = next(p for p in ops_row["periods"] if p["period"] == "daily")
    assert daily_p["origin"] == "own" and daily_p["cap_usd"] == 10.0
    _patch(api, "limits", {"target": "ai_agent", "scope_id": "ops", "period": "daily", "use_default": True})
    _patch(api, "limits", {"target": "count_subscription", "enabled": True}, token="cara-test", expected=403)
    _patch(api, "limits", {"target": "count_subscription"}, expected=422)
    _patch(api, "limits", {"target": "decide_monthly", "period": "daily", "amount_usd": 50}, expected=422)
    _patch(api, "limits", {"target": "decide_monthly", "no_limit": True})
    _patch(api, "limits", {"target": "letters_monthly", "period": "daily", "amount_usd": 50}, expected=422)
    letters_subcent = _patch(api, "limits", {"target": "letters_monthly", "amount_usd": 0.004})
    letters_row = next(r for r in letters_subcent["money"]["rows"] if r["id"] == "letters.monthly")
    assert letters_row["cap_usd"] == pytest.approx(0.004)
    _patch(api, "limits", {"target": "letters_monthly", "no_limit": True})
    _patch(api, "limits", {"target": "letters_monthly", "amount_usd": 2_000_000}, expected=422)
    _patch(api, "limits", {"target": "alerts_company", "period": "daily", "amount_usd": 20}, expected=422)
    _patch(api, "limits", {"target": "alerts_company"}, expected=422)
    _patch(api, "limits", {"target": "alerts_company", "amount_usd": 200_000}, expected=422)
    _patch(api, "limits", {"target": "alerts_me", "period": "daily", "amount_usd": 20}, expected=422)
    _patch(api, "limits", {"target": "alerts_me", "no_limit": True}, expected=422)
    _patch(api, "limits", {"target": "alerts_me", "amount_usd": 20_000}, expected=422)
    _patch(api, "limits", {"target": "alerts_me", "amount_usd": 25})

    # Runaway defaults & bot overrides: validation, single-window no_limit preserving the other, full no_limit, use_default.
    _patch(api, "limits", {"target": "runaway_default", "turns_per_hour": 100}, token="cara-test", expected=403)
    _patch(
        api,
        "limits",
        {"target": "runaway_default", "scope_id": "engineering", "turns_per_hour": 100},
        expected=422,
    )
    _patch(api, "limits", {"target": "runaway_default", "turns_per_day": 0}, expected=422)
    _patch(api, "limits", {"target": "runaway_default"}, expected=422)
    _patch(api, "limits", {"target": "runaway_default", "turns_per_hour": 200, "turns_per_day": 1500})
    r_hr_off = _patch(api, "limits", {"target": "runaway_default", "turns_per_hour": 0, "no_limit": True})
    assert r_hr_off["safety"]["turns_per_hour"] == 0 and r_hr_off["safety"]["turns_per_day"] == 1500
    _patch(api, "limits", {"target": "runaway_default", "turns_per_hour": 200, "turns_per_day": 1500})
    r_day_off = _patch(api, "limits", {"target": "runaway_default", "turns_per_day": 0, "no_limit": True})
    assert r_day_off["safety"]["turns_per_hour"] == 200 and r_day_off["safety"]["turns_per_day"] == 0
    r_both_off = _patch(api, "limits", {"target": "runaway_default", "no_limit": True})
    assert r_both_off["safety"]["turns_per_hour"] == 0 and r_both_off["safety"]["turns_per_day"] == 0
    _patch(api, "limits", {"target": "runaway_default", "turns_per_hour": 200, "turns_per_day": 1500})

    _patch(api, "limits", {"target": "runaway_bot", "expected_revision": 1, "turns_per_hour": 50}, expected=422)
    _patch(api, "limits", {"target": "runaway_bot", "scope_id": "ops", "turns_per_hour": 50}, expected=422)
    _patch(
        api,
        "limits",
        {"target": "runaway_bot", "scope_id": "missing-bot", "expected_revision": 1, "turns_per_hour": 50},
        expected=404,
    )
    bot_cat = get(api, "limits?scope=bot:ops")
    rev = bot_cat["safety"]["revision"]
    _patch(api, "limits", {"target": "runaway_bot", "scope_id": "ops", "expected_revision": rev}, expected=422)
    _patch(
        api,
        "limits",
        {"target": "runaway_bot", "scope_id": "ops", "expected_revision": rev, "turns_per_hour": 0},
        expected=422,
    )
    _patch(
        api,
        "limits",
        {"target": "runaway_bot", "scope_id": "ops", "expected_revision": rev, "turns_per_day": 0},
        expected=422,
    )
    r_bot = _patch(
        api,
        "limits",
        {
            "target": "runaway_bot",
            "scope_id": "ops",
            "scope": "bot:ops",
            "expected_revision": rev,
            "turns_per_hour": 80,
            "turns_per_day": 500,
        },
    )
    rev = r_bot["safety"]["revision"]
    r_bot = _patch(
        api,
        "limits",
        {
            "target": "runaway_bot",
            "scope_id": "ops",
            "scope": "bot:ops",
            "expected_revision": rev,
            "turns_per_hour": 0,
            "no_limit": True,
        },
    )
    assert r_bot["safety"]["turns_per_hour"] == 0 and r_bot["safety"]["turns_per_day"] == 500
    rev = r_bot["safety"]["revision"]
    r_bot = _patch(
        api,
        "limits",
        {
            "target": "runaway_bot",
            "scope_id": "ops",
            "scope": "bot:ops",
            "expected_revision": rev,
            "turns_per_hour": 80,
            "turns_per_day": 500,
        },
    )
    rev = r_bot["safety"]["revision"]
    r_bot = _patch(
        api,
        "limits",
        {
            "target": "runaway_bot",
            "scope_id": "ops",
            "scope": "bot:ops",
            "expected_revision": rev,
            "turns_per_day": 0,
            "no_limit": True,
        },
    )
    assert r_bot["safety"]["turns_per_hour"] == 80 and r_bot["safety"]["turns_per_day"] == 0
    rev = r_bot["safety"]["revision"]
    r_bot = _patch(
        api,
        "limits",
        {"target": "runaway_bot", "scope_id": "ops", "scope": "bot:ops", "expected_revision": rev, "no_limit": True},
    )
    assert r_bot["safety"]["turns_per_hour"] == 0 and r_bot["safety"]["turns_per_day"] == 0
    rev = r_bot["safety"]["revision"]
    _patch(
        api,
        "limits",
        {"target": "runaway_bot", "scope_id": "ops", "scope": "bot:ops", "expected_revision": rev, "use_default": True},
    )

    # Task cap PATCH validation + set + remove.
    _patch(api, "limits", {"target": "task_cap", "scope_id": "bot:inbox"}, expected=422)
    with store.transaction() as c:
        c.execute("UPDATE bot_config SET reports_to='human:ana' WHERE bot='inbox'")
    _patch(api, "limits", {"target": "task_cap", "scope_id": "bot:inbox", "receiver": "human:ana"}, expected=422)
    _patch(
        api, "limits", {"target": "task_cap", "scope_id": "bot:inbox", "receiver": "bot:ops", "count": 5}, expected=422
    )
    _patch(api, "limits", {"target": "task_cap", "scope_id": "bot:inbox", "receiver": "human:ana", "count": 5})
    _patch(api, "limits", {"target": "task_cap", "scope_id": "bot:inbox", "receiver": "human:ana", "no_limit": True})

    # Invalid scope must fail BEFORE committing any mutation on both PATCH /limits and POST /limits/release.
    _patch(api, "limits", {"target": "ai_default", "period": "monthly", "amount_usd": 77})
    _patch(
        api,
        "limits",
        {"target": "ai_default", "scope": "team:", "period": "monthly", "amount_usd": 11},
        expected=422,
    )
    _patch(
        api,
        "limits",
        {"target": "ai_default", "scope": "team:does-not-exist", "period": "monthly", "amount_usd": 11},
        expected=404,
    )
    assert next(r for r in get(api, "limits")["money"]["rows"] if r["id"] == "ai.agent_default")["cap_usd"] == 77.0
    post(api, "limits/release", {"bot": "ops", "scope": "bad:scope"}, expected=422)

    # Delegated unconfirmed identity gets 403 confirm_required; confirmed delegated preserves `via` audit attribution.
    unconf_token = "ana-unconf-test"
    api.app.state.store.settings.test_identities[unconf_token] = Identity(
        "human:ana", "owner", "ana@acme.example", via="assistant", confirmed=False
    )
    _patch(
        api,
        "limits",
        {"target": "ai_default", "period": "monthly", "amount_usd": 10},
        token=unconf_token,
        expected=403,
    )
    conf_token = "ana-conf-test"
    api.app.state.store.settings.test_identities[conf_token] = Identity(
        "human:ana", "owner", "ana@acme.example", via="assistant", confirmed=True
    )
    _patch(
        api,
        "limits",
        {"target": "task_cap", "scope_id": "bot:inbox", "receiver": "human:ana", "count": 4},
        token=conf_token,
    )
    with store.read() as c:
        row = c.execute(
            "SELECT via FROM audit_log WHERE object LIKE 'task_cap:%' ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        assert row and row["via"] == "assistant"

    # Agent Ops excludes person-only alert targets from Confirm cards; Assistant allows non-alert proposals.
    from backend import agent_ops_act, assistant

    assert agent_ops_act.classify("PATCH", "/api/v2/limits", {"target": "alerts_company"}) is None
    assert agent_ops_act.classify("PATCH", "/api/v2/limits", {"target": "alerts_me"}) is None
    assert agent_ops_act.classify("PATCH", "/api/v2/limits", {"target": "ai_default"}) == "confirm"
    assert assistant.allowed("PATCH", "/api/v2/limits", {"target": "ai_default"}) == "card"
    assert assistant.allowed("PATCH", "/api/v2/limits", {"target": "alerts_company"}) == "person"
    assert assistant.valid_operation("PATCH", "/api/v2/limits", store.settings, "assistant") is True

    # Finance registration can_read_budget hook (not set up -> False; missing budget -> False; present -> reads_budget).
    from backend.modules.finance.finance import actions as FA
    from backend.modules.finance.finance import context as _fc

    fin = area_hooks.finance()
    with store.read() as c:
        assert fin.can_read_budget(c, "human:ana", "nonexistent") is False
    with store.transaction() as c:
        assert FA.ensure_setup(c, store.settings.owner_email)
        assert fin.can_read_budget(c, "human:ana", "nonexistent") is False
        budgets = _fc.load(c).budgets()
        assert budgets, "Expected Finance setup to seed at least one budget"
        bid = next(iter(budgets))
        assert fin.can_read_budget(c, "human:ana", bid) is True
        assert fin.can_read_budget(c, "human:cara", bid) is False


def test_wave2_pace_overrides_turn_budgets_storage_and_hold_id_binding(api):
    from backend import limits

    store = api.app.state.store

    # 1. Pace override company default (task.auto_run) + optimistic revision + no_limit + use_default + RBAC.
    cat = get(api, "limits")
    auto_row = next(r for r in cat["pace"]["rows"] if r["id"] == "task.auto_run")
    assert auto_row["can_edit"] is True and auto_row["target"] == "pace_override"
    min_w = next(w for w in auto_row["windows"] if w["window"] == "min")
    assert min_w["ceiling"] == 4 and min_w["revision"] == 0

    # Non-admin rejected; missing expected_revision -> 409; 0 without no_limit / contradictory count+use_default -> 422.
    _patch(
        api,
        "limits",
        {"target": "pace_override", "action": "task.auto_run", "window": "min", "count": 5, "expected_revision": 0},
        token="cara-test",
        expected=403,
    )
    _patch(
        api,
        "limits",
        {"target": "pace_override", "action": "task.auto_run", "window": "min", "count": 5},
        expected=422,
    )
    _patch(
        api,
        "limits",
        {"target": "pace_override", "action": "task.auto_run", "window": "min", "count": 0, "expected_revision": 0},
        expected=422,
    )
    _patch(
        api,
        "limits",
        {
            "target": "pace_override",
            "action": "task.auto_run",
            "window": "min",
            "count": 0,
            "use_default": True,
            "expected_revision": 0,
        },
        expected=422,
    )
    _patch(
        api,
        "limits",
        {"target": "pace_override", "action": "bad.act", "window": "min", "count": 5, "expected_revision": 0},
        expected=422,
    )
    _patch(
        api,
        "limits",
        {"target": "pace_override", "action": "task.auto_run", "window": "sec", "count": 5, "expected_revision": 0},
        expected=422,
    )
    _patch(
        api,
        "limits",
        {
            "target": "pace_override",
            "action": "task.auto_run",
            "scope_id": "bot:ops",
            "window": "min",
            "count": 5,
            "expected_revision": 0,
        },
        expected=422,
    )

    after_set = _patch(
        api,
        "limits",
        {"target": "pace_override", "action": "task.auto_run", "window": "min", "count": 6, "expected_revision": 0},
    )
    auto_after = next(r for r in after_set["pace"]["rows"] if r["id"] == "task.auto_run")
    min_after = next(w for w in auto_after["windows"] if w["window"] == "min")
    assert min_after["ceiling"] == 6 and min_after["origin"] == "company" and min_after["revision"] == 1

    # Stale expected_revision returns 409.
    _patch(
        api,
        "limits",
        {"target": "pace_override", "action": "task.auto_run", "window": "min", "count": 9, "expected_revision": 0},
        expected=409,
    )

    # no_limit sets 0; use_default clears back to code default (2).
    after_nl = _patch(
        api,
        "limits",
        {
            "target": "pace_override",
            "action": "task.auto_run",
            "window": "min",
            "no_limit": True,
            "expected_revision": 1,
        },
    )
    min_nl = next(
        w
        for w in next(r for r in after_nl["pace"]["rows"] if r["id"] == "task.auto_run")["windows"]
        if w["window"] == "min"
    )
    assert min_nl["ceiling"] == 0 and min_nl["revision"] == 2
    after_def = _patch(
        api,
        "limits",
        {
            "target": "pace_override",
            "action": "task.auto_run",
            "window": "min",
            "use_default": True,
            "expected_revision": 2,
        },
    )
    min_def = next(
        w
        for w in next(r for r in after_def["pace"]["rows"] if r["id"] == "task.auto_run")["windows"]
        if w["window"] == "min"
    )
    # Revision stays monotonic after clear (3), preventing ABA clear-and-recreate overwrites by a stale rev=1 editor!
    assert min_def["ceiling"] == 4 and min_def["origin"] == "default" and min_def["revision"] == 3
    _patch(
        api,
        "limits",
        {"target": "pace_override", "action": "task.auto_run", "window": "min", "count": 4, "expected_revision": 1},
        expected=409,
    )
    # Recreating advances to revision 4; a stale rev=1 save still fails 409.
    after_re = _patch(
        api,
        "limits",
        {"target": "pace_override", "action": "task.auto_run", "window": "min", "count": 4, "expected_revision": 3},
    )
    min_re = next(
        w
        for w in next(r for r in after_re["pace"]["rows"] if r["id"] == "task.auto_run")["windows"]
        if w["window"] == "min"
    )
    assert min_re["ceiling"] == 4 and min_re["revision"] == 4
    _patch(
        api,
        "limits",
        {"target": "pace_override", "action": "task.auto_run", "window": "min", "count": 99, "expected_revision": 1},
        expected=409,
    )

    # 2. Per-bot pace_override for bot.run (404 on unknown bot; valid save stored in limit_overrides).
    _patch(
        api,
        "limits",
        {
            "target": "pace_override",
            "action": "bot.run",
            "scope_id": "bot:missing",
            "window": "min",
            "count": 10,
            "expected_revision": 0,
        },
        expected=404,
    )
    bot_cat = _patch(
        api,
        "limits",
        {
            "target": "pace_override",
            "action": "bot.run",
            "scope": "bot:ops",
            "scope_id": "bot:ops",
            "window": "min",
            "count": 12,
            "expected_revision": 0,
        },
    )
    bot_run_row = next(r for r in bot_cat["pace"]["rows"] if r["id"] == "bot.run")
    assert bot_run_row["origin"] == "own" and bot_run_row["windows"][0]["ceiling"] == 12

    # 3. Turn budgets default & per-bot overrides persist in limit_overrides under action='runaway'.
    _patch(api, "limits", {"target": "runaway_default", "turns_per_hour": 111, "turns_per_day": 1111})
    with store.read() as c:
        comp_ovs = limits.get_overrides(c, "company", "runaway")
        assert comp_ovs["hr"]["ceiling"] == 111 and comp_ovs["day"]["ceiling"] == 1111

    # 4. Runaway release binds to hold_id so a stale incident click never releases a newer hold.
    with store.transaction() as c:
        hold = holds.put(
            c,
            holds.RUNAWAY,
            "bot",
            "ops",
            actor=H.TICO_ACTOR,
            reason="Tico stopped Ops: 111 runs in the last hour.",
            details={"window": "hour", "runs": 111, "budget": 111},
        )
    cat_held = get(api, "limits?scope=bot:ops")
    assert cat_held["safety"]["hold_id"] == hold["id"]
    stale = post(api, "limits/release", {"bot": "ops", "hold_id": "stale-hold-id"})
    assert stale["released"] is False
    with store.read() as c:
        assert turn_budgets.get(c, "ops").get("hold_id") == hold["id"]
    matched = post(api, "limits/release", {"bot": "ops", "hold_id": hold["id"]})
    assert matched["released"] is True

    # 5. SettingsAdmin undo of a bot turn_budget change restores both bot_settings and limit_overrides.
    bot_before = get(api, "limits?scope=bot:ops")
    rev_b = bot_before["safety"]["revision"]
    bot_after = _patch(
        api,
        "limits",
        {
            "target": "runaway_bot",
            "scope": "bot:ops",
            "scope_id": "ops",
            "expected_revision": rev_b,
            "turns_per_hour": 42,
        },
    )
    rev_u = bot_after["safety"]["revision"]
    with store.read() as c:
        chg = c.execute(
            "SELECT id FROM settings_changes WHERE bot='ops' AND field='turn_budget' ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        assert chg is not None
        assert limits.get_overrides(c, "bot:ops", "runaway")["hr"]["ceiling"] == 42
    post(api, f"settings/history/{chg['id']}/undo", {"expected_revision": rev_u})
    with store.read() as c:
        assert "hr" not in limits.get_overrides(c, "bot:ops", "runaway")
