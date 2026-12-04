"""One declarative route-policy table for all `/api/v2/` routes.

Replaces duplicated regex policy tables across:
  - `backend/agent_ops_act.py` (Agent Ops delegation, Confirm cards, person-only refusals, carried & lifecycle routes)
  - `backend/assistant.py` (Assistant turn verdicts: run / card / person, secret-storing routes, Confirm-card proposability)
  - `backend/tools_delegation.py` (Tools Owner delegation routes)
  - `backend/modules/support/support_access.py` (Tico Support `app` / `full` / refused route gate)

Every mutating `/api/v2/` route registered on the FastAPI app MUST match a declarative entry in `ROUTE_POLICIES`
or `DOMAIN_POLICIES` (no catch-all wildcard). `backend/tests/test_route_policy_completeness.py` enforces completeness
over `app.routes` and zero drift across all surfaces.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from . import team_rules

API = "/api/v2/"
_S = r"[^/]+"

# Plain normalized path form accepted by the support gate (no empty, dot, or percent-encoded segments).
PLAIN_PATH = re.compile(r"/api/v2(?:/[A-Za-z0-9_~@+=:-][A-Za-z0-9._~@+=:-]*)+")

# Read paths Agent Ops never reads on a person's behalf (hands back a secret or is a computer's own channel).
NO_READ = re.compile(
    API
    + r"(credential-runtime|runner-credential-(migration|grants)|me/tokens.*|mcp|agents/setup-script|jobs.*|attempts.*"
    r"|runner-logins.*|runner-(model|gateway)-credentials|runners/desired|runners/assignments|runners/eligible|runners/me/events|directory/scim-token"
    r"|runner-browser-commands.*|website-tools/[^/]+/accounts/[^/]+/(browser/frame|code))"
)

DETAIL_PERSON_ONLY = ": its value never goes to a bot, so Agent Ops does not do this for you."

# Team rules governing the Assistant's own direct-write power: never changed by an Assistant turn.
ASSISTANT_RULES = ("delegated_bots_direct", "assistant_direct", "assistant_approvals")

# Fields on POST /api/v2/access/(humans|people)/{pid} that only the owner signed in may change on an Assistant turn.
ROLE_FIELDS = ("role", "bot_admin")


@dataclass(frozen=True)
class RoutePolicy:
    """One declarative route policy governing authorization tier, delegation, Confirm cards, and Support access."""

    method: str | None  # HTTP method ("GET", "POST", "PUT", "PATCH", "DELETE") or None for any method
    pattern: str  # regex relative to `/api/v2/` (matched with fullmatch)
    compiled: re.Pattern[str]
    who_may: str = "caller"  # owner | admin | bot | member | caller | runner | public | system
    default_tier: str = "direct"  # direct | confirm | human_only | exempt | public
    body_refiner: str | None = None
    support_cap: str = "full"  # none | app | full
    support_read_refused: bool = False
    agent_ops: str | None = None  # do | confirm | tightened | person_only | threads | None
    always_card: bool = False  # always requires the person's own tap via Confirm card for Agent Ops
    assistant: str | None = None  # run | card | person | None
    proposable: tuple[str, ...] = ()  # ("assistant", "botops") | ("botops",) | ()
    tools_owner: bool = False
    carried: bool = False
    lifecycle: bool = False
    stores_secret: bool = False
    owner_only: bool = False
    admin_only: bool = False
    person_only_reason: str = ""
    note: str = ""


def _p(
    method: str | None,
    pattern: str,
    *,
    who_may: str = "caller",
    default_tier: str = "direct",
    body_refiner: str | None = None,
    support_cap: str = "full",
    support_read_refused: bool = False,
    agent_ops: str | None = None,
    always_card: bool = False,
    assistant: str | None = None,
    proposable: tuple[str, ...] = (),
    tools_owner: bool = False,
    carried: bool = False,
    lifecycle: bool = False,
    stores_secret: bool = False,
    owner_only: bool = False,
    admin_only: bool = False,
    person_only_reason: str = "",
    note: str = "",
) -> RoutePolicy:
    return RoutePolicy(
        method=method.upper() if method else None,
        pattern=pattern,
        compiled=re.compile(API + pattern),
        who_may=who_may,
        default_tier=default_tier,
        body_refiner=body_refiner,
        support_cap=support_cap,
        support_read_refused=support_read_refused,
        agent_ops=agent_ops,
        always_card=always_card,
        assistant=assistant,
        proposable=proposable,
        tools_owner=tools_owner,
        carried=carried,
        lifecycle=lifecycle,
        stores_secret=stores_secret,
        owner_only=owner_only,
        admin_only=admin_only,
        person_only_reason=person_only_reason,
        note=note,
    )


# ---------------------------------------------------------------------------
# Declarative Route-Policy Table (specific routes across all 5 surfaces)
# ---------------------------------------------------------------------------
ROUTE_POLICIES: tuple[RoutePolicy, ...] = (
    # --- Support access & personal-only pages (refused to both support tiers) ---
    _p(None, r"support/access(?:/.*)?", who_may="admin", default_tier="human_only", support_cap="none"),
    _p("GET", r"assistant", who_may="caller", default_tier="exempt", support_cap="none"),
    _p("GET", r"calendar/upcoming", who_may="caller", default_tier="exempt", support_cap="none"),
    _p(None, r"logout", who_may="public", default_tier="public", support_cap="none"),
    _p(None, r"local-signin", who_may="public", default_tier="public", support_cap="none"),
    _p(None, r"oauth(?:/.*)?", who_may="public", default_tier="public", support_cap="none", assistant="person"),
    _p(None, r"mcp/oauth.*", who_may="public", default_tier="public", support_cap="none"),
    _p(
        None,
        r"access/tokens(?:/.*)?",
        who_may="admin",
        default_tier="human_only",
        support_cap="none",
    ),
    _p("POST", r"oks/" + _S + r"/use", who_may="caller", default_tier="human_only", support_cap="none"),
    _p(
        None,
        rf"tasks/{_S}/asks/{_S}/ok",
        who_may="caller",
        default_tier="human_only",
        support_cap="none",
    ),
    _p(
        "POST",
        rf"tasks/{_S}/asks/{_S}/answer",
        who_may="caller",
        default_tier="confirm",
        support_cap="none",
        proposable=("assistant", "botops"),
    ),
    _p(
        "POST",
        rf"tasks/{_S}/asks/{_S}/give",
        who_may="caller",
        default_tier="confirm",
        proposable=("assistant", "botops"),
    ),
    # --- Access, ownership, company rules, people & groups ---
    _p(
        "POST",
        r"access/owner",
        who_may="owner",
        default_tier="human_only",
        support_cap="none",
        always_card=True,
        assistant="person",
        proposable=("botops",),
        owner_only=True,
    ),
    _p(
        None,
        r"access/owner(?:/.*)?",
        who_may="owner",
        default_tier="human_only",
        support_cap="none",
        assistant="person",
        owner_only=True,
    ),
    _p(
        "PUT",
        r"access/rules",
        who_may="owner",
        default_tier="confirm",
        body_refiner="access_rules",
        agent_ops="do",
        proposable=("botops",),
    ),
    _p(
        "DELETE",
        rf"access/rules/retired/{_S}",
        who_may="owner",
        default_tier="human_only",
        assistant="person",
        owner_only=True,
    ),
    _p(
        "PUT",
        r"access/limits",
        who_may="admin",
        default_tier="confirm",
        agent_ops="confirm",
        proposable=("botops",),
        admin_only=True,
    ),
    _p(
        "PUT",
        r"access/allow",
        who_may="owner",
        default_tier="confirm",
        agent_ops="confirm",
        proposable=("botops",),
        admin_only=True,
    ),
    _p(
        "POST",
        r"access/(?:people|humans)",
        who_may="caller",
        default_tier="confirm",
        agent_ops="do",
        proposable=("assistant", "botops"),
    ),
    _p(
        "POST",
        rf"access/(?:people|humans)/{_S}",
        who_may="admin",
        default_tier="confirm",
        body_refiner="access_humans",
        agent_ops="do",
        proposable=("assistant", "botops"),
    ),
    _p(
        "POST",
        rf"access/(?:people|humans)/{_S}/password",
        who_may="admin",
        default_tier="human_only",
        agent_ops="person_only",
        assistant="person",
        person_only_reason="A person makes someone a password in Settings > Humans",
    ),
    _p(
        None,
        rf"access/(?:humans|people)/{_S}/invite",
        who_may="admin",
        default_tier="human_only",
        assistant="person",
    ),
    _p(
        None,
        rf"setup/company/people/{_S}/invite",
        who_may="admin",
        default_tier="human_only",
        assistant="person",
    ),
    _p(
        "POST",
        r"setup/handoff(?:/off)?",
        who_may="public",
        default_tier="public",
        assistant="person",
    ),
    _p(
        "POST",
        rf"(?:people|humans)/{_S}",
        who_may="owner",
        default_tier="confirm",
        agent_ops="confirm",
        proposable=("assistant", "botops"),
    ),
    _p(
        "DELETE",
        rf"(?:people|humans)/{_S}",
        who_may="owner",
        default_tier="human_only",
        assistant="person",
        proposable=("botops",),
    ),
    _p(
        "DELETE",
        rf"(?:teams|groups)/{_S}",
        who_may="admin",
        default_tier="confirm",
        agent_ops="do",
        assistant="person",
    ),
    _p(
        "POST",
        rf"(?:people|humans|groups)/{_S}/access",
        who_may="admin",
        default_tier="direct",
        agent_ops="do",
    ),
    _p(
        "PUT",
        rf"(?:people|humans|groups)/{_S}/access",
        who_may="admin",
        default_tier="direct",
        agent_ops="do",
    ),
    _p("POST", r"groups", who_may="admin", default_tier="direct", agent_ops="do"),
    _p("PATCH", rf"groups/{_S}", who_may="admin", default_tier="direct", agent_ops="do"),
    _p("PUT", rf"org/order/{_S}", who_may="admin", default_tier="direct", agent_ops="do"),
    # --- Personal tokens, service keys, signature ---
    _p(
        "POST",
        r"me/tokens",
        who_may="caller",
        default_tier="human_only",
        support_cap="none",
        agent_ops="person_only",
        assistant="person",
        person_only_reason="A person makes their own personal API token in Settings",
    ),
    _p(
        "POST",
        rf"me/tokens/{_S}/revoke",
        who_may="caller",
        default_tier="confirm",
        support_cap="none",
        proposable=("botops",),
    ),
    _p(None, r"me/tokens(?:/.*)?", who_may="caller", default_tier="human_only", support_cap="none"),
    _p(
        "POST",
        r"service-keys",
        who_may="owner",
        default_tier="human_only",
        support_cap="none",
        assistant="person",
    ),
    _p(None, r"service-keys(?:/.*)?", who_may="owner", default_tier="human_only", support_cap="none"),
    _p(None, r"me/signature", who_may="caller", default_tier="confirm", proposable=("botops",)),
    # --- Credentials, API tools, Website tools, MCP tools ---
    _p("GET", r"credentials", who_may="caller", default_tier="direct", tools_owner=True),
    _p("POST", r"credentials", who_may="caller", default_tier="direct", stores_secret=True),
    _p(
        "POST",
        rf"credentials/{_S}/reveal",
        who_may="admin",
        default_tier="human_only",
        support_cap="none",
        agent_ops="person_only",
        assistant="person",
        person_only_reason="A stored credential's value is shown only to a person, in Credentials",
    ),
    _p(
        "POST",
        rf"credentials/{_S}/grants",
        who_may="admin",
        default_tier="direct",
        agent_ops="do",
        proposable=("assistant", "botops"),
        tools_owner=True,
    ),
    _p(
        "POST",
        rf"credentials/{_S}/grants/{_S}/revoke",
        who_may="admin",
        default_tier="direct",
        agent_ops="do",
        proposable=("botops",),
        tools_owner=True,
        admin_only=True,
    ),
    _p("DELETE", rf"credentials/{_S}", who_may="admin", default_tier="direct", agent_ops="do"),
    _p(None, rf"credentials(?:/{_S})?", who_may="caller", default_tier="direct", stores_secret=True),
    _p(None, r"credential-runtime", who_may="runner", default_tier="exempt", support_cap="none"),
    _p(None, r"credential-set", who_may="caller", default_tier="direct", stores_secret=True),
    _p(None, rf"credential-requests/{_S}/save", who_may="caller", default_tier="direct", stores_secret=True),
    _p(None, r"credential-imports", who_may="admin", default_tier="direct", stores_secret=True),
    _p("POST", r"api-tools", who_may="admin", default_tier="direct", tools_owner=True, stores_secret=True),
    _p("PATCH", rf"api-tools/{_S}", who_may="admin", default_tier="direct", tools_owner=True, stores_secret=True),
    _p("PUT", rf"api-tools/{_S}/access/{_S}", who_may="admin", default_tier="direct", tools_owner=True),
    _p(
        "POST",
        rf"api-tools/{_S}/settings",
        who_may="admin",
        default_tier="direct",
        tools_owner=True,
        stores_secret=True,
    ),
    _p(
        "PATCH",
        rf"api-tools/{_S}/settings/{_S}",
        who_may="admin",
        default_tier="direct",
        tools_owner=True,
        stores_secret=True,
    ),
    _p(
        "DELETE",
        rf"api-tools/{_S}/settings/{_S}",
        who_may="admin",
        default_tier="direct",
        tools_owner=True,
        stores_secret=True,
    ),
    _p(None, rf"api-tools/{_S}/sign-in", who_may="admin", default_tier="human_only", assistant="person"),
    _p("PATCH", r"api-tools/billing", who_may="admin", default_tier="confirm", assistant="card"),
    _p(
        None,
        rf"api-tools(?:/{_S}(?:/(?:keys|paste|settings)(?:/.*)?)?)?",
        who_may="admin",
        default_tier="direct",
        stores_secret=True,
    ),
    _p("POST", r"mcp-tools", who_may="admin", default_tier="direct", tools_owner=True),
    _p(
        "GET",
        rf"website-tools/{_S}/accounts/{_S}/code",
        who_may="admin",
        default_tier="human_only",
        agent_ops="person_only",
        person_only_reason="A website account's 2FA code is shown only to a person, in Tools",
    ),
    _p(
        "POST",
        rf"website-tools/{_S}/accounts/{_S}/code",
        who_may="admin",
        default_tier="human_only",
        assistant="person",
    ),
    _p(
        None,
        rf"website-tools/{_S}/accounts/{_S}/browser(?:/.*)?",
        who_may="admin",
        default_tier="human_only",
        assistant="person",
    ),
    _p(
        "PUT",
        rf"website-tools/{_S}/accounts/{_S}/access/{_S}",
        who_may="admin",
        default_tier="direct",
        tools_owner=True,
    ),
    _p(
        None,
        rf"website-tools(?:/{_S}(?:/accounts(?:/{_S})?)?)?",
        who_may="admin",
        default_tier="direct",
        stores_secret=True,
    ),
    # --- Providers, Gateway, Usage Limits, Pools, Subscriptions ---
    _p(
        "PUT",
        r"providers",
        who_may="owner",
        default_tier="direct",
        body_refiner="providers",
        agent_ops="tightened",
        proposable=("assistant", "botops"),
        stores_secret=True,
        admin_only=True,
    ),
    _p(
        "PUT",
        r"providers/gateway",
        who_may="owner",
        default_tier="confirm",
        body_refiner="providers_gateway",
        agent_ops="tightened",
        owner_only=True,
        stores_secret=True,
    ),
    _p(
        "DELETE",
        r"providers/gateway",
        who_may="owner",
        default_tier="confirm",
        body_refiner="providers_gateway",
        agent_ops="tightened",
        owner_only=True,
        stores_secret=True,
    ),
    _p(
        "POST",
        r"providers/gateway/automatic",
        who_may="owner",
        default_tier="confirm",
        body_refiner="providers_gateway",
        agent_ops="tightened",
        owner_only=True,
        stores_secret=True,
    ),
    _p(None, r"providers(?:/.*)?", who_may="owner", default_tier="direct", stores_secret=True),
    _p(
        "PUT",
        r"usage/limits",
        who_may="admin",
        default_tier="confirm",
        body_refiner="usage_limits",
        agent_ops="tightened",
        assistant="card",
        proposable=("botops",),
        admin_only=True,
    ),
    _p(
        "PUT",
        rf"usage/limits/{_S}",
        who_may="bot",
        default_tier="confirm",
        body_refiner="usage_limits",
        agent_ops="tightened",
        assistant="card",
        proposable=("botops",),
    ),
    _p(
        "PUT",
        rf"usage/pools/(?:company|groups/{_S})",
        who_may="admin",
        default_tier="confirm",
        body_refiner="usage_limits",
        agent_ops="tightened",
        assistant="card",
        proposable=("botops",),
        admin_only=True,
    ),
    _p("POST", r"subscriptions/refresh", who_may="admin", default_tier="confirm", support_cap="app", assistant="card"),
    _p(None, r"subscriptions(?:/.*)?", who_may="admin", default_tier="confirm", assistant="card"),
    _p(None, r"runner-subscription-refreshes(?:/.*)?", who_may="runner", default_tier="exempt", assistant="card"),
    _p(
        "DELETE",
        rf"model-subscriptions/{_S}",
        who_may="admin",
        default_tier="confirm",
        agent_ops="do",
        assistant="person",
    ),
    _p(None, r"model-subscriptions(?:/.*)?", who_may="admin", default_tier="human_only", assistant="person"),
    _p(None, r"runner-model-subscription-refresh", who_may="runner", default_tier="exempt", assistant="person"),
    # --- Bots, lifecycle, repos, tools, access ---
    _p(
        "POST",
        r"bots",
        who_may="caller",
        default_tier="direct",
        agent_ops="do",
        proposable=("assistant", "botops"),
        lifecycle=True,
    ),
    _p("POST", r"bots/register", who_may="caller", default_tier="direct", agent_ops="do"),
    _p(
        "POST",
        rf"bots/{_S}/model",
        who_may="bot",
        default_tier="direct",
        support_cap="app",
        agent_ops="do",
    ),
    _p(
        "POST",
        rf"bots/{_S}/fallback",
        who_may="bot",
        default_tier="direct",
        support_cap="app",
        agent_ops="do",
    ),
    _p("POST", rf"bots/{_S}/task-model", who_may="bot", default_tier="direct", support_cap="app"),
    _p("POST", rf"bots/{_S}/compact-at", who_may="bot", default_tier="direct", support_cap="app"),
    _p(
        "POST",
        rf"bots/{_S}/(?:definition|updates|goals)",
        who_may="bot",
        default_tier="direct",
        agent_ops="do",
        proposable=("assistant", "botops"),
    ),
    _p(
        "POST",
        rf"bots/{_S}/(?:assignment|placement)",
        who_may="bot",
        default_tier="direct",
        agent_ops="do",
        proposable=("assistant", "botops"),
    ),
    _p(
        "POST",
        rf"bots/{_S}/(?:place|go-live|transitions|control|onboarded|quarantine/clear|limit/retry)",
        who_may="bot",
        default_tier="direct",
        agent_ops="do",
    ),
    _p(
        "POST",
        rf"bots/{_S}/tools",
        who_may="bot",
        default_tier="direct",
        agent_ops="do",
        tools_owner=True,
    ),
    _p(
        "POST",
        rf"bots/{_S}/tools/{_S}/(?:delete|update)",
        who_may="bot",
        default_tier="direct",
        agent_ops="do",
        tools_owner=True,
    ),
    _p(
        "DELETE",
        rf"bots/{_S}/tools/{_S}",
        who_may="bot",
        default_tier="direct",
        agent_ops="do",
        tools_owner=True,
    ),
    _p(
        "POST",
        rf"bots/{_S}/(?:copy|copies|branches|skills/copy)",
        who_may="bot",
        default_tier="direct",
        agent_ops="do",
    ),
    _p(
        "POST",
        rf"bots/{_S}/repository-read-token",
        who_may="bot",
        default_tier="direct",
        support_cap="none",
        agent_ops="do",
    ),
    _p(
        "GET",
        rf"bots/{_S}/repository-read-token",
        who_may="bot",
        default_tier="exempt",
        support_cap="none",
    ),
    _p(
        "POST",
        rf"bots/{_S}/restore",
        who_may="bot",
        default_tier="direct",
        agent_ops="do",
        lifecycle=True,
    ),
    _p(
        "POST",
        rf"bots/{_S}/archive",
        who_may="bot",
        default_tier="confirm",
        agent_ops="confirm",
        proposable=("assistant", "botops"),
        lifecycle=True,
    ),
    _p(
        "POST",
        rf"bots/{_S}/(?:owners|co-owners)",
        who_may="bot",
        default_tier="confirm",
        agent_ops="confirm",
        proposable=("assistant", "botops"),
    ),
    _p("POST", rf"bots/{_S}/access", who_may="bot", default_tier="confirm", agent_ops="confirm"),
    _p("PUT", rf"bots/{_S}/access", who_may="bot", default_tier="confirm", agent_ops="confirm"),
    _p(
        "POST",
        rf"bots/{_S}/agent-credential(?:/revoke)?",
        who_may="bot",
        default_tier="human_only",
        support_cap="none",
        agent_ops="do",
        assistant="person",
    ),
    _p(
        None,
        rf"bots/{_S}/agent-credential(?:/revoke)?",
        who_may="bot",
        default_tier="human_only",
        support_cap="none",
        assistant="person",
    ),
    _p("POST", rf"bots/{_S}/app-view", who_may="admin", default_tier="human_only", assistant="person"),
    _p(
        "POST",
        rf"bots/{_S}/budget",
        who_may="bot",
        default_tier="confirm",
        assistant="card",
        proposable=("botops",),
    ),
    _p(
        "POST",
        rf"bots/{_S}/cloud-machine(?:/replace)?",
        who_may="bot",
        default_tier="confirm",
        assistant="card",
        proposable=("botops",),
    ),
    _p("PUT", rf"bots/{_S}/repositories", who_may="admin", default_tier="direct", agent_ops="do"),
    _p("PUT", rf"bots/{_S}/github-repos", who_may="admin", default_tier="direct", agent_ops="do"),
    _p("PUT", rf"bots/{_S}/subscriptions", who_may="bot", default_tier="direct", agent_ops="do"),
    # --- Repositories & GitHub ---
    _p("PUT", rf"repositories/{_S}/{_S}", who_may="admin", default_tier="direct", agent_ops="do"),
    _p("PUT", r"repositories/settings", who_may="admin", default_tier="direct", agent_ops="do"),
    _p("POST", r"repositories/refresh", who_may="admin", default_tier="direct", agent_ops="do"),
    _p("POST", r"github/repos", who_may="admin", default_tier="direct", agent_ops="do"),
    _p("DELETE", rf"github/repos/{_S}/{_S}", who_may="admin", default_tier="direct", agent_ops="do"),
    _p("POST", r"github/product-repos", who_may="owner", default_tier="confirm", proposable=("botops",)),
    _p(
        "POST",
        r"github/app/disconnect",
        who_may="admin",
        default_tier="confirm",
        agent_ops="confirm",
        proposable=("botops",),
        admin_only=True,
    ),
    _p(None, r"github/app/replace-lost-key", who_may="owner", default_tier="human_only", assistant="person"),
    _p(None, r"github/token", who_may="admin", default_tier="human_only", support_cap="none", stores_secret=True),
    # --- Computers, Runners, Enrollments, Pairings, Cloud Machines ---
    _p(
        "POST",
        r"enrollments",
        who_may="caller",
        default_tier="human_only",
        support_cap="none",
        always_card=True,
        assistant="person",
        proposable=("botops",),
    ),
    _p(None, r"enrollments", who_may="caller", default_tier="human_only", support_cap="none"),
    _p("POST", r"runners/enroll", who_may="public", default_tier="public", assistant="person"),
    _p(None, r"runners/adopt", who_may="owner", default_tier="human_only", assistant="person"),
    _p(
        "POST",
        r"agents/pairings/(?:approve|decline)",
        who_may="bot",
        default_tier="human_only",
        support_cap="none",
        agent_ops="do",
        assistant="person",
    ),
    _p(
        None,
        r"agents/pairings(?:/.*)?",
        who_may="public",
        default_tier="public",
        support_cap="none",
        assistant="person",
    ),
    _p(
        "POST",
        rf"(?:runners|computers)/{_S}/inbox-only",
        who_may="admin",
        default_tier="direct",
        agent_ops="do",
    ),
    _p(
        "POST",
        rf"computers/{_S}/restart",
        who_may="admin",
        default_tier="direct",
        support_cap="app",
        agent_ops="do",
        proposable=("botops",),
    ),
    _p(
        "POST",
        rf"runners/{_S}/restart",
        who_may="admin",
        default_tier="direct",
        proposable=("botops",),
    ),
    _p(
        "POST",
        rf"computers/{_S}/(?:screen|label|turns-at-once)",
        who_may="admin",
        default_tier="direct",
        agent_ops="do",
    ),
    _p(
        "POST",
        rf"computers/{_S}/logins",
        who_may="admin",
        default_tier="human_only",
        support_read_refused=True,
        agent_ops="do",
        assistant="person",
    ),
    _p(
        "POST",
        rf"computers/{_S}/logins/{_S}/cancel",
        who_may="admin",
        default_tier="human_only",
        support_read_refused=True,
        agent_ops="do",
        assistant="person",
    ),
    _p(
        None,
        rf"computers/{_S}/logins(?:/.*)?",
        who_may="admin",
        default_tier="human_only",
        support_read_refused=True,
        assistant="person",
    ),
    _p(
        None,
        rf"computers/{_S}/(?:shared-key|logouts(?:/.*)?|keys(?:/.*)?)",
        who_may="admin",
        default_tier="human_only",
        assistant="person",
    ),
    _p(
        "POST",
        rf"(?:runners|computers)/{_S}/(?:member-bots|browser-host)",
        who_may="admin",
        default_tier="confirm",
        agent_ops="confirm",
        proposable=("botops",),
        admin_only=True,
    ),
    _p(
        "POST",
        rf"(?:runners|computers)/{_S}/revoke",
        who_may="admin",
        default_tier="confirm",
        agent_ops="confirm",
        proposable=("botops",),
    ),
    _p("GET", rf"attempts/{_S}/capture", who_may="caller", default_tier="exempt", support_read_refused=True),
    _p(
        None,
        rf"runner-logins/{_S}/(?:report|subscription)",
        who_may="runner",
        default_tier="exempt",
        assistant="person",
    ),
    _p(None, r"runner-claude-logins(?:/.*)?", who_may="runner", default_tier="exempt", assistant="person"),
    _p(
        None,
        r"runner-[a-z-]*credential[a-z-]*(?:/.*)?",
        who_may="runner",
        default_tier="exempt",
        support_cap="none",
        assistant="person",
    ),
    _p(
        "POST",
        r"cloud-machines/shared",
        who_may="admin",
        default_tier="confirm",
        assistant="card",
        proposable=("botops",),
    ),
    _p(
        "DELETE",
        r"cloud-machines/shared",
        who_may="admin",
        default_tier="confirm",
        assistant="card",
        proposable=("botops",),
    ),
    _p(
        "PUT",
        r"cloud-machines/support",
        who_may="owner",
        default_tier="confirm",
        assistant="card",
        proposable=("botops",),
    ),
    # --- Threads, Messages, Chat, Calls, Notes ---
    _p("POST", r"threads", who_may="caller", default_tier="direct", agent_ops="threads"),
    _p("PATCH", rf"threads/{_S}", who_may="caller", default_tier="direct", agent_ops="threads"),
    _p(
        "POST",
        rf"threads/{_S}/(?:messages|read|read-all|members)",
        who_may="caller",
        default_tier="direct",
        agent_ops="threads",
    ),
    _p("DELETE", rf"threads/{_S}/members/{_S}", who_may="caller", default_tier="direct", agent_ops="threads"),
    _p("PUT", rf"threads/{_S}/follow", who_may="caller", default_tier="direct", agent_ops="threads"),
    _p("DELETE", rf"threads/{_S}/follow", who_may="caller", default_tier="direct", agent_ops="threads"),
    _p("PUT", rf"threads/{_S}/pin", who_may="caller", default_tier="direct", agent_ops="threads"),
    _p("DELETE", rf"threads/{_S}/pin", who_may="caller", default_tier="direct", agent_ops="threads"),
    _p("PATCH", rf"messages/{_S}", who_may="caller", default_tier="direct", agent_ops="threads"),
    _p("DELETE", rf"messages/{_S}", who_may="caller", default_tier="direct", agent_ops="threads"),
    _p("POST", rf"threads/messages/{_S}/task", who_may="caller", default_tier="direct", agent_ops="threads"),
    _p("PUT", rf"messages/{_S}/reactions/{_S}", who_may="caller", default_tier="direct", agent_ops="threads"),
    _p("DELETE", rf"messages/{_S}/reactions/{_S}", who_may="caller", default_tier="direct", agent_ops="threads"),
    _p("POST", r"threads/dm", who_may="caller", default_tier="direct", agent_ops="threads"),
    _p("POST", rf"threads/{_S}/open-earlier", who_may="caller", default_tier="direct", agent_ops="threads"),
    _p("POST", rf"uploads/threads/{_S}/messages", who_may="caller", default_tier="direct", agent_ops="threads"),
    _p(
        "POST",
        r"messages",
        who_may="caller",
        default_tier="confirm",
        body_refiner="messages",
        proposable=("assistant", "botops"),
    ),
    _p(
        "POST",
        rf"chat/{_S}",
        who_may="caller",
        default_tier="direct",
        agent_ops="do",
        proposable=("assistant", "botops"),
    ),
    _p("POST", r"notes", who_may="caller", default_tier="direct", proposable=("assistant", "botops")),
    _p("POST", rf"updates/{_S}/reply", who_may="caller", default_tier="direct", proposable=("assistant", "botops")),
    _p("POST", rf"threads/{_S}/calls", who_may="caller", default_tier="direct", agent_ops="do"),
    _p(
        "POST",
        rf"calls/{_S}/(?:end|leave|bots|action-items/retry)",
        who_may="caller",
        default_tier="direct",
        agent_ops="do",
    ),
    _p("DELETE", rf"calls/{_S}/bots/{_S}", who_may="caller", default_tier="direct", agent_ops="do"),
    # --- Tasks, Docs, Linked-Docs, Pages, Files, Tags ---
    _p(
        "POST",
        r"tasks",
        who_may="caller",
        default_tier="direct",
        agent_ops="do",
        proposable=("assistant", "botops"),
        carried=True,
    ),
    _p("POST", r"tasks/dry-run", who_may="caller", default_tier="direct", agent_ops="do", carried=True),
    _p(
        "POST",
        rf"tasks/{_S}",
        who_may="caller",
        default_tier="direct",
        agent_ops="do",
        proposable=("assistant", "botops"),
        carried=True,
    ),
    _p(
        "POST",
        rf"tasks/{_S}/(?:comments|links|ask)",
        who_may="caller",
        default_tier="direct",
        agent_ops="do",
        proposable=("assistant", "botops"),
        carried=True,
    ),
    _p(
        "POST",
        rf"tasks/{_S}/(?:run-now|done|move|owner|snooze)",
        who_may="caller",
        default_tier="direct",
        agent_ops="do",
        proposable=("assistant", "botops"),
    ),
    _p(
        "POST",
        rf"tasks/{_S}/(?:labels|unsnooze)",
        who_may="caller",
        default_tier="direct",
        proposable=("assistant", "botops"),
    ),
    _p("POST", rf"tasks/{_S}/questions", who_may="caller", default_tier="direct", agent_ops="do"),
    _p("POST", rf"tasks/{_S}/worktrees(?:/attach)?", who_may="caller", default_tier="direct", agent_ops="do"),
    _p(
        "DELETE",
        rf"tasks/{_S}/links/{_S}",
        who_may="caller",
        default_tier="direct",
        agent_ops="do",
        proposable=("botops",),
    ),
    _p("POST", rf"tasks/{_S}/requesters", who_may="caller", default_tier="direct", proposable=("botops",)),
    _p("POST", rf"tasks/{_S}/requesters/{_S}", who_may="caller", default_tier="direct", proposable=("botops",)),
    _p("POST", rf"tasks/{_S}/requesters/{_S}/delete", who_may="caller", default_tier="direct", proposable=("botops",)),
    _p("POST", r"docs", who_may="caller", default_tier="direct", agent_ops="do", carried=True),
    _p("PATCH", rf"docs/{_S}", who_may="caller", default_tier="direct", agent_ops="do", carried=True),
    _p("POST", rf"docs/{_S}/restore", who_may="caller", default_tier="direct", agent_ops="do"),
    _p("PATCH", rf"pages/{_S}", who_may="bot", default_tier="direct", agent_ops="do"),
    _p("POST", r"linked-docs", who_may="caller", default_tier="direct", agent_ops="do", carried=True),
    _p("PATCH", rf"linked-docs/{_S}", who_may="caller", default_tier="direct", agent_ops="do", carried=True),
    _p(
        "PATCH",
        rf"files/{_S}",
        who_may="caller",
        default_tier="confirm",
        agent_ops="confirm",
        proposable=("assistant", "botops"),
    ),
    _p("POST", rf"files/{_S}/signings", who_may="caller", default_tier="confirm", proposable=("botops",)),
    _p(
        "DELETE",
        rf"files/{_S}",
        who_may="owner",
        default_tier="confirm",
        agent_ops="confirm",
        proposable=("botops",),
        owner_only=True,
    ),
    _p("POST", r"tags", who_may="caller", default_tier="direct", agent_ops="do"),
    _p("POST", rf"tags/{_S}(?:/instances)?", who_may="caller", default_tier="direct", agent_ops="do"),
    # --- Automations, Triggers, Webhooks, Hooks, Rules, Screening, Releases ---
    _p(
        "POST",
        r"automations",
        who_may="caller",
        default_tier="direct",
        body_refiner="automations",
        agent_ops="do",
        proposable=("assistant", "botops"),
    ),
    _p(
        "PATCH",
        rf"automations/{_S}",
        who_may="caller",
        default_tier="direct",
        body_refiner="automations",
        agent_ops="do",
        proposable=("assistant", "botops"),
    ),
    _p(
        "POST",
        rf"automations/{_S}/run",
        who_may="caller",
        default_tier="direct",
        body_refiner="automations",
        agent_ops="do",
    ),
    _p(
        "POST",
        rf"automations/{_S}/versions/{_S}/restore",
        who_may="caller",
        default_tier="direct",
        body_refiner="automations",
        agent_ops="do",
    ),
    _p("DELETE", rf"automations/{_S}/versions/{_S}", who_may="caller", default_tier="direct", agent_ops="do"),
    _p(
        "DELETE",
        rf"automations/{_S}",
        who_may="caller",
        default_tier="confirm",
        body_refiner="automations",
        agent_ops="confirm",
        proposable=("botops",),
    ),
    _p(
        "POST",
        rf"automations/{_S}/delete",
        who_may="caller",
        default_tier="confirm",
        body_refiner="automations",
        agent_ops="confirm",
        proposable=("botops",),
    ),
    _p("POST", r"triggers", who_may="caller", default_tier="direct", agent_ops="do"),
    _p("POST", rf"triggers/{_S}", who_may="caller", default_tier="direct", agent_ops="do"),
    _p(
        "POST",
        rf"triggers/{_S}/signing",
        who_may="caller",
        default_tier="human_only",
        agent_ops="do",
        assistant="person",
    ),
    _p(None, rf"triggers/{_S}/signing", who_may="caller", default_tier="human_only", assistant="person"),
    _p("POST", rf"triggers/{_S}/(?:rotate|recover|delete)", who_may="caller", default_tier="direct", agent_ops="do"),
    _p("POST", rf"triggers/{_S}/deliveries/.+/replay", who_may="caller", default_tier="direct", agent_ops="do"),
    _p(
        "POST",
        rf"triggers/{_S}/relay(?:/(?:rotate|wake|delete))?",
        who_may="caller",
        default_tier="direct",
        agent_ops="do",
    ),
    _p(
        "POST",
        rf"webhooks/{_S}/update",
        who_may="caller",
        default_tier="confirm",
        body_refiner="webhooks_update",
        proposable=("botops",),
    ),
    _p(None, rf"webhooks/{_S}/rotate", who_may="caller", default_tier="human_only", assistant="person"),
    _p(None, r"hooks/wake-url", who_may="owner", default_tier="human_only", assistant="person"),
    _p("POST", rf"rule-holds/{_S}/withdraw", who_may="caller", default_tier="direct", agent_ops="do"),
    _p("PATCH", r"release-schedule", who_may="admin", default_tier="direct", agent_ops="do"),
    _p("POST", r"release/now", who_may="admin", default_tier="direct", agent_ops="do"),
    _p("PUT", r"screening", who_may="admin", default_tier="direct", agent_ops="do"),
    _p("POST", r"screening/test", who_may="admin", default_tier="direct", agent_ops="do"),
    _p("PUT", rf"system-routines/{_S}", who_may="admin", default_tier="direct", agent_ops="do"),
    _p("POST", rf"system-routines/{_S}/run", who_may="admin", default_tier="direct", agent_ops="do"),
    _p("POST", r"general-manager/turn-(?:on|off)", who_may="owner", default_tier="direct", agent_ops="do"),
    # --- Goals, KPIs, Proposals, Seats, Team-Build, Market ---
    _p("POST", r"goals", who_may="caller", default_tier="direct", agent_ops="do", carried=True),
    _p("POST", rf"goals/{_S}", who_may="caller", default_tier="direct", agent_ops="do", carried=True),
    _p(
        "POST",
        rf"goals/{_S}/(?:status|checkins|kpis)",
        who_may="caller",
        default_tier="direct",
        agent_ops="do",
        carried=True,
    ),
    _p("POST", rf"goals/{_S}/status/auto", who_may="caller", default_tier="direct", agent_ops="do"),
    _p("POST", rf"goals/{_S}/kpis/{_S}", who_may="caller", default_tier="direct", agent_ops="do", carried=True),
    _p("POST", rf"goals/{_S}/kpis/{_S}/unlink", who_may="caller", default_tier="direct", agent_ops="do"),
    _p("POST", r"goals/refresh", who_may="caller", default_tier="direct", agent_ops="do"),
    _p(
        "POST",
        rf"goals/read-back/{_S}/save",
        who_may="owner",
        default_tier="confirm",
        proposable=("assistant", "botops"),
    ),
    _p("POST", r"kpis", who_may="caller", default_tier="direct", agent_ops="do", carried=True),
    _p("POST", rf"kpis/{_S}", who_may="caller", default_tier="direct", agent_ops="do", carried=True),
    _p("POST", rf"kpis/{_S}/readings", who_may="caller", default_tier="direct", agent_ops="do", carried=True),
    _p("POST", r"(?:goal-proposals|proposals)", who_may="caller", default_tier="direct", agent_ops="do"),
    _p(
        "POST",
        rf"(?:goal-proposals|proposals)/{_S}/decide",
        who_may="caller",
        default_tier="confirm",
        agent_ops="confirm",
        proposable=("botops",),
    ),
    _p("POST", r"seats/batch", who_may="owner", default_tier="confirm", proposable=("assistant", "botops")),
    _p(
        "POST",
        rf"seats/{_S}/hire",
        who_may="caller",
        default_tier="confirm",
        agent_ops="confirm",
        assistant="card",
        proposable=("assistant", "botops"),
    ),
    _p(
        "POST",
        r"team-build/hire",
        who_may="caller",
        default_tier="confirm",
        assistant="card",
        proposable=("assistant", "botops"),
    ),
    _p("POST", r"market/spend/research", who_may="caller", default_tier="confirm", assistant="card"),
    # --- Mail, Letters, Postal, Inboxes, Slack, Directory, Google, Meetings, Finance ---
    _p(
        "PUT",
        r"letters/settings",
        who_may="admin",
        default_tier="confirm",
        agent_ops="confirm",
        assistant="person",
        proposable=("assistant", "botops"),
        admin_only=True,
    ),
    _p(
        "PUT",
        rf"letters/outboxes/company/grants/(?:bot|person)/{_S}",
        who_may="admin",
        default_tier="confirm",
        agent_ops="confirm",
        assistant="person",
        proposable=("assistant", "botops"),
        admin_only=True,
    ),
    _p(
        "DELETE",
        rf"letters/outboxes/company/grants/(?:bot|person)/{_S}",
        who_may="admin",
        default_tier="confirm",
        agent_ops="confirm",
        assistant="person",
        proposable=("assistant", "botops"),
        admin_only=True,
    ),
    _p(
        "PUT",
        rf"letters/bots/{_S}/settings",
        who_may="admin",
        default_tier="confirm",
        agent_ops="confirm",
        assistant="person",
        proposable=("assistant", "botops"),
    ),
    _p(
        None,
        rf"letters/(?:settings|outboxes/{_S}/grants/{_S}/{_S}|bots/{_S}/settings)",
        who_may="admin",
        default_tier="human_only",
        assistant="person",
    ),
    _p(
        "PUT",
        rf"postal/addresses/{_S}/grants/(?:bot|person)/{_S}",
        who_may="admin",
        default_tier="confirm",
        agent_ops="confirm",
        assistant="person",
        proposable=("botops",),
    ),
    _p(
        "DELETE",
        rf"postal/addresses/{_S}/grants/(?:bot|person)/{_S}",
        who_may="admin",
        default_tier="confirm",
        agent_ops="confirm",
        assistant="person",
        proposable=("botops",),
    ),
    _p("PUT", r"postal/settings", who_may="admin", default_tier="confirm", agent_ops="confirm", proposable=("botops",)),
    _p("POST", r"postal/orders", who_may="admin", default_tier="confirm", assistant="card", proposable=("botops",)),
    _p("PATCH", rf"inboxes/{_S}", who_may="caller", default_tier="direct", agent_ops="do"),
    _p("POST", r"inbound/company-connection", who_may="admin", default_tier="human_only", assistant="person"),
    _p(
        "PUT",
        rf"inbound/inboxes/{_S}/audience",
        who_may="admin",
        default_tier="confirm",
        agent_ops="do",
        proposable=("botops",),
    ),
    _p("POST", rf"inbound/inboxes/{_S}/release", who_may="admin", default_tier="confirm", proposable=("botops",)),
    _p(
        "POST",
        rf"inbound/phone-requests(?:/{_S}/accept)?",
        who_may="admin",
        default_tier="confirm",
        proposable=("botops",),
    ),
    _p("POST", r"slack/channels", who_may="admin", default_tier="direct", agent_ops="do"),
    _p("POST", r"slack/channels/remove", who_may="admin", default_tier="direct", agent_ops="do"),
    _p("POST", r"slack/links", who_may="admin", default_tier="direct", agent_ops="do"),
    _p("DELETE", rf"slack/links/{_S}", who_may="admin", default_tier="direct", agent_ops="do"),
    _p("POST", rf"slack/links/{_S}/resume", who_may="admin", default_tier="direct", agent_ops="do"),
    _p(
        "POST",
        r"slack/disconnect",
        who_may="admin",
        default_tier="confirm",
        agent_ops="confirm",
        proposable=("botops",),
        admin_only=True,
    ),
    _p("POST", r"slack/(?:posts|dms)", who_may="caller", default_tier="confirm", assistant="card"),
    _p(None, r"slack/tokens", who_may="admin", default_tier="direct", stores_secret=True),
    _p(
        "PUT",
        r"directory",
        who_may="owner",
        default_tier="confirm",
        agent_ops="confirm",
        assistant="person",
        proposable=("botops",),
        admin_only=True,
    ),
    _p(
        "POST",
        r"directory/(?:sync|preview)",
        who_may="admin",
        default_tier="confirm",
        agent_ops="confirm",
        assistant="person",
        proposable=("botops",),
        admin_only=True,
    ),
    _p(
        "POST",
        r"directory/scim-token",
        who_may="owner",
        default_tier="human_only",
        support_cap="none",
        agent_ops="person_only",
        assistant="person",
        person_only_reason="The owner makes a SCIM token in Settings > Humans",
    ),
    _p(
        None,
        r"directory/scim-token",
        who_may="owner",
        default_tier="human_only",
        support_cap="none",
        assistant="person",
    ),
    _p(None, r"directory(?:/.*)?", who_may="owner", default_tier="human_only", assistant="person"),
    _p(None, r"mail/google/connect", who_may="caller", default_tier="human_only", assistant="person"),
    _p(None, r"google/workspace(?:/.*)?", who_may="admin", default_tier="human_only", assistant="person"),
    _p(None, r"google/oauth-client", who_may="owner", default_tier="human_only", assistant="person"),
    _p(None, r"google/permissions", who_may="admin", default_tier="human_only", assistant="person"),
    _p(
        None,
        r"finance/(?:connections|books/connect)(?:/.*)?",
        who_may="admin",
        default_tier="human_only",
        assistant="person",
    ),
    _p("POST", rf"meetings/{_S}/delete", who_may="caller", default_tier="direct", agent_ops="do"),
    _p("POST", r"meetings/granola/sync", who_may="caller", default_tier="direct", agent_ops="do"),
    _p("POST", rf"meetings/{_S}/review", who_may="caller", default_tier="direct", agent_ops="do"),
    _p("POST", r"meetings/review", who_may="caller", default_tier="direct", agent_ops="do"),
    _p("POST", r"meetings/settings", who_may="admin", default_tier="direct", agent_ops="do"),
    _p(None, rf"meeting-importers/{_S}", who_may="admin", default_tier="direct", stores_secret=True),
    _p("POST", rf"(?:integrations|tools)/{_S}/learnings", who_may="caller", default_tier="direct", agent_ops="do"),
    _p(
        "POST",
        rf"(?:integrations|tools)/{_S}/learnings/{_S}/delete",
        who_may="caller",
        default_tier="direct",
        agent_ops="do",
    ),
    _p("POST", r"health/bot-access/dismiss", who_may="caller", default_tier="direct", agent_ops="do"),
    # --- Assistant, Support, System, Settings, Skills, SQL, Push ---
    _p("POST", r"assistant/batch", who_may="caller", default_tier="confirm", proposable=("assistant", "botops")),
    _p(None, r"assistant/settings", who_may="caller", default_tier="human_only", assistant="person"),
    _p(
        "POST",
        r"assistant/turn-on",
        who_may="owner",
        default_tier="confirm",
        assistant="person",
        proposable=("botops",),
    ),
    _p("POST", rf"assistant/actions/{_S}/reconcile", who_may="caller", default_tier="human_only", assistant="person"),
    _p(
        "POST",
        r"support/tickets",
        who_may="caller",
        default_tier="confirm",
        agent_ops="confirm",
        proposable=("botops",),
    ),
    _p(
        "POST",
        r"system/update",
        who_may="admin",
        default_tier="confirm",
        agent_ops="do",
        always_card=True,
        proposable=("botops",),
        admin_only=True,
    ),
    _p("POST", r"system/update/check", who_may="admin", default_tier="direct", agent_ops="do"),
    _p(
        "PUT",
        r"system/suggestions",
        who_may="owner",
        default_tier="direct",
        body_refiner="system_suggestions",
    ),
    _p("POST", r"system/usage-count/reset", who_may="owner", default_tier="confirm", proposable=("botops",)),
    _p("PUT", r"system/storage", who_may="owner", default_tier="human_only", assistant="person"),
    _p(
        "DELETE", r"system/storage", who_may="owner", default_tier="confirm", assistant="person", proposable=("botops",)
    ),
    _p(
        "POST",
        r"system/storage/move",
        who_may="owner",
        default_tier="confirm",
        assistant="person",
        proposable=("botops",),
    ),
    _p(
        "DELETE",
        r"company/server-connection",
        who_may="admin",
        default_tier="confirm",
        assistant="person",
        proposable=("botops",),
    ),
    _p("POST", r"sleep", who_may="admin", default_tier="direct", agent_ops="do"),
    _p("POST", r"settings/turn-budgets", who_may="admin", default_tier="direct", agent_ops="do"),
    _p("POST", r"settings/turn-levels", who_may="admin", default_tier="confirm", proposable=("botops",)),
    _p("POST", rf"settings/history/{_S}/undo", who_may="owner", default_tier="direct", agent_ops="do"),
    _p(
        None, r"skills/devices(?:/.*)?", who_may="public", default_tier="public", support_cap="none", assistant="person"
    ),
    _p(None, r"push/subscriptions", who_may="caller", default_tier="human_only", assistant="person"),
    _p(None, r"sql", who_may="admin", default_tier="human_only", assistant="person"),
)


# ---------------------------------------------------------------------------
# Explicit Domain Policies (covers remaining mutating `/api/v2/` families; NO catch-all!)
# ---------------------------------------------------------------------------
DOMAIN_POLICIES: tuple[RoutePolicy, ...] = (
    # Public / self-authenticated webhook & proxy endpoints
    _p(None, r"hooks(?:/.*)?", who_may="public", default_tier="public", note="Signed incoming trigger hooks"),
    _p("POST", r"github/webhook", who_may="public", default_tier="public", note="HMAC-signed GitHub webhook"),
    _p("POST", r"growth/in(?:/.*)?", who_may="public", default_tier="public", note="HMAC-signed growth source ingest"),
    _p(
        "POST",
        r"listening/sources/.+/items",
        who_may="public",
        default_tier="public",
        note="Token-signed listening push",
    ),
    _p(None, r"tool-proxy/.+", who_may="public", default_tier="public", note="Run-signed tool proxy relay"),
    # Runner / agent execution plumbing
    _p(None, r"attempts(?:/.*)?", who_may="runner", default_tier="exempt", note="Runner attempt lifecycle"),
    _p(None, r"jobs(?:/.*)?", who_may="runner", default_tier="exempt", note="Runner job leasing & reconciliation"),
    _p(None, r"runners(?:/.*)?", who_may="runner", default_tier="exempt", note="Runner registration & telemetry"),
    _p(None, r"runner-browser-commands(?:/.*)?", who_may="runner", default_tier="exempt", note="Runner browser relay"),
    _p(None, r"runner-harness-actions(?:/.*)?", who_may="runner", default_tier="exempt", note="Runner harness reports"),
    _p(None, r"runner-logins(?:/.*)?", who_may="runner", default_tier="exempt", note="Runner model login reports"),
    _p(None, r"agents(?:/.*)?", who_may="runner", default_tier="exempt", note="Agent heartbeat & connector lifecycle"),
    _p("PUT", r"heartbeat", who_may="runner", default_tier="exempt", note="Runner heartbeat"),
    _p("POST", r"mcp", who_may="caller", default_tier="exempt", note="MCP HTTP envelope (inner tool calls checked)"),
    # Explicitly classified domain families (route handlers enforce object-level rights)
    _p(None, r"access-requests(?:/.*)?", who_may="caller", default_tier="direct", note="Access request workflow"),
    _p(None, r"alerts(?:/.*)?", who_may="caller", default_tier="direct", note="User & company alert preferences"),
    _p(None, r"answers(?:/.*)?", who_may="caller", default_tier="direct", note="Task answer undo"),
    _p(None, r"api-tools(?:/.*)?", who_may="admin", default_tier="direct", note="API tool management"),
    _p(None, r"app-view(?:/.*)?", who_may="admin", default_tier="human_only", note="Bot read-only app view"),
    _p(None, r"ask-ingest(?:/.*)?", who_may="admin", default_tier="direct", note="Ask ingest settings"),
    _p(None, r"assistant(?:/.*)?", who_may="caller", default_tier="direct", note="Assistant chat & actions"),
    _p(None, r"automations(?:/.*)?", who_may="caller", default_tier="direct", note="Automations & held runs"),
    _p(None, r"batch(?:/.*)?", who_may="caller", default_tier="direct", note="Batch task operations"),
    _p(None, r"bots(?:/.*)?", who_may="bot", default_tier="direct", note="Bot configuration & runtime endpoints"),
    _p(None, r"brand(?:/.*)?", who_may="admin", default_tier="direct", note="Brand draft & publishing"),
    _p(None, r"browser(?:/.*)?", who_may="caller", default_tier="direct", note="Browser tool commands"),
    _p(None, r"calendar(?:/.*)?", who_may="caller", default_tier="direct", note="Calendar events & settings"),
    _p(None, r"calls(?:/.*)?", who_may="caller", default_tier="direct", note="Voice/video calls"),
    _p(None, r"cards(?:/.*)?", who_may="caller", default_tier="direct", note="Structured cards"),
    _p(None, r"changelog(?:/.*)?", who_may="caller", default_tier="direct", note="Changelog read marker"),
    _p(None, r"chat(?:/.*)?", who_may="caller", default_tier="direct", note="Bot direct chats"),
    _p(None, r"ci(?:/.*)?", who_may="caller", default_tier="direct", note="CI permits"),
    _p(None, r"cloud-agents(?:/.*)?", who_may="admin", default_tier="confirm", note="Cloud agent provisioning"),
    _p(None, r"cloud-machines(?:/.*)?", who_may="admin", default_tier="confirm", note="Cloud machine settings"),
    _p(None, r"company(?:/.*)?", who_may="admin", default_tier="confirm", note="Company controls & server connection"),
    _p(
        None,
        r"computer-subscriptions(?:/.*)?",
        who_may="admin",
        default_tier="direct",
        note="Computer subscription map",
    ),
    _p(None, r"computers(?:/.*)?", who_may="admin", default_tier="direct", note="Computer controls"),
    _p(None, r"conversations(?:/.*)?", who_may="caller", default_tier="direct", note="Conversation management"),
    _p(None, r"credential-requests(?:/.*)?", who_may="caller", default_tier="direct", note="Credential drop requests"),
    _p(None, r"credentials(?:/.*)?", who_may="admin", default_tier="direct", note="Vault credential management"),
    _p(None, r"databases(?:/.*)?", who_may="admin", default_tier="direct", note="Database audit"),
    _p(None, r"decisions(?:/.*)?", who_may="caller", default_tier="direct", note="Decision records"),
    _p(None, r"doc-sources(?:/.*)?", who_may="caller", default_tier="direct", note="Document sources"),
    _p(None, r"docs(?:/.*)?", who_may="caller", default_tier="direct", note="Documents"),
    _p(None, r"email(?:/.*)?", who_may="caller", default_tier="direct", note="Email send queue & policies"),
    _p(None, r"entities(?:/.*)?", who_may="caller", default_tier="direct", note="Directory entities"),
    _p(None, r"external(?:/.*)?", who_may="admin", default_tier="direct", note="External sync"),
    _p(None, r"factories(?:/.*)?", who_may="caller", default_tier="direct", note="Factories"),
    _p(None, r"feedback(?:/.*)?", who_may="caller", default_tier="direct", note="Bot work feedback"),
    _p(None, r"file-reviews(?:/.*)?", who_may="caller", default_tier="direct", note="File reviews"),
    _p(None, r"files(?:/.*)?", who_may="caller", default_tier="direct", note="Files & uploads"),
    _p(None, r"finance(?:/.*)?", who_may="admin", default_tier="confirm", note="Finance module"),
    _p(None, r"flow(?:/.*)?", who_may="caller", default_tier="direct", note="Flow opinions"),
    _p(None, r"gateway(?:/.*)?", who_may="caller", default_tier="direct", note="Tico AI Gateway calls"),
    _p(None, r"github(?:/.*)?", who_may="admin", default_tier="direct", note="GitHub integration"),
    _p(None, r"goal-proposals(?:/.*)?", who_may="caller", default_tier="direct", note="Goal proposals"),
    _p(None, r"goals(?:/.*)?", who_may="caller", default_tier="direct", note="Goals"),
    _p(None, r"google(?:/.*)?", who_may="admin", default_tier="direct", note="Google integrations"),
    _p(None, r"grokbot(?:/.*)?", who_may="admin", default_tier="direct", note="Grokbot sync"),
    _p(None, r"groups(?:/.*)?", who_may="admin", default_tier="direct", note="Groups"),
    _p(None, r"growth(?:/.*)?", who_may="caller", default_tier="direct", note="Growth module"),
    _p(None, r"health(?:/.*)?", who_may="caller", default_tier="direct", note="Health checks & dismissals"),
    _p(None, r"hosted-servers(?:/.*)?", who_may="admin", default_tier="confirm", note="Hosted server controls"),
    _p(None, r"humans(?:/.*)?", who_may="caller", default_tier="direct", note="Human profile & availability"),
    _p(None, r"imports(?:/.*)?", who_may="caller", default_tier="direct", note="Transcript & data imports"),
    _p(None, r"inbound(?:/.*)?", who_may="caller", default_tier="direct", note="Inbound inboxes & phone requests"),
    _p(None, r"issue-sync(?:/.*)?", who_may="admin", default_tier="direct", note="Issue sync maps"),
    _p(None, r"kpis(?:/.*)?", who_may="caller", default_tier="direct", note="KPIs"),
    _p(None, r"learnings(?:/.*)?", who_may="caller", default_tier="direct", note="Learnings"),
    _p(None, r"letters(?:/.*)?", who_may="admin", default_tier="confirm", note="Physical letters"),
    _p(None, r"librarian(?:/.*)?", who_may="admin", default_tier="direct", note="Librarian controls"),
    _p(None, r"listening(?:/.*)?", who_may="caller", default_tier="direct", note="Listening sources"),
    _p(None, r"live-meetings(?:/.*)?", who_may="caller", default_tier="direct", note="Live meeting sessions"),
    _p(None, r"mail(?:/.*)?", who_may="caller", default_tier="direct", note="Mail drafts, labels & organization"),
    _p(None, r"mailboxes(?:/.*)?", who_may="caller", default_tier="direct", note="Mailbox management"),
    _p(None, r"maintenance(?:/.*)?", who_may="admin", default_tier="direct", note="Maintenance controls"),
    _p(None, r"market(?:/.*)?", who_may="caller", default_tier="direct", note="Market module"),
    _p(None, r"mcp-tools(?:/.*)?", who_may="admin", default_tier="direct", note="MCP tool probes"),
    _p(None, r"me(?:/.*)?", who_may="caller", default_tier="direct", note="Self profile endpoints"),
    _p(None, r"meetings(?:/.*)?", who_may="caller", default_tier="direct", note="Meetings"),
    _p(None, r"messages(?:/.*)?", who_may="caller", default_tier="direct", note="Messages"),
    _p(None, r"modules(?:/.*)?", who_may="admin", default_tier="direct", note="Module toggles"),
    _p(None, r"monitors(?:/.*)?", who_may="caller", default_tier="direct", note="Monitor previews"),
    _p(None, r"needs-you(?:/.*)?", who_may="caller", default_tier="direct", note="Needs-you inbox actions"),
    _p(None, r"notes(?:/.*)?", who_may="caller", default_tier="direct", note="Notes"),
    _p(None, r"outbound-actions(?:/.*)?", who_may="admin", default_tier="confirm", note="Outbound send gate"),
    _p(None, r"outcome-stats(?:/.*)?", who_may="admin", default_tier="direct", note="Outcome stats readers"),
    _p(None, r"page-chat(?:/.*)?", who_may="bot", default_tier="direct", note="Page owner chat cards"),
    _p(None, r"page-history(?:/.*)?", who_may="caller", default_tier="direct", note="Page history"),
    _p(None, r"page-owners(?:/.*)?", who_may="admin", default_tier="direct", note="Page owner assignments"),
    _p(None, r"pages(?:/.*)?", who_may="caller", default_tier="direct", note="Pages & page data"),
    _p(None, r"pins(?:/.*)?", who_may="caller", default_tier="direct", note="Pins"),
    _p(None, r"pipeline-notes(?:/.*)?", who_may="caller", default_tier="direct", note="Pipeline notes"),
    _p(None, r"pipelines(?:/.*)?", who_may="caller", default_tier="direct", note="Pipelines"),
    _p(None, r"places(?:/.*)?", who_may="caller", default_tier="direct", note="Place ordering"),
    _p(None, r"postal(?:/.*)?", who_may="admin", default_tier="confirm", note="Postal mail"),
    _p(None, r"preferences(?:/.*)?", who_may="caller", default_tier="direct", note="User preferences"),
    _p(None, r"presence(?:/.*)?", who_may="caller", default_tier="direct", note="Presence heartbeat"),
    _p(None, r"products(?:/.*)?", who_may="caller", default_tier="direct", note="Products"),
    _p(None, r"proposals(?:/.*)?", who_may="caller", default_tier="direct", note="Proposals"),
    _p(None, r"push(?:/.*)?", who_may="caller", default_tier="human_only", note="Push subscriptions"),
    _p(None, r"questions(?:/.*)?", who_may="caller", default_tier="direct", note="Question marks"),
    _p(None, r"reach(?:/.*)?", who_may="admin", default_tier="direct", note="Bot reach rules"),
    _p(None, r"repositories(?:/.*)?", who_may="admin", default_tier="direct", note="Repositories"),
    _p(None, r"risks(?:/.*)?", who_may="caller", default_tier="direct", note="Risks"),
    _p(None, r"rule-breaks(?:/.*)?", who_may="caller", default_tier="direct", note="Org rule break answers"),
    _p(None, r"rule-due(?:/.*)?", who_may="caller", default_tier="direct", note="Org rule due reviews"),
    _p(None, r"rule-holds(?:/.*)?", who_may="caller", default_tier="direct", note="Org rule holds"),
    _p(None, r"rule-sources(?:/.*)?", who_may="admin", default_tier="direct", note="Org rule sources"),
    _p(None, r"rules(?:/.*)?", who_may="caller", default_tier="direct", note="Org rules"),
    _p(None, r"screen-actions(?:/.*)?", who_may="caller", default_tier="direct", note="Screen navigation actions"),
    _p(None, r"seats(?:/.*)?", who_may="caller", default_tier="direct", note="Recruiting seats"),
    _p(None, r"settings(?:/.*)?", who_may="caller", default_tier="direct", note="Settings catalog & history"),
    _p(None, r"setup(?:/.*)?", who_may="owner", default_tier="direct", note="Initial setup & onboarding"),
    _p(None, r"skills(?:/.*)?", who_may="caller", default_tier="direct", note="Skills catalog & installs"),
    _p(None, r"slack(?:/.*)?", who_may="admin", default_tier="direct", note="Slack integration"),
    _p(None, r"stage-rules(?:/.*)?", who_may="caller", default_tier="direct", note="Pipeline stage rules"),
    _p(None, r"stages(?:/.*)?", who_may="caller", default_tier="direct", note="Pipeline stage sorting"),
    _p(None, r"strategy(?:/.*)?", who_may="owner", default_tier="direct", note="Strategy drafts"),
    _p(None, r"support(?:/.*)?", who_may="caller", default_tier="direct", note="Outbound support & diagnostics"),
    _p(None, r"system(?:/.*)?", who_may="owner", default_tier="direct", note="System controls"),
    _p(None, r"task-bulk(?:/.*)?", who_may="caller", default_tier="direct", note="Bulk task edits"),
    _p(None, r"task-caps(?:/.*)?", who_may="admin", default_tier="direct", note="Task caps"),
    _p(None, r"task-rules(?:/.*)?", who_may="caller", default_tier="direct", note="Task rules"),
    _p(None, r"tasks(?:/.*)?", who_may="caller", default_tier="direct", note="Tasks"),
    _p(None, r"team(?:/.*)?", who_may="owner", default_tier="human_only", note="Team icon upload"),
    _p(None, r"team-build(?:/.*)?", who_may="caller", default_tier="direct", note="Team build suggestions"),
    _p(None, r"threads(?:/.*)?", who_may="caller", default_tier="direct", note="Threads"),
    _p(None, r"tool-guides(?:/.*)?", who_may="caller", default_tier="direct", note="Tool guides"),
    _p(None, r"tool-templates(?:/.*)?", who_may="caller", default_tier="direct", note="Tool template classifier"),
    _p(None, r"tools-chat(?:/.*)?", who_may="bot", default_tier="direct", note="Tools chat key-grant proposals"),
    _p(None, r"triggers(?:/.*)?", who_may="caller", default_tier="direct", note="Incoming triggers"),
    _p(None, r"updates(?:/.*)?", who_may="caller", default_tier="direct", note="Updates"),
    _p(None, r"uploads(?:/.*)?", who_may="caller", default_tier="direct", note="File & chat uploads"),
    _p(None, r"usage(?:/.*)?", who_may="admin", default_tier="confirm", note="Usage limits & queue controls"),
    _p(None, r"wakes(?:/.*)?", who_may="caller", default_tier="direct", note="Wake retries"),
    _p(None, r"web-timings(?:/.*)?", who_may="caller", default_tier="exempt", note="Client performance timings"),
    _p(None, r"webhooks(?:/.*)?", who_may="caller", default_tier="direct", note="Outgoing webhooks"),
    _p(None, r"website-tools(?:/.*)?", who_may="admin", default_tier="direct", note="Website tools"),
)


# ---------------------------------------------------------------------------
# Path normalization & lookup helpers
# ---------------------------------------------------------------------------
def normalize_path(path: Any) -> str | None:
    """Normalize a `/api/v2/...` path using the assistant's strict plain-character validator."""
    from .assistant import normalize_path as _norm

    raw = str(path or "")
    if not raw.startswith(API):
        raw = API + raw.lstrip("/")
    return _norm(raw)


