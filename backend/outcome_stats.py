"""Outcome and weekly stats: typed, allowlisted aggregate metrics with no arbitrary SQL.

A bot that studies how the team's work holds up (accepted, canceled, failed) needs the totals, never the rows: an
Assistant proposal belongs to the person it was made for and carries their words, and a tool call's event names who
made it. The owner grants a bot these totals in `registry_metadata` (`outcome-stats-readers`), outside any editable
bot definition, so no bot grants them to itself. A granted bot reads `assistant_actions` and `mcp_calls` via
`GET /api/v2/stats/weekly` and `GET /api/v2/live/stats` without `via`; it still reads no `assistant_actions` row and
writes nothing. Revoking the grant takes all of that away on its next query.
"""

from fastapi import Request

from clients import hubtools

from . import api_routing
from . import models as M
from .api_contract import api_v2
from .api_answers.health import WeeklyStats
from .auth import validate_identity
from .deps import Injected
from .repositories import metadata, save_metadata
from .store import H, Problem

GRANTS = "outcome-stats-readers"
TOOL_NAMES = frozenset(hubtools.BY_NAME)
WEEKLY_METRICS = {
    "runs": ("run_weekly", False, True),
    "rules": ("rule_weekly", False, True),
    "human_decisions": ("human_decisions_weekly", False, False),
    "first_text": ("first_text_weekly", False, False),
    "repeat_asks": ("repeat_ask_weekly", False, False),
    "ask_answers": ("ask_answer_weekly", False, False),
    "assistant_actions": ("assistant_action_weekly", True, False),
    "mcp_calls": ("mcp_call_weekly", True, True),
    "snooze_refusals": ("snooze_refusal_daily", False, True),
}
# A metric counted per day, not per week: `since` and `until` bound its `day`.
DAILY_METRICS = frozenset({"snooze_refusals"})
# The migration that shipped with the snooze limits (task_engine.snooze_limit), whose refusals `store.refused` keeps in
# `refusals`: from the time it was applied, every refused bot snooze is on record. A database made from the baseline
# had it from its start (`applied_at` is `baseline`). Refusals are never deleted.
SNOOZE_LIMITS_MIGRATION = "20261203210802_retire_while_here"
WEEKLY_LIMIT_MAX = 1000


class ReaderSet(M.Contract):
    read: bool


def may_read(c, who):
    """The owner, and a bot the owner granted the totals. A person reads their own proposals in the Assistant."""
    if who.via or who.task_actor:
        return False
    if who.role == "owner":
        return True
    return who.role == "bot" and metadata(c, GRANTS).get(H.actor_id(who.actor)) is True


def require_owner(who):
    """The owner, as themselves: never a bot, Agent Ops or the Assistant acting for them."""
    if who.role != "owner" or not who.is_person_self():
        raise Problem("forbidden", "Only the owner chooses which bots read outcome stats, signed in to Tico", 403)


def readers(c):
    return sorted(slug for slug, on in metadata(c, GRANTS).items() if on is True)


router = api_routing.router()


