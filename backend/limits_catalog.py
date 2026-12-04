# pyright: strict
"""Centralized Limits catalog facade (GET/PATCH /api/v2/limits, POST /api/v2/limits/release).

Reads and writes every live operational limit through one viewer-filtered API in uniform USD and count shapes while
keeping each backing store's existing transactional reservations, RBAC, and audit trails intact. Every row in
LIVE_CATALOG maps to a real runtime enforcer (verified by backend/tests/test_limits_catalog.py).
"""

import json
import logging
from typing import Any, Literal, cast

from fastapi import Query, Request
from pydantic import Field

from . import (
    api_routing,
    area_hooks,
    automations as _automations,
    channel_hooks,
    company_pause,
    groups as _groups,
    holds as _holds,
    judge as _judge,
    limits as _limits,
    maintenance as _maintenance,
    models as M,
    personal_alerts as _personal_alerts,
    task_caps as _task_caps,
    threads as _threads,
    turn_budgets as _turn_budgets,
    usage as _usage,
    usage_limits as _usage_limits,
)
from .api_answers.limits import (
    LimitActiveItem,
    LimitAgentChoice,
    LimitElsewhereLink,
    LimitMoneyPeriod,
    LimitMoneyRow,
    LimitOrigin,
    LimitPaceRow,
    LimitPaceWindow,
    LimitPairCap,
    LimitRunawaySection,
    LimitsCatalogAnswer,
    LimitsReleaseAnswer,
    LimitScopeKind,
    LimitScopeRef,
    LimitTeamChoice,
)
from .api_contract import api_v2, error
from .auth import not_in_person
from .deps import Injected
from .models import Contract
from .store import H as _H, Problem

H: Any = _H
automations: Any = _automations
groups: Any = _groups
holds: Any = _holds
judge: Any = _judge
limits_mod: Any = _limits
maintenance: Any = _maintenance
personal_alerts: Any = _personal_alerts
task_caps: Any = _task_caps
threads_mod: Any = _threads
turn_budgets: Any = _turn_budgets
usage: Any = _usage
usage_limits: Any = _usage_limits

LOG = logging.getLogger(__name__)

PERSON_RULE = (
    "Your own typed words pass Pace limits and the runaway guard, and still count — "
    "except a task cap someone set on what you send a person. Money limits and Company pause stop everyone."
)

# Authoritative live catalog: (id, section, enforcer_module, enforcer_symbol).
# backend/tests/test_limits_catalog.py imports every entry to verify zero dead rows appear in /limits.
LIVE_CATALOG: tuple[tuple[str, str, str, str], ...] = (
    ("ai.company_pool", "money", "backend.usage_limits", "blocked"),
    ("ai.team_pool", "money", "backend.usage_limits", "blocked"),
    ("ai.agent_default", "money", "backend.usage_limits", "blocked"),
    ("decide.monthly", "money", "backend.judge", "over_spend_cap"),
    ("routine.per_30m", "money", "backend.automations", "_spent"),
    ("letters.monthly", "money", "backend.channel_hooks", "Mail"),
    ("alerts.monthly", "money", "backend.personal_alerts", "spend"),
    ("bot.run", "pace", "backend.turn_budgets", "charge"),
    ("task.auto_run", "pace", "backend.turn_budgets", "charge"),
    ("task_caps", "pace", "backend.task_caps", "check"),
    ("thread.wake", "pace", "backend.thread_post", "_over_guard"),
    ("bot.message", "pace", "backend.hubdb_messages", "say"),
    ("bot.unsolicited", "pace", "backend.hubdb_messages", "say"),
    ("pr.requeue", "pace", "backend.item_sources.github", "requeue_limit"),
    ("runaway.bot", "safety", "backend.turn_budgets", "enforce"),
    ("runaway.routine", "safety", "backend.automation_triggers", "_guard"),
)

_PERIOD_LABELS: dict[str, tuple[str, str]] = {
    "per_30m": ("30 minutes", "UTC half-hour"),
    "hourly": ("Hour", "UTC hour"),
    "daily": ("Day", "UTC day"),
    "weekly": ("Week", "UTC week"),
    "monthly": ("Month", "UTC month"),
}
_PERIOD_SPENT_KEY: dict[str, str] = {
    "per_30m": "30m",
    "hourly": "hour",
    "daily": "day",
    "weekly": "week",
    "monthly": "month",
}

PatchTarget = Literal[
    "ai_company_pool",
    "ai_team_pool",
    "ai_default",
    "ai_agent",
    "count_subscription",
    "decide_monthly",
    "letters_monthly",
    "alerts_company",
    "alerts_me",
    "runaway_default",
    "runaway_bot",
    "task_cap",
    "pace_override",
]

EDITABLE_PACE_ACTIONS: frozenset[str] = frozenset({"bot.run", "task.auto_run", "bot.message", "pr.requeue"})
_PACE_WINDOW_LABELS: dict[str, str] = {
    "sec": "Second",
    "min": "Minute",
    "hr": "Hour",
    "day": "Day",
    "wk": "Week",
    "mo": "30 days",
}
_PACE_WINDOW_UNIT: dict[str, str] = {
    "sec": "a sec",
    "min": "a min",
    "hr": "an hour",
    "day": "a day",
    "wk": "a week",
    "mo": "per 30 days",
}


class LimitPatch(Contract):
    """Unified edit contract for /limits; delegates directly to the owning store with its RBAC."""

    target: PatchTarget
    scope: str | None = Field(default=None, max_length=120)
    scope_id: str | None = Field(default=None, max_length=120)
    action: str | None = Field(default=None, max_length=64)
    window: Literal["sec", "min", "hr", "day", "wk", "mo"] | None = None
    period: Literal["per_30m", "hourly", "daily", "weekly", "monthly"] | None = None
    amount_usd: float | None = Field(default=None, ge=0, le=usage_limits.MAX_USD)
    no_limit: bool = False
    use_default: bool = False
    count: int | None = Field(default=None, ge=0, le=100_000)
    turns_per_hour: int | None = Field(default=None, ge=0, le=100_000)
    turns_per_day: int | None = Field(default=None, ge=0, le=100_000)
    receiver: str | None = Field(default=None, max_length=120)
    enabled: bool | None = None
    expected_revision: int | None = Field(default=None, ge=0)


class LimitRelease(Contract):
    """Targeted release of one bot's runaway hold (never clears unrelated failure/claim holds)."""

    bot: str = Field(min_length=1, max_length=120)
    scope: str | None = Field(default=None, max_length=120)
    hold_id: str | None = Field(default=None, max_length=128)


def _fmt_usd(value: float | None) -> str:
    if value is None:
        return "No limit"
    rounded = round(float(value), 2)
    if rounded == int(rounded):
        return f"${int(rounded):,}"
    return f"${rounded:,.2f}"


def _parse_scope(raw: str | None) -> tuple[LimitScopeKind, str]:
    if not raw or raw == "company":
        return "company", ""
    if raw.startswith("team:"):
        tid = raw[5:].strip()
        if tid:
            return "team", tid
    if raw.startswith("bot:"):
        slug = raw[4:].strip()
        if slug:
            return "bot", slug
    raise Problem("invalid_scope", "Scope must be company, team:<id>, or bot:<slug>", 422)


def _can_set_task_cap(c: Any, auth: Any, who: Any, sender: str) -> bool:
    try:
        return task_caps.may_set(c, auth, who, sender) == "direct"
    except Problem:
        return False


def _visible_bots(c: Any, auth: Any, who: Any) -> dict[str, dict[str, Any]]:
    roster = {str(row["id"]): dict(row) for row in H.bot_roster(c)}
    if auth.bot_admin(who):
        return roster
    return {slug: row for slug, row in roster.items() if auth.visible_bot(c, who, slug)}


def _validate_scope(c: Any, auth: Any, who: Any, scope_raw: str | None) -> tuple[LimitScopeKind, str]:
    """Validate scope syntax and caller visibility before performing any mutation."""
    scope_kind, scope_id = _parse_scope(scope_raw)
    if scope_kind == "company":
        return scope_kind, scope_id
    is_admin = bool(auth.bot_admin(who))
    visible_bots = _visible_bots(c, auth, who)
    if scope_kind == "bot":
        if scope_id not in visible_bots:
            raise Problem("not_found", "Agent not found", 404)
        return scope_kind, scope_id
    led_group_ids: set[str] = set() if is_admin else set(groups.led_groups(c, who.actor))
    default_spend = usage_limits.company(c)
    named_groups, _ = usage_limits.groups(c, default_spend)
    if scope_id not in named_groups:
        raise Problem("not_found", "Team not found", 404)
    members = set(usage_limits.members(c, "group:" + scope_id))
    if not (is_admin or scope_id in led_group_ids or bool(members & set(visible_bots))):
        raise Problem("not_found", "Team not found", 404)
    return scope_kind, scope_id