def canonical_path(path: Any) -> str | None:
    """Canonical path spelling (resolves deprecated legacy spellings like `runners/{id}/inbox-only`)."""
    from .legacy_spellings import canonical as _canonical

    norm = normalize_path(path)
    return (_canonical(norm) or norm) if norm else None


def _matches(table: tuple[RoutePolicy, ...], method: str, path: str) -> list[RoutePolicy]:
    return [p for p in table if (p.method is None or p.method == method) and p.compiled.fullmatch(path)]


def matching_policies(method: Any, path: Any) -> list[RoutePolicy]:
    """All specific policies in `ROUTE_POLICIES` matching `(method, path)`."""
    m = str(method or "").upper()
    norm = normalize_path(path)
    if not norm:
        return []
    return _matches(ROUTE_POLICIES, m, norm)


def classify_route(method: Any, path: Any) -> RoutePolicy | None:
    """Primary declarative `RoutePolicy` for `(method, path)`: checks `ROUTE_POLICIES` then `DOMAIN_POLICIES`.

    Returns None ONLY for an unclassified route (which the CI completeness test fails on).
    """
    m = str(method or "").upper()
    norm = normalize_path(path)
    if not norm:
        return None
    specific = _matches(ROUTE_POLICIES, m, norm)
    if specific:
        return specific[0]
    domain = _matches(DOMAIN_POLICIES, m, norm)
    return domain[0] if domain else None


