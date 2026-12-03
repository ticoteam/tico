# pyright: strict
"""The outside trackers two-way issue sync (backend/issue_sync.py) pairs tasks with, one `Provider` each.

The engine, its tables and its API know nothing of any one tracker: everything that differs between trackers is here.
A provider says which typed links are its issues (`source`, `item_type`, backend/item_sources), whether a connection
is one sync may go through (`writable`: a company record integration with a shared read and write key, never a
person's or a bot's own key), the tenant a connection serves and the tenant a link is on (a Jira site; a Linear
workspace), the key a write goes with (whose grants decide who may consent), an issue's scope (a Jira project), and
what Tico can say about who reads an issue outside.

Jira is registered here. Another tracker registers its own Provider (`register`) from its adapter module, with no
change to the engine, its tables or its routes: a status map's `provider` and a pair's are the provider's `name`.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

Row = dict[str, Any]


def _as_typed(scope: str) -> str:
    return scope.strip()


def _no_connections(conn: Any) -> dict[str, str]:
    return {}


@dataclass(frozen=True)
class Provider:
    name: str  # the pair's and the status map's `provider`, and the typed link's `source`
    label: str  # how a person names it: "Jira"
    item_type: str  # the typed link's `item_type` that is an issue
    writable: Callable[[Any, str], bool]  # (conn, connection id): a record integration sync may write through
    tenant: Callable[[Any, str], str]  # (conn, connection id): the tenant it serves, '' for none
    tenant_of: Callable[[Row], str]  # (link): the tenant the link is on, '' for none
    write_key: Callable[[Any, str], Row | None]  # (conn, connection id): the shared key a write goes with
    scope: Callable[[str], str]  # (external id): the issue's scope inside its tenant, '' for none
    audience: str  # who reads an issue outside, in words: Tico cannot list them
    # Release close-out (backend/release_closeout.py) owns the status of the issue a task was filed for (its primary
    # link): such a pair syncs the title only.
    closeout: bool = False
    # (conn): {connection id: tenant} of every connection that could be one sync goes through (each still checked with
    # `writable`): what the status map screen offers. A provider that lists none is mapped by its id alone.
    connections: Callable[[Any], dict[str, str]] = _no_connections
    # (scope as a person typed it): the scope as a status map is saved and matched, so `eng` finds team ENG's issues.
    scope_name: Callable[[str], str] = _as_typed


_REGISTRY: dict[str, Provider] = {}


def register(provider: Provider) -> Provider:
    _REGISTRY[provider.name] = provider
    return provider


def get(name: str) -> Provider | None:
    return _REGISTRY.get(name)


def names() -> list[str]:
    return sorted(_REGISTRY)


def _jira() -> Any:
    from .item_sources import jira

    return jira


def _jira_key(conn: Any, connection_id: str) -> Row | None:
    found = _jira().key_of(conn, connection_id, write=True)
    return dict(found) if found is not None else None


JIRA = register(
    Provider(
        name="jira",
        label="Jira",
        item_type="issue",
        writable=lambda conn, connection_id: bool(_jira().writable(conn, connection_id)),
        tenant=lambda conn, connection_id: str(_jira().integrations(conn, connection_id).get(connection_id) or ""),
        tenant_of=lambda link: str(_jira().site(str(link.get("url") or "")) or ""),
        write_key=_jira_key,
        scope=lambda key: key.rpartition("-")[0],  # PROJ-123: PROJ
        audience="everyone who can see this issue's project on its site",
        closeout=True,
        connections=lambda conn: dict(_jira().integrations(conn)),
        scope_name=lambda scope: scope.strip().upper(),  # a project key is upper case; an id is digits
    )
)
