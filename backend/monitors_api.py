# pyright: strict
"""Plain Rules over HTTP: scoped listing (`on=<kind>:<id>`), flat unified Rules inventory (`scope=all|internal|
external|pipelines|agents|system`), plain preview, and plain save (including Owner/Admin Health `ask` update).

- `GET /api/v2/monitors`:
  - With `scope` (`all`, `internal`, `external`, `pipelines`, `agents`, `system`): returns a paged, permission-filtered
    flat inventory across `org_rules`, `stage_rules`, `rules` (agent wakes), and `system:health`, filterable by
    `action` and `q` (search).
  - Otherwise (scoped `on=<kind>:<id>`, default `company:`): returns the sweep Rules watching that place, grouped
    narrowest first (task -> stage -> pipeline -> company, or system:health).
- `POST /api/v2/monitors/{on}/preview`: previews a saved or draft plain sweep Rule on up to 5 readable open tasks.
  Facts-only rules (`ask == ""`) evaluate deterministically ($0 free) even when Decide is unconfigured. System Health
  is not previewable here (the Health page itself is the preview -> 422 `not_previewable`).
- `POST /api/v2/monitors/{on}`: a person saves a plain sweep Rule (`ask` + `do` + `timer` + `cond`) where `on` says
  (including `system:health`, where Owner/Admin may update Health's plain-English `ask`). Wake sweep rules are
  receipt-free; bots get 403.
"""

from typing import TYPE_CHECKING, Any, Literal, cast

from fastapi import Request
from pydantic import Field

from . import api_routing
from . import hubdb as _hubdb
from . import monitor_actions, monitor_core
from . import stage_rules as _stage_rules
from . import stage_rules_api
from .api_contract import api_v2
from .deps import Injected
from .models import Contract
from .store import Problem

if TYPE_CHECKING:
    import sqlite3
    from contextlib import AbstractContextManager

H: Any = _hubdb
SR: Any = _stage_rules
Row = dict[str, Any]

KINDS = ("task", "stage", "pipeline", "company", "system", "bot")
SYSTEM_TARGETS = ("health",)
SCOPES = ("all", "internal", "external", "pipelines", "agents", "system")
PREVIEW_TASKS = 5  # open tasks a preview asks about, at most
LISTED = 200  # rules one scoped listing returns, at most


class MonitorDraft(Contract):
    """A plain sweep Rule as a caller writes it (`ask` blank = $0 facts-only; fixed `do`)."""

    name: str = Field(default="", max_length=stage_rules_api.NAME_MAX)
    ask: str = Field(default="", max_length=monitor_core.ASK_CHARS)
    do: Literal["wake_owner", "tell_manager", "leave_alone", "file"] = Field(default="wake_owner")
    timer: dict[str, Any] = Field(default_factory=lambda: {"kind": "quiet", "hours": 2})
    cond: dict[str, Any] = Field(default_factory=dict)
    reason: str = Field(default="", max_length=stage_rules_api.TEXT_MAX)


class MonitorPreview(Contract):
    monitor_id: str | None = Field(default=None, max_length=100, description="A saved Rule to preview")
    draft: MonitorDraft | None = Field(default=None, description="Or a draft, as it would be saved")
    limit: int = Field(default=5, ge=1, le=PREVIEW_TASKS, description="Open tasks to try it on, at most 5")


class MonitorSave(MonitorDraft):
    monitor_id: str | None = Field(default=None, max_length=100, description="The Rule to change; none adds one")
    revision: int | None = Field(default=None, ge=1, description="The Rule's revision as read, when changing one")
    remove: bool = Field(default=False, description="Remove a bot wake Rule at its revision")
    event: str | None = Field(default=None, max_length=60, description="Event for a new bot wake Rule")
    outcome: Literal["wake", "note", "ignore", "ask"] | None = Field(
        default=None, description="Outcome for a new bot wake Rule"
    )
    enabled: bool | None = Field(default=None, description="Enable or pause a bot wake Rule")


def _on(c: Any, auth: Any, who: Any, on: str) -> Row:
    """`<kind>:<id>` as a place: its kind, id, pipeline and stage (a task's are its own)."""
    kind, _, ident = on.partition(":")
    if kind not in KINDS or (kind != "company" and not ident):
        raise Problem("validation", f"on is one of {', '.join(k + ':<id>' for k in KINDS)}", 422)
    if kind == "system":
        if ident not in SYSTEM_TARGETS:
            raise Problem("not_found", "No such system Rule", 404)
        return {"kind": kind, "id": ident, "pipeline_id": None, "stage_id": None}
    if kind == "bot":
        bot_row = H.resolve_bot(c, ident)
        if not bot_row:
            raise Problem("not_found", "No such agent", 404)
        bot_id = str(bot_row["id"])
        bot_slug = str(bot_row.get("slug") or bot_id)
        if not auth.bot_access(c, who, bot_id)["read"]:
            raise Problem("forbidden", "You cannot read this agent.", 403)
        return {"kind": kind, "id": bot_slug, "bot_id": bot_id, "pipeline_id": None, "stage_id": None}
    if kind == "task":
        row: Row = auth.task(c, who, ident, tags=False)
        if not row.get("pipeline_id"):
            raise Problem("not_found", "This task is on no pipeline", 404)
        return {
            "kind": kind,
            "id": row["id"],
            "pipeline_id": row["pipeline_id"],
            "stage_id": row["stage_id"],
            "owner_id": row.get("owner_id"),
            "requester_id": row.get("requester_id"),
        }
    if kind == "stage":
        found = c.execute("SELECT id, pipeline_id FROM stages WHERE id=?", (ident,)).fetchone()
        if not found:
            raise Problem("not_found", "No such stage", 404)
        return {"kind": kind, "id": ident, "pipeline_id": str(found[1]), "stage_id": ident}
    if kind == "pipeline":
        if not c.execute("SELECT 1 FROM pipelines WHERE id=?", (ident,)).fetchone():
            raise Problem("not_found", "No such pipeline", 404)
        return {"kind": kind, "id": ident, "pipeline_id": ident, "stage_id": None}
    return {"kind": kind, "id": "", "pipeline_id": None, "stage_id": None}


def _level(rule: Row) -> str:
    if rule.get("on_kind") == "system":
        return "system"
    if rule.get("target_id"):
        return "task"
    return "stage" if rule.get("stages") else ("pipeline" if rule.get("pipeline_id") else "company")