# ---------------------------------------------------------------------------
# Body refiners for dynamic routes
# ---------------------------------------------------------------------------
def _parse_json_body(body: Any) -> Any:
    if isinstance(body, (bytes, str)):
        try:
            return json.loads(body or b"{}")
        except ValueError:
            return {}
    return body if body is not None else {}


def _delegated_direct_enabled(rules: dict[str, Any] | None) -> bool:
    if rules is None:
        return True
    if "delegated_bots_direct" in rules:
        return bool(rules["delegated_bots_direct"])
    if "agent_ops_direct" in rules:
        return bool(rules["agent_ops_direct"])
    return True


def own_powers(body: Any) -> bool:
    """Whether a `PUT access/rules` body touches a rule controlling delegated bots' own powers."""
    names = (*team_rules.OWN_POWER_RULES, *team_rules.OLD_NAMES)
    return isinstance(body, dict) and any(body.get(name) is not None for name in names)


def confirm_rules(body: Any) -> bool:
    """Whether a `PUT access/rules` body changes any rule that settings_entries marks `confirm` (or own powers)."""
    if not isinstance(body, dict):
        return False
    from . import settings_entries

    direct = {k for k, (_, kind, _) in settings_entries._RULE_NAMES.items() if kind == "direct"}
    return own_powers(body) or any(k not in direct and v is not None for k, v in body.items())


