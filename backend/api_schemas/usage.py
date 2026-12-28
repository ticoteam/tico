# pyright: strict
"""The answers of the Usage routes (backend/openapi_v2.py gathers them)."""

from ..api_contract import ref
from ._base import NUM_N, SCHEMAS, items, merge, obj

PERIODS = (
    "per_30m",
    "hourly",
    "daily",
    "weekly",
    "monthly",
)  # the spend limit periods (backend/usage_limits.py); the 30-minute one
# The windows a spend is read over, as `<window>_spent` and `spent` name them.
SPENT = ("30m", "hour", "day", "week", "month")
# The run dimensions a usage read groups and filters by (backend/usage.py DIMENSIONS).
DIMENSIONS = ("harness", "model", "effort", "subscription")


FIGURES = obj(
    {
        "runs": "i",
        "input_tokens": {
            "type": "integer",
            "description": "Uncached input tokens, without cache writes (a run whose runner did not count cache "
            "writes apart includes them)",
        },
        "cached_tokens": {"type": "integer", "description": "Input tokens read from the provider's cache"},
        "cache_write_tokens": {
            "type": "integer",
            "description": "Input tokens written to the provider's prompt cache (Claude, pi); 0 for runtimes "
            "that report none (Codex, Gemini, Antigravity) and for runs from before they were counted apart",
        },
        "output_tokens": "i",
        "est_cost_usd": {
            "type": ["number", "null"],
            "description": "List-price estimate for runs billed by API key; "
            "null when every such run used a model with no list price",
        },
        "subscription_equiv_usd": {
            "type": "number",
            "description": "What runs on a ChatGPT or Claude sign-in would "
            "cost through the API: not money spent, never added to est_cost_usd",
        },
        "unpriced_runs": {"type": "integer", "description": "Runs with tokens on a model with no list price"},
        "low_estimate_runs": {
            "type": "integer",
            "description": "Priced runs whose estimate may be low: the model "
            "charges more for long prompts and the runner did not report every request's tokens",
        },
        "empty_runs": {"type": "integer", "description": "Runs that changed nothing: no write Tico counts"},
        "empty_usd": {
            "type": "number",
            "description": "API-equivalent spend of the runs that changed nothing (estimate plus subscription), exact "
            "to the nano-dollar (1e-9 USD) and unrounded, so rows add up to the totals",
        },
        "cold_runs": {
            "type": "integer",
            "description": "Cold starts: runs that resumed a session more than an hour after the bot's last run on "
            "the same task settled, measured to the run's start. The rule is elapsed time; past the provider's "
            "1-hour cache, the prompt is likely written to the cache again",
        },
        "cold_usd": {
            "type": "number",
            "description": "API-equivalent spend of the cold starts, each whole run (estimate plus subscription), exact "
            "to the nano-dollar (1e-9 USD) and unrounded, so rows add up to the totals",
        },
        "cold_cache_write_tokens": {
            "type": "integer",
            "description": "Cache-write tokens the cold starts' runners reported (0 where the runtime reports none)",
        },
    }
)
# What a bot or pool has spent so far in each window, capped or not.
SPENT_NOW = obj({window: "f" for window in SPENT})
POOL_VIEW = obj(
    {
        **{p + "_usd": NUM_N for p in PERIODS},
        **{p + "_spent": NUM_N for p in SPENT},
        "percent": "i",
        "blocked": {"enum": [*PERIODS, None]},
    }
)

