"""CI completeness & zero-drift gate for the single declarative route-policy table (`backend/route_policy.py`).

Verifies:
1. `route_inventory.txt` lists exactly the mutating `/api/v2/` routes on `app.routes`: a new route fails until it is
   added (after deciding its surfaces in `route_policy`), and a deleted route fails until it is removed.
2. No catch-all wildcard in `ROUTE_POLICIES`, and no entry for a route the app does not have; unknown leaves fail
   closed on Agent Ops and Tico Support (app).
3. Zero drift across `agent_ops_act`, `assistant`, `settings_catalog` / `settings_entries`, `tools_delegation`, and
   `support_access`.
4. Dynamic route body refiners behave consistently across all surfaces, and the routes promoted from the old
   per-domain labels keep their Assistant verdicts.
"""

import re
import re._constants as sre_constants
import re._parser as sre_parser
from pathlib import Path

import pytest
from fastapi.routing import APIRoute

from backend import agent_ops_act, assistant, route_policy, settings_catalog, tools_delegation
from backend.modules.support import support_access
from backend.settings_entries import ENTRIES

INVENTORY = Path(__file__).with_name("route_inventory.txt")
_PARAM = re.compile(r"\{([^}:]+)(?::([^}]+))?\}")


def _inventory() -> list[str]:
    return [line for line in INVENTORY.read_text().splitlines() if line.strip()]


def _template_regex(template: str) -> re.Pattern[str]:
    """A FastAPI route template (`/api/v2/bots/{bot}/tools/{tid}`) as a regex over concrete paths."""
    out, last = "", 0
    for m in _PARAM.finditer(template):
        out += re.escape(template[last : m.start()]) + (".+" if m.group(2) == "path" else "[^/]+")
        last = m.end()
    return re.compile(out + re.escape(template[last:]))


def test_route_inventory_matches_app_routes_exactly(api):
    """CI completeness gate: `route_inventory.txt` is exactly the app's mutating `/api/v2/` routes."""
    live = {
        f"{method} {route.path}"
        for route in api.app.routes
        if isinstance(route, APIRoute) and route.path.startswith("/api/v2/")
        for method in route.methods or ()
        if method not in ("GET", "HEAD", "OPTIONS")
    }
    listed = _inventory()
    assert listed == sorted(set(listed)), "route_inventory.txt must be sorted, one route per line, no duplicates"
    assert len(live) > 500, f"Expected the full app route table, found {len(live)} mutating routes"
    added, gone = sorted(live - set(listed)), sorted(set(listed) - live)
    assert not added and not gone, (
        "route_inventory.txt is out of date. Decide each new route's Assistant / Agent Ops / Support policy in "
        "backend/route_policy.py (no entry: Assistant runs it, Agent Ops refuses it, Support app refuses it), then "
        "update the list.\nNew routes:\n" + "\n".join(added) + "\nRoutes no longer on the app:\n" + "\n".join(gone)
    )


def test_no_catchall_or_suffix_wildcards_in_route_policy():
    """ROUTE_POLICIES may not contain catch-all or suffix wildcards (`.*`, `(?:/.*)?`); only the security denials do."""
    forbidden = {".*", ".+", ".*?", ".+?", "(?:/.*)?", "/.*"}
    for entry in route_policy.ROUTE_POLICIES:
        assert entry.pattern not in forbidden, f"Catch-all pattern forbidden: {entry}"
        assert ".*" not in entry.pattern, f"Suffix/embedded `.*` wildcard forbidden in ROUTE_POLICIES: {entry}"
        assert not entry.pattern.endswith("(?:/.*)?"), f"Suffix wildcard forbidden: {entry}"


def _set_spellings(members) -> list[str]:
    """A character set's spellings: `x` for a negated set (`[^/]`), else each of its letters (Python's parser folds
    `(?:s|z)` into the set `[sz]`, so each letter is a branch), and a range by its first letter."""
    c = sre_constants
    if members and members[0][0] is c.NEGATE:
        if any(op is not c.LITERAL for op, _ in members[1:]):
            raise AssertionError(f"no spelling for the negated set {members} in a route policy pattern")
        return ["x"]
    out = []
    for op, av in members:
        if op is c.LITERAL:
            out.append(chr(av))
        elif op is c.RANGE:
            out.append(chr(av[0]))
        else:
            raise AssertionError(f"no spelling for {op} in a route policy pattern's set")
    return out