def refine_access_rules(surface: str, body: Any) -> str | None:
    """Body refiner for `PUT /api/v2/access/rules`."""
    fields = body if isinstance(body, dict) else {}
    if surface == "assistant":
        if any(fields.get(k) is not None for k in ASSISTANT_RULES):
            return "person"
        if any(fields.get(k) is not None for k in team_rules.CREDENTIAL_RULES):
            return "card"
        return None
    if surface == "agent_ops":
        return "confirm" if confirm_rules(fields) else "do"
    return None


def refine_messages(body: Any, to_bot: Any = None) -> str:
    """Body refiner for `POST /api/v2/messages`: direct when recipient is a bot, confirm for humans/unknown."""
    return "do" if to_bot and isinstance(body, dict) and to_bot(body.get("to")) else "confirm"


def refine_usage_limits(rules: dict[str, Any] | None, lowers: Any = None) -> bool:
    """Body refiner for `PUT /api/v2/usage/limits*` & `usage/pools/*`: card when direct is off unless only lowering."""
    if _delegated_direct_enabled(rules):
        return False
    return not (lowers and lowers())


def refine_system_suggestions(body: Any) -> str | None:
    """Body refiner for `PUT /api/v2/system/suggestions`: outcome reporting is direct; consent stays person-only."""
    return "do" if isinstance(body, dict) and set(body) == {"report_suggestion_outcomes"} else None


