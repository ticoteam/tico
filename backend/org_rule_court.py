# pyright: strict
"""P0.3 — Inline appeals court on bot-authored judged Block verdicts.

Zero new hold states (org_rule_holds.state stays held | sent | kept).
Budget and concurrency are isolated from everyday Decide:
  - Dedicated spend bucket (`rule_court.spend`, capped at <= 20% of decisions_monthly_usd)
  - Dedicated semaphore (max 2 concurrent court reviews; non-blocking acquire)
  - Single shared end-to-end deadline <= 12s across all panel members
Rollout mode in `registry_metadata['rule_court']`:
  - `release` (default): unanimous `permit` clears eligible judged blocks (rechecked under write lock; warnings kept),
    `constitutional_flag` / `split` escalates via existing `rule-review` flow
  - `advise`: diagnostic mode; logs `org_rule.court_advised` and leaves holds unchanged
  - `off`: disabled
"""

from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError as FutureTimeout
import hashlib
import json
import logging
import threading
import time
from typing import Any, cast

from . import hubdb as _hubdb
from . import judge as _judge
from . import org_rules as _org_rules

H: Any = _hubdb
B: Any = _judge
R: Any = _org_rules

LOG = logging.getLogger("tico.org_rule_court")

SETTING_KEY = "rule_court"
MODES = ("off", "advise", "release")
DEFAULT_MODE = "release"

COURT_SPEND_ACTION = "rule_court.spend"
COURT_BUDGET_SHARE = 0.20
COURT_MAX_CONCURRENCY = 2
COURT_DEADLINE_SECONDS = 12.0
# Current Gateway tiers (single Anthropic family until HQ exposes cross-family routes):
DEFAULT_PANEL_TIERS: tuple[str, ...] = ("high", "medium")

_SLOTS = threading.BoundedSemaphore(COURT_MAX_CONCURRENCY)
_POOL = ThreadPoolExecutor(max_workers=COURT_MAX_CONCURRENCY * 2, thread_name_prefix="rule-court")

AskMemberFn = Callable[[Any, str, dict[str, Any]], dict[str, Any]]


def mode(c: Any) -> str:
    row = c.execute("SELECT value FROM registry_metadata WHERE key=?", (SETTING_KEY,)).fetchone()
    val = (row[0] if row else DEFAULT_MODE) or DEFAULT_MODE
    val = str(val).strip().strip('"').lower()
    return val if val in MODES else DEFAULT_MODE


def set_mode(c: Any, value: str) -> str:
    v = str(value or "").strip().lower()
    if v not in MODES:
        raise ValueError(f"Invalid rule_court mode: {value}")
    c.execute("INSERT OR REPLACE INTO registry_metadata(key, value) VALUES(?, ?)", (SETTING_KEY, v))
    return v


def constitution_hash(c: Any) -> str:
    doc: Any = R.constitution(c)
    body = str(cast(dict[str, Any], doc).get("body") or "") if isinstance(doc, dict) else ""
    return hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]


def court_cache_key(verdict_digest: str, const_hash: str, panel_tiers: tuple[str, ...] = DEFAULT_PANEL_TIERS) -> str:
    panel_hash = hashlib.sha256(",".join(panel_tiers).encode("utf-8")).hexdigest()[:12]
    return "court:" + hashlib.sha256(f"{verdict_digest}:{const_hash}:{panel_hash}".encode("utf-8")).hexdigest()


def spend_this_month(c: Any, at: str | None = None) -> float:
    month = str(at or H.now())[:7]
    row = c.execute(
        "SELECT COALESCE(SUM(CAST(json_extract(detail, '$.cost_usd') AS REAL)), 0.0) "
        "FROM events WHERE action=? AND substr(created_at, 1, 7)=?",
        (COURT_SPEND_ACTION, month),
    ).fetchone()
    return float(row[0] or 0.0) if row else 0.0


def over_sub_cap(c: Any, settings: Any) -> bool:
    monthly = float(getattr(settings, "decisions_monthly_usd", 50.0) or 0.0)
    if monthly <= 0:
        return False
    return spend_this_month(c) >= monthly * COURT_BUDGET_SHARE


