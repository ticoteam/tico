# pyright: strict
"""The answer of Tico's chat feed (GET /api/v2/assistant/feed, backend/tico_feed.py)."""

from __future__ import annotations

from typing import TypedDict

from ._base import answer


@answer
class TicoFeedTask(TypedDict):
    id: str
    number: int | None
    title: str
    done_at: str
    owner_id: str | None
    """Who held it as it finished: the face on its ✓ line"""


@answer
class TicoFeedDone(TypedDict):
    count: int
    """Every task of the day that folds into the group, more than `tasks` holds when the day had more"""
    at: str
    """When the newest of them finished: where the group sits among the day's messages"""
    tasks: list[TicoFeedTask]


@answer
class TicoFeedNotice(TypedDict):
    id: str
    line: str
    at: str
    from_id: str | None


@answer
class TicoFeedNotices(TypedDict):
    count: int
    at: str
    items: list[TicoFeedNotice]


@answer
class TicoFeedDay(TypedDict):
    day: str
    """The date in the caller's time zone, YYYY-MM-DD"""
    mine: list[TicoFeedTask]
    """The day's first three finished tasks the caller asked for: a line each"""
    done: TicoFeedDone | None
    notices: TicoFeedNotices | None


@answer
class TicoFeedBlocker(TypedDict):
    id: str
    """The For you item it is (Needs-you `notice`)"""
    line: str
    since: str
    until: str
    """When it clears by itself"""
    from_id: str | None
    bot: str | None
    """The held bot's slug, whose limit the caller raises"""
    period: str | None
    """The limit that holds it (per_30m, hourly, daily, weekly or monthly): the field Fix opens"""


@answer
class TicoFeed(TypedDict):
    tz: str
    days: list[TicoFeedDay]
    """Newest first; a day with nothing to draw is left out"""
    blockers: list[TicoFeedBlocker]
