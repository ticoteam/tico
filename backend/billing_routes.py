"""Turn levels, billing, cloud access, hosted servers, and the access view."""

from collections.abc import Callable
from dataclasses import dataclass
from types import ModuleType
from typing import TYPE_CHECKING, Any

from . import api_routing
from . import access as Access
from . import models as M
from .api_contract import api_v2, error
from .deps import Injected, of
from .store import Problem
from fastapi import Request
from fastapi.responses import Response
from . import cloud_access
from . import company_billing
from . import gateway_connection
from . import invites
from . import outbound_lane
from . import team_rules
from .usage import own_bots as usage_bots
from . import views

if TYPE_CHECKING:
    from .credentials import Vault


@dataclass(frozen=True)
class Services:
    admin_only: Callable[..., Any]
    demo_billing: ModuleType


def wire(app: Any, *, admin_only: Callable[..., Any], demo_billing: ModuleType) -> None:
    """`demo_billing` is the demo's sample usage (backend/modules/demo/demo_billing.py), handed in by backend/app.py:
    Core does not import a module."""
    app.state.billing_routes_services = Services(admin_only=admin_only, demo_billing=demo_billing)


def _services(request: Request) -> Services:
    return request.app.state.billing_routes_services


# ------------------------------------------------------------------ billing (Settings > Billing)
def _billing_key(request, who, does="sees billing"):
    """The gateway key and Gateway URL Settings > Billing reads HQ with. Owners and admins only."""
    admin_only = _services(request).admin_only
    store = of(request).store
    settings = of(request).settings
    admin_only(who, does)
    vault: Vault = request.app.state.vault
    with store.read() as c:
        return gateway_connection.target(c, vault, settings)[:2]


router = api_routing.router()


@router.get('/api/v2/settings/turn-levels')
def turn_levels(request: Request, deps: Injected):
    store = deps.store
    admin_only = _services(request).admin_only
    admin_only(request.state.identity, 'sees company turn settings')
    from . import org_turns

    with store.read_transaction() as c:
        # Settings only shows levels and in_use; a fleet snapshot would classify every
        # queued bot on every computer for fields this page never renders.
        return org_turns.admission(c)


@router.post('/api/v2/settings/turn-levels')
def turn_levels_set(request: Request, body: M.TurnLevels, deps: Injected):
    auth = deps.auth
    mutate = deps.mutate
    settings = deps.settings
    admin_only = _services(request).admin_only
    from . import org_turns

    def permitted(c):
        auth.sync_access(c)
        who = request.state.identity
        # Rebuild human roles under the writer lock, including on an idempotent replay.
        current = auth.identity_for_actor(c, who.actor) if who.role in ('owner', 'human') and not who.support else who
        admin_only(current, 'changes company turn settings')

    return mutate(
        request,
        body,
        lambda c: org_turns.configure(c, request.state.identity.actor, body, settings),
        check=permitted,
    )


@router.get("/api/v2/billing")
@outbound_lane.on(outbound_lane.GATEWAY)
def billing_view(request: Request, deps: Injected, month: str = ""):
    """The company's balance and status, credits, usage by day and the month's statement, from Tico HQ; a Tico
    Cloud company's access (`cloud`) too, kept at once so the app and the page agree (backend/cloud_access.py)."""
    store = deps.store
    auth = deps.auth
    settings = deps.settings
    demo_billing = _services(request).demo_billing
    key_base = _billing_key(request, request.state.identity)
    if settings.demo:  # a sample from the demo's own usage (backend/modules/demo/demo_billing.py); HQ is not reached
        with store.read() as c:
            return demo_billing.read(c, usage_bots(c, auth, request.state.identity), month)
    answer = company_billing.read(*key_base, month)
    cloud_access.from_billing(store, answer)
    return answer


@router.get(
    "/api/v2/cloud-access",
    **api_v2(
        "Team",
        "getCloudAccess",
        "A Tico Cloud company's access: open, frozen or locked, why, and where to pay; any signed-in person",
        "CloudAccessView",
        description="What every page polls (the old app every minute while not open): null off Tico Cloud. It "
        "answers while the company is locked too, when every other route but sign-in, billing and Download all "
        "files answers 402 `locked` with the same object as `error.cloud`. Out of credit shows as frozen while "
        "Tico HQ has refused one of the company's machines for credit, whatever its company-wide word.",
        responses={"403": error("identity: people only; a bot or a computer is refused")},
    ),
)
def cloud_access_view(request: Request, deps: Injected):
    """A Tico Cloud company's access for every page: open, frozen or locked, why, and where to pay. Null off
    cloud. Open to every signed-in person, also while locked."""
    store = deps.store
    views.human_only(request.state.identity)
    with store.read() as c:
        return {"cloud": cloud_access.shown(c, cloud_access.current(store))}


