# pyright: strict
"""GET /api/v2/assistant/feed: what Tico's chat draws beside its messages, a day at a time (backend/tico_feed.py)."""

from typing import Annotated, Any

from fastapi import Query, Request

from . import api_routing
from . import tico_feed
from .api_answers.tico import TicoFeed
from .api_contract import api_v2, error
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
        responses={
            "403": error(
                "identity: not a person; forbidden: their Assistant or a personal API token, not the person's session"
            ),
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
    # The person's own chat, in their own session: not an agent's, not read for them by their Assistant, and not by a
    # personal API token, which is that person on every other route but never their private chat.
    if who.role not in ("owner", "human"):
        raise Problem("identity", "Tico's chat is for people", 403)
    if who.via or who.via_token:
        raise Problem("forbidden", "Only the person, signed in, reads their own Tico chat", 403)
    auth: Any = deps.auth
    store: Any = deps.store
    # One snapshot, so the notices' read checks find their rooms, tasks and pages read together (read_cache).
    with store.read_transaction() as c:
        return tico_feed.feed(c, auth, who, days, tz)
