"""CI completeness & zero-drift gate for the single declarative route-policy table (`backend/route_policy.py`).

Verifies:
1. Every mutating `/api/v2/` route registered on `app.routes` is classified by `route_policy.classify_route`
   (zero unclassified routes; no catch-all wildcard in `route_policy`).
2. Zero drift across `agent_ops_act`, `assistant`, `settings_catalog` / `settings_entries`,
   `tools_delegation`, and `support_access`.
3. Dynamic route body refiners behave consistently across all surfaces.
"""

import re

from fastapi.routing import APIRoute

from backend import agent_ops_act, assistant, route_policy, settings_catalog, tools_delegation
from backend.modules.support import support_access
from backend.settings_entries import ENTRIES

_PARAM = re.compile(r"\{([^}:]+)(?::([^}]+))?\}")


def _sample_path(template: str) -> str:
    """Turn a FastAPI route template (`/api/v2/bots/{bot}/tools/{tid}`) into a valid normalized sample path."""

    def fill(match: re.Match[str]) -> str:
        name, kind = match.group(1), match.group(2) or ""
        if kind == "path":
            return "a/b"
        if name == "grantee_type":
            return "bot"
        if name == "n":
            return "1"
        return "x"

    return _PARAM.sub(fill, template)


def test_no_catchall_or_suffix_wildcards_in_route_policy():
    """Neither ROUTE_POLICIES nor DOMAIN_POLICIES may contain catch-all or suffix wildcards (`.*`, `(?:/.*)?`)."""
    forbidden = {".*", ".+", ".*?", ".+?", "(?:/.*)?", "/.*"}
    for entry in (*route_policy.ROUTE_POLICIES, *route_policy.DOMAIN_POLICIES):
        assert entry.pattern not in forbidden, f"Catch-all pattern forbidden: {entry}"
        assert ".*" not in entry.pattern, f"Suffix/embedded `.*` wildcard forbidden in classify table: {entry}"
        assert not entry.pattern.endswith("(?:/.*)?"), f"Suffix wildcard forbidden: {entry}"
    for entry in route_policy.DOMAIN_POLICIES:
        assert entry.method in ("POST", "PUT", "PATCH", "DELETE"), (
            f"DOMAIN_POLICIES entries must declare an explicit mutating HTTP method: {entry}"
        )


def test_unknown_leaves_and_methods_fail_closed():
    """Fabricated unknown leaves or wrong HTTP methods under existing namespaces MUST return None."""
    for method, path in (
        ("POST", "/api/v2/tasks/t1/nonexistent-action"),
        ("DELETE", "/api/v2/bots/b1/nonexistent"),
        ("POST", "/api/v2/providers/nonexistent"),
        ("POST", "/api/v2/access/nonexistent"),
        ("POST", "/api/v2/assistant/nonexistent"),
        ("DELETE", "/api/v2/sql"),
        ("DELETE", "/api/v2/access/rules"),
        ("PATCH", "/api/v2/access/owner"),
    ):
        assert route_policy.classify_route(method, path) is None, f"Should fail closed: {method} {path}"


def test_every_mutating_api_v2_route_is_classified(api):
    """CI completeness gate: every mutating `/api/v2/` route on `app.routes` MUST have a policy."""
    unclassified = []
    checked = 0
    for route in api.app.routes:
        if not isinstance(route, APIRoute) or not route.path.startswith("/api/v2/"):
            continue
        mutating = sorted(m for m in (route.methods or ()) if m not in ("GET", "HEAD", "OPTIONS"))
        if not mutating:
            continue
        sample = _sample_path(route.path)
        for method in mutating:
            checked += 1
            policy = route_policy.classify_route(method, sample)
            if policy is None:
                unclassified.append(f"{method} {route.path} (sample={sample})")
    assert checked > 500, f"Expected full app route table, only checked {checked}"
    assert not unclassified, "Unclassified mutating /api/v2/ routes:\n" + "\n".join(sorted(unclassified))


def test_settings_catalog_zero_drift_with_route_policy():
    """Every non-browser, non-upload Settings catalog entry aligns with `route_policy` and Confirm-card gates."""
    for entry in ENTRIES:
        if entry.route.startswith("browser/") or entry.value == "upload":
            continue
        probe = settings_catalog.probe(entry)
        policy = route_policy.classify_route(entry.method, probe)
        assert policy is not None, f"Settings entry {entry.key} ({entry.method} {probe}) has no route policy"
        if entry.kind == "confirm":
            assert route_policy.is_proposable(entry.method, probe, None, "botops"), (
                f"Confirm setting {entry.key} not proposable in route_policy"
            )
            assert assistant.valid_operation(entry.method, probe, None, "botops"), (
                f"Confirm setting {entry.key} drifted between route_policy and assistant.valid_operation"
            )