def _can_read_finance_budget(c: Any, actor: str, budget_id: str) -> bool:
    if not budget_id:
        return False
    try:
        return bool(area_hooks.finance().can_read_budget(c, actor, budget_id))
    except Exception:
        LOG.exception("Checking Finance budget read access failed for %s", budget_id)
        return False


def _agent_own_count(
    c: Any, slug: str, declared_tb: dict[str, Any], own_spend: dict[str, Any], task_cap_count: int
) -> int:
    count = 0
    if any(own_spend.get(k) is not None for k in usage_limits.KEYS):
        count += 1
    tb_own = turn_budgets.own_for_bot(c, slug, declared_tb)
    if tb_own.get("turns_per_hour") is not None or tb_own.get("turns_per_day") is not None:
        count += 1
    if limits_mod.get_overrides(c, f"bot:{slug}", "bot.run"):
        count += 1
    count += task_cap_count
    return count


def _supported_money_periods(periods: list[LimitMoneyPeriod]) -> list[str]:
    base = ["monthly", "daily", "weekly", "per_30m"]
    if any(p["period"] == "hourly" and p["cap_usd"] is not None for p in periods):
        base.append("hourly")
    return base


def _pace_windows(c: Any, ov_scope: str, action: str) -> tuple[list[LimitPaceWindow], str, LimitOrigin]:
    """Effective windows, human summary, and origin for one editable Pace action."""
    code_defaults: dict[str, int] = dict(limits_mod.CEILINGS.get(action, {}))
    comp_ovs = limits_mod.get_overrides(c, "company", action)
    own_ovs = limits_mod.get_overrides(c, ov_scope, action) if ov_scope != "company" else comp_ovs
    scope_revs = limits_mod.get_override_revisions(c, ov_scope, action)
    eff = limits_mod.ceilings(action, scope=ov_scope, conn=c)
    order = sorted(code_defaults, key=lambda w: limits_mod.WINDOWS[w])
    windows: list[LimitPaceWindow] = []
    parts: list[str] = []
    any_own = False
    any_company = False
    for w in order:
        def_val = int(code_defaults[w])
        ceil_val = int(eff.get(w, def_val))
        rev = int(scope_revs.get(w, 0))
        if ov_scope != "company" and w in own_ovs:
            orig: LimitOrigin = "own"
            any_own = True
        elif w in comp_ovs:
            orig = "company"
            any_company = True
        else:
            orig = "default"
        windows.append(
            {
                "window": w,
                "label": _PACE_WINDOW_LABELS[w],
                "ceiling": ceil_val,
                "default_ceiling": def_val,
                "origin": orig,
                "revision": rev,
            }
        )
        parts.append("no limit" if ceil_val == 0 else f"{ceil_val:,} {_PACE_WINDOW_UNIT[w]}")
    if all(w["ceiling"] == 0 for w in windows):
        summary = "No limit"
    else:
        summary = ", ".join(parts)
    row_origin: LimitOrigin = "own" if any_own else ("company" if any_company else "default")
    return windows, summary, row_origin


def _bot_config_map(c: Any) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for row in c.execute(
        "SELECT c.bot, c.revision, s.turns_per_hour, s.turns_per_day "
        "FROM bot_config c LEFT JOIN bot_settings s ON s.bot_id = c.bot"
    ):
        cfg: dict[str, Any] = {}
        if row["turns_per_hour"] is not None:
            cfg["turns_per_hour"] = int(row["turns_per_hour"])
        if row["turns_per_day"] is not None:
            cfg["turns_per_day"] = int(row["turns_per_day"])
        out[str(row["bot"])] = {"config": cfg, "revision": int(row["revision"])}
    return out


