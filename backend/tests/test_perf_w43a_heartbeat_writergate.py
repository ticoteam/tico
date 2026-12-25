"""Wave 43A: offload heartbeat readiness/profile normalization from WriterGate."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from backend import execution_machines as EM
from backend import hubdb as H
from backend import models as M
from backend import subscriptions as S
from backend.auth import Identity
from backend.tests.helpers.api import assign, post, runner


def _iso(offset_minutes: int = 0) -> str:
    return (datetime.now(timezone.utc) + timedelta(minutes=offset_minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_heartbeat_prepares_off_writergate_and_deduplicates_assignments_query(api, monkeypatch):
    r = runner(api, label="Mac W43A")
    assign(api, r, "ops")
    rid = r["runner_id"]
    store = api.app.state.store
    execution = api.app.state.execution

    with store.read() as c:
        ops_id = (H.resolve_bot(c, "ops") or {})["id"]

    events: list[str] = []
    orig_prepare = EM.prepare_heartbeat
    orig_heartbeat = execution.heartbeat
    orig_readiness_doc = S.readiness_document
    orig_prepare_profiles = S.prepare_profiles
    in_tx = False
    in_tx_calls: list[str] = []

    def tracked_prepare(body):
        events.append("prepare_heartbeat")
        return orig_prepare(body)

    def tracked_readiness_doc(raw):
        if in_tx:
            in_tx_calls.append("subscriptions.readiness_document")
        return orig_readiness_doc(raw)

    def tracked_prepare_profiles(profiles):
        if in_tx:
            in_tx_calls.append("subscriptions.prepare_profiles")
        return orig_prepare_profiles(profiles)

    sql_seen: list[str] = []

    def tracked_heartbeat(c, who, body, *, live_tasks=None, prepared=None):
        nonlocal in_tx
        events.append("execution.heartbeat")
        assert prepared is not None
        c.set_trace_callback(sql_seen.append)
        in_tx = True
        try:
            return orig_heartbeat(c, who, body, live_tasks=live_tasks, prepared=prepared)
        finally:
            in_tx = False
            c.set_trace_callback(None)

    monkeypatch.setattr(EM, "prepare_heartbeat", tracked_prepare)
    monkeypatch.setattr(S, "readiness_document", tracked_readiness_doc)
    monkeypatch.setattr(S, "prepare_profiles", tracked_prepare_profiles)
    monkeypatch.setattr(execution, "heartbeat", tracked_heartbeat)

    # Seed a refusal that the profile report should clear.
    with store.transaction() as c:
        c.execute(
            "INSERT OR REPLACE INTO registry_metadata(key,value) VALUES(?,?)",
            (
                f"subscription-unavailable:{ops_id}",
                json.dumps({"runner_id": rid, "runtime": "claude", "profile": "work"}),
            ),
        )

    reported = _iso(-1)
    resets = _iso(60)
    payload = {
        "version": "0.6.588",
        "platform": "darwin",
        "capacity": 2,
        "capabilities": ["computer_logins_v1", "screen_v1"],
        "readiness": {
            "computer_profile": "work",
            "worktrees": None,
            "harnesses": {},
            "mail_key": None,
            "bots": {
                ops_id: {
                    "ready": True,
                    "profile": "",
                    "sign_in": "unknown",
                    "published": None,
                    "tools": [],
                    "mail_request": None,
                    "schedules": ["legacy"],
                }
            },
            "runtimes": {
                "claude": {
                    "installed": True,
                    "authenticated": "ready",
                    "rejected_at": "old",
                    "rejected_reason": "old",
                    "credential_source": "",
                    "profiles": {"work": {"authenticated": "ready"}},
                    "weekly": {
                        "used_percent": 12.0,
                        "reported_at": reported,
                        "resets_at": resets,
                    },
                    "five_hour": {"used_percent": 5.0, "reported_at": "invalid-ts"},
                },
                "codex": {"installed": True, "authenticated": "ready", "profiles": {}},
            },
        },
        "profiles": [
            {
                "name": "work",
                "runtimes": {
                    "claude": {
                        "signed_in": True,
                        "account": "",
                        "weekly": {
                            "used_percent": 15.0,
                            "reported_at": reported,
                            "resets_at": resets,
                        },
                    }
                },
            },
            {"bad": "skipped"},
        ],
        "repositories": [{"full_name": "ticoteam/tico", "state": "cloned"}],
        "checkout": {"head": "a" * 40, "running": "a" * 40, "behind": 2, "ahead": 0, "checked_at": reported},
        "agent_instructions": {ops_id: "# Keep it crisp"},
    }

    post(api, "runners/heartbeat", payload, token=r["token"])
    assert events == ["prepare_heartbeat", "execution.heartbeat"]
    # Neither subscriptions.readiness_document nor subscriptions.prepare_profiles ran under WriterGate.
    assert in_tx_calls == []
    # SELECT bot FROM assignments WHERE runner_id=? ran ONCE (shared between subscriptions.record and instructions).
    assignment_queries = [q for q in sql_seen if q.startswith("SELECT bot FROM assignments WHERE runner_id=")]
    assert len(assignment_queries) == 1

    with store.read() as c:
        assert (
            c.execute("SELECT 1 FROM registry_metadata WHERE key=?", (f"subscription-unavailable:{ops_id}",)).fetchone()
            is None
        )
        saved_profile = c.execute(
            "SELECT runtimes FROM computer_profiles WHERE runner_id=? AND profile='work'", (rid,)
        ).fetchone()
        assert saved_profile is not None
        parsed = json.loads(saved_profile["runtimes"])
        assert parsed["claude"]["signed_in"] is True
        assert "account" not in parsed["claude"]
        assert parsed["claude"]["weekly"]["used_percent"] == 15.0
        inst = c.execute("SELECT content FROM bot_agent_instructions WHERE bot=?", (ops_id,)).fetchone()
        assert inst is not None and inst["content"] == "# Keep it crisp"
        rs = c.execute("SELECT readiness, checkout FROM runner_states WHERE runner_id=?", (rid,)).fetchone()
        saved_ready = json.loads(rs["readiness"])
        assert "schedules" not in saved_ready["bots"][ops_id]
        assert "profiles" not in saved_ready["runtimes"]["codex"]
        assert "five_hour" not in saved_ready["runtimes"]["claude"]
        assert saved_ready["runtimes"]["claude"]["weekly"]["used_percent"] == 12.0
        assert json.loads(rs["checkout"])["behind_since"]


def test_direct_heartbeat_without_prepared_and_legacy_none_profiles(api):
    r = runner(api, label="Mac Direct")
    assign(api, r, "ops")
    rid = r["runner_id"]
    store = api.app.state.store
    execution = api.app.state.execution

    with store.read() as c:
        ops_id = (H.resolve_bot(c, "ops") or {})["id"]

    who = Identity(f"runner:{rid}", "runner", runner_id=rid)
    body = M.Heartbeat(
        version="0.6.588",
        platform="darwin",
        capacity=1,
        capabilities=[],
        readiness={},
        profiles=None,
        agent_instructions={ops_id: "# Legacy runner"},
    )
    # Direct call without `prepared` lazily runs prepare_heartbeat and falls back to querying assignments.
    with store.transaction() as c:
        ans = execution.heartbeat(c, who, body)
        assert isinstance(ans, dict)
    with store.read() as c:
        inst = c.execute("SELECT content FROM bot_agent_instructions WHERE bot=?", (ops_id,)).fetchone()
        assert inst is not None and inst["content"] == "# Legacy runner"