def _applies(rule: Row, place: Row) -> bool:
    level = _level(rule)
    if level == "system":
        return place["kind"] == "system" and rule.get("target_id") == place["id"]
    if place["kind"] == "system":
        return False
    if level == "task":
        return place["kind"] == "task" and rule["target_id"] == place["id"]
    if level == "company":
        return True
    if rule["pipeline_id"] != place["pipeline_id"]:
        return False
    if level == "pipeline":
        return place["kind"] != "company"
    return bool(place["stage_id"]) and place["stage_id"] in rule["stages"]


def _view(rule: Row, may: bool) -> Row:
    keep = (
        "id",
        "name",
        "status",
        "revision",
        "pipeline_id",
        "stages",
        "target_id",
        "timer",
        "cond",
        "then",
        "ask",
        "do",
        "reason",
        "builtin",
        "cost",
        "not_acting",
    )
    return {**{k: rule.get(k) for k in keep}, "on_kind": _level(rule), "can_edit": may}


def _bot_wake_items(c: Any, slug: str, bot_id: str, can_edit: bool) -> list[Row]:
    """All wake rules for one bot across both `auto_wakes_*` automations and the `rules` table."""
    from . import redesign_migration as RM

    scope_ids = {slug, bot_id}
    items: list[Row] = []
    seen: set[str] = set()
    if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='rules'").fetchone():
        cols = {str(r[1]) for r in c.execute("PRAGMA table_info(rules)")}
        sel = (
            "id, scope_kind, scope_id, event, then_outcome, note, enabled, revision, updated_at"
            + (", ask" if "ask" in cols else "")
            + (", questions" if "questions" in cols else "")
        )
        for raw in c.execute(
            f"SELECT {sel} FROM rules WHERE scope_kind='bot' AND scope_id IN (?, ?) ORDER BY position, id",
            (slug, bot_id),
        ).fetchall():
            r = dict(raw)
            rid = str(r["id"])
            if rid in seen:
                continue
            seen.add(rid)
            ask_text = str(r.get("ask") or "").strip() or RM._first_ask(r.get("questions"))
            outcome = str(r.get("then_outcome") or "wake")
            items.append(
                {
                    "id": rid,
                    "name": str(r.get("note") or rid),
                    "status": "active" if r.get("enabled") else "paused",
                    "enabled": bool(r.get("enabled")),
                    "revision": int(r.get("revision") or 1),
                    "event": str(r.get("event") or "comment"),
                    "outcome": outcome,
                    "do": outcome,
                    "ask": ask_text,
                    "cost": "decision_model" if ask_text else "free",
                    "last": r.get("updated_at"),
                    "source_kind": "rule",
                    "on_kind": "bot",
                    "can_edit": can_edit,
                }
            )
    for r in RM.wake_rows(c):
        if str(r.get("scope_kind") or "") != "bot" or str(r.get("scope_id") or "") not in scope_ids:
            continue
        rid = str(r.get("id") or "")
        if not rid or rid in seen:
            continue
        seen.add(rid)
        ask_text = str(r.get("ask") or "").strip() or RM._first_ask(r.get("questions"))
        outcome = str(r.get("then_outcome") or "wake")
        items.append(
            {
                "id": rid,
                "name": str(r.get("note") or rid),
                "status": "active" if r.get("enabled") else "paused",
                "enabled": bool(r.get("enabled")),
                "revision": int(r.get("revision") or 1),
                "event": str(r.get("event") or "comment"),
                "outcome": outcome,
                "do": outcome,
                "ask": ask_text,
                "cost": "decision_model" if ask_text else "free",
                "last": r.get("updated_at"),
                "source_kind": "automation",
                "on_kind": "bot",
                "can_edit": can_edit,
            }
        )
    return items