def _spellings(items) -> list[str]:
    """Every path a policy pattern's alternatives spell (Python's own parse of it), with `x` for a free segment: one
    path per branch and per optional part present or absent."""
    c = sre_constants
    out = [""]
    for op, av in items:
        if op is c.LITERAL:
            options = [chr(av)]
        elif op in (c.NOT_LITERAL, c.ANY):
            options = ["x"]
        elif op is c.IN:
            options = _set_spellings(av)
        elif op is c.BRANCH:
            options = [spelled for branch in av[1] for spelled in _spellings(branch)]
        elif op is c.SUBPATTERN:
            options = _spellings(av[-1])
        elif op in (c.MAX_REPEAT, c.MIN_REPEAT):
            low, _, item = av
            options = ([""] if low == 0 else []) + [spelled * max(low, 1) for spelled in _spellings(item)]
        else:
            raise AssertionError(f"no spelling for {op} in a route policy pattern")
        out = [head + tail for head in out for tail in options]
    return out


def test_each_branch_of_a_policy_pattern_is_spelled():
    """A one-letter alternation is a character set to Python's parser: each letter is still its own branch."""
    assert _spellings(sre_parser.parse("me/token(?:s|z)")) == ["me/tokens", "me/tokenz"]
    assert _spellings(sre_parser.parse("a[^/]+(?:/b)?")) == ["ax", "ax/b"]
    with pytest.raises(AssertionError):
        _spellings(sre_parser.parse(r"a\d"))  # no spelling guessed for a class it does not know


# Paths a policy names that are not routes: a Confirm card of several writes is proposed and never called
# (assistant.BATCH_PATH).
NOT_ROUTES = {"assistant/batch"}


def test_every_route_policy_names_a_live_route(api):
    """Zero drift the other way: each branch of each ROUTE_POLICIES entry reaches a route the app has, with its method,
    so an entry outlives no route it was written for (`POST /updates/{id}/reply` did)."""
    live = [
        (method, _template_regex(route.path))
        for route in api.app.routes
        if isinstance(route, APIRoute) and route.path.startswith(route_policy.API)
        for method in route.methods or ()
    ]
    dead = [
        f"{entry.method or 'any method'} {spelled}"
        for entry in route_policy.ROUTE_POLICIES
        if entry.pattern not in NOT_ROUTES
        for spelled in _spellings(sre_parser.parse(entry.pattern))
        if not any(
            (entry.method is None or entry.method == method) and template.fullmatch(route_policy.API + spelled)
            for method, template in live
        )
    ]
    assert not dead, "ROUTE_POLICIES entries no route answers:\n" + "\n".join(dead)


def test_unknown_leaves_and_methods_fail_closed():
    """Fabricated unknown leaves or wrong HTTP methods under existing namespaces are not delegable and not app-tier."""
    for method, path in (
        ("POST", "/api/v2/tasks/t1/nonexistent-action"),
        ("DELETE", "/api/v2/bots/b1/nonexistent"),
        ("POST", "/api/v2/providers/nonexistent"),
        ("POST", "/api/v2/access/nonexistent"),
        ("POST", "/api/v2/assistant/nonexistent"),
        ("DELETE", "/api/v2/access/rules"),
        ("PATCH", "/api/v2/access/owner"),
    ):
        assert route_policy.agent_ops_classify(method, path) is None, f"Should fail closed: {method} {path}"
        assert route_policy.support_allowed("app", method, path)[0] is False, f"Should fail closed: {method} {path}"


def test_task_session_upload_policy():
    path = "/api/v2/uploads/tasks/t1/comments"
    assert assistant.allowed("POST", path) == "run"
    assert not agent_ops_act.default_delegable("POST", path)
    assert not assistant.valid_operation("POST", path, proposer="botops")
    assert route_policy.support_allowed("app", "POST", path)[0] is False
    assert route_policy.support_allowed("full", "POST", path)[0] is True


def test_pool_writes_require_confirmation_and_full_support_access():
    for method, path in (
        ("POST", "/api/v2/pools"),
        ("PATCH", "/api/v2/pools/dev"),
        ("DELETE", "/api/v2/pools/dev"),
        ("POST", "/api/v2/pools/dev/members"),
        ("DELETE", "/api/v2/pools/dev/members/studio"),
    ):
        assert assistant.allowed(method, path, {}) == "card"
        assert assistant.valid_operation(method, path, proposer="botops")
        assert route_policy.agent_ops_classify(method, path) is None
        assert not route_policy.support_allowed("app", method, path)[0]
        assert route_policy.support_allowed("full", method, path)[0]


