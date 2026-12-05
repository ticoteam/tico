# pyright: strict
"""Tools changes a built-in makes for the person who asked it: the Tools Owner and the Assistant act with that person's
rights, the way Agent Ops does (backend/agent_ops_act.py, app.py `delegated_identity`), so a request for access gets done
instead of bouncing back to the person.

The Tools page's own owner (backend/page_owners.py, the built-in Tools Owner unless someone moved the page) borrows the
asking person's rights on the routes below only: a person's own message to it in their chat, or a task they asked it
for, lends them as the same checks lend them to Agent Ops. Its writes are recorded as the person's, via `tools-owner`, with
the Tools Owner named on the delegation (`by`). The Assistant already writes as its person (via `assistant`), on the
person's cited words (`assistant.allowed`). A key the person gave is stored in the vault as them; neither ever reads a
stored value back or repeats one.

This module says which calls are lent and to whom; whether the change itself is allowed is the one rule every Tools
write follows (backend/tool_access.py `may_change_access`), with the person's rights and `via` as its inputs: the
built-in that acted is never given a key itself, and through the Tools Owner a person's own access stays their tap.
"""

import re
from typing import Any

from . import route_policy as route_policy_module
from .store import H as hub_helpers

# Untyped neighbours, typed as Any at the door (as backend/tool_settings.py does).
route_policy: Any = route_policy_module
H: Any = hub_helpers
API = "/api/v2/"

# The `via` the Tools Owner's writes for a person carry (every event and history row the request writes says so).
VIA = "tools-owner"
# Every `via` that means "a built-in acting with a person's rights": Agent Ops, and the Tools Owner on Tools changes.
DELEGATE_VIAS = ("botops", VIA)

# Derived from the single declarative route-policy table (backend/route_policy.py).
ROUTES: list[tuple[str, re.Pattern[str]]] = [
    (m, pat) for m, pat in route_policy.patterns_where(lambda p: p.tools_owner) if m is not None
]


def route(method: str, path: str) -> bool:
    """Whether this call is a Tools change a built-in makes for the person who asked it."""
    return bool(route_policy.tools_owner_route(method, path))


def tools_owner(c: Any) -> str | None:
    """The Tools page's own owner (`bot:<id>`), never the General Manager standing in, or None."""
    from . import page_owners

    owner: Any = page_owners.owner(c, "tools", fallback=False)
    return str(owner) if owner else None


def is_tools_owner(c: Any, actor: str) -> bool:
    return bool(actor) and str(actor).startswith("bot:") and tools_owner(c) == actor


def via_of(agent: str) -> str:
    """The `via` a write carries when `agent` (Agent Ops or the Tools Owner) makes it with a person's rights."""
    return "botops" if agent == "bot:" + H.FLEET_MAINTAINER else VIA


def name_of(c: Any, agent: str) -> str:
    """How a person reads the acting built-in: Agent Ops, or the Tools page owner's name."""
    if agent == "bot:" + H.FLEET_MAINTAINER:
        return "Agent Ops"
    bot: Any = H.bot(c, H.actor_id(agent)) or {}
    return str(bot.get("display_name") or bot.get("slug") or "the Tools Owner")