def eligible(verdict: dict[str, Any] | None) -> bool:
    """Strict P0.3 scope: bot-authored judged `block` verdict only (never draft, too_large, warn, code, or person)."""
    if not verdict or verdict.get("outcome") != "broken":
        return False
    if verdict.get("draft") or verdict.get("too_large"):
        return False
    if verdict.get("check_kind") and verdict.get("check_kind") != "judged":
        return False
    author = str(verdict.get("author") or "")
    if not H.is_bot(author):
        return False
    broken_ids = set(verdict.get("broken") or ())
    if not broken_ids:
        return False
    broken_rules = [r for r in (verdict.get("rules") or ()) if r.get("id") in broken_ids]
    if not broken_rules:
        return False
    modes = {r.get("if_broken") for r in broken_rules}
    return "block" in modes and "escalate" not in modes


def tally(votes: list[dict[str, Any]]) -> dict[str, Any]:
    """Strict 5-step precedence decision table over member votes."""
    if not votes or any(v.get("decision") == "error" for v in votes):
        return {"outcome": "skip", "reason": "court_error_or_timeout", "votes": votes}
    if any(v.get("constitutional_invalid") for v in votes):
        return {"outcome": "constitutional_flag", "reason": "rule_conflicts_with_constitution", "votes": votes}
    decs = {v.get("decision") for v in votes}
    if decs == {"permit"}:
        return {"outcome": "permit", "reason": str(votes[0].get("reason") or "unanimous_permit"), "votes": votes}
    if decs == {"uphold"}:
        return {"outcome": "uphold", "reason": str(votes[0].get("reason") or "unanimous_uphold"), "votes": votes}
    return {"outcome": "split", "reason": "panel_disagreement_or_refer", "votes": votes}


def review_inline(
    store: Any,
    verdict: dict[str, Any],
    output: str,
    *,
    panel_tiers: tuple[str, ...] = DEFAULT_PANEL_TIERS,
    ask_member: AskMemberFn | None = None,
) -> dict[str, Any] | None:
    """Run inline court review outside the DB transaction. Returns ruling dict or None when skipped/off."""
    if not eligible(verdict):
        return None
    with store.read() as c:
        court_mode = mode(c)
        if court_mode == "off":
            return None
        if over_sub_cap(c, store.settings):
            return {"outcome": "skip", "mode": court_mode, "reason": "sub_cap_exhausted", "votes": []}
        const_doc = R.constitution(c)
        c_hash = constitution_hash(c)
        ckey = court_cache_key(str(verdict.get("digest") or ""), c_hash, panel_tiers)
        hit = c.execute("SELECT broken FROM org_rule_verdicts WHERE digest=?", (ckey,)).fetchone()
        if hit:
            try:
                cached: Any = json.loads(hit[0])
                if isinstance(cached, dict):
                    cached_dict = cast(dict[str, Any], cached)
                    if cached_dict.get("outcome"):
                        return {**cached_dict, "mode": court_mode, "cached": True}
            except ValueError:
                pass

    if not _SLOTS.acquire(blocking=False):
        return {"outcome": "skip", "mode": court_mode, "reason": "court_busy", "votes": []}

    try:
        broken_ids = set(verdict.get("broken") or ())
        broken_rules = [r for r in (verdict.get("rules") or ()) if r.get("id") in broken_ids]
        payload: dict[str, Any] = {
            "operation": verdict.get("operation"),
            "output": output,
            "broken_rules": [{"id": r["id"], "version": r.get("version"), "text": r["text"]} for r in broken_rules],
            "context": verdict.get("context") or {},
            "constitution": str(cast(dict[str, Any], const_doc).get("body") or "")
            if isinstance(const_doc, dict)
            else "",
        }
        caller: AskMemberFn = ask_member or _default_ask_member
        deadline = time.monotonic() + COURT_DEADLINE_SECONDS
        futs: list[Future[dict[str, Any]]] = [_POOL.submit(caller, store, tier, payload) for tier in panel_tiers]
        votes: list[dict[str, Any]] = []
        for tier, fut in zip(panel_tiers, futs, strict=True):
            remaining = max(0.05, deadline - time.monotonic())
            try:
                votes.append(fut.result(timeout=remaining))
            except (FutureTimeout, Exception) as exc:  # noqa: BLE001
                LOG.warning("Court member %s failed: %s", tier, type(exc).__name__)
                votes.append(
                    {
                        "tier": tier,
                        "decision": "error",
                        "constitutional_invalid": False,
                        "reason": str(exc),
                        "cost_usd": 0.0,
                    }
                )

        ruling = tally(votes)
        ruling["mode"] = court_mode
        ruling["cached"] = False
        ruling["constitution_hash"] = c_hash
        ruling["panel_tiers"] = list(panel_tiers)
        ruling["total_cost_usd"] = round(sum(float(v.get("cost_usd") or 0.0) for v in votes), 6)

        with store.transaction() as c:
            if ruling["total_cost_usd"] > 0:
                H.event(
                    c,
                    verdict.get("author") or H.TICO_ACTOR,
                    COURT_SPEND_ACTION,
                    "org_rule_court",
                    {"cost_usd": ruling["total_cost_usd"], "tiers": list(panel_tiers), "outcome": ruling["outcome"]},
                )
            if ruling["outcome"] != "skip":
                c.execute(
                    "INSERT OR REPLACE INTO org_rule_verdicts(digest, broken, call_id, created_at) VALUES(?,?,?,?)",
                    (ckey, json.dumps(ruling), None, H.now()),
                )
        return ruling
    finally:
        _SLOTS.release()


