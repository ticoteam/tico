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

# Team rules governing delegated bots' own powers or inbound support access: never changed by an Assistant turn.
ASSISTANT_RULES = (*team_rules.OWN_POWER_RULES, "support_access")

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
    _p(None, r"assistant", who_may="caller", default_tier="exempt", support_cap="none"),
    _p(None, r"calendar/upcoming", who_may="caller", default_tier="exempt", support_cap="none"),
    _p(None, r"logout", who_may="public", default_tier="public", support_cap="none"),
    _p(None, r"local-signin", who_may="public", default_tier="public", support_cap="none"),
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
        support_cap="none",
        agent_ops="person_only",
        assistant="person",
        owner_only=True,
        person_only_reason="Only the owner clears a retired rule override in Settings",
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
        r"access/humans",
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
        rf"access/humans/{_S}/password",
        who_may="admin",
        default_tier="human_only",
        agent_ops="person_only",
        assistant="person",
        person_only_reason="A person makes someone a password in Settings > Humans",
    ),
    _p(
        None,
        rf"access/humans/{_S}/invite",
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
        rf"humans/{_S}",
        who_may="owner",
        default_tier="confirm",
        agent_ops="confirm",
        proposable=("assistant", "botops"),
    ),
    _p(
        "DELETE",
        rf"humans/{_S}",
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
        rf"(?:humans|groups)/{_S}/access",
        who_may="admin",
        default_tier="direct",
        agent_ops="do",
    ),
    _p(
        "PUT",
        rf"(?:humans|groups)/{_S}/access",
        who_may="admin",
        default_tier="direct",
        agent_ops="do",
    ),
    _p("POST", r"groups", who_may="admin", default_tier="direct", agent_ops="do"),
    _p("PATCH", rf"groups/{_S}", who_may="admin", default_tier="direct", agent_ops="do"),
    _p("PUT", rf"org/order/{_S}", who_may="admin", default_tier="direct", agent_ops="do"),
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
    _p(
        "POST",
        r"service-keys",
        who_may="owner",
        default_tier="human_only",
        support_cap="none",
        assistant="person",
    ),
    _p(None, r"me/signature", who_may="caller", default_tier="human_only", assistant="person"),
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
    _p(
        "PATCH",
        r"limits",
        who_may="admin",
        default_tier="confirm",
        body_refiner="limits",
        agent_ops="confirm",
        assistant="card",
        proposable=("assistant", "botops"),
    ),
    _p(
        "POST",
        r"limits/release",
        who_may="admin",
        default_tier="direct",
        agent_ops="do",
    ),
    _p("POST", r"subscriptions/refresh", who_may="admin", default_tier="confirm", support_cap="app", assistant="card"),
    _p(
        "DELETE",
        rf"model-subscriptions/{_S}",
        who_may="admin",
        default_tier="confirm",
        agent_ops="do",
        assistant="person",
    ),
    _p(None, r"runner-model-subscription-refresh", who_may="runner", default_tier="exempt", assistant="person"),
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
    _p(None, rf"attempts/{_S}/capture", who_may="caller", default_tier="exempt", support_read_refused=True),
    _p(
        None,
        rf"runner-logins/{_S}/(?:report|subscription)",
        who_may="runner",
        default_tier="exempt",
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
    _p("POST", r"proposals", who_may="caller", default_tier="direct", agent_ops="do"),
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
    _p(None, r"mail/google/connect", who_may="caller", default_tier="human_only", assistant="person"),
    _p(None, r"google/oauth-client", who_may="owner", default_tier="human_only", assistant="person"),
    _p(None, r"google/permissions", who_may="admin", default_tier="human_only", assistant="person"),
    _p("POST", rf"meetings/{_S}/delete", who_may="caller", default_tier="direct", agent_ops="do"),
    _p("POST", r"meetings/granola/sync", who_may="caller", default_tier="direct", agent_ops="do"),
    _p("POST", rf"meetings/{_S}/review", who_may="caller", default_tier="direct", agent_ops="do"),
    _p("POST", r"meetings/review", who_may="caller", default_tier="direct", agent_ops="do"),
    _p("POST", r"meetings/settings", who_may="admin", default_tier="direct", agent_ops="do"),
    _p(None, rf"meeting-importers/{_S}", who_may="admin", default_tier="direct", stores_secret=True),
    _p("POST", rf"tools/{_S}/learnings", who_may="caller", default_tier="direct", agent_ops="do"),
    _p(
        "POST",
        rf"tools/{_S}/learnings/{_S}/delete",
        who_may="caller",
        default_tier="direct",
        agent_ops="do",
    ),
    _p("POST", r"health/bot-access/dismiss", who_may="caller", default_tier="direct", agent_ops="do"),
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
    _p(None, r"push/subscriptions", who_may="caller", default_tier="human_only", assistant="person"),
    _p(None, r"sql", who_may="admin", default_tier="human_only", assistant="person"),
)