def _build_active(
    c: Any,
    auth: Any,
    who: Any,
    scope_kind: LimitScopeKind,
    scope_id: str,
    visible_bots: dict[str, dict[str, Any]],
    editable_bots: set[str],
    team_members: set[str] | None,
    default_spend: Any,
    is_admin: bool,
    can_see_company_pool: bool,
    can_see_team_pools: set[str],
) -> list[LimitActiveItem]:
    items: list[LimitActiveItem] = []
    seen_subjects: set[tuple[str, str]] = set()

    def _in_scope_bot(slug: str) -> bool:
        if slug not in visible_bots:
            return False
        if scope_kind == "bot":
            return slug == scope_id
        if scope_kind == "team" and team_members is not None:
            return slug in team_members
        return True

    # 1. Company pause (highest priority company-wide blocker)
    if company_pause.record(c):
        seen_subjects.add(("company", ""))
        items.append(
            {
                "id": "company:paused",
                "kind": "company_paused",
                "subject_kind": "company",
                "subject_id": "",
                "subject_name": "Company",
                "sentence": "Company paused — no new runs start anywhere",
                "detail": "Resume to let queued work start again." if is_admin else "An owner or admin can resume.",
                "action_label": "Resume" if is_admin else None,
                "action_kind": "resume_company" if is_admin else "none",
                "can_act": is_admin,
                "target": None,
                "scope_id": None,
                "period": None,
                "href": None,
            }
        )

    # 2. Runaway holds (per bot) — expose run counts only to managers/admins
    for row in turn_budgets.held(c):
        slug = str(row["bot"])
        if not _in_scope_bot(slug) or ("bot", slug) in seen_subjects:
            continue
        seen_subjects.add(("bot", slug))
        name = str(visible_bots[slug].get("display_name") or slug)
        is_mgr = is_admin or bool(auth.bot_manager(c, who, slug))
        window = str(row.get("window") or "hour")
        runs = row.get("runs")
        items.append(
            {
                "id": f"runaway:{slug}",
                "kind": "runaway",
                "subject_kind": "bot",
                "subject_id": slug,
                "subject_name": name,
                "sentence": (
                    f"{name} stopped — {runs} runs in the last {window}"
                    if is_mgr
                    else f"{name} stopped by the runaway guard"
                ),
                "detail": "Stopped for review. Queued work is kept until released.",
                "action_label": "Release incident" if is_mgr else None,
                "action_kind": "release_runaway" if is_mgr else "none",
                "can_act": is_mgr,
                "target": "runaway_bot",
                "scope_id": slug,
                "period": window if is_mgr else None,
                "href": None,
                "hold_id": str(row.get("hold_id") or "") or None if is_mgr else None,
            }
        )

    # 3. Spend / Finance cutoffs (per visible bot)
    for slug in sorted(visible_bots):
        if not _in_scope_bot(slug) or ("bot", slug) in seen_subjects:
            continue
        st = usage_limits.state(c, slug, default=default_spend)
        blocked = st.get("blocked")
        met = st.get("blocked_by")
        if not blocked or not isinstance(met, dict):
            continue
        seen_subjects.add(("bot", slug))
        name = str(visible_bots[slug].get("display_name") or slug)
        if met.get("scope") == "budget":
            bid = str(met.get("budget_id") or "")
            can_read = _can_read_finance_budget(c, who.actor, bid)
            bname = str(met.get("name") or "") if can_read else ""
            items.append(
                {
                    "id": f"finance:{slug}",
                    "kind": "finance",
                    "subject_kind": "bot",
                    "subject_id": slug,
                    "subject_name": name,
                    "sentence": (
                        f'{name} paused by Finance budget "{bname}"'
                        if can_read and bname
                        else f"{name} paused by a Finance budget"
                    ),
                    "detail": "Changed in Finance, not here." if can_read else "Managed in Finance.",
                    "action_label": "Open Finance" if can_read else None,
                    "action_kind": "link" if can_read else "none",
                    "can_act": can_read,
                    "target": None,
                    "scope_id": slug,
                    "period": None,
                    "href": "/company/finance?tab=budgets" if can_read else None,
                }
            )
        else:
            mscope = str(met.get("scope") or "bot")
            period = str(met.get("period") or blocked)
            cap_source = str(met.get("cap_source") or (st.get("source") or {}).get(period) or "")
            spent = met.get("spent")
            lim = met.get("limit")
            plabel = _PERIOD_LABELS.get(period, (period, "UTC"))[0].lower()
            redacted_pool = False
            can_see_bot = is_admin or slug in editable_bots
            if mscope == "company":
                if not can_see_company_pool:
                    redacted_pool = True
                    target = None
                    sid = None
                    can_edit = False
                    sentence = f"{name} paused by the company AI spend limit"
                else:
                    target = "ai_company_pool"
                    sid = "company"
                    can_edit = is_admin
                    sentence = f"{name} is at {_fmt_usd(spent)} of {_fmt_usd(lim)} {plabel} AI spend"
            elif mscope.startswith("group:"):
                gid = mscope.split(":", 1)[1]
                if gid not in can_see_team_pools:
                    redacted_pool = True
                    target = None
                    sid = None
                    can_edit = False
                    sentence = f"{name} paused by a team AI spend limit"
                else:
                    target = "ai_team_pool"
                    sid = gid
                    can_edit = is_admin or gid in groups.led_groups(c, who.actor)
                    sentence = f"{name} is at {_fmt_usd(spent)} of {_fmt_usd(lim)} {plabel} AI spend"
            elif mscope == "default" or (mscope == "bot" and cap_source == "company"):
                if not can_see_bot:
                    redacted_pool = True
                    target = None
                    sid = None
                    can_edit = False
                    sentence = f"{name} paused by an AI spend limit"
                else:
                    target = "ai_default"
                    sid = "company"
                    can_edit = is_admin
                    sentence = f"{name} is at {_fmt_usd(spent)} of {_fmt_usd(lim)} {plabel} AI spend"
            else:
                if not can_see_bot:
                    redacted_pool = True
                    target = None
                    sid = None
                    can_edit = False
                    sentence = f"{name} paused by an AI spend limit"
                else:
                    target = "ai_agent"
                    sid = slug
                    can_edit = slug in editable_bots
                    sentence = f"{name} is at {_fmt_usd(spent)} of {_fmt_usd(lim)} {plabel} AI spend"
            items.append(
                {
                    "id": f"spend:{slug}:{period}",
                    "kind": "spend",
                    "subject_kind": "bot",
                    "subject_id": slug,
                    "subject_name": name,
                    "sentence": sentence,
                    "detail": (
                        "Paused by a shared spend pool outside your view."
                        if redacted_pool
                        else "New runs pause until the UTC window turns over or someone raises the limit."
                    ),
                    "action_label": "Raise" if can_edit else None,
                    "action_kind": "raise" if can_edit else "none",
                    "can_act": can_edit,
                    "target": target,
                    "scope_id": sid,
                    "period": None if redacted_pool else period,
                    "href": None,
                }
            )

    # 4. Deferred pace holds (`holds` kind='limited') — filter by owning resource visibility BEFORE display cap
    pace_emitted = 0
    for row in c.execute(
        "SELECT id, holdable_type, holdable_id, bot_id, action, details, until_at "
        "FROM holds WHERE kind=? AND released_at IS NULL ORDER BY created_at",
        (holds.LIMITED,),
    ):
        if pace_emitted >= 50:
            break
        htype = str(row["holdable_type"])
        hid = str(row["holdable_id"])
        bot_slug = str(row["bot_id"] or (hid if htype == "bot" else ""))
        if bot_slug and not _in_scope_bot(bot_slug):
            continue
        if htype == "task":
            if scope_kind != "company" and not bot_slug:
                continue
            try:
                auth.task(c, who, hid)
            except Problem:
                continue
        elif htype == "bot":
            if not _in_scope_bot(hid):
                continue
        elif not is_admin:
            continue
        subj_key = (htype, hid)
        if subj_key in seen_subjects:
            continue
        seen_subjects.add(subj_key)
        try:
            details = json.loads(row["details"] or "{}")
        except (TypeError, ValueError):
            details = {}
        name = str(visible_bots[bot_slug].get("display_name") or bot_slug) if bot_slug in visible_bots else hid
        action = str(row["action"] or "")
        cnt = details.get("count")
        lim = details.get("limit")
        win = str(details.get("window") or "")
        until = str(row["until_at"] or "")
        items.append(
            {
                "id": f"pace:{row['id']}",
                "kind": "pace",
                "subject_kind": htype,
                "subject_id": hid,
                "subject_name": name,
                "sentence": f"{name} waiting on {action} ({cnt}/{lim} per {win})",
                "detail": f"Queued work re-enters when room opens at {until[:16].replace('T', ' ')} UTC."
                if until
                else "Queued work waits for room.",
                "action_label": None,
                "action_kind": "none",
                "can_act": False,
                "target": None,
                "scope_id": bot_slug or None,
                "period": win or None,
                "href": None,
            }
        )
        pace_emitted += 1

    # 5. Routine flood guard holds (`holds` kind='runaway', holdable_type='automation') — check automations.may_see
    if scope_kind == "company":
        routine_emitted = 0
        for row in c.execute(
            "SELECT h.holdable_id, h.reason, h.details FROM holds h "
            "WHERE h.kind=? AND h.holdable_type='automation' AND h.released_at IS NULL ORDER BY h.created_at",
            (holds.RUNAWAY,),
        ):
            if routine_emitted >= 20:
                break
            aid = str(row["holdable_id"])
            auto_row = c.execute("SELECT * FROM automations WHERE id=?", (aid,)).fetchone()
            if not auto_row or not automations.may_see(c, who, automations.flow_of(auto_row), aid=aid):
                continue
            if ("automation", aid) in seen_subjects:
                continue
            seen_subjects.add(("automation", aid))
            aname = str(auto_row["name"] or aid)
            items.append(
                {
                    "id": f"routine:{aid}",
                    "kind": "routine_guard",
                    "subject_kind": "automation",
                    "subject_id": aid,
                    "subject_name": aname,
                    "sentence": f"{aname} tripped its flood guard",
                    "detail": str(row["reason"] or "Held runs wait for release or drop in Routines."),
                    "action_label": "Open Routines",
                    "action_kind": "link",
                    "can_act": True,
                    "target": None,
                    "scope_id": aid,
                    "period": None,
                    "href": "/company/routines",
                }
            )
            routine_emitted += 1

    # 6. Provider quota holds (`holds` kind='usage_limit') — admins only; never expose raw computer/login-profile IDs
    if scope_kind == "company" and is_admin:
        for row in c.execute(
            "SELECT id, holdable_id, reason, until_at FROM holds "
            "WHERE kind=? AND holdable_type='login' AND released_at IS NULL ORDER BY until_at LIMIT 10",
            (holds.LOGIN_LIMIT,),
        ):
            hid = str(row["holdable_id"])
            if ("login", hid) in seen_subjects:
                continue
            seen_subjects.add(("login", hid))
            until = str(row["until_at"] or "")
            label = (
                "Tico AI Gateway"
                if hid == "gateway"
                else "Shared subscription"
                if hid.startswith("sub:")
                else "Provider account"
            )
            items.append(
                {
                    "id": f"provider:{row['id']}",
                    "kind": "provider_quota",
                    "subject_kind": "login",
                    "subject_id": f"provider:{row['id']}",
                    "subject_name": label,
                    "sentence": str(row["reason"] or f"{label} quota reached"),
                    "detail": f"Resets at {until[:16].replace('T', ' ')} UTC. Changed in Providers."
                    if until
                    else "Managed in Providers.",
                    "action_label": "Open Providers",
                    "action_kind": "link",
                    "can_act": True,
                    "target": None,
                    "scope_id": None,
                    "period": None,
                    "href": "/settings/providers",
                }
            )

    return items


def _money_periods(
    caps: dict[str, Any],
    spent_map: dict[str, Any],
    *,
    origin_map: dict[str, LimitOrigin] | None = None,
    always: tuple[str, ...] = ("monthly", "daily"),
) -> list[LimitMoneyPeriod]:
    out: list[LimitMoneyPeriod] = []
    for period, _ in usage_limits.PERIODS:
        cap = caps.get(period + "_usd")
        if cap is None and period not in always:
            continue
        label, reset_label = _PERIOD_LABELS[period]
        skey = _PERIOD_SPENT_KEY[period]
        spent_val = spent_map.get(skey)
        out.append(
            {
                "period": period,
                "label": label,
                "reset_label": reset_label,
                "cap_usd": float(cap) if cap is not None else None,
                "spent_usd": round(float(spent_val), 2) if spent_val is not None else 0.0,
                "origin": (origin_map or {}).get(period, "company"),
            }
        )
    return out


def _primary_money_period(periods: list[LimitMoneyPeriod]) -> LimitMoneyPeriod | None:
    for p in periods:
        if p["period"] == "monthly" and p["cap_usd"] is not None:
            return p
    for p in periods:
        if p["cap_usd"] is not None:
            return p
    for p in periods:
        if p["period"] == "monthly":
            return p
    return periods[0] if periods else None


def _pct(spent: float | None, cap: float | None) -> int | None:
    if spent is None or cap is None or cap <= 0:
        return None
    return min(100, int(round((spent / cap) * 100)))