def _default_ask_member(store: Any, tier: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Query one Decide tier via strict_engine. Returns normalized vote dict (fail-safe 'error' on failure)."""
    with store.read() as c:
        engine = B.strict_engine(store, c, level=tier, timeout=int(COURT_DEADLINE_SECONDS))
    if engine is None:
        return {
            "tier": tier,
            "decision": "error",
            "constitutional_invalid": False,
            "reason": "no_engine",
            "cost_usd": 0.0,
        }
    questions = {
        "permit": {
            "type": "noul",
            "instructions": {
                "question": "Should this blocked action be granted a one-use permit because the cited house rule was misapplied to a lawful action?",
                "focus": "Judge strictly from output, broken_rules, trusted context, and constitution.",
            },
        },
        "constitutional_invalid": {
            "type": "noul",
            "instructions": {
                "question": "Does the cited company rule itself violate the supplied constitution?",
                "focus": "True only when the rule contradicts a higher constitutional principle.",
            },
        },
    }
    ans = engine(payload, questions, label=f"rule-court@{tier}")
    answers: dict[str, Any] = ans.get("answers") or {}
    p_ans: dict[str, Any] = answers.get("permit") or {}
    c_ans: dict[str, Any] = answers.get("constitutional_invalid") or {}
    p_raw = p_ans.get("noul")
    c_raw = c_ans.get("noul")
    p_val = float(p_raw if p_raw is not None else (p_ans.get("value") or 0.0))
    c_val = float(c_raw if c_raw is not None else (c_ans.get("value") or 0.0))
    usage: dict[str, Any] = ans.get("usage") or {}
    if usage.get("cost_usd") is not None:
        cost = float(usage["cost_usd"])
    else:
        cost = (float(usage.get("input_tokens") or 0) * 5.0 + float(usage.get("output_tokens") or 0) * 25.0) / 1e6
    decision = "permit" if p_val >= 0.5 else "uphold"
    return {
        "tier": tier,
        "decision": decision,
        "constitutional_invalid": c_val >= 0.5,
        "reason": f"tier={tier} permit={p_val:.2f} const_invalid={c_val:.2f}",
        "cost_usd": cost,
    }


def record_ruling_event(c: Any, verdict: dict[str, Any], ruling: dict[str, Any], applied_action: str) -> None:
    """Append civil-law history event (rule IDs, votes, reason codes only — never raw payload text)."""
    action = "org_rule.court_permitted" if applied_action == "permitted" else "org_rule.court_advised"
    broken_list = list(verdict.get("broken") or ())
    H.event(
        c,
        verdict.get("author") or H.TICO_ACTOR,
        action,
        "org_rule:" + str(broken_list[0] if broken_list else ""),
        {
            "operation": verdict.get("operation"),
            "mode": ruling.get("mode"),
            "outcome": ruling.get("outcome"),
            "applied": applied_action,
            "broken": broken_list,
            "votes": [
                {
                    "tier": v.get("tier"),
                    "decision": v.get("decision"),
                    "constitutional_invalid": bool(v.get("constitutional_invalid")),
                }
                for v in (ruling.get("votes") or ())
            ],
            "cached": bool(ruling.get("cached")),
        },
    )
