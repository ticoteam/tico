# pyright: strict
"""A person's or a bot's own preferences: GET and POST /api/v2/preferences/{key}. Each actor reads and writes only its
own. The server checks the values of the keys it acts on: the web's Send way, meetings' auto share, and the pages whose
first-visit intro a person has had."""

import json
import re
from typing import Any, cast

from fastapi import Request

from . import api_routing
from . import models as M
from . import task_privacy
from . import views as views_module
from .store import H as hubdb, Problem, encode
from .api_contract import api_v2
from .deps import Injected

H: Any = hubdb
views: Any = views_module
privacy: Any = task_privacy

# The defers the web's Send can keep (preference compose.send_way): the durations its menu offers (ui/app/pill.ts).
SEND_WAY_DEFERS = frozenset("defer:" + f for f in ("30m", "1h", "4h", "24h", "2d", "7d", "never"))


# The keys a client keeps here: the web's (ui/app: pill, rails, sidebar, tasks-page, task-list, pipeline-rail) and
# meetings' auto share. Every other row in `preferences` is the server's own
# (getting started, the changelog, the Librarian's setup, ...) and is written only by its module.
KEYS = frozenset(
    {
        "compose.send_way",
        "ui.rails",
        "org.history",
        "org.mine",
        "tasks.view",
        "tasks.pins",
        "pipeline.rail_hidden",
        "meetings.auto_share",
        "approvals.agents",
        "ui.tracker_seen_at",
        "intros.seen",
    }
)
MAX_BYTES = 4096
# A page key in web/src/tico/intros.ts INTROS: lower case words joined by dashes.
INTRO_PAGE = re.compile(r"[a-z][a-z-]{0,39}")
INTRO_PAGES = 64


def known(key: str) -> None:
    if key.startswith("assistant."):
        raise Problem("forbidden", "Your Assistant's settings are set in Settings > Account", 403)
    if key not in KEYS:
        raise Problem("key", "No such preference", 422)


def check(who: Any, key: str, value: object) -> None:
    """Refuse a key or a value the server does not keep."""
    known(key)
    if len(encode(value).encode()) > MAX_BYTES:
        raise Problem("validation", f"A preference is at most {MAX_BYTES} bytes", 422)
    if key == "meetings.auto_share":
        views.human_only(who)
        if not isinstance(value, bool):
            raise Problem("validation", "meetings.auto_share is a boolean", 422)
    # Whether this person's paired agents and API tokens may approve OKs and outbound sends on their behalf (default True).
    # Changeable in the web UI as well as by the person's own agent or API token; never by standalone bots.
    if key == "approvals.agents":
        if who.role not in ("owner", "human") or not str(who.actor).startswith("human:"):
            raise Problem("forbidden", "Only a person or their agent can change approvals.agents", 403)
        if not isinstance(value, bool):
            raise Problem("validation", "approvals.agents is a boolean", 422)
    # The way the web's Send goes (ui/app/pill.ts): read by any client; sends that name no delivery ignore it.
    if key == "compose.send_way" and not (
        value in ("steer", "queue") or isinstance(value, str) and value in SEND_WAY_DEFERS
    ):
        raise Problem("validation", "compose.send_way is steer, queue or defer:<30m|1h|4h|24h|2d|7d|never>", 422)
    # When the person last opened Tico's tracker (web/src/tico/Tracker.tsx): Back counts what finished since.
    if key == "ui.tracker_seen_at":
        at = H.parse_ts(value) if isinstance(value, str) else None
        if at is None or at.tzinfo is None:
            raise Problem("validation", "ui.tracker_seen_at is an ISO-8601 date/time with a timezone", 422)
    # The pages whose first-visit intro played for this person (web/src/tico/Intro.tsx), each with when: a person's
    # own, as agents get no intros. A write adds its pages to those kept (`seen_union`).
    if key == "intros.seen":
        views.human_only(who)
        if not isinstance(value, dict) or len(cast(dict[str, object], value)) > INTRO_PAGES:
            raise Problem("validation", f"intros.seen is an object of at most {INTRO_PAGES} pages", 422)
        for page, at in cast(dict[str, object], value).items():
            when = H.parse_ts(at) if isinstance(at, str) else None
            if not INTRO_PAGE.fullmatch(page) or when is None or when.tzinfo is None:
                raise Problem("validation", "intros.seen maps a page to an ISO-8601 date/time with a timezone", 422)


def seen_union(c: Any, actor: str, value: dict[str, str]) -> dict[str, str]:
    """intros.seen as kept after a write: the pages already kept, each at its first time, and the new ones. Two tabs
    opening two pages each send their own page, and neither loses the other's."""
    row = c.execute("SELECT value FROM preferences WHERE actor=? AND key='intros.seen'", (actor,)).fetchone()
    old = json.loads(row[0]) if row else None
    kept: dict[str, str] = {**value, **(cast(dict[str, str], old) if isinstance(old, dict) else {})}
    if len(kept) > INTRO_PAGES:
        raise Problem("validation", f"intros.seen keeps at most {INTRO_PAGES} pages", 422)
    return kept


router = api_routing.router()


@router.get(
    "/api/v2/preferences/{key}",
    **api_v2(
        "Team",
        "getPreference",
        "One of your own preferences (the keys clients keep: compose.send_way, ui.rails, org.history, org.mine, tasks.view, tasks.pins, pipeline.rail_hidden, meetings.auto_share, approvals.agents, ui.tracker_seen_at, intros.seen); null when unset",
        "PreferenceValue",
    ),
)
def preference(request: Request, key: str, deps: Injected) -> dict[str, Any]:
    """One of the caller's own preferences; null when it has none."""
    auth: Any = deps.auth
    store: Any = deps.store
    who: Any = request.state.identity
    auth.domain(who)
    known(key)
    with store.read() as c:
        row = c.execute("SELECT value FROM preferences WHERE actor=? AND key=?", (who.actor, key)).fetchone()
        return {"key": key, "value": json.loads(row[0]) if row else None}


@router.post(
    "/api/v2/preferences/{key}",
    **api_v2(
        "Team",
        "setPreference",
        "Keep one of your own preferences; a value is at most 4 KB (intros.seen adds its pages to those kept)",
        "PreferenceValue",
    ),
)
def set_preference(request: Request, key: str, body: M.Preference, deps: Injected) -> Any:
    """Keep one of the caller's own preferences."""
    auth: Any = deps.auth
    store: Any = deps.store
    who: Any = request.state.identity
    # The model's bare dict | list (its OpenAPI shape) reads as partially unknown: any JSON value is kept.
    value: Any = cast(Any, body).value
    auth.domain(who)
    check(who, key, value)
    if not request.headers.get("idempotency-key"):
        # An unchanged value (a page re-saving what it read) answers from a read: no writer wait.
        with store.read() as c:
            same = c.execute(
                "SELECT 1 FROM preferences WHERE actor=? AND key=? AND value=?",
                (who.actor, key, encode(value)),
            ).fetchone()
            if same:
                privacy.guard_write(c, getattr(request.state, "privacy_source", who), request.url.path, auth)
        if same:
            return {"key": key, "value": value}

    def work(c: Any) -> dict[str, Any]:
        at = H.now()
        kept = seen_union(c, who.actor, value) if key == "intros.seen" else value
        c.execute(
            "INSERT INTO preferences(actor,key,value,updated_at) VALUES(?,?,?,?) "
            "ON CONFLICT(actor,key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (who.actor, key, encode(kept), at),
        )
        return {"key": key, "value": kept}

    return deps.mutate(request, body, work)