@router.get(
    "/api/v2/stats/weekly",
    **api_v2(
        "Health",
        "getWeeklyStats",
        "Typed weekly aggregate metrics (runs, rules, human_decisions, first_text, repeat_asks, ask_answers, "
        "assistant_actions, mcp_calls) and daily snooze_refusals (bots' snoozes refused past their limits, by day and "
        "bot, of the refusals the caller may read: the owner's all, a bot's its own; covered says whether every refused "
        "snooze in the range is on record, so no rows is a genuine zero, and covered_since from when, null when "
        "since the database was made), scoped to what the caller may read (assistant_actions and mcp_calls require "
        "owner or an explicit outcome-stats grant)",
        WeeklyStats,
        parameters={
            "metric": "Metric name: runs, rules, human_decisions, first_text, repeat_asks, ask_answers, assistant_actions, mcp_calls, or snooze_refusals",
            "since": "Optional ISO date/time or duration such as 28d: only weeks (days for snooze_refusals) on or after this date",
            "until": "Optional ISO date/time or duration: only weeks (days for snooze_refusals) before this date",
            "bot": "Optional bot id or slug filter (supported for runs, rules, mcp_calls, snooze_refusals)",
            "limit": "At most this many rows, 1 to 1000 (default 200)",
        },
    ),
)
def weekly_stats(
    request: Request,
    deps: Injected,
    metric: str,
    since: str | None = None,
    until: str | None = None,
    bot: str | None = None,
    limit: int = 200,
):
    """Typed weekly aggregate metrics (`runs`, `rules`, `human_decisions`, `first_text`, `repeat_asks`,
    `ask_answers`, `assistant_actions`, `mcp_calls`) and daily `snooze_refusals`, replacing ad-hoc SQL queries over
    derived views. `snooze_refusals` also says whether the whole range is on record (`covered`, `snooze_coverage`):
    the Rules monitor tells a genuine zero from a range with no record by it."""
    from . import sql as hub_sql
    from .views import since_time

    who = request.state.identity
    deps.auth.domain(who)
    spec = WEEKLY_METRICS.get(metric)
    if not spec:
        names = ", ".join(sorted(WEEKLY_METRICS))
        raise Problem("metric", f"metric must be one of: {names}", 422)
    if limit < 1 or limit > WEEKLY_LIMIT_MAX:
        raise Problem("limit", f"limit is between 1 and {WEEKLY_LIMIT_MAX}", 422)
    since_week = None
    if since:
        try:
            since_week = since_time(since)[:10]
        except (Problem, OverflowError, ValueError):
            raise Problem("since", "since is an ISO date/time or a duration such as 28d", 422) from None
    until_week = None
    if until:
        try:
            until_week = since_time(until)[:10]
        except (Problem, OverflowError, ValueError):
            raise Problem("until", "until is an ISO date/time or a duration such as 7d", 422) from None
    view_name, needs_grant, has_bot = spec
    at = "day" if metric in DAILY_METRICS else "week"
    if bot and not has_bot:
        raise Problem("bot", f"bot filter is not supported for metric {metric}", 422)
    with deps.store.read() as c:
        if needs_grant and not may_read(c, who):
            raise Problem(
                "forbidden",
                "Outcome stats are for the owner and bots the owner granted outcome stats",
                403,
            )
        where = []
        params = {}
        if since_week:
            where.append(f"{at} >= :since_week")
            params["since_week"] = since_week
        if until_week:
            where.append(f"{at} < :until_week")
            params["until_week"] = until_week
        if bot:
            resolved = H.resolve_bot(c, bot)
            where.append("bot = :bot")
            params["bot"] = str(resolved["id"]) if resolved else bot
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        statement = f"SELECT * FROM {view_name}{clause} ORDER BY {at} DESC LIMIT {limit + 1}"
        _, seconds = hub_sql.LIMITS[who.role if who.role in hub_sql.LIMITS else "human"]
        conn = hub_sql.connect(
            deps.store.settings.db_path,
            c,
            deps.auth,
            who,
            seconds=seconds,
            statement=statement,
            pool=getattr(request.app.state, "sql_pool", None),
            pool_age=deps.store.pool_age,
            assistant_bot=deps.store.settings.assistant_bot,
        )
        try:
            res = hub_sql.run(conn, statement, params, limit, seconds)
        finally:
            conn.close()
        cols = res["columns"]
        rows = [dict(zip(cols, r, strict=True)) for r in res["rows"]]
        out = {"metric": metric, "rows": rows, "truncated": bool(res["truncated"])}
        if metric == "snooze_refusals":
            out.update(snooze_coverage(c, since_week))
        return out


def snooze_coverage(c, since_day: str | None) -> dict:
    """Whether every refused bot snooze from `since_day` (None: all time) on is on record (`covered`), and from when
    (`covered_since`: when SNOOZE_LIMITS_MIGRATION was applied, None for a database made with it). Not proven is not
    covered: a range that starts before then, or a database with no record of the migration. The time is written once
    and never changes, so it holds for any read of the counts after it."""
    row = c.execute("SELECT applied_at FROM schema_migrations WHERE version=?", (SNOOZE_LIMITS_MIGRATION,)).fetchone()
    if row is None:
        return {"covered": False, "covered_since": None}
    if row[0] == "baseline":
        return {"covered": True, "covered_since": None}
    covered_since = str(row[0])
    covered = since_day is not None and f"{since_day}T00:00:00" >= covered_since[:19]
    return {"covered": covered, "covered_since": covered_since}


@router.get("/api/v2/outcome-stats/readers")
def outcome_readers(request: Request, deps: Injected):
    """The bots that may read outcome stats (counts by week, status and tool; never a row). The owner."""
    who = request.state.identity
    deps.auth.domain(who)
    require_owner(who)
    with deps.store.read() as c:
        return {"readers": readers(c)}


@router.put("/api/v2/outcome-stats/readers/{slug}")
def outcome_reader_set(request: Request, slug: str, body: ReaderSet, deps: Injected):
    """Grant (`read: true`) or revoke (`read: false`) one bot's read of outcome stats. The owner's own click."""
    who = request.state.identity
    deps.auth.domain(who)
    require_owner(who)
    with deps.store.transaction() as c:
        validate_identity(c, who)
        require_owner(deps.auth.fresh_identity(c, who))
        slug = (H.resolve_bot(c, slug) or {}).get("id", slug)
        if not H.bot(c, slug):
            raise Problem("not_found", "No bot " + slug, 404)
        grants = metadata(c, GRANTS)
        if (grants.get(slug) is True) != body.read:
            if body.read:
                grants[slug] = True
            else:
                grants.pop(slug, None)
            save_metadata(c, GRANTS, grants)
            H.event(c, who.actor, "outcome_stats.granted" if body.read else "outcome_stats.revoked", "bot:" + slug, {})
        return {"readers": readers(c)}
