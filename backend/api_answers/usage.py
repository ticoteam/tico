# pyright: strict
"""The answers of the Usage routes (backend/usage.py)."""

from __future__ import annotations

from typing import Annotated, Literal, NotRequired, TypedDict

from pydantic import Field

from ._base import answer


@answer
class UsageFigures(TypedDict):
    runs: int
    input_tokens: int
    """Uncached input tokens, without cache writes (a run whose runner did not count cache writes apart includes them)"""
    cached_tokens: int
    """Input tokens read from the provider's cache"""
    cache_write_tokens: int
    """Input tokens written to the provider's prompt cache (Claude, pi); 0 for runtimes that report none (Codex, Gemini, Antigravity) and for runs from before they were counted apart"""
    output_tokens: int
    est_cost_usd: float | None
    """List-price estimate for runs billed by API key; null when every such run used a model with no list price"""
    subscription_equiv_usd: float
    """What runs on a ChatGPT or Claude sign-in would cost through the API: not money spent, never added to est_cost_usd"""
    unpriced_runs: int
    """Runs with tokens on a model with no list price"""
    low_estimate_runs: int
    """Priced runs whose estimate may be low: the model charges more for long prompts and the runner did not report every request's tokens"""
    empty_runs: int
    """Runs that changed nothing: no write Tico counts"""
    empty_usd: float
    """API-equivalent spend of the runs that changed nothing (estimate plus subscription), exact to the nano-dollar (1e-9 USD) and unrounded, so rows add up to the totals"""
    cold_runs: int
    """Cold starts: runs that resumed a session more than an hour after the bot's last run on the same task settled, measured to the run's start. The rule is elapsed time; past the provider's 1-hour cache, the prompt is likely written to the cache again"""
    cold_usd: float
    """API-equivalent spend of the cold starts, each whole run (estimate plus subscription), exact to the nano-dollar (1e-9 USD) and unrounded, so rows add up to the totals"""
    cold_cache_write_tokens: int
    """Cache-write tokens the cold starts' runners reported (0 where the runtime reports none)"""


# Every row has the usage figures and `share`, its part of the total (estimate plus API-equivalent).
@answer
class UsageRow(TypedDict):
    """By bot: bot, name, department and limit; by day: day; by hour: hour, its UTC start (YYYY-MM-DDTHH:00:00Z), every hour of the window up to now in order, empty ones as zeros; by routine: routine (null for runs that came from none), title, bot and name (null with it); by task: value and name (its title, 'A private task', or null and 'Chats and other runs' for runs with none); by harness, model, effort or subscription: value (null when not recorded) and name"""

    runs: int
    input_tokens: int
    """Uncached input tokens, without cache writes (a run whose runner did not count cache writes apart includes them)"""
    cached_tokens: int
    """Input tokens read from the provider's cache"""
    cache_write_tokens: int
    """Input tokens written to the provider's prompt cache (Claude, pi); 0 for runtimes that report none (Codex, Gemini, Antigravity) and for runs from before they were counted apart"""
    output_tokens: int
    est_cost_usd: float | None
    """List-price estimate for runs billed by API key; null when every such run used a model with no list price"""
    subscription_equiv_usd: float
    """What runs on a ChatGPT or Claude sign-in would cost through the API: not money spent, never added to est_cost_usd"""
    unpriced_runs: int
    """Runs with tokens on a model with no list price"""
    low_estimate_runs: int
    """Priced runs whose estimate may be low: the model charges more for long prompts and the runner did not report every request's tokens"""
    empty_runs: int
    """Runs that changed nothing: no write Tico counts"""
    empty_usd: float
    """API-equivalent spend of the runs that changed nothing (estimate plus subscription), exact to the nano-dollar (1e-9 USD) and unrounded, so rows add up to the totals"""
    cold_runs: int
    """Cold starts: runs that resumed a session more than an hour after the bot's last run on the same task settled, measured to the run's start. The rule is elapsed time; past the provider's 1-hour cache, the prompt is likely written to the cache again"""
    cold_usd: float
    """API-equivalent spend of the cold starts, each whole run (estimate plus subscription), exact to the nano-dollar (1e-9 USD) and unrounded, so rows add up to the totals"""
    cold_cache_write_tokens: int
    """Cache-write tokens the cold starts' runners reported (0 where the runtime reports none)"""
    share: float
    bot: NotRequired[str | None]
    name: NotRequired[str | None]
    department: NotRequired[str | None]
    limit: NotRequired[UsageLimitView]
    day: NotRequired[str]
    hour: NotRequired[str]
    routine: NotRequired[str | None]
    title: NotRequired[str]
    value: NotRequired[str | None]