@router.get("/api/v2/billing/usage")
@outbound_lane.on(outbound_lane.GATEWAY)
def billing_day(request: Request, deps: Injected, day: str = ""):
    """One day's usage by hour, from Tico HQ."""
    store = deps.store
    auth = deps.auth
    settings = deps.settings
    demo_billing = _services(request).demo_billing
    key_base = _billing_key(request, request.state.identity)
    if settings.demo:  # the same sample as the page's, hour by hour (backend/modules/demo/demo_billing.py)
        with store.read() as c:
            return demo_billing.day(c, usage_bots(c, auth, request.state.identity), day)
    return company_billing.day(*key_base, day)


@router.get("/api/v2/billing/statements/{month}.csv")
@outbound_lane.on(outbound_lane.GATEWAY)
def billing_statement_csv(request: Request, month: str, deps: Injected):
    """The month's statement as CSV, the same lines and numbers as on screen."""
    store = deps.store
    auth = deps.auth
    settings = deps.settings
    demo_billing = _services(request).demo_billing
    key_base = _billing_key(request, request.state.identity)
    if settings.demo:  # the same lines as the page's statement (backend/modules/demo/demo_billing.py)
        with store.read() as c:
            body = demo_billing.statement_csv(c, usage_bots(c, auth, request.state.identity), month)
    else:
        body = company_billing.statement_csv(*key_base, month)
    return Response(
        body,
        media_type="text/csv; charset=utf-8",
        headers={
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": 'attachment; filename="tico-statement-%s.csv"' % month,
        },
    )


# Settings > Computers: the company's hosted servers, and Start for a stopped one (HQ refuses while out of credit).
@router.get("/api/v2/hosted-servers")
@outbound_lane.on(outbound_lane.GATEWAY)
def hosted_servers(request: Request, deps: Injected):
    """The company's Tico server and bot computers HQ hosts, each on or stopped; `none` when HQ hosts nothing."""
    settings = deps.settings
    key_base = _billing_key(request, request.state.identity, "sees hosted servers")
    if settings.demo:  # the sample key goes nowhere: HQ hosts nothing the demo can show
        return {"state": "none"}
    return company_billing.servers(*key_base)


@router.post("/api/v2/hosted-servers/{server_id}/start")
@outbound_lane.on(outbound_lane.GATEWAY)
def hosted_server_start(request: Request, server_id: str, deps: Injected):
    """Start one stopped hosted server; `paused` with the add-credit words while the company is out of credit."""
    settings = deps.settings
    if settings.rehearsal:  # a copy of real data sends nothing: never a real server's power
        raise Problem("rehearsal", "Hosted servers can't be started from a rehearsal", 409)
    key_base = _billing_key(request, request.state.identity, "starts hosted servers")
    if settings.demo:  # the sample key goes nowhere: a demo never starts a real server
        raise Problem("demo", "Hosted servers can't be started from the demo", 409)
    return company_billing.start(*key_base, server_id)


@router.get("/api/v2/access")
def access_view(request: Request, deps: Injected):
    """Who can sign in, the roles, what members may do and the company domain. Owners and admins."""
    store = deps.store
    auth = deps.auth
    settings = deps.settings
    admin_only = _services(request).admin_only
    who = request.state.identity
    admin_only(who, "sees who can sign in")
    with store.read() as c:
        return {
            **Access.view(c, settings, views.roster(c), settings.proxy_kind, auth.owner_id(c)),
            "rules": team_rules.load(c),
            "company_rules": team_rules.company_rules(c),
            "retired_overrides": team_rules.retired_overrides(c),
            "you": auth.company_role(who),
            # When each person was last sent an invite (backend/invites.py), and whether this install's
            # sign-in could send one at all: only the built-in sign-in, through a Tico account issuer.
            "invites": {pid: sent["at"] for pid, sent in invites.sent(c).items()},
            "invite_email": invites.can_email(settings),
            # Whether the issuer also makes accounts with a generated password (Create password).
            "account_password": bool(invites.can_make(auth, settings)),
        }