def test_settings_catalog_zero_drift_with_route_policy():
    """Every non-browser, non-upload Settings catalog entry names a live route and aligns with Confirm-card gates."""
    templates = [(line.split(" ", 1)[0], _template_regex(line.split(" ", 1)[1])) for line in _inventory()]
    for entry in ENTRIES:
        if entry.route.startswith("browser/") or entry.value == "upload":
            continue
        probe = settings_catalog.probe(entry)
        path = route_policy.normalize_path(probe)
        assert path and any(m == entry.method and t.fullmatch(path) for m, t in templates), (
            f"Settings entry {entry.key} ({entry.method} {probe}) names no route in route_inventory.txt"
        )
        if entry.kind == "confirm":
            assert route_policy.is_proposable(entry.method, probe, None, "botops"), (
                f"Confirm setting {entry.key} not proposable in route_policy"
            )
            assert assistant.valid_operation(entry.method, probe, None, "botops"), (
                f"Confirm setting {entry.key} drifted between route_policy and assistant.valid_operation"
            )


@pytest.mark.parametrize("leaf", ("posts/example", "queue/slots"))
def test_social_management_changes_are_in_person(leaf):
    path = "/api/v2/social/" + leaf
    assert route_policy.assistant_verdict("PUT", path) == "person"
    assert route_policy.agent_ops_classify("PUT", path) is None
    assert route_policy.support_allowed("app", "PUT", path)[0] is False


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
    assert assistant.allowed("POST", "/api/v2/access/humans/ben", {"role": "admin"}) == "card"  # the owner's own tap
    assert assistant.allowed("POST", "/api/v2/access/humans/ben", {"team": "Ops"}) == "run"

    # 6. POST finance/actions: the kinds with a person-only route of their own stay person-only; direct bank payments
    # need a Confirm card; a dry run, bank approval queue and every other kind are left to Finance's own approval engine.
    for body, verdict in (
        ({"kind": "bills_address_set", "payload": {"address": "a@b.com"}}, "person"),
        ({"kind": "books_disconnect", "payload": {"connection_id": "c1"}}, "person"),
        ({"kind": "bills_address_set", "dry_run": True}, "run"),
        ({"kind": "payment_create", "payload": {"mode": "direct", "amount": 500}}, "card"),
        ({"kind": "payment_create", "payload": {"mode": "direct", "amount": 500}, "dry_run": True}, "run"),
        ({"kind": "payment_create", "payload": {"mode": "approval_queue", "amount": 500}}, "run"),
        ({"kind": "payment_create", "payload": {"amount": 500}}, "run"),
        ({"kind": "budget_update", "payload": {"budget_id": "b1", "amount": 100}}, "run"),
        ({}, "run"),
        # Read as the route reads the body: a padded kind is trimmed, "true" is a dry run.
        ({"kind": " bills_address_set ", "payload": {"address": "a@b.com"}}, "person"),
        ({"kind": " books_disconnect ", "payload": {"connection_id": "c1"}}, "person"),
        ({"kind": " payment_create ", "payload": {"mode": "direct", "amount": 500}}, "card"),
        ({"kind": "payment_create", "payload": {"mode": "direct", "amount": 500}, "dry_run": "true"}, "run"),
        ({"kind": "bills_address_set", "payload": {"address": "a@b.com"}, "dry_run": "true"}, "run"),
        # A body the route would refuse still keeps a person-only kind person-only and a direct payment on a card.
        ({"kind": " bills_address_set ", "payload": "not a dict", "extra": 1}, "person"),
        ({"kind": " payment_create ", "payload": {"mode": "direct"}, "extra": 1}, "card"),
    ):
        assert route_policy.assistant_verdict("POST", "/api/v2/finance/actions", body) == verdict, body
    for body, refined in (
        ({"kind": " bills_address_set ", "payload": {}}, "person"),
        ({"kind": " books_disconnect ", "payload": {}}, "person"),
        ({"kind": " payment_create ", "payload": {"mode": "direct"}}, "card"),
        ({"kind": "payment_create", "payload": {"mode": "direct"}, "dry_run": "true"}, "run"),
        ({"kind": "payment_create", "payload": {"mode": "approval_queue"}}, None),
        ({"kind": "bills_address_set", "dry_run": "true"}, "run"),
        ({"kind": " bills_address_set ", "unknown": True}, "person"),
        ({"kind": "budget_update", "unknown": True}, None),
    ):
        assert route_policy.refine_finance_actions(body) == refined, body

    # 7. POST webhooks/{id}/update: changing url needs a card; name/events/rate edits still run.
    assert (
        route_policy.assistant_verdict("POST", "/api/v2/webhooks/w1/update", {"url": "https://other.example/h"})
        == "card"
    )
    assert route_policy.assistant_verdict("POST", "/api/v2/webhooks/w1/update", {"name": "Renamed"}) == "run"
    assert route_policy.is_assistant_direct_proposable("POST", "/api/v2/webhooks/w1/update") is True
    assert route_policy.is_assistant_direct_proposable("POST", "/api/v2/webhooks/w1/send") is True
    assert route_policy.is_assistant_direct_proposable("POST", "/api/v2/webhooks/w1/sends/s1/retry") is True
    assert route_policy.is_assistant_direct_proposable("POST", "/api/v2/automations/a1/held") is True
    assert route_policy.is_assistant_direct_proposable("POST", "/api/v2/finance/actions") is True
    assert route_policy.assistant_verdict("POST", "/api/v2/listening/sources/s1/address", {}) == "person"
    assert route_policy.is_proposable("POST", "/api/v2/listening/sources/s1/address", None, "assistant") is False

    # 8. /me/signature stays person-only and excluded from Agent Ops proposable routes
    assert assistant.allowed("PUT", "/api/v2/me/signature", {"signature": "hi"}) == "person"
    assert route_policy.is_proposable("PUT", "/api/v2/me/signature", None, "botops") is False
    assert route_policy.is_proposable("PUT", "/api/v2/me/signature", None, "assistant") is False


