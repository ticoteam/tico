# pyright: strict
"""GET /api/v2/assistant/feed: what Tico's chat draws beside its messages, a day at a time (backend/tico_feed.py)."""

from typing import Annotated, Any

from fastapi import Query, Request

from . import api_routing
from . import tico_feed
from .api_answers.tico import TicoFeed
from .api_contract import api_v2
from .deps import Injected
from .store import Problem

router = api_routing.router()


@router.get(
    "/api/v2/assistant/feed",
    **api_v2(
        "Assistant",
        "getAssistantFeed",
        "The caller's finished tasks and notices a day at a time, for Tico's chat: a day's first three of the tasks "
        "they asked for, the rest counted in one group, its notices in another, and the holds they can lift now",
        TicoFeed,
        parameters={
            "days": "Days back from today, today included (1 to 31, 14 by default)",
            "tz": "The caller's time zone, an IANA name (UTC by default): where each day starts",
        },
    ),
)
def assistant_feed(
    request: Request,
    deps: Injected,
    days: Annotated[int, Query(ge=1, le=tico_feed.MAX_DAYS)] = tico_feed.DAYS,
    tz: str | None = None,
) -> dict[str, Any]:
    who: Any = request.state.identity
    # The person's own chat, as GET /api/v2/assistant: not an agent's, and not read for them by their Assistant.
    if who.role not in ("owner", "human"):
        raise Problem("identity", "Tico's chat is for people", 403)
    if who.via:
        raise Problem("forbidden", "Only the person can read their own Tico chat", 403)
    auth: Any = deps.auth
    store: Any = deps.store
    with store.read() as c:
        return tico_feed.feed(c, auth, who, days, tz)
