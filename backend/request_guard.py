"""The middleware every HTTP request passes before its route (`RequestGuard`), and the app's error answers (`install`).

In order, each step refusing or answering before the next:

1. A dot segment anywhere, and anything on the visual address but its visuals and health: 404 (`refuse_unsafe`).
2. A route that is its own credential, or has nothing to protect, answers at once (`public_answer`): one whose handler
   declares `api_routing.guarded(public_auth="all")`, and the few addresses `is_public_or_self_authed` matches by
   prefix or by the request itself. Its body, on a write, is read here first, bounded by its size limit.
3. Sign-in, and the gates on who signed in (`_Guard.authenticate_and_gate`): Tico Support, a bot's read-only view, fair
   share, a locked Cloud company, the Rules Owner, the census, and the request's context (H.VIA, H.BY_TOKEN, H.RUN,
   wake_rules.CAUSE). A route declared `public_auth="sign_in"` skips this step alone.
4. A write's gates (`_Guard.enforce_write_gates`): its origin, its size (`body_limit`, read off the route's
   `guarded(body_limit=...)`), a key in task text, a Confirm card's body, and what the person's Assistant may write.
5. A request a bot makes for a person (`_Guard.delegate`), the route, and the response's headers (`harden`).

The route is found here by its path and method (`matched_route`), before the router does: what a route declares holds
at its own path and methods alone, and a request to no route signs in and may send 2 MB like any other.
"""

import asyncio
import logging
import time
from dataclasses import dataclass, replace
import re
import sqlite3
from urllib.parse import urlencode

from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.routing import APIRoute
from starlette.convertors import FloatConvertor, IntegerConvertor, StringConvertor, UUIDConvertor
from starlette.datastructures import MutableHeaders
from starlette.requests import ClientDisconnect, Request
from starlette.routing import Match, Mount, Route as StarletteRoute, get_route_path

from . import (
    agents,
    api_routing,
    app_view,
    brand_icons,
    channel_hooks,
    cloud_access,
    comment_lend,
    counsel,
    cors,
    mcp,
    mcp_oauth,
    oidc,
)
from . import owner_link
from . import (
    route_policy,
    routine_principal,
    run_triggers,
    settings_catalog,
    setup_failures,
    team_rules,
    tools_delegation,
)
from . import task_text_keys, visuals, wake_rules, web_routes
from . import names as actor_names
from .auth import CURRENT_CONFIRMED_IDENTITY
from .downloads import PUBLIC_PATHS as DOWNLOAD_PATHS
from .github_app import CALLBACK_PATH as GITHUB_APP_CALLBACK_PATH
from .listening import PUSH_PATH as LISTENING_PUSH_PATH
from .mcp_connect import CALLBACK_PATH as MCP_SIGN_IN_PATH
from .observability import route as error_route
from .onboarding import AGENT_OPS
from .readiness import absolute as absolute_link
from .store import H, Problem
from .tool_proxy import PREFIX as TOOL_PROXY_PATH
from .triggers import PATH as TRIGGER_HOOK_PATH

# What any write may send without its route declaring more (api_routing.BodyLimit).
DEFAULT_BODY_LIMIT = 2_000_000
# Open writes past DEFAULT_BODY_LIMIT (a GitHub delivery may be 25 MB) share this many bytes held at once, counted as they
# arrive and until the request ends; past it the caller is told to come back (429, Retry-After). Forty 25 MB deliveries
# at once would otherwise hold 1 GB of a 2 GB server. GitHub does not resend a refused delivery by itself, so one within
# DEFAULT_BODY_LIMIT, as nearly all are, never counts and is never refused; nor does a caller hold room it has not sent.
LARGE_OPEN_BODY_BUDGET = 100 * 1024 * 1024
LARGE_OPEN_RETRY_AFTER = 30
OPEN_READ_SECONDS = 20  # the most any open write may take to arrive (GitHub gives up on a delivery after 10)
_large_open_held = 0  # bytes counted against the budget now (one event loop, so a plain count)
# The relay's authorization (backend/screen_relay.py), read here whole.
RELAY_AUTHORIZE_PATH = "/_tico/screen/v1/authorize"
RELAY_AUTHORIZE_BYTES = 16384
READS = ("GET", "HEAD", "OPTIONS")

# Bot text reaches the page as HTML; scripts run only from our own files (the web app's build), so a tag that slips
# through a renderer cannot run. The page carries no inline script, and any inline script is refused.
PAGE_POLICY = "script-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'self'"


def on_visual_host(settings, request):
    """Whether the request came to the visual address: its hostname in any port, a trailing dot dropped (check_origin
    keeps that hostname apart from the app's)."""
    host = visuals.hostname("//" + request.headers.get("host", "")).rstrip(".")
    return bool(settings.visual_origin) and host == visuals.hostname(settings.visual_origin)


_SINGLE_SEGMENT_CONVERTORS = (StringConvertor, IntegerConvertor, FloatConvertor, UUIDConvertor)
_STANDARD_ROUTE_MATCHES = (StarletteRoute.matches, APIRoute.matches)


@dataclass(frozen=True)
class _GuardedEntry:
    index: int
    route: object
    earlier: tuple[object, ...]
    static_checks: tuple[tuple[int, str], ...] = ()


@dataclass(frozen=True)
class _GuardedRouteIndex:
    routes_ref: object
    route_count: int
    guarded: tuple[object, ...]
    static_by_method: dict[tuple[str, str], _GuardedEntry]
    param_by_method_len: dict[tuple[str, int], tuple[_GuardedEntry, ...]]
    fallback_by_method: dict[str | None, tuple[_GuardedEntry, ...]]
    min_non_static_idx: dict[str, int]
    any_method_min_idx: int


def _is_standard_route(route):
    return isinstance(route, StarletteRoute) and type(route).matches in _STANDARD_ROUTE_MATCHES


def _is_pure_static_route(route):
    return (
        _is_standard_route(route)
        and not route.param_convertors
        and route.path_regex.pattern in (f"^{re.escape(route.path)}$", rf"^{re.escape(route.path)}\Z")
    )


def _route_prefix_segments(route):
    """(segments before any multi-segment `:path` parameter, whether the route has one)."""
    segments = route.path_format.split("/")
    wide = {name for name, conv in route.param_convertors.items() if not isinstance(conv, _SINGLE_SEGMENT_CONVERTORS)}
    if not wide:
        return segments, False
    for idx, seg in enumerate(segments):
        if any(f"{{{name}}}" in seg for name in wide):
            return segments[:idx], True
    return segments, True


def _routes_can_overlap(earlier, guarded):
    """True when `earlier` and `guarded` could both return Match.FULL for the same HTTP scope."""
    if _is_standard_route(earlier) and _is_standard_route(guarded):
        if earlier.methods and guarded.methods and earlier.methods.isdisjoint(guarded.methods):
            return False
    if _is_pure_static_route(guarded) and (
        _is_standard_route(earlier) or (isinstance(earlier, Mount) and type(earlier).matches is Mount.matches)
    ):
        return earlier.path_regex.match(guarded.path) is not None
    if _is_standard_route(earlier) and _is_standard_route(guarded):
        e_prefix, e_has_path = _route_prefix_segments(earlier)
        g_prefix, g_has_path = _route_prefix_segments(guarded)
        if not e_has_path and not g_has_path and len(e_prefix) != len(g_prefix):
            return False
        if e_has_path and not g_has_path and len(g_prefix) < len(e_prefix):
            return False
        if g_has_path and not e_has_path and len(e_prefix) < len(g_prefix):
            return False
        for a, b in zip(e_prefix, g_prefix, strict=False):
            if "{" not in a and "}" not in a and "{" not in b and "}" not in b and a != b:
                return False
        return True
    return True