SCHEMAS.update(
    {
        "UsageFigures": FIGURES,
        # Every row has the usage figures and `share`, its part of the total (estimate plus API-equivalent).
        "UsageRow": {
            **merge(
                FIGURES,
                obj(
                    {
                        "share": "f",
                        "bot": "n",
                        "name": "n",
                        "department": "n",
                        "model": "n",
                        "limit": ref("UsageLimitView"),
                        "day": "s",
                        "hour": "s",
                        "routine": "n",
                        "title": "s",
                        "value": "n",
                    },
                    required=["share"],
                ),
            ),
            "description": "By bot: bot, name, department, model (what it is set to run on now; null when none resolves, "
            "the bot is archived or the caller may not read it) and limit; by day: day; by hour: hour, its UTC start "
            "(YYYY-MM-DDTHH:00:00Z), every hour of the window up to now in order, empty ones as zeros; by routine: "
            "routine (null for runs that came from none), title, bot and name (null with it); by task: value and name "
            "(its title, 'A private task', or null and 'Chats and other runs' for runs with none); by harness, model, "
            "effort or subscription: value (null when not recorded) and name",
        },
        "UsageValueRow": merge(FIGURES, obj({"value": "n", "name": "s", "share": "f"})),
        # A bot's top routines; `share` only where rows are grouped by routine.
        "UsageRoutineRow": merge(
            FIGURES,
            obj(
                {"routine": "n", "title": "s", "bot": "n", "name": "n", "share": "f"},
                ["routine", "title", "bot", "name"],
            ),
        ),
        "Usage": obj(
            {
                "from": {
                    "type": "string",
                    "description": "The window's start as asked: a UTC day (YYYY-MM-DD) or a UTC time (ISO-8601, Z)",
                },
                "to": {
                    "type": "string",
                    "description": "The window's end as asked: a UTC day (YYYY-MM-DD, included) or a UTC time (ISO-8601, Z, excluded)",
                },
                "prices_as_of": {"type": "string", "description": "The date the price table was read"},
                "group": {
                    "enum": ["bot", "day", "hour", "routine", "task", "harness", "model", "effort", "subscription"]
                },
                "department": "n",
                "totals": ref("UsageFigures"),
                "rows": items(ref("UsageRow")),
                "dimensions": {
                    **obj({key: items("s") for key in DIMENSIONS}),
                    "description": "The values each filter can take, among the visible runs in the window (__unknown__: "
                    "not recorded)",
                },
                "dimension_labels": {
                    **obj({"subscription": {"type": "object", "additionalProperties": {"type": "string"}}}),
                    "description": "Display labels keyed by immutable filter value; subscription names include their Computer",
                },
                "departments": items({"type": "string"}),
                "bot": "s",
                "name": "s",
                "limit": ref("UsageLimitView"),
                "daily": items(merge(FIGURES, obj({"day": "s"}))),
                "routines": items(ref("UsageRoutineRow")),
                "tasks": {
                    **items(ref("UsageValueRow")),
                    "description": "?bot only: its top 10 tasks by spend, as group=task names them (value and name), plus "
                    "runs with no task, each with the usage figures and `share`, its part of the bot's spend",
                },
                "tasks_more": {
                    **merge(FIGURES, obj({"count": "i"})),
                    "description": "?bot only: `count`, the tasks past the top 10, and their usage figures summed",
                },
                "models": {
                    **items(ref("UsageValueRow")),
                    "description": "?bot only: every model it used, value (null when not recorded) and name, with the "
                    "usage figures and `share`",
                },
            },
            required=["from", "to", "prices_as_of", "totals"],
        ),
        "UsageLimitView": obj(
            {
                **{p + "_usd": NUM_N for p in PERIODS},
                "source": {
                    **obj({p: {"enum": ["bot", "company", None]} for p in PERIODS}),
                    "description": "Where each cap comes from: bot, company or null",
                },
                **{p + "_spent": NUM_N for p in SPENT},
                "spent": {
                    **SPENT_NOW,
                    "description": "What the bot has spent in each window, capped or not: {30m, hour, day, week, "
                    "month: usd}; the <period>_spent fields are set only under a limit for that period",
                },
                "percent": {
                    "type": "integer",
                    "description": "The highest share of one of the bot's own limits reached",
                },
                "blocked": {
                    "enum": [*PERIODS, "quarterly", "yearly", "budget", None],
                    "description": "Set while a "
                    "limit is met, the bot's own, a pool's or a Finance budget's (quarterly, yearly, or budget "
                    "for a one-time budget): the bot takes no new job",
                },
                "blocked_by": {
                    "anyOf": [
                        obj(
                            {
                                "scope": "s",
                                "name": "s",
                                "period": "s",
                                "spent": NUM_N,
                                "limit": NUM_N,
                                "budget_id": "s",
                                "until": "s",
                            },
                            required=["scope", "period"],
                        ),
                        {"type": "null"},
                    ],
                    "description": "Whose limit holds the bot: scope (bot, company, "
                    "group:<id> or budget), name (a pool's or budget's), period, until for a budget (\"\" "
                    "when it never turns over), and spent and limit (a pool's to the owner and "
                    "administrators only)",
                },
                **{"own_" + p + "_usd": NUM_N for p in PERIODS},
                "may_edit": "b",
                "pools": {
                    **items("s"),
                    "description": "The capped pools it counts against, nearest group first: group:<id>, then company",
                },
            }
        ),
        "UsageDefaultView": obj({"default": obj({**{p + "_usd": NUM_N for p in PERIODS}, "count_subscription": "b"})}),
        "UsagePoolView": POOL_VIEW,
        # A pool as GET /usage/limits lists it: its limit, and what it has spent in each window whether capped or not.
        "UsagePool": merge(
            POOL_VIEW,
            obj({"spent": SPENT_NOW, "name": "s", "parent": "n", "may_edit": "b"}, required=["spent"]),
        ),
        "UsagePoolLimit": obj(
            {"scope": {"type": "string", "description": "company or group:<id>"}, "limit": ref("UsagePoolView")}
        ),
        "UsageLimits": obj(
            {
                "default": obj({**{p + "_usd": NUM_N for p in PERIODS}, "count_subscription": "b"}),
                "may_edit_default": "b",
                "pools": {
                    "anyOf": [
                        obj(
                            {
                                "company": {"anyOf": [ref("UsagePool"), {"type": "null"}]},
                                "groups": {"type": "object", "additionalProperties": ref("UsagePool")},
                            }
                        ),
                        {"type": "null"},
                    ],
                    "description": "Owner and administrators: company and groups, {id: UsagePool with name and "
                    "parent}. A lead who is not an administrator: company null and only the groups it leads and those "
                    "below, each with may_edit true. Anyone else: null",
                },
                "leads": {**items("s"), "description": "The groups the caller leads (none for an administrator)"},
                "bots": {"type": "object", "additionalProperties": ref("UsageLimitView")},
            }
        ),
        "BotUsageLimit": obj({"bot": "s", "limit": ref("UsageLimitView")}),
        "QueuePurgeResult": obj(
            {
                "scope": {"type": "string", "description": "company, or group:<id>"},
                "cancelled": "i",
                "kept_people": "i",
                "still_running": "i",
            }
        ),
    }
)