@answer
class UsageValueRow(TypedDict):
    runs: int
    input_tokens: int
    """Uncached input tokens, without cache writes (a run whose runner did not count cache writes apart includes them)"""
    cached_tokens: int
    """Input tokens read from the provider's cache"""
    cache_write_tokens: int
    """Input tokens written to the provider's prompt cache (Claude, pi); 0 for runtimes that report none (Codex, Gemini, Antigravity) and for runs from before they were counted apart"""
    output_tokens: int
    est_cost_usd: float | None
    """List-price estimate for runs billed by API key; null when every such run used a model with no list price"""
    subscription_equiv_usd: float
    """What runs on a ChatGPT or Claude sign-in would cost through the API: not money spent, never added to est_cost_usd"""
    unpriced_runs: int
    """Runs with tokens on a model with no list price"""
    low_estimate_runs: int
    """Priced runs whose estimate may be low: the model charges more for long prompts and the runner did not report every request's tokens"""
    empty_runs: int
    """Runs that changed nothing: no write Tico counts"""
    empty_usd: float
    """API-equivalent spend of the runs that changed nothing (estimate plus subscription), exact to the nano-dollar (1e-9 USD) and unrounded, so rows add up to the totals"""
    cold_runs: int
    """Cold starts: runs that resumed a session more than an hour after the bot's last run on the same task settled, measured to the run's start. The rule is elapsed time; past the provider's 1-hour cache, the prompt is likely written to the cache again"""
    cold_usd: float
    """API-equivalent spend of the cold starts, each whole run (estimate plus subscription), exact to the nano-dollar (1e-9 USD) and unrounded, so rows add up to the totals"""
    cold_cache_write_tokens: int
    """Cache-write tokens the cold starts' runners reported (0 where the runtime reports none)"""
    value: str | None
    name: str
    share: float


# A bot's top routines; `share` only where rows are grouped by routine.
@answer
class UsageRoutineRow(TypedDict):
    runs: int
    input_tokens: int
    """Uncached input tokens, without cache writes (a run whose runner did not count cache writes apart includes them)"""
    cached_tokens: int
    """Input tokens read from the provider's cache"""
    cache_write_tokens: int
    """Input tokens written to the provider's prompt cache (Claude, pi); 0 for runtimes that report none (Codex, Gemini, Antigravity) and for runs from before they were counted apart"""
    output_tokens: int
    est_cost_usd: float | None
    """List-price estimate for runs billed by API key; null when every such run used a model with no list price"""
    subscription_equiv_usd: float
    """What runs on a ChatGPT or Claude sign-in would cost through the API: not money spent, never added to est_cost_usd"""
    unpriced_runs: int
    """Runs with tokens on a model with no list price"""
    low_estimate_runs: int
    """Priced runs whose estimate may be low: the model charges more for long prompts and the runner did not report every request's tokens"""
    empty_runs: int
    """Runs that changed nothing: no write Tico counts"""
    empty_usd: float
    """API-equivalent spend of the runs that changed nothing (estimate plus subscription), exact to the nano-dollar (1e-9 USD) and unrounded, so rows add up to the totals"""
    cold_runs: int
    """Cold starts: runs that resumed a session more than an hour after the bot's last run on the same task settled, measured to the run's start. The rule is elapsed time; past the provider's 1-hour cache, the prompt is likely written to the cache again"""
    cold_usd: float
    """API-equivalent spend of the cold starts, each whole run (estimate plus subscription), exact to the nano-dollar (1e-9 USD) and unrounded, so rows add up to the totals"""
    cold_cache_write_tokens: int
    """Cache-write tokens the cold starts' runners reported (0 where the runtime reports none)"""
    routine: str | None
    title: str
    bot: str | None
    name: str | None
    share: NotRequired[float]


