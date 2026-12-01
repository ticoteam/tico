# pyright: strict
"""What Tico's chat draws for the caller beside its own messages, a day at a time in the caller's time zone
(paradigms P16): the tasks they asked for that someone else finished, and the notices they were sent where there is no
chat to send them in (a spending limit, a stuck setup, GitHub, the bookkeeper: the `notice` rooms).

A finished task is one of three tiers. Housekeeping (`tasks.routine`, or the `dream` label) is silent (T5): never
counted, never drawn. Of the rest, the first MINE_PER_DAY of a day get their own line (T3), and every one after them
folds into the day's group (T4, "✓ 14 done today ›"), counted here, not from what a client happened to read. A notice
is a group of its own per day (T4, "3 notices today ›"), except the one that stands for a hold the person can lift
now: that is a blocker (T2, a card with Fix, also in For you), read from the live state (views_needs.notice_items),
never from the message, so it clears by itself when the period turns over or the limit is raised. Only the 100% alert of
that very hold (its bot, period and window) is drawn as the blocker; every other notice about the bot stays news.

Only what the caller may read: tasks through auth.task_sql, and notices addressed to them that pass the message read
check (thread_api.require_message_read: the thread, and any private task or page the notice names). Every list is
capped (ITEMS_PER_GROUP); a task count is the whole day, a notice count the readable among its newest NOTICE_SCAN.
Both reads seek a partial index by date (migration 20261201023205_tico_feed_indexes)."""

from datetime import date, datetime, time, timedelta, timezone
from typing import Any, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .store import H as hubdb, Problem

H: Any = hubdb

DAYS = 14  # days read when the caller does not say
MAX_DAYS = 31
MINE_PER_DAY = 3  # a day's finished tasks that get their own line (T3); the rest fold into its group
ITEMS_PER_GROUP = 50  # a group's rows sent; its count is all of them
NOTICE_SCAN = 200  # a day's newest notices read and checked one by one; its count is the readable among them
TITLE_CHARS = 200
NOTICE_CHARS = 400
DREAM = "dream"  # backend/dream.py LABEL

# A task the person asked someone else for, not housekeeping. `visible` (auth.task_sql) names columns without a prefix.
_DONE = (
    "status='done' AND requester_id=? AND (owner_id IS NULL OR owner_id<>?) AND routine=0 "
    "AND NOT EXISTS (SELECT 1 FROM task_tags tt JOIN tags g ON g.id=tt.tag_id WHERE tt.task_id=tasks.id AND g.key=?) "
    "AND done_at>=? AND done_at<?"
)
# A live notice to the person in a room with no chat of its own: a notice room, whoever sent it. The terms on `m` are
# the partial index's (messages_live_notices), so a day is one range seek on it.
_NOTICES = (
    "FROM messages m JOIN conversations cv ON cv.id=m.conversation_id "
    "WHERE m.recipient_id=? AND m.kind='notice' AND m.deleted_at IS NULL AND m.hidden_at IS NULL "
    "AND m.superseded_at IS NULL AND m.created_at>=? AND m.created_at<? AND cv.kind='notice'"
)

# A hold drawn as a blocker: (bot, period, window), the window being the period's first moment, as the alert records it.
Hold = tuple[str, str, str]


def zone(name: str | None) -> ZoneInfo:
    """The caller's time zone by its IANA name, UTC when none is given; a name nobody knows is refused."""
    try:
        return ZoneInfo(name or "UTC")
    except (ZoneInfoNotFoundError, ValueError) as e:
        raise Problem("validation", f"Unknown time zone {name!r}", 422) from e


def _iso(at: datetime) -> str:
    """The moment as the database writes one (H.now): UTC, microseconds, Z."""
    return at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


def _clip(text: Any, n: int) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def _days(tz: ZoneInfo, days: int, now: datetime) -> list[tuple[date, str, str]]:
    """Each day of the window, newest first: (its date, its first moment, the next day's first moment), in UTC."""
    today = now.astimezone(tz).date()
    out: list[tuple[date, str, str]] = []
    for back in range(days):
        day = today - timedelta(days=back)
        begin = datetime.combine(day, time.min, tzinfo=tz)
        end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=tz)
        out.append((day, _iso(begin), _iso(end)))
    return out


def _task(row: Any) -> dict[str, Any]:
    return {
        "id": row["id"],
        "number": row["number"],
        "title": _clip(row["title"], TITLE_CHARS),
        "done_at": row["done_at"],
    }


def _holds(blockers: list[dict[str, Any]]) -> set[Hold]:
    """The spending holds that are blockers now, each by its bot, period and window (`since`, the period's start)."""
    out: set[Hold] = set()
    for b in blockers:
        notice = b.get("notice")
        if isinstance(notice, dict):
            held = cast("dict[str, Any]", notice)
            out.add((str(held.get("bot") or ""), str(held.get("period") or ""), str(b.get("since") or "").rstrip("Z")))
    return out