def _build_guarded_index(routes):
    """Build an exact lookup index over `routes` so every HTTP request checks O(1) buckets instead of scanning every
    guarded route and every route before it."""
    guarded = []
    static_by_method = {}
    param_buckets = {}
    fallback_buckets = {}
    min_non_static_idx = {}
    any_method_min_idx = len(routes)
    for idx, route in enumerate(routes):
        if getattr(route, "guard", None) is None:
            continue
        guarded.append(route)
        earlier = tuple(e for e in routes[:idx] if _routes_can_overlap(e, route))
        if _is_pure_static_route(route) and route.methods:
            entry = _GuardedEntry(idx, route, earlier)
            for method in route.methods:
                static_by_method.setdefault((method, route.path), entry)
            continue
        if _is_standard_route(route) and route.methods:
            segs, has_path = _route_prefix_segments(route)
            if not has_path:
                checks = tuple((j, seg) for j, seg in enumerate(segs) if "{" not in seg and "}" not in seg)
                entry = _GuardedEntry(idx, route, earlier, checks)
                seg_count = len(segs)
                for method in route.methods:
                    param_buckets.setdefault((method, seg_count), []).append(entry)
                    if idx < min_non_static_idx.get(method, len(routes)):
                        min_non_static_idx[method] = idx
                continue
        entry = _GuardedEntry(idx, route, earlier)
        methods = getattr(route, "methods", None) if _is_standard_route(route) else None
        if methods:
            for method in methods:
                fallback_buckets.setdefault(method, []).append(entry)
                if idx < min_non_static_idx.get(method, len(routes)):
                    min_non_static_idx[method] = idx
        else:
            fallback_buckets.setdefault(None, []).append(entry)
            if idx < any_method_min_idx:
                any_method_min_idx = idx
    return _GuardedRouteIndex(
        routes_ref=routes,
        route_count=len(routes),
        guarded=tuple(guarded),
        static_by_method=static_by_method,
        param_by_method_len={k: tuple(v) for k, v in param_buckets.items()},
        fallback_by_method={k: tuple(v) for k, v in fallback_buckets.items()},
        min_non_static_idx=min_non_static_idx,
        any_method_min_idx=any_method_min_idx,
    )


def _guarded_index(app):
    """The app's guarded-route index, kept on the app and rebuilt when its route list changes."""
    routes = app.router.routes
    kept = getattr(app.state, "guarded_route_index", None)
    if kept is None or kept.routes_ref is not routes or kept.route_count != len(routes):
        kept = _build_guarded_index(routes)
        app.state.guarded_route_index = kept
    return kept


def _guarded_routes(app):
    """The app's routes whose handlers declare `api_routing.guarded`, in the app's order."""
    return _guarded_index(app).guarded


def matched_route(app, request):
    """The guarded route the router answers this request with (the first route matching its path and one of its
    methods), or None: an unguarded route, a route with another method, or no route at all. A guarded route that
    matches decides only when no route before it in the app matches too: the router takes the first."""
    index = _guarded_index(app)
    scope = request.scope
    # Python regex `$` matches before a trailing newline and non-HTTP scopes are outside the HTTP index.
    if scope.get("type") != "http" or (route_path := get_route_path(scope)).endswith("\n"):
        for route in index.guarded:
            if route.matches(scope)[0] is Match.FULL:
                first = _first_full_match(app.router.routes, route, scope)
                return first if getattr(first, "guard", None) is not None else None
        return None
    method = scope["method"]
    best = index.static_by_method.get((method, route_path))
    limit_idx = best.index if best is not None else index.route_count
    if min(index.min_non_static_idx.get(method, index.route_count), index.any_method_min_idx) < limit_idx:
        parts = route_path.split("/")
        for entry in index.param_by_method_len.get((method, len(parts)), ()):
            if entry.index >= limit_idx:
                break
            if all(parts[j] == seg for j, seg in entry.static_checks) and entry.route.matches(scope)[0] is Match.FULL:
                best = entry
                limit_idx = entry.index
                break
        for bucket in (index.fallback_by_method.get(method, ()), index.fallback_by_method.get(None, ())):
            for entry in bucket:
                if entry.index >= limit_idx:
                    break
                if entry.route.matches(scope)[0] is Match.FULL:
                    best = entry
                    limit_idx = entry.index
                    break
    if best is None:
        return None
    for earlier in best.earlier:
        if earlier.matches(scope)[0] is Match.FULL:
            return earlier if getattr(earlier, "guard", None) is not None else None
    return best.route


def _first_full_match(routes, candidate, scope):
    """The route the router reaches first for `scope`, given that `candidate` matches it: `candidate` itself, or an
    earlier route that matches as well; None when `candidate` is no longer one of the app's routes."""
    for route in routes:
        if route is candidate or route.matches(scope)[0] is Match.FULL:
            return route
    return None


def _declared(route):
    """What the matched route's handler declares (api_routing.Guard), or an empty one."""
    return getattr(route, "guard", None) or api_routing.Guard()


def refuse_unsafe(request, settings):
    """404 for a dot segment, and for anything on the visual address but its visuals and health."""
    # The sign-in exemptions below match on prefixes; a dot segment would carry one of
    # them onto the static files ("/download/../index.html").
    if any(part in (".", "..") for part in request.url.path.split("/")):
        raise Problem("not_found", "Not found", 404)
    # An author's page runs on the visual address with same-origin (visuals.PAGE_SANDBOX), so that host answers
    # its visuals and health alone: no sign-in, API, files or web app a page there could reach as its own.
    if on_visual_host(settings, request) and not (
        request.method in ("GET", "HEAD")
        and (request.url.path.startswith("/visuals/") or request.url.path == "/healthz")
    ):
        raise Problem("not_found", "Not found", 404)


def is_public_or_self_authed(request, settings, route):
    """Whether the request passes with no sign-in and none of the checks after it, to a route that checks its own
    credential or has nothing to protect: one declared `guarded(public_auth="all")` (sign-in pages, the team
    icon, the repository webhook, ...), or an address matched here by its prefix, its exact list or the request."""
    if _declared(route).public_auth == "all":
        return True
    path, method = request.url.path, request.method
    reads = method in ("GET", "HEAD")
    return bool(
        # An outside requester's withdrawal link (backend/task_publication.py withdraw): its token is the credential.
        (method == "DELETE" and cors.WITHDRAW_PATH.fullmatch(path))
        # A visual in a reply (backend/visuals.py): its signed token is the credential, and the app's cookies are
        # never read there. Its own headers stand: nothing below adds the app's framing or caching rules.
        or (path.startswith("/visuals/") and reads)
        # The diagram frame's page and scripts (backend/web_routes.py): the frame has no origin and sends no cookies,
        # and they are the build's own static files. Their route sets their headers.
        or (reads and web_routes.sandboxed(settings, path))
        # The desktop app's installer for each system (backend/downloads.py): a link a visitor follows before they
        # have a session, and an installer is nothing to protect. Only the systems it names: any other name signs in.
        or (path in DOWNLOAD_PATHS and method == "GET")
        # A webhook trigger's address carries its own secret (backend/triggers.py).
        or (path.startswith(TRIGGER_HOOK_PATH) and method == "POST")
        # A listening's push address carries its own token (backend/listening.py).
        or (path.startswith(LISTENING_PUSH_PATH) and method == "POST")
        # A proxied tool call (backend/tool_proxy.py) carries its own signed token where the vendor's key goes, and
        # no Tico identity: the route refuses anything not signed for that tool and a live run.
        or path.startswith(TOOL_PROXY_PATH)
        # An agent signing in to the MCP server over OAuth (backend/mcp_oauth.py): the metadata it reads first, and
        # the registration, token and revocation endpoints, which carry their own codes and secrets.
        or (
            path.startswith(("/api/v2/oauth/", "/.well-known/oauth-", "/.well-known/openid-configuration/"))
            and (method == "GET" or path.endswith(("/register", "/token", "/revoke")))
        )
        # SCIM carries its own bearer token, which an identity provider holds (backend/scim.py).
        or path.startswith("/scim/v2/")
        # A person's skills helper with no token yet (backend/skill_devices.py): it asks for a code and polls for its
        # token with its own secret. The person's approval is the signed-in step.
        or _skill_device(request)
    )


