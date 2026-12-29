# pyright: strict
"""Worker threads for the routes that wait on an outside service, apart from the ones every other route shares.

A plain `def` route runs on AnyIO's one shared pool (40 threads for the whole app). A Gateway lookup can wait 90 s for
its answer, so a few dozen of them held every thread, and pages that only read the database queued behind them. A
handler declared `on` a lane runs whole on a thread that lane counts instead, as the runner's own lanes do
(app.state.renew_threads): the handler stays synchronous, its reads and writes included, and the event loop only waits.
A call past a lane's size waits for one of that lane to end, and for nothing else.

    @router.post("/api/v2/gateway/fetch")
    @outbound_lane.on(outbound_lane.GATEWAY)
    def gateway_fetch(request: Request, ...): ...
"""

import functools
from collections.abc import Awaitable, Callable
from typing import Any, cast

import anyio
import anyio.to_thread

from . import fast_json as _fast_json

fast_json: Any = _fast_json  # an untyped module

GATEWAY, SOCIAL, GITHUB, SUPPORT = "gateway", "social", "github", "support"
# Calls at once. Each outside service has its own, so one stalling cannot hold up a bot's lookups.
SIZES = {GATEWAY: 32, SOCIAL: 16, GITHUB: 16, SUPPORT: 8}


def wire(app: Any) -> None:
    app.state.outbound_lanes = {name: anyio.CapacityLimiter(size) for name, size in SIZES.items()}


def on(lane: str, status_code: int | None = None) -> Callable[[Callable[..., Any]], Callable[..., Awaitable[Any]]]:
    """Run the handler, which takes the request as `request`, on `lane`. Its dict or list is encoded there too, as a
    sync route's is on its own thread (backend/fast_json.py): an answer can be megabytes of pictures. So a route with a
    `status_code` of its own names it here as well."""
    if lane not in SIZES:
        raise ValueError(f"no outbound lane {lane!r}")

    def place(handler: Callable[..., Any]) -> Callable[..., Awaitable[Any]]:
        answer = cast(Callable[..., Any], fast_json.answering_json(handler, status_code))

        @functools.wraps(handler)
        async def run(**kwargs: Any) -> Any:
            limiter = kwargs["request"].app.state.outbound_lanes[lane]
            return await anyio.to_thread.run_sync(functools.partial(answer, **kwargs), limiter=limiter)

        return run

    return place
