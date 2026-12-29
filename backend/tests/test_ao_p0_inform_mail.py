"""Focused unit tests for Autonomous Organization P0.1 (bounded Who-only inform) and P0.2 (fail-closed mail + facts)."""

import pytest

from backend import org_rule_check as K
from backend import org_rules as R
from backend import run_header
from backend.store import Problem


def test_p01_followed_by_excludes_with_only_and_bounds_header(monkeypatch):
    fake_rules = (
        [
            {
                "id": f"w{i}",
                "version": 1,
                "text": f"Warn rule {i}",
                "if_broken": "warn",
                "who": {"all_bots": True},
                "with": {},
            }
            for i in range(6)
        ]
        + [
            {
                "id": f"b{i}",
                "version": 1,
                "text": f"Block rule {i}",
                "if_broken": "block",
                "who": {"all_bots": True},
                "with": {},
            }
            for i in range(5)
        ]
        + [
            # Duplicate version should be deduped
            {
                "id": "b0",
                "version": 1,
                "text": "Block rule 0",
                "if_broken": "block",
                "who": {"all_bots": True},
                "with": {},
            },
            # With-only rule (another bot targeting ops) must NOT appear in ops's followed_by
            {
                "id": "with_only",
                "version": 1,
                "text": "Do not spam ops",
                "if_broken": "block",
                "who": {"bots": ["other"]},
                "with": {"bots": ["ops"]},
            },
        ]
    )

    monkeypatch.setattr(R, "who_key", lambda c, actor, ctx=None: {"actor": actor, "groups": set(), "is_bot": True})
    monkeypatch.setattr(
        R, "_hits", lambda scope, key: bool(scope.get("all_bots")) or "ops" in (scope.get("bots") or ())
    )
    monkeypatch.setattr(R, "_active", lambda c: fake_rules)

    # followed_by excludes with_only; applies_to includes it
    fb = R.followed_by(None, "ops", fake_rules)
    at = R.applies_to(None, "ops", fake_rules)
    assert all(r["id"] != "with_only" for r in fb)
    assert any(r["id"] == "with_only" for r in at)

    lines = run_header._org_rule_lines(None, "ops")
    # 5 block rules first, then 3 warn rules (total 8) + overflow line for 3 omitted warn rules
    assert len(lines) == 9
    assert lines[:5] == [f"Block rule {i}" for i in range(5)]
    assert lines[5:8] == ["Warn rule 0", "Warn rule 1", "Warn rule 2"]
    assert lines[8] == "(+3 more; broader list: tico rules list --mine)"


def test_p02_structured_facts_derived_from_server_context():
    ctx_mail = K._with_structured_facts("mail", None, {"to": ["ext@example.com"], "recipient_external": True})
    assert ctx_mail["facts"] == {
        "channel": "mail",
        "recipient_external": True,
        "has_outside_members": False,
    }
    ctx_thread = K._with_structured_facts("threads", {"kind": "channel", "outside": True}, {})
    assert ctx_thread["facts"] == {
        "channel": "threads",
        "recipient_external": True,
        "has_outside_members": True,
        "kind": "channel",
    }


def test_p02_mail_fail_closed_503_and_non_interference(monkeypatch):
    enforcing = {("r1", 1)}
    monkeypatch.setattr(K, "_enforcing_matched", lambda c, author, recs, where=None: enforcing)

    base_prep = {"author": "bot:ops", "operation": "mail", "external": True, "recipients": []}

    # 1. Judge outage on bot external mail -> 503 retryable
    with pytest.raises(Problem) as exc:
        K._mail_fail_closed(None, base_prep, {"outcome": "unchecked", "error": "unavailable"})
    assert exc.value.status == 503 and exc.value.retryable

    # 2. Partial unchecked enforcing rule -> 503 retryable
    with pytest.raises(Problem) as exc:
        K._mail_fail_closed(None, base_prep, {"outcome": "pass", "unchecked_rules": ["r1"], "matched": [("r1", 1)]})
    assert exc.value.status == 503 and exc.value.retryable

    # 3. Rules changed before commit on pass -> 503 retryable
    with pytest.raises(Problem) as exc:
        K._mail_fail_closed(None, base_prep, {"outcome": "pass", "matched": [("r_old", 1)]})
    assert exc.value.status == 503 and exc.value.retryable

    # 4. Non-interference: budget / day_cap / no_engine stay fail-open
    for err in ("budget", "day_cap", "no_engine"):
        K._mail_fail_closed(None, base_prep, {"outcome": "unchecked", "error": err})

    # 5. Non-interference: internal-only mail or human mail stay fail-open
    K._mail_fail_closed(None, {**base_prep, "external": False}, {"outcome": "unchecked", "error": "unavailable"})
    K._mail_fail_closed(None, {**base_prep, "author": "human:chris"}, {"outcome": "unchecked", "error": "unavailable"})

    # 6. Clean pass with matching rule version passes
    K._mail_fail_closed(None, base_prep, {"outcome": "pass", "matched": [("r1", 1)]})