def test_tools_delegation_and_support_access_zero_drift():
    """`tools_delegation` and `support_access` derive directly from `route_policy` with zero drift."""
    for method, path, expected in (
        ("GET", "/api/v2/credentials", True),
        ("POST", "/api/v2/credentials/c1/grants", True),
        ("POST", "/api/v2/credentials/c1/grants/g1/revoke", True),
        ("POST", "/api/v2/api-tools", True),
        ("PATCH", "/api/v2/api-tools/t1", True),
        ("PUT", "/api/v2/api-tools/t1/access/bot:ops", True),
        ("POST", "/api/v2/mcp-tools", True),
        ("PUT", "/api/v2/website-tools/w1/accounts/a1/access/bot:ops", True),
        ("POST", "/api/v2/bots/ops/tools", True),
        ("DELETE", "/api/v2/bots/ops/tools/t1", True),
        ("POST", "/api/v2/credentials/c1/reveal", False),
        ("POST", "/api/v2/access/owner", False),
    ):
        assert tools_delegation.route(method, path) is expected
        assert route_policy.tools_owner_route(method, path) is expected

    for tier, method, path, expected in (
        ("app", "POST", "/api/v2/bots/ops/model", True),
        ("app", "POST", "/api/v2/bots/ops/task-model", True),
        ("app", "POST", "/api/v2/bots/ops/fallback", True),
        ("app", "POST", "/api/v2/bots/ops/compact-at", True),
        ("app", "POST", "/api/v2/computers/r1/restart", True),
        ("app", "POST", "/api/v2/subscriptions/refresh", True),
        ("app", "GET", "/api/v2/attempts/a1/capture", False),
        ("app", "HEAD", "/api/v2/attempts/a1/capture", False),
        ("app", "GET", "/api/v2/computers/r1/logins/l1", False),
        ("app", "POST", "/api/v2/tasks", False),
        ("full", "GET", "/api/v2/support/access", False),
        ("full", "POST", "/api/v2/access/owner", False),
        ("full", "POST", "/api/v2/me/tokens", False),
        ("full", "GET", "/api/v2/assistant", False),
        ("full", "HEAD", "/api/v2/assistant", False),
        ("full", "GET", "/api/v2/calendar/upcoming", False),
        ("full", "HEAD", "/api/v2/calendar/upcoming", False),
        ("full", "DELETE", "/api/v2/access/rules/retired/admin_sql", False),
        ("full", "PUT", "/api/v2/access/rules", True),
    ):
        allowed, _ = route_policy.support_allowed(tier, method, path)
        assert allowed is expected, (tier, method, path)
        # Support gate enforces the exact same decision.
        who = type("W", (), {"support": tier})()
        if expected:
            support_access.gate(who, path, method)
        else:
            try:
                support_access.gate(who, path, method)
                raise AssertionError(f"Expected support_access.gate to refuse {(tier, method, path)}")
            except Exception as exc:
                assert getattr(exc, "code", None) == "support_access"


def test_dynamic_route_body_refiners_are_consistent():
    """Body refiners for dynamic routes agree across route_policy, agent_ops_act, and assistant."""
    to_bot = lambda target: str(target or "").startswith("bot:")

    # 1. PUT access/rules
    assert agent_ops_act.classify("PUT", "access/rules", {"topic_fresh": True}) == "do"
    assert agent_ops_act.classify("PUT", "access/rules", {"delegated_bots_direct": False}) == "confirm"
    assert agent_ops_act.owner_only("PUT", "access/rules", {"delegated_bots_direct": False}) is True
    assert assistant.allowed("PUT", "/api/v2/access/rules", {"delegated_bots_direct": False}) == "person"
    assert assistant.allowed("PUT", "/api/v2/access/rules", {"members_add_bots_and_keys": False}) == "card"
    assert assistant.allowed("PUT", "/api/v2/access/rules", {"topic_fresh": True}) == "run"

    # 2. POST messages
    assert agent_ops_act.classify("POST", "messages", {"to": "bot:ops"}, None, to_bot) == "do"
    assert agent_ops_act.classify("POST", "messages", {"to": "human:ben"}, None, to_bot) == "confirm"

    # 3. PUT usage/limits* and PUT providers*
    assert (
        agent_ops_act.card_for_person("PUT", "usage/limits/ops", {"daily_usd": 50}, {"delegated_bots_direct": True})
        is False
    )
    assert (
        agent_ops_act.card_for_person(
            "PUT", "usage/limits/ops", {"daily_usd": 50}, {"delegated_bots_direct": False}, lowers=lambda: False
        )
        is True
    )
    assert (
        agent_ops_act.card_for_person(
            "PUT", "usage/limits/ops", {"daily_usd": 5}, {"delegated_bots_direct": False}, lowers=lambda: True
        )
        is False
    )
    assert agent_ops_act.card_for_person("PUT", "providers", {"enabled": []}, {"delegated_bots_direct": False}) is True

    # 4. PUT system/suggestions
    assert agent_ops_act.classify("PUT", "system/suggestions", {"report_suggestion_outcomes": True}) == "do"
    assert agent_ops_act.classify("PUT", "system/suggestions", {"share_stats_for_suggestions": True}) is None

    # 5. POST access/humans/{pid}
    assert assistant.allowed("POST", "/api/v2/access/humans/ben", {"role": "admin"}) == "person"
    assert assistant.allowed("POST", "/api/v2/access/humans/ben", {"team": "Ops"}) == "run"

    # 6. /me/signature stays person-only and excluded from Agent Ops proposable routes
    assert assistant.allowed("PUT", "/api/v2/me/signature", {"signature": "hi"}) == "person"
    assert route_policy.is_proposable("PUT", "/api/v2/me/signature", None, "botops") is False
    assert route_policy.is_proposable("PUT", "/api/v2/me/signature", None, "assistant") is False