def refine_access_humans(body: Any) -> str | None:
    """Body refiner for `POST /api/v2/access/(humans|people)/{pid}`: role/admin edits stay person-only for Assistant."""
    fields = body if isinstance(body, dict) else {}
    if any(fields.get(k) is not None for k in ROLE_FIELDS):
        return "person"
    return None


BODY_REFINERS = {
    "access_rules": refine_access_rules,
    "messages": refine_messages,
    "usage_limits": refine_usage_limits,
    "system_suggestions": refine_system_suggestions,
    "access_humans": refine_access_humans,
}


# ---------------------------------------------------------------------------
# Surface evaluators (single source of truth for all 4 policy consumers)
# ---------------------------------------------------------------------------
def agent_ops_classify(
    method: Any, path: Any, body: Any = None, rules: dict[str, Any] | None = None, to_bot: Any = None
) -> str | None:
    """`do`, `confirm`, or None (not delegable) for Agent Ops acting on a person's behalf."""
    norm = normalize_path(path)
    m = str(method or "").upper()
    if not norm:
        return None
    if m == "GET":
        return None if NO_READ.fullmatch(norm) else "do"
    if m == "PUT" and norm == API + "system/suggestions":
        return refine_system_suggestions(body)
    hits = _matches(ROUTE_POLICIES, m, norm)
    if any(h.agent_ops == "confirm" for h in hits):
        return "confirm"
    if m == "PUT" and norm == API + "access/rules":
        return refine_access_rules("agent_ops", body)
    if m == "POST" and norm == API + "messages":
        return refine_messages(body, to_bot)
    if any(h.agent_ops == "tightened" for h in hits):
        return "confirm" if not _delegated_direct_enabled(rules) else "do"
    if any(h.agent_ops in ("do", "threads") for h in hits):
        return "do"
    return None


