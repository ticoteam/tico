"""Account routes: onboarding, local sign-in, sign-out, the manifest, personal tokens, agent skill."""

import re
import sqlite3
from contextlib import AbstractContextManager
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from clients.agent_skill import WHO_NEEDS_ME
from fastapi import Request
from fastapi.responses import RedirectResponse, Response
from urllib.parse import urlparse
from . import api_routing, invites, models as M, personal_tokens
from .auth import LOCAL_COOKIE, LOCAL_COOKIE_DAYS, LOCAL_SIGNIN_PATH, LOGOUT_PATH
from .observability import browser_config, staff_display_name
from .store import H, Problem, encode
from .api_contract import api_v2, error
from .deps import Injected

if TYPE_CHECKING:
    from .onboarding import Onboarding
    from .recruit import Recruiter

# The web manifest: the app at / installs as one window, with the icons in backend/assets (backend/brand_icons.py).
MANIFEST = {
    "name": "Tico",
    "short_name": "Tico",
    "description": "Your AI assistant and team.",
    "start_url": "/",
    "scope": "/",
    "display": "standalone",
    "orientation": "any",
    "theme_color": "#172221",
    "background_color": "#172221",
    "icons": [
        {"src": "/assets/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
        {"src": "/assets/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
        {"src": "/assets/icon-maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
    ],
}


@dataclass(frozen=True)
class Services:
    owner_only: Callable[..., Any]  # create_app's owner check: (who, what) raises unless the caller is the owner
    recruiter: "Recruiter"


def wire(app: Any, *, owner_only: Callable[..., Any], recruiter: "Recruiter") -> None:
    app.state.account_routes_services = Services(owner_only=owner_only, recruiter=recruiter)


def _services(request: Request) -> Services:
    return request.app.state.account_routes_services


router = api_routing.router()


@router.get("/api/v2/templates")
def catalog(request: Request, deps: Injected):
    """The bot templates this company may pick from, named for this company. Every signed-in
    identity reads it: runners and bots build repositories from the same cards."""
    store = deps.store
    onboarding: Onboarding = request.app.state.onboarding
    with store.read() as c:
        return {"cards": onboarding.catalog(c)}


@router.get(
    "/api/v2/strategy-bot",
    **api_v2(
        "Goals",
        "getStrategyBot",
        "The Strategy Owner's name, whether its regular checks run, how much it does (its level, with each level's sentence and who changed it when), and how many items it put in each person's Needs you today against its cap of 5 (everyone's for the owner, admins and the Strategy Owner; your own for anyone else)",
        "StrategyBotView",
    ),
)
def strategy_bot_settings(request: Request, deps: Injected):
    """The Strategy Owner's name, level and regular checks (backend/strategy_bot.py). How many items it put in each
    person's Needs you today is the owner's, an admin's and the Strategy Owner's to read; anyone else sees only their
    own count."""
    store = deps.store
    auth = deps.auth
    who = request.state.identity
    auth.domain(who)
    from . import strategy_bot

    with store.read() as c:
        value = strategy_bot.named(c, strategy_bot.view(c))
    if who.actor != "bot:" + strategy_bot.SLUG and auth.company_role(who) not in ("owner", "admin"):
        value["asked_today"] = {k: n for k, n in value["asked_today"].items() if k == who.actor}
    return value


@router.get("/api/v2/setup")
@router.get("/api/v2/onboarding", deprecated=True)  # rc.1 runners (catalog_job reads the record)
def onboarding_record(request: Request, deps: Injected):
    store = deps.store
    onboarding: Onboarding = request.app.state.onboarding
    who = request.state.identity
    onboarding.require_reader(who)
    with store.read() as c:
        return onboarding.view(c, who)


@router.put("/api/v2/setup")
def onboarding_save(request: Request, body: M.OnboardingDraft, deps: Injected):
    mutate = deps.mutate
    onboarding: Onboarding = request.app.state.onboarding
    who = request.state.identity
    return mutate(request, body, lambda c: onboarding.save(c, who, body))


@router.get("/api/v2/setup/groups")
def onboarding_departments(request: Request):
    """The org builder's departments and cards, and whether this install may ask Tico HQ for suggestions."""
    recruiter = _services(request).recruiter
    return recruiter.departments(request.state.identity)


@router.post("/api/v2/setup/recruit")
def onboarding_recruit(request: Request, body: M.Recruit):
    """Suggested bots for one department. A sync handler, so the call to Tico HQ runs off the event loop; it
    writes nothing, so it is not a `mutate`."""
    recruiter = _services(request).recruiter
    return recruiter.recruit(request.state.identity, body)


@router.post("/api/v2/setup/complete")
def onboarding_complete(request: Request, body: M.SetupComplete, deps: Injected):
    mutate = deps.mutate
    onboarding: Onboarding = request.app.state.onboarding
    who = request.state.identity
    return mutate(request, body, lambda c: onboarding.complete(c, who, hand_off=body.hand_off))


@router.post("/api/v2/setup/company/preview")
def onboarding_company_preview(request: Request, body: M.OnboardingCompanyFile, deps: Injected):
    store = deps.store
    onboarding: Onboarding = request.app.state.onboarding
    from . import company_import

    with store.read() as c:
        return company_import.preview(onboarding, c, request.state.identity, body.company_yaml)


@router.post("/api/v2/setup/company/import")
def onboarding_company_import(request: Request, body: M.OnboardingCompanyImport, deps: Injected):
    mutate = deps.mutate
    onboarding: Onboarding = request.app.state.onboarding
    from . import company_import

    return mutate(
        request,
        body,
        lambda c: company_import.apply(onboarding, c, request.state.identity, body.company_yaml, body.fingerprint),
    )


@router.post("/api/v2/setup/company/import-failure/dismiss")
def onboarding_company_import_failure_dismiss(request: Request, body: M.Empty, deps: Injected):
    """The owner leaves a kept setup-file failure they won't fix by importing (Health and setup)."""
    mutate = deps.mutate
    onboarding: Onboarding = request.app.state.onboarding
    from . import company_import

    return mutate(request, body, lambda c: company_import.dismiss(onboarding, c, request.state.identity))


@router.post("/api/v2/setup/company/people/{key}/invite")
def onboarding_company_invite(request: Request, key: str, body: M.OnboardingInvite, deps: Injected):
    """Invite one person the company file from setup names: they go on the roster with this email (the seats that
    waited with the owner now report to them), then Tico's own sign-in mail invites them (backend/invites.py).
    Added but not sent is a Problem the owner sees; Invite again sends again."""
    store = deps.store
    auth = deps.auth
    settings = deps.settings
    onboarding: Onboarding = request.app.state.onboarding
    owner_only = _services(request).owner_only
    from . import company_import

    who = request.state.identity
    owner_only(who, "invites the people from setup")
    invites.request_key(request)  # checked before anything is written, as `mutate` checks it
    bound = invites.replay(store, who, request, body)  # a bound key answers before the roster is touched
    if bound is not None:
        with cast("AbstractContextManager[sqlite3.Connection]", store.transaction()) as c:
            # A repeat records a send whose record was lost, unless the person has since been removed.
            if bound not in invites.sent(c) and c.execute("SELECT 1 FROM humans WHERE id=?", (bound,)).fetchone():
                invites.record(c, who.actor, bound)
            return onboarding.view(c, who)
    # Not `mutate`: the invite binding below is this request's record under the same key (one row per key).
    # add_invitee answers the same roster row again when the person is already added.
    row = cast(
        "dict[str, Any]", store.write(who, lambda c: company_import.add_invitee(onboarding, c, who, key, body.email))
    )
    sent = invites.once(store, auth, settings, who, request, body, row)
    with store.transaction() as c:  # not a second `mutate`: one request has one idempotency key
        if sent or row["id"] not in invites.sent(c):  # a repeat keeps the first send's time
            invites.record(c, who.actor, row["id"])
        return onboarding.view(c, who)


@router.get(LOCAL_SIGNIN_PATH)
def local_signin(deps: Injected, token: str = "", next: str = "/"):
    """Turn the local owner secret into a browser session. Loopback deployments only."""
    store = deps.store
    auth = deps.auth
    settings = deps.settings
    with store.read() as c:
        if not auth.local_owner(token):
            raise Problem("identity", "This local sign-in link is not valid", 401)
        auth.owner_identity(c)
    # Only a same-origin path is returned to: never an absolute or protocol-relative URL.
    target = next if re.fullmatch(r"/[^/\\\s][^\s\\]*", next or "") else "/"
    response = RedirectResponse(target, status_code=302)
    # Lax, not Strict: the printed link is followed from a terminal or another page, and Chrome then
    # withholds a Strict cookie from the redirected request, which would land on the sign-in wall.
    # Writes are guarded by the Origin check. No Domain, so it stays with the host it was set on.
    response.set_cookie(
        auth.local_cookie(),
        token,
        httponly=True,
        samesite="lax",
        path="/",
        max_age=LOCAL_COOKIE_DAYS * 86400,
        secure=settings.public_url.startswith("https://"),
    )
    response.headers["Cache-Control"] = "no-store"
    return response


# Sign-in's own routes come here, between the two routers: OIDC, the owner's link, the setup handoff and MCP's OAuth
# (create_app includes `router`, adds those, then `session_router`).
session_router = api_routing.router()


@session_router.get(
    LOGOUT_PATH,
    **api_v2(
        "Session",
        "signOut",
        "Sign out of the browser session: a redirect to where sign-in starts again",
        security=[],
        description="A browser navigation, not a fetch: it needs no sign-in (an expired session can still sign "
        "out). It ends the session at whichever sign-in fronts this server (built-in sign-in, or an identity "
        "proxy such as Cloudflare Access), clears its cookies and redirects.",
        responses={
            "200": None,
            "302": {
                "description": "Signed out: go to `Location` (this server's signed-out page, the proxy's own "
                "sign-out, or /)",
                "headers": {"Location": {"schema": {"type": "string"}}},
            },
        },
    ),
)
def logout(request: Request, deps: Injected):
    """End the browser session at whichever identity proxy fronts this server."""
    auth = deps.auth
    settings = deps.settings
    target, expire = auth.proxy.logout(request.headers) if auth.proxy else ("/", [])
    response = RedirectResponse(target, status_code=302)
    for name in expire:
        response.delete_cookie(
            name,
            path="/",
            secure=settings.public_url.startswith("https://") or not settings.loopback,
            httponly=True,
        )
    if not auth.proxy:
        response.delete_cookie(auth.local_cookie(), path="/")
        response.delete_cookie(LOCAL_COOKIE, path="/")
    return response


@session_router.get("/manifest.webmanifest")
def manifest(deps: Injected):
    """The installed app carries this environment's own name, not the product's."""
    settings = deps.settings
    data = {**MANIFEST}
    data.update(
        name=settings.app_name,
        short_name=settings.app_name,
        description=settings.app_name + ", " + settings.company_name + "'s AI COO and company hub.",
    )
    return Response(encode(data), media_type="application/manifest+json")


@session_router.get("/api/v2/openapi.json", **api_v2("Session", "getOpenApi", "This document"))
def contract(request: Request):
    """The stable v2 contract for a frontend (backend/openapi_v2.py); signed-in callers only."""
    from .openapi_v2 import spec

    return spec(request.app)


@session_router.get("/api/v2/observability")
def observability_config(request: Request, deps: Injected):
    store = deps.store
    settings = deps.settings
    who = request.state.identity
    if who.role not in ("human", "owner"):
        raise Problem("forbidden", "This endpoint is available only to people", 403)
    config = browser_config(settings, who.actor)
    if config.get("posthog_key"):
        with store.read() as c:
            name = staff_display_name(c, who)
        if name:
            config["person_display_name"] = name
    return config


@session_router.get("/api/v2/me", **api_v2("Session", "getMe", "The signed-in caller", "Me"))
def me(request: Request, deps: Injected):
    store = deps.store
    auth = deps.auth
    from .mcp import caller_kind, tool_profile

    who = request.state.identity
    slug = None
    profile = ""
    if who.role == "bot":  # the bot's label beside its id (the actor), for a client that shows it
        with store.read() as c:
            slug = (H.bot(c, H.actor_id(who.actor)) or {}).get("slug")
            profile = tool_profile(c, auth, who)
    return {
        "actor": who.actor,
        "role": who.role,
        "email": who.email,
        "runner_id": who.runner_id,
        "run_id": who.attempt_id,
        "agent": who.agent,
        "kind": caller_kind(auth, who),
        **({"slug": slug} if slug else {}),
        # The tool list this caller's MCP server offers: `developer` for a code bot, `feature` for a Feature Owner
        # (backend/mcp.py tool_profile).
        **({"tool_profile": profile} if profile else {}),
    }


# A person's own API tokens (backend/personal_tokens.py). Made only from a browser sign-in: a token is that
# person everywhere else and may list and revoke its person's tokens, but it cannot mint one.
@session_router.get(
    "/api/v2/me/tokens",
    **api_v2(
        "Session",
        "listMyTokens",
        "The caller's personal API tokens (never the secret)",
        "PersonalTokenList",
        responses={
            "403": error("forbidden: only a person has API tokens"),
        },
    ),
)
def my_tokens(request: Request, deps: Injected):
    store = deps.store
    auth = deps.auth
    with store.read() as c:
        who = request.state.identity
        # can_create: the team chart offers Connect only to someone who may make a token (personal_tokens.create)
        return {"tokens": personal_tokens.listing(c, who), "can_create": personal_tokens.can_create(c, auth, who)}


@session_router.post(
    "/api/v2/me/tokens",
    **api_v2(
        "Session",
        "createMyToken",
        "Mint a personal API token for server-to-server use (any person unless the owner limits it to admins; cookie sessions only)",
        "PersonalTokenCreated",
        responses={"403": error("forbidden: tokens are for the owner and admins here, or the caller is a token")},
    ),
)
def create_my_token(request: Request, body: M.PersonalTokenCreate, deps: Injected):
    auth = deps.auth
    mutate = deps.mutate
    return mutate(request, body, lambda c: personal_tokens.create(c, auth, request.state.identity, body))


@session_router.post(
    "/api/v2/me/tokens/{token_id}/revoke",
    **api_v2(
        "Session",
        "revokeMyToken",
        "Revoke a personal API token: your own; the owner and admins revoke anyone's",
        "PersonalTokenRevoked",
        responses={
            "404": error("not_found: no such token, or not the caller's to revoke"),
            "409": error("revoked: the token is already revoked"),
            "403": error("forbidden: only a person revokes API tokens"),
        },
    ),
)
def revoke_my_token(request: Request, token_id: str, body: M.Empty, deps: Injected):
    auth = deps.auth
    mutate = deps.mutate
    return mutate(request, body, lambda c: personal_tokens.revoke(c, auth, request.state.identity, token_id))


# Everyone's tokens, for the owner and the Admins; they revoke one with the route above.
@session_router.get("/api/v2/access/tokens")
def all_tokens(request: Request, deps: Injected):
    store = deps.store
    auth = deps.auth
    with store.read() as c:
        return {"tokens": personal_tokens.listing_all(c, auth, request.state.identity)}


# "Connect an agent" (ui/connect-agent.ts): the MCP address a person's own agent (Grok, Muse,
# Claude, ...) is given beside a personal token. It is the runner hostname, where a bearer is let
# through. When that is the one hostname and Cloudflare Access guards it, Access answers an
# outside agent with its login page unless /api/v2/mcp is bypassed, so the dialog says so
# (docs/connect-an-agent.md). The text is the MCP instructions too.
@session_router.get("/api/v2/agent-skill")
def agent_skill(request: Request, deps: Injected):
    settings = deps.settings
    if request.state.identity.role not in ("human", "owner"):
        raise Problem("forbidden", "This endpoint is available only to people", 403)
    from .mcp import PATH as MCP_PATH

    behind_access = (
        settings.proxy_kind == "cloudflare"
        and urlparse(settings.runner_url).hostname == urlparse(settings.public_url).hostname
    )
    return {"mcp_url": settings.runner_url + MCP_PATH, "text": WHO_NEEDS_ME, "access_bypass": behind_access}