def listing(c: Any, actor: str, place: Row, auth: Any = None, who: Any = None) -> Row:
    """The Rules that watch `place`, grouped narrowest first (or bot wake rules for `bot:<slug>`)."""
    if place["kind"] == "bot":
        can_edit = bool(
            auth
            and who
            and H.is_human(who.actor)
            and (auth.bot_admin(who) or auth.bot_manager(c, who, place["bot_id"]))
        )
        rows = _bot_wake_items(c, place["id"], place["bot_id"], can_edit)
        return {
            "on": f"bot:{place['id']}",
            "groups": [{"level": "bot", "monitors": rows}] if rows else [],
            "truncated": False,
        }
    is_task = place["kind"] == "task"
    levels = (
        ("system",)
        if place["kind"] == "system"
        else (
            ("task", "stage", "pipeline", "company", "floor") if is_task else ("task", "stage", "pipeline", "company")
        )
    )
    groups: dict[str, list[Row]] = {level: [] for level in levels}
    count = 0
    for rule in SR.listed(c, place["pipeline_id"] or None, system=(place["kind"] == "system")):
        if not is_task and "timer" not in rule["events"] and _level(rule) != "system":
            continue
        if not _applies(rule, place) or count >= LISTED:
            continue
        may = stage_rules_api.may_change(c, actor, None if _level(rule) == "system" else (rule["pipeline_id"] or None))
        view = _view(rule, may)
        if rule.get("then") == SR.SKIP:
            view["do"] = "move_forward"
            view["ask"] = str(rule.get("ask") or rule.get("jev") or "")
            view["event"] = "on_enter"
        elif rule.get("then") == "block":
            view["do"] = "block"
            view["ask"] = str(rule.get("ask") or rule.get("jev") or "")
            view["event"] = ",".join(rule.get("events") or ["enters"])
        groups[_level(rule)].append(view)
        count += 1

    if is_task:
        # Include the stage's Ready-to-leave check requirements (`requirements` kind='check').
        if (
            place.get("stage_id")
            and c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='requirements'").fetchone()
        ):
            import json as _json

            for req in c.execute(
                "SELECT id, settings FROM requirements WHERE stage_id=? AND kind='check' AND withdrawn_at IS NULL "
                "ORDER BY position, created_at, id",
                (place["stage_id"],),
            ).fetchall():
                try:
                    settings = _json.loads(req[1] or "{}")
                except (ValueError, TypeError):
                    settings = {}
                rubric = str(settings.get("rubric") or "").strip()
                if not rubric or count >= LISTED:
                    continue
                groups["stage"].append(
                    {
                        "id": f"req:{req[0]}",
                        "name": "Ready to leave when…",
                        "status": "active",
                        "revision": 1,
                        "pipeline_id": place["pipeline_id"],
                        "stages": [place["stage_id"]],
                        "target_id": None,
                        "timer": None,
                        "cond": {},
                        "then": "move_forward",
                        "ask": rubric,
                        "do": "move_forward",
                        "event": "to_leave",
                        "reason": "",
                        "builtin": False,
                        "cost": "decision_model",
                        "not_acting": None,
                        "on_kind": "stage",
                        "can_edit": False,
                    }
                )
                count += 1

        # Include active internal org_rules that apply to this task's participants.
        if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='org_rules'").fetchone():
            from . import org_rules as _org_rules

            org_rules_mod: Any = _org_rules
            participants = [
                str(p)
                for p in (place.get("owner_id"), place.get("requester_id"))
                if p and (str(p).startswith("bot:") or str(p).startswith("human:"))
            ]
            keys = [org_rules_mod.who_key(c, p) for p in dict.fromkeys(participants)]
            for raw in c.execute(
                "SELECT * FROM org_rules WHERE status='active' AND kind='internal' ORDER BY updated_at DESC, id"
            ).fetchall():
                if count >= LISTED:
                    break
                r = org_rules_mod._row(raw)
                if keys and not any(any(org_rules_mod._names(r, k)) for k in keys):
                    continue
                if_broken = str(r.get("if_broken") or "block")
                groups["company"].append(
                    {
                        "id": f"org:{r['id']}",
                        "name": str(r.get("text") or "")[:80],
                        "status": "active",
                        "revision": int(r.get("version") or 1),
                        "pipeline_id": None,
                        "stages": [],
                        "target_id": None,
                        "timer": None,
                        "cond": {},
                        "then": if_broken,
                        "ask": str(r.get("text") or ""),
                        "do": if_broken,
                        "event": str(r.get("applies_when") or "Before sending or acting"),
                        "reason": "",
                        "builtin": False,
                        "cost": "free" if r.get("exact_check") else "decision_model",
                        "not_acting": None,
                        "on_kind": "company",
                        "can_edit": False,
                    }
                )
                count += 1

        # Always include the 72h Quiet floor safety net.
        groups["floor"].append(
            {
                "id": "floor:quiet-72h",
                "name": "72h Quiet floor",
                "status": "active",
                "revision": 1,
                "pipeline_id": None,
                "stages": [],
                "target_id": None,
                "timer": {"kind": "quiet", "hours": 72},
                "cond": {},
                "then": "ask_person",
                "ask": "",
                "do": "ask_person",
                "event": "timer",
                "reason": "3 days with nothing asks a person who reads it",
                "builtin": True,
                "cost": "free",
                "not_acting": None,
                "on_kind": "floor",
                "can_edit": False,
            }
        )

    return {
        "on": f"{place['kind']}:{place['id']}",
        "groups": [{"level": level, "monitors": rows} for level, rows in groups.items() if rows],
        "truncated": count >= LISTED,
    }


def _timer_words(timer: Any, cond: Any) -> str:
    t = timer if isinstance(timer, dict) else {}
    kind = str(t.get("kind") or "quiet")
    hours = t.get("hours")
    span = f"{hours:g} h" if isinstance(hours, (int, float)) else ""
    base = (
        f"After {span} quiet"
        if kind == "quiet"
        else (f"After {span} in stage" if kind == "in_stage" else f"After {span} waiting on a person")
    ).strip()
    label = str((cond if isinstance(cond, dict) else {}).get("label") or "").strip()
    return f"{base} · #{label}" if label else base


def _who_matches_org(scope: Any, party: str, party_groups: set[str], bot_ids: set[str]) -> bool:
    if not isinstance(scope, dict):
        return True
    if scope.get("everyone"):
        return True
    pkind, _, pid = party.partition(":")
    if pkind == "bot" and scope.get("all_bots"):
        return True
    if pkind == "group":
        return any(str(g.get("id") if isinstance(g, dict) else g) == pid for g in (scope.get("groups") or []))
    if pkind == "bot":
        if any(str(b.get("id") if isinstance(b, dict) else b) in bot_ids for b in (scope.get("bots") or [])):
            return True
        return any(str(g.get("id") if isinstance(g, dict) else g) in party_groups for g in (scope.get("groups") or []))
    if pkind == "human":
        if any(str(p.get("id") if isinstance(p, dict) else p) == pid for p in (scope.get("people") or [])):
            return True
        return any(str(g.get("id") if isinstance(g, dict) else g) in party_groups for g in (scope.get("groups") or []))
    return True