def read_catalog(c: Any, auth: Any, settings: Any, who: Any, scope_raw: str | None = None) -> LimitsCatalogAnswer:
    """Build the viewer-filtered /limits catalog in a single read transaction."""
    auth.domain(who)
    scope_kind, scope_id = _parse_scope(scope_raw)
    is_admin = bool(auth.bot_admin(who))
    visible_bots = _visible_bots(c, auth, who)
    led_group_ids: set[str] = set() if is_admin else set(groups.led_groups(c, who.actor))
    editable_bots: set[str] = (
        set(visible_bots)
        if is_admin
        else (set(usage.own_bots(c, auth, who)) | set(usage.led_bots(c, who))) & set(visible_bots)
    )

    default_spend = usage_limits.company(c)
    named_groups, _ = usage_limits.groups(c, default_spend)

    # Teams visible to this viewer (admin sees all groups; others see groups they lead or with visible members)
    team_choices: list[LimitTeamChoice] = []
    team_members_map: dict[str, set[str]] = {}
    for gid, meta in sorted(named_groups.items(), key=lambda kv: str(kv[1].get("name") or kv[0]).lower()):
        members = set(usage_limits.members(c, "group:" + gid))
        team_members_map[gid] = members
        if is_admin or gid in led_group_ids or bool(members & set(visible_bots)):
            team_choices.append({"id": gid, "name": str(meta.get("name") or gid)})

    # Validate requested scope against viewer permissions (404 when hidden)
    scope_ref: LimitScopeRef
    scope_team_members: set[str] | None
    if scope_kind == "team":
        if scope_id not in {t["id"] for t in team_choices}:
            raise Problem("not_found", "Team not found", 404)
        scope_ref = {
            "kind": "team",
            "id": scope_id,
            "label": str(named_groups[scope_id].get("name") or scope_id),
        }
        scope_team_members = team_members_map.get(scope_id, set())
    elif scope_kind == "bot":
        if scope_id not in visible_bots:
            raise Problem("not_found", "Agent not found", 404)
        scope_ref = {
            "kind": "bot",
            "id": scope_id,
            "label": str(visible_bots[scope_id].get("display_name") or scope_id),
        }
        scope_team_members = None
    else:
        scope_ref = {"kind": "company", "id": "", "label": "Company"}
        scope_team_members = None

    bot_configs = _bot_config_map(c)
    raw_task_caps = list(
        c.execute("SELECT sender, receiver, per_day FROM task_caps ORDER BY sender, receiver").fetchall()
    )
    task_cap_counts: dict[str, int] = {}
    for tc_row in raw_task_caps:
        snd = str(tc_row["sender"])
        task_cap_counts[snd] = task_cap_counts.get(snd, 0) + 1

    agent_choices: list[LimitAgentChoice] = []
    for slug in sorted(visible_bots, key=lambda s: str(visible_bots[s].get("display_name") or s).lower()):
        own_sp = usage_limits.own(c, slug)
        cfg = bot_configs.get(slug, {}).get("config", {})
        agent_choices.append(
            {
                "slug": slug,
                "name": str(visible_bots[slug].get("display_name") or slug),
                "own_count": _agent_own_count(c, slug, cfg, own_sp, task_cap_counts.get(H.bot_actor(slug), 0)),
            }
        )

    # Match usage.py `_pool_views` strictly: company pool is admins-only, team pools are admins + group leads.
    can_see_company_pool = is_admin
    can_see_team_pools: set[str] = {gid for gid in team_members_map if is_admin or gid in led_group_ids}

    active = _build_active(
        c,
        auth,
        who,
        scope_kind,
        scope_id,
        visible_bots,
        editable_bots,
        scope_team_members,
        default_spend,
        is_admin,
        can_see_company_pool,
        can_see_team_pools,
    )

    # ------------------------------------------------------------------ Money section
    money_rows: list[LimitMoneyRow] = []

    # Company AI pool (redacted if non-admin cannot see every bot in company)
    if scope_kind == "company" or scope_kind == "team" or scope_kind == "bot":
        comp_pool = usage_limits.pool_state(c, usage_limits.COMPANY, default=default_spend)
        comp_spent_map = (
            usage_limits.spent_now(c, scope=usage_limits.COMPANY, default=default_spend) if can_see_company_pool else {}
        )
        comp_periods = _money_periods(comp_pool, comp_spent_map) if can_see_company_pool else []
        comp_primary = _primary_money_period(comp_periods)
        comp_cap = comp_primary["cap_usd"] if comp_primary else None
        comp_spent = comp_primary["spent_usd"] if comp_primary else None
        money_rows.append(
            {
                "id": "ai.company_pool",
                "target": "ai_company_pool",
                "scope_id": "company",
                "title": "AI runs, whole company",
                "subtitle": "Combined cap across every agent",
                "summary": (
                    "Hidden (includes agents outside your view)"
                    if not can_see_company_pool
                    else (
                        f"{_fmt_usd(comp_cap)} a {comp_primary['label'].lower()}"
                        if comp_primary and comp_cap is not None
                        else "No limit"
                    )
                ),
                "window_label": comp_primary["reset_label"] if comp_primary else "UTC month",
                "behavior": "pauses new runs",
                "cap_usd": comp_cap if can_see_company_pool else None,
                "spent_usd": comp_spent if can_see_company_pool else None,
                "percent": _pct(comp_spent, comp_cap) if can_see_company_pool else None,
                "origin": "company",
                "overrides_count": 0,
                "can_edit": is_admin,
                "redacted": not can_see_company_pool,
                "supported_periods": _supported_money_periods(comp_periods),
                "periods": comp_periods,
                "href": None,
            }
        )

    # Team AI pools (filtered by scope and visibility; redacts amount if hidden bots are in the pool)
    target_teams = (
        [t for t in team_choices if t["id"] == scope_id]
        if scope_kind == "team"
        else [t for t in team_choices if scope_id in team_members_map.get(t["id"], set())]
        if scope_kind == "bot"
        else team_choices
    )
    for t in target_teams:
        gid = t["id"]
        members = team_members_map.get(gid, set())
        pool_state = usage_limits.pool_state(c, "group:" + gid, default=default_spend)
        has_cap = any(pool_state.get(k) is not None for k in usage_limits.KEYS)
        if scope_kind == "company" and not has_cap:
            continue
        can_see_pool = gid in can_see_team_pools
        can_edit_pool = is_admin or gid in led_group_ids
        t_spent_map = usage_limits.spent_now(c, scope="group:" + gid, default=default_spend) if can_see_pool else {}
        t_periods = _money_periods(pool_state, t_spent_map) if can_see_pool else []
        t_primary = _primary_money_period(t_periods)
        t_cap = t_primary["cap_usd"] if t_primary else None
        t_spent = t_primary["spent_usd"] if t_primary else None
        money_rows.append(
            {
                "id": f"ai.team_pool:{gid}",
                "target": "ai_team_pool",
                "scope_id": gid,
                "title": f"AI runs, {t['name']}",
                "subtitle": "Team pool, counted independently from per-agent caps",
                "summary": (
                    "Hidden (includes agents outside your view)"
                    if not can_see_pool
                    else (
                        f"{_fmt_usd(t_cap)} a {t_primary['label'].lower()}"
                        if t_primary and t_cap is not None
                        else "No limit"
                    )
                ),
                "window_label": t_primary["reset_label"] if t_primary else "UTC month",
                "behavior": "pauses new runs",
                "cap_usd": t_cap if can_see_pool else None,
                "spent_usd": t_spent if can_see_pool else None,
                "percent": _pct(t_spent, t_cap) if can_see_pool else None,
                "origin": "team",
                "overrides_count": 0,
                "can_edit": can_edit_pool,
                "redacted": not can_see_pool,
                "supported_periods": _supported_money_periods(t_periods),
                "periods": t_periods,
                "href": None,
            }
        )

    # Per-agent AI spend (company default, or effective agent row when scoped to a bot)
    # Match usage.py `_usage_bots`: only admins, owners, and team leads see per-bot spend figures.
    if scope_kind == "bot":
        can_see_bot_spend = is_admin or scope_id in editable_bots
        if can_see_bot_spend:
            own_sp = usage_limits.own(c, scope_id)
            eff_caps = {
                k: (own_sp[k] if own_sp.get(k) is not None else default_spend.get(k)) for k in usage_limits.KEYS
            }
            origins: dict[str, LimitOrigin] = {
                p: ("own" if own_sp.get(p + "_usd") is not None else "company") for p, _ in usage_limits.PERIODS
            }
            bot_spent_map = usage_limits.spent_now(c, bot=scope_id, default=default_spend)
            b_periods = _money_periods(eff_caps, bot_spent_map, origin_map=origins)
            b_primary = _primary_money_period(b_periods)
            b_cap = b_primary["cap_usd"] if b_primary else None
            b_spent = b_primary["spent_usd"] if b_primary else None
        else:
            b_periods = []
            b_primary = None
            b_cap = None
            b_spent = None
        money_rows.append(
            {
                "id": f"ai.agent:{scope_id}",
                "target": "ai_agent",
                "scope_id": scope_id,
                "title": f"AI runs, {scope_ref['label']}",
                "subtitle": "Own cap, or inherits the company per-agent default",
                "summary": (
                    "Hidden (managed by this agent's owner or team lead)"
                    if not can_see_bot_spend
                    else (
                        f"{_fmt_usd(b_cap)} a {b_primary['label'].lower()}"
                        if b_primary and b_cap is not None
                        else "No limit"
                    )
                ),
                "window_label": b_primary["reset_label"] if b_primary else "UTC month",
                "behavior": "pauses new runs",
                "cap_usd": b_cap,
                "spent_usd": b_spent,
                "percent": _pct(b_spent, b_cap),
                "origin": b_primary["origin"] if b_primary else "company",
                "overrides_count": 0,
                "can_edit": scope_id in editable_bots,
                "redacted": not can_see_bot_spend,
                "supported_periods": _supported_money_periods(b_periods),
                "periods": b_periods,
                "href": None,
            }
        )
    else:
        agent_override_count = sum(
            1 for slug in visible_bots if any(usage_limits.own(c, slug).get(k) is not None for k in usage_limits.KEYS)
        )
        def_periods = _money_periods(default_spend, {})
        def_primary = _primary_money_period(def_periods)
        def_cap = def_primary["cap_usd"] if def_primary else None
        money_rows.append(
            {
                "id": "ai.agent_default",
                "target": "ai_default",
                "scope_id": "company",
                "title": "AI runs, each agent by default",
                "subtitle": "Applied to every agent without its own cap",
                "summary": (
                    f"{_fmt_usd(def_cap)} a {def_primary['label'].lower()}"
                    if def_primary and def_cap is not None
                    else "No limit"
                ),
                "window_label": def_primary["reset_label"] if def_primary else "UTC month",
                "behavior": "pauses new runs",
                "cap_usd": def_cap,
                "spent_usd": None,
                "percent": None,
                "origin": "company",
                "overrides_count": agent_override_count,
                "can_edit": is_admin,
                "redacted": False,
                "supported_periods": _supported_money_periods(def_periods),
                "periods": def_periods,
                "href": None,
            }
        )

    # Decide monthly cap (company-wide)
    if scope_kind == "company":
        decide_cap_raw = float(judge.budget_cap(c, settings) or 0)
        decide_cap = decide_cap_raw if decide_cap_raw > 0 else None
        decide_spent = round(float(judge.spent_this_month(c) or 0), 2)
        money_rows.append(
            {
                "id": "decide.monthly",
                "target": "decide_monthly",
                "scope_id": "company",
                "title": "Decide",
                "subtitle": "Server model checks, routing, and rule reviews",
                "summary": f"{_fmt_usd(decide_cap)} a month" if decide_cap is not None else "No limit",
                "window_label": "UTC month",
                "behavior": "skips new checks",
                "cap_usd": decide_cap,
                "spent_usd": decide_spent,
                "percent": _pct(decide_spent, decide_cap),
                "origin": "company",
                "overrides_count": 0,
                "can_edit": is_admin,
                "redacted": False,
                "supported_periods": ["monthly"],
                "periods": [
                    {
                        "period": "monthly",
                        "label": "Month",
                        "reset_label": "UTC month",
                        "cap_usd": decide_cap,
                        "spent_usd": decide_spent,
                        "origin": "company",
                    }
                ],
                "href": None,
            }
        )

        # Routines with per_30m spend caps (read-only summary filtered by automations.may_see)
        routine_caps: list[tuple[str, str, float]] = []
        for row in c.execute("SELECT * FROM automations WHERE enabled=1 ORDER BY name"):
            aid = str(row["id"])
            flow = automations.flow_of(row)
            if not automations.may_see(c, who, flow, aid=aid):
                continue
            sc = flow.get("spend_cap") if isinstance(flow, dict) else None
            per30 = sc.get("per_30m") if isinstance(sc, dict) else None
            if isinstance(per30, (int, float)) and not isinstance(per30, bool) and per30 > 0:
                routine_caps.append((aid, str(row["name"] or aid), float(per30)))
        money_rows.append(
            {
                "id": "routine.per_30m",
                "target": "ai_default",
                "scope_id": "company",
                "title": "Routines",
                "subtitle": (
                    ", ".join(f"{name}: {_fmt_usd(cap)} per 30m" for _, name, cap in routine_caps[:3])
                    if routine_caps
                    else "Follow each agent's own spend limit unless set on a routine"
                ),
                "summary": f"{len(routine_caps)} routine cap{'s' if len(routine_caps) != 1 else ''}"
                if routine_caps
                else "Follows agent limit",
                "window_label": "Rolling 30 min",
                "behavior": "skips the AI step",
                "cap_usd": routine_caps[0][2] if len(routine_caps) == 1 else None,
                "spent_usd": None,
                "percent": None,
                "origin": "company",
                "overrides_count": len(routine_caps),
                "can_edit": False,
                "redacted": False,
                "supported_periods": ["per_30m"],
                "periods": [],
                "href": "/company/routines",
            }
        )

        # Letters out monthly cap
        letters_info = channel_hooks.mail().letters_cap(c)
        lcap = letters_info.get("monthly_cap_usd")
        lspent = float(letters_info.get("month_spend_usd") or 0)
        money_rows.append(
            {
                "id": "letters.monthly",
                "target": "letters_monthly",
                "scope_id": "company",
                "title": "Letters",
                "subtitle": "Postage for physical mail",
                "summary": f"{_fmt_usd(lcap)} a month" if lcap is not None else "No limit",
                "window_label": "UTC month",
                "behavior": "says no",
                "cap_usd": float(lcap) if lcap is not None else None,
                "spent_usd": round(lspent, 2),
                "percent": _pct(lspent, float(lcap) if lcap is not None else None),
                "origin": "company",
                "overrides_count": 0,
                "can_edit": is_admin,
                "redacted": False,
                "supported_periods": ["monthly"],
                "periods": [
                    {
                        "period": "monthly",
                        "label": "Month",
                        "reset_label": "UTC month",
                        "cap_usd": float(lcap) if lcap is not None else None,
                        "spent_usd": round(lspent, 2),
                        "origin": "company",
                    }
                ],
                "href": None,
            }
        )

        # Phone alerts monthly cap (company & personal)
        comp_alert_row = c.execute("SELECT monthly_cap FROM alert_company_settings WHERE id=1").fetchone()
        comp_alert_cap = int(comp_alert_row[0]) if comp_alert_row else 50
        comp_alert_spent = float(personal_alerts.spend(c) or 0)
        my_alert_cap = None
        if who.role in ("owner", "human"):
            me_prefs = personal_alerts.prefs(c, H.actor_id(who.actor))
            my_alert_cap = int(me_prefs["monthly_cap"])
        money_rows.append(
            {
                "id": "alerts.monthly",
                "target": "alerts_company",
                "scope_id": "company",
                "title": "Phone alerts",
                "subtitle": (
                    f"Company cap {_fmt_usd(comp_alert_cap)}; your personal cap {_fmt_usd(my_alert_cap)}"
                    if my_alert_cap is not None
                    else "SMS and urgent phone calls"
                ),
                "summary": f"{_fmt_usd(comp_alert_cap)} a month",
                "window_label": "UTC month",
                "behavior": "holds until next month",
                "cap_usd": float(comp_alert_cap),
                "spent_usd": round(comp_alert_spent, 2),
                "percent": _pct(comp_alert_spent, float(comp_alert_cap)),
                "origin": "company",
                "overrides_count": 0,
                "can_edit": is_admin,
                "redacted": False,
                "supported_periods": ["monthly"],
                "periods": [
                    {
                        "period": "monthly",
                        "label": "Month",
                        "reset_label": "UTC month",
                        "cap_usd": float(comp_alert_cap),
                        "spent_usd": round(comp_alert_spent, 2),
                        "origin": "company",
                    }
                ],
                "href": None,
            }
        )

    # ------------------------------------------------------------------ Pace section (live enforcers ONLY)
    bot_run_scope = f"bot:{scope_id}" if scope_kind == "bot" else "company"
    bot_run_windows, bot_run_summary, bot_run_origin = _pace_windows(c, bot_run_scope, "bot.run")
    auto_run_windows, auto_run_summary, auto_run_origin = _pace_windows(c, "company", "task.auto_run")
    chat_windows, chat_summary, chat_origin = _pace_windows(c, "company", "bot.message")
    pr_req_windows, pr_req_summary, pr_req_origin = _pace_windows(c, "company", "pr.requeue")
    thread_wake_hr = int(threads_mod.LOOP_GUARD_PER_HOUR)
    unsolicited_day = int(H.UNSOLICITED_PER_DAY)
    can_edit_bot_run = (is_admin or bool(auth.bot_manager(c, who, scope_id))) if scope_kind == "bot" else is_admin

    # Visible task_caps pairs (filtered by scope and viewer)
    pairs: list[LimitPairCap] = []
    people_names = {f"human:{r['id']}": str(r["name"] or r["id"]) for r in c.execute("SELECT id, name FROM humans")}
    bot_names = {H.bot_actor(slug): str(row.get("display_name") or slug) for slug, row in visible_bots.items()}
    actor_names = {**people_names, **bot_names}
    for row in raw_task_caps:
        sender = str(row["sender"])
        receiver = str(row["receiver"])
        if sender.startswith("bot:") and H.actor_id(sender) not in visible_bots:
            continue
        if scope_kind == "bot" and sender != H.bot_actor(scope_id):
            continue
        if scope_kind == "team" and scope_team_members is not None:
            if not (sender.startswith("bot:") and H.actor_id(sender) in scope_team_members):
                continue
        used = len(task_caps.counted(c, sender, receiver))
        can_edit_pair = _can_set_task_cap(c, auth, who, sender)
        pairs.append(
            {
                "sender": sender,
                "sender_name": actor_names.get(sender, sender),
                "receiver": receiver,
                "receiver_name": actor_names.get(receiver, receiver),
                "per_day": int(row["per_day"]),
                "used_today": used,
                "can_edit": can_edit_pair,
            }
        )

    pace_rows: list[LimitPaceRow] = [
        {
            "id": "bot.run",
            "enforcer_id": "bot.run",
            "title": "Agent run pace",
            "subtitle": "Starts per agent",
            "summary": bot_run_summary,
            "window_label": "Sliding window",
            "behavior": "waits",
            "behavior_label": "waits",
            "can_edit": can_edit_bot_run,
            "target": "pace_override",
            "action": "bot.run",
            "scope_id": bot_run_scope,
            "origin": bot_run_origin,
            "windows": bot_run_windows,
        },
        {
            "id": "task.auto_run",
            "enforcer_id": "task.auto_run",
            "title": "Automatic task runs",
            "subtitle": "On any one task",
            "summary": auto_run_summary,
            "window_label": "Sliding window",
            "behavior": "waits",
            "behavior_label": "waits",
            "can_edit": is_admin and scope_kind == "company",
            "target": "pace_override",
            "action": "task.auto_run",
            "scope_id": "company",
            "origin": auto_run_origin,
            "windows": auto_run_windows,
        },
        {
            "id": "task_caps",
            "enforcer_id": "task_caps",
            "title": "Tasks sent to a manager",
            "subtitle": "Per sender-to-manager pair",
            "summary": (f"{len(pairs)} pair cap{'s' if len(pairs) != 1 else ''}" if pairs else "No pair caps set"),
            "window_label": "Team-local day",
            "behavior": "says_no",
            "behavior_label": "says no",
            "can_edit": (
                is_admin
                or any(p["can_edit"] for p in pairs)
                or any(_can_set_task_cap(c, auth, who, H.bot_actor(slug)) for slug in visible_bots)
            ),
            "target": "task_cap",
            "pairs": pairs,
        },
        {
            "id": "thread.wake",
            "enforcer_id": "thread.wake",
            "title": "Thread wakes",
            "subtitle": "Agents waking each other in a thread",
            "summary": f"{thread_wake_hr} an hour in each thread",
            "window_label": "Sliding window",
            "behavior": "waits",
            "behavior_label": "waits",
            "can_edit": False,
            "target": None,
        },
        {
            "id": "bot.message",
            "enforcer_id": "bot.message",
            "title": "Direct agent-to-agent chat",
            "subtitle": "Messages outside a thread",
            "summary": chat_summary,
            "window_label": "Sliding window",
            "behavior": "says_no",
            "behavior_label": "says no",
            "can_edit": is_admin and scope_kind == "company",
            "target": "pace_override",
            "action": "bot.message",
            "scope_id": "company",
            "origin": chat_origin,
            "windows": chat_windows,
        },
        {
            "id": "bot.unsolicited",
            "enforcer_id": "bot.unsolicited",
            "title": "Unsolicited messages",
            "subtitle": "From an agent to a person",
            "summary": f"{unsolicited_day} a day to each person",
            "window_label": "UTC day",
            "behavior": "says_no",
            "behavior_label": "says no",
            "can_edit": False,
            "target": None,
        },
        {
            "id": "pr.requeue",
            "enforcer_id": "pr.requeue",
            "title": "PR requeues",
            "subtitle": "On any one task",
            "summary": pr_req_summary,
            "window_label": "Sliding window",
            "behavior": "try_again",
            "behavior_label": "try again after",
            "can_edit": is_admin and scope_kind == "company",
            "target": "pace_override",
            "action": "pr.requeue",
            "scope_id": "company",
            "origin": pr_req_origin,
            "windows": pr_req_windows,
        },
    ]

    # ------------------------------------------------------------------ Safety net (runaway guard)
    # Match turn_budgets.py `_manager`: only managers/admins see a bot's live run counts, own overrides, and held text.
    team_tb = turn_budgets.team(c)
    safety: LimitRunawaySection
    if scope_kind == "bot":
        is_bot_manager = is_admin or bool(auth.bot_manager(c, who, scope_id))
        if is_bot_manager:
            cfg_entry = bot_configs.get(scope_id, {"config": {}, "revision": 1})
            declared = cfg_entry["config"]
            own_tb = turn_budgets.own_for_bot(c, scope_id, declared)
            eff_tb = turn_budgets.limits(c, declared, bot=scope_id)
            runs_tb = turn_budgets.counts(c, scope_id)
            held_tb = turn_budgets.get(c, scope_id)
            safety = {
                "turns_per_hour": int(eff_tb["turns_per_hour"]),
                "turns_per_day": int(eff_tb["turns_per_day"]),
                "own_hour": own_tb["turns_per_hour"],
                "own_day": own_tb["turns_per_day"],
                "team_hour": int(team_tb["turns_per_hour"]),
                "team_day": int(team_tb["turns_per_day"]),
                "origin_hour": "own" if own_tb["turns_per_hour"] is not None else "company",
                "origin_day": "own" if own_tb["turns_per_day"] is not None else "company",
                "runs_hour": int(runs_tb["hour"]),
                "runs_day": int(runs_tb["day"]),
                "held": bool(held_tb.get("held_at")),
                "held_sentence": str(held_tb.get("reason") or "") or None,
                "hold_id": str(held_tb.get("hold_id") or "") or None,
                "revision": int(cfg_entry["revision"]),
                "can_edit": True,
                "can_release": bool(held_tb.get("held_at")),
                "routine_summary": "Routines stop on their own after 500 runs in 10 minutes, or 120 spread across 20 minutes.",
            }
        else:
            held_tb = turn_budgets.get(c, scope_id)
            safety = {
                "turns_per_hour": int(team_tb["turns_per_hour"]),
                "turns_per_day": int(team_tb["turns_per_day"]),
                "own_hour": None,
                "own_day": None,
                "team_hour": int(team_tb["turns_per_hour"]),
                "team_day": int(team_tb["turns_per_day"]),
                "origin_hour": "company",
                "origin_day": "company",
                "runs_hour": None,
                "runs_day": None,
                "held": bool(held_tb.get("held_at")),
                "held_sentence": None,
                "revision": None,
                "can_edit": False,
                "can_release": False,
                "routine_summary": "Routines stop on their own after 500 runs in 10 minutes, or 120 spread across 20 minutes.",
            }
    else:
        safety = {
            "turns_per_hour": int(team_tb["turns_per_hour"]),
            "turns_per_day": int(team_tb["turns_per_day"]),
            "own_hour": None,
            "own_day": None,
            "team_hour": int(team_tb["turns_per_hour"]),
            "team_day": int(team_tb["turns_per_day"]),
            "origin_hour": "company",
            "origin_day": "company",
            "runs_hour": None,
            "runs_day": None,
            "held": False,
            "held_sentence": None,
            "revision": None,
            "can_edit": is_admin,
            "can_release": False,
            "routine_summary": "Routines stop on their own after 500 runs in 10 minutes, or 120 spread across 20 minutes.",
        }

    set_elsewhere: list[LimitElsewhereLink] = [
        {"label": "Computers", "detail": "runs at once on each computer", "href": "/settings/computers"},
        {"label": "Providers", "detail": "live runs a plan allows", "href": "/settings/providers"},
        {"label": "Pipelines", "detail": "stage WIP and snooze limits", "href": "/tasks"},
        {"label": "People", "detail": "agents each person may add", "href": "/settings/people"},
        {"label": "Agent settings", "detail": "longest run", "href": "/settings/agents"},
    ]

    return {
        "scope": scope_ref,
        "scopes": {"teams": team_choices, "agents": agent_choices},
        "active": active,
        "money": {
            "rows": money_rows,
            "count_subscription": bool(default_spend.get("count_subscription", True)),
            "can_toggle_subscription": is_admin,
        },
        "pace": {"rows": pace_rows},
        "safety": safety,
        "set_elsewhere": set_elsewhere,
        "person_rule": PERSON_RULE,
    }


