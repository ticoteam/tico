# pyright: strict
"""Binding a Linear connection to its workspace (backend/item_sources/linear.py `bind`), what two-way issue sync needs
before it reads or writes a Linear issue through it.

    POST /api/v2/issue-sync/linear/{connection_id}/binding   {service_account}   a credential administrator's act
"""

from typing import Any

from fastapi import Request

from . import api_routing
from .api_contract import api_v2
from .deps import Injected
from .item_sources import linear as LS
from .models import Contract


class LinearBinding(Contract):
    # The key acts as a person in Linear: bind it anyway, as a service account the administrator designates. A
    # workspace OAuth app (a token made with actor=app) needs no designation.
    service_account: bool = False


router = api_routing.router()


@router.post(
    "/api/v2/issue-sync/linear/{connection_id}/binding",
    **api_v2(
        "Tasks",
        "bindLinearWorkspace",
        "Bind a Linear record integration to the workspace its key acts in, after Tico asks Linear who the key is: a workspace OAuth app, or a key you designate as a service account (service_account). A person's own key is refused. Credential administrators only",
    ),
)
def bind_linear(request: Request, connection_id: str, body: LinearBinding, deps: Injected) -> Any:
    """Bind a Linear connection to its workspace."""
    vault: Any = request.app.state.vault
    binding = LS.bind(deps.store, vault, request.state.identity, connection_id, body.service_account)
    keep = ("tool_id", "organization_id", "url_key", "actor", "bound_by", "bound_at")
    return {"binding": {k: binding[k] for k in keep}}