def agent_ops_card_for_person(
    method: Any,
    path: Any,
    body: Any = None,
    rules: dict[str, Any] | None = None,
    lowers: Any = None,
    *,
    force_confirm: bool = False,
) -> bool:
    """Whether Agent Ops acting for a person answers with a Confirm card instead of running directly."""
    norm = normalize_path(path)
    m = str(method or "").upper()
    if not norm or m in ("GET", "HEAD", "OPTIONS"):
        return False
    if force_confirm:
        return True
    hits = _matches(ROUTE_POLICIES, m, norm)
    if any(h.always_card or h.agent_ops == "confirm" for h in hits):
        return True
    if m == "PUT" and norm == API + "access/rules" and confirm_rules(body):
        return True
    if any(h.agent_ops == "tightened" for h in hits):
        if _delegated_direct_enabled(rules):
            return False
        if any(h.body_refiner == "usage_limits" for h in hits):
            return refine_usage_limits(rules, lowers)
        return True
    return False


def agent_ops_person_only(method: Any, path: Any) -> str:
    """Why Agent Ops acting for a person may not call this route (hands a secret value back), or ''."""
    norm = normalize_path(path)
    m = str(method or "").upper()
    if not norm:
        return ""
    for h in _matches(ROUTE_POLICIES, m, norm):
        if h.person_only_reason:
            return h.person_only_reason + DETAIL_PERSON_ONLY
    return ""