def _skill_device(request):
    from . import skill_devices

    return skill_devices.public(request)


async def _read_bounded(request, limit, refusal, hold=None):
    """Read the whole body here, refused with 413 past `limit` bytes; the route reads it again from the buffer.
    `hold(request, total)` is told the bytes read so far, before each piece is kept."""
    chunks, total = [], 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            raise Problem("too_large", refusal, 413)
        if hold:
            hold(request, total)
        chunks.append(chunk)
    request._body = b"".join(chunks)


async def _read_public_body(request, settings, route):
    """An open write's body, read whole here: past its route's `guarded(body_limit=...)`, or DEFAULT_BODY_LIMIT,
    refused with 413 whether its Content-Length says so or the stream runs over."""
    size = request.headers.get("content-length", "0")
    if not size.isdigit():
        raise Problem("content_length", "Invalid Content-Length", 400)
    limit, _ = body_limit(request, settings, route)
    if int(size) > limit:
        raise Problem("too_large", "Request exceeds the upload limit", 413)
    # One sent slowly would hold its memory, and its share of the budget, for as long as it liked.
    try:
        async with asyncio.timeout(OPEN_READ_SECONDS):
            await _read_bounded(request, limit, "Request exceeds the upload limit", _hold_large_open_body)
    except TimeoutError:
        raise Problem("timeout", "The request body arrived too slowly", 408) from None


def _hold_large_open_body(request, total):
    """Count the `total` bytes a request has sent, once past DEFAULT_BODY_LIMIT, against LARGE_OPEN_BODY_BUDGET until it
    ends (`release_large_open_body`), or refuse it with 429 when they don't fit."""
    global _large_open_held
    if total <= DEFAULT_BODY_LIMIT:
        return
    more = total - getattr(request.state, "large_open_body", 0)
    if _large_open_held + more > LARGE_OPEN_BODY_BUDGET:
        raise Problem(
            "busy",
            "Too many large requests at once; retry shortly",
            429,
            True,
            extra={"retry_after": LARGE_OPEN_RETRY_AFTER},
        )
    _large_open_held += more
    request.state.large_open_body = total


def release_large_open_body(request):
    """Give back what the request counted against LARGE_OPEN_BODY_BUDGET, once."""
    global _large_open_held
    size = getattr(request.state, "large_open_body", 0)
    if size:
        _large_open_held -= size
        request.state.large_open_body = 0


def as_is(answer):
    """The route's answer, its headers as it set them."""


def brand_file(answer):
    brand_icons.harden(answer.headers, answer.status_code)


async def public_answer(request, settings, route):
    """For a request that passes with no sign-in and no other check of the guard, what is done to the route's own
    answer (`as_is`, or a brand file's headers); None for every other request."""
    path, method = request.url.path, request.method
    # Health passes by its path, whatever the method: the router answers it (405 for a write), never a sign-in.
    if path == "/healthz":
        return as_is
    if path == RELAY_AUTHORIZE_PATH:
        from .screen_relay import private_request

        if not private_request(request, settings):
            raise Problem("forbidden", "Private relay key required", 403)
        await _read_bounded(request, RELAY_AUTHORIZE_BYTES, "Relay authorization exceeds its limit")
        return as_is
    # The server's icons (backend/brand_icons.py): the two root icons and the brand files a page links, and nothing
    # else under /assets/.
    if method in ("GET", "HEAD") and brand_icons.public(path):
        return brand_file
    if is_public_or_self_authed(request, settings, route):
        # Its body is read here, bounded, before a route that checks its own credential reads it again from the buffer:
        # no caller with no identity makes the server hold more than the route's limit. A proxied tool call streams
        # its own, bounded as it reads (backend/tool_proxy.py).
        if method not in READS and not path.startswith(TOOL_PROXY_PATH):
            await _read_public_body(request, settings, route)
        return as_is
    # Library > Apps > More > Email settings' setup command (backend/google_workspace.py): the script, and the key upload and its
    # keep check when they carry the command's code. Nothing else passes without a session. The body is read here,
    # bounded, the way the relay's is, and the route reads it again from the buffer.
    from . import google_workspace as workspace_setup

    if workspace_setup.exempt(request):
        await _read_bounded(request, workspace_setup.KEY_BYTES, "The setup upload exceeds its limit")
        return as_is
    return None


def body_limit(request, settings, route):
    """The most this write may send, in bytes, and whether its body streams to the route (each piece counted as the
    route reads it) rather than being read whole here. The route's `guarded(body_limit=...)` says, for its roles
    alone; any other write, and one to no route at all, may send DEFAULT_BODY_LIMIT."""
    declared = _declared(route).body_limit
    role = getattr(getattr(request.state, "identity", None), "role", None)
    if declared is None or declared.roles and role not in declared.roles:
        return DEFAULT_BODY_LIMIT, False
    streamed = bool(declared.streamed and declared.streamed(request))
    size = declared.size(request, settings) if callable(declared.size) else declared.size
    return size, streamed


