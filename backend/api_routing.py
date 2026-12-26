# pyright: strict
"""The route class every API route uses, and the router a route module builds its routes on.

`TicoRoute` is what `install_route_class` used to build per app as a closure (backend/names.py). Each route:

- answers its handler's dicts and lists as JSON off the event loop (backend/fast_json.py), while `route.endpoint` stays the handler;
- adds display names to a stable v2 JSON answer, to a handler's dict or list before its one encoding (names.encoder)
  and to a JSONResponse it made from its bytes (names.display_names), and renames `attempt_id` to `run_id`
  (names.run_names);
- shares one person's identical reads (backend/shared_reads.py) and compresses the answer (backend/json_response.py);
- carries what the request guard (backend/request_guard.py) reads of it, declared on its handler with `guarded`: a
  route open without sign-in, and a body larger than the 2 MB every other write may send. The guard runs before
  routing and finds the route by its path and method; none of it reaches the v2 document.

It holds no app and no store: each request reads them from `request.app` and `request.app.state.store`, so two apps
built in one process (tests build many) never answer from each other's database. `create_app` sets it as the app's
route class; a route module that leaves backend/app.py builds a `router()` and `include(app, router)` adds its routes
where its old `install(app, ...)` call stood (backend/report_order.py is the first). Its handlers take their services
as a parameter typed `deps.Injected`, `Depends(deps.get_deps)` (backend/deps.py).

Never `app.include_router`: from FastAPI 0.163 that adds one lazy entry for the whole router, so every reader of
`app.routes` (the v2 document and its display-name paths, the Assistant's and Agent Ops' route lists) misses its
routes. `include` adds each route to the app itself, as `@app.get` did.

Not backend/routing.py: that module decides which person takes routed work.
"""

import copy
import inspect
import operator
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal, TypeVar, cast

from fastapi import APIRouter, FastAPI, Request
from fastapi.datastructures import DefaultPlaceholder
from fastapi.routing import APIRoute, request_response
from starlette.responses import Response
from starlette.types import Receive, Scope, Send

from . import fast_json as _fast_json
from .api_contract import MARK
from . import json_response as _json_response
from . import names as _names
from . import shared_reads

fast_json: Any = _fast_json  # untyped modules
json_response: Any = _json_response
names: Any = _names


# The options `add_api_route` takes, by name: what a TicoRoute keeps of how it was declared.
_OPTIONS = frozenset(
    name
    for name in inspect.signature(APIRouter.add_api_route).parameters
    if name not in ("self", "path", "endpoint", "route_class_override")
)


# What a route's handler says to the request guard, set by `guarded` and read by TicoRoute.
_GUARD = "__tico_guard__"

Handler = TypeVar("Handler", bound=Callable[..., Any])


@dataclass(frozen=True)
class BodyLimit:
    """The most a write to the route may send, in bytes, over the guard's 2 MB.

    size: the bytes, or (request, settings) -> bytes for a limit that depends on the request or the server.
    roles: when given, only callers with one of these roles (`Identity.role`) get it; anyone else keeps 2 MB.
    streamed: (request) -> True when the body goes to the route unread, each piece counted against the limit as the
        route reads it (a file streamed to disk), rather than read whole by the guard first."""

    size: int | Callable[[Request, Any], int]
    roles: tuple[str, ...] = ()
    streamed: Callable[[Request], bool] | None = None


# A person's upload from the web app (a message's or a task's files and pictures, a meeting or customers' import), sent
# as base64 in JSON. Anyone else (a bot, a runner) keeps 2 MB.
PERSON_UPLOAD_MAX_BYTES = 20_000_000
PERSON_UPLOAD = BodyLimit(PERSON_UPLOAD_MAX_BYTES, roles=("human", "owner"))
# A document import, which a bot may send for a person too.
IMPORT = BodyLimit(20_000_000, roles=("human", "owner", "bot"))


