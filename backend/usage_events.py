# pyright: strict
"""Usage events: a row each time a person uses a feature the team measures, so its use can be counted later.

- `POST /api/v2/usage-events` records one event for the signed-in person: `name` from NAMES and `surface`, web or
  desktop. A bot is refused (`views.human_only`): the measures count what people do.

Only the names in NAMES are taken, so a client cannot fill the table with anything else. Nothing reads the rows over
the API yet: the measure reads the table.
"""

import sqlite3
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Literal, cast

from fastapi import Request

from . import hubdb as _hubdb_untyped
from . import views as _views_untyped
from .api_contract import api_v2
from .models import Contract

if TYPE_CHECKING:
    from fastapi import FastAPI

    from .auth import Identity

_hubdb: Any = _hubdb_untyped
_views: Any = _views_untyped
now = cast("Callable[[], str]", _hubdb.now)
new_id = cast("Callable[[], str]", _hubdb.new_id)
human_only = cast("Callable[[Identity], None]", _views.human_only)
Mutate = Callable[[Request, Contract, Callable[[sqlite3.Connection], dict[str, Any]]], Any]

# chat_window.opened: an agent's chat opened in its own window (web/src/desktop/index.ts openChatWindow)
Name = Literal["chat_window.opened"]


class UsageEventCreate(Contract):
    name: Name
    surface: Literal["web", "desktop"]


def install(app: "FastAPI", mutate: Mutate) -> None:
    @app.post(
        "/api/v2/usage-events",
        **api_v2(
            "Usage events", "addUsageEvent", "Record that you used a feature the team measures", "UsageEventRecorded"
        ),
    )
    def usage_event(request: Request, body: UsageEventCreate):
        who: Identity = request.state.identity
        human_only(who)

        def work(c: sqlite3.Connection) -> dict[str, Any]:
            row = {"id": new_id(), "name": body.name, "surface": body.surface, "created_at": now()}
            c.execute(
                "INSERT INTO usage_events(id, actor_id, name, surface, created_at) VALUES(?,?,?,?,?)",
                (row["id"], who.actor, row["name"], row["surface"], row["created_at"]),
            )
            return row

        return mutate(request, body, work)