@answer
class UsageDimensions(TypedDict):
    harness: list[str]
    model: list[str]
    effort: list[str]
    subscription: list[str]


@answer
class UsageDimensionLabels(TypedDict):
    subscription: dict[str, str]


@answer
class UsageDaily(TypedDict):
    runs: int
    input_tokens: int
    """Uncached input tokens, without cache writes (a run whose runner did not count cache writes apart includes them)"""
    cached_tokens: int
    """Input tokens read from the provider's cache"""
    cache_write_tokens: int
    """Input tokens written to the provider's prompt cache (Claude, pi); 0 for runtimes that report none (Codex, Gemini, Antigravity) and for runs from before they were counted apart"""
    output_tokens: int
    est_cost_usd: float | None
    """List-price estimate for runs billed by API key; null when every such run used a model with no list price"""
    subscription_equiv_usd: float
    """What runs on a ChatGPT or Claude sign-in would cost through the API: not money spent, never added to est_cost_usd"""
    unpriced_runs: int
    """Runs with tokens on a model with no list price"""
    low_estimate_runs: int
    """Priced runs whose estimate may be low: the model charges more for long prompts and the runner did not report every request's tokens"""
    empty_runs: int
    """Runs that changed nothing: no write Tico counts"""
    empty_usd: float
    """API-equivalent spend of the runs that changed nothing (estimate plus subscription), exact to the nano-dollar (1e-9 USD) and unrounded, so rows add up to the totals"""
    cold_runs: int
    """Cold starts: runs that resumed a session more than an hour after the bot's last run on the same task settled, measured to the run's start. The rule is elapsed time; past the provider's 1-hour cache, the prompt is likely written to the cache again"""
    cold_usd: float
    """API-equivalent spend of the cold starts, each whole run (estimate plus subscription), exact to the nano-dollar (1e-9 USD) and unrounded, so rows add up to the totals"""
    cold_cache_write_tokens: int
    """Cache-write tokens the cold starts' runners reported (0 where the runtime reports none)"""
    day: str


@answer
class UsageTasksMore(TypedDict):
    runs: int
    input_tokens: int
    """Uncached input tokens, without cache writes (a run whose runner did not count cache writes apart includes them)"""
    cached_tokens: int
    """Input tokens read from the provider's cache"""
    cache_write_tokens: int
    """Input tokens written to the provider's prompt cache (Claude, pi); 0 for runtimes that report none (Codex, Gemini, Antigravity) and for runs from before they were counted apart"""
    output_tokens: int
    est_cost_usd: float | None
    """List-price estimate for runs billed by API key; null when every such run used a model with no list price"""
    subscription_equiv_usd: float
    """What runs on a ChatGPT or Claude sign-in would cost through the API: not money spent, never added to est_cost_usd"""
    unpriced_runs: int
    """Runs with tokens on a model with no list price"""
    low_estimate_runs: int
    """Priced runs whose estimate may be low: the model charges more for long prompts and the runner did not report every request's tokens"""
    empty_runs: int
    """Runs that changed nothing: no write Tico counts"""
    empty_usd: float
    """API-equivalent spend of the runs that changed nothing (estimate plus subscription), exact to the nano-dollar (1e-9 USD) and unrounded, so rows add up to the totals"""
    cold_runs: int
    """Cold starts: runs that resumed a session more than an hour after the bot's last run on the same task settled, measured to the run's start. The rule is elapsed time; past the provider's 1-hour cache, the prompt is likely written to the cache again"""
    cold_usd: float
    """API-equivalent spend of the cold starts, each whole run (estimate plus subscription), exact to the nano-dollar (1e-9 USD) and unrounded, so rows add up to the totals"""
    cold_cache_write_tokens: int
    """Cache-write tokens the cold starts' runners reported (0 where the runtime reports none)"""
    count: int