def harden(request, response, settings):
    """The response's caching and framing headers, over what its route set."""
    # The page and its files (each sent with an ETag) may be kept by the browser and
    # revalidated: an unchanged file comes back as a 304, not in
    # full on every load (slow loads on a phone). A deploy writes new files, so the
    # ETag changes and the new page arrives at once. Icons and images under /assets/ are
    # fresh for an hour. Everything else, the API above all, is never stored. Nothing
    # is kept by the CDN.
    # A route may say its answer keeps (a person's photo, a week): that stands, for the
    # browser only. The org tree asked for 26 photos on every load, 813 KB in all.
    route_keeps = (
        request.url.path.startswith("/api/")
        and request.method == "GET"
        and response.status_code in (200, 302)
        and str(response.headers.get("cache-control", "")).startswith("private, max-age=")
    )
    file_bytes = (
        request.method in ("GET", "HEAD")
        and re.fullmatch(r"/api/v2/files/[^/]+(?:/(?:poster|thumb|versions/[0-9]+))?", request.url.path)
        and response.status_code in (200, 206, 302, 304, 416)
        and "cache-control" in response.headers
    )
    # A route's no-transform (file_delivery.serve, visuals._headers) survives the rewrite below.
    transform_off = "no-transform" in str(response.headers.get("cache-control", ""))
    if route_keeps or file_bytes:
        pass  # the route's own "private, max-age=…" stands
    elif (
        request.url.path.startswith(web_routes.ASSETS_PREFIX)
        and response.status_code in (200, 304)
        and response.headers.get("cache-control") == web_routes.IMMUTABLE
    ):
        pass  # a file of the web app's build is named by its content: kept for a year
    elif not request.url.path.startswith("/api") and "etag" in response.headers:
        response.headers["Cache-Control"] = (
            "private, max-age=3600" if request.url.path.startswith("/assets/") else "private, no-cache"
        )
    else:
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        response.headers["Pragma"] = "no-cache"
    if transform_off and "no-transform" not in response.headers["Cache-Control"]:
        response.headers["Cache-Control"] += ", no-transform"
    response.headers["CDN-Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "same-origin"
    # The page frames its own PDF previews, and nothing else frames it.
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    if "content-security-policy" not in response.headers:
        page = not request.url.path.startswith("/api") and response.headers.get("content-type", "").startswith(
            "text/html"
        )
        response.headers["Content-Security-Policy"] = PAGE_POLICY if page else "frame-ancestors 'self'"
    if settings.public_url.startswith("https://"):
        response.headers["Strict-Transport-Security"] = "max-age=31536000"
    return response


class _Held:
    """The request's context the guard set, each put back when the request ends, and its fair-share turn."""

    __slots__ = ("share", "via", "token", "delegation", "origin", "confirmed", "run", "cause")

    def __init__(self):
        self.share = self.via = self.token = self.delegation = self.origin = self.confirmed = self.run = None
        self.cause = None

    def reset(self):
        if self.via is not None:
            H.VIA.reset(self.via)
        if self.token is not None:
            H.BY_TOKEN.reset(self.token)
        if self.delegation is not None:
            H.DELEGATION.reset(self.delegation)
        if self.origin is not None:
            H.DELEGATION_ORIGIN.reset(self.origin)
        if self.confirmed is not None:
            CURRENT_CONFIRMED_IDENTITY.reset(self.confirmed)
        if self.run is not None:
            H.RUN.reset(self.run)
        if self.cause is not None:
            wake_rules.CAUSE.reset(self.cause)


def install(
    app,
    *,
    settings,
    store,
    auth,
    census,
    telemetry,
    recorder,
    act_for_requester,
    agent_ops_owns_task,
    confirm_for_carried,
    support_gate,
):
    """The app's error answers and the request guard. `support_gate(who, path, method)` is Tico Support's route gate
    (backend/modules/support/support_access.py `gate`), which backend/app.py passes in: Core imports no module.
    Answers what backend/app.py wires on: (assistant_direct, assistant_instruction, assistant_mod, assistant_valid,
    agent_ops_act, create_proposal)."""

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        # Field names and reasons are useful; invalid input can hold credentials and is never echoed.
        detail = "; ".join(".".join(str(part) for part in error["loc"]) + ": " + error["msg"] for error in exc.errors())
        return JSONResponse({"error": {"code": "validation", "detail": detail, "retryable": False}}, status_code=422)

    app.state.observability = telemetry
    app.state.census = census
    from .fair_share import FairShare

    app.state.fair_share = FairShare.from_settings(settings)

    def raw_who_may(c, request, acting):
        """The catalogue's who-may line for a setting's write its route refused this person (settings_catalog)."""
        return settings_catalog.raw_refusal(
            c,
            auth,
            acting,
            request.method,
            request.url.path,
            agent_ops_act.parse_body(getattr(request, "_body", b"")),
            settings.public_url,
        )

    @app.exception_handler(Problem)
    async def problem_handler(request, exc):
        if getattr(exc, "payload", None) is not None:
            # A refusal whose body is its own flat payload (task_caps.Capped: CONTRACT §1), not the usual error envelope.
            return JSONResponse(exc.payload, status_code=exc.status)
        if exc.status >= 500:
            telemetry.capture("request", exc, exc.status, route=error_route(request))
            request.state.telemetry_captured = True
        caller = getattr(request.state, "privacy_source", None)
        if (
            caller is not None
            and caller.actor == "bot:" + AGENT_OPS
            and exc.status == 403
            and not getattr(request.state, "write_preview", False)
        ):
            # A bot handed Agent Ops a person's request that lends nothing: the person gets a Confirm card, not a refusal.
            card = await asyncio.get_running_loop().run_in_executor(None, confirm_for_carried, request, exc)
            if card:
                return JSONResponse(card)
        if (
            caller is not None
            and caller.actor == "bot:" + AGENT_OPS
            and not caller.view  # a read-only view's refusal is its own, not one to relay to a person
            and exc.status in (403, 409)
            and "fix" not in getattr(exc, "extra", {})
        ):
            # Agent Ops relays a refusal to a person: what to click, and where (agent_ops_act.fix).
            def hint(acting):
                parts = request.url.path.split("/")
                with store.read() as c:
                    names = actor_names.lookup(
                        c,
                        [acting.actor]
                        + (
                            ["bot:" + (H.resolve_bot(c, parts[4]) or {}).get("id", parts[4])]
                            if parts[3:4] == ["bots"] and len(parts) > 4
                            else []
                        ),
                    )
                hint = agent_ops_act.fix(request.url.path, exc.code, exc.status, acting, names, settings.public_url)
                if (
                    hint
                    and hint["fix"].startswith(agent_ops_act.ROLE_FIX)
                    and exc.code == "forbidden"
                    and H.is_human(acting.actor)
                ):
                    # A setting's own route said no to a person it isn't theirs to change: rather than "ask an owner
                    # or admin", who may, as `tico settings` says it.
                    with store.read() as c:
                        hint = raw_who_may(c, request, acting) or hint
                return hint

            found = await asyncio.get_running_loop().run_in_executor(
                None, hint, getattr(request.state, "identity", None) or caller
            )
            if found:
                exc.extra = {**getattr(exc, "extra", {}), **found}
        acting = getattr(request.state, "identity", None)
        if (
            exc.status == 403
            and exc.code == "forbidden"
            and acting is not None
            and acting.via == "assistant"
            and H.is_human(acting.actor)
            and "fix" not in getattr(exc, "extra", {})
        ):
            # The person's Assistant wrote for them and the setting's route said no: who may, as `tico settings` says.
            def assistant_who_may():
                with store.read() as c:
                    return raw_who_may(c, request, acting)

            said = await asyncio.get_running_loop().run_in_executor(None, assistant_who_may)
            if said:
                exc.extra = {**getattr(exc, "extra", {}), **said}
        if getattr(exc, "extra", None) and str(exc.extra.get("link") or "").startswith("#/"):
            exc.extra = absolute_link(exc.extra, settings.public_url)
        if setup_failures.step(request.method, getattr(request.scope.get("route"), "path", "")):
            # A refused setup step leaves its category, status and ids on the server, and the answer carries the
            # row's reference (backend/setup_failures.py).
            ref = await asyncio.get_running_loop().run_in_executor(
                None, setup_failures.record, store, request, exc.code, exc.status, getattr(exc, "extra", None)
            )
            if ref:
                exc.extra = {**getattr(exc, "extra", {}), "ref": ref}
        if str(exc.code).startswith("task_"):
            # The engine's refusal, flat (docs/dev/pipelines-v3-cutover.md, "HTTP"): the rule, one line, what is
            # missing, the commands allowed next and the task's version.
            return JSONResponse(
                {"error": exc.code, "detail": exc.detail, "retryable": exc.retryable, **getattr(exc, "extra", {})},
                status_code=exc.status,
            )
        extra = getattr(exc, "extra", None) or {}
        headers = {"Retry-After": str(extra["retry_after"])} if exc.status == 429 and extra.get("retry_after") else None
        return JSONResponse(
            {
                "error": {
                    "code": exc.code,
                    "detail": exc.detail,
                    "retryable": exc.retryable,
                    **extra,
                }
            },
            status_code=exc.status,
            headers=headers,
        )

    @app.exception_handler(OverflowError)
    async def overflow_handler(request, exc):
        return JSONResponse(
            {"error": {"code": "validation", "detail": "Value out of range", "retryable": False}},
            status_code=422,
        )

    @app.exception_handler(UnicodeEncodeError)
    async def unicode_encode_handler(request, exc):
        if exc.reason == "surrogates not allowed":
            return JSONResponse(
                {
                    "error": {
                        "code": "validation",
                        "detail": "Text contains an invalid Unicode character",
                        "retryable": False,
                    }
                },
                status_code=422,
            )
        raise exc

    @app.exception_handler(sqlite3.OperationalError)
    async def storage_handler(request, exc):
        telemetry.capture("request", exc, 503, route=error_route(request))
        request.state.telemetry_captured = True
        # The write lock stayed taken past store.WRITE_WAIT: a load answer, not a fault. Clients retry with the same
        # Idempotency-Key (runner, clients/tico.py, ui/app/api.ts), so the write lands once.
        if "locked" in str(exc) or "busy" in str(exc):
            return JSONResponse(
                {"error": {"code": "busy", "detail": "Tico is busy; retry shortly", "retryable": True}},
                status_code=503,
                headers={"Retry-After": "2"},
            )
        # No SQL, database paths, or request bodies in client-facing diagnostics.
        return JSONResponse(
            {"error": {"code": "storage_unavailable", "detail": "Please retry shortly", "retryable": True}},
            status_code=503,
        )

    from .flight import Timing

    app.state.auth_pool = None  # the lifespan's own, while it runs; outside it sign-in uses the loop's default pool
    app.state.needs_lane = None  # the same for Needs you's builds (backend/needs_lane.py)
    app.state.local_tool_recorder = None  # the lifespan's single-thread recorder for X-Tico-Tool usage counts
    app.state.loops = None  # the running lifespan's periodic loops (backend/loops.py `Loops`)
    app.state.maintenance = None  # the running lifespan's Maintenance runs (backend/maintenance.py `Runs`)
    app.state.timing = Timing()
    app.state.timing.recorder = recorder
    app.state.flight = recorder

    from .assistant import write_allowed as assistant_writes, create_proposal
    from .assistant import valid_operation as assistant_valid
    from .assistant import instruction as assistant_instruction
    from . import assistant as assistant_mod
    from . import agent_ops_act

    def assistant_owns(task_id, actor, shared=False):
        """The task is the person's alone: theirs, no bot on it and none delegated. With `shared`, bots may be on it
        (a comment on it still goes to no other person)."""
        with store.read() as c:
            row = H.task(c, task_id)
            if not row:
                return False
            people = (row["owner_id"], row["requester_id"], H.task_origin(c, row))
            if shared:
                return all(a == actor or not str(a).startswith("human:") for a in people)
            if row["owner_id"] != actor:
                return False
            # Alone: no bot and no other person on it (a human requester is another person, who would see the comment).
            if any(str(a).startswith("bot:") or (str(a).startswith("human:") and a != actor) for a in people):
                return False
            return not c.execute(
                "SELECT 1 FROM task_delegations WHERE task_id=? AND expires_at>?", (task_id, H.now())
            ).fetchone()

    def assistant_to_bot(name):
        with store.read() as c:
            return str(H.resolve_actor(c, name) or "").startswith("bot:")

    def assistant_direct_status(actor=None):
        with store.read() as c:
            company = bool(team_rules.load(c)["delegated_bots_direct"])
            ask_first = bool(actor) and assistant_mod.ask_first_for(c, actor)
            return company and not ask_first, company and ask_first

    def assistant_direct(actor=None):
        return assistant_direct_status(actor)[0]

    def assistant_confirm_hint(person_ask_first=False):
        """What a write the person's Assistant may not make on its own is refused with (`confirm_required`)."""
        if person_ask_first:
            return (
                "The "
                + settings.assistant_name
                + " does not make this on its own because this person turned on “Ask before acting”. "
                "Propose it with `tico assistant propose` (or POST /api/v2/assistant/actions) and the person "
                "confirms a card in " + settings.app_name + "."
            )
        return (
            "The " + settings.assistant_name + " does not make this on its own: it sends outside the company or "
            "spends money, or the owner turned off “Assistant acts without asking”. Propose it with `tico assistant propose` (or POST /api/v2/assistant/actions) and the person "
            "confirms a card in " + settings.app_name + "."
        )

    guard = _Guard(
        app,
        settings=settings,
        store=store,
        auth=auth,
        census=census,
        act_for_requester=act_for_requester,
        agent_ops_owns_task=agent_ops_owns_task,
        support_gate=support_gate,
        assistant_owns=assistant_owns,
        assistant_to_bot=assistant_to_bot,
        assistant_direct=assistant_direct,
        assistant_direct_status=assistant_direct_status,
        assistant_confirm_hint=assistant_confirm_hint,
        assistant_writes=assistant_writes,
        assistant_instruction=assistant_instruction,
        assistant=assistant_mod,
        agent_ops=agent_ops_act,
    )

    app.add_middleware(RequestGuard, guard=guard, problem_handler=problem_handler, telemetry=telemetry)

    return assistant_direct, assistant_instruction, assistant_mod, assistant_valid, agent_ops_act, create_proposal


class _Started:
    """An answer's first message read as a response: its status, and its headers to edit before it goes out."""

    __slots__ = ("status_code", "headers")

    def __init__(self, message):
        self.status_code = message["status"]
        message.setdefault("headers", [])
        self.headers = MutableHeaders(scope=message)


def _body_receive(request):
    """What the route reads its body from: the body the guard read, once, then the connection (its disconnect); or the
    connection itself, as the guard left it (`enforce_write_gates` bounds a streamed body there)."""
    body = getattr(request, "_body", None)
    if body is None and not request._stream_consumed:
        return request._receive
    first = {"type": "http.request", "body": body or b"", "more_body": False}

    async def receive():
        nonlocal first
        if first is None:
            return await request._receive()
        message, first = first, None
        return message

    return receive


class RequestGuard:
    """The request guard (the module's steps), pure ASGI: the route runs in the request's own task, its answer passes
    straight through, and its headers are edited as its first message goes out. Anything but HTTP passes untouched."""

    def __init__(self, app, *, guard, problem_handler, telemetry):
        self.app = app
        self.guard = guard
        self.problem_handler = problem_handler
        self.telemetry = telemetry

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        guard, telemetry = self.guard, self.telemetry
        settings, store, tico = guard.settings, guard.store, guard.app
        request = Request(scope, receive)
        held = _Held()
        caller = local_tool = response = None
        local_started = 0.0
        final_status = 0
        answered = False  # the answer's first message went out: nothing can answer instead now

        async def run(edit, early=None):
            """The route's answer (or `early`, the guard's own), `edit` done to it as it starts. Its fair-share turn
            ends there: a stream or a download is not a request running."""

            async def started(message):
                nonlocal answered, final_status
                if message["type"] == "http.response.start":
                    tico.state.fair_share.done(held.share)
                    held.share = None
                    edit(_Started(message))
                    final_status = int(message.get("status") or 0)
                    answered = True
                await send(message)

            await (early or self.app)(scope, _body_receive(request), started)

        def finish(answer):
            if answer.status_code >= 500:
                from .diagnostics import request_failure

                request_failure(request, answer.status_code)
                if not getattr(request.state, "telemetry_captured", False):
                    telemetry.capture("request", status=answer.status_code, route=error_route(request))
            harden(request, answer, settings)

        try:
            refuse_unsafe(request, settings)
            route = matched_route(tico, request)
            edit = await public_answer(request, settings, route)
            if edit is None and _declared(route).public_auth != "sign_in":
                edit = await guard.authenticate_and_gate(request, held)
                if edit is None:
                    local_tool = mcp.local_tool_header(request)
                    if local_tool is not None:
                        caller = getattr(request.state, "identity", None)
                        local_started = time.monotonic()
            if edit is not None:
                await run(edit)
                return
            if request.method not in READS:
                await guard.enforce_write_gates(request, route, held)
            await run(finish, await guard.delegate(request, held))
        except Problem as exc:
            if answered:
                raise
            response = await guard.refused(request, exc, self.problem_handler)
        except ClientDisconnect:
            if answered:
                raise
            # The caller hung up while its request body was read (a closed tab, a canceled call): nothing failed here.
            # It ends as 499, client closed request, which the flight recorder and Sentry don't count as a server error.
            # The method only: some addresses carry their own secret (a webhook trigger's).
            logging.getLogger("tico.request").info(
                "%s request: the client disconnected before its body was read", request.method
            )
            response, local_tool = Response(status_code=499), None
        except Exception as exc:
            if not answered:
                from .diagnostics import request_failure

                request_failure(request, 500, exc)
                telemetry.capture("request", exc, 500, route=error_route(request))
                if setup_failures.step(request.method, getattr(request.scope.get("route"), "path", "")):
                    await asyncio.get_running_loop().run_in_executor(
                        None, setup_failures.record, store, request, "server_error", 500, None, exc
                    )
            raise
        finally:
            tico.state.fair_share.done(held.share)
            held.share = None
            held.reset()
            release_large_open_body(request)
        if response is not None:
            final_status = response.status_code
            await response(scope, receive, send)
        recorder = getattr(tico.state, "local_tool_recorder", None)
        if local_tool is not None and caller is not None:
            tool, door = local_tool
            if recorder is not None:
                recorder.submit(store, caller, tool, door)
            analytics = getattr(tico.state, "mcp_analytics", None)
            if door == "local" and analytics is not None and analytics.configured:
                await asyncio.to_thread(
                    analytics.record_local,
                    caller,
                    mcp.caller_kind(guard.auth, caller),
                    tool,
                    time.monotonic() - local_started,
                    final_status,
                    user_agent=request.headers.get("user-agent", ""),
                )


class _Guard:
    """The steps of the request guard after its public answers, each on the app's services."""

    def __init__(self, app, **services):
        self.app = app
        self.settings = services["settings"]
        self.store = services["store"]
        self.auth = services["auth"]
        self.census = services["census"]
        self.act_for_requester = services["act_for_requester"]
        self.agent_ops_owns_task = services["agent_ops_owns_task"]
        self.support_gate = services["support_gate"]
        self.assistant_owns = services["assistant_owns"]
        self.assistant_to_bot = services["assistant_to_bot"]
        self.assistant_direct = services["assistant_direct"]
        self.assistant_direct_status = services["assistant_direct_status"]
        self.assistant_confirm_hint = services["assistant_confirm_hint"]
        self.assistant_writes = services["assistant_writes"]
        # What only the person does signed in: never run on a turn, a card only their own tap runs (route_policy
        # `person_tap`).
        self.assistant_tap_hint = (
            "Only the person does this, signed in themselves: the "
            + self.settings.assistant_name
            + " never runs it. Say in one line what it does, then propose it with `tico assistant propose` (or POST "
            "/api/v2/assistant/actions) on their own words, and their own tap runs it"
        )
        self.assistant_instruction = services["assistant_instruction"]
        self.assistant = services["assistant"]  # backend/assistant.py
        self.agent_ops = services["agent_ops"]  # backend/agent_ops_act.py

    async def authenticate_and_gate(self, request, held):
        """Sign the caller in and hold it to its gates, then set the request's context; `as_is` for the two sign-in
        returns that may pass with no identity, else None."""
        app, settings, store, auth = self.app, self.settings, self.store, self.auth
        began = time.perf_counter()
        try:
            who = await asyncio.get_running_loop().run_in_executor(
                app.state.auth_pool, auth.authenticate, request.headers, request.url.path, request.method
            )
        except Problem as exc:
            # GitHub's return for the App's setup (backend/github_app.py) comes in the browser, which may hold no owner
            # session: only the missing identity passes, and the route parks the code. Any other refusal stands.
            # So does an MCP tool's sign-in return (backend/mcp_connect.py): its one-time state is its only right.
            if (
                exc.code != "identity"
                or request.url.path not in (GITHUB_APP_CALLBACK_PATH, MCP_SIGN_IN_PATH)
                or request.method != "GET"
            ):
                raise
            return as_is
        request.state.caller = who  # who signed in, for a refusal below: `identity` is set once the gates passed
        if who.support:
            # Again on the path as sent, still percent-encoded: the gate then reads the address the router
            # will, not a decoded one that could differ from it.
            raw = request.scope.get("raw_path") or b""
            self.support_gate(who, raw.decode("latin-1") if raw else request.url.path, request.method)
        if who.view:
            # A bot's read-only view (backend/app_view.py), on the path as sent as well.
            raw = request.scope.get("raw_path") or b""
            app_view.gate(raw.decode("latin-1") if raw else request.url.path, request.method)
        if who.via == "assistant" and not who.confirmed and not who.task_actor and not who.attempt_id:
            who = replace(who, task_actor="bot:" + settings.assistant_bot)
        request.state.auth_ms = (time.perf_counter() - began) * 1000
        request.state.identity = who
        # One API client's burst waits its turn, not the company's (backend/fair_share.py): refused before it
        # reads anything else.
        held.share = app.state.fair_share.admit(who, request.url.path, query=request.url.query, method=request.method)
        app.state.sleep_idle.seen(who, request.url.path)
        # A locked Tico Cloud company (backend/cloud_access.py): people reach only billing and the download.
        cloud_access.gate(store, who, request.url.path)
        # The Rules Owner sends nothing outside Tico (backend/counsel.py OUTWARD): refused on the server, not only in its tools.
        if counsel.is_counsel(who) and await asyncio.get_running_loop().run_in_executor(
            None, counsel.refused, store, who, request.url.path, request.method
        ):
            raise Problem("forbidden", counsel.REFUSED, 403)
        # The Rules Owner calls only its own routes (backend/counsel.py COUNSEL_ROUTES), and a Rules Owner run reads on them
        # only its own task, its read's document version and its own run (read_refused).
        if counsel.is_counsel(who) and (
            reason := await asyncio.get_running_loop().run_in_executor(
                None,
                counsel.read_refused,
                store,
                auth,
                who,
                request.method,
                request.url.path,
                dict(request.query_params),
            )
        ):
            raise Problem("privacy", reason, 403)
        if self.census.person_due(who):
            await asyncio.get_running_loop().run_in_executor(None, self.census.note_person, who)
        if who.via:
            # The Assistant acting for a person (backend/assistant.py): what it writes is
            # recorded via assistant, and unless the person just confirmed a proposal it may
            # write only what is low-risk.
            held.via = H.VIA.set(who.via)
            if who.confirmed and who.action_id:
                held.confirmed = CURRENT_CONFIRMED_IDENTITY.set(who)
                held.origin = H.DELEGATION_ORIGIN.set(
                    H.make_delegation_origin(
                        principal=who.actor,
                        delegate=who.task_actor or "",
                        via=who.via,
                        kind="confirm_card",
                        cited=who.action_id,
                        attempt_id=who.attempt_id or "",
                        confirmed=True,
                    )
                )
        elif who.via_token:
            # A personal token: what it writes in the person's name is not by their hand (H.delegated).
            held.token = H.BY_TOKEN.set(True)
            if who.agent_token:
                # An external agent's bearer token names a person without making the agent a direct human.
                held.via = H.VIA.set("agent")
        if who.attempt_id and who.role != "runner" and not request.url.path.startswith(run_triggers.RUNNER_PATHS):
            # A run's own tool call: what it writes counts toward whether the run acted.
            held.run = H.RUN.set(who.attempt_id)
        if who.role != "runner":
            # Whose request this is: a bot's own writes never wake that bot (backend/wake_rules.py).
            held.cause = wake_rules.CAUSE.set(who.actor)
        return None

    async def enforce_write_gates(self, request, route, held):
        """A write's origin and size, its body read here (bounded) or streamed to the route (bounded as it reads),
        a key in task text, a confirmed card's body, and what the person's Assistant may write."""
        settings, store = self.settings, self.store
        origin = request.headers.get("origin")
        if origin and not settings.allows_origin(origin):
            raise Problem("origin", "Cross-site writes are not allowed", 403)
        size = request.headers.get("content-length", "0")
        if not size.isdigit():
            raise Problem("content_length", "Invalid Content-Length", 400)
        limit, streamed = body_limit(request, settings, route)
        too_large = (
            f"Request exceeds the upload limit of {limit} bytes" if streamed else "Request exceeds the upload limit"
        )
        if int(size) > limit:
            raise Problem("too_large", too_large, 413)
        # Streaming/chunked requests also have a hard limit. Starlette caches body()
        # for downstream parsing; collect only a bounded amount before assigning it.
        if streamed:
            receive = request._receive
            total = 0

            async def bounded_receive():
                nonlocal total
                message = await receive()
                total += len(message.get("body", b""))
                if total > limit:
                    raise Problem("too_large", too_large, 413)
                return message

            request._receive = bounded_receive
        else:
            await _read_bounded(request, limit, too_large)
            path = request.url.path
            if request.method == "POST":
                if re.fullmatch(r"/api/v2/threads/[^/]+/messages/dry-run", path):
                    request.state.write_preview = True
                elif re.fullmatch(r"/api/v2/(?:messages|tasks/[^/]+/(?:done|comments|move|snooze))", path):
                    body = self.agent_ops.parse_body(request._body)
                    request.state.write_preview = isinstance(body, dict) and body.get("dry_run") is True
            # A key in task text is refused before any route reads the body (backend/task_text_keys.py).
            text_path = path.removesuffix("/dry-run") if getattr(request.state, "write_preview", False) else path
            if task_text_keys.scope(request.method, text_path):
                await asyncio.to_thread(
                    task_text_keys.refusal,
                    store,
                    str(getattr(getattr(request.state, "identity", None), "actor", "") or ""),
                    request.method,
                    text_path,
                    request._body,
                    request.headers.get("content-type", ""),
                    audit_refusal=not getattr(request.state, "write_preview", False),
                )
            # Bind confirmed Confirm-card dispatches strictly to the normalized body & step index stored on the card.
            confirmed_who = getattr(request.state, "identity", None)
            if confirmed_who and confirmed_who.confirmed and confirmed_who.action_id:

                def _check_confirmed_body():
                    with store.read() as c:
                        return self.assistant.matches_confirmed_body(
                            c,
                            confirmed_who.action_id,
                            confirmed_who.action_step,
                            request.method,
                            request.url.path,
                            request._body,
                        )

                if not await asyncio.to_thread(_check_confirmed_body):
                    raise Problem(
                        "assistant_action",
                        "Confirmed request body does not match the Confirm card",
                        403,
                    )
        await self.assistant_gate(request, held)

    async def assistant_gate(self, request, held):
        """What the person's own Assistant may write on its turn, unconfirmed: run as the person on the message it
        cites, a Confirm card, or the person's own tap only."""
        settings, store, auth = self.settings, self.store, self.auth
        assistant = self.assistant
        from . import goal_read_back

        who = getattr(request.state, "identity", None)
        # assistant_owns reads the database: off the event loop.
        if not (
            who
            and who.via
            and not who.confirmed
            # A routine turn's write is one of its few mail routes (backend/routine_principal.py), already
            # checked against its person's own mailbox; it cites no chat message, having none.
            and not (who.via == routine_principal.VIA and routine_principal.allowed(request.method, request.url.path))
            and not await asyncio.to_thread(
                lambda: self.assistant_writes(
                    request.method,
                    request.url.path,
                    settings,
                    getattr(request, "_body", b""),
                    who.actor,
                    lambda tid, shared: self.assistant_owns(tid, who.actor, shared),
                    self.assistant_direct(who.actor),
                    self.assistant_to_bot,
                )
            )
        ):
            return
        # A write the person's own Assistant run makes (backend/assistant.py): the run cites the message that
        # started it (its turn), unless the request names another (`X-Tico-On-Behalf-Of`), and the write runs as
        # the person, recorded via assistant for that message. Their rights are the ceiling: the route checks them.
        header = request.headers.get(self.agent_ops.HEADER)
        asked = header or "turn"
        raw = getattr(request, "_body", b"")
        # A setting from the catalogue is refused here only when only the person may change it (class `person`,
        # `require_direct_setting`).
        setting = who.via == "assistant" and assistant.catalogue_setting(request.method, request.url.path, raw)
        # A goal change the owner's Assistant makes is saved only by their tap on its read-back's Confirm
        # card (backend/goal_read_back.py): no unconfirmed turn of it (a cited chat turn, a Make Page turn,
        # direct actions on or off) writes a goal or settles a suggestion, and a colour, done, dropped or
        # reopened stays the owner's own click.
        if goal_read_back.assistant_turn(who):
            if goal_read_back.saving(request.method, request.url.path):
                raise goal_read_back.not_agreed(
                    "A goal change is saved only by the owner's tap on its read-back's Confirm card"
                )
            if goal_read_back.click_only(request.method, request.url.path):
                raise Problem("stays_a_click", goal_read_back.NOT_READ_BACK, 403)
        # The owner's "no" to a suggestion in their chat (backend/goal_read_back.py `turns_down`): admitted on
        # their cited turn, and not on the autonomous-action setting, which only gates the other writes.
        goal_no = asked and who.via == "assistant" and goal_read_back.turns_down(request.method, request.url.path)
        # Every write the turn makes runs on its cited words as the person, except a send or a spend (a
        # Confirm card) and what only the person signed in does (backend/assistant.py `allowed`).
        verdict = (
            await asyncio.to_thread(assistant.allowed, request.method, request.url.path, raw, store)
            if who.via == "assistant"
            else assistant.CARD_VERDICT
        )
        if not goal_no and verdict == assistant.PERSON_VERDICT:
            raise Problem("person_only", assistant.PERSON_ONLY_HINT, 403)
        # The switch "Assistant acts without asking" and this person's "Ask before acting" hold back writes. The HTTP
        # MCP envelope makes no product change itself (only its usage event), and each tool call in it meets this guard
        # as its own request.
        if not goal_no:
            if verdict != assistant.RUN and route_policy.person_tap_warning(request.method, request.url.path, raw):
                raise Problem("confirm_required", self.assistant_tap_hint, 403)
            if verdict != assistant.RUN:
                raise Problem("confirm_required", self.assistant_confirm_hint(), 403)
            if not (
                assistant.relays_calls(request.method, request.url.path)
                or assistant.cited_inbox_read(request.method, request.url.path)
            ):
                direct, person_chose = await asyncio.to_thread(self.assistant_direct_status, who.actor)
                if not direct:
                    raise Problem("confirm_required", self.assistant_confirm_hint(person_chose), 403)

        def cited():
            with store.read() as c:
                try:
                    record = self.assistant_instruction(c, who, asked)
                except Problem:
                    if header:
                        raise
                    # No message of the person's own is behind this run, so it is a card, as it always was.
                    raise Problem("confirm_required", self.assistant_confirm_hint(), 403) from None
                assistant.require_on_task(c, auth, who, request.url.path)
                if setting:

                    def trial(e, target, body):
                        # The route's own rule (repositories.needs_card), tried and rolled back.
                        from . import repositories

                        with store.transaction() as tc:
                            return repositories.card_words(tc, settings, auth, who, target["bot"], body)[0]

                    assistant.require_direct_setting(
                        c, request.method, request.url.path, raw, trial, settings.public_url
                    )
                return record

        record = await asyncio.to_thread(cited)
        held.delegation = H.DELEGATION.set(record)
        if assistant.cited_inbox_read(request.method, request.url.path):
            request.state.inbox_read_ref = asked
        if isinstance(record, dict) and held.origin is None:
            held.origin = H.DELEGATION_ORIGIN.set(
                H.make_delegation_origin(
                    principal=str(record.get("for") or who.actor),
                    delegate=who.task_actor or ("bot:" + settings.assistant_bot),
                    via="assistant",
                    kind=str(record.get("run") or "asked"),
                    cited=str(record.get("cited") or ""),
                    attempt_id=who.attempt_id or "",
                    confirmed=False,
                )
            )

    async def delegate(self, request, held):
        """The caller as the write's privacy source, then a request a bot makes for a person: Agent Ops doing what the
        person who asked it could do, or the Tools Owner a Tools change with that person's rights. The early answer
        `act_for_requester` gives (a Confirm card), or None."""
        store = self.store
        acting = self.agent_ops
        caller = getattr(request.state, "identity", None)
        if caller:
            # The write's own transaction holds it to privacy.guard_write (app.mutate and the other write doors).
            request.state.privacy_source = caller
        # The Assistant's citation was checked above; only Agent Ops borrows a requester's identity here.
        on_behalf = None if getattr(caller, "via", "") == "assistant" else request.headers.get(acting.HEADER)
        if (
            not on_behalf
            and caller is not None
            and caller.actor == "bot:" + AGENT_OPS
            and request.url.path.startswith("/api/v2/")
            and request.url.path not in ("/api/v2/me", "/api/v2/mcp")
        ):
            body = acting.parse_body(getattr(request, "_body", b""))
            on_behalf = (body.get("on_behalf_of") if isinstance(body, dict) else None) or request.query_params.get(
                "on_behalf_of"
            )

            # The default applies only to what Agent Ops does for a person (the delegable routes). Its own run's
            # plumbing (credentials, attempts, jobs, its status) and its own messages stay Agent Ops': a run's
            # credential fetch as the person was refused, and every human-requested turn failed to start.
            # A bot's route is read by the bot's id (agent_ops_act.by_id), looked up off the event loop and only
            # for a bot's route.
            route = acting.BOT_ROUTE.fullmatch(acting.normalize(request.url.path) or "")
            named = {}
            if route and not on_behalf:

                def bot_id(ref):
                    with store.read() as c:
                        return (H.resolve_bot(c, ref) or {}).get("id")

                named[route.group(1)] = await asyncio.to_thread(bot_id, route.group(1))
            if not on_behalf and acting.default_delegable(
                request.method, request.url.path, body, request.query_params, resolve=named.get
            ):
                on_behalf = "default"
        elif (
            not on_behalf
            and caller is not None
            and caller.role == "bot"
            and not caller.via
            and comment_lend.task_ref(request.method, request.url.path)
        ):
            # A bot acting on a task for the person whose comment on it started its run (backend/comment_lend.py).
            body = acting.parse_body(getattr(request, "_body", b""))
            on_behalf = body.get("on_behalf_of") if isinstance(body, dict) else None
        elif (
            not on_behalf
            and caller is not None
            and caller.role == "bot"
            and not caller.via
            and tools_delegation.route(request.method, request.url.path)
        ):
            # A Tools change by a bot: the Tools Owner makes it with the rights of the person who asked it
            # (backend/tools_delegation.py); any other bot keeps its own (`act_for_requester`).
            body = acting.parse_body(getattr(request, "_body", b""))
            on_behalf = (
                (body.get("on_behalf_of") if isinstance(body, dict) else None)
                or request.query_params.get("on_behalf_of")
                or "default"
            )
        if (
            on_behalf
            and caller is not None
            and caller.actor == "bot:" + AGENT_OPS
            and await asyncio.to_thread(
                self.agent_ops_owns_task, request.url.path, acting.parse_body(getattr(request, "_body", b""))
            )
        ):
            on_behalf = None  # Agent Ops' own task: its own words, with its own rights
        if getattr(caller, "view", None):
            on_behalf = None  # a bot's read-only view (backend/app_view.py) reads as that bot, never for a person
        if not on_behalf or caller is None:
            return None
        # Agent Ops doing what the person who asked it could do in the app (backend/agent_ops_act.py).
        early, acted = await asyncio.get_running_loop().run_in_executor(
            None, self.act_for_requester, request, on_behalf
        )
        if acted is not None:
            request.state.identity = replace(acted, task_actor=caller.task_actor or caller.actor)
            if held.via is None:
                held.via = H.VIA.set(
                    acted.via if acted.via in (*tools_delegation.DELEGATE_VIAS, comment_lend.VIA) else "botops"
                )
            if getattr(request.state, "delegation", None):
                held.delegation = H.DELEGATION.set(request.state.delegation)
            if getattr(request.state, "delegation_origin", None) and held.origin is None:
                held.origin = H.DELEGATION_ORIGIN.set(request.state.delegation_origin)
            lent = (getattr(request.state, "delegation", None) or {}).get("for")
            if H.is_human(lent) and held.cause is not None:
                # What Agent Ops does with a person's rights is that person's act: its notices wake as the same
                # act from the app would (backend/wake_rules.py ALWAYS_WAKE "person", wake presets).
                wake_rules.CAUSE.set(str(lent))
        return early

    async def refused(self, request, exc, problem_handler):
        """The answer to a refusal: a browser opening a page goes to its sign-in, everything else gets the error."""
        auth, settings = self.auth, self.settings
        if exc.code == "bot_archived" and exc.extra.get("bot"):
            # The archived bot's agent is still using its credential: Health says so (views.operation_issues).
            await asyncio.get_running_loop().run_in_executor(None, agents.note_archived, self.store, exc.extra["bot"])
        caller = getattr(exc, "caller", None) or getattr(request.state, "caller", None)
        if caller is not None and exc.status == 403 and request.method not in READS:
            try:
                await asyncio.get_running_loop().run_in_executor(
                    None, channel_hooks.mail().turned_away, self.store, caller, request.url.path, exc
                )
            except Exception:  # the refusal stands and answers the same when its record cannot be written
                logging.getLogger("tico.request").exception("a refused try could not be recorded")
        # A browser opening a page goes to the login screen; API calls keep their 401.
        path = request.url.path
        page = (
            exc.status == 401
            and auth.proxy
            and request.method in ("GET", "HEAD")
            and not hasattr(request.state, "identity")
            and not path.startswith(("/api", "/mcp"))
            and "authorization" not in request.headers
            and "text/html" in request.headers.get("accept", "")
        )
        if page and auth.proxy.name == "oidc":
            back = path + ("?" + request.url.query if request.url.query else "")
            return RedirectResponse(
                auth.proxy.sign_in_path + "?" + urlencode({"next": oidc.safe_next(back)}), status_code=302
            )
        if page and auth.proxy.name == owner_link.KIND:
            return RedirectResponse(owner_link.LINK_PATH, status_code=302)
        response = await problem_handler(request, exc)
        if exc.status == 401 and path == mcp_oauth.MCP_PATH:
            # Where an agent with no token can sign in (backend/mcp_oauth.py, RFC 9728).
            response.headers["WWW-Authenticate"] = mcp_oauth.challenge_header(settings)
        return response
