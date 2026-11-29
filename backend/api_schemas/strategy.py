# pyright: strict
"""The answers of the Strategy routes the web reads (backend/strategy.py view, version, versions; backend/openapi_v2.py
gathers them)."""

from typing import Any

from ..api_contract import ref
from ._base import SCHEMAS, items, merge, obj

_INT_N: dict[str, Any] = {"type": ["integer", "null"]}
_STATUS: dict[str, Any] = {"enum": ["proposed", "active", "retired"]}
# backend/strategy.py FIXED_KEYS: each a text, "" when unwritten.
SECTION_KEYS = ("serve", "sell", "proof", "now", "know", "how", "not")

# One version of the strategy: the draft (n null until it goes live) or a published one, its sections and the bets it
# carried.
_VERSION = obj(
    {
        "id": "s",
        "n": _INT_N,
        "status": {"enum": ["draft", "published"]},
        "guide": "s",
        "summary": "s",
        "vision": "s",
        "sections": ref("StrategySections"),
        "bets": items(ref("StrategyBet")),
        "note": "s",
        "revision": "i",
        "updated_at": "n",
        "updated_by": "n",
        "published_at": "n",
        "published_by": "n",
    },
    required=["n", "sections", "bets"],
)

SCHEMAS.update(
    {
        # A bet as backend/strategy.py `_bet` reads it from strategy_bets (the live list), or as a version's snapshot
        # keeps it (strategy.SNAPSHOT: id, statement, why, rules_out, wrong_if, cites, status, rank).
        "StrategyBet": obj(
            {
                "id": "s",
                "statement": "s",
                "why": "s",
                "rules_out": "s",
                "wrong_if": {"type": ["object", "null"]},
                "cites": "a",
                "status": _STATUS,
                "rank": "i",
                "since_n": _INT_N,
                "until_n": _INT_N,
                "created_at": "s",
                "updated_at": "s",
                "updated_by": "s",
            },
            required=["id", "statement", "status"],
        ),
        # backend/strategy.py `_sections`: every fixed key, and the owner's own sections under `extra`.
        "StrategySections": obj(
            {
                **{k: "s" for k in SECTION_KEYS},
                "extra": {
                    "type": "object",
                    "additionalProperties": obj({"title": "s", "body": "s"}),
                    "description": "{key: {title, body}}",
                },
            }
        ),
        "StrategyVersion": _VERSION,
        # A live version: numbered.
        "StrategyPublished": merge(_VERSION, n={"type": "integer"}),
        "StrategyView": obj(
            {
                "draft": ref("StrategyVersion"),
                "current": {"anyOf": [ref("StrategyPublished"), {"type": "null"}]},
                "bets": items(ref("StrategyBet")),
                "label": "s",
                "label_one": "s",
                "may_edit": "b",
                "website": "n",
                "proof_since": "n",
                "goals_by_bet": {
                    "type": "object",
                    "additionalProperties": items(
                        obj({"id": "s", "title": "s", "owner_id": "s", "status": "n"}, required=["id", "title"])
                    ),
                    "description": "{bet id: a sample of the goals serving it the caller may read}",
                },
                "live_by_bet": {"type": "object", "additionalProperties": {"type": "integer"}},
                "health_by_bet": {
                    "type": "object",
                    "additionalProperties": {"type": "string"},
                    "description": "{bet id: the worst KPI-judged colour of its live goals, gray when none}",
                },
            },
            required=["current", "bets", "label", "may_edit", "goals_by_bet", "health_by_bet"],
        ),
        "StrategyVersionRow": obj(
            {"n": "i", "note": "s", "published_at": "n", "published_by": "n", "guide": "s", "summary": "s"},
            required=["n"],
        ),
        "StrategyVersionList": items(ref("StrategyVersionRow")),
    }
)