def _usage_limit_body(body: LimitPatch) -> M.UsageLimit:
    period = body.period or "monthly"
    field_name = f"{period}_usd"
    if body.no_limit or body.use_default:
        val: float | None = None
    else:
        if body.amount_usd is None or body.amount_usd <= 0:
            raise Problem("limit", "Enter a positive dollar amount, or turn on No limit / Use default", 422)
        val = body.amount_usd
    return M.UsageLimit(**{field_name: val})  # type: ignore[arg-type]


def _whole_alert_dollars(amount_usd: float | None, max_usd: int) -> int:
    if amount_usd is None:
        raise Problem("limit", "amount_usd is required for phone alert caps", 422)
    if not float(amount_usd).is_integer():
        raise Problem("limit", "Enter whole dollars for phone alert caps", 422)
    cap_int = int(amount_usd)
    if cap_int < 0 or cap_int > max_usd:
        raise Problem("limit", f"Alert cap must be between $0 and ${max_usd:,}", 422)
    return cap_int


def _apply_patch(c: Any, request: Request, deps: Any, who: Any, body: LimitPatch, *, via: str | None = None) -> None:
    auth = deps.auth
    admin = turn_budgets._services(request).settings_admin
    target = body.target

    if target == "ai_company_pool":
        usage.save_pool(c, auth, who, usage_limits.COMPANY, _usage_limit_body(body), via=via)
        return

    if target == "ai_team_pool":
        if not body.scope_id:
            raise Problem("limit", "scope_id is required for a team pool", 422)
        usage.save_pool(c, auth, who, "group:" + body.scope_id, _usage_limit_body(body), via=via)
        return

    if target == "ai_default":
        if not auth.bot_admin(who):
            raise Problem("forbidden", "Only the owner and administrators set the company default", 403)
        stored = usage_limits.company(c)
        changed = usage.amounts(c, _usage_limit_body(body))
        value = {
            **{key: stored[key] for key in usage_limits.KEYS},
            **changed,
            "count_subscription": bool(stored["count_subscription"]),
        }
        usage_limits.save_default(c, value, value["count_subscription"], who.actor)
        H.event(c, who.actor, "usage.default", "company", value)
        return

    if target == "ai_agent":
        if not body.scope_id:
            raise Problem("limit", "scope_id is required for an agent limit", 422)
        if body.no_limit:
            raise Problem(
                "limit",
                "Agent caps cannot bypass the company default; use use_default to clear an agent's own cap",
                422,
            )
        usage.save_limit(c, auth, who, body.scope_id, _usage_limit_body(body), via=via)
        return

    if target == "count_subscription":
        if not auth.bot_admin(who):
            raise Problem("forbidden", "Only the owner and administrators change whether plan runs count", 403)
        if body.enabled is None:
            raise Problem("limit", "enabled is required", 422)
        stored = usage_limits.company(c)
        value = {**{key: stored[key] for key in usage_limits.KEYS}, "count_subscription": bool(body.enabled)}
        usage_limits.save_default(c, value, bool(body.enabled), who.actor)
        H.event(c, who.actor, "usage.default", "company", value)
        return

    if target == "decide_monthly":
        if not auth.bot_admin(who):
            raise Problem("forbidden", "Only the owner and administrators set the Decide monthly cap", 403)
        if body.period is not None and body.period != "monthly":
            raise Problem("limit", "Decide only supports a monthly cap", 422)
        if body.no_limit:
            cap_val = 0.0
        else:
            if body.amount_usd is None or body.amount_usd < 0.01 or body.amount_usd > 100_000:
                raise Problem("limit", "Enter between $0.01 and $100,000, or turn on No limit", 422)
            cap_val = float(body.amount_usd)
        maintenance.save_settings(c, who.actor, monthly_cap_usd=cap_val)
        return

    if target == "letters_monthly":
        if body.period is not None and body.period != "monthly":
            raise Problem("limit", "Physical letters only supports a monthly cap", 422)
        if body.no_limit:
            cap_micros: int | None = None
        else:
            if body.amount_usd is None or body.amount_usd < 0 or body.amount_usd > 1_000_000:
                raise Problem("limit", "Enter between $0 and $1,000,000 ($0 blocks postage), or turn on No limit", 422)
            cap_micros = int(round(float(body.amount_usd) * 1_000_000))
        channel_hooks.mail().set_letters_cap(c, auth, who, cap_micros)
        return

    if target == "alerts_company":
        if body.period is not None and body.period != "monthly":
            raise Problem("limit", "Phone alerts only support a monthly cap", 422)
        if body.no_limit:
            raise Problem("limit", "Phone alerts require a dollar cap (0 disables paid alerts)", 422)
        cap_int = _whole_alert_dollars(body.amount_usd, 100_000)
        c.execute("UPDATE alert_company_settings SET monthly_cap=? WHERE id=1", (cap_int,))
        c.execute("UPDATE personal_alerts SET next_attempt_at=NULL WHERE state='pending'")
        H.event(c, who.actor, "alerts.company_cap", "", {"monthly_cap": cap_int})
        return

    if target == "alerts_me":
        if body.period is not None and body.period != "monthly":
            raise Problem("limit", "Phone alerts only support a monthly cap", 422)
        if body.no_limit:
            raise Problem("limit", "Phone alerts require a dollar cap (0 disables paid alerts)", 422)
        cap_int = _whole_alert_dollars(body.amount_usd, 10_000)
        personal_alerts.update(c, H.actor_id(who.actor), personal_alerts.Preferences(monthly_cap=cap_int), auth)
        return

    if target == "runaway_default":
        if not auth.bot_admin(who):
            raise Problem("forbidden", "Only an owner or an admin sets the runaway guard defaults", 403)
        if body.scope_id not in (None, "", "company"):
            raise Problem("limit", "runaway_default only applies company-wide (omit scope_id or pass 'company')", 422)
        payload: dict[str, Any] = {}
        if body.no_limit:
            if body.turns_per_hour is None and body.turns_per_day is None:
                payload["turns_per_hour"] = 0
                payload["turns_per_day"] = 0
            else:
                if body.turns_per_hour is not None:
                    payload["turns_per_hour"] = 0
                if body.turns_per_day is not None:
                    payload["turns_per_day"] = 0
        else:
            if body.turns_per_hour is not None:
                if body.turns_per_hour < 1:
                    raise Problem("limit", "Enter at least 1 run per hour, or turn on No limit", 422)
                payload["turns_per_hour"] = body.turns_per_hour
            if body.turns_per_day is not None:
                if body.turns_per_day < 1:
                    raise Problem("limit", "Enter at least 1 run per day, or turn on No limit", 422)
                payload["turns_per_day"] = body.turns_per_day
            if not payload:
                raise Problem("limit", "turns_per_hour or turns_per_day is required", 422)
        turn_budgets.set_team(c, who.actor, turn_budgets.TeamBudgets(**payload))
        return

    if target == "runaway_bot":
        if not body.scope_id:
            raise Problem("limit", "scope_id is required for a bot runaway limit", 422)
        if body.expected_revision is None:
            raise Problem("version_conflict", "expected_revision is required for a bot runaway limit", 422)
        bot = (H.resolve_bot(c, body.scope_id) or {}).get("id", body.scope_id)
        if not H.bot(c, bot):
            raise Problem("not_found", "Bot not found", 404)
        auth.require_see(c, who, bot)
        payload = {"expected_revision": body.expected_revision}
        if body.use_default:
            payload["turns_per_hour"] = None
            payload["turns_per_day"] = None
        elif body.no_limit:
            if body.turns_per_hour is None and body.turns_per_day is None:
                payload["turns_per_hour"] = 0
                payload["turns_per_day"] = 0
            else:
                if body.turns_per_hour is not None:
                    payload["turns_per_hour"] = 0
                if body.turns_per_day is not None:
                    payload["turns_per_day"] = 0
        else:
            if body.turns_per_hour is not None:
                if body.turns_per_hour < 1:
                    raise Problem("limit", "Enter at least 1 run per hour, or turn on No limit", 422)
                payload["turns_per_hour"] = body.turns_per_hour
            if body.turns_per_day is not None:
                if body.turns_per_day < 1:
                    raise Problem("limit", "Enter at least 1 run per day, or turn on No limit", 422)
                payload["turns_per_day"] = body.turns_per_day
            if "turns_per_hour" not in payload and "turns_per_day" not in payload:
                raise Problem("limit", "turns_per_hour or turns_per_day is required", 422)
        turn_budgets.set_bot(admin, c, who, bot, turn_budgets.BotBudget(**payload))
        return

    if target == "task_cap":
        if not body.scope_id or not body.receiver:
            raise Problem("limit", "scope_id (sender) and receiver are required for a task cap", 422)
        sender = task_caps._teammate(c, body.scope_id)
        receiver = task_caps._teammate(c, body.receiver)
        if task_caps.may_set(c, auth, who, sender) != "direct":
            raise Problem("forbidden", "Bots propose their own task caps via /api/v2/task-caps", 403)
        if receiver not in task_caps.above(c, sender):
            raise Problem("validation", "Receiver must be a manager above the sender", 422)
        if body.no_limit or body.use_default:
            per_day: int | None = None
        else:
            if body.count is None or body.count < 0:
                raise Problem("limit", "count is required unless no_limit or use_default is set", 422)
            per_day = body.count
        task_caps.apply(c, who.actor, sender, receiver, per_day, via=via)
        return

    if target == "pace_override":
        action = body.action or ""
        if action not in EDITABLE_PACE_ACTIONS:
            raise Problem("limit", "Unsupported Pace action for override", 422)
        window = body.window or ""
        if window not in limits_mod.CEILINGS.get(action, {}):
            raise Problem("limit", f"Window '{window}' is not supported for {action}", 422)
        if body.expected_revision is None:
            raise Problem("version_conflict", "expected_revision is required for a Pace override", 422)
        if body.use_default and body.no_limit:
            raise Problem("limit", "Choose either use_default or no_limit, not both", 422)
        if (body.use_default or body.no_limit) and body.count is not None:
            raise Problem("limit", "Omit count when setting use_default or no_limit", 422)
        ov_scope = body.scope_id or "company"
        if ov_scope == "company":
            if not auth.bot_admin(who):
                raise Problem("forbidden", "Only the owner and administrators change company Pace limits", 403)
        elif ov_scope.startswith("bot:") and action == "bot.run":
            slug = ov_scope.split(":", 1)[1]
            bot = (H.resolve_bot(c, slug) or {}).get("id", slug)
            if not H.bot(c, bot):
                raise Problem("not_found", "Bot not found", 404)
            auth.require_see(c, who, bot)
            admin._manager(c, who, bot, agent_ops=False)
            ov_scope = f"bot:{bot}"
        else:
            raise Problem("limit", "Invalid scope for Pace override", 422)

        before_eff = int(limits_mod.ceilings(action, scope=ov_scope, conn=c).get(window, 0))
        if body.use_default:
            limits_mod.clear_override(
                c, ov_scope, action, window, actor=who.actor, expected_revision=body.expected_revision
            )
        elif body.no_limit:
            limits_mod.set_override(c, ov_scope, action, window, 0, who.actor, expected_revision=body.expected_revision)
        else:
            if body.count is None or body.count < 1:
                raise Problem("limit", "Enter at least 1, or turn on No limit", 422)
            limits_mod.set_override(
                c, ov_scope, action, window, int(body.count), who.actor, expected_revision=body.expected_revision
            )
        after_eff = int(limits_mod.ceilings(action, scope=ov_scope, conn=c).get(window, 0))
        raised = before_eff > 0 and (after_eff == 0 or after_eff > before_eff)
        readmitted = limits_mod.readmit_raised(c, ov_scope, action, who.actor) if raised else []
        H.event(
            c,
            who.actor,
            "limits.pace_override",
            f"{ov_scope}:{action}:{window}",
            {
                "before": before_eff,
                "after": after_eff,
                "use_default": body.use_default,
                "readmitted": len(readmitted),
            },
        )
        return