# ---------------------------------------------------------------------------
# Fail-closed subtree security denials (evaluated by Support/Assistant/Agent Ops;
# NEVER used by `classify_route` so unknown leaves under sensitive prefixes still fail completeness!)
# ---------------------------------------------------------------------------
SECURITY_PREFIX_DENIALS: tuple[RoutePolicy, ...] = (
    _p(None, r"support/access(?:/.*)?", who_may="admin", default_tier="human_only", support_cap="none"),
    _p(None, r"oauth(?:/.*)?", who_may="public", default_tier="public", support_cap="none", assistant="person"),
    _p(None, r"mcp/oauth.*", who_may="public", default_tier="public", support_cap="none"),
    _p(
        None,
        r"access/tokens(?:/.*)?",
        who_may="admin",
        default_tier="human_only",
        support_cap="none",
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
    _p(None, r"me/tokens(?:/.*)?", who_may="caller", default_tier="human_only", support_cap="none"),
    _p(None, r"service-keys(?:/.*)?", who_may="owner", default_tier="human_only", support_cap="none"),
    _p(
        None,
        rf"api-tools(?:/{_S}(?:/(?:keys|paste|settings)(?:/.*)?)?)?",
        who_may="admin",
        default_tier="direct",
        stores_secret=True,
    ),
    _p(
        None,
        rf"website-tools/{_S}/accounts/{_S}/browser(?:/.*)?",
        who_may="admin",
        default_tier="human_only",
        assistant="person",
    ),
    _p(None, r"providers(?:/.*)?", who_may="owner", default_tier="direct", stores_secret=True),
    _p(None, r"subscriptions(?:/.*)?", who_may="admin", default_tier="confirm", assistant="card"),
    _p(None, r"runner-subscription-refreshes(?:/.*)?", who_may="runner", default_tier="exempt", assistant="card"),
    _p(None, r"model-subscriptions(?:/.*)?", who_may="admin", default_tier="human_only", assistant="person"),
    _p(
        None,
        r"agents/pairings(?:/.*)?",
        who_may="public",
        default_tier="public",
        support_cap="none",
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
    _p(None, r"runner-claude-logins(?:/.*)?", who_may="runner", default_tier="exempt", assistant="person"),
    _p(
        None,
        r"runner-[a-z-]*credential[a-z-]*(?:/.*)?",
        who_may="runner",
        default_tier="exempt",
        support_cap="none",
        assistant="person",
    ),
    _p(None, r"directory(?:/.*)?", who_may="owner", default_tier="human_only", assistant="person"),
    _p(None, r"google/workspace(?:/.*)?", who_may="admin", default_tier="human_only", assistant="person"),
    _p(
        None,
        r"finance/(?:connections|books/connect)(?:/.*)?",
        who_may="admin",
        default_tier="human_only",
        assistant="person",
    ),
    _p(
        None, r"skills/devices(?:/.*)?", who_may="public", default_tier="public", support_cap="none", assistant="person"
    ),
)

SURFACE_POLICIES: tuple[RoutePolicy, ...] = ROUTE_POLICIES + SECURITY_PREFIX_DENIALS

# ---------------------------------------------------------------------------
# Explicit Endpoint Policies (covers every remaining mutating `/api/v2/` route;
# explicit HTTP method + explicit endpoint shape only — ZERO suffix wildcards!)
# ---------------------------------------------------------------------------


def _domain_routes(
    who_may: str,
    default_tier: str,
    note: str,
    specs: tuple[tuple[str, str], ...],
) -> tuple[RoutePolicy, ...]:
    """Build explicit per-(method, shape) RoutePolicy entries for a domain family (no suffix wildcards)."""
    return tuple(
        _p(method, pattern, who_may=who_may, default_tier=default_tier, note=note) for method, pattern in specs
    )


DOMAIN_POLICIES: tuple[RoutePolicy, ...] = (
    *_domain_routes(
        'admin',
        'human_only',
        'access routes',
        (('POST', r"access/humans/[^/]+/invite"),),
    ),
    *_domain_routes(
        'owner',
        'human_only',
        'access routes',
        (('POST', r"access/owner/email"),),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Access request workflow',
        (
            ('POST', r"access-requests"),
            ('POST', r"access-requests/[^/]+/decline"),
            ('POST', r"access-requests/[^/]+/grant"),
            ('POST', r"access-requests/[^/]+/take-back"),
        ),
    ),
    *_domain_routes(
        'public',
        'public',
        'agents routes',
        (('POST', r"agents/pairings"),),
    ),
    *_domain_routes(
        'runner',
        'exempt',
        'Agent heartbeat & connector lifecycle',
        (('POST', r"agents/heartbeat"),),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'User & company alert preferences',
        (
            ('DELETE', r"alerts/me/phone"),
            ('POST', r"alerts/me/phone"),
            ('POST', r"alerts/me/phone/confirm"),
            ('POST', r"alerts/me/test"),
            ('PUT', r"alerts/company"),
            ('PUT', r"alerts/me"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Task answer undo',
        (('POST', r"answers/[^/]+/undo"),),
    ),
    *_domain_routes(
        'admin',
        'direct',
        'API tool management',
        (
            ('POST', r"api-tools/[^/]+/check"),
            ('POST', r"api-tools/[^/]+/ungroup"),
            ('PUT', r"api-tools/[^/]+/template"),
        ),
    ),
    *_domain_routes(
        'admin',
        'direct',
        'api-tools routes',
        (
            ('DELETE', r"api-tools/[^/]+"),
            ('DELETE', r"api-tools/[^/]+/keys/[^/]+"),
            ('PATCH', r"api-tools/[^/]+/keys/[^/]+"),
            ('POST', r"api-tools/[^/]+/keys"),
            ('POST', r"api-tools/[^/]+/paste"),
        ),
    ),
    *_domain_routes(
        'admin',
        'human_only',
        'api-tools routes',
        (('POST', r"api-tools/[^/]+/sign-in"),),
    ),
    *_domain_routes(
        'admin',
        'human_only',
        'Bot read-only app view',
        (('POST', r"app-view"),),
    ),
    *_domain_routes(
        'admin',
        'direct',
        'Ask ingest settings',
        (
            ('DELETE', r"ask-ingest/settings"),
            ('PUT', r"ask-ingest/settings"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Assistant chat & actions',
        (
            ('DELETE', r"assistant/learned/[^/]+"),
            ('DELETE', r"assistant/viewers/[^/]+"),
            ('PATCH', r"assistant/learned/[^/]+"),
            ('POST', r"assistant/actions"),
            ('POST', r"assistant/actions/[^/]+/cancel"),
            ('POST', r"assistant/actions/[^/]+/confirm"),
            ('POST', r"assistant/actions/[^/]+/withdraw"),
            ('POST', r"assistant/changes/[^/]+/restore"),
            ('POST', r"assistant/learned"),
            ('POST', r"assistant/messages"),
            ('POST', r"assistant/morning"),
            ('POST', r"assistant/viewers"),
            ('PUT', r"assistant/viewers/learned"),
        ),
    ),
    *_domain_routes(
        'caller',
        'human_only',
        'assistant routes',
        (('POST', r"assistant/settings"),),
    ),
    *_domain_routes(
        'caller',
        'exempt',
        'attempts routes',
        (('POST', r"attempts/[^/]+/capture"),),
    ),
    *_domain_routes(
        'runner',
        'exempt',
        'Runner attempt lifecycle',
        (
            ('POST', r"attempts/[^/]+/background-done"),
            ('POST', r"attempts/[^/]+/complete"),
            ('POST', r"attempts/[^/]+/diagnostics"),
            ('POST', r"attempts/[^/]+/events"),
            ('POST', r"attempts/[^/]+/inputs"),
            ('POST', r"attempts/[^/]+/inputs/[^/]+/ack"),
            ('POST', r"attempts/[^/]+/late-reply"),
            ('POST', r"attempts/[^/]+/renew"),
            ('POST', r"attempts/[^/]+/skills/receipt"),
            ('POST', r"attempts/[^/]+/start-place"),
            ('POST', r"attempts/[^/]+/started"),
            ('POST', r"attempts/[^/]+/thread"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Automations & held runs',
        (('POST', r"automations/[^/]+/held"),),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Batch task operations',
        (
            ('POST', r"batch"),
            ('POST', r"batch/[^/]+/abandon"),
            ('POST', r"batch/[^/]+/commit"),
            ('POST', r"batch/[^/]+/next"),
            ('POST', r"batch/[^/]+/respond"),
        ),
    ),
    *_domain_routes(
        'bot',
        'direct',
        'Bot configuration & runtime endpoints',
        (
            ('DELETE', r"bots/[^/]+/cloud-machine"),
            ('DELETE', r"bots/[^/]+/tool-guides/[^/]+"),
            ('PATCH', r"bots/[^/]+/task-tabs/widgets/[^/]+"),
            ('POST', r"bots/[^/]+/browser-exit"),
            ('POST', r"bots/[^/]+/cloud-machine/wake"),
            ('POST', r"bots/[^/]+/dream"),
            ('POST', r"bots/[^/]+/mail-check"),
            ('POST', r"bots/[^/]+/mail-settings"),
            ('POST', r"bots/[^/]+/manages-reports"),
            ('POST', r"bots/[^/]+/memory/report"),
            ('POST', r"bots/[^/]+/memory/seen"),
            ('POST', r"bots/[^/]+/output-style"),
            ('POST', r"bots/[^/]+/profile"),
            ('POST', r"bots/[^/]+/release"),
            ('POST', r"bots/[^/]+/status"),
            ('POST', r"bots/[^/]+/stop"),
            ('POST', r"bots/[^/]+/template/refresh"),
            ('POST', r"bots/[^/]+/turns-at-once"),
            ('POST', r"bots/[^/]+/verbosity"),
            ('PUT', r"bots/[^/]+/email-sending-policy"),
            ('PUT', r"bots/[^/]+/task-tabs"),
            ('PUT', r"bots/[^/]+/tool-guides/[^/]+"),
        ),
    ),
    *_domain_routes(
        'admin',
        'direct',
        'Brand draft & publishing',
        (
            ('POST', r"brand/check"),
            ('POST', r"brand/publish"),
            ('PUT', r"brand/draft"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Browser tool commands',
        (
            ('POST', r"browser/commands"),
            ('POST', r"browser/needs-you"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Calendar events & settings',
        (
            ('DELETE', r"calendar/events/.+"),
            ('PATCH', r"calendar/events/.+"),
            ('POST', r"calendar/absences"),
            ('POST', r"calendar/appointments"),
            ('POST', r"calendar/events"),
            ('POST', r"calendar/events/.+/response"),
            ('POST', r"calendar/shared"),
            ('PUT', r"calendar/settings"),
            ('PUT', r"calendar/shared/[^/]+/access"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Voice/video calls',
        (
            ('DELETE', r"calls/[^/]+/stage"),
            ('PATCH', r"calls/[^/]+"),
            ('POST', r"calls/[^/]+/bot-notes"),
            ('POST', r"calls/[^/]+/follow-ups"),
            ('POST', r"calls/[^/]+/join"),
            ('POST', r"calls/[^/]+/ring"),
            ('POST', r"calls/[^/]+/token"),
            ('PUT', r"calls/[^/]+/stage"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Structured cards',
        (
            ('DELETE', r"cards/[^/]+"),
            ('PATCH', r"cards/[^/]+"),
            ('POST', r"cards"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Changelog read marker',
        (('POST', r"changelog/read"),),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Bot direct chats',
        (('POST', r"chat/[^/]+/new"),),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'CI permits',
        (
            ('POST', r"ci/extensions"),
            ('POST', r"ci/permits"),
        ),
    ),
    *_domain_routes(
        'admin',
        'confirm',
        'Cloud agent provisioning',
        (
            ('POST', r"cloud-agents/[^/]+/add"),
            ('POST', r"cloud-agents/[^/]+/request"),
        ),
    ),
    *_domain_routes(
        'admin',
        'confirm',
        'Company controls & server connection',
        (
            ('POST', r"company"),
            ('POST', r"company/pause"),
            ('POST', r"company/resume"),
            ('POST', r"company/server-connection"),
        ),
    ),
    *_domain_routes(
        'admin',
        'direct',
        'Computer subscription map',
        (('PUT', r"computer-subscriptions"),),
    ),
    *_domain_routes(
        'admin',
        'direct',
        'Computer controls',
        (
            ('DELETE', r"computers/[^/]+/performance"),
            ('POST', r"computers/[^/]+/browser-exit"),
            ('POST', r"computers/[^/]+/gateway-fallback"),
            ('POST', r"computers/[^/]+/harness-actions"),
            ('POST', r"computers/[^/]+/harness-choices"),
            ('POST', r"computers/[^/]+/performance"),
            ('POST', r"computers/[^/]+/removals"),
            ('POST', r"computers/[^/]+/screen/sessions"),
        ),
    ),
    *_domain_routes(
        'admin',
        'human_only',
        'computers routes',
        (
            ('POST', r"computers/[^/]+/keys"),
            ('POST', r"computers/[^/]+/keys/clear"),
            ('POST', r"computers/[^/]+/logins/[^/]+/code"),
            ('POST', r"computers/[^/]+/logouts"),
            ('POST', r"computers/[^/]+/shared-key"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Conversation management',
        (
            ('POST', r"conversations"),
            ('POST', r"conversations/[^/]+/goal"),
            ('POST', r"conversations/[^/]+/messages"),
        ),
    ),
    *_domain_routes(
        'admin',
        'direct',
        'credential-imports routes',
        (('POST', r"credential-imports"),),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Credential drop requests',
        (
            ('POST', r"credential-requests"),
            ('POST', r"credential-requests/[^/]+/cancel"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'credential-requests routes',
        (('POST', r"credential-requests/[^/]+/save"),),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'credential-set routes',
        (('POST', r"credential-set"),),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'credentials routes',
        (('POST', r"credentials/[^/]+"),),
    ),
    *_domain_routes(
        'admin',
        'direct',
        'Database audit',
        (('POST', r"databases/audit"),),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Decision records',
        (
            ('POST', r"decisions"),
            ('POST', r"decisions/outcome"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Document sources',
        (
            ('PATCH', r"doc-sources/[^/]+"),
            ('POST', r"doc-sources"),
            ('POST', r"doc-sources/[^/]+/refresh"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Documents',
        (
            ('POST', r"docs/ask"),
            ('POST', r"docs/import"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Email send queue & policies',
        (
            ('DELETE', r"email/inboxes/[^/]+/suppressed-recipients/[^/]+"),
            ('POST', r"email/sends"),
            ('POST', r"email/sends/[^/]+/cancel"),
            ('PUT', r"email/inboxes/[^/]+/sending-policy"),
            ('PUT', r"email/sending-policy"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Directory entities',
        (
            ('POST', r"entities"),
            ('POST', r"entities/external-refs"),
            ('POST', r"entities/link-types"),
            ('POST', r"entities/links"),
            ('POST', r"entities/merge"),
            ('POST', r"entities/names"),
            ('POST', r"entities/notes"),
            ('POST', r"entities/owner"),
            ('POST', r"entities/status"),
            ('POST', r"entities/types"),
            ('POST', r"entities/types/[^/]+/attributes"),
            ('POST', r"entities/unlink"),
            ('POST', r"entities/unmerge"),
        ),
    ),
    *_domain_routes(
        'admin',
        'direct',
        'External sync',
        (('POST', r"external/sync"),),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Factories',
        (('POST', r"factories"),),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Bot work feedback',
        (
            ('DELETE', r"feedback/[^/]+"),
            ('POST', r"feedback"),
            ('POST', r"feedback/[^/]+/rule"),
            ('POST', r"feedback/[^/]+/rule-draft"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'File reviews',
        (('POST', r"file-reviews"),),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Files & uploads',
        (
            ('PATCH', r"files/[^/]+/metadata"),
            ('PATCH', r"files/[^/]+/versions/[^/]+"),
            ('POST', r"files/[^/]+/tags"),
            ('POST', r"files/dates"),
            ('POST', r"files/imports"),
            ('POST', r"files/links"),
            ('POST', r"files/uploads"),
        ),
    ),
    *_domain_routes(
        'admin',
        'confirm',
        'Finance module',
        (
            ('PATCH', r"finance/ad-accounts/[^/]+"),
            ('POST', r"finance/actions"),
            ('POST', r"finance/ad-imports"),
            ('POST', r"finance/ad-imports/run"),
            ('POST', r"finance/books/[^/]+/disconnect"),
            ('POST', r"finance/statements/preview"),
            ('POST', r"finance/turn-off/acknowledge"),
            ('POST', r"finance/turn-off/freeze-cards"),
            ('PUT', r"finance/bills-address"),
        ),
    ),
    *_domain_routes(
        'admin',
        'human_only',
        'finance routes',
        (
            ('POST', r"finance/books/connect"),
            ('POST', r"finance/connections"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Flow opinions',
        (
            ('POST', r"flow/opinions"),
            ('POST', r"flow/ping"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Tico AI Gateway calls',
        (
            ('POST', r"gateway/data/[^/]+"),
            ('POST', r"gateway/digest"),
            ('POST', r"gateway/fetch"),
            ('POST', r"gateway/images"),
            ('POST', r"gateway/search"),
            ('POST', r"gateway/videos"),
        ),
    ),
    *_domain_routes(
        'admin',
        'direct',
        'GitHub integration',
        (
            ('POST', r"github/app/check-permissions"),
            ('POST', r"github/app/finish"),
            ('POST', r"github/reviews"),
        ),
    ),
    *_domain_routes(
        'admin',
        'human_only',
        'github routes',
        (('POST', r"github/token"),),
    ),
    *_domain_routes(
        'owner',
        'human_only',
        'github routes',
        (('POST', r"github/app/replace-lost-key"),),
    ),
    *_domain_routes(
        'public',
        'public',
        'HMAC-signed GitHub webhook',
        (('POST', r"github/webhook"),),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Goal proposals',
        (('POST', r"goal-proposals/turned-down"),),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Goals',
        (
            ('POST', r"goals/[^/]+/reopen"),
            ('POST', r"goals/[^/]+/why"),
        ),
    ),
    *_domain_routes(
        'admin',
        'human_only',
        'google routes',
        (
            ('DELETE', r"google/workspace"),
            ('POST', r"google/workspace/check"),
            ('POST', r"google/workspace/key"),
            ('POST', r"google/workspace/key/keep"),
            ('POST', r"google/workspace/setup-code"),
            ('PUT', r"google/permissions"),
        ),
    ),
    *_domain_routes(
        'owner',
        'human_only',
        'google routes',
        (
            ('DELETE', r"google/oauth-client"),
            ('PUT', r"google/oauth-client"),
        ),
    ),
    *_domain_routes(
        'admin',
        'direct',
        'Grokbot sync',
        (('POST', r"grokbot/sync"),),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Growth module',
        (
            ('PATCH', r"growth/channels/[^/]+"),
            ('PATCH', r"growth/segments/[^/]+"),
            ('PATCH', r"growth/sources/[^/]+"),
            ('POST', r"growth/channels"),
            ('POST', r"growth/channels/[^/]+/retire"),
            ('POST', r"growth/cohorts/conflicts"),
            ('POST', r"growth/costs"),
            ('POST', r"growth/customers"),
            ('POST', r"growth/customers/delete"),
            ('POST', r"growth/line/used"),
            ('POST', r"growth/proposals"),
            ('POST', r"growth/rows"),
            ('POST', r"growth/segments"),
            ('POST', r"growth/segments/[^/]+/retire"),
            ('POST', r"growth/sources"),
            ('POST', r"growth/sources/[^/]+/address"),
            ('POST', r"growth/sources/[^/]+/retire"),
            ('POST', r"growth/sources/[^/]+/rows"),
            ('POST', r"growth/sources/[^/]+/sync"),
            ('PUT', r"growth/cohorts"),
            ('PUT', r"growth/settings"),
        ),
    ),
    *_domain_routes(
        'public',
        'public',
        'HMAC-signed growth source ingest',
        (('POST', r"growth/in/[^/]+"),),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Health checks & dismissals',
        (('POST', r"health/findings/[^/]+/report"),),
    ),
    *_domain_routes(
        'runner',
        'exempt',
        'Runner heartbeat',
        (('PUT', r"heartbeat"),),
    ),
    *_domain_routes(
        'owner',
        'human_only',
        'hooks routes',
        (('PUT', r"hooks/wake-url"),),
    ),
    *_domain_routes(
        'public',
        'public',
        'Signed incoming trigger hooks',
        (
            ('POST', r"hooks/[^/]+"),
            ('POST', r"hooks/[^/]+/[^/]+"),
        ),
    ),
    *_domain_routes(
        'admin',
        'confirm',
        'Hosted server controls',
        (('POST', r"hosted-servers/[^/]+/start"),),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Human profile & availability',
        (('PUT', r"humans/[^/]+/availability"),),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Transcript & data imports',
        (
            ('POST', r"imports/sources/[^/]+/status"),
            ('POST', r"imports/sources/close/status"),
            ('POST', r"imports/transcripts"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Inbound inboxes & phone requests',
        (
            ('PATCH', r"inbound/inboxes/[^/]+"),
            ('POST', r"inbound/inboxes"),
            ('POST', r"inbound/phone-requests/[^/]+/cancel"),
            ('POST', r"inbound/tasks"),
            ('POST', r"inbound/wait"),
        ),
    ),
    *_domain_routes(
        'admin',
        'direct',
        'Issue sync maps',
        (
            ('DELETE', r"issue-sync/maps/[^/]+"),
            ('POST', r"issue-sync/doorbells"),
            ('POST', r"issue-sync/linear/[^/]+/binding"),
            ('POST', r"issue-sync/maps"),
            ('PUT', r"issue-sync/maps/[^/]+"),
        ),
    ),
    *_domain_routes(
        'runner',
        'exempt',
        'Runner job leasing & reconciliation',
        (
            ('POST', r"jobs/[^/]+/reconcile"),
            ('POST', r"jobs/[^/]+/retry"),
            ('POST', r"jobs/claim"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'KPIs',
        (
            ('POST', r"kpis/[^/]+/archive"),
            ('POST', r"kpis/[^/]+/restore"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Learnings',
        (('POST', r"learnings/run"),),
    ),
    *_domain_routes(
        'admin',
        'confirm',
        'Physical letters',
        (
            ('POST', r"letters/[^/]+/cancel"),
            ('POST', r"letters/[^/]+/send"),
            ('POST', r"letters/quotes"),
        ),
    ),
    *_domain_routes(
        'admin',
        'human_only',
        'letters routes',
        (
            ('DELETE', r"letters/outboxes/[^/]+/grants/[^/]+/[^/]+"),
            ('PUT', r"letters/outboxes/[^/]+/grants/[^/]+/[^/]+"),
        ),
    ),
    *_domain_routes(
        'admin',
        'direct',
        'Librarian controls',
        (
            ('POST', r"librarian/conversations/[^/]+/reopen"),
            ('POST', r"librarian/research"),
            ('POST', r"librarian/setup/docs"),
            ('POST', r"librarian/setup/market"),
            ('POST', r"librarian/turn-on"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Listening sources',
        (
            ('POST', r"listening/in/[^/]+"),
            ('POST', r"listening/sources/[^/]+/address"),
        ),
    ),
    *_domain_routes(
        'public',
        'public',
        'Token-signed listening push',
        (('POST', r"listening/sources/[^/]+/items"),),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Live meeting sessions',
        (
            ('DELETE', r"live-meetings/[^/]+/bots/[^/]+"),
            ('POST', r"live-meetings"),
            ('POST', r"live-meetings/[^/]+/access"),
            ('POST', r"live-meetings/[^/]+/bots"),
            ('POST', r"live-meetings/[^/]+/chat"),
            ('POST', r"live-meetings/[^/]+/chunks"),
            ('POST', r"live-meetings/[^/]+/chunks/[^/]+/corrections"),
            ('POST', r"live-meetings/[^/]+/control"),
            ('POST', r"live-meetings/[^/]+/finalize"),
            ('POST', r"live-meetings/[^/]+/join"),
            ('POST', r"live-meetings/[^/]+/turns/[^/]+/claim"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Mail drafts, labels & organization',
        (
            ('DELETE', r"mail/drafts/[^/]+"),
            ('DELETE', r"mail/labels/.+"),
            ('PATCH', r"mail/drafts/[^/]+"),
            ('PATCH', r"mail/labels/.+"),
            ('POST', r"mail/drafts"),
            ('POST', r"mail/google/disconnect"),
            ('POST', r"mail/labels"),
            ('POST', r"mail/lint"),
            ('POST', r"mail/messages/[^/]+/attachments/[^/]+/file"),
            ('POST', r"mail/messages/[^/]+/unsubscribe"),
            ('POST', r"mail/messages/organize"),
        ),
    ),
    *_domain_routes(
        'caller',
        'human_only',
        'mail routes',
        (('POST', r"mail/google/connect"),),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Mailbox management',
        (
            ('DELETE', r"mailboxes/[^/]+"),
            ('DELETE', r"mailboxes/[^/]+/accesses/[^/]+"),
            ('PATCH', r"mailboxes/[^/]+/accesses/[^/]+"),
            ('PATCH', r"mailboxes/[^/]+/contacts"),
            ('POST', r"mailboxes"),
            ('POST', r"mailboxes/[^/]+/accesses"),
            ('POST', r"mailboxes/[^/]+/share"),
        ),
    ),
    *_domain_routes(
        'admin',
        'direct',
        'Maintenance controls',
        (
            ('PATCH', r"maintenance"),
            ('POST', r"maintenance/run"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Market module',
        (
            ('POST', r"market/ask"),
            ('POST', r"market/briefings"),
            ('POST', r"market/competitors"),
            ('POST', r"market/competitors/remove"),
            ('POST', r"market/curator/sweep"),
            ('POST', r"market/delta/refresh"),
            ('POST', r"market/edges"),
            ('POST', r"market/entities"),
            ('POST', r"market/entities/.+"),
            ('POST', r"market/evidence"),
            ('POST', r"market/figures"),
            ('POST', r"market/import"),
            ('POST', r"market/insights"),
            ('POST', r"market/insights/[^/]+/apply"),
            ('POST', r"market/insights/[^/]+/resolve"),
            ('POST', r"market/pages/[^/]+"),
            ('POST', r"market/segments"),
            ('POST', r"market/segments/remove"),
            ('POST', r"market/segments/target"),
            ('POST', r"market/sizes"),
            ('POST', r"market/sizes/[^/]+/accept"),
            ('POST', r"market/sizes/[^/]+/params"),
            ('POST', r"market/sizes/[^/]+/reject"),
            ('POST', r"market/sources"),
            ('POST', r"market/watches"),
            ('POST', r"market/watches/[^/]+/stop"),
            ('POST', r"market/watches/check"),
            ('PUT', r"market/definition"),
        ),
    ),
    *_domain_routes(
        'caller',
        'exempt',
        'MCP HTTP envelope (inner tool calls checked)',
        (('POST', r"mcp"),),
    ),
    *_domain_routes(
        'admin',
        'direct',
        'MCP tool probes',
        (('POST', r"mcp-tools/probe"),),
    ),
    *_domain_routes(
        'caller',
        'human_only',
        'me routes',
        (
            ('DELETE', r"me/signature"),
            ('PUT', r"me/signature"),
        ),
    ),
    *_domain_routes(
        'admin',
        'direct',
        'meeting-importers routes',
        (('POST', r"meeting-importers/[^/]+"),),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Meetings',
        (
            ('DELETE', r"meetings/[^/]+/tasks/[^/]+"),
            ('DELETE', r"meetings/granola/connect"),
            ('POST', r"meetings/[^/]+/edit"),
            ('POST', r"meetings/[^/]+/items"),
            ('POST', r"meetings/[^/]+/items/[^/]+"),
            ('POST', r"meetings/[^/]+/items/[^/]+/link"),
            ('POST', r"meetings/[^/]+/items/[^/]+/push"),
            ('POST', r"meetings/[^/]+/tasks"),
            ('POST', r"meetings/granola/connect"),
            ('POST', r"meetings/import"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Messages',
        (
            ('POST', r"messages/[^/]+/ack"),
            ('POST', r"messages/[^/]+/redact"),
        ),
    ),
    *_domain_routes(
        'admin',
        'human_only',
        'model-subscriptions routes',
        (
            ('POST', r"model-subscriptions"),
            ('POST', r"model-subscriptions/[^/]+"),
            ('POST', r"model-subscriptions/[^/]+/try-now"),
            ('POST', r"model-subscriptions/[^/]+/usage-refresh"),
            ('POST', r"model-subscriptions/connect"),
            ('PUT', r"model-subscriptions/plan-exits/[^/]+"),
        ),
    ),
    *_domain_routes(
        'admin',
        'direct',
        'Module toggles',
        (('POST', r"modules/[^/]+"),),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Monitor previews',
        (
            ('POST', r"monitors/[^/]+"),
            ('POST', r"monitors/[^/]+/preview"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Needs-you inbox actions',
        (
            ('POST', r"needs-you/snooze"),
            ('POST', r"needs-you/sort"),
            ('POST', r"needs-you/unsnooze"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Notes',
        (('POST', r"notes/[^/]+/cancel"),),
    ),
    *_domain_routes(
        'public',
        'public',
        'oauth routes',
        (
            ('POST', r"oauth/register"),
            ('POST', r"oauth/revoke"),
            ('POST', r"oauth/token"),
        ),
    ),
    *_domain_routes(
        'admin',
        'confirm',
        'Outbound send gate',
        (
            ('POST', r"outbound-actions"),
            ('POST', r"outbound-actions/[^/]+/approve"),
            ('POST', r"outbound-actions/[^/]+/cancel"),
            ('POST', r"outbound-actions/[^/]+/confirm-sent"),
            ('POST', r"outbound-actions/[^/]+/superseded"),
            ('PUT', r"outbound-actions/policy"),
        ),
    ),
    *_domain_routes(
        'admin',
        'direct',
        'Outcome stats readers',
        (('PUT', r"outcome-stats/readers/[^/]+"),),
    ),
    *_domain_routes(
        'bot',
        'direct',
        'Page owner chat cards',
        (('POST', r"page-chat/cards"),),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Page history',
        (
            ('DELETE', r"page-history"),
            ('POST', r"page-history"),
        ),
    ),
    *_domain_routes(
        'admin',
        'direct',
        'Page owner assignments',
        (('PUT', r"page-owners/[^/]+"),),
    ),
    *_domain_routes(
        'caller',
        'confirm',
        'Pages own-permissions (in-person human maintainer confirmation)',
        (
            ('POST', r"pages/[^/]+/convert"),
            ('POST', r"pages/[^/]+/share"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Pages & page data',
        (
            ('DELETE', r"pages/[^/]+/data/[^/]+/[^/]+"),
            ('DELETE', r"pages/[^/]+/links"),
            ('POST', r"pages"),
            ('POST', r"pages/[^/]+/app"),
            ('POST', r"pages/[^/]+/app/act"),
            ('POST', r"pages/[^/]+/duplicate"),
            ('POST', r"pages/[^/]+/links"),
            ('POST', r"pages/[^/]+/request-access"),
            ('PUT', r"pages/[^/]+/data/[^/]+/[^/]+"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Pins',
        (
            ('DELETE', r"pins/[^/]+"),
            ('PATCH', r"pins/[^/]+"),
            ('POST', r"pins"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Pipeline notes',
        (
            ('POST', r"pipeline-notes/[^/]+"),
            ('POST', r"pipeline-notes/[^/]+/accept"),
            ('POST', r"pipeline-notes/[^/]+/decline"),
            ('POST', r"pipeline-notes/[^/]+/retire"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Pipelines',
        (
            ('POST', r"pipelines/[^/]+"),
            ('POST', r"pipelines/[^/]+/from-preset"),
            ('POST', r"pipelines/[^/]+/notes"),
            ('POST', r"pipelines/[^/]+/notes/propose"),
            ('POST', r"pipelines/[^/]+/retire"),
            ('POST', r"pipelines/[^/]+/stages/[^/]+/preview"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Place ordering',
        (('POST', r"places/[^/]+/order"),),
    ),
    *_domain_routes(
        'admin',
        'confirm',
        'Postal mail',
        (
            ('DELETE', r"postal/addresses/[^/]+/grants/[^/]+/[^/]+"),
            ('POST', r"postal/items/[^/]+/retry"),
            ('PUT', r"postal/addresses/[^/]+/grants/[^/]+/[^/]+"),
            ('PUT', r"postal/intake"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'User preferences',
        (('POST', r"preferences/[^/]+"),),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Presence heartbeat',
        (('POST', r"presence"),),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Products',
        (
            ('POST', r"products"),
            ('POST', r"products/[^/]+"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Proposals',
        (
            ('POST', r"proposals/[^/]+/note"),
            ('POST', r"proposals/turned-down"),
        ),
    ),
    *_domain_routes(
        'owner',
        'direct',
        'providers routes',
        (('POST', r"providers/gateway/check"),),
    ),
    *_domain_routes(
        'caller',
        'human_only',
        'push routes',
        (
            ('DELETE', r"push/subscriptions"),
            ('POST', r"push/subscriptions"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Question marks',
        (
            ('DELETE', r"questions/[^/]+"),
            ('POST', r"questions"),
            ('POST', r"questions/[^/]+/give"),
        ),
    ),
    *_domain_routes(
        'admin',
        'direct',
        'Bot reach rules',
        (
            ('DELETE', r"reach/lines/[^/]+"),
            ('POST', r"reach/lines"),
            ('POST', r"reach/lines/[^/]+"),
            ('PUT', r"reach/settings/[^/]+"),
        ),
    ),
    *_domain_routes(
        'admin',
        'direct',
        'Repositories',
        (('POST', r"repositories/claim"),),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Risks',
        (
            ('POST', r"risks"),
            ('POST', r"risks/[^/]+"),
            ('POST', r"risks/[^/]+/links"),
            ('POST', r"risks/[^/]+/unlink"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Org rule break answers',
        (
            ('POST', r"rule-breaks/[^/]+/answer"),
            ('POST', r"rule-breaks/[^/]+/undo"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Org rule due reviews',
        (
            ('POST', r"rule-due/[^/]+"),
            ('POST', r"rule-due/[^/]+/remove"),
            ('POST', r"rule-due/[^/]+/satisfied"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Org rule holds',
        (
            ('POST', r"rule-holds/[^/]+/appeal"),
            ('POST', r"rule-holds/[^/]+/keep"),
            ('POST', r"rule-holds/[^/]+/send"),
        ),
    ),
    *_domain_routes(
        'admin',
        'direct',
        'Org rule sources',
        (('POST', r"rule-sources"),),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Org rules',
        (
            ('POST', r"rules"),
            ('POST', r"rules/[^/]+"),
            ('POST', r"rules/[^/]+/accept"),
            ('POST', r"rules/[^/]+/due"),
            ('POST', r"rules/[^/]+/ok"),
            ('POST', r"rules/[^/]+/retire"),
            ('POST', r"rules/[^/]+/skip"),
            ('POST', r"rules/ask"),
            ('POST', r"rules/check"),
            ('POST', r"rules/read"),
        ),
    ),
    *_domain_routes(
        'runner',
        'exempt',
        'Runner browser relay',
        (
            ('POST', r"runner-browser-commands/[^/]+/file"),
            ('POST', r"runner-browser-commands/[^/]+/report"),
        ),
    ),
    *_domain_routes(
        'runner',
        'exempt',
        'runner-claude-logins routes',
        (
            ('POST', r"runner-claude-logins"),
            ('POST', r"runner-claude-logins/[^/]+/refreshed"),
            ('POST', r"runner-claude-logins/[^/]+/usage"),
        ),
    ),
    *_domain_routes(
        'runner',
        'exempt',
        'runner-credential-imports routes',
        (('POST', r"runner-credential-imports/[^/]+/report"),),
    ),
    *_domain_routes(
        'runner',
        'exempt',
        'runner-credential-migration routes',
        (('POST', r"runner-credential-migration"),),
    ),
    *_domain_routes(
        'runner',
        'exempt',
        'Runner harness reports',
        (('POST', r"runner-harness-actions/[^/]+/report"),),
    ),
    *_domain_routes(
        'runner',
        'exempt',
        'runner-logins routes',
        (
            ('POST', r"runner-logins/[^/]+/report"),
            ('POST', r"runner-logins/[^/]+/subscription"),
        ),
    ),
    *_domain_routes(
        'runner',
        'exempt',
        'runner-model-subscription-refresh routes',
        (('POST', r"runner-model-subscription-refresh"),),
    ),
    *_domain_routes(
        'runner',
        'exempt',
        'runner-subscription-refreshes routes',
        (('POST', r"runner-subscription-refreshes/[^/]+/report"),),
    ),
    *_domain_routes(
        'owner',
        'human_only',
        'runners routes',
        (('POST', r"runners/adopt"),),
    ),
    *_domain_routes(
        'runner',
        'exempt',
        'Runner registration & telemetry',
        (
            ('POST', r"runners/errors"),
            ('POST', r"runners/heartbeat"),
            ('POST', r"runners/idle-load"),
            ('POST', r"runners/me/browser-exit/tunnels"),
            ('POST', r"runners/me/browser-exit/tunnels/redeem"),
            ('POST', r"runners/me/repositories/token"),
            ('POST', r"runners/me/session-tasks"),
            ('POST', r"runners/me/worktrees/[^/]+/token"),
            ('POST', r"runners/performance"),
            ('POST', r"runners/watchers"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Screen navigation actions',
        (
            ('POST', r"screen-actions"),
            ('POST', r"screen-actions/[^/]+/result"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Recruiting seats',
        (
            ('PATCH', r"seats/[^/]+"),
            ('POST', r"seats"),
            ('POST', r"seats/[^/]+/cancel-request"),
            ('POST', r"seats/[^/]+/close"),
            ('POST', r"seats/[^/]+/recruit"),
            ('POST', r"seats/[^/]+/request-agent"),
            ('POST', r"seats/draft"),
        ),
    ),
    *_domain_routes(
        'owner',
        'human_only',
        'service-keys routes',
        (('POST', r"service-keys/[^/]+/revoke"),),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Settings catalog & history',
        (
            ('POST', r"settings/catalog/[^/]+/plan"),
            ('PUT', r"settings/burst-autoscale"),
            ('PUT', r"settings/burst-rehome"),
            ('PUT', r"settings/plan-exit-routing"),
        ),
    ),
    *_domain_routes(
        'admin',
        'human_only',
        'setup routes',
        (('POST', r"setup/company/people/[^/]+/invite"),),
    ),
    *_domain_routes(
        'owner',
        'direct',
        'Initial setup & onboarding',
        (
            ('POST', r"setup/company/import"),
            ('POST', r"setup/company/import-failure/dismiss"),
            ('POST', r"setup/company/preview"),
            ('POST', r"setup/complete"),
            ('POST', r"setup/getting-started/market"),
            ('POST', r"setup/getting-started/state"),
            ('POST', r"setup/recruit"),
            ('PUT', r"setup"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Skills catalog & installs',
        (
            ('DELETE', r"skills/installs/[^/]+"),
            ('POST', r"skills/[^/]+/installs"),
            ('POST', r"skills/[^/]+/installs/bulk"),
            ('POST', r"skills/proposals"),
            ('POST', r"skills/proposals/[^/]+/approve"),
            ('POST', r"skills/proposals/[^/]+/decline"),
            ('POST', r"skills/proposals/[^/]+/rescreen"),
            ('POST', r"skills/proposals/[^/]+/withdraw"),
            ('POST', r"skills/suggestions/[^/]+/asked"),
            ('POST', r"skills/suggestions/[^/]+/dismiss"),
            ('POST', r"skills/suggestions/[^/]+/remove"),
            ('POST', r"skills/usage"),
        ),
    ),
    *_domain_routes(
        'public',
        'public',
        'skills routes',
        (
            ('DELETE', r"skills/devices/[^/]+"),
            ('PATCH', r"skills/devices/[^/]+"),
            ('POST', r"skills/devices/codes"),
            ('POST', r"skills/devices/codes/[^/]+/approve"),
            ('POST', r"skills/devices/codes/[^/]+/deny"),
            ('POST', r"skills/devices/receipt"),
            ('POST', r"skills/devices/token"),
        ),
    ),
    *_domain_routes(
        'admin',
        'direct',
        'slack routes',
        (('PUT', r"slack/tokens"),),
    ),
    *_domain_routes(
        'admin',
        'human_only',
        'sql routes',
        (('POST', r"sql"),),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Pipeline stage rules',
        (
            ('POST', r"stage-rules"),
            ('POST', r"stage-rules/[^/]+"),
            ('POST', r"stage-rules/[^/]+/accept"),
            ('POST', r"stage-rules/[^/]+/retire"),
            ('POST', r"stage-rules/[^/]+/skip"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Pipeline stage sorting',
        (('POST', r"stages/[^/]+/sort"),),
    ),
    *_domain_routes(
        'owner',
        'direct',
        'Strategy drafts',
        (
            ('POST', r"strategy/bets"),
            ('POST', r"strategy/bets/[^/]+"),
            ('POST', r"strategy/draft-from"),
            ('POST', r"strategy/publish"),
            ('POST', r"strategy/vision"),
            ('PUT', r"strategy/draft"),
        ),
    ),
    *_domain_routes(
        'admin',
        'confirm',
        'subscriptions routes',
        (
            ('PUT', r"subscriptions/name"),
            ('PUT', r"subscriptions/weekly"),
        ),
    ),
    *_domain_routes(
        'admin',
        'human_only',
        'support routes',
        (
            ('POST', r"support/access"),
            ('POST', r"support/access/[^/]+/stop"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Outbound support & diagnostics',
        (
            ('DELETE', r"support/tickets/[^/]+"),
            ('POST', r"support/diagnostics"),
            ('POST', r"support/diagnostics/capture"),
            ('POST', r"support/feedback"),
            ('POST', r"support/reports"),
            ('POST', r"support/setup-check"),
            ('POST', r"support/tickets/[^/]+/messages"),
            ('POST', r"support/tickets/[^/]+/read"),
            ('POST', r"support/tickets/from-approval"),
            ('POST', r"support/tickets/refresh"),
        ),
    ),
    *_domain_routes(
        'owner',
        'direct',
        'System controls',
        (
            ('POST', r"system/storage/tico/check"),
            ('POST', r"system/usage-count/notice"),
            ('PUT', r"system/usage-count"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Bulk task edits',
        (('POST', r"task-bulk"),),
    ),
    *_domain_routes(
        'admin',
        'direct',
        'Task caps',
        (
            ('DELETE', r"task-caps"),
            ('PUT', r"task-caps"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Task rules',
        (
            ('POST', r"task-rules"),
            ('PUT', r"task-rules/[^/]+"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Tasks',
        (
            ('DELETE', r"tasks/[^/]+/asks/[^/]+"),
            ('DELETE', r"tasks/[^/]+/links/[^/]+/sync"),
            ('DELETE', r"tasks/[^/]+/matter/dates/[^/]+"),
            ('DELETE', r"tasks/[^/]+/questions"),
            ('PATCH', r"tasks/[^/]+/links/[^/]+"),
            ('POST', r"tasks/[^/]+/asks"),
            ('POST', r"tasks/[^/]+/asks/[^/]+/thumbs"),
            ('POST', r"tasks/[^/]+/comments/[^/]+"),
            ('POST', r"tasks/[^/]+/comments/[^/]+/delete"),
            ('POST', r"tasks/[^/]+/comments/[^/]+/moderate"),
            ('POST', r"tasks/[^/]+/delete"),
            ('POST', r"tasks/[^/]+/files"),
            ('POST', r"tasks/[^/]+/links/[^/]+/sync"),
            ('POST', r"tasks/[^/]+/make-page"),
            ('POST', r"tasks/[^/]+/matter"),
            ('POST', r"tasks/[^/]+/matter/dates"),
            ('POST', r"tasks/[^/]+/matter/dates/[^/]+"),
            ('POST', r"tasks/[^/]+/merge"),
            ('POST', r"tasks/[^/]+/model"),
            ('POST', r"tasks/[^/]+/oks"),
            ('POST', r"tasks/[^/]+/pages"),
            ('POST', r"tasks/[^/]+/parent"),
            ('POST', r"tasks/[^/]+/publication-preview"),
            ('POST', r"tasks/[^/]+/queue"),
            ('POST', r"tasks/[^/]+/readers"),
            ('POST', r"tasks/[^/]+/relations"),
            ('POST', r"tasks/[^/]+/release"),
            ('POST', r"tasks/[^/]+/restore"),
            ('POST', r"tasks/[^/]+/shots/reconcile"),
            ('POST', r"tasks/[^/]+/sync/resolve"),
            ('POST', r"tasks/[^/]+/try-again"),
            ('PUT', r"tasks/[^/]+/followers"),
            ('PUT', r"tasks/[^/]+/readers"),
        ),
    ),
    *_domain_routes(
        'caller',
        'human_only',
        'tasks routes',
        (('POST', r"tasks/[^/]+/asks/[^/]+/ok"),),
    ),
    *_domain_routes(
        'owner',
        'human_only',
        'Team icon upload',
        (('POST', r"team/icon"),),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Team build suggestions',
        (('POST', r"team-build/suggest"),),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Threads',
        (
            ('DELETE', r"threads/[^/]+"),
            ('DELETE', r"threads/[^/]+/members/.+"),
            ('POST', r"threads/[^/]+/catch-up"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Tool guides',
        (
            ('DELETE', r"tool-guides/[^/]+"),
            ('PUT', r"tool-guides/[^/]+"),
        ),
    ),
    *_domain_routes(
        'public',
        'public',
        'Run-signed tool proxy relay',
        (
            ('DELETE', r"tool-proxy/[^/]+/.+"),
            ('PATCH', r"tool-proxy/[^/]+/.+"),
            ('POST', r"tool-proxy/[^/]+/.+"),
            ('PUT', r"tool-proxy/[^/]+/.+"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Tool template classifier',
        (('POST', r"tool-templates/classify"),),
    ),
    *_domain_routes(
        'bot',
        'direct',
        'Tools chat key-grant proposals',
        (
            ('POST', r"tools-chat/proposals"),
            ('POST', r"tools-chat/proposals/[^/]+/grant"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Updates',
        (
            ('POST', r"updates"),
            ('POST', r"updates/archive"),
            ('POST', r"updates/read"),
            ('POST', r"updates/redo"),
        ),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'File & chat uploads',
        (
            ('POST', r"uploads/assistant/messages"),
            ('POST', r"uploads/chat/[^/]+"),
            ('POST', r"uploads/tasks"),
        ),
    ),
    *_domain_routes(
        'admin',
        'confirm',
        'Usage limits & queue controls',
        (('POST', r"usage/queues/purge"),),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Wake retries',
        (('POST', r"wakes/[^/]+/retry"),),
    ),
    *_domain_routes(
        'caller',
        'exempt',
        'Client performance timings',
        (('POST', r"web-timings"),),
    ),
    *_domain_routes(
        'caller',
        'direct',
        'Outgoing webhooks',
        (
            ('POST', r"webhooks"),
            ('POST', r"webhooks/[^/]+/delete"),
            ('POST', r"webhooks/[^/]+/enable"),
            ('POST', r"webhooks/[^/]+/example"),
            ('POST', r"webhooks/[^/]+/pause"),
            ('POST', r"webhooks/[^/]+/recover"),
            ('POST', r"webhooks/[^/]+/replay"),
            ('POST', r"webhooks/[^/]+/resume"),
            ('POST', r"webhooks/[^/]+/send"),
            ('POST', r"webhooks/[^/]+/sends/[^/]+/retry"),
        ),
    ),
    *_domain_routes(
        'caller',
        'human_only',
        'webhooks routes',
        (('POST', r"webhooks/[^/]+/rotate"),),
    ),
    *_domain_routes(
        'admin',
        'direct',
        'website-tools routes',
        (
            ('DELETE', r"website-tools/[^/]+"),
            ('DELETE', r"website-tools/[^/]+/accounts/[^/]+"),
            ('PATCH', r"website-tools/[^/]+"),
            ('PATCH', r"website-tools/[^/]+/accounts/[^/]+"),
            ('POST', r"website-tools"),
            ('POST', r"website-tools/[^/]+/accounts"),
        ),
    ),
    *_domain_routes(
        'admin',
        'human_only',
        'website-tools routes',
        (
            ('POST', r"website-tools/[^/]+/accounts/[^/]+/browser"),
            ('POST', r"website-tools/[^/]+/accounts/[^/]+/browser/control"),
            ('POST', r"website-tools/[^/]+/accounts/[^/]+/browser/input"),
        ),
    ),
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
    """All surface policies (`ROUTE_POLICIES` + `SECURITY_PREFIX_DENIALS`) matching `(method, path)`."""
    m = str(method or "").upper()
    norm = normalize_path(path)
    if not norm:
        return []
    return _matches(SURFACE_POLICIES, m, norm)


def classify_route(method: Any, path: Any) -> RoutePolicy | None:
    """Primary declarative `RoutePolicy` for `(method, path)`: checks `ROUTE_POLICIES` then `DOMAIN_POLICIES`.

    Mutating methods require an explicit HTTP method match and explicit endpoint shape (never prefix wildcards).
    Returns None for any unclassified or unknown route (fail-closed completeness gate).
    """
    m = str(method or "").upper()
    norm = normalize_path(path)
    if not norm:
        return None
    if m in ("POST", "PUT", "PATCH", "DELETE"):
        for p in ROUTE_POLICIES:
            if p.method == m and p.compiled.fullmatch(norm):
                return p
        for p in DOMAIN_POLICIES:
            if p.method == m and p.compiled.fullmatch(norm):
                return p
        return None
    specific = _matches(SURFACE_POLICIES, m, norm)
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


def clears_retired_rules(body: Any) -> bool:
    """Whether a `PUT access/rules` body clears any retired restrictive override."""
    if not isinstance(body, dict):
        return False
    return bool(body.get("clear_retired")) or any(body.get(k) is True for k in team_rules.RETIRED_KEYS)


def refine_access_rules(surface: str, body: Any) -> str | None:
    """Body refiner for `PUT /api/v2/access/rules`."""
    fields = body if isinstance(body, dict) else {}
    if surface == "assistant":
        if clears_retired_rules(fields) or any(fields.get(k) is not None for k in ASSISTANT_RULES):
            return "person"
        if any(fields.get(k) is not None for k in team_rules.CREDENTIAL_RULES):
            return "card"
        return None
    if surface == "agent_ops":
        if clears_retired_rules(fields):
            return None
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


def refine_limits(surface: str, body: Any) -> str | None:
    """Body refiner for `PATCH /api/v2/limits`: phone alert spending caps are person-only on all surfaces."""
    fields = body if isinstance(body, dict) else {}
    if fields.get("target") in ("alerts_company", "alerts_me"):
        return "person" if surface == "assistant" else None
    return "card" if surface == "assistant" else "confirm"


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
    "limits": refine_limits,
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
    direct_on = _delegated_direct_enabled(rules)
    if m == "PUT" and norm == API + "system/suggestions":
        refined = refine_system_suggestions(body)
        return "confirm" if refined == "do" and not direct_on else refined
    if m == "PATCH" and norm == API + "limits":
        return refine_limits("agent_ops", body)
    hits = _matches(SURFACE_POLICIES, m, norm)
    if any(h.agent_ops == "confirm" for h in hits):
        return "confirm"
    if m == "PUT" and norm == API + "access/rules":
        refined = refine_access_rules("agent_ops", body)
        return "confirm" if refined == "do" and not direct_on else refined
    if m == "POST" and norm == API + "messages":
        refined = refine_messages(body, to_bot)
        return "confirm" if not direct_on else refined
    if any(h.agent_ops == "tightened" for h in hits):
        return "confirm" if not direct_on else "do"
    if any(h.agent_ops in ("do", "threads") for h in hits):
        return "confirm" if not direct_on else "do"
    return None


def agent_ops_card_for_person(
    method: Any,
    path: Any,
    body: Any = None,
    rules: dict[str, Any] | None = None,
    lowers: Any = None,
    *,
    force_confirm: bool = False,
    to_bot: Any = None,
) -> bool:
    """Whether Agent Ops or Tools Owner acting for a person answers with a Confirm card instead of running directly."""
    norm = normalize_path(path)
    m = str(method or "").upper()
    if not norm or m in ("GET", "HEAD", "OPTIONS"):
        return False
    if force_confirm:
        return True
    hits = _matches(SURFACE_POLICIES, m, norm)
    if any(h.always_card or h.agent_ops == "confirm" for h in hits):
        return True
    if m == "PUT" and norm == API + "access/rules" and confirm_rules(body):
        return True
    direct_on = _delegated_direct_enabled(rules)
    if m == "POST" and norm == API + "messages":
        return (not direct_on) or refine_messages(body, to_bot) == "confirm"
    if any(h.agent_ops == "tightened" for h in hits):
        if direct_on:
            return False
        if any(h.body_refiner == "usage_limits" for h in hits):
            return refine_usage_limits(rules, lowers)
        return True
    if not direct_on and (
        any(h.agent_ops in ("do", "threads") or h.tools_owner for h in hits)
        or (m == "PUT" and norm in (API + "access/rules", API + "system/suggestions"))
    ):
        return True
    return False


def agent_ops_person_only(method: Any, path: Any, body: Any = None) -> str:
    """Why Agent Ops acting for a person may not call this route (hands a secret value back or clears retired rules), or ''."""
    norm = normalize_path(path)
    m = str(method or "").upper()
    if not norm:
        return ""
    if m == "PUT" and norm == API + "access/rules" and clears_retired_rules(body):
        return "Only the owner clears a retired rule override in Settings" + DETAIL_PERSON_ONLY
    for h in _matches(SURFACE_POLICIES, m, norm):
        if h.person_only_reason:
            return h.person_only_reason + DETAIL_PERSON_ONLY
    return ""


def agent_ops_owner_only(method: Any, path: Any, body: Any = None) -> bool:
    """Whether only the company owner may confirm/request this route."""
    norm = normalize_path(path)
    m = str(method or "").upper()
    if not norm:
        return False
    if any(h.owner_only for h in _matches(SURFACE_POLICIES, m, norm)):
        return True
    return m == "PUT" and norm == API + "access/rules" and own_powers(body)


def agent_ops_admin_only(method: Any, path: Any) -> bool:
    """Whether only an owner or admin may confirm/request this route."""
    norm = normalize_path(path)
    m = str(method or "").upper()
    return bool(norm) and any(h.admin_only for h in _matches(SURFACE_POLICIES, m, norm))


def agent_ops_threads(method: Any, path: Any) -> bool:
    norm = normalize_path(path)
    m = str(method or "").upper()
    return bool(norm) and any(h.agent_ops == "threads" for h in _matches(SURFACE_POLICIES, m, norm))


def agent_ops_always(method: Any, path: Any) -> bool:
    norm = normalize_path(path)
    m = str(method or "").upper()
    return bool(norm) and any(h.always_card for h in _matches(SURFACE_POLICIES, m, norm))


def agent_ops_carried(method: Any, path: Any) -> bool:
    norm = normalize_path(path)
    m = str(method or "").upper()
    return bool(norm) and any(h.carried for h in _matches(SURFACE_POLICIES, m, norm))


def agent_ops_lifecycle(method: Any, path: Any) -> bool:
    norm = normalize_path(path)
    m = str(method or "").upper()
    return bool(norm) and any(h.lifecycle for h in _matches(SURFACE_POLICIES, m, norm))


def tools_owner_route(method: Any, path: Any) -> bool:
    """Whether the Tools Owner borrows requester rights on this Tools route."""
    norm = normalize_path(path)
    m = str(method or "").upper()
    return bool(norm) and any(h.tools_owner for h in _matches(SURFACE_POLICIES, m, norm))


def assistant_verdict(method: Any, path: Any, body: Any = None, store: Any = None) -> str:
    """Assistant turn verdict on cited human words: `'run'`, `'card'`, or `'person'`."""
    from . import agent_ops_act, assistant as assistant_mod

    m = str(method or "").upper()
    canon = canonical_path(path)
    if not canon or m not in ("POST", "PUT", "PATCH", "DELETE"):
        return "person"
    parsed = _parse_json_body(body)
    fields = parsed if isinstance(parsed, dict) else {}
    hits = _matches(SURFACE_POLICIES, m, canon)
    if any(h.assistant == "person" for h in hits):
        return "person"
    if any(h.body_refiner == "access_humans" for h in hits):
        refined = refine_access_humans(fields)
        if refined:
            return refined
    if canon == API + "limits" and m == "PATCH":
        refined = refine_limits("assistant", fields)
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
    hits = _matches(SURFACE_POLICIES, m, norm)
    if any(proposer in h.proposable for h in hits):
        return True
    if str(proposer).startswith("page:") and m == "POST" and norm == API + "assistant/batch":
        return True
    if proposer == "assistant":
        if assistant_mod.catalogue_card(m, norm):
            return True
        if any(h.assistant == "card" for h in hits):
            return True
        return False
    if proposer == "botops" and m != "GET":
        return any(h.always_card or h.agent_ops in ("do", "confirm", "tightened", "threads") for h in hits)
    return False


def is_assistant_direct_proposable(method: Any, path: Any) -> bool:
    """Whether `(method, path)` is explicitly on the Assistant's own proposable list (not only via catalogue)."""
    norm = normalize_path(path)
    m = str(method or "").upper()
    return bool(norm) and any("assistant" in h.proposable for h in _matches(SURFACE_POLICIES, m, norm))


def support_allowed(tier: str, method: Any, path: Any) -> tuple[bool, str]:
    """Whether a Tico Support session of `tier` (`'app'` or `'full'`) may call `(method, path)`.

    Returns `(True, '')` or `(False, refusal_detail)`.
    """
    m = str(method or "").upper()
    raw = str(path or "")
    raw = raw[:-1] if raw.endswith("/") else raw
    if not PLAIN_PATH.fullmatch(raw):
        return False, "Tico support cannot do this."
    hits = _matches(SURFACE_POLICIES, m, raw)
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
    return [(p.method, p.compiled) for p in SURFACE_POLICIES if predicate(p)]
