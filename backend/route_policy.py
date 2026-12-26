"""One declarative route-policy table for all `/api/v2/` routes.

Replaces duplicated regex policy tables across:
  - `backend/agent_ops_act.py` (Agent Ops delegation, Confirm cards, person-only refusals, carried & lifecycle routes)
  - `backend/assistant.py` (Assistant turn verdicts: run / card / person, secret-storing routes, Confirm-card proposability)
  - `backend/tools_delegation.py` (Tools Owner delegation routes)
  - `backend/modules/support/support_access.py` (Tico Support `app` / `full` / refused route gate)

A route with no entry gets each surface's default: Agent Ops does not delegate it, Tico Support (app) does not write
it, and an Assistant turn runs it as the person (the route's own checks decide). Every mutating `/api/v2/` route is
listed in `backend/tests/route_inventory.txt`; `backend/tests/test_route_policy_completeness.py` fails on any route
added or removed without updating that list (look up the new route's surfaces here first) and checks zero drift.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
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

# These team rules require a person in Settings.
ASSISTANT_RULES = (*team_rules.OWN_POWER_RULES, "support_access", team_rules.PERSONAL_TOKEN_APPROVALS)

# Fields on POST /api/v2/access/humans/{pid} that only the owner signed in may change on an Assistant turn.
ROLE_FIELDS = ("role", "bot_admin")


@dataclass(frozen=True)
class RoutePolicy:
    """One declarative route policy governing authorization tier, delegation, Confirm cards, and Support access."""

    method: str | None  # HTTP method ("GET", "POST", "PUT", "PATCH", "DELETE") or None for any method
    pattern: str  # regex relative to `/api/v2/` (matched with fullmatch)
    compiled: re.Pattern[str]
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
    # What only a person does, signed in, that their own Assistant may put on a card for their tap (the Security
    # Owner's list, 8 Dec 2026): the card's warning line, what it does at once or can't undo. `person_tap_warning`.
    person_tap: str = ""


def _p(
    method: str | None,
    pattern: str,
    *,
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
    person_tap: str = "",
) -> RoutePolicy:
    return RoutePolicy(
        method=method.upper() if method else None,
        pattern=pattern,
        compiled=re.compile(API + pattern),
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
        person_tap=person_tap,
    )


# The warning line on a person's tap card (`person_tap`): what happens at once, and what can't be undone.
TAP_TOKEN = (
    "The token works as you, everywhere, until it expires or you revoke it. "
    "It is shown once, here, and never again, not even to your Assistant"
)
TAP_ROLE = "This takes effect at once"
TAP_PERSON = "They lose access at once, and this can't be undone"
TAP_TEAM = "The team is deleted at once, and this can't be undone"
TAP_OWNER = "Ownership moves at once, and only the new owner can give it back"
TAP_AT_ONCE = "This takes effect at once"


# ---------------------------------------------------------------------------
# Declarative Route-Policy Table (specific routes across all 5 surfaces)
# ---------------------------------------------------------------------------
ROUTE_POLICIES: tuple[RoutePolicy, ...] = (
    _p(None, r"assistant", support_cap="none"),
    _p(None, r"calendar/upcoming", support_cap="none"),
    _p(None, r"logout", support_cap="none"),
    _p(None, r"local-signin", support_cap="none"),
    _p("POST", r"oks/" + _S + r"/use", support_cap="none"),
    _p(None, rf"tasks/{_S}/asks/{_S}/ok", support_cap="none", assistant="person"),
    _p("POST", rf"tasks/{_S}/asks/{_S}/answer", support_cap="none", proposable=("assistant", "botops")),
    _p("POST", rf"tasks/{_S}/asks/{_S}/give", proposable=("assistant", "botops")),
    _p(
        "POST",
        r"access/owner",
        support_cap="none",
        always_card=True,
        assistant="person",
        proposable=("botops",),
        owner_only=True,
        person_tap=TAP_OWNER,
    ),
    _p("PUT", r"access/rules", body_refiner="access_rules", agent_ops="do", proposable=("botops",)),
    _p(
        "DELETE",
        rf"access/rules/retired/{_S}",
        support_cap="none",
        agent_ops="person_only",
        assistant="person",
        owner_only=True,
        person_only_reason="Only the owner clears a retired rule override in Settings",
    ),
    _p("PUT", r"access/limits", agent_ops="confirm", proposable=("botops",), admin_only=True),
    _p("PUT", r"access/allow", agent_ops="confirm", proposable=("botops",), admin_only=True),
    _p("POST", r"access/humans", agent_ops="do", proposable=("assistant", "botops")),
    _p(
        "POST",
        rf"access/humans/{_S}",
        body_refiner="access_humans",
        agent_ops="do",
        proposable=("assistant", "botops"),
        person_tap=TAP_ROLE,
    ),
    _p(
        "POST",
        rf"access/humans/{_S}/password",
        agent_ops="person_only",
        assistant="person",
        person_only_reason="A person makes someone a password in Settings > People",
    ),
    _p(None, rf"access/humans/{_S}/invite", assistant="person"),
    _p("POST", r"setup/handoff(?:/off)?", assistant="person"),
    _p("POST", r"setup/brief", assistant="person"),
    _p("POST", rf"humans/{_S}", agent_ops="confirm", proposable=("assistant", "botops")),
    _p("DELETE", rf"humans/{_S}", assistant="person", proposable=("botops",), person_tap=TAP_PERSON),
    _p("DELETE", rf"groups/{_S}", agent_ops="do", assistant="person", person_tap=TAP_TEAM),
    _p("POST", rf"(?:humans|groups)/{_S}/access", agent_ops="do"),
    _p("PUT", rf"(?:humans|groups)/{_S}/access", agent_ops="do"),
    _p("POST", r"groups", agent_ops="do"),
    _p("PATCH", rf"groups/{_S}", agent_ops="do"),
    _p("PUT", rf"org/order/{_S}", agent_ops="do"),
    _p(
        "POST",
        rf"improve/items/{_S}",
        support_cap="none",
        agent_ops="person_only",
        assistant="person",
        person_only_reason="A person dismisses an Improve item, or undoes it on Changes",
    ),
    _p(
        "POST",
        r"improve/settings",
        support_cap="none",
        agent_ops="person_only",
        assistant="person",
        person_only_reason="An owner or an admin says who Improve's briefs are asked of, on Improve",
    ),
    _p(
        "POST",
        r"me/tokens",
        support_cap="none",
        agent_ops="person_only",
        assistant="person",
        person_only_reason="A person makes their own personal API token in Settings",
        person_tap=TAP_TOKEN,
    ),
    _p("POST", rf"me/tokens/{_S}/revoke", support_cap="none", proposable=("botops",)),
    _p("POST", r"service-keys", support_cap="none", assistant="person"),
    _p(
        None,
        r"me/assistant",
        support_cap="none",
        agent_ops="person_only",
        assistant="person",
        person_only_reason="A person changes their own Assistant setting in Settings > Account",
    ),
    _p(None, r"me/signature", assistant="person"),
    # The person's own Inbox Rules: with "Assistant acts without asking" off, their Assistant puts a change on their
    # own Confirm card, which only their tap runs, as them (backend/inbox.py saves the caller's rules only).
    _p("PUT", r"inbox/rules", proposable=("assistant",)),
    _p("PUT", r"inbox/sources", proposable=("assistant",)),
    _p("GET", r"credentials", tools_owner=True),
    _p("POST", r"credentials", stores_secret=True),
    _p(
        "POST",
        rf"credentials/{_S}/reveal",
        support_cap="none",
        agent_ops="person_only",
        assistant="person",
        person_only_reason="A stored credential's value is shown only to a person, in Credentials",
    ),
    _p("POST", rf"credentials/{_S}/grants", agent_ops="do", proposable=("assistant", "botops"), tools_owner=True),
    _p(
        "POST",
        rf"credentials/{_S}/grants/{_S}/revoke",
        agent_ops="do",
        proposable=("botops",),
        tools_owner=True,
        admin_only=True,
    ),
    _p("DELETE", rf"credentials/{_S}", agent_ops="do"),
    _p(None, rf"credentials(?:/{_S})?", stores_secret=True),
    _p(None, r"credential-runtime", support_cap="none"),
    _p(None, r"credential-set", stores_secret=True),
    _p(None, rf"credential-requests/{_S}/save", stores_secret=True),
    _p(None, r"credential-imports", stores_secret=True),
    _p("POST", r"api-tools", tools_owner=True, stores_secret=True),
    _p("PATCH", rf"api-tools/{_S}", tools_owner=True, stores_secret=True),
    _p("PUT", rf"api-tools/{_S}/access/{_S}", tools_owner=True),
    _p("POST", rf"api-tools/{_S}/settings", tools_owner=True, stores_secret=True),
    _p("PATCH", rf"api-tools/{_S}/settings/{_S}", tools_owner=True, stores_secret=True),
    _p("DELETE", rf"api-tools/{_S}/settings/{_S}", tools_owner=True, stores_secret=True),
    _p(None, rf"api-tools/{_S}/sign-in", assistant="person"),
    _p("PATCH", r"api-tools/billing", assistant="card"),
    _p("POST", r"mcp-tools", tools_owner=True),
    _p(
        "GET",
        rf"website-tools/{_S}/accounts/{_S}/code",
        agent_ops="person_only",
        person_only_reason="A website account's 2FA code is shown only to a person, in Tools",
    ),
    _p("PUT", rf"website-tools/{_S}/accounts/{_S}/access/{_S}", tools_owner=True),
    _p(None, rf"website-tools(?:/{_S}(?:/accounts(?:/{_S})?)?)?", stores_secret=True),
    _p(
        "PUT",
        r"providers",
        body_refiner="providers",
        agent_ops="tightened",
        proposable=("assistant", "botops"),
        stores_secret=True,
        admin_only=True,
    ),
    _p(
        "PUT",
        r"providers/gateway",
        body_refiner="providers_gateway",
        agent_ops="tightened",
        owner_only=True,
        stores_secret=True,
    ),
    _p(
        "DELETE",
        r"providers/gateway",
        body_refiner="providers_gateway",
        agent_ops="tightened",
        owner_only=True,
        stores_secret=True,
    ),
    _p(
        "POST",
        r"providers/gateway/automatic",
        body_refiner="providers_gateway",
        agent_ops="tightened",
        owner_only=True,
        stores_secret=True,
    ),
    _p(
        "PUT",
        r"usage/limits",
        body_refiner="usage_limits",
        agent_ops="tightened",
        assistant="card",
        proposable=("botops",),
        admin_only=True,
    ),
    _p(
        "PUT",
        rf"usage/limits/{_S}",
        body_refiner="usage_limits",
        agent_ops="tightened",
        assistant="card",
        proposable=("botops",),
    ),
    _p(
        "PUT",
        rf"usage/pools/(?:company|groups/{_S})",
        body_refiner="usage_limits",
        agent_ops="tightened",
        assistant="card",
        proposable=("botops",),
        admin_only=True,
    ),
    _p(
        "PATCH",
        r"limits",
        body_refiner="limits",
        agent_ops="confirm",
        assistant="card",
        proposable=("assistant", "botops"),
    ),
    _p("POST", r"limits/release", agent_ops="do"),
    _p("POST", r"subscriptions/refresh", support_cap="app", assistant="card"),
    _p("DELETE", rf"model-subscriptions/{_S}", agent_ops="do", assistant="person"),
    _p(None, r"runner-model-subscription-refresh", assistant="person"),
    _p("POST", r"bots", agent_ops="do", proposable=("assistant", "botops"), lifecycle=True),
    _p("POST", r"bots/register", agent_ops="do"),
    # A bot's owner-confirmed mail setup (backend/modules/channels/mail/mail_setup.py): Agent Ops prepares or revokes one
    # for a person; only the person confirms or declines it (task_asks.own_click). Tico support does none of them.
    _p("POST", rf"bots/{_S}/mail-setups", support_cap="none", agent_ops="do", assistant="person"),
    _p("POST", rf"mail-setups/{_S}/(?:confirm|decline)", support_cap="none", assistant="person"),
    _p("POST", rf"mail-setups/{_S}/revoke", support_cap="none", agent_ops="do", assistant="person"),
    # An owner's standing mandate for those setups (mail_mandate.py): Agent Ops drafts it for a person; only the
    # person's own signed-in click signs, declines or revokes it here (a typed yes signs on the message routes).
    _p("POST", rf"bots/{_S}/mail-mandates", support_cap="none", agent_ops="do", assistant="person"),
    _p("POST", rf"mail-mandates/{_S}/(?:sign|decline|revoke)", support_cap="none", assistant="person"),
    _p("POST", rf"bots/{_S}/model", support_cap="app", agent_ops="do"),
    _p("POST", rf"bots/{_S}/fallback", support_cap="app", agent_ops="do"),
    _p("POST", rf"bots/{_S}/task-model", support_cap="app"),
    _p("POST", rf"bots/{_S}/compact-at", support_cap="app"),
    _p("POST", rf"bots/{_S}/(?:definition|updates|goals)", agent_ops="do", proposable=("assistant", "botops")),
    _p("POST", rf"bots/{_S}/(?:assignment|placement)", agent_ops="do", proposable=("assistant", "botops")),
    _p(
        "POST",
        rf"bots/{_S}/(?:place|go-live|transitions|control|onboarded|quarantine/clear|limit/retry)",
        agent_ops="do",
    ),
    _p("POST", rf"bots/{_S}/tools", agent_ops="do", tools_owner=True),
    _p("POST", rf"bots/{_S}/tools/{_S}/(?:delete|update)", agent_ops="do", tools_owner=True),
    _p("DELETE", rf"bots/{_S}/tools/{_S}", agent_ops="do", tools_owner=True),
    _p("POST", rf"bots/{_S}/(?:copy|copies|branches|skills/copy)", agent_ops="do"),
    _p("POST", rf"bots/{_S}/repository-read-token", support_cap="none", agent_ops="do"),
    _p("POST", rf"bots/{_S}/restore", agent_ops="do", lifecycle=True),
    _p("POST", rf"bots/{_S}/archive", agent_ops="confirm", proposable=("assistant", "botops"), lifecycle=True),
    _p("POST", rf"bots/{_S}/(?:owners|co-owners)", agent_ops="confirm", proposable=("assistant", "botops")),
    _p("POST", rf"bots/{_S}/access", agent_ops="confirm"),
    _p("PUT", rf"bots/{_S}/access", agent_ops="confirm"),
    _p("POST", rf"bots/{_S}/agent-credential(?:/revoke)?", support_cap="none", agent_ops="do", assistant="person"),
    _p(None, rf"bots/{_S}/agent-credential(?:/revoke)?", support_cap="none", assistant="person"),
    _p("POST", rf"bots/{_S}/app-view", assistant="person"),
    _p("POST", rf"bots/{_S}/budget", assistant="card", proposable=("botops",)),
    _p("POST", rf"bots/{_S}/cloud-machine(?:/replace)?", assistant="card", proposable=("botops",)),
    _p("PUT", rf"bots/{_S}/repositories", agent_ops="do"),
    _p("PUT", rf"bots/{_S}/github-repos", agent_ops="do"),
    _p("PUT", rf"bots/{_S}/subscriptions", agent_ops="do"),
    _p("PUT", rf"repositories/{_S}/{_S}", agent_ops="do"),
    _p("PUT", r"repositories/settings", agent_ops="do"),
    _p("POST", r"repositories/refresh", agent_ops="do"),
    _p("POST", r"github/repos", agent_ops="do"),
    _p("DELETE", rf"github/repos/{_S}/{_S}", agent_ops="do"),
    _p("POST", r"github/product-repos", proposable=("botops",)),
    _p("POST", r"github/app/disconnect", agent_ops="confirm", proposable=("botops",), admin_only=True),
    _p(None, r"github/app/replace-lost-key", assistant="person"),
    _p(None, r"github/token", support_cap="none", stores_secret=True),
    _p("POST", r"enrollments", support_cap="none", always_card=True, assistant="person", proposable=("botops",)),
    _p(None, r"enrollments", support_cap="none"),
    _p("POST", r"runners/enroll", assistant="person"),
    _p(None, r"runners/adopt", assistant="person"),
    _p("POST", r"agents/pairings/(?:approve|decline)", support_cap="none", agent_ops="do", assistant="person"),
    _p("POST", rf"computers/{_S}/inbox-only", agent_ops="do"),
    _p("POST", rf"computers/{_S}/restart", support_cap="app", agent_ops="do", proposable=("botops",)),
    _p("POST", rf"computers/{_S}/(?:screen|label|turns-at-once)", agent_ops="do"),
    _p("POST", rf"computers/{_S}/logins", support_read_refused=True, agent_ops="do", assistant="person"),
    _p("POST", rf"computers/{_S}/logins/{_S}/cancel", support_read_refused=True, agent_ops="do", assistant="person"),
    _p(
        "POST",
        rf"computers/{_S}/(?:member-bots|browser-host)",
        agent_ops="confirm",
        proposable=("botops",),
        admin_only=True,
    ),
    _p("POST", rf"computers/{_S}/revoke", agent_ops="confirm", proposable=("botops",)),
    _p(None, rf"attempts/{_S}/capture", support_read_refused=True),
    _p(None, r"runner-inbox-rewrites/(?:claim|complete)", support_cap="none", assistant="person"),
    _p(None, rf"runner-logins/{_S}/(?:report|subscription)", assistant="person"),
    _p("POST", r"cloud-machines/shared", assistant="card", proposable=("botops",)),
    _p("DELETE", r"cloud-machines/shared", assistant="card", proposable=("botops",)),
    _p("POST", r"cloud-machines/cluster", assistant="card", proposable=("botops",)),
    _p("POST", r"pools", assistant="card", proposable=("botops",)),
    _p("PATCH", rf"pools/{_S}", assistant="card", proposable=("botops",)),
    _p("DELETE", rf"pools/{_S}", assistant="card", proposable=("botops",)),
    _p("POST", rf"pools/{_S}/members", assistant="card", proposable=("botops",)),
    _p("DELETE", rf"pools/{_S}/members/{_S}", assistant="card", proposable=("botops",)),
    _p("PUT", r"cloud-machines/support", assistant="card", proposable=("botops",)),
    _p("POST", r"threads", agent_ops="threads"),
    _p("PATCH", rf"threads/{_S}", agent_ops="threads"),
    _p("POST", rf"threads/{_S}/(?:messages|messages/dry-run|read|read-all|members)", agent_ops="threads"),
    _p("DELETE", rf"threads/{_S}/members/{_S}", agent_ops="threads"),
    _p("PUT", rf"threads/{_S}/follow", agent_ops="threads"),
    _p("DELETE", rf"threads/{_S}/follow", agent_ops="threads"),
    _p("PUT", rf"threads/{_S}/pin", agent_ops="threads"),
    _p("DELETE", rf"threads/{_S}/pin", agent_ops="threads"),
    _p("PATCH", rf"messages/{_S}", agent_ops="threads"),
    _p("DELETE", rf"messages/{_S}", agent_ops="threads"),
    _p("POST", rf"threads/messages/{_S}/task", agent_ops="threads"),
    _p("PUT", rf"messages/{_S}/reactions/{_S}", agent_ops="threads"),
    _p("DELETE", rf"messages/{_S}/reactions/{_S}", agent_ops="threads"),
    _p("POST", r"threads/dm", agent_ops="threads"),
    _p("POST", rf"threads/{_S}/open-earlier", agent_ops="threads"),
    _p("POST", rf"uploads/threads/{_S}/messages", agent_ops="threads"),
    _p("POST", r"messages", body_refiner="messages", proposable=("assistant", "botops")),
    _p("POST", rf"chat/{_S}", agent_ops="do", proposable=("assistant", "botops")),
    _p("POST", r"notes", proposable=("assistant", "botops")),
    _p("POST", rf"threads/{_S}/calls", agent_ops="do"),
    _p("POST", rf"calls/{_S}/(?:join|token)", assistant="person"),
    _p("POST", rf"calls/{_S}/(?:end|leave|bots|action-items/retry)", agent_ops="do"),
    _p("DELETE", rf"calls/{_S}/bots/{_S}", agent_ops="do"),
    _p("POST", r"tasks", agent_ops="do", proposable=("assistant", "botops"), carried=True),
    _p("POST", r"tasks/dry-run", agent_ops="do", carried=True),
    _p("POST", rf"tasks/{_S}", agent_ops="do", proposable=("assistant", "botops"), carried=True),
    _p("POST", rf"tasks/{_S}/(?:comments|links)", agent_ops="do", proposable=("assistant", "botops"), carried=True),
    # Agent Ops uploads with its own rights. Confirm cards cannot carry this route's required multipart files.
    _p("POST", rf"uploads/tasks/{_S}/comments", agent_ops=None, assistant="run", support_cap="full"),
    _p("POST", rf"tasks/{_S}/(?:run-now|done|move|owner|snooze)", agent_ops="do", proposable=("assistant", "botops")),
    _p("POST", rf"tasks/{_S}/try-again", agent_ops="do"),
    _p("POST", rf"tasks/{_S}/unsnooze", proposable=("assistant", "botops")),
    _p("POST", rf"tasks/{_S}/worktrees(?:/attach)?", agent_ops="do"),
    _p("DELETE", rf"tasks/{_S}/links/{_S}", agent_ops="do", proposable=("botops",)),
    _p("POST", rf"tasks/{_S}/requesters", proposable=("botops",)),
    _p("POST", rf"tasks/{_S}/requesters/{_S}", proposable=("botops",)),
    _p("POST", rf"tasks/{_S}/requesters/{_S}/delete", proposable=("botops",)),
    _p("POST", r"docs", agent_ops="do", carried=True),
    _p("PATCH", rf"docs/{_S}", agent_ops="do", carried=True),
    _p("POST", rf"docs/{_S}/restore", agent_ops="do"),
    _p("PATCH", rf"pages/{_S}", agent_ops="do"),
    _p("POST", r"linked-docs", agent_ops="do", carried=True),
    _p("PATCH", rf"linked-docs/{_S}", agent_ops="do", carried=True),
    _p("PATCH", rf"files/{_S}", agent_ops="confirm", proposable=("assistant", "botops")),
    _p("POST", rf"files/{_S}/signings", proposable=("botops",)),
    _p("DELETE", rf"files/{_S}", agent_ops="confirm", proposable=("botops",), owner_only=True),
    _p("POST", r"tags", agent_ops="do"),
    _p("POST", rf"tags/{_S}(?:/instances)?", agent_ops="do"),
    _p("POST", r"automations", body_refiner="automations", agent_ops="do", proposable=("botops",)),
    _p("PATCH", rf"automations/{_S}", body_refiner="automations", agent_ops="do", proposable=("botops",)),
    _p("POST", rf"automations/{_S}/run", body_refiner="automations", agent_ops="do"),
    _p("POST", rf"automations/{_S}/held", body_refiner="automations", proposable=("assistant",)),
    _p("POST", rf"automations/{_S}/versions/{_S}/restore", body_refiner="automations", agent_ops="do"),
    _p("DELETE", rf"automations/{_S}/versions/{_S}", agent_ops="do"),
    _p("DELETE", rf"automations/{_S}", body_refiner="automations", agent_ops="confirm", proposable=("botops",)),
    _p("POST", rf"automations/{_S}/delete", body_refiner="automations", agent_ops="confirm", proposable=("botops",)),
    _p("POST", r"triggers", agent_ops="do", assistant="person"),
    _p("POST", rf"triggers/{_S}", agent_ops="do"),
    _p("POST", rf"triggers/{_S}/signing", agent_ops="do", assistant="person"),
    _p(None, rf"triggers/{_S}/signing", assistant="person"),
    _p("POST", rf"triggers/{_S}/rotate", agent_ops="do", assistant="person"),
    _p("POST", rf"triggers/{_S}/(?:recover|delete)", agent_ops="do"),
    _p("POST", rf"triggers/{_S}/deliveries/.+/replay", agent_ops="do"),
    _p("POST", rf"triggers/{_S}/relay(?:/rotate)?", agent_ops="do", assistant="person"),
    _p("POST", rf"triggers/{_S}/relay/(?:wake|delete)", agent_ops="do"),
    _p("POST", r"webhooks", assistant="person"),
    _p("POST", rf"webhooks/{_S}/update", body_refiner="webhooks_update", proposable=("assistant", "botops")),
    _p(None, rf"webhooks/{_S}/rotate", assistant="person"),
    _p(
        "POST",
        rf"webhooks/{_S}/(?:send|example|replay|recover|enable|resume)",
        assistant="card",
        proposable=("assistant",),
    ),
    _p("POST", rf"webhooks/{_S}/sends/{_S}/retry", assistant="card", proposable=("assistant",)),
    _p(None, r"hooks/wake-url", assistant="person"),
    _p("POST", rf"listening/sources/{_S}/address", assistant="person"),
    _p("POST", rf"rule-holds/{_S}/withdraw", agent_ops="do"),
    _p("PATCH", r"release-schedule", agent_ops="do"),
    _p("POST", r"release/now", agent_ops="do"),
    _p("PUT", r"screening", agent_ops="do"),
    _p("POST", r"screening/test", agent_ops="do"),
    _p("PUT", rf"system-routines/{_S}", agent_ops="do"),
    _p("POST", rf"system-routines/{_S}/run", agent_ops="do"),
    _p("POST", r"general-manager/turn-(?:on|off)", agent_ops="do"),
    _p("POST", r"goals", agent_ops="do", carried=True),
    _p("POST", rf"goals/{_S}", agent_ops="do", carried=True),
    _p("POST", rf"goals/{_S}/(?:status|checkins)", agent_ops="do", carried=True),
    _p("POST", rf"goals/{_S}/status/auto", agent_ops="do"),
    _p("POST", r"goals/refresh", agent_ops="do"),
    _p("POST", rf"goals/read-back/{_S}/save", proposable=("assistant", "botops")),
    _p("POST", r"proposals", agent_ops="do"),
    _p("POST", rf"proposals/{_S}/decide", agent_ops="confirm", proposable=("botops",)),
    _p("POST", r"seats/batch", proposable=("assistant", "botops")),
    _p(
        "PUT",
        r"letters/settings",
        agent_ops="confirm",
        assistant="person",
        proposable=("assistant", "botops"),
        admin_only=True,
    ),
    _p(
        "PUT",
        rf"letters/outboxes/company/grants/(?:bot|person)/{_S}",
        agent_ops="confirm",
        assistant="person",
        proposable=("assistant", "botops"),
        admin_only=True,
    ),
    _p(
        "DELETE",
        rf"letters/outboxes/company/grants/(?:bot|person)/{_S}",
        agent_ops="confirm",
        assistant="person",
        proposable=("assistant", "botops"),
        admin_only=True,
    ),
    _p(
        "PUT",
        rf"letters/bots/{_S}/settings",
        agent_ops="confirm",
        assistant="person",
        proposable=("assistant", "botops"),
    ),
    _p(None, rf"letters/(?:settings|outboxes/{_S}/grants/{_S}/{_S}|bots/{_S}/settings)", assistant="person"),
    _p(
        "PUT",
        rf"postal/addresses/{_S}/grants/(?:bot|person)/{_S}",
        agent_ops="confirm",
        assistant="person",
        proposable=("botops",),
    ),
    _p(
        "DELETE",
        rf"postal/addresses/{_S}/grants/(?:bot|person)/{_S}",
        agent_ops="confirm",
        assistant="person",
        proposable=("botops",),
    ),
    _p("PUT", r"postal/settings", agent_ops="confirm", proposable=("botops",)),
    _p("POST", r"postal/orders", assistant="card", proposable=("botops",)),
    _p("PATCH", rf"inboxes/{_S}", agent_ops="do"),
    _p("POST", r"inbound/company-connection", assistant="person"),
    _p("PUT", rf"inbound/inboxes/{_S}/audience", agent_ops="do", proposable=("botops",)),
    _p("POST", rf"inbound/inboxes/{_S}/release", proposable=("botops",)),
    _p("POST", rf"inbound/phone-requests(?:/{_S}/accept)?", proposable=("botops",)),
    _p("POST", r"slack/channels", agent_ops="do"),
    _p("POST", r"slack/channels/remove", agent_ops="do"),
    _p("POST", r"slack/links", agent_ops="do"),
    _p("DELETE", rf"slack/links/{_S}", agent_ops="do"),
    _p("POST", rf"slack/links/{_S}/resume", agent_ops="do"),
    _p("POST", r"slack/disconnect", agent_ops="confirm", proposable=("botops",), admin_only=True),
    _p("POST", r"slack/(?:posts|dms)", assistant="card"),
    _p(None, r"slack/tokens", stores_secret=True),
    _p("PUT", r"directory", agent_ops="confirm", assistant="person", proposable=("botops",), admin_only=True),
    _p(
        "POST",
        r"directory/(?:sync|preview)",
        agent_ops="confirm",
        assistant="person",
        proposable=("botops",),
        admin_only=True,
    ),
    _p(
        "POST",
        r"directory/scim-token",
        support_cap="none",
        agent_ops="person_only",
        assistant="person",
        person_only_reason="The owner makes a SCIM token in Settings > People",
    ),
    _p(None, r"directory/scim-token", support_cap="none", assistant="person"),
    _p(None, r"mail/google/connect", assistant="person"),
    _p("POST", r"social/connect", assistant="person"),
    _p("DELETE", rf"social/accounts/{_S}", assistant="person"),
    _p("DELETE", rf"social/posts/{_S}", assistant="person"),
    _p("PUT", rf"social/posts/{_S}", assistant="person"),
    _p("PUT", r"social/queue/slots", assistant="person"),
    _p(None, r"google/oauth-client", assistant="person"),
    _p(None, r"google/permissions", assistant="person"),
    _p("POST", rf"meetings/{_S}/delete", agent_ops="do"),
    _p("POST", r"meetings/granola/sync", agent_ops="do"),
    _p("POST", rf"meetings/{_S}/review", agent_ops="do"),
    _p("POST", r"meetings/review", agent_ops="do"),
    _p("POST", r"meetings/settings", agent_ops="do"),
    _p(None, rf"meeting-importers/{_S}", stores_secret=True),
    _p("POST", r"health/bot-access/dismiss", agent_ops="do"),
    _p("POST", r"assistant/batch", proposable=("assistant", "botops")),
    _p("POST", r"assistant/live", assistant="person", support_cap="none"),
    _p("POST", r"assistant/turn-on", assistant="person", proposable=("botops",)),
    _p("POST", "assistant/live", assistant="person"),
    _p("POST", rf"assistant/actions/{_S}/reconcile", assistant="person"),
    _p("POST", r"support/tickets", agent_ops="confirm", proposable=("botops",)),
    _p("POST", r"system/update", agent_ops="do", always_card=True, proposable=("botops",), admin_only=True),
    _p("POST", r"system/update/check", agent_ops="do"),
    _p("PUT", r"system/suggestions", body_refiner="system_suggestions"),
    _p("POST", r"system/usage-count/reset", proposable=("botops",)),
    _p("PUT", r"system/storage", assistant="person"),
    _p("DELETE", r"system/storage", assistant="person", proposable=("botops",), person_tap=TAP_AT_ONCE),
    _p("POST", r"system/storage/move", assistant="person", proposable=("botops",)),
    _p("DELETE", r"company/server-connection", assistant="person", proposable=("botops",), person_tap=TAP_AT_ONCE),
    _p("POST", r"sleep", agent_ops="do"),
    _p("POST", r"settings/turn-budgets", agent_ops="do"),
    _p("POST", r"settings/turn-levels", proposable=("botops",)),
    _p("POST", rf"settings/history/{_S}/undo", agent_ops="do"),
    _p("PUT", r"settings/mcp-analytics", assistant="person"),
    _p("PUT", r"settings/tool-listing", assistant="person"),
    _p(None, r"push/subscriptions", assistant="person"),
    # A send, a spend, a stop or a wider audience: never on an Assistant turn's own say-so. The Assistant has no card
    # to propose for any of them (not proposable, not in the settings catalogue), so the person does them themselves.
    _p("POST", rf"cloud-agents/{_S}/add", assistant="person"),
    _p("POST", r"company/(?:pause|resume)", assistant="person"),
    _p("PUT", r"finance/bills-address", assistant="person"),
    _p("POST", rf"finance/books/{_S}/disconnect", assistant="person"),
    _p("POST", r"finance/turn-off/(?:acknowledge|freeze-cards)", assistant="person"),
    # Finance's own approval engine (`finance.act`) gates most kinds; the two with a person-only route of their own
    # (`PUT finance/bills-address`, `POST finance/books/{id}/disconnect`) stay person-only through this one too, and a
    # direct bank payment (`payment_create` with `mode == "direct"`) needs a Confirm card.
    _p("POST", r"finance/actions", body_refiner="finance_actions", proposable=("assistant",)),
    _p("POST", rf"hosted-servers/{_S}/start", assistant="person"),
    _p("POST", rf"letters/{_S}/send", assistant="person"),
    _p("POST", rf"pages/{_S}/(?:convert|share)", assistant="person"),
    _p("POST", rf"postal/items/{_S}/retry", assistant="person"),
    _p("POST", rf"service-keys/{_S}/revoke", assistant="person"),
    # Only the person, as themselves: the Vision, letting Tico support in, and an outbound send's OK and policy.
    _p("POST", r"company", assistant="person"),
    _p("POST", r"support/access", assistant="person"),
    _p("PUT", r"outbound-actions/policy", assistant="person"),
    _p("POST", rf"outbound-actions/{_S}/(?:approve|confirm-sent|superseded)", assistant="person"),
    # A skill's text steers every bot that has it: its approval is an owner's or admin's own, never Tico support's.
    _p("POST", rf"skills/proposals/{_S}/approve", support_cap="none", assistant="person"),
)

# ---------------------------------------------------------------------------
# Fail-closed subtree security denials (evaluated by Support/Assistant/Agent Ops): every route under these prefixes,
# including ones added later, takes the denial.
# ---------------------------------------------------------------------------
SECURITY_PREFIX_DENIALS: tuple[RoutePolicy, ...] = (
    _p(None, r"support/access(?:/.*)?", support_cap="none"),
    _p(None, r"oauth(?:/.*)?", support_cap="none", assistant="person"),
    _p(None, r"mcp/oauth.*", support_cap="none"),
    _p(None, r"access/tokens(?:/.*)?", support_cap="none"),
    _p(None, r"access/owner(?:/.*)?", support_cap="none", assistant="person", owner_only=True),
    _p(None, r"me/tokens(?:/.*)?", support_cap="none"),
    _p(None, r"service-keys(?:/.*)?", support_cap="none"),
    _p(None, rf"api-tools(?:/{_S}(?:/(?:keys|paste|settings)(?:/.*)?)?)?", stores_secret=True),
    _p(None, rf"website-tools/{_S}/accounts/{_S}/browser(?:/.*)?", assistant="person"),
    _p(None, r"providers/openrouter", support_cap="none", assistant="person", stores_secret=True),
    _p(None, r"providers(?:/.*)?", stores_secret=True),
    _p(None, r"subscriptions(?:/.*)?", assistant="card"),
    _p(None, r"runner-subscription-refreshes(?:/.*)?", assistant="card"),
    _p(None, r"model-subscriptions(?:/.*)?", assistant="person"),
    _p(None, r"agents/pairings(?:/.*)?", support_cap="none", assistant="person"),
    _p(None, rf"computers/{_S}/logins(?:/.*)?", support_read_refused=True, assistant="person"),
    _p(None, rf"computers/{_S}/(?:shared-key|logouts(?:/.*)?|keys(?:/.*)?)", assistant="person"),
    _p(None, r"runner-claude-logins(?:/.*)?", assistant="person"),
    _p(None, r"runner-[a-z-]*credential[a-z-]*(?:/.*)?", support_cap="none", assistant="person"),
    _p(None, r"directory(?:/.*)?", assistant="person"),
    _p(None, r"google/workspace(?:/.*)?", assistant="person"),
    _p(None, r"finance/(?:connections|books/connect)(?:/.*)?", assistant="person"),
    _p(None, r"skills/devices(?:/.*)?", support_cap="none", assistant="person"),
)

SURFACE_POLICIES: tuple[RoutePolicy, ...] = ROUTE_POLICIES + SECURITY_PREFIX_DENIALS


# ---------------------------------------------------------------------------
# Path normalization & lookup helpers
# ---------------------------------------------------------------------------
# An inbox is an email address in its path (`inboxes/ana@acme.example`): the one `@` a route may carry.
_SHAPE = re.compile(r"/api/v2/(?:inboxes/[A-Za-z0-9_.+\-]+@[A-Za-z0-9.\-]+|[A-Za-z0-9_.:+\-/]+)")


def strict_path(path: Any) -> str | None:
    """The one full `/api/v2/...` path a proposal may name, or None: plain route characters only, no `//`, `..`, `%`,
    `\\` or trailing slash. What is stored and run is exactly this string."""
    path = str(path or "")
    if not _SHAPE.fullmatch(path) or "//" in path or ".." in path or "%" in path or "\\" in path or path.endswith("/"):
        return None
    if any(seg in ("", ".", "..") for seg in path[len(API) :].split("/")):
        return None  # a `.` segment is collapsed by the HTTP client: what runs must be what was checked
    return path


def normalize_path(path: Any) -> str | None:
    """`strict_path` of a path given with or without its `/api/v2/` prefix."""
    raw = str(path or "")
    if not raw.startswith(API):
        raw = API + raw.lstrip("/")
    return strict_path(raw)


def _matches(table: tuple[RoutePolicy, ...], method: str, path: str) -> list[RoutePolicy]:
    return [p for p in table if (p.method is None or p.method == method) and p.compiled.fullmatch(path)]


def matching_policies(method: Any, path: Any) -> list[RoutePolicy]:
    """All surface policies (`ROUTE_POLICIES` + `SECURITY_PREFIX_DENIALS`) matching `(method, path)`."""
    m = str(method or "").upper()
    norm = normalize_path(path)
    if not norm:
        return []
    return _matches(SURFACE_POLICIES, m, norm)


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
    return isinstance(body, dict) and any(body.get(name) is not None for name in team_rules.OWN_POWER_RULES)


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
    """Body refiner for `POST /api/v2/access/humans/{pid}`: role/admin edits stay person-only for Assistant."""
    fields = body if isinstance(body, dict) else {}
    if any(fields.get(k) is not None for k in ROLE_FIELDS):
        return "person"
    return None


# Finance action kinds whose dedicated routes are person-only on an Assistant turn.
FINANCE_PERSON_KINDS = ("bills_address_set", "books_disconnect")

# How a module's route reads a body, by refiner name, so a refiner reads it the same way: Core imports no module
# (scripts/landmines.py `core-imports-module`), so the module registers its reader (Finance: `FinanceActionRequest`,
# backend/modules/finance/registration.py). A reader raises ValueError (pydantic's ValidationError) on a body its route
# refuses.
BODY_READERS: dict[str, Callable[[dict[str, Any]], Any]] = {}


def register_body_reader(name: str, read: Callable[[dict[str, Any]], Any]) -> None:
    BODY_READERS[name] = read


def refine_webhooks_update(body: Any, stored_url: str | None = None) -> str | None:
    """Body refiner for `POST /api/v2/webhooks/{id}/update`: changing the URL needs a Confirm card for the Assistant;
    editing name, events or rate runs directly."""
    fields = body if isinstance(body, dict) else {}
    url = fields.get("url")
    if url is None:
        return None
    if stored_url is not None and url == stored_url:
        return None
    return "card"


def refine_finance_actions(body: Any) -> str | None:
    """Body refiner for `POST /api/v2/finance/actions`: a dry run is a read-only preview; a kind whose own route is
    person-only (`PUT finance/bills-address`, `POST finance/books/{id}/disconnect`) stays person-only here; a direct
    bank payment (`payment_create` with `mode == "direct"`) needs a Confirm card; every other kind is left to Finance's
    own approval engine. The body reads as the route reads it (a padded kind is trimmed, `"true"` is a dry run); a body
    the route would refuse, or no registered reader, still keeps a person-only kind person-only and a direct payment on
    a card."""
    fields = body if isinstance(body, dict) else {}
    read = BODY_READERS.get("finance_actions")
    try:
        if read is None:
            raise ValueError("Finance is not registered")
        parsed = read(fields)
    except ValueError:
        kind = str(fields.get("kind") or "").strip()
        if kind in FINANCE_PERSON_KINDS:
            return "person"
        payload = fields.get("payload")
        if kind == "payment_create" and isinstance(payload, dict) and payload.get("mode") == "direct":
            return "card"
        return None
    if parsed.dry_run:
        return "run"
    if parsed.kind in FINANCE_PERSON_KINDS:
        return "person"
    if parsed.kind == "payment_create" and parsed.payload.get("mode") == "direct":
        return "card"
    return None


BODY_REFINERS = {
    "access_rules": refine_access_rules,
    "messages": refine_messages,
    "usage_limits": refine_usage_limits,
    "limits": refine_limits,
    "system_suggestions": refine_system_suggestions,
    "access_humans": refine_access_humans,
    "webhooks_update": refine_webhooks_update,
    "finance_actions": refine_finance_actions,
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
    if m == "PUT" and norm == API + "access/rules":
        if clears_retired_rules(body):
            return "Only the owner clears a retired rule override in Settings" + DETAIL_PERSON_ONLY
        if isinstance(body, dict) and body.get(team_rules.PERSONAL_TOKEN_APPROVALS) is not None:
            return "Only the owner changes personal API approvals in Settings" + DETAIL_PERSON_ONLY
    for h in _matches(SURFACE_POLICIES, m, norm):
        if h.person_only_reason:
            return h.person_only_reason + DETAIL_PERSON_ONLY
    return ""


def person_tap_warning(method: Any, path: Any, body: Any = None) -> str:
    """The warning line when this write is one a person's own Assistant may put on a card that only their own tap, in
    their own signed-in session, runs (`person_tap`), or ''. A role change on a person is one only when it changes a
    role (`refine_access_humans`); every other edit of a person is the Assistant's usual card or run."""
    norm = normalize_path(path)
    m = str(method or "").upper()
    if not norm or m in ("GET", "HEAD", "OPTIONS"):
        return ""
    for h in _matches(ROUTE_POLICIES, m, norm):
        if not h.person_tap:
            continue
        if h.body_refiner == "access_humans" and refine_access_humans(_parse_json_body(body)) != "person":
            continue
        return h.person_tap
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
    canon = normalize_path(path)
    if not canon or m not in ("POST", "PUT", "PATCH", "DELETE"):
        return "person"
    parsed = _parse_json_body(body)
    fields = parsed if isinstance(parsed, dict) else {}
    hits = _matches(SURFACE_POLICIES, m, canon)
    if person_tap_warning(m, canon, fields):
        return "card"  # never run on the turn, even with "Assistant acts without asking" on: the person's own tap
    if any(h.assistant == "person" for h in hits):
        return "person"
    if any(h.body_refiner == "access_humans" for h in hits):
        refined = refine_access_humans(fields)
        if refined:
            return refined
    # "person" and "card" short-circuit; a dry run ("run") still takes the secret check below.
    if any(h.body_refiner == "finance_actions" for h in hits):
        refined = refine_finance_actions(fields)
        if refined in ("person", "card"):
            return refined
    if any(h.body_refiner == "webhooks_update" for h in hits):
        stored_url = None
        if store is not None and fields.get("url") is not None:
            m_hook = re.fullmatch(API + r"webhooks/([^/]+)/update", canon)
            if m_hook:
                with store.read() as c:
                    row = c.execute("SELECT url FROM webhooks WHERE id=?", (m_hook.group(1),)).fetchone()
                if row is not None:
                    stored_url = str(row["url"] or "")
        refined = refine_webhooks_update(fields, stored_url)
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
        if any(h.person_tap for h in _matches(ROUTE_POLICIES, m, norm)):
            return True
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