def agent_ops_owner_only(method: Any, path: Any, body: Any = None) -> bool:
    """Whether only the company owner may confirm/request this route."""
    norm = normalize_path(path)
    m = str(method or "").upper()
    if not norm:
        return False
    if any(h.owner_only for h in _matches(ROUTE_POLICIES, m, norm)):
        return True
    return m == "PUT" and norm == API + "access/rules" and own_powers(body)


def agent_ops_admin_only(method: Any, path: Any) -> bool:
    """Whether only an owner or admin may confirm/request this route."""
    norm = normalize_path(path)
    m = str(method or "").upper()
    return bool(norm) and any(h.admin_only for h in _matches(ROUTE_POLICIES, m, norm))


def agent_ops_threads(method: Any, path: Any) -> bool:
    norm = normalize_path(path)
    m = str(method or "").upper()
    return bool(norm) and any(h.agent_ops == "threads" for h in _matches(ROUTE_POLICIES, m, norm))


def agent_ops_always(method: Any, path: Any) -> bool:
    norm = normalize_path(path)
    m = str(method or "").upper()
    return bool(norm) and any(h.always_card for h in _matches(ROUTE_POLICIES, m, norm))


def agent_ops_carried(method: Any, path: Any) -> bool:
    norm = normalize_path(path)
    m = str(method or "").upper()
    return bool(norm) and any(h.carried for h in _matches(ROUTE_POLICIES, m, norm))


