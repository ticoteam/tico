"""Account routes: onboarding, local sign-in, sign-out, the manifest, personal tokens, agent skill."""

import asyncio
import contextvars
import re
from typing import TYPE_CHECKING

from clients.agent_skill import WHO_NEEDS_ME
from fastapi import Request
from fastapi.responses import RedirectResponse, Response
from urllib.parse import urlparse
from . import api_routing, models as M, personal_tokens, setup_brief
from .auth import LOCAL_COOKIE, LOCAL_COOKIE_DAYS, LOCAL_SIGNIN_PATH, LOGOUT_PATH
from .observability import browser_config, staff_display_name
from .store import H, Problem, encode
from .api_contract import api_v2, error
from .deps import Injected

if TYPE_CHECKING:
    from .onboarding import Onboarding

# The web manifest: the app at / installs as one window, with the icons in backend/assets (backend/brand_icons.py).
MANIFEST = {
    "name": "Tico",
    "short_name": "Tico",
    "description": "Your AI assistant and team.",
    "start_url": "/",
    "scope": "/",
    "display": "standalone",
    "orientation": "any",
    # The dark page ground, as the page's own theme-color (web/index.html): opening the app does not flash another.
    "theme_color": "#0B0B0B",
    "background_color": "#0B0B0B",
    "icons": [
        {"src": "/assets/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
        {"src": "/assets/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
        {"src": "/assets/icon-maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
    ],
}


router = api_routing.router()


@router.get("/api/v2/templates")
def catalog(request: Request, deps: Injected):
    """The bot templates this company may pick from, named for this company. Every signed-in
    identity reads it: runners and bots build repositories from the same cards."""
    store = deps.store
    onboarding: Onboarding = request.app.state.onboarding
    with store.read() as c:
        return {"cards": onboarding.catalog(c)}


@router.get("/api/v2/setup")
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


@router.put("/api/v2/setup/tools")
def onboarding_tools(request: Request, body: M.SetupTools, deps: Injected):
    """Setup's "What tools do you use?" step: the names the owner gave, or Skip (backend/setup_tools.py)."""
    mutate = deps.mutate
    onboarding: Onboarding = request.app.state.onboarding
    who = request.state.identity
    onboarding.refuse_tool_keys(who, body)
    return mutate(request, body, lambda c: onboarding.name_tools(c, who, body))


@router.post("/api/v2/setup/brief")
# The brief's own cap (backend/setup_brief.py), with room for the {"brief": ...} around it.
@api_routing.guarded(body_limit=api_routing.BodyLimit(setup_brief.MAX_BYTES + 64))
def onboarding_brief(request: Request, body: M.SetupBrief, deps: Injected):
    """The onboarding brief this company is built from when setup completes (backend/setup_brief_apply.py): the owner
    only, once. The same brief again changes nothing; a different one, or any after setup is complete, is a 409."""
    mutate = deps.mutate
    onboarding: Onboarding = request.app.state.onboarding
    who = request.state.identity
    return mutate(request, body, lambda c: onboarding.give_brief(c, who, body.brief))


@router.post("/api/v2/setup/complete")
def onboarding_complete(request: Request, body: M.SetupComplete, deps: Injected):
    mutate = deps.mutate
    onboarding: Onboarding = request.app.state.onboarding
    who = request.state.identity
    return mutate(request, body, lambda c: onboarding.complete(c, who, hand_off=body.hand_off))


@router.get(LOCAL_SIGNIN_PATH)
@api_routing.guarded(public_auth="all")
def local_signin(deps: Injected, token: str = "", next: str = "/"):
    """Turn the local owner secret into a browser session. Loopback deployments only."""
    store = deps.store
    auth = deps.auth
    settings = deps.settings
    with store.read() as c:
        if not auth.local_owner(token):
            raise Problem("identity", "This local sign-in link is not valid", 401)
        auth.owner_identity(c)
    session_cookie = auth.mint_local_session(token)
    # Only a same-origin path is returned to: never an absolute or protocol-relative URL.
    target = next if re.fullmatch(r"/[^/\\\s][^\s\\]*", next or "") else "/"
    response = RedirectResponse(target, status_code=302)
    # Lax, not Strict: the printed link is followed from a terminal or another page, and Chrome then
    # withholds a Strict cookie from the redirected request, which would land on the sign-in wall.
    # Writes are guarded by the Origin check. No Domain, so it stays with the host it was set on.
    response.set_cookie(
        auth.local_cookie(),
        session_cookie,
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
@api_routing.guarded(public_auth="all")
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
        from .auth import cookies as parse_cookies

        auth.revoke_local_session(parse_cookies(request.headers))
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
    from .fast_json import JsonAnswer
    from .openapi_v2 import served

    answer = JsonAnswer(request.app, encode=served)
    answer.named = True  # it describes answers and names nobody
    return answer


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
async def me(request: Request, deps: Injected):
    store = deps.store
    auth = deps.auth
    from .mcp import caller_kind, tool_packs

    who = request.state.identity

    def _read():
        slug = None
        with store.read() as c:
            if who.role == "bot":  # the bot's label beside its id (the actor), for a client that shows it
                slug = (H.bot(c, H.actor_id(who.actor)) or {}).get("slug")
            packs = tool_packs(c, auth, who)
        return slug, packs

    pool = getattr(request.app.state, "auth_pool", None)
    if pool is not None:
        ctx = contextvars.copy_context()
        try:
            slug, packs = await asyncio.get_running_loop().run_in_executor(pool, ctx.run, _read)
        except RuntimeError:
            slug, packs = await asyncio.to_thread(_read)
    else:
        slug, packs = await asyncio.to_thread(_read)
    return {
        "actor": who.actor,
        "role": who.role,
        "email": who.email,
        "runner_id": who.runner_id,
        "run_id": who.attempt_id,
        "agent": who.agent,
        "kind": caller_kind(auth, who),
        **({"slug": slug} if slug else {}),
        "tool_packs": packs,
    }


def _own_person_session(who):
    """Only the person acting with their own credential."""
    if not who.is_person_self():
        raise Problem("person_only", "Only the person, signed in themselves, can change this setting", 403)


@session_router.get(
    "/api/v2/me/assistant",
    **api_v2(
        "Session",
        "getMyAssistantSettings",
        "The signed-in person's own Assistant settings",
        "MyAssistantSettings",
        responses={"403": error("person_only: only a person signed in themselves")},
    ),
)
def my_assistant_settings(request: Request, deps: Injected):
    who = request.state.identity
    deps.auth.domain(who)
    _own_person_session(who)
    with deps.store.read() as c:
        return _my_assistant(c, who.actor)


def _my_assistant(c, actor):
    from . import assistant, inbox_daily_tidy

    return {"ask_first": assistant.ask_first_for(c, actor), "inbox_tidy": inbox_daily_tidy.on_for(c, actor)}


@session_router.put(
    "/api/v2/me/assistant",
    **api_v2(
        "Session",
        "setMyAssistantSettings",
        "Update the signed-in person's own Assistant settings",
        "MyAssistantSettings",
        responses={"403": error("person_only: only a person signed in themselves")},
    ),
)
def set_my_assistant_settings(request: Request, body: M.MyAssistantSettingsUpdate, deps: Injected):
    from . import assistant

    who = request.state.identity
    deps.auth.domain(who)
    _own_person_session(who)
    if body.ask_first is None and body.inbox_tidy is None:
        raise Problem("validation", "Give ask_first, inbox_tidy or both", 422)

    def run(c):
        from . import inbox_daily_tidy

        if body.ask_first is not None:
            assistant.set_ask_first(c, who.actor, body.ask_first)
        if body.inbox_tidy is not None:
            inbox_daily_tidy.set_on(c, who.actor, body.inbox_tidy)
        return _my_assistant(c, who.actor)

    return deps.mutate(request, body, run)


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
