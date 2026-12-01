"""Tests for Autonomous Organization P0.3 (inline appeals court) and P0.4 (admission gate)."""

from __future__ import annotations

import json

import pytest

from backend import org_rule_check as C
from backend import org_rule_court as COURT
from backend import org_rule_gate as GATE
from backend import org_rules as R
from backend.store import H, Problem
from backend.tests.helpers.api import get, headers, post  # noqa: F401
from backend.tests.helpers.org_rules import org, rule


def _make_verdict(rule_rows: list[dict], *, author: str = "bot:ops", outcome: str = "broken", **extra) -> dict:
    broken = [r["id"] for r in rule_rows]
    base = {
        "author": author,
        "sender": author,
        "via": "",
        "operation": "message",
        "recipients": ["human:ana"],
        "rules": rule_rows,
        "digest": "digest-abc123",
        "broken": broken,
        "outcome": outcome,
        "error": None,
        "call": None,
        "cached": False,
        "draft": False,
        "matched": sorted((r["id"], r["version"]) for r in rule_rows),
        "place": None,
        "origin": None,
        "attempt_id": "",
        "context": {},
        "obj": "",
    }
    base.update(extra)
    return base


# ----------------------------------------------------------------------------- P0.3: tally & scope
def test_p03_tally_five_step_precedence():
    assert COURT.tally([])["outcome"] == "skip"
    assert (
        COURT.tally(
            [
                {"tier": "high", "decision": "permit", "constitutional_invalid": False},
                {"tier": "medium", "decision": "error", "constitutional_invalid": False},
            ]
        )["outcome"]
        == "skip"
    )

    # Constitutional flag beats permit/uphold when no error occurred.
    assert (
        COURT.tally(
            [
                {"tier": "high", "decision": "permit", "constitutional_invalid": True},
                {"tier": "medium", "decision": "uphold", "constitutional_invalid": False},
            ]
        )["outcome"]
        == "constitutional_flag"
    )

    assert (
        COURT.tally(
            [
                {"tier": "high", "decision": "permit", "constitutional_invalid": False},
                {"tier": "medium", "decision": "permit", "constitutional_invalid": False},
            ]
        )["outcome"]
        == "permit"
    )

    assert (
        COURT.tally(
            [
                {"tier": "high", "decision": "uphold", "constitutional_invalid": False},
                {"tier": "medium", "decision": "uphold", "constitutional_invalid": False},
            ]
        )["outcome"]
        == "uphold"
    )

    assert (
        COURT.tally(
            [
                {"tier": "high", "decision": "permit", "constitutional_invalid": False},
                {"tier": "medium", "decision": "uphold", "constitutional_invalid": False},
            ]
        )["outcome"]
        == "split"
    )


def test_p03_eligible_scope():
    block_rule = {"id": "r1", "version": 1, "if_broken": "block", "text": "No leaks."}
    warn_rule = {"id": "r2", "version": 1, "if_broken": "warn", "text": "Be brief."}
    esc_rule = {"id": "r3", "version": 1, "if_broken": "escalate", "text": "Ask first."}

    assert COURT.eligible(_make_verdict([block_rule])) is True
    assert COURT.eligible(_make_verdict([block_rule, warn_rule])) is True
    assert COURT.eligible(_make_verdict([warn_rule])) is False
    assert COURT.eligible(_make_verdict([block_rule, esc_rule])) is False
    assert COURT.eligible(_make_verdict([block_rule], draft=True)) is False
    assert COURT.eligible(_make_verdict([block_rule], outcome="too_large")) is False
    assert COURT.eligible(_make_verdict([block_rule], author="human:ana")) is False


