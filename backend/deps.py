# pyright: strict
"""The services a route module's handlers take, one set per app.

`create_app` puts a `Deps` on `app.state.deps` once it has made the mutation. A handler takes it as a parameter typed
`Injected` (`Depends(get_deps)`), read from its own request, so two apps in one process (tests build many) each answer
from their own store. Only what a module that left backend/app.py needs goes here (backend/api_routing.py says how
such a module builds its routes):

  store   the app's Store (backend/store.py)
  auth    the app's Auth (backend/auth.py)
  mutate  the app's write path (app._mutation): mutate(request, body, work) runs work(c) in one keyed transaction
  settings  the app's Settings (backend/config.py)

A service only some module needs (a rule check, a reader built in create_app) is not added here: that module keeps
it in its own `Services` on `app.state`, set where its old install call stood (backend/thread_api.py is one).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Any

from fastapi import Depends, Request

if TYPE_CHECKING:
    from .auth import Auth
    from .config import Settings
    from .store import Store


@dataclass(frozen=True)
class Deps:
    store: Store
    auth: Auth
    mutate: Callable[..., Any]
    settings: Settings


def of(request: Request) -> Deps:
    """The services of the app this request came to, for code that calls a handler directly."""
    return request.app.state.deps


async def get_deps(request: Request) -> Deps:
    """`of(request)` as a dependency. Async, so FastAPI reads it on the event loop: a sync dependency would take a
    worker-pool thread on every request before its handler runs."""
    return of(request)


# A handler's parameter type: `deps: Injected`. FastAPI reads it from the request; it adds no parameter to the document.
Injected = Annotated[Deps, Depends(get_deps)]