def test_promoted_routes_keep_their_assistant_verdicts():
    """Routes the old per-domain labels called confirm or human-only, which the Assistant ran on a turn's own say-so:
    a send, a spend, a stop or a wider audience, the person's own OKs, the Vision and support access are person-only.
    Agent Ops still does not delegate any of them, and Tico Support (app) still does not write them."""
    for method, path, verdict in (
        ("POST", "/api/v2/cloud-agents/codex/add", "person"),
        ("POST", "/api/v2/company/pause", "person"),
        ("POST", "/api/v2/company/resume", "person"),
        ("PUT", "/api/v2/finance/bills-address", "person"),
        ("POST", "/api/v2/finance/books/c1/disconnect", "person"),
        ("POST", "/api/v2/finance/turn-off/acknowledge", "person"),
        ("POST", "/api/v2/finance/turn-off/freeze-cards", "person"),
        ("POST", "/api/v2/hosted-servers/s1/start", "person"),
        ("POST", "/api/v2/letters/l1/send", "person"),
        ("POST", "/api/v2/pages/f1/convert", "person"),
        ("POST", "/api/v2/pages/f1/share", "person"),
        ("POST", "/api/v2/postal/items/i1/retry", "person"),
        ("POST", "/api/v2/service-keys/k1/revoke", "person"),
        ("POST", "/api/v2/company", "person"),
        ("POST", "/api/v2/support/access", "person"),
        ("PUT", "/api/v2/outbound-actions/policy", "person"),
        ("POST", "/api/v2/outbound-actions/o1/approve", "person"),
        ("POST", "/api/v2/outbound-actions/o1/confirm-sent", "person"),
        ("POST", "/api/v2/outbound-actions/o1/superseded", "person"),
        ("POST", "/api/v2/tasks/t1/asks/r1/ok", "person"),
        # Left as they were: harmless, access-reducing, own approval engine (`finance/actions`), or bot-only.
        ("POST", "/api/v2/cloud-agents/codex/request", "run"),
        ("POST", "/api/v2/finance/actions", "run"),
        ("POST", "/api/v2/letters/quotes", "run"),
        ("POST", "/api/v2/letters/l1/cancel", "run"),
        ("POST", "/api/v2/outbound-actions/o1/cancel", "run"),
        ("POST", "/api/v2/support/access/s1/stop", "run"),
    ):
        assert route_policy.assistant_verdict(method, path, {}) == verdict, (method, path)
        assert route_policy.agent_ops_classify(method, path) is None, (method, path)
        assert route_policy.support_allowed("app", method, path)[0] is False, (method, path)
        # A "person" verdict must not also be Assistant-proposable; a "card" verdict needs a card path.
        if verdict == "person":
            assert not assistant.valid_operation(method, path), (method, path)
        elif verdict == "card":
            assert route_policy.is_assistant_direct_proposable(method, path) or settings_catalog.routed(method, path)


def test_finance_actions_without_finance_registered_keeps_person_only_kinds(monkeypatch):
    """No registered reader (a process that never registered Finance): a person-only kind, padded or not, stays
    person-only; every other kind is left to the route."""
    monkeypatch.delitem(route_policy.BODY_READERS, "finance_actions", raising=False)
    assert route_policy.refine_finance_actions({"kind": " bills_address_set ", "dry_run": True}) == "person"
    assert route_policy.refine_finance_actions({"kind": "books_disconnect"}) == "person"
    assert route_policy.refine_finance_actions({"kind": "payment_create", "payload": {"mode": "direct"}}) == "card"
    assert route_policy.refine_finance_actions({"kind": "budget_update", "dry_run": True}) is None