# ----------------------------------------------------------------------------- P0.3: inline court + apply
def test_p03_advise_shadow_mode_leaves_hold_and_logs_event(api):
    org(api)
    store = api.app.state.store
    r = rule(
        api,
        {
            "kind": "internal",
            "text": "No unauthorized external promises.",
            "who": {"bots": ["ops"]},
            "if_broken": "block",
        },
    )
    r_row = {
        "id": r["id"],
        "version": r["version"],
        "if_broken": "block",
        "reviewer": None,
        "suggested_by": "human:ana",
        "text": r["text"],
    }
    verdict = _make_verdict([r_row])

    calls = []

    def fake_member(_store, tier, payload):
        calls.append(tier)
        return {
            "tier": tier,
            "decision": "permit",
            "constitutional_invalid": False,
            "reason": "lawful",
            "cost_usd": 0.01,
        }

    # Explicit diagnostic `advise` mode keeps holds unchanged.
    with store.transaction() as c:
        COURT.set_mode(c, "advise")
    ruling = COURT.review_inline(store, verdict, "Hello Ana, status is on track.", ask_member=fake_member)
    assert ruling is not None
    assert ruling["mode"] == "advise"
    assert ruling["outcome"] == "permit"
    assert ruling["cached"] is False
    assert sorted(calls) == ["high", "medium"]

    # Second call hits court cache (zero extra model calls).
    ruling2 = COURT.review_inline(store, verdict, "Hello Ana, status is on track.", ask_member=fake_member)
    assert ruling2 is not None and ruling2["cached"] is True
    assert len(calls) == 2

    # In advise mode, apply() STILL holds the output unchanged and records org_rule.court_advised.
    verdict["court"] = ruling
    with store.transaction() as c:
        res = C.apply(c, verdict, payload="Hello Ana, status is on track.")
        assert res is not None and "held" in res
        ev = c.execute("SELECT action, detail FROM events WHERE action='org_rule.court_advised'").fetchone()
        assert ev is not None
        detail = json.loads(ev["detail"])
        assert detail["applied"] == "advised"
        assert detail["outcome"] == "permit"
        # Spend tracked in isolated rule_court.spend bucket.
        assert COURT.spend_this_month(c) == pytest.approx(0.02, rel=1e-4)


def test_p03_release_mode_unanimous_permit_clears_block_and_preserves_warn(api):
    org(api)
    store = api.app.state.store
    r_block = rule(
        api, {"kind": "internal", "text": "No unapproved discounts.", "who": {"bots": ["ops"]}, "if_broken": "block"}
    )

    # Default mode is `release` (live enforcement, no shadow mode required).
    with store.read() as c:
        assert COURT.mode(c) == "release"

    def permit_member(_store, tier, _payload):
        return {
            "tier": tier,
            "decision": "permit",
            "constitutional_invalid": False,
            "reason": "false_positive",
            "cost_usd": 0.005,
        }

    # Block-only verdict -> cleared completely (apply returns None).
    b_row = {
        "id": r_block["id"],
        "version": r_block["version"],
        "if_broken": "block",
        "reviewer": None,
        "suggested_by": "human:ana",
        "text": r_block["text"],
    }
    v_block = _make_verdict([b_row], digest="digest-block-only")
    ruling = COURT.review_inline(store, v_block, "Regular status update.", ask_member=permit_member)
    assert ruling is not None and ruling["outcome"] == "permit"
    v_block["court"] = ruling
    with store.transaction() as c:
        res = C.apply(c, v_block, payload="Regular status update.")
        assert res is None
        holds = c.execute("SELECT count(*) FROM org_rule_holds").fetchone()[0]
        assert holds == 0
        ev = c.execute("SELECT action FROM events WHERE action='org_rule.court_permitted'").fetchone()
        assert ev is not None

    # Mixed block + warn verdict -> block cleared, warn preserved!
    r_warn = rule(
        api, {"kind": "internal", "text": "Keep replies concise.", "who": {"bots": ["ops"]}, "if_broken": "warn"}
    )
    w_row = {
        "id": r_warn["id"],
        "version": r_warn["version"],
        "if_broken": "warn",
        "reviewer": None,
        "suggested_by": "human:ana",
        "text": r_warn["text"],
    }
    v_mixed = _make_verdict([b_row, w_row], digest="digest-mixed")
    ruling_m = COURT.review_inline(store, v_mixed, "Long status update.", ask_member=permit_member)
    v_mixed["court"] = ruling_m
    with store.transaction() as c:
        res_m = C.apply(c, v_mixed, payload="Long status update.")
        assert res_m is not None and "warn" in res_m and "held" not in res_m