# public_auth: "all" answers before every check of the guard (no sign-in, no write checks, the route's own headers):
# the route checks its own credential, or has nothing to protect. "sign_in" skips only the sign-in: the write checks
# (origin, size) and the guard's response headers stand.
PublicAuth = Literal["all", "sign_in"]


@dataclass(frozen=True)
class Guard:
    public_auth: PublicAuth | None = None
    body_limit: BodyLimit | None = None


def guarded(
    *, public_auth: PublicAuth | None = None, body_limit: BodyLimit | None = None
) -> Callable[[Handler], Handler]:
    """Declare on a route's handler what the request guard does differently for it; put it under the route decorator:

        @router.post("/api/v2/team/icon")
        @api_routing.guarded(body_limit=api_routing.BodyLimit(1024 * 1024))
        def set_icon(...): ...

    It holds for every route the handler is declared on, at that route's own path and methods."""
    if public_auth not in (None, "all", "sign_in"):
        raise ValueError(f"public_auth is 'all' or 'sign_in', not {public_auth!r}")
    if public_auth is None and body_limit is None:
        raise ValueError("guarded() declares a public_auth or a body_limit")
    if public_auth == "all" and body_limit is not None and (body_limit.roles or body_limit.streamed):
        # A route open to all has no caller's role, and its body is read whole before it answers (public_answer).
        raise ValueError("a route with public_auth='all' takes a plain body_limit: no roles, not streamed")

    def mark(handler: Handler) -> Handler:
        setattr(handler, _GUARD, Guard(public_auth, body_limit))
        return handler

    return mark


class TicoRoute(APIRoute):
    def __init__(self, path: str, endpoint: Callable[..., Any], **options: Any) -> None:
        # FastAPI calls the handler it was given; the JSON it answers is encoded by backend/fast_json.py.
        # `endpoint` stays the handler itself, for the callers that read its dicts.
        plain = isinstance(options.get("response_class", DefaultPlaceholder(None)), DefaultPlaceholder)
        # What the route was declared with, unresolved: `include` declares it again on the app with these, so an
        # option left at FastAPI's default (a stream's response_model) is not passed back as an explicit None.
        self.declared: dict[str, Any] = {name: value for name, value in options.items() if name in _OPTIONS}
        super().__init__(
            path, fast_json.answering_json(endpoint, options.get("status_code")) if plain else endpoint, **options
        )
        self.endpoint = endpoint
        # Read from the handler, so `include` carries it onto the app's own route with the handler.
        self.guard: Guard | None = getattr(endpoint, _GUARD, None)

    def get_route_handler(self) -> Callable[[Request], Any]:
        handler = super().get_route_handler()

        async def named_response(request: Request) -> Response:
            # This request's app's store, never one held here; an app with none (a bare FastAPI() in a test) gets no
            # display names and no shared reads.
            store = getattr(request.app.state, "store", None)

            async def answer() -> Response:
                # A handler's dict or list gets its display names as it is encoded (names.encoder); a JSONResponse
                # the handler made itself gets them from its bytes (names.display_names).
                encoding = fast_json.ENCODE.set(names.encoder(store, request) if store is not None else None)
                try:
                    response = await handler(request)
                finally:
                    fast_json.ENCODE.reset(encoding)
                if store is not None:
                    response = await names.display_names(store, request, response)
                return names.run_names(request, response)

            # A person's identical reads run at most once a second (backend/shared_reads.py); each request gets its
            # own validators and wire encoding.
            shared = (
                await shared_reads.answer(store, request, self.path, answer) if store is not None else await answer()
            )
            return await json_response.compress(request, shared)

        return named_response


def router(**options: Any) -> APIRouter:
    """An APIRouter whose routes are TicoRoutes. A route class that is not one is refused: its routes would answer
    without display names, run names, shared reads or fast_json."""
    route_class = options.pop("route_class", TicoRoute)
    if not (isinstance(route_class, type) and issubclass(route_class, TicoRoute)):
        raise TypeError(f"A Tico router's routes are TicoRoutes, not {route_class!r}")
    if any(options.get(hook) for hook in HOOKS):
        raise TypeError(LIFECYCLE)
    return APIRouter(route_class=route_class, **options)