def _flat_inventory(
    c: Any,
    auth: Any,
    who: Any,
    *,
    scope: str,
    action: str | None,
    q: str | None,
    party: str | None,
    limit: int,
    offset: int,
) -> Row:
    """Paged, permission-filtered flat Rules inventory across `org_rules`, `stage_rules`, `rules` (agent wakes),
    and `system:health`."""
    from . import org_rules as _org_rules

    org_rules: Any = _org_rules
    actor = str(who.actor)
    may_company = stage_rules_api.may_change(c, actor, None)
    all_rows: list[Row] = []

    party_groups: set[str] = set()
    party_bots: set[str] = set()
    party_who_key: Any = None
    if party:
        pkind, _, pid = party.partition(":")
        if pkind == "bot":
            bot_row = H.resolve_bot(c, pid)
            party_bots = {pid}
            canonical = pid
            if bot_row:
                canonical = str(bot_row["id"])
                party_bots.add(canonical)
                if bot_row.get("slug"):
                    party_bots.add(str(bot_row["slug"]))
            party_who_key = org_rules.who_key(c, f"bot:{canonical}")
            party_groups = set(party_who_key.get("groups") or ())
        elif pkind == "human":
            party_who_key = org_rules.who_key(c, f"human:{pid}")
            party_groups = set(party_who_key.get("groups") or ())
        elif pkind == "group":
            party_groups = {pid}

    # 1. Internal & external org_rules (active only).
    if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='org_rules'").fetchone():
        for raw in c.execute("SELECT * FROM org_rules WHERE status='active' ORDER BY updated_at DESC, id").fetchall():
            r = org_rules._row(raw)
            if party:
                if party_who_key is not None:
                    if not any(org_rules._names(r, party_who_key)):
                        continue
                elif not _who_matches_org(r.get("who"), party, party_groups, party_bots):
                    continue
            kind = "external" if r.get("kind") == "external" else "internal"
            if_broken = str(r.get("if_broken") or "block")
            where_terms = list(r.get("where") or [])
            if org_rules.TASK_FOR_PERSON in where_terms:
                who_obj = r.get("who") or {}
                if who_obj.get("all_bots") or who_obj.get("everyone"):
                    where = "All agents → People"
                else:
                    named = [*(who_obj.get("bots") or ()), *(who_obj.get("groups") or ())]
                    where = f"{', '.join(named)} → People" if named else "Agents → People"
                when = "Before a bot files a task for a person"
            elif org_rules.ASK in where_terms:
                where = "External" if kind == "external" else "Company"
                when = str(r.get("applies_when") or "Before a bot asks a person")
            else:
                where = "External" if kind == "external" else "Company"
                when = (
                    str(r.get("applies_when"))
                    if r.get("applies_when")
                    else (
                        "In direct chats"
                        if "kind:dm" in where_terms
                        else (
                            "With outside members"
                            if "has_outside_members" in where_terms
                            else "Before sending or acting"
                        )
                    )
                )
            all_rows.append(
                {
                    "id": str(r["id"]),
                    "name": str(r.get("text") or "")[:80],
                    "where": where,
                    "when": when,
                    "only_if": str(r.get("text") or ""),
                    "do": if_broken,
                    "action": "hold" if if_broken == "escalate" else ("note" if if_broken == "warn" else "block"),
                    "cost": "free" if r.get("exact_check") else "decision_model",
                    "last": r.get("updated_at") or r.get("created_at"),
                    "enabled": True,
                    "scope": kind,
                    "source_kind": "org_rule",
                    "revision": int(r.get("version") or 1),
                    "can_edit": may_company,
                    "edit_target": {"kind": "org_rule", "id": str(r["id"])},
                }
            )

    # 2. Pipelines, stages, tasks, company stage_rules + system:health.
    pipelines = {str(r[0]): str(r[1]) for r in c.execute("SELECT id, name FROM pipelines").fetchall()}
    stages = {str(r[0]): str(r[1]) for r in c.execute("SELECT id, name FROM stages").fetchall()}
    pipe_owners: dict[str, set[str]] = {}
    if party:
        for pr in c.execute("SELECT id, owner_id, manager_id FROM pipelines").fetchall():
            pipe_owners[str(pr[0])] = {str(x) for x in (pr[1], pr[2]) if x}
    for rule in [*SR.listed(c, status="active", system=False), *SR.listed(c, status="active", system=True)]:
        level = _level(rule)
        if level == "task":
            try:
                auth.task(c, who, str(rule["target_id"]), tags=False)
            except (Problem, H.Refused):
                continue  # never leak private task-scoped rules
        pid = str(rule.get("pipeline_id") or "")
        sids = list(rule.get("stages") or [])
        if party:
            if level == "system":
                continue
            if (
                pid
                and party not in pipe_owners.get(pid, set())
                and not any(f"bot:{b}" in pipe_owners.get(pid, set()) for b in party_bots)
            ):
                continue
        if level == "system":
            row_scope = "system"
            where = "System · Health"
            when = "Hourly health scan"
            do = "create_task"
            act = "create_task"
            edit_target: Row = {"kind": "system", "id": str(rule.get("target_id") or "health")}
            can_edit = may_company
        else:
            row_scope = "pipelines"
            if level == "stage" and sids:
                where = f"{pipelines.get(pid, pid)} · {', '.join(stages.get(s, s) for s in sids)}"
                edit_target = {"kind": "stage", "pipeline_id": pid, "stage_id": str(sids[0])}
            elif level == "pipeline" and pid:
                where = pipelines.get(pid, pid)
                edit_target = {"kind": "pipeline", "pipeline_id": pid}
            elif level == "task":
                where = f"Task {rule['target_id']}"
                edit_target = {"kind": "task", "task_id": str(rule["target_id"])}
            else:
                where = "All pipelines"
                edit_target = {"kind": "company"}
            if rule.get("then") == SR.SKIP:
                when = "On enter"
                do = "move_forward"
                act = "move_forward"
            elif rule.get("then") == "block":
                when = ", ".join(rule.get("events") or ["enters"])
                do = "block"
                act = "block"
            else:
                when = _timer_words(rule.get("timer"), rule.get("cond"))
                do = str(rule.get("do") or "wake_owner")
                act = "wake" if do in ("wake_owner", "tell_manager") else do
            can_edit = stage_rules_api.may_change(c, actor, pid or None)
        all_rows.append(
            {
                "id": str(rule["id"]),
                "name": str(rule.get("name") or ""),
                "where": where,
                "when": when,
                "only_if": str(rule.get("ask") or rule.get("jev") or ""),
                "do": do,
                "action": act,
                "cost": str(rule.get("cost") or "free"),
                "last": rule.get("updated_at") or rule.get("created_at"),
                "enabled": True,
                "scope": row_scope,
                "source_kind": "stage_rule",
                "revision": int(rule.get("revision") or 1),
                "can_edit": can_edit,
                "edit_target": edit_target,
            }
        )

    # 3. Agent wake rules (`rules` table + post-cutover "What wakes" automations).
    from . import redesign_migration as RM

    bots = {str(r[0]): str(r[1] or r[0]) for r in c.execute("SELECT slug, display_name FROM bots").fetchall()}
    depts = (
        {str(r[0]): str(r[1] or r[0]) for r in c.execute("SELECT id, name FROM departments").fetchall()}
        if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='departments'").fetchone()
        else {}
    )
    wake_entries: list[Row] = []
    seen_wake_ids: set[str] = set()
    if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='rules'").fetchone():
        cols = {str(r[1]) for r in c.execute("PRAGMA table_info(rules)")}
        has_ask = "ask" in cols
        has_q = "questions" in cols
        sel = (
            "id, scope_kind, scope_id, event, then_outcome, note, enabled, revision, updated_at"
            + (", ask" if has_ask else "")
            + (", questions" if has_q else "")
        )
        for row in c.execute(f"SELECT {sel} FROM rules WHERE enabled=1 ORDER BY position, id").fetchall():
            r = dict(row)
            seen_wake_ids.add(str(r["id"]))
            wake_entries.append(r)
    for row in RM.wake_rows(c):
        rid = str(row.get("id") or "")
        if rid and rid not in seen_wake_ids:
            seen_wake_ids.add(rid)
            wake_entries.append(dict(row))
    for r in wake_entries:
        sk = str(r.get("scope_kind") or "")
        sid = str(r.get("scope_id") or "")
        if party:
            pkind, _, pid_val = party.partition(":")
            if sk == "bot" and (pkind != "bot" or sid not in party_bots):
                continue
            if sk == "department" and sid not in party_groups and not (pkind == "group" and sid == pid_val):
                continue
            if sk not in ("bot", "department", "team", ""):
                continue
        if sk == "task" and sid:
            try:
                auth.task(c, who, sid, tags=False)
            except (Problem, H.Refused):
                continue  # never leak private task-scoped wake rules
            where = f"Task {sid}"
            edit_target = {"kind": "task", "task_id": sid}
        elif sk == "bot" and sid:
            where = bots.get(sid, sid)
            edit_target = {"kind": "agent", "bot": sid}
        elif sk == "pipeline" and sid:
            where = pipelines.get(sid, sid)
            edit_target = {"kind": "pipeline", "pipeline_id": sid}
        elif sk == "department" and sid:
            where = depts.get(sid, sid)
            edit_target = {"kind": "wake_rule", "id": str(r["id"])}
        else:
            where = "All agents"
            edit_target = {"kind": "wake_rule", "id": str(r["id"])}
        ask_text = str(r.get("ask") or "").strip() or RM._first_ask(r.get("questions"))
        outcome = str(r.get("then_outcome") or "wake")
        wake_act = (
            "note"
            if outcome == "note"
            else ("hold" if outcome == "ask" else ("ignore" if outcome == "ignore" else "wake"))
        )
        all_rows.append(
            {
                "id": str(r["id"]),
                "name": str(r.get("note") or r["id"]),
                "where": where,
                "when": str(r.get("event") or "comment"),
                "only_if": ask_text,
                "do": outcome,
                "action": wake_act,
                "cost": "decision_model" if ask_text else "free",
                "last": r.get("updated_at"),
                "enabled": bool(r.get("enabled")),
                "scope": "agents",
                "source_kind": "wake_rule",
                "revision": int(r.get("revision") or 1),
                "can_edit": may_company,
                "edit_target": edit_target,
            }
        )

    counts: dict[str, int] = {s: 0 for s in SCOPES}
    counts["all"] = len(all_rows)
    for row in all_rows:
        s = str(row["scope"])
        if s in counts:
            counts[s] += 1

    filtered = all_rows
    if scope != "all":
        filtered = [r for r in filtered if r["scope"] == scope]
    if action:
        want = action.strip().lower()
        aliases = {"hold": {"hold", "escalate"}, "note": {"note", "warn"}, "warn": {"warn", "note"}}
        accepted = aliases.get(want, {want})
        filtered = [
            r
            for r in filtered
            if str(r.get("action") or "").lower() in accepted or str(r.get("do") or "").lower() in accepted
        ]
    if q and q.strip():
        needle = q.strip().lower()
        filtered = [
            r for r in filtered if needle in f"{r['name']} {r['where']} {r['when']} {r['only_if']} {r['do']}".lower()
        ]
    total = len(filtered)
    page = filtered[offset : offset + limit]
    return {
        "scope": scope,
        "items": page,
        "total": total,
        "counts": counts,
        "offset": offset,
        "limit": limit,
        "has_more": offset + len(page) < total,
    }