@answer
class UsageLimitViewSource(TypedDict):
    per_30m: Literal["bot", "company"] | None
    hourly: Literal["bot", "company"] | None
    daily: Literal["bot", "company"] | None
    weekly: Literal["bot", "company"] | None
    monthly: Literal["bot", "company"] | None


@answer
class UsageLimitViewBlockedBy(TypedDict):
    scope: str
    name: NotRequired[str]
    period: str
    spent: NotRequired[float | None]
    limit: NotRequired[float | None]
    budget_id: NotRequired[str]
    until: NotRequired[str]


@answer
class UsageDefaultViewDefault(TypedDict):
    per_30m_usd: float | None
    hourly_usd: float | None
    daily_usd: float | None
    weekly_usd: float | None
    monthly_usd: float | None
    count_subscription: bool


@answer
class UsageDefaultView(TypedDict):
    default: UsageDefaultViewDefault


@answer
class UsagePoolLimit(TypedDict):
    scope: str
    """company or group:<id>"""
    limit: UsagePoolView


@answer
class UsageLimitsPools(TypedDict):
    company: UsagePool | None
    groups: dict[str, UsagePool]


@answer
class UsageLimits(TypedDict):
    default: UsageDefaultViewDefault
    may_edit_default: bool
    pools: UsageLimitsPools | None
    """Owner and administrators: company and groups, {id: UsagePool with name and parent}. A lead who is not an administrator: company null and only the groups it leads and those below, each with may_edit true. Anyone else: null"""
    leads: list[str]
    """The groups the caller leads (none for an administrator)"""
    bots: dict[str, UsageLimitView]


@answer
class BotUsageLimit(TypedDict):
    bot: str
    limit: UsageLimitView


@answer
class QueuePurgeResult(TypedDict):
    scope: str
    """company, or group:<id>"""
    cancelled: int
    kept_people: int
    still_running: int


UsageLimitViewSpent = answer(
    TypedDict(
        "UsageLimitViewSpent",
        {
            "30m": float,
            "hour": float,
            "day": float,
            "week": float,
            "month": float,
        },
    )
)


UsageLimitView = answer(
    TypedDict(
        "UsageLimitView",
        {
            "per_30m_usd": float | None,
            "hourly_usd": float | None,
            "daily_usd": float | None,
            "weekly_usd": float | None,
            "monthly_usd": float | None,
            "source": Annotated[
                UsageLimitViewSource, Field(description="Where each cap comes from: bot, company or null")
            ],
            "30m_spent": float | None,
            "hour_spent": float | None,
            "day_spent": float | None,
            "week_spent": float | None,
            "month_spent": float | None,
            "spent": Annotated[
                UsageLimitViewSpent,
                Field(
                    description="What the bot has spent in each window, capped or not: {30m, hour, day, week, month: usd}; the <period>_spent fields are set only under a limit for that period"
                ),
            ],
            "percent": Annotated[int, Field(description="The highest share of one of the bot's own limits reached")],
            "blocked": Annotated[
                Literal["per_30m", "hourly", "daily", "weekly", "monthly", "quarterly", "yearly", "budget"] | None,
                Field(
                    description="Set while a limit is met, the bot's own, a pool's or a Finance budget's (quarterly, yearly, or budget for a one-time budget): the bot takes no new job"
                ),
            ],
            "blocked_by": Annotated[
                UsageLimitViewBlockedBy | None,
                Field(
                    description="Whose limit holds the bot: scope (bot, company, group:<id> or budget), name (a pool's or budget's), period, until for a budget (\"\" when it never turns over), and spent and limit (a pool's to the owner and administrators only)"
                ),
            ],
            "own_per_30m_usd": float | None,
            "own_hourly_usd": float | None,
            "own_daily_usd": float | None,
            "own_weekly_usd": float | None,
            "own_monthly_usd": float | None,
            "may_edit": bool,
            "pools": Annotated[
                list[str],
                Field(description="The capped pools it counts against, nearest group first: group:<id>, then company"),
            ],
        },
    )
)


