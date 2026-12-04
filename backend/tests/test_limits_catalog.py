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


def test_call_follow_up_records_task_cap_and_trips_on_second_send(api):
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