def _place_on(place: Row) -> str:
    return f"{place['kind']}:{place['id']}"


def _same_place(rule: Row, data: Row) -> bool:
    if rule.get("on_kind") == "system":
        return data.get("on_kind") == "system" and (rule.get("target_id") or "") == (data.get("target_id") or "")
    return (
        (rule.get("pipeline_id") or "") == data["pipeline_id"]
        and list(rule.get("stages") or []) == list(data["stages"])
        and (rule.get("target_id") or "") == data["target_id"]
    )


def _draft_monitor(draft: Row, *, system: bool = False) -> Row:
    try:
        ask = monitor_core.check_ask(draft.get("ask") or "")
    except ValueError as exc:
        raise Problem("validation", str(exc), 422) from None
    do = "file" if system else str(draft.get("do") or monitor_actions.WAKE_OWNER)
    if not system and do not in monitor_actions.SWEEP:
        raise Problem("validation", f"Do is one of {', '.join(monitor_actions.SWEEP)}", 422)
    return {"id": "draft", "name": draft.get("name") or "Rule", "ask": ask, "do": do}


def _read(store: Any) -> "AbstractContextManager[sqlite3.Connection]":
    return cast("AbstractContextManager[sqlite3.Connection]", store.read())


router = api_routing.router()


@router.get(
    "/api/v2/monitors",
    **api_v2(
        "Rules",
        "listMonitors",
        "List Rules either scoped to a place (on=<kind>:<id>, grouped narrowest first) or as a paged flat inventory (scope=all|internal|external|pipelines|agents|system)",
        parameters={
            "on": "task:<id>, stage:<id>, pipeline:<id>, system:health or company:",
            "scope": "Flat inventory scope: all, internal, external, pipelines, agents, system",
            "action": "Filter flat inventory by action (wake, block, warn, move_forward, create_task)",
            "q": "Search text for flat inventory",
        },
    ),
)
def monitors_list(
    request: Request,
    deps: Injected,
    on: str = "company:",
    scope: Literal["all", "internal", "external", "pipelines", "agents", "system"] | None = None,
    action: str | None = None,
    q: str | None = None,
    who: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> Row:
    """What watches `on` (grouped), or the paged flat Rules inventory when `scope` is set."""
    ident: Any = request.state.identity
    deps.auth.domain(ident)  # pyright: ignore[reportUnknownMemberType]
    with _read(deps.store) as c:
        if scope is not None:
            capped = max(1, min(LISTED, int(limit)))
            start = max(0, int(offset))
            return _flat_inventory(
                c, deps.auth, ident, scope=scope, action=action, q=q, party=who, limit=capped, offset=start
            )
        place = _on(c, deps.auth, ident, on)
        return listing(c, ident.actor, place, auth=deps.auth, who=ident)


def _preview_tasks(
    c: Any, auth: Any, who: Any, place: Row, limit: int, cond: Any = None, timer: Any = None
) -> list[Row]:
    """Up to `limit` open tasks in `place` the caller may read and the Rule's If (`cond`) holds for, with `timer_due`
    computed against the Rule's timer and blocker state."""
    from . import stage_rule_timers
    from . import waiting_on

    timers: Any = stage_rule_timers
    tmap: Row = timer if isinstance(timer, dict) else {"kind": "quiet", "hours": 2}
    tkind = str(tmap.get("kind") or "quiet")
    hours = float(tmap.get("hours") or 0)
    rule: Row = {
        "event": "timer",
        "timer": tmap,
        "timer_kind": tkind,
        "hours": hours,
        "cond": cond if isinstance(cond, dict) else {},
        "pipeline_id": place["pipeline_id"] or "",
        "stages": [place["stage_id"]] if place["stage_id"] else [],
    }
    raw_tasks = [dict(found) for found in c.execute(timers._TASKS + " ORDER BY active_at").fetchall()]
    scoped: list[Row] = []
    for task in raw_tasks:
        if place["kind"] == "task" and task["id"] != place["id"]:
            continue
        if place["pipeline_id"] and task["pipeline_id"] != place["pipeline_id"]:
            continue
        if place["stage_id"] and task["stage_id"] != place["stage_id"]:
            continue
        try:
            auth.task(c, who, task["id"], tags=False)
        except (Problem, H.Refused):
            continue
        scoped.append(task)
    if scoped and (tkind == "waiting_person" or rule["cond"].get("turn")):
        waiting_on.prime(c, [t["id"] for t in scoped])
    if scoped and tkind == "in_stage":
        answered = timers.last_answers(c, [(str(t["visit_id"]), str(t["id"]), str(t["entered_at"])) for t in scoped])
        for task in scoped:
            task["answered_at"] = answered.get(str(task["visit_id"]))
    at = H.now()
    out: list[Row] = []
    for task in scoped:
        if rule["cond"] and not timers._matches(c, rule, task):
            continue
        started = timers._started(c, rule, task) if hours > 0 else None
        due = (
            bool(started and timers._due(c, rule, task, started, at))
            and (not task.get("blocked") or timers._quiet_blockers(c, task, hours, at))
            if hours > 0
            else True
        )
        mark = timers.evidence_mark(c, task["id"])
        out.append({"task": task, "mark": mark[0] if mark else "", "timer_due": due})
        if len(out) >= limit:
            break
    return out


@router.post(
    "/api/v2/monitors/{on}/preview",
    **api_v2(
        "Rules",
        "previewMonitor",
        "Try a saved or draft plain sweep Rule on up to 5 readable open tasks without changing anything. Facts-only rules ($0) work even when Decide is unconfigured.",
        idempotency="Not needed: a preview changes nothing.",
    ),
)
def monitors_preview(request: Request, on: str, body: MonitorPreview, deps: Injected) -> Row:
    """What the Rule would answer and do on up to `limit` readable open tasks. Nothing is changed."""
    from . import stage_rule_timers

    timers: Any = stage_rule_timers
    store = deps.store
    who: Any = request.state.identity
    deps.auth.domain(who)  # pyright: ignore[reportUnknownMemberType]
    with _read(store) as c:
        place = _on(c, deps.auth, who, on)
        if place["kind"] in ("system", "bot"):
            raise Problem(
                "not_previewable",
                "Health and agent wake rules are not previewed here.",
                422,
            )
        if not H.is_human(who.actor) or not stage_rules_api.may_change(c, who.actor, place["pipeline_id"] or None):
            raise Problem("forbidden", "Only a person who may change these rules previews a Rule.", 403)
        if body.monitor_id:
            saved = SR.get(c, body.monitor_id)
            if not saved or saved.get("then") != SR.MONITOR or _place_on(place) not in monitor_core.rule_ons(saved):
                raise Problem("not_found", "No such Rule here", 404)
            if body.draft is not None:
                shape: Row = body.draft.model_dump()
                monitor: Row = _draft_monitor(shape)
            else:
                monitor = {**saved, "id": saved["id"], "ask": saved.get("ask", ""), "do": saved.get("do", "wake_owner")}
                shape = {k: saved.get(k) for k in monitor_core.DIGESTED}
        elif body.draft is not None:
            shape = body.draft.model_dump()
            monitor = _draft_monitor(shape)
        else:
            raise Problem("validation", "Preview a monitor_id or a draft", 422)
        checks = _preview_tasks(
            c, deps.auth, who, place, min(body.limit, PREVIEW_TASKS), shape.get("cond"), shape.get("timer")
        )
        due_checks = [check for check in checks if check.get("timer_due")]
        items = [timers._item(c, check) for check in due_checks] if monitor["ask"] else []

    where = _place_on(place)
    sealed = monitor_core.preview_digest(shape, on=where, monitor_id=body.monitor_id or "")
    results: list[Row] = []
    calls_made = 0
    if not monitor["ask"]:
        # Facts-only ($0): evaluate timer deterministically without calling Decide.
        for check in checks:
            due = bool(check.get("timer_due"))
            results.append(
                {
                    "task_id": str(check["task"]["id"]),
                    "action": monitor["do"] if due else monitor_core.LEAVE_ALONE,
                    "word": "yes" if due else "no",
                    "reason": "Always runs (free)" if due else "Timer not due yet",
                    "free": True,
                }
            )
    else:
        answers_by_task: dict[str, Any] = {}
        if due_checks:
            engine = timers._engine(store)
            if engine is None:
                raise Problem(
                    "decide_unconfigured", "Decide is not configured: a Rule with Only if cannot be previewed.", 409
                )
            asked = monitor_core.ask(
                store, engine, monitor, items, preview=True, scope=f"person:{H.actor_id(who.actor)}"
            )
            calls_made = len(asked.calls)
            for check, answer in zip(due_checks, asked.answers, strict=True):
                answers_by_task[str(check["task"]["id"])] = answer
        for check in checks:
            task_id = str(check["task"]["id"])
            if not check.get("timer_due"):
                results.append(
                    {
                        "task_id": task_id,
                        "action": monitor_core.LEAVE_ALONE,
                        "word": "no",
                        "reason": "Timer not due yet",
                        "free": False,
                    }
                )
                continue
            answer = answers_by_task[task_id]
            if isinstance(answer, monitor_core.Limited):
                raise Problem("limited", f"Too many previews: room again at {answer.until}", 429)
            if isinstance(answer, BaseException):
                results.append({"task_id": task_id, "error": str(getattr(answer, "code", "") or "failed")})
                continue
            v = monitor_core.verdict(answer)
            results.append(
                {
                    "task_id": task_id,
                    "action": monitor["do"] if v["word"] == "yes" else monitor_core.LEAVE_ALONE,
                    "word": v["word"],
                    "reason": v["reason"],
                    "free": False,
                }
            )
    if results and all("error" in r for r in results):
        return {"results": results, "event": None, "digest": sealed}
    with store.transaction() as c:
        event = H.event(
            c,
            who.actor,
            "monitor.preview",
            str(body.monitor_id or "draft"),
            {"on": where, "digest": sealed, "tasks": len(results), "calls": calls_made},
        )
    return {"results": results, "event": event["id"], "digest": sealed}


def _save_bot_wake(c: Any, auth: Any, who: Any, place: Row, fields: Row) -> Row:
    """Server-owned CRUD for one bot wake Rule (in `auto_wakes_*` or `rules` table) with optimistic revision check,
    preserving sibling rules in the same filter step, events, conditions, outcomes, and metadata."""
    import copy as _copy
    from . import automations as _automations
    from . import redesign_migration as RM

    automations: Any = _automations
    slug = str(place["id"])
    bot_id = str(place["bot_id"])
    if not (auth.bot_admin(who) or auth.bot_manager(c, who, bot_id)):
        raise Problem("forbidden", "Only this agent's manager or an Admin changes its wake rules.", 403)
    try:
        ask = monitor_core.check_ask(fields.get("ask") or "")
    except ValueError as exc:
        raise Problem("validation", str(exc), 422) from None

    mid = fields.get("monitor_id")
    removing = bool(fields.get("remove"))
    rev = fields.get("revision")
    now = H.now()

    if not mid:
        if removing:
            raise Problem("validation", "Removing a wake rule needs monitor_id", 422)
        event = str(fields.get("event") or "comment").strip() or "comment"
        outcome = str(fields.get("outcome") or "wake")
        rid = f"wr_{H.new_id()}"
        cols = {str(r[1]) for r in c.execute("PRAGMA table_info(rules)")}
        if "ask" in cols:
            c.execute(
                "INSERT INTO rules (id, scope_kind, scope_id, event, condition, then_outcome, params, enabled, "
                "position, note, created_by, created_at, updated_at, revision, ask) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    rid,
                    "bot",
                    bot_id,
                    event,
                    "{}",
                    outcome,
                    "{}",
                    1,
                    100,
                    str(fields.get("name") or ""),
                    who.actor,
                    now,
                    now,
                    1,
                    ask,
                ),
            )
        else:
            c.execute(
                "INSERT INTO rules (id, scope_kind, scope_id, event, condition, then_outcome, params, enabled, "
                "position, note, created_by, created_at, updated_at, revision) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    rid,
                    "bot",
                    bot_id,
                    event,
                    "{}",
                    outcome,
                    "{}",
                    1,
                    100,
                    str(fields.get("name") or ""),
                    who.actor,
                    now,
                    now,
                    1,
                ),
            )
        # If workspace has cut over to What-wakes automations, adopt cleanly into a real auto_wakes_* automation.
        RM.adopt(c, "wake_rules", ("bot", bot_id))
        return {
            "id": rid,
            "name": str(fields.get("name") or rid),
            "status": "active",
            "enabled": True,
            "revision": 1,
            "event": event,
            "outcome": outcome,
            "do": outcome,
            "ask": ask,
            "cost": "decision_model" if ask else "free",
            "last": now,
            "on_kind": "bot",
            "can_edit": True,
        }

    # Updating or removing an existing wake rule: requires optimistic revision.
    if rev is None:
        raise Problem("validation", "Changing a wake rule needs its revision as read", 422)

    # 1. Check `rules` table first.
    if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='rules'").fetchone():
        found = c.execute(
            "SELECT * FROM rules WHERE id=? AND scope_kind='bot' AND scope_id IN (?, ?)",
            (mid, slug, bot_id),
        ).fetchone()
        if found:
            cur = dict(found)
            if int(cur.get("revision") or 1) != int(rev):
                raise Problem("conflict", "This wake rule changed while you were editing it.", 409)
            if removing:
                c.execute("DELETE FROM rules WHERE id=?", (mid,))
                return {"id": str(mid), "removed": True, "on_kind": "bot"}
            next_rev = int(cur.get("revision") or 1) + 1
            enabled_val = (
                int(bool(fields["enabled"])) if fields.get("enabled") is not None else int(cur.get("enabled", 1))
            )
            cols = {str(r[1]) for r in c.execute("PRAGMA table_info(rules)")}
            if "ask" in cols:
                c.execute(
                    "UPDATE rules SET ask=?, enabled=?, revision=?, updated_at=? WHERE id=?",
                    (ask, enabled_val, next_rev, now, mid),
                )
            else:
                c.execute(
                    "UPDATE rules SET enabled=?, revision=?, updated_at=? WHERE id=?",
                    (enabled_val, next_rev, now, mid),
                )
            outcome = str(cur.get("then_outcome") or "wake")
            return {
                "id": str(mid),
                "name": str(cur.get("note") or mid),
                "status": "active" if enabled_val else "paused",
                "enabled": bool(enabled_val),
                "revision": next_rev,
                "event": str(cur.get("event") or "comment"),
                "outcome": outcome,
                "do": outcome,
                "ask": ask,
                "cost": "decision_model" if ask else "free",
                "last": now,
                "on_kind": "bot",
                "can_edit": True,
            }

    # 2. Check `auto_wakes_*` automations for this bot.
    for sid_candidate in dict.fromkeys((slug, bot_id)):
        for auto_row, flow in RM._wakes_of(c, "bot", sid_candidate):
            aid = str(auto_row["id"])
            steps = list(flow.get("steps") or [])
            for s_idx, step in enumerate(steps):
                if step.get("type") != "filter":
                    continue
                step_rules = list(step.get("rules") or [])
                for r_idx, rule in enumerate(step_rules):
                    then_list = list(rule.get("then") or [])
                    if not then_list:
                        continue
                    args = then_list[0].get("args") or {}
                    raw_src = args.get("rule")
                    src: Row = raw_src if isinstance(raw_src, dict) else {}
                    candidate_id = str(src.get("id") or f"{aid}.{step.get('id')}.{r_idx + 1}")
                    if candidate_id != str(mid):
                        continue
                    cur_rev = int(src.get("revision") or 1)
                    if cur_rev != int(rev):
                        raise Problem("conflict", "This wake rule changed while you were editing it.", 409)
                    after = _copy.deepcopy(flow)
                    if removing:
                        after["steps"][s_idx]["rules"].pop(r_idx)
                        if not after["steps"][s_idx]["rules"]:
                            after["steps"].pop(s_idx)
                        automations._save(c, who.actor, aid, after, flow, via="monitors_api")
                        return {"id": str(mid), "removed": True, "on_kind": "bot"}
                    next_rev = cur_rev + 1
                    target_rule = after["steps"][s_idx]["rules"][r_idx]
                    target_args = target_rule["then"][0].setdefault("args", {})
                    target_src = dict(target_args.get("rule") or {})
                    target_src["id"] = candidate_id
                    target_src["ask"] = ask
                    target_src.pop("questions", None)
                    target_src["revision"] = next_rev
                    target_src["updated"] = now
                    target_args["rule"] = target_src
                    if fields.get("enabled") is not None:
                        after["steps"][s_idx]["enabled"] = bool(fields["enabled"])
                    automations._save(c, who.actor, aid, after, flow, via="monitors_api")
                    # Derive event & outcome from preserved rule
                    ev = "*"
                    for cond in target_rule.get("when") or []:
                        if (
                            cond.get("field") == "event"
                            and cond.get("op") == "is"
                            and isinstance(cond.get("value"), str)
                        ):
                            ev = cond["value"]
                            break
                    outcome = str(target_args.get("outcome") or "wake")
                    enabled_out = after["steps"][s_idx].get("enabled") is not False
                    return {
                        "id": candidate_id,
                        "name": str(target_src.get("note") or candidate_id),
                        "status": "active" if enabled_out else "paused",
                        "enabled": enabled_out,
                        "revision": next_rev,
                        "event": ev,
                        "outcome": outcome,
                        "do": outcome,
                        "ask": ask,
                        "cost": "decision_model" if ask else "free",
                        "last": now,
                        "on_kind": "bot",
                        "can_edit": True,
                    }

    raise Problem("not_found", "No such wake rule", 404)