HOOKS = ("lifespan", "on_startup", "on_shutdown")
LIFECYCLE = (
    "A Tico router has no lifespan, on_startup or on_shutdown: include() adds only its routes. "
    "Background work goes in the app's lifespan workers (backend/lifespan_workers.py)"
)


def _same_default(a: Any, b: Any) -> bool:
    """True when two FastAPI router options (DefaultPlaceholder or concrete value) resolve to the same value."""
    va = a.value if isinstance(a, DefaultPlaceholder) else a
    vb = b.value if isinstance(b, DefaultPlaceholder) else b
    return bool(va == vb)


def _can_clone(app: FastAPI, made: APIRouter) -> bool:
    """True when `app.router` adds no route-level overrides over `made`, so each compiled TicoRoute can be shallow-cloned
    instead of rebuilding its Dependant, Pydantic TypeAdapters and compiled path regex a second time."""
    target = app.router
    return (
        not target.prefix
        and not target.dependencies
        and not target.responses
        and not target.tags
        and not target.callbacks
        and target.deprecated is None
        and target.include_in_schema is True
        and _same_default(target.default_response_class, made.default_response_class)
        and _same_default(target.generate_unique_id_function, made.generate_unique_id_function)
        and _same_default(target.strict_content_type, made.strict_content_type)
    )


def _clone_route(route: TicoRoute, app: FastAPI) -> TicoRoute:
    """A fresh TicoRoute for `app` reusing `route`'s stateless compiled Dependant, TypeAdapters and path regex.
    Top-level mutable containers are copied and `app` is bound as `dependency_overrides_provider`. The route's handler
    is built by its first request: an app has about 1,500 routes, and a test's app answers a few of them. A handler
    that cannot be built was already refused when `route` itself was made."""
    cloned = copy.copy(route)
    cloned.tags = list(route.tags)
    cloned.dependencies = list(route.dependencies)
    cloned.responses = dict(route.responses)
    cloned.methods = set(route.methods) if route.methods is not None else None
    cloned.callbacks = list(route.callbacks) if route.callbacks else route.callbacks
    cloned.openapi_extra = dict(route.openapi_extra) if route.openapi_extra is not None else None
    cloned.declared = dict(route.declared)
    cloned.param_convertors = dict(route.param_convertors)
    cloned.dependency_overrides_provider = app.router.dependency_overrides_provider

    async def first_request(scope: Scope, receive: Receive, send: Send) -> None:
        cloned.app = request_response(cloned.get_route_handler())
        await cloned.app(scope, receive, send)

    cloned.app = first_request
    return cloned


def include(app: FastAPI, made: APIRouter) -> None:
    """Add a router's routes to the app, each a route of the app's own, in the router's order, here: the place in
    `create_app` decides which route answers first (the web app's page answers whatever nothing before it did).

    All or nothing: every route is checked before any is added. Refused: a route that is not a TicoRoute, a router
    with lifecycle hooks (they would never run), and a stable operation (api_v2) whose path and method or
    operationId the app or the router already declares, which would turn every stable answer into a 500
    (openapi_v2.operations)."""
    for route in made.routes:
        if not isinstance(route, TicoRoute):
            raise TypeError(f"{route!r} is not a TicoRoute: build it on api_routing.router()")
    if made.on_startup or made.on_shutdown or type(made.lifespan_context).__name__ != "_DefaultLifespan":
        raise TypeError(LIFECYCLE)
    adding = cast(list[TicoRoute], made.routes)
    known = _known_keys(app)
    seen = set(known.keys)
    for route in adding:
        for key in _stable_keys(route):
            if key in seen:
                raise ValueError(f"{key!r} is declared twice: the app or this router already has it")
            seen.add(key)
    if _can_clone(app, made):
        for route in adding:
            app.router.routes.append(_clone_route(route, app))
        mark = getattr(app.router, "_mark_routes_changed", None)
        if callable(mark):
            mark()
    else:
        for route in adding:
            app.router.add_api_route(route.path, route.endpoint, route_class_override=type(route), **route.declared)
    known.update(app.routes, seen)
    if getattr(app.state, "stable_path", None) is not None:
        app.state.stable_path = None  # built again on next use, with these routes (openapi_v2.stable_path)
    if getattr(app.state, "stable_route_match", None) is not None:
        app.state.stable_route_match = (
            None  # built again on next use, with these routes (openapi_v2.matches_stable_path)
        )