def _held_notice(refs: dict[str, Any], holds: set[Hold]) -> bool:
    """Whether a notice is the 100% alert of a hold drawn as its blocker now: the same bot, period and window."""
    if refs.get("notice") != "usage_limit" or refs.get("level") != 100:
        return False
    return (str(refs.get("bot") or ""), str(refs.get("period") or ""), str(refs.get("window") or "")) in holds


def _blocker(item: dict[str, Any]) -> dict[str, Any]:
    notice = cast("dict[str, Any]", item.get("notice") or {})
    return {
        "id": item["id"],
        "line": _clip(item.get("line"), NOTICE_CHARS),
        "since": item.get("since") or "",
        "until": item.get("until") or "",
        "from_id": item.get("from_id"),
        "bot": notice.get("bot"),
        "period": notice.get("period"),
    }


def _refs(raw: Any) -> dict[str, Any]:
    found = H._json(raw, {})  # pyright: ignore[reportPrivateUsage] - hubdb's own JSON reader, as every module uses it
    return cast("dict[str, Any]", found) if isinstance(found, dict) else {}


def _done(
    c: Any, visible: str, me: str, begin: str, end: str
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """A day's finished tasks: its first MINE_PER_DAY (their own lines, which never fold away as more finish after
    them), the newest ITEMS_PER_GROUP of the rest, oldest first, and how many the rest are."""
    args = (me, me, DREAM, begin, end)
    finished = c.execute(f"SELECT count(*) FROM tasks WHERE {_DONE} AND ({visible})", args).fetchone()[0]
    if not finished:
        return [], [], 0
    cols = "SELECT id, number, title, done_at FROM tasks"
    first = c.execute(f"{cols} WHERE {_DONE} AND ({visible}) ORDER BY done_at, id LIMIT ?", (*args, MINE_PER_DAY))
    mine = [_task(r) for r in first.fetchall()]
    if finished <= len(mine):
        return mine, [], 0
    marks = ",".join("?" * len(mine))
    newest = c.execute(
        f"{cols} WHERE {_DONE} AND ({visible}) AND id NOT IN ({marks}) ORDER BY done_at DESC, id DESC LIMIT ?",
        (*args, *(t["id"] for t in mine), ITEMS_PER_GROUP),
    ).fetchall()
    return mine, [_task(r) for r in reversed(newest)], finished - len(mine)


def _readable(c: Any, auth: Any, who: Any, message_id: str) -> bool:
    """Whether `who` reads the stored message as GET /api/v2/messages/{id} would let them: its thread, and any private
    task or page it names. Losing access to either hides the notice."""
    from . import thread_api

    route: Any = thread_api
    try:
        route.require_message_read(c, auth, who, H.message(c, message_id))
    except Problem:
        return False
    return True


def _notices(c: Any, auth: Any, who: Any, begin: str, end: str, holds: set[Hold]) -> tuple[list[dict[str, Any]], int]:
    """A day's notices to the person that they read, the newest ITEMS_PER_GROUP oldest first, and how many: all but the
    alert that stands for a blocker now (drawn as the blocker), among the day's newest NOTICE_SCAN."""
    rows = c.execute(
        f"SELECT m.id, m.body, m.created_at, m.sender_id, m.refs {_NOTICES} ORDER BY m.created_at DESC, m.id DESC LIMIT ?",
        (str(who.actor), begin, end, NOTICE_SCAN),
    ).fetchall()
    kept = [r for r in rows if not _held_notice(_refs(r["refs"]), holds) and _readable(c, auth, who, r["id"])]
    notes = [
        {"id": r["id"], "line": _clip(r["body"], NOTICE_CHARS), "at": r["created_at"], "from_id": r["sender_id"]}
        for r in reversed(kept[:ITEMS_PER_GROUP])
    ]
    return notes, len(kept)


def feed(
    c: Any, auth: Any, who: Any, days: int = DAYS, tz: str | None = None, now: datetime | None = None
) -> dict[str, Any]:
    """{tz, days: [{day, mine, done, notices}], blockers}: days newest first, a day with nothing to draw left out."""
    from . import views_needs

    place = zone(tz)
    me = str(who.actor)
    visible = auth.task_sql(c, who)
    blockers = views_needs.notice_items(c, auth, who)
    holds = _holds(blockers)
    out: list[dict[str, Any]] = []
    for day, begin, end in _days(place, max(1, min(MAX_DAYS, days)), now or datetime.now(timezone.utc)):
        mine, rest, folded = _done(c, visible, me, begin, end)
        notes, noted = _notices(c, auth, who, begin, end, holds)
        if not (mine or rest or notes):
            continue
        out.append(
            {
                "day": day.isoformat(),
                "mine": mine,
                # a group sits at its newest row, among that day's messages
                "done": {"count": folded, "at": rest[-1]["done_at"], "tasks": rest} if rest else None,
                "notices": {"count": noted, "at": notes[-1]["at"], "items": notes} if notes else None,
            }
        )
    return {"tz": place.key, "days": out, "blockers": [_blocker(b) for b in blockers]}