def save(c: Any, auth: Any, who: Any, on: str, fields: Row) -> Row:
    """Save the plain sweep Rule `fields` where `on` says, as `who` (new, or `monitor_id` at its `revision`)."""
    if not H.is_human(who.actor):
        raise Problem("forbidden", "Only a person saves a Rule.", 403)
    place = _on(c, auth, who, on)
    if place["kind"] == "bot":
        return _save_bot_wake(c, auth, who, place, fields)
    is_system = place["kind"] == "system"
    if not stage_rules_api.may_change(c, who.actor, None if is_system else (place["pipeline_id"] or None)):
        raise Problem("forbidden", "Only the pipeline's owner, its manager and Admins change its Rules.", 403)
    monitor = _draft_monitor(fields, system=is_system)
    if is_system:
        from . import health_monitor as HM

        existing = SR.get(c, HM.HEALTH_ID)
        if not existing:
            raise Problem("not_found", "Health Rule not found", 404)
        if fields.get("revision") is None:
            raise Problem("validation", "Changing the Health Rule needs its revision as read", 422)
        updated = SR.edit(
            c,
            who.actor,
            HM.HEALTH_ID,
            {"ask": monitor["ask"], "reason": fields.get("reason") or existing.get("reason") or ""},
            fields.get("revision"),
        )
        return {"id": updated["id"]}
    data: Row = {
        "name": fields.get("name") or "Rule",
        "pipeline_id": place["pipeline_id"] or "",
        "stages": [place["stage_id"]] if place["kind"] == "stage" else [],
        "target_id": place["id"] if place["kind"] == "task" else "",
        "event": "timer",
        "timer": fields.get("timer") or {"kind": "quiet", "hours": 2},
        "cond": fields.get("cond") or {},
        "ask": monitor["ask"],
        "then": SR.MONITOR,
        "then_params": {"do": monitor["do"]},
        "reason": fields.get("reason") or "",
    }
    if fields.get("monitor_id"):
        if fields.get("revision") is None:
            raise Problem("validation", "Changing a Rule needs its revision as read", 422)
        existing = SR.get(c, fields["monitor_id"])
        if not existing or existing.get("then") != SR.MONITOR:
            raise Problem("not_found", "No such Rule", 404)
        if not _same_place(existing, data):
            raise Problem("forbidden", "This Rule watches another place: change it there.", 403)
        return {"id": SR.edit(c, who.actor, fields["monitor_id"], data, fields.get("revision"))["id"]}
    return {"id": SR.add(c, who.actor, data)["id"]}


@router.post(
    "/api/v2/monitors/{on}",
    **api_v2(
        "Rules",
        "saveMonitor",
        "Save a plain Rule (When + Do + optional plain-English Only if) on a task, stage, pipeline, company, bot, or system:health",
    ),
)
def monitors_save(request: Request, on: str, body: MonitorSave, deps: Injected) -> Row:
    """Save a plain Rule where `on` says (or update Health's `ask` at `system:health` or a bot wake rule at `bot:<slug>`)."""
    who: Any = request.state.identity
    deps.auth.domain(who)  # pyright: ignore[reportUnknownMemberType]
    if not H.is_human(who.actor):
        raise Problem("forbidden", "Only a person saves a Rule.", 403)
    fields: Row = body.model_dump()
    saved: Row = deps.mutate(request, body, lambda c: save(c, deps.auth, who, on, fields))
    if on.startswith("bot:"):
        return saved
    with _read(deps.store) as c:
        row: Row = SR.get(c, saved["id"])
        return _view(row, True)