def test_p03_sub_cap_and_semaphore_skip_cleanly(api):
    org(api)
    store = api.app.state.store
    r = rule(api, {"kind": "internal", "text": "No spoilers.", "who": {"bots": ["ops"]}, "if_broken": "block"})
    r_row = {
        "id": r["id"],
        "version": r["version"],
        "if_broken": "block",
        "reviewer": None,
        "suggested_by": "human:ana",
        "text": r["text"],
    }
    verdict = _make_verdict([r_row], digest="digest-cap-test")

    called = []

    def should_not_run(_store, tier, _payload):
        called.append(tier)
        return {"tier": tier, "decision": "permit", "constitutional_invalid": False, "reason": "ok", "cost_usd": 0.01}

    # Exhaust the 20% court sub-cap (default monthly = $50 -> $10 court cap).
    with store.transaction() as c:
        H.event(c, "bot:ops", COURT.COURT_SPEND_ACTION, "org_rule_court", {"cost_usd": 12.0})
        assert COURT.over_sub_cap(c, store.settings) is True

    ruling = COURT.review_inline(store, verdict, "Hello", ask_member=should_not_run)
    assert ruling is not None and ruling["outcome"] == "skip" and ruling["reason"] == "sub_cap_exhausted"
    assert called == []

    # Clear spend and saturate the semaphore slots.
    with store.transaction() as c:
        c.execute("DELETE FROM events WHERE action=?", (COURT.COURT_SPEND_ACTION,))
    assert COURT._SLOTS.acquire(blocking=False)
    assert COURT._SLOTS.acquire(blocking=False)
    try:
        ruling_busy = COURT.review_inline(store, verdict, "Hello", ask_member=should_not_run)
        assert ruling_busy is not None and ruling_busy["outcome"] == "skip" and ruling_busy["reason"] == "court_busy"
        assert called == []
    finally:
        COURT._SLOTS.release()
        COURT._SLOTS.release()


# ----------------------------------------------------------------------------- P0.4: admission gate
def test_p04_human_direct_write_never_blocked_and_advisory_logged(api):
    org(api)
    store = api.app.state.store
    created = rule(api, {"kind": "internal", "text": "Always sign emails with team name.", "who": {"bots": ["ops"]}})
    assert created["status"] == "active"
    assert created["gate"] is None

    with store.transaction() as c:
        row = R._get(c, created["id"])
        res = {
            "verdict": "refer",
            "reason": "overlaps existing style rule",
            "model": "test-judge",
            "candidate_digest": GATE.candidate_digest(row),
            "constitution_hash": GATE.constitution_hash(c),
            "at": H.now(),
        }
        GATE.save_gate_result(c, created["id"], res)
        GATE.record_advisory_if_needed(c, "human:ana", created["id"], res)
        ev = c.execute("SELECT action, detail FROM events WHERE action='org_rule.gate_advisory'").fetchone()
        assert ev is not None
        assert json.loads(ev["detail"])["verdict"] == "refer"