class _KnownKeys:
    """The stable keys of the app's routes, kept on the app between `include` calls: about 240 routers each checked
    against every route already added was 190,000 reads of a route's keys per app. The keys hold while the routes
    they were read from are still, each the same object, the app's first routes (routes are appended: `@app.get`,
    `include`); a list changed any other way (a route replaced, moved or removed, as task_moves_routes.place_many
    does) is read again whole."""

    def __init__(self) -> None:
        self.keys: set[Any] = set()
        self.routes: list[Any] = []

    def update(self, routes: list[Any], keys: set[Any]) -> None:
        self.keys, self.routes = keys, list(routes)

    def catch_up(self, routes: list[Any]) -> None:
        read = len(self.routes)
        if len(routes) < read or not all(map(operator.is_, self.routes, routes)):
            self.keys, read = set(), 0
        for route in routes[read:]:
            self.keys.update(_stable_keys(route))
        self.routes = list(routes)


def _known_keys(app: FastAPI) -> _KnownKeys:
    known: _KnownKeys | None = getattr(app.state, "tico_stable_keys", None)
    if known is None:
        known = _KnownKeys()
        app.state.tico_stable_keys = known
    known.catch_up(app.routes)
    return known


def _stable_keys(route: Any) -> list[Any]:
    """What openapi_v2.operations allows once per app: each (path, method) of a stable route, and its operationId."""
    extra: dict[str, Any] = getattr(route, "openapi_extra", None) or {}
    if MARK not in extra:
        return []
    methods: set[str] = getattr(route, "methods", None) or set()
    return [*((route.path_format, method.lower()) for method in sorted(methods)), extra["operationId"]]


def register_modules() -> None:
    """Each module under backend/modules/ fills Core's hooks for it (backend/modules/support/registration.py,
    backend/modules/channels/registration.py, backend/modules/finance/registration.py), once a process: create_app does it first, `manage.py` before every Core
    command, and the test session at its start. A second call changes nothing. Core never imports a module itself; this
    file and backend/app.py are where it does."""

    from .modules.channels import registration as channels
    from .modules.finance import registration as finance
    from .modules.support import registration as support

    finance.register()  # Finance, as Core reads it (backend/area_hooks.py and the registries it fills)

    channels.register()  # Slack, Calendar and Mail, as Core reads them (backend/channel_hooks.py)
    support.register()


def boot_store(store: Any) -> None:
    """A store's modules as its company runs them (`store.module_boot`, read once by Store.boot_modules): a module the
    store boots off binds its Off for that store alone, never for another store or the process. Finance Off keeps only
    its custody (backend/custody_hooks.py, registered for the process whatever a company runs): its hooks answer as
    Off (backend/area_hooks.py `FinanceOff`), and its deliveries, OK steps and rule actions are off in that store.
    create_app adds none of its routes and the lifespan starts none of its workers (backend/module_lifespans.py)."""
    if getattr(store.settings, "db_path", None) is None:
        return  # a database in memory binds nothing (backend/store_hooks.py keys hooks by the database file)
    from .modules.finance import registration as finance

    if store.module_boot.get("finance") == "off":
        finance.off(store)