Usage = answer(
    TypedDict(
        "Usage",
        {
            "from": Annotated[
                str,
                Field(description="The window's start as asked: a UTC day (YYYY-MM-DD) or a UTC time (ISO-8601, Z)"),
            ],
            "to": Annotated[
                str,
                Field(
                    description="The window's end as asked: a UTC day (YYYY-MM-DD, included) or a UTC time (ISO-8601, Z, excluded)"
                ),
            ],
            "prices_as_of": Annotated[str, Field(description="The date the price table was read")],
            "group": NotRequired[
                Literal["bot", "day", "hour", "routine", "task", "harness", "model", "effort", "subscription"]
            ],
            "department": NotRequired[str | None],
            "totals": UsageFigures,
            "rows": NotRequired[list[UsageRow]],
            "dimensions": NotRequired[
                Annotated[
                    UsageDimensions,
                    Field(
                        description="The values each filter can take, among the visible runs in the window (__unknown__: not recorded)"
                    ),
                ]
            ],
            "dimension_labels": NotRequired[
                Annotated[
                    UsageDimensionLabels,
                    Field(
                        description="Display labels keyed by immutable filter value; subscription names include their Computer"
                    ),
                ]
            ],
            "departments": NotRequired[list[str]],
            "bot": NotRequired[str],
            "name": NotRequired[str],
            "limit": NotRequired[UsageLimitView],
            "daily": NotRequired[list[UsageDaily]],
            "routines": NotRequired[list[UsageRoutineRow]],
            "tasks": NotRequired[
                Annotated[
                    list[UsageValueRow],
                    Field(
                        description="?bot only: its top 10 tasks by spend, as group=task names them (value and name), plus runs with no task, each with the usage figures and `share`, its part of the bot's spend"
                    ),
                ]
            ],
            "tasks_more": NotRequired[
                Annotated[
                    UsageTasksMore,
                    Field(description="?bot only: `count`, the tasks past the top 10, and their usage figures summed"),
                ]
            ],
            "models": NotRequired[
                Annotated[
                    list[UsageValueRow],
                    Field(
                        description="?bot only: every model it used, value (null when not recorded) and name, with the usage figures and `share`"
                    ),
                ]
            ],
        },
    )
)


UsagePoolView = answer(
    TypedDict(
        "UsagePoolView",
        {
            "per_30m_usd": float | None,
            "hourly_usd": float | None,
            "daily_usd": float | None,
            "weekly_usd": float | None,
            "monthly_usd": float | None,
            "30m_spent": float | None,
            "hour_spent": float | None,
            "day_spent": float | None,
            "week_spent": float | None,
            "month_spent": float | None,
            "percent": int,
            "blocked": Literal["per_30m", "hourly", "daily", "weekly", "monthly"] | None,
        },
    )
)


# A pool as GET /usage/limits lists it: its limit, and what it has spent in each window whether capped or not.
UsagePool = answer(
    TypedDict(
        "UsagePool",
        {
            "per_30m_usd": float | None,
            "hourly_usd": float | None,
            "daily_usd": float | None,
            "weekly_usd": float | None,
            "monthly_usd": float | None,
            "30m_spent": float | None,
            "hour_spent": float | None,
            "day_spent": float | None,
            "week_spent": float | None,
            "month_spent": float | None,
            "percent": int,
            "blocked": Literal["per_30m", "hourly", "daily", "weekly", "monthly"] | None,
            "spent": UsageLimitViewSpent,
            "name": NotRequired[str],
            "parent": NotRequired[str | None],
            "may_edit": NotRequired[bool],
        },
    )
)