def test_p04_suggested_rule_accept_enforces_prior_reject_even_when_stale(api):
    org(api)
    store = api.app.state.store

    # Ops bot suggests a rule -> lands as `suggested`.
    res = api.post(
        "/api/v2/rules",
        json={"kind": "internal", "text": "Never reply to customers on Fridays.", "who": {"bots": ["ops"]}},
        headers=headers("ops-test"),
    )
    assert res.status_code in (200, 201), res.text
    sug = res.json()
    assert sug["status"] == "suggested"

    # 1. With no gate result yet (still running), human accept succeeds cleanly.
    res_s2 = api.post(
        "/api/v2/rules",
        json={"kind": "internal", "text": "Include ticket id in replies.", "who": {"bots": ["ops"]}},
        headers=headers("ops-test"),
    )
    assert res_s2.status_code in (200, 201), res_s2.text
    sug2 = res_s2.json()
    acc2 = api.post(
        f"/api/v2/rules/{sug2['id']}/accept",
        json={"version": sug2["version"]},
        headers=headers("ana-test"),
    )
    assert acc2.status_code == 200, acc2.text
    assert acc2.json()["rule"]["status"] == "active"

    # 2. Save a `reject` gate verdict on `sug`.
    with store.transaction() as c:
        row = R._get(c, sug["id"])
        GATE.save_gate_result(
            c,
            sug["id"],
            {
                "verdict": "reject",
                "reason": "obstructs required customer support work",
                "model": "test-judge",
                "candidate_digest": GATE.candidate_digest(row),
                "constitution_hash": GATE.constitution_hash(c),
                "at": H.now(),
            },
        )

    # Normal accept -> 409 gate_rejected.
    blocked = api.post(
        f"/api/v2/rules/{sug['id']}/accept",
        json={"version": sug["version"]},
        headers=headers("ana-test"),
    )
    assert blocked.status_code == 409
    assert blocked.json()["error"]["code"] == "gate_rejected"

    # Opus R3 invariant: changing Who on accept makes candidate_digest stale,
    # yet prior `reject` STILL requires explicit `override_gate=True`!
    stale_blocked = api.post(
        f"/api/v2/rules/{sug['id']}/accept",
        json={"version": sug["version"], "who": {"all_bots": True}},
        headers=headers("ana-test"),
    )
    assert stale_blocked.status_code == 409
    assert stale_blocked.json()["error"]["code"] == "gate_rejected"

    # Explicit override_gate=True succeeds and writes an audit event.
    overridden = api.post(
        f"/api/v2/rules/{sug['id']}/accept",
        json={"version": sug["version"], "who": {"all_bots": True}, "override_gate": True},
        headers=headers("ana-test"),
    )
    assert overridden.status_code == 200, overridden.text
    assert overridden.json()["rule"]["status"] == "active"
    with store.read() as c:
        ev = c.execute("SELECT action, detail FROM events WHERE action='org_rule.gate_overridden'").fetchone()
        assert ev is not None
        detail = json.loads(ev["detail"])
        assert detail["stale"] is True


def test_p04_evaluate_rule_populates_gate_and_logs_advisory(api):
    org(api)
    store = api.app.state.store
    res = api.post(
        "/api/v2/rules",
        json={"kind": "internal", "text": "Never send any customer emails.", "who": {"bots": ["ops"]}},
        headers=headers("ops-test"),
    )
    assert res.status_code in (200, 201), res.text
    sug = res.json()

    def fake_gate(_store, payload):
        assert payload["candidate"]["id"] == sug["id"]
        return {"verdict": "reject", "reason": "blocks core support workflow", "model": "high-test"}

    out = GATE.evaluate_rule(store, sug["id"], "bot:ops", ask_gate=fake_gate)
    assert out is not None and out["verdict"] == "reject"

    # Rule view now exposes the populated gate dict, and accept requires override_gate=true.
    fetched = api.get(f"/api/v2/rules/{sug['id']}", headers=headers("ana-test")).json()
    assert fetched["gate"]["verdict"] == "reject"
    blocked = api.post(
        f"/api/v2/rules/{sug['id']}/accept",
        json={"version": sug["version"]},
        headers=headers("ana-test"),
    )
    assert blocked.status_code == 409
    assert blocked.json()["error"]["code"] == "gate_rejected"