router = api_routing.router()


@router.get(
    "/api/v2/limits",
    **api_v2(
        "Limits",
        "getLimits",
        "All live limits, active blockers, and editable operational caps filtered to what the caller may see",
        LimitsCatalogAnswer,
        responses={"404": error("not_found: scope not found or outside the caller's view")},
    ),
)
def get_limits(
    request: Request,
    deps: Injected,
    scope: str | None = Query(default=None, description="company, team:<id>, or bot:<slug>"),
) -> LimitsCatalogAnswer:
    who = request.state.identity
    with deps.store.read_transaction() as c:
        return read_catalog(c, deps.auth, deps.settings, who, scope)


@router.patch(
    "/api/v2/limits",
    **api_v2(
        "Limits",
        "patchLimits",
        "Update one operational limit through its owning store's authorization and audit rules",
        LimitsCatalogAnswer,
        responses={
            "403": error("forbidden: caller lacks authority to change this limit"),
            "404": error("not_found: target scope does not exist"),
            "409": error("version_conflict: bot configuration changed before saving"),
        },
    ),
)
def patch_limits(request: Request, body: LimitPatch, deps: Injected) -> LimitsCatalogAnswer:
    who = request.state.identity
    deps.auth.domain(who)
    # Limit changes through /api/v2/limits are always person-initiated (or a confirmed Confirm card).
    if who.role not in ("owner", "human"):
        raise Problem("forbidden", "Only people may change limits via /api/v2/limits", 403)
    if not_in_person(who, tap=True):
        raise Problem("confirm_required", "Confirm this limit change first", 403)

    if body.target == "alerts_company":
        personal_alerts._admin(deps.store, deps.auth, request)
    elif body.target == "alerts_me":
        personal_alerts._own(deps.store, request)
    _parse_scope(body.scope)

    def work(c: Any) -> dict[str, Any]:
        fresh = deps.auth.fresh_identity(c, who)
        if body.target == "alerts_company" and deps.auth.company_role(fresh) not in ("owner", "admin"):
            raise Problem("forbidden", "Only an owner or admin changes the company alert cap", 403)
        _validate_scope(c, deps.auth, fresh, body.scope)
        _apply_patch(c, request, deps, fresh, body, via=fresh.via or None)
        return {"ok": True, "target": body.target}

    if body.target in ("alerts_company", "alerts_me"):
        service = request.app.state.personal_alerts
        with service.lock:
            deps.mutate(request, body, work)
    else:
        deps.mutate(request, body, work)

    with deps.store.read_transaction() as c:
        return read_catalog(c, deps.auth, deps.settings, who, body.scope)