def agent_ops_lifecycle(method: Any, path: Any) -> bool:
    norm = normalize_path(path)
    m = str(method or "").upper()
    return bool(norm) and any(h.lifecycle for h in _matches(ROUTE_POLICIES, m, norm))


def tools_owner_route(method: Any, path: Any) -> bool:
    """Whether the Tools Owner borrows requester rights on this Tools route."""
    norm = normalize_path(path)
    m = str(method or "").upper()
    return bool(norm) and any(h.tools_owner for h in _matches(ROUTE_POLICIES, m, norm))


def assistant_verdict(method: Any, path: Any, body: Any = None, store: Any = None) -> str:
    """Assistant turn verdict on cited human words: `'run'`, `'card'`, or `'person'`."""
    from . import agent_ops_act, assistant as assistant_mod

    m = str(method or "").upper()
    canon = canonical_path(path)
    if not canon or m not in ("POST", "PUT", "PATCH", "DELETE"):
        return "person"
    parsed = _parse_json_body(body)
    fields = parsed if isinstance(parsed, dict) else {}
    hits = _matches(ROUTE_POLICIES, m, canon)
    if any(h.assistant == "person" for h in hits):
        return "person"
    if any(h.body_refiner == "access_humans" for h in hits):
        refined = refine_access_humans(fields)
        if refined:
            return refined
    if canon == API + "access/rules":
        refined = refine_access_rules("assistant", fields)
        if refined:
            return refined
    if any(h.assistant == "card" for h in hits):
        return "card"
    if assistant_mod.settings_route_unmatched(m, canon, body):
        return "card"
    if store is not None and assistant_mod.automation_needs_confirm(store, m, canon, parsed):
        return "card"
    if any(h.stores_secret for h in hits):
        return "run"
    if isinstance(parsed, dict):
        return "card" if agent_ops_act.secret_in_request(m, canon, parsed) else "run"
    return "card" if agent_ops_act.secret_in(parsed) is not None else "run"


def is_proposable(method: Any, path: Any, settings: Any = None, proposer: str = "assistant") -> bool:
    """Whether `proposer` (`'assistant'` or `'botops'`) may put `(method, path)` on a Confirm card."""
    from . import assistant as assistant_mod

    norm = normalize_path(path)
    m = str(method or "").upper()
    if not norm or (settings is not None and norm == API + "chat/" + settings.assistant_bot):
        return False
    hits = _matches(ROUTE_POLICIES, m, norm)
    if any(proposer in h.proposable for h in hits):
        return True
    if proposer == "assistant":
        if assistant_mod.catalogue_card(m, norm):
            return True
        if any(h.assistant == "card" for h in hits):
            return True
        return False
    if proposer == "botops" and m != "GET":
        return any(h.always_card or h.agent_ops in ("do", "confirm", "tightened") for h in hits)
    return False


def is_assistant_direct_proposable(method: Any, path: Any) -> bool:
    """Whether `(method, path)` is explicitly on the Assistant's own proposable list (not only via catalogue)."""
    norm = normalize_path(path)
    m = str(method or "").upper()
    return bool(norm) and any("assistant" in h.proposable for h in _matches(ROUTE_POLICIES, m, norm))


def support_allowed(tier: str, method: Any, path: Any) -> tuple[bool, str]:
    """Whether a Tico Support session of `tier` (`'app'` or `'full'`) may call `(method, path)`.

    Returns `(True, '')` or `(False, refusal_detail)`.
    """
    m = str(method or "").upper()
    raw = str(path or "")
    raw = raw[:-1] if raw.endswith("/") else raw
    if not PLAIN_PATH.fullmatch(raw):
        return False, "Tico support cannot do this."
    hits = _matches(ROUTE_POLICIES, m, raw)
    if any(h.support_cap == "none" for h in hits):
        return False, "Tico support cannot do this."
    if tier == "full":
        return True, ""
    if m in ("GET", "HEAD"):
        if any(h.support_read_refused for h in hits):
            return False, "Tico support cannot do this."
        return True, ""
    if any(h.support_cap == "app" for h in hits):
        return True, ""
    return False, "Tico support (app access) can read and change setup only. Ask for full access, or do this yourself."


# ---------------------------------------------------------------------------
# Derived pattern views for backward compatibility with existing module attributes
# ---------------------------------------------------------------------------
def patterns_where(predicate: Any) -> list[tuple[str | None, re.Pattern[str]]]:
    return [(p.method, p.compiled) for p in ROUTE_POLICIES if predicate(p)]