@router.post(
    "/api/v2/limits/release",
    **api_v2(
        "Limits",
        "releaseLimitRunaway",
        "Release a bot's runaway hold without clearing unrelated failure or claim holds",
        LimitsReleaseAnswer,
        responses={
            "403": error("forbidden: only the bot's manager, owner, admin, or Agent Ops may release it"),
            "404": error("not_found: bot does not exist"),
        },
    ),
)
def release_runaway(request: Request, body: LimitRelease, deps: Injected) -> LimitsReleaseAnswer:
    who = request.state.identity
    deps.auth.domain(who)
    _parse_scope(body.scope)

    def work(c: Any) -> dict[str, Any]:
        fresh = deps.auth.fresh_identity(c, who)
        _validate_scope(c, deps.auth, fresh, body.scope)
        admin = turn_budgets._services(request).settings_admin
        bot = (H.resolve_bot(c, body.bot) or {}).get("id", body.bot)
        turn_budgets.check_release(c, deps.auth, admin, fresh, bot)
        released = bool(turn_budgets.release(c, fresh.actor, bot, hold_id=body.hold_id))
        return {"bot": bot, "released": released}

    receipt = cast(dict[str, Any], deps.mutate(request, body, work))
    with deps.store.read_transaction() as c:
        catalog = read_catalog(c, deps.auth, deps.settings, who, body.scope)
    return {
        "bot": str(receipt["bot"]),
        "released": bool(receipt["released"]),
        "catalog": catalog,
    }
