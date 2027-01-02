"""Improve (docs/improve.md): the company's feedback loop. Nothing the Loop Agent proposes changes anything until a
person approves it.

Each day Maintenance's Improve step (backend/maintenance_steps/improve.py) does two things for every scope with
activity: the company, and each active pipeline that is not private.
- A SQL pre-pass, with no model: a rule in force for 30 days with no check, verdict, read or firing in the last 30
  becomes a `retire` proposal.
- A routine task for the Loop Agent (templates/catalog/loop-agent), stateless, with the scope's digest, the titles a
  person dismissed lately and the titles already waiting in the pool. The agent calls `tico improve propose` with up to
  five items.

Those items are the pool: nobody decides from it. Once a week the step files one company-wide editor task for the Loop
Agent with the whole pool, and the agent answers with `tico improve brief`: at most three briefs in all, each a few
pool items as one plain problem and proposal, and the stale or duplicate items it drops (dismissed, so they never come
back). Each brief is an OK asked of one person (`ask_to`, default the top of the org) on a task the server files for it
(task_asks subject `improve:<brief id>`); their own click approves it and accepts each item as them (`ok_given`). A
brief sent back goes to the Loop Agent, which revises it (a new ask) or declines it, and one nobody answers in 14 days
expires; either way its items are dismissed.

An item is one change to one native object: an org rule, a stage rule, a doc, a bot setting, a `consider` (add, retire
or rewire a bot), which opens an Agent Ops task when accepted, or a `task`, which files one. Proposing writes nothing
native: a rule's own path runs for its checks and is rolled back, so no Rules page shows the pool. Accept writes
through the object's own path and keeps the versions around the write; Undo writes the inverse only when the object
still is at the version Accept left (409 otherwise: no merge). Dismiss keeps the item's fingerprint, which is unique,
so the same change never comes back; only an item whose target changed before its brief was approved, or one no brief
took in time, frees it to be proposed again. Items proposed before this wrote their rule suggestions natively; those still
settle from the Rules pages (`settle_native`).

The digest reads only what every member may read: tasks that are not private, have no restricted bot on them, are no
live or saved meeting's and no letter's, in pipelines that are not private, and no task's own Monitor. It never reads
chat, direct messages, mail, meetings or Slack. A source shown on Improve carries its excerpt only for a viewer the
task's own route would show it to, and a bot the viewer may not See or Read is not on their chart or in their items.
"""

import hashlib
import json
import re
import sqlite3
from contextvars import ContextVar
from types import SimpleNamespace
from typing import Any, Literal, NamedTuple

from fastapi import Request
from pydantic import Field

from . import api_routing, org_rules, read_cache, stage_rules
from . import models as M
from . import models_team as MT
from .api_answers import improve as answers
from .api_contract import api_v2
from .deps import Injected
from .plain_time import counted
from .store import H, Problem

OBJECTS = ("org_rule", "stage_rule", "doc", "setting", "consider", "task")
OPS = ("add", "update", "retire")
CONSIDER = {"add_bot": "add", "retire_bot": "retire", "edit_wiring": "update"}
SETTINGS = ("turns_at_once", "output_style", "verbosity")
STATUSES = ("pending", "applied", "dismissed", "undone")
MAX_ITEMS = 5  # one task's proposals
MAX_REFS = 10
UNUSED_DAYS = 30  # a rule with no activity this long is proposed for retirement
# How far before the pre-pass's read its write looks again for uses: a use stamped just before the read can commit after it.
READ_SLACK_MINUTES = 10
DISMISSED_SHOWN = 30  # dismissed titles a task lists, so the agent does not propose them again
PENDING_SHOWN = 60  # titles waiting in the pool, from every scope, that a daily task lists for the same reason
DIGEST_TASKS = 60
DIGEST_CHARS = 12000
EXCERPT_CHARS = 280
DIFF_CHARS = 4000
SHOWN_ITEMS = 200  # items the graph returns, decided first: past 200 decided the pending ones (hidden there) fall off
DECIDED_DAYS = 30  # decided items the graph keeps showing
# The item Improve's own decide is writing: settle_native leaves it to decide, which writes it and its one event.
_DECIDING: ContextVar[str | None] = ContextVar("improve_deciding", default=None)
FILED_KEY = "improve.filed"  # registry_metadata: each scope's last task, {scope: {task_id, day}}
COMPANY = "company"
PIPELINE = "pipeline"
EDITOR_KEY = "improve.editor"  # registry_metadata: the last editor task, {task_id, at, since, held?}
ASK_TO_KEY = "improve.ask_to"  # registry_metadata: the person briefs are asked of, when not the top of the org
SUBJECT = "improve:"  # a brief's OK (task_asks): improve:<brief id>
MAX_BRIEFS = 3  # briefs waiting on a person at once
BRIEF_ITEMS = 50
EDITOR_DAYS = 7  # one editor pass a week at most
EDITOR_SLACK_SECONDS = 60  # how early a week still counts: a run lands a few seconds either side of its bucket's start
BRIEF_DAYS = 14  # an unanswered brief expires after this
POOL_DAYS = 30  # a pool item no brief took in this long is dismissed
POOL_SHOWN = 150  # pool items one editor task carries, oldest first
EDITOR_CHARS = 40000
RECENT_BRIEFS = 10  # declined or expired briefs an editor task lists with their notes
SHOWN_BRIEFS = 50


class Proposal(M.Contract):
    object: Literal["org_rule", "stage_rule", "doc", "setting", "consider", "task"]
    op: Literal["add", "update", "retire"]
    title: str = Field(min_length=1, max_length=200)
    why: str = Field(default="", max_length=1000)
    source_refs: list[str] = Field(default_factory=list, max_length=MAX_REFS)
    target: str | None = Field(default=None, max_length=200)
    change: dict[str, Any] = Field(default_factory=dict)


class Propose(M.Contract):
    task_id: str = Field(min_length=1, max_length=100)
    items: list[Proposal] = Field(default_factory=list, max_length=MAX_ITEMS)


class Decide(M.Contract):
    do: Literal["accept", "dismiss", "undo"]
    who: dict[str, Any] | None = Field(
        default=None, description="An org rule's Who when it is accepted; a suggestion with none defaults to everyone"
    )


class Brief(M.Contract):
    title: str = Field(min_length=1, max_length=200, description="One plain line, like a question a person answers")
    problem: str = Field(min_length=1, max_length=600, description="One or two sentences in plain words")
    proposal: str = Field(min_length=1, max_length=1000, description="What will change, in plain words")
    item_ids: list[str] = Field(min_length=1, max_length=BRIEF_ITEMS, description="The pool items it carries")


class Drop(M.Contract):
    id: str = Field(min_length=1, max_length=100)
    reason: str = Field(min_length=1, max_length=300)


class Briefs(M.Contract):
    task_id: str = Field(min_length=1, max_length=100, description="The editor task, or a brief's task to revise it")
    briefs: list[Brief] = Field(default_factory=list, max_length=MAX_BRIEFS)
    drop: list[Drop] = Field(default_factory=list, max_length=POOL_SHOWN, description="Stale or duplicate items")


class Decline(M.Contract):
    task_id: str = Field(min_length=1, max_length=100, description="The brief's task")
    reason: str = Field(min_length=1, max_length=1000)


class Settings(M.Contract):
    ask_to: str | None = Field(
        default=None, max_length=200, description="The person briefs are asked of; none for the top of the org"
    )


def wire(app: Any, *, settings_admin: Any) -> None:
    app.state.improve_services = SimpleNamespace(settings_admin=settings_admin)


def _sa(request: Request) -> Any:
    return request.app.state.improve_services.settings_admin


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _loads(text: Any, default: Any) -> Any:
    try:
        return json.loads(text) if text else default
    except ValueError:
        return default


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text).casefold()).strip()


def fingerprint(scope_kind: str, scope_id: str, obj: str, op: str, target: Any, title: str) -> str:
    """One change's identity: its scope, object, op, target and title (case, spaces and punctuation ignored)."""
    key = _json([scope_kind, scope_id or "", obj, op, target or "", _norm(title)])
    return hashlib.sha256(key.encode()).hexdigest()


# ----------------------------------------------------------------------------- scopes and chart


def shared_pipelines(c: Any) -> list[dict[str, Any]]:
    """The pipelines Improve covers: active and not private."""
    return [
        dict(r)
        for r in c.execute(
            "SELECT id, name, manager_id FROM pipelines WHERE private=0 AND retired_at IS NULL "
            "ORDER BY name COLLATE NOCASE, id"
        )
    ]


def _scope_ok(c: Any, scope_kind: str, scope_id: str) -> bool:
    if scope_kind == COMPANY:
        return not scope_id
    return any(p["id"] == scope_id for p in shared_pipelines(c))


def _shared_task_sql(c: Any, prefix: str = "t.") -> tuple[str, list[Any]]:
    """The rule every task the digest reads is held to: readable by every member (updates.shared_tasks_sql, with the
    restricted bots as actors), in no private pipeline, and from no channel whose text is not every member's: no live
    meeting's, no saved meeting's (meeting_task_links), no letter's (mail_items)."""
    from . import updates

    hidden = sorted(H.bot_actor(slug) for slug in updates.restricted_bots(c))
    rule = updates.shared_tasks_sql(hidden, prefix)
    rule += f" AND {prefix}live_meeting_id IS NULL AND ({prefix}pipeline_id IS NULL OR {prefix}pipeline_id IN "
    rule += "(SELECT id FROM pipelines WHERE private=0))"
    rule += f" AND {prefix}id NOT IN (SELECT task_id FROM meeting_task_links)"
    rule += f" AND {prefix}id NOT IN (SELECT task_id FROM mail_items WHERE task_id IS NOT NULL)"
    return rule, []


def _bot_name(c: Any, bot_id: str) -> str:
    row = c.execute("SELECT display_name FROM bots WHERE id=?", (bot_id,)).fetchone()
    return row[0] if row and row[0] else bot_id


def _chart(c: Any, seen: set[str], roster: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Company, then each shared pipeline with its work stages, each stage's bot, and a quiet Bots group under Company
    for the active bots no stage names. A bot on several stages is one node (one id) listed under each. Only the bots
    in `seen` (the viewer may See them) are nodes."""
    nodes: list[dict[str, Any]] = [{"kind": "company", "id": "", "name": "Company", "parents": []}]
    placed: dict[str, list[str]] = {}
    pipelines = shared_pipelines(c)
    stages: dict[str, list[Any]] = {}
    for part in H.chunks(p["id"] for p in pipelines):
        for stage in c.execute(
            f"SELECT pipeline_id, id, name, owner FROM stages WHERE pipeline_id IN ({','.join('?' * len(part))}) "
            "AND kind='work' AND retired_at IS NULL ORDER BY pipeline_id, position, id",
            part,
        ):
            stages.setdefault(stage["pipeline_id"], []).append(stage)
    for p in pipelines:
        nodes.append({"kind": "pipeline", "id": p["id"], "name": p["name"], "parents": ["company:"]})
        for s in stages.get(p["id"], []):
            nodes.append({"kind": "stage", "id": s["id"], "name": s["name"], "parents": ["pipeline:" + p["id"]]})
            owner = str(s["owner"] or "")
            if owner.startswith("bot:") and owner[4:] in seen:
                placed.setdefault(owner[4:], []).append("stage:" + s["id"])
    bots = sorted(
        (b for b in roster if b["id"] in seen),
        key=lambda b: (b["display_name"] is not None, b["display_name"], b["id"]),
    )
    loose = [b for b in bots if b["id"] not in placed]
    if loose:
        nodes.append({"kind": "group", "id": "bots", "name": "Agents", "parents": ["company:"]})
    for b in bots:
        nodes.append(
            {
                "kind": "bot",
                "id": b["id"],
                "name": b["display_name"] or b["id"],
                "parents": placed.get(b["id"], ["group:bots"]),
            }
        )
    return nodes


def _node_for(
    c: Any, scope_kind: str, scope_id: str, obj: str, op: str, target: Any, change: dict[str, Any]
) -> tuple[str, str]:
    """Where an item sits on the chart."""
    scope_node = ("pipeline", scope_id) if scope_kind == PIPELINE else ("company", "")
    if obj == "setting" and target:
        return ("bot", target)
    if obj == "consider" and target and change.get("kind") in ("retire_bot", "edit_wiring"):
        return ("bot", target)
    if obj == "stage_rule":
        rule = stage_rules.get(c, target) if target else None
        stages = (rule or {}).get("stages") or change.get("stages") or []
        if stages:
            return ("stage", stages[0])
    return scope_node


# ----------------------------------------------------------------------------- reading


def _ref_task(c: Any, ref: str) -> Any:
    if not ref.startswith("task:"):
        return None
    # The same whole row as H.task_untagged. Each source is read only once, and dict(sqlite3.Row)
    # searches the wide task row by name for every column. Pairing names with values walks it once.
    row = read_cache.one(c, H.TASK_SQL, (ref[5:],))
    if isinstance(row, sqlite3.Row):
        return dict(zip(row.keys(), row, strict=True))
    return dict(row) if row is not None else None


def _readable(c: Any, auth: Any, who: Any, row: Any) -> bool:
    """Whether `who` may read the task now, by the task route's own check (auth.task_row: privacy, and Read on each bot
    it involves)."""
    try:
        auth.task_row(c, who, row, fresh=False, audit=False)
    except Problem:
        return False
    return True


def _sources(c: Any, auth: Any, who: Any, refs: list[str], memo: dict[str, Any]) -> list[dict[str, Any]]:
    """A source's title and excerpt only for a viewer who may read that task now; otherwise only that there is one."""
    out = []
    for ref in refs:
        if ref not in memo:
            row = _ref_task(c, ref)
            if row is not None and _readable(c, auth, who, row):
                excerpt = (row["note"] or row["body"] or "")[:EXCERPT_CHARS]
                memo[ref] = {"ref": ref, "title": row["title"], "excerpt": excerpt, "hidden": False}
            else:
                memo[ref] = {"ref": ref, "title": None, "excerpt": None, "hidden": True}
        out.append(memo[ref])
    return out


_Targets = dict[tuple[str, str], Any]


def _prefetch_targets(c: Any, rows: list[dict[str, Any]], sa: Any) -> _Targets:
    """Only pending items need live values. Settings share a config even when they change different fields."""
    targets: dict[str, set[str]] = {}
    for item in rows:
        if item["status"] == "pending" and (target := item["change"].get("target")):
            targets.setdefault(item["object"], set()).add(target)
    found: _Targets = {}
    for part in H.chunks(targets.get("org_rule", ())):
        for key, text in c.execute(f"SELECT id, text FROM org_rules WHERE id IN ({','.join('?' * len(part))})", part):
            found["org_rule", key] = text
    if targets.get("stage_rule") and stage_rules.has_table(c):
        for part in H.chunks(targets["stage_rule"]):
            for row in c.execute(f"SELECT * FROM stage_rules WHERE id IN ({','.join('?' * len(part))})", part):
                found["stage_rule", row["id"]] = stage_rules.view(row)
    for part in H.chunks(targets.get("doc", ())):
        for key, body in c.execute(
            f"SELECT id, substr(body, 1, ?) FROM docs WHERE id IN ({','.join('?' * len(part))})",
            (DIFF_CHARS + 1, *part),
        ):
            found["doc", key] = body
    if sa is not None and targets.get("setting"):
        for config in read_cache.configs(c, targets["setting"]):
            found["setting", config["bot"]] = config
    return found


def _now_value(c: Any, sa: Any, item: dict[str, Any], prefetched: _Targets | None = None) -> Any:
    """What the item's target holds now, for its diff: a rule's text, a doc's body, a setting's value."""
    change, target = item["change"], item["change"].get("target")
    if not target:
        return None
    obj = item["object"]
    value = prefetched.get((obj, target)) if prefetched is not None else None
    try:
        if obj == "org_rule":
            return value if prefetched is not None else org_rules._get(c, target)["text"]
        if obj == "stage_rule":
            rule = value if prefetched is not None else stage_rules.get(c, target)
            return _stage_text(rule) if rule and not rule.get("target_id") else None
        if obj == "doc":
            if prefetched is not None:
                return value
            row = c.execute("SELECT substr(body, 1, ?) FROM docs WHERE id=?", (DIFF_CHARS + 1, target)).fetchone()
            return row[0] if row else None
        if obj == "setting" and sa is not None:
            config = value if prefetched is not None else sa._config(c, target)
            return _setting_value(config, change.get("field")) if config is not None else None
    except Problem:
        return None
    return None


def _stage_text(rule: Any) -> str:
    keep = ("name", "event", "then", "stages", "cond", "timer", "jev", "then_params")
    return _json({k: rule.get(k) for k in keep if k in rule})


def _after_value(item: dict[str, Any]) -> Any:
    change = item["change"]
    if item["object"] == "org_rule":
        return change.get("text") if item["op"] != "retire" else None
    if item["object"] == "stage_rule":
        return _json({k: v for k, v in change.items() if k != "target"}) if item["op"] != "retire" else None
    if item["object"] == "doc":
        return change.get("body") or "" if item["op"] != "retire" else None
    if item["object"] == "setting":
        return change.get("value")
    if item["object"] == "task":
        return change.get("body")
    return change.get("detail")


def _row(r: Any) -> dict[str, Any]:
    d = dict(r)
    d["source_refs"] = _loads(d.get("source_refs"), [])
    d["change"] = _loads(d.get("change"), {})
    d["undo"] = _loads(d.get("undo"), {})
    return d


def _get(c: Any, item_id: str) -> dict[str, Any]:
    r = c.execute("SELECT * FROM improve_items WHERE id=?", (item_id,)).fetchone()
    if r is None:
        raise Problem("not_found", "There is no such Improve item", 404)
    return _row(r)


def _writes(item: dict[str, Any]) -> dict[str, Any]:
    """Every field accepting the item writes, uncut, with what `_apply` fills in when the proposal left it out."""
    change = dict(item["change"])
    if item["op"] == "add" and item["object"] == "org_rule":
        change.update(_org_rule_body(change, change.get("who") or {"everyone": True}))
    if item["object"] == "task":
        change["owner"] = change.get("owner") or H.bot_actor("botops")
    return {k: v for k, v in change.items() if v is not None}


def _cap(value: Any) -> Any:
    """A diff side as the page shows it: text past DIFF_CHARS is cut, with a line that says so."""
    if isinstance(value, str) and len(value) > DIFF_CHARS:
        return value[:DIFF_CHARS] + "\n(cut: longer than this)"
    return value


class _Names(NamedTuple):
    bots: dict[str, str]
    humans: dict[str, str]


def _actor_name(c: Any, actor: Any, names: _Names | None) -> str | None:
    """Match H.actor_name, including bare ids, a bot missing from the roster and Tico's legacy actor."""
    if not actor:
        return None
    if names is None or actor in (H.TICO_ACTOR, "bot:" + H.TICO_ACTOR) or H.actor_kind(actor) == "integration":
        return H.actor_name(c, actor)
    key = H.actor_id(actor)
    if not actor.startswith("human:") and key in names.bots:
        return names.bots[key]
    return names.humans.get(key) or key


def item_view(
    c: Any,
    auth: Any,
    who: Any,
    sa: Any,
    item: dict[str, Any],
    memo: dict[str, Any],
    *,
    prefetched: _Targets | None = None,
    names: _Names | None = None,
) -> dict[str, Any]:
    before = _now_value(c, sa, item, prefetched) if item["status"] == "pending" else item["undo"].get("before")
    return {
        "id": item["id"],
        "scope_kind": item["scope_kind"],
        "scope_id": item["scope_id"],
        "node_kind": item["node_kind"],
        "node_id": item["node_id"],
        "object": item["object"],
        "op": item["op"],
        "kind": item["change"].get("kind"),
        "target": item["change"].get("target"),
        "native_id": item["native_id"],
        "title": item["title"],
        "why": item["why"],
        "status": item["status"],
        "sources": _sources(c, auth, who, item["source_refs"], memo),
        "diff": {"before": _cap(before), "after": _cap(_after_value(item))},
        "before_version": item["before_version"],
        "after_version": item["after_version"],
        "task_id": item["task_id"],
        "created_at": item["created_at"],
        "decided_by": item["decided_by"],
        "decided_by_name": _actor_name(c, item["decided_by"], names),
        "decided_at": item["decided_at"],
    }


def _bot_levels(c: Any, auth: Any, who: Any, roster: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """{bot id: {see, read, ...}} for the viewer, for every active bot (auth.bot_accesses)."""
    ids = [b["id"] for b in roster if b["state"] not in (None, "archived", "planned")]
    return auth.bot_accesses(c, who, ids) if ids else {}


def _item_bots(item: dict[str, Any]) -> list[str]:
    """The bots an item names: the bot node it sits on and the bot its change targets (a setting, a consider)."""
    out = [item["node_id"]] if item["node_kind"] == "bot" and item["node_id"] else []
    if item["object"] in ("setting", "consider") and item["change"].get("target"):
        out.append(str(item["change"]["target"]))
    return out


def _shown(item: dict[str, Any], levels: dict[str, dict[str, Any]]) -> bool:
    """An item about a bot shows only to a viewer who may Read that bot (its id, its settings' values)."""
    return all(levels.get(b, {"read": False}).get("read") for b in _item_bots(item))


def _visible_rows(c: Any, levels: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    since = H.shift(H.now(), days=-DECIDED_DAYS)
    rows = c.execute(
        "SELECT * FROM improve_items WHERE status='pending' OR (status IN ('applied','undone') AND decided_at>=?) "
        # Decided rows first, so a long pool never pushes the history out of the answer.
        "ORDER BY status='pending', COALESCE(decided_at, created_at) DESC, id LIMIT ?",
        (since, SHOWN_ITEMS),
    ).fetchall()
    return [i for i in (_row(r) for r in rows) if _shown(i, levels)]


def graph(c: Any, auth: Any, who: Any, sa: Any) -> dict[str, Any]:
    """GET /api/v2/improve: the chart, each node's own pending and applied counts, and the items (pending first). A bot
    the viewer may not See is no node, and an item about a bot they may not Read is left out."""
    auth.domain(who)
    roster = H.bot_roster(c)
    levels = _bot_levels(c, auth, who, roster)
    rows = _visible_rows(c, levels)
    admin = bool(auth.bot_admin(who))
    nodes = _chart(c, {b for b, level in levels.items() if level.get("see")}, roster)
    ref_task_ids = {ref[5:] for item in rows for ref in item["source_refs"] if ref.startswith("task:")}
    H.prime_tasks(c, ref_task_ids, with_tags=False)
    prefetched = _prefetch_targets(c, rows, sa)
    names = _Names(
        {b["id"]: b["display_name"] or b["slug"] or b["id"] for b in roster},
        {h["id"]: h["name"] for h in H.humans(c)},
    )
    memo: dict[str, Any] = {}
    briefs = _visible_briefs(c, levels)
    owner = {i: b["id"] for b in reversed(briefs) for i in b["item_ids"]}  # the newest brief an item was in
    items = [
        {**item_view(c, auth, who, sa, r, memo, prefetched=prefetched, names=names), "brief_id": owner.get(r["id"])}
        for r in rows
    ]
    counts: dict[str, dict[str, int]] = {}
    for item in items:
        key = f"{item['node_kind']}:{item['node_id']}"
        slot = counts.setdefault(key, {"pending": 0, "applied": 0})
        if item["status"] in slot:
            slot[item["status"]] += 1
    for node in nodes:
        node.update(counts.get(f"{node['kind']}:{node['id']}", {"pending": 0, "applied": 0}))
    return {
        "nodes": nodes,
        "items": items,
        "pending": sum(1 for i in items if i["status"] == "pending"),
        "applied": sum(1 for i in items if i["status"] == "applied"),
        "can_decide": _is_person(who),
        "briefs": [brief_view(c, b, notes=admin or who.actor == b["asked_to"], names=names) for b in briefs],
        **settings_view(c, names=names),
    }


def _visible_briefs(c: Any, levels: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """The briefs asked now and those decided in the last DECIDED_DAYS, newest first: only those whose every item the
    viewer is shown (a brief about a bot they may not Read is left out)."""
    since = H.shift(H.now(), days=-DECIDED_DAYS)
    briefs = [
        _brief_row(r)
        for r in c.execute(
            "SELECT * FROM improve_briefs WHERE status='asked' OR decided_at>=? ORDER BY created_at DESC, id LIMIT ?",
            (since, SHOWN_BRIEFS),
        )
    ]
    ids = sorted({i for b in briefs for i in b["item_ids"]})
    if not ids:
        return briefs
    found = {
        r["id"]: _row(r)
        for r in c.execute(f"SELECT * FROM improve_items WHERE id IN ({','.join('?' * len(ids))})", ids)
    }
    return [b for b in briefs if all(i in found and _shown(found[i], levels) for i in b["item_ids"])]


# ----------------------------------------------------------------------------- proposing


def _scope_of_task(c: Any, task_id: str) -> tuple[str, str] | None:
    filed = _loads(
        (c.execute("SELECT value FROM registry_metadata WHERE key=?", (FILED_KEY,)).fetchone() or [None])[0], {}
    )
    for scope, info in filed.items():
        if info.get("task_id") == task_id:
            kind, _, ident = scope.partition(":")
            return kind, ident
    return None


def _shared_refs(c: Any, refs: list[str]) -> list[str]:
    """The refs a proposal keeps: shared tasks only (`_shared_task_sql`); anything else is dropped, never stored."""
    rule, _ = _shared_task_sql(c, "")
    out = []
    for ref in refs[:MAX_REFS]:
        ref = str(ref).strip()
        if ref.startswith("task:") and c.execute(f"SELECT 1 FROM tasks WHERE id=? AND {rule}", (ref[5:],)).fetchone():
            out.append(ref)
    return list(dict.fromkeys(out))


def _insert(
    c: Any,
    *,
    scope: tuple[str, str],
    node: tuple[str, str],
    obj: str,
    op: str,
    native_id: Any,
    title: str,
    why: str,
    refs: list[str],
    change: dict[str, Any],
    before_version: Any,
    fp: str,
    task_id: Any,
    by: str,
) -> str:
    item_id = "imp_" + H.new_id()
    c.execute(
        "INSERT INTO improve_items(id, scope_kind, scope_id, node_kind, node_id, object, op, native_id, title, why, "
        "source_refs, change, before_version, fingerprint, status, task_id, created_by, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,'pending',?,?,?)",
        (
            item_id,
            scope[0],
            scope[1],
            node[0],
            node[1],
            obj,
            op,
            native_id,
            title,
            why,
            _json(refs),
            _json(change),
            before_version,
            fp,
            task_id,
            by,
            H.now(),
        ),
    )
    H.event(c, by, "improve.proposed", item_id, {"object": obj, "op": op, "scope": f"{scope[0]}:{scope[1]}"})
    return item_id


def _known(c: Any, fp: str) -> bool:
    return c.execute("SELECT 1 FROM improve_items WHERE fingerprint=?", (fp,)).fetchone() is not None


def _bot_ok(c: Any, bot_id: Any) -> str:
    row = H.bot(c, str(bot_id or "")) if bot_id else None
    if not row or row["state"] == "archived":
        raise Problem("validation", f"There is no active bot {bot_id}", 422)
    return row["id"]


def _task_change(c: Any, op: str, change: dict[str, Any]) -> dict[str, Any]:
    """A `task` item files one task when accepted: a title, a body, a shared pipeline (General when none) and an owner,
    a bot or a person (Agent Ops when none: it routes work it cannot do itself)."""
    if op != "add":
        raise Problem("validation", "A task item only adds a task", 422)
    title, body = str(change.get("title") or "").strip(), str(change.get("body") or "").strip()
    if not title or not body or len(title) > 200:
        raise Problem("validation", "A task item has a title (200 characters at most) and a body", 422)
    out: dict[str, Any] = {"title": title, "body": body}
    if change.get("pipeline"):
        if change["pipeline"] not in {p["id"] for p in shared_pipelines(c)}:
            raise Problem("validation", f"There is no shared pipeline {change['pipeline']}", 422)
        out["pipeline"] = change["pipeline"]
    if change.get("owner"):
        owner = H.resolve_actor(c, change["owner"]) or ""
        if not owner.startswith(("bot:", "human:")):
            raise Problem("validation", f"There is no teammate {change['owner']}", 422)
        out["owner"] = H.bot_actor(_bot_ok(c, owner[4:])) if owner.startswith("bot:") else owner
    return out


def _dry(c: Any, write: Any) -> Any:
    """Run a native write for its checks alone and roll it back: a proposal is checked as its object's own path checks
    it, and nothing of the pool shows on a Rules page."""
    c.execute("SAVEPOINT improve_dry")
    try:
        return write()
    finally:
        c.execute("ROLLBACK TO improve_dry")
        c.execute("RELEASE improve_dry")


def _org_rule_body(change: dict[str, Any], who_scope: Any) -> dict[str, Any]:
    return {
        "kind": "internal",
        "text": str(change.get("text") or "").strip(),
        "who": who_scope,
        "if_broken": change.get("if_broken") or "warn",
        "description": change.get("description") or None,
    }


def _stage_fields(change: dict[str, Any]) -> dict[str, Any]:
    """The stage rule fields an item's change carries, as the native route takes them (`then_do` is `then`)."""
    fields = {
        k: v
        for k, v in change.items()
        if k in ("name", "stages", "event", "then", "then_params", "cond", "timer", "jev", "reason")
    }
    if "then_do" in change and "then" not in fields:
        fields["then"] = change["then_do"]
    return fields


def _native_propose(
    c: Any, auth: Any, who: Any, scope: tuple[str, str], p: Proposal
) -> tuple[Any, Any, dict[str, Any]]:
    """Check one proposal against its object, writing nothing native: a rule's own path runs and is rolled back
    (`_dry`). Returns (native_id, before_version, change)."""
    change = {k: v for k, v in p.change.items() if k != "target"}
    if p.op != "add" or p.object in ("setting",) or (p.object == "consider" and p.change.get("kind") != "add_bot"):
        if not p.target:
            raise Problem("validation", f"A {p.object} {p.op} names its target", 422)
        change["target"] = p.target
    if p.object == "org_rule":
        if p.op == "add":
            _dry(c, lambda: org_rules.add_rule(c, auth, who, _org_rule_body(change, change.get("who") or {})))
            return None, None, change
        rule = org_rules._get(c, p.target)
        if rule["status"] != "active":
            raise Problem("validation", "Only a rule in force is changed or retired", 422)
        if p.op == "update" and not str(change.get("text") or "").strip():
            raise Problem("validation", "A rule update says its new text", 422)
        return p.target, rule["version"], change
    if p.object == "stage_rule":
        pipeline_id = scope[1] if scope[0] == PIPELINE else ""
        fields = _stage_fields(change)
        params = fields.get("then_params")
        if isinstance(params, dict) and "retire" in params:
            # The retirement marker makes accepting the suggestion retire the rule: only a `retire` item carries it.
            raise Problem("validation", "A stage rule is retired by a retire item, not by an update", 422)
        from . import stage_rules_api

        stage_rules_api._stages_ok(c, pipeline_id, fields.get("stages"))  # the native route's stage check
        if p.op == "add" and not fields.get("stages"):
            raise Problem("validation", stage_rules_api.ON_A_STAGE, 422)
        if p.op == "add":
            _dry(c, lambda: stage_rules.add(c, who.actor, {**fields, "pipeline_id": pipeline_id}))
            return None, None, {**change, **fields, "pipeline_id": pipeline_id}
        target = p.target or ""
        rule = stage_rules.get(c, target) if target else None
        if (
            not rule
            or rule.get("retired_at")
            or rule["status"] != "active"
            or rule.get("target_id")  # a task's own Monitor is read and changed only by whoever reads that task
            or rule.get("on_kind") == stage_rules.SYSTEM
            or (rule.get("pipeline_id") or "") != pipeline_id
        ):
            raise Problem("validation", "Only a rule in force on this scope's pipeline is changed or retired", 422)
        if p.op == "update" and not fields:
            raise Problem("validation", "A stage rule update says what changes", 422)
        if p.op == "update" and rule.get("stages") and "stages" in fields and not fields["stages"]:
            raise Problem("validation", stage_rules_api.ON_A_STAGE, 422)  # as the native route refuses it
        if p.op == "update":
            _dry(c, lambda: stage_rules.edit(c, who.actor, target, fields))
        return None, rule["revision"], {**change, "pipeline_id": pipeline_id}
    if p.object == "task":
        return None, None, _task_change(c, p.op, change)
    if p.object == "doc":
        if p.op == "add":
            if not str(change.get("title") or "").strip() or not str(change.get("body") or "").strip():
                raise Problem("validation", "A new doc has a title and a body", 422)
            return None, None, change
        from . import docs

        row = c.execute("SELECT version, archived, locked FROM docs WHERE id=?", (p.target,)).fetchone()
        if not row or row["archived"]:
            raise Problem("validation", f"There is no doc {p.target}", 422)
        if row["locked"] or p.target == docs.constitution_id(c):
            raise Problem("validation", "A locked doc is changed by a person on Docs", 422)
        if p.op == "update" and not str(change.get("body") or "").strip():
            raise Problem("validation", "A doc update says its new body", 422)
        return p.target, row["version"], change
    if p.object == "setting":
        if p.op != "update":
            raise Problem("validation", "A setting is only updated", 422)
        bot = _bot_ok(c, p.target)
        field = change.get("field")
        if field not in SETTINGS:
            raise Problem("validation", "A setting is one of " + ", ".join(SETTINGS), 422)
        _setting_body(field, change.get("value"), 1)  # refuses a value the setting does not take
        change["target"] = bot
        rev = c.execute("SELECT revision FROM bot_config WHERE bot=?", (bot,)).fetchone()
        return bot, rev[0] if rev else None, change
    kind = change.get("kind")
    if kind not in CONSIDER or CONSIDER[kind] != p.op:
        raise Problem(
            "validation", "A consider item is add_bot (add), retire_bot (retire) or edit_wiring (update)", 422
        )
    if p.target:
        change["target"] = _bot_ok(c, p.target)
    return None, None, change


def _own_task(c: Any, who: Any, task_id: str) -> None:
    """Only the Loop Agent writes to Improve, and only from an open task of its own."""
    if who.role != "bot" or who.actor != H.bot_actor(H.LOOP_AGENT):
        raise Problem("forbidden", "Only the Loop Agent proposes on Improve", 403)
    task = H.task(c, task_id)
    if not task or task["owner_id"] != who.actor or task["status"] != "open":
        raise Problem("not_found", "Write from an open Improve task of yours", 404)


def propose(c: Any, auth: Any, who: Any, body: Propose) -> dict[str, Any]:
    """The Loop Agent's proposals for the scope of the task it is working. Each item is checked and written on its own:
    one refused item is reported and the rest are kept. A change already proposed, applied or dismissed is skipped."""
    _own_task(c, who, body.task_id)
    scope = _scope_of_task(c, body.task_id)
    if scope is None or not _scope_ok(c, *scope):
        raise Problem("conflict", "This task is not a current Improve task", 409)
    have = c.execute("SELECT COUNT(*) FROM improve_items WHERE task_id=?", (body.task_id,)).fetchone()[0]
    if have + len(body.items) > MAX_ITEMS:
        raise Problem("validation", f"One Improve task proposes at most {MAX_ITEMS} items", 422)
    out = []
    for p in body.items:
        fp = fingerprint(scope[0], scope[1], p.object, p.op, p.target, p.title)
        if _known(c, fp):
            out.append({"title": p.title, "status": "skipped", "reason": "already proposed, applied or dismissed"})
            continue
        c.execute("SAVEPOINT improve_item")
        try:
            native, before, change = _native_propose(c, auth, who, scope, p)
            node = _node_for(c, scope[0], scope[1], p.object, p.op, change.get("target"), change)
            item_id = _insert(
                c,
                scope=scope,
                node=node,
                obj=p.object,
                op=p.op,
                native_id=native,
                title=p.title.strip(),
                why=p.why.strip(),
                refs=_shared_refs(c, p.source_refs),
                change=change,
                before_version=before,
                fp=fp,
                task_id=body.task_id,
                by=who.actor,
            )
        except Problem as exc:
            c.execute("ROLLBACK TO improve_item")
            c.execute("RELEASE improve_item")
            out.append({"title": p.title, "status": "refused", "reason": exc.detail})
            continue
        c.execute("RELEASE improve_item")
        out.append({"title": p.title, "status": "proposed", "id": item_id})
    return {"items": out}


# ----------------------------------------------------------------------------- deciding


def _is_person(who: Any) -> bool:
    """A person acting as themselves (auth.Identity.is_person_self): never a bot, an external agent's token, the
    Assistant or Agent Ops acting for them, a run's lease, nor support."""
    return who.is_person_self()


def _person(who: Any) -> None:
    if not _is_person(who):
        raise Problem("forbidden", "A person decides on Improve, signed in as themselves", 403)


def _as(who: Any) -> Any:
    """The request shape Docs.edit reads its caller from."""
    return SimpleNamespace(state=SimpleNamespace(identity=who))


def _doc_edit(docs: Any, c: Any, who: Any, doc_id: str, **fields: Any) -> dict[str, Any]:
    from .docs import DocEdit

    return docs.edit(_as(who), doc_id, DocEdit(note="Improve", **fields))(c)["doc"]


def _setting_value(config: Any, field: Any) -> Any:
    from . import start_places

    declared = _loads(config["config"], {}) or {}
    return start_places.bot_limit(declared) if field == "turns_at_once" else declared.get(field)


def _setting(c: Any, sa: Any, bot: str, field: Any) -> tuple[Any, int]:
    config = sa._config(c, bot)
    return _setting_value(config, field), config["revision"]


def _setting_body(field: Any, value: Any, revision: int) -> Any:
    try:
        if field == "turns_at_once":
            return MT.BotTurnsAtOnce(turns_at_once=value, expected_revision=revision)
        if field == "output_style":
            return MT.BotOutputStyle(output_style=value, expected_revision=revision)
        return MT.BotVerbosity(verbosity=value, expected_revision=revision)
    except ValueError as exc:
        raise Problem("validation", f"{field} does not take {value!r}", 422) from exc


def _set(c: Any, sa: Any, who: Any, bot: str, field: str, value: Any, revision: int) -> int:
    body = _setting_body(field, value, revision)
    setter = {
        "turns_at_once": sa.set_turns_at_once,
        "output_style": sa.set_output_style,
        "verbosity": sa.set_verbosity,
    }[field]
    return setter(c, who, bot, body)["revision"]


def _changed(what: str) -> Problem:
    return Problem("conflict", f"The {what} changed after this was applied; change it there instead", 409)


def _may(c: Any, auth: Any, who: Any, sa: Any, item: dict[str, Any]) -> None:
    """Who may dismiss or undo: whoever may accept it."""
    target = item["change"].get("target") or item["native_id"]
    if item["object"] == "org_rule":
        rule = org_rules._get(c, target) if target else None
        scope = (rule or {}).get("who") or {"everyone": True}
        if not org_rules.may_manage(c, auth, who, scope if org_rules._has(scope) else {"everyone": True}):
            raise Problem("forbidden", "Only someone who may change this rule decides on it", 403)
    elif item["object"] == "stage_rule":
        from . import stage_rules_api

        stage_rules_api._refuse_unless(c, who.actor, item["change"].get("pipeline_id") or "")
    elif item["object"] == "setting":
        sa._manager(c, who, target)
    elif item["object"] == "consider" or item["object"] == "doc" and item["op"] != "update":
        if not auth.bot_admin(who):
            raise Problem("forbidden", "Only an owner or an admin decides on this", 403)


def _apply(
    c: Any, auth: Any, who: Any, sa: Any, docs: Any, item: dict[str, Any], given_who: Any
) -> tuple[Any, Any, dict[str, Any]]:
    """Accept: write through the object's own path. Returns (native_id, after_version, undo)."""
    obj, op, change = item["object"], item["op"], item["change"]
    target = change.get("target")
    if obj == "org_rule":
        if op == "add" and not item["native_id"]:
            body = _org_rule_body(change, given_who or change.get("who") or {"everyone": True})
            made = org_rules.add_rule(c, auth, who, body)
            if made["status"] != "active":  # the rule would be theirs only to suggest
                raise Problem("forbidden", "Only someone who may change this rule decides on it", 403)
            return made["id"], made["version"], {"before": None}
        if op == "add":  # a suggestion written when it was proposed, before the pool
            rule = org_rules._get(c, item["native_id"])
            if rule["status"] != "suggested":
                raise Problem("conflict", "This suggestion was decided on Rules already", 409)
            scope = (
                given_who if given_who is not None else (None if org_rules._has(rule["who"]) else {"everyone": True})
            )
            body = {"version": rule["version"], **({"who": scope} if scope is not None else {})}
            out = org_rules.decide_rule(c, auth, who, rule["id"], body, "accept")
            return rule["id"], out["rule"]["version"], {"before": None}
        if op == "update":
            before = org_rules._get(c, target)
            out = org_rules.edit_rule(c, auth, who, target, {"text": change["text"], "version": item["before_version"]})
            return target, out["version"], {"before": before["text"]}
        before = org_rules._get(c, target)
        out = org_rules.decide_rule(c, auth, who, target, {"version": item["before_version"]}, "retire")
        return target, out["rule"]["version"], {"before": before["text"]}
    if obj == "stage_rule":
        from . import stage_rules_api

        stage_rules_api._refuse_unless(c, who.actor, change.get("pipeline_id") or "")
        native = item["native_id"]
        if op == "add" and not native:
            made = stage_rules.add(c, who.actor, {**_stage_fields(change), "pipeline_id": change.get("pipeline_id")})
            return made["id"], made.get("revision"), {"before": None}
        if op == "add":  # a suggestion written when it was proposed, before the pool
            out = stage_rules.accept(c, who.actor, native)
            return native, out.get("revision"), {"before": None}
        rule = stage_rules.get(c, target)
        if not rule or rule.get("retired_at") or rule["revision"] != item["before_version"]:
            raise Problem("conflict", "The rule changed since this was proposed; propose it again", 409)
        if not native and op == "update":
            stage_rules.edit(c, who.actor, target, _stage_fields(change), revision=rule["revision"])
        elif not native:
            stage_rules.retire(c, who.actor, target)
        else:
            stage_rules.accept(c, who.actor, native)
        after = stage_rules.get(c, target) or {}
        return (
            native or target,
            after.get("revision"),
            {
                "before": _stage_text(rule),
                "fields": stage_rules._fields(rule),
                "retired_at": after.get("retired_at"),
            },
        )
    if obj == "doc":
        if op == "add":
            if not auth.bot_admin(who):
                raise Problem("forbidden", "Only an owner or an admin adds a doc from Improve", 403)
            docs.reader(who)
            row = docs.insert(c, who.actor, change["title"], change["body"], note="Improve")
            return row["id"], row["version"], {"before": None}
        before = c.execute("SELECT body FROM docs WHERE id=?", (target,)).fetchone()
        if op == "update":
            out = _doc_edit(docs, c, who, target, version=item["before_version"], body=change["body"])
        else:
            if not auth.bot_admin(who):
                raise Problem("forbidden", "Only an owner or an admin archives a doc from Improve", 403)
            out = _doc_edit(docs, c, who, target, version=item["before_version"], archived=True)
        return target, out["version"], {"before": (before[0] if before else "")}
    if obj == "setting":
        value, revision = _setting(c, sa, target, change["field"])
        after = _set(c, sa, who, target, change["field"], change.get("value"), revision)
        return target, after, {"before": value}
    if obj == "task":
        made = H.task_create(
            c,
            who.actor,
            change["title"],
            change["body"],
            change.get("owner") or H.bot_actor("botops"),
            pipeline=change.get("pipeline") or None,
            lint=False,
            deduplicate=False,
        )
        return made["id"], made["version"], {"before": None}
    if not auth.bot_admin(who):
        raise Problem("forbidden", "Only an owner or an admin opens an Agent Ops task", 403)
    text = "\n\n".join(filter(None, (item["why"], change.get("detail"), "Proposed on Improve.")))
    made = H.task_create(c, who.actor, item["title"], text, H.bot_actor("botops"), lint=False, deduplicate=False)
    return made["id"], made["version"], {"before": None}


def _undo(c: Any, auth: Any, who: Any, sa: Any, docs: Any, item: dict[str, Any]) -> None:
    """The inverse write, only when the target is still at the version Accept left it: 409 otherwise. Only whoever may
    accept it undoes it (`_may`), checked before anything about the target is read."""
    _may(c, auth, who, sa, item)
    obj, op, change, undo = item["object"], item["op"], item["change"], item["undo"]
    native, after = item["native_id"], item["after_version"]
    if undo.get("native"):
        raise Problem("conflict", "This was decided on the Rules page; change the rule there", 409)
    if obj == "org_rule":
        if op == "add":
            org_rules.decide_rule(c, auth, who, native, {"version": after}, "retire")
        elif op == "update":
            org_rules.edit_rule(c, auth, who, native, {"text": undo["before"], "version": after})
        else:
            rule = org_rules._get(c, native)
            org_rules._check_manage(c, auth, who, rule["who"])
            if rule["status"] != "retired" or rule["version"] != after:
                raise _changed("rule")
            org_rules._save(c, native, status="active", extra={"decided_by": who.actor, "decided_at": H.now()})
            org_rules._audit(
                c, who.actor, native, org_rules._core(rule), org_rules._core(org_rules._get(c, native)), who
            )
            org_rules._event(c, who.actor, "restored", native, {"via": "improve"})
        return
    if obj == "stage_rule":
        from . import stage_rules_api

        stage_rules_api._refuse_unless(c, who.actor, change.get("pipeline_id") or "")
        if op == "add":
            rule = stage_rules.get(c, native)
            if not rule or rule.get("retired_at") or rule.get("revision") != after:
                raise _changed("rule")
            stage_rules.retire(c, who.actor, native)
            return
        target = change["target"]
        rule = stage_rules.get(c, target)
        if not rule or rule.get("revision") != after:
            raise _changed("rule")
        if op == "update":
            if rule.get("retired_at"):
                raise _changed("rule")
            stage_rules.edit(c, who.actor, target, undo["fields"], revision=after)
            return
        if rule.get("retired_at") != undo.get("retired_at"):
            raise _changed("rule")
        c.execute("UPDATE stage_rules SET retired_at=NULL, updated_at=? WHERE id=?", (H.now(), target))
        stage_rules._logged(c, who.actor, rule, stage_rules.get(c, target) or {})
        return
    if obj == "doc":
        if op == "update":
            _doc_edit(docs, c, who, native, version=after, body=undo["before"])
        else:
            _doc_edit(docs, c, who, native, version=after, archived=op == "add")
        return
    if obj == "setting":
        _set(c, sa, who, native, change["field"], undo.get("before"), after)
        return
    task = H.task(c, native)
    if not task or task["status"] != "open" or (after is not None and str(task["version"]) != str(after)):
        raise _changed("task")
    H.task_close(c, who.actor, native, "Undone on Improve.", seen_version=after)


def _dismiss_native(c: Any, by: str, item: dict[str, Any]) -> None:
    """A rule suggestion written at propose time (before the pool) is skipped with the item; one decided on Rules
    already stays."""
    native = item["native_id"]
    if item["object"] == "org_rule" and item["op"] == "add" and native:
        rule = org_rules._get(c, native)
        if rule["status"] == "suggested":
            org_rules._save(c, native, status="retired", extra={"decided_by": by, "decided_at": H.now()})
            org_rules._event(c, by, "skipped", native, {"via": "improve"})
    if item["object"] == "stage_rule" and native:
        rule = stage_rules.get(c, native)
        if rule and rule["status"] == "suggested" and not rule.get("retired_at"):
            # As stage_rules.skip does, by whoever drops it (the Loop Agent or Tico too), without settling the item again.
            c.execute("UPDATE stage_rules SET retired_at=?, updated_at=? WHERE id=?", (H.now(), H.now(), native))


def settle_native(c: Any, obj: str, native_id: str, action: str, by: str) -> None:
    """A rule suggestion decided on its own page (org_rules.decide_rule, stage_rules.accept and skip) settles the
    Improve item that proposed it, so the item stops waiting. Improve's own Accept and Dismiss write the item again
    after this with what Undo needs; an item settled here is undone on the Rules page."""
    if (
        not native_id
        or not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='improve_items'").fetchone()
    ):
        return
    status = {"accept": "applied", "retire": "applied", "skip": "dismissed"}.get(action)
    if status is None:
        return
    # An org rule's suggestion is an add item's native row; retiring a rule in force settles a retire item on it. A
    # stage rule's suggestion is the native row of any of its items.
    if obj == "org_rule":
        ops: tuple[str, ...] = ("retire",) if action == "retire" else ("add",)
    else:
        ops = ("add", "update", "retire")
    marks = ",".join("?" * len(ops))
    deciding = _DECIDING.get()
    for (item_id,) in c.execute(
        f"SELECT id FROM improve_items WHERE status='pending' AND object=? AND native_id=? AND op IN ({marks})",
        (obj, native_id, *ops),
    ).fetchall():
        if item_id == deciding:
            continue
        c.execute(
            "UPDATE improve_items SET status=?, undo=?, decided_by=?, decided_at=? WHERE id=?",
            (status, _json({"native": True}), by, H.now(), item_id),
        )
        H.event(c, by, "improve." + ("accepted" if status == "applied" else "dismissed"), item_id, {"via": obj})


def decide(c: Any, auth: Any, who: Any, sa: Any, docs: Any, item_id: str, body: Decide) -> dict[str, Any]:
    token = _DECIDING.set(item_id)
    try:
        return _decide(c, auth, who, sa, docs, item_id, body)
    finally:
        _DECIDING.reset(token)


def _decide(c: Any, auth: Any, who: Any, sa: Any, docs: Any, item_id: str, body: Decide) -> dict[str, Any]:
    _person(who)
    item = _get(c, item_id)
    if body.do == "accept":
        if item["status"] != "pending":
            raise Problem("conflict", f"This item is {item['status']}", 409)
        native, after, undo = _apply(c, auth, who, sa, docs, item, body.who)
        c.execute(
            "UPDATE improve_items SET status='applied', native_id=?, after_version=?, undo=?, decided_by=?, "
            "decided_at=? WHERE id=?",
            (native, after, _json(undo), who.actor, H.now(), item_id),
        )
    elif body.do == "dismiss":
        if item["status"] != "pending":
            raise Problem("conflict", f"This item is {item['status']}", 409)
        _may(c, auth, who, sa, item)
        _dismiss_native(c, who.actor, item)
        c.execute(
            "UPDATE improve_items SET status='dismissed', decided_by=?, decided_at=? WHERE id=?",
            (who.actor, H.now(), item_id),
        )
    else:
        if item["status"] != "applied":
            raise Problem("conflict", "Only an applied item is undone", 409)
        _undo(c, auth, who, sa, docs, item)
        c.execute(
            "UPDATE improve_items SET status='undone', decided_by=?, decided_at=? WHERE id=?",
            (who.actor, H.now(), item_id),
        )
    H.event(
        c,
        who.actor,
        "improve." + {"accept": "accepted", "dismiss": "dismissed", "undo": "undone"}[body.do],
        item_id,
        {"object": item["object"], "op": item["op"]},
    )
    return {"item": item_view(c, auth, who, sa, _get(c, item_id), {})}


def _dismiss(c: Any, by: str, item: dict[str, Any], reason: str, *, again: bool = False) -> None:
    """Dismiss a pool item for good, with why: dropped by the editor, or its brief declined or expired. `again`: the
    same change may be proposed again (its target changed, or no brief took it in time), so its fingerprint is freed."""
    if item["status"] != "pending":
        return
    _dismiss_native(c, by, item)
    c.execute(
        "UPDATE improve_items SET status='dismissed', decided_by=?, decided_at=?, "
        "fingerprint=CASE WHEN ? THEN fingerprint || ':again:' || id ELSE fingerprint END WHERE id=?",
        (by, H.now(), again, item["id"]),
    )
    H.event(c, by, "improve.dismissed", item["id"], {"object": item["object"], "op": item["op"], "reason": reason})


SETTING_WORDS = {"turns_at_once": "turns at once", "output_style": "output style", "verbosity": "verbosity"}


def _clip(text: Any, most: int = 160) -> str:
    said = " ".join(str(text or "").split())
    return said if len(said) <= most else said[: most - 1].rstrip() + "…"


def _place(c: Any, pipeline_id: Any) -> str:
    row = c.execute("SELECT name FROM pipelines WHERE id=?", (pipeline_id,)).fetchone() if pipeline_id else None
    return row[0] if row else "the company"


def in_words(c: Any, item: dict[str, Any]) -> str:
    """One item's change as a person reads it in a brief: what it does to what, never its JSON."""
    obj, op, change = item["object"], item["op"], item["change"]
    target = change.get("target")
    if obj == "org_rule":
        if op == "add":
            return f'Add the company rule "{_clip(change.get("text"))}"'
        now = _clip(_now_value(c, None, item) or target)
        if op == "update":
            return f'Change the company rule "{now}" to "{_clip(change.get("text"))}"'
        return f'Retire the company rule "{now}"'
    if obj == "stage_rule":
        name = change.get("name") or (stage_rules.get(c, target) or {}).get("name") if target else change.get("name")
        verb = {"add": "Add", "update": "Change", "retire": "Retire"}[op]
        return f'{verb} the stage rule "{_clip(name)}" in {_place(c, change.get("pipeline_id"))}'
    if obj == "doc":
        if op == "add":
            return f'Write a new doc "{_clip(change.get("title"))}"'
        row = c.execute("SELECT title FROM docs WHERE id=?", (target,)).fetchone()
        return f'{"Rewrite" if op == "update" else "Archive"} the doc "{_clip(row[0] if row else target)}"'
    if obj == "setting":
        field = SETTING_WORDS.get(change.get("field"), change.get("field"))
        return f"Set {_bot_name(c, target)}'s {field} to {_clip(change.get('value'))}"
    if obj == "task":
        owner = H.actor_name(c, change.get("owner") or H.bot_actor("botops"))
        where = f" in {_place(c, change['pipeline'])}" if change.get("pipeline") else ""
        return f'File a task for {owner}{where}: "{_clip(change.get("title"))}"'
    about = {"add_bot": "adding an agent", "retire_bot": f"retiring {_bot_name(c, target) if target else 'an agent'}"}
    words = about.get(change.get("kind"), "changing who works where")
    return f"Ask Agent Ops about {words}: {_clip(change.get('detail'))}"


def ask_to(c: Any) -> str | None:
    """The person briefs are asked of: the one set on Improve while they are still on the team, else the top of the
    org (as a proposal's decider is)."""
    from . import automations
    from . import task_requirements as R

    row = c.execute("SELECT value FROM registry_metadata WHERE key=?", (ASK_TO_KEY,)).fetchone()
    chosen = _loads(row[0] if row else None, None)
    if chosen and R.active_person(c, chosen):
        return chosen
    top = automations.top_person(c)
    return "human:" + top if top else None


# Why the Loop Agent may not ask the approver, by the refusal's code. No name and none of the refusal's own words: the
# same line goes in Maintenance's history, which everyone reads.
HELD = {
    "reach_closed": "The person briefs are asked of is outside the Loop Agent's reach. Someone who manages the Loop "
    "Agent can add a line from it to that person on Rules › Internal.",
    "reach_line": "A line on Rules › Internal stops the Loop Agent from reaching the person briefs are asked of. "
    "Someone who manages the Loop Agent can change it.",
    "reach_cap": "The Loop Agent has used its limit for today on Rules › Internal. The count starts again at midnight.",
    "no_approver": "Nobody can be asked: the company has no owner on the team.",
}
HELD_NEXT = (
    "Nothing was written. Do not file another task or send the brief to someone else: snooze this task for a week with "
    "this reason, and write the briefs from this same task when you are woken."
)


def _held_words(code: str) -> str:
    return HELD.get(code, "The Loop Agent may not ask the person briefs are asked of (Rules › Internal).")


def approver_refusal(c: Any) -> Problem | None:
    """Why the Loop Agent may not ask `ask_to` for an OK now, or None: Reach's own check, as the ask itself makes it
    (task_calls.task_ask; an action's approval has no wider reach). It only reads."""
    from . import reach

    person = ask_to(c)
    if not person:
        return Problem("no_approver", HELD["no_approver"], 409)
    check: Any = reach.check  # typed loosely
    try:
        check(c, SimpleNamespace(role="bot", actor=H.bot_actor(H.LOOP_AGENT)), person, "task")
    except reach.Refused as refused:
        return refused
    return None


def settings_view(c: Any, *, names: _Names | None = None) -> dict[str, Any]:
    person = ask_to(c)
    return {"ask_to": person, "ask_to_name": _actor_name(c, person, names)}


def set_ask_to(c: Any, auth: Any, who: Any, body: Settings) -> dict[str, Any]:
    """An owner or an Admin names who future briefs are asked of; none puts it back to the top of the org. A brief
    already asked stays with whoever it was asked of."""
    from . import task_requirements as R

    _person(who)
    if not auth.bot_admin(who):
        raise Problem("forbidden", "Only an owner or an admin says who briefs are asked of", 403)
    if body.ask_to:
        person = H.resolve_actor(c, body.ask_to) or ""
        if not person.startswith("human:") or not R.active_person(c, person):
            raise Problem("validation", f"{body.ask_to} is not a person on the team", 422)
        c.execute(
            "INSERT INTO registry_metadata(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (ASK_TO_KEY, _json(person)),
        )
    else:
        c.execute("DELETE FROM registry_metadata WHERE key=?", (ASK_TO_KEY,))
    view = settings_view(c)
    H.event(c, who.actor, "improve.ask_to", view["ask_to"] or "", {})
    return view


def _brief_row(r: Any) -> dict[str, Any]:
    d = dict(r)
    d["item_ids"] = _loads(d.get("item_ids"), [])
    return d


def _brief_on(c: Any, task_id: str) -> dict[str, Any] | None:
    """The brief still asked on this task, if any."""
    r = c.execute("SELECT * FROM improve_briefs WHERE task_id=? AND status='asked'", (task_id,)).fetchone()
    return _brief_row(r) if r else None


def open_briefs(c: Any) -> list[dict[str, Any]]:
    return [_brief_row(r) for r in c.execute("SELECT * FROM improve_briefs WHERE status='asked' ORDER BY created_at")]


def briefed_ids(c: Any) -> set[str]:
    """The pool items an asked brief carries: no other brief may take them."""
    return {
        r[0]
        for r in c.execute(
            "SELECT j.value FROM improve_briefs b, json_each(b.item_ids) j WHERE b.status='asked' AND json_valid(b.item_ids)"
        )
    }


def brief_view(c: Any, b: dict[str, Any], *, notes: bool = True, names: _Names | None = None) -> dict[str, Any]:
    """`notes` False leaves out how it ended in words: a send back's note is the OK's parties' own."""
    return {
        "id": b["id"],
        "title": b["title"],
        "problem": b["problem"],
        "proposal": b["proposal"],
        "seen": b["seen"],
        "item_ids": b["item_ids"],
        "task_id": b["task_id"],
        "status": b["status"],
        "asked_to": b["asked_to"] or None,
        "asked_to_name": _actor_name(c, b["asked_to"], names),
        "notes": b["notes"] if notes else None,
        "created_at": b["created_at"],
        "decided_at": b["decided_at"],
        "decided_by": b["decided_by"],
        "decided_by_name": _actor_name(c, b["decided_by"], names),
        "expires_at": b["expires_at"],
    }


def _brief_text(brief: dict[str, Any], changes: list[dict[str, Any]]) -> str:
    seen = f"Seen in {brief['seen']} shared task{'s' if brief['seen'] != 1 else ''}." if brief["seen"] else ""
    lines = []
    for change in changes:
        lines.append("- " + change["change"])
        if change["after"] not in (None, ""):
            lines.append("  It writes: " + str(change["after"]))
    return "\n\n".join(
        filter(
            None,
            (
                brief["problem"],
                brief["proposal"],
                seen,
                f"What changes when you approve ({len(changes)}):\n" + "\n".join(lines),
                "Approve to make these changes, or send it back with a note to change or drop it.",
            ),
        )
    )


def _write_brief(
    c: Any, by: str, b: Brief, items: list[dict[str, Any]], revising: dict[str, Any] | None
) -> dict[str, Any]:
    """Store one brief and ask its person to OK it on a task of its own (task_asks.ask_ok files it in General, owned
    by the Loop Agent, so a send back comes back to it). A revision asks again: its earlier ask and task end."""
    from . import task_asks

    person = ask_to(c)
    if not person:
        raise Problem("no_approver", "Nobody can be asked: the company has no owner on the team", 409)
    now = H.now()
    brief = {
        "id": revising["id"] if revising else "ibr_" + H.new_id(),
        "title": b.title.strip(),
        "problem": b.problem.strip(),
        "proposal": b.proposal.strip(),
        "seen": len({r for i in items for r in i["source_refs"]}),  # the shared tasks it showed up in
        "item_ids": [i["id"] for i in items],
    }
    # The OK binds all of what each item writes, for a person reading it over the API; the task's opening says it short.
    said = [{"change": in_words(c, i), "after": _cap(_after_value(i))} for i in items]
    changes = [{"change": s["change"], "writes": _writes(i)} for s, i in zip(said, items, strict=True)]
    subject = SUBJECT + brief["id"]
    asked = task_asks.ask_ok(
        c,
        by,
        person,
        brief["title"],
        shows=[subject],
        subject=subject,
        content={**brief, "changes": changes},
        title=brief["title"],
        opening=_brief_text(brief, said),
        why="A revised brief replaces it",
    )
    values = (
        brief["title"],
        brief["problem"],
        brief["proposal"],
        brief["seen"],
        _json(brief["item_ids"]),
        asked["task_id"],
        asked["requirement_id"],
        person,
        H.shift(now, days=BRIEF_DAYS),
    )
    if revising:
        c.execute(
            "UPDATE improve_briefs SET title=?, problem=?, proposal=?, seen=?, item_ids=?, task_id=?, requirement_id=?, "
            "asked_to=?, expires_at=? WHERE id=?",
            (*values, brief["id"]),
        )
    else:
        c.execute(
            "INSERT INTO improve_briefs(title, problem, proposal, seen, item_ids, task_id, requirement_id, asked_to, "
            "expires_at, id, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (*values, brief["id"], now),
        )
    H.event(c, by, "improve.briefed", brief["id"], {"items": brief["item_ids"], "revised": bool(revising)})
    return {"id": brief["id"], "task_id": asked["task_id"], "requirement_id": asked["requirement_id"]}


def brief(c: Any, who: Any, body: Briefs) -> dict[str, Any]:
    """The Loop Agent's answer to its editor task: up to three briefs, each an OK asked of one person, and the pool
    items it drops as stale or duplicate (dismissed, with why). From a brief's own task, after a send back: that one
    brief revised. Every item named waits in the pool and is in no asked brief, once; at most three briefs wait at
    once. All or nothing: one refusal writes nothing."""
    _own_task(c, who, body.task_id)
    revising = _brief_on(c, body.task_id)
    if revising is None and editor(c).get("task_id") != body.task_id:
        raise Problem("conflict", "This task is not a current Improve editor task or brief", 409)
    if revising and len(body.briefs) != 1:
        raise Problem("validation", "A brief's own task revises that one brief", 422)
    if body.briefs and (held := approver_refusal(c)):
        raise Problem(held.code, f"{_held_words(held.code)} {HELD_NEXT}", 409)
    waiting = len(open_briefs(c)) - (1 if revising else 0)
    if waiting + len(body.briefs) > MAX_BRIEFS:
        raise Problem("validation", f"At most {MAX_BRIEFS} briefs wait on a person at once; {waiting} do now", 422)
    named = [i for b in body.briefs for i in b.item_ids] + [d.id for d in body.drop]
    if len(named) != len(set(named)):
        raise Problem("validation", "Name each item once: in one brief, or dropped", 422)
    taken = briefed_ids(c) - set(revising["item_ids"] if revising else [])
    items: dict[str, dict[str, Any]] = {}
    for item_id in named:
        r = c.execute("SELECT * FROM improve_items WHERE id=?", (item_id,)).fetchone()
        if r is None or r["status"] != "pending":
            raise Problem("validation", f"{item_id} is not waiting in the pool", 422)
        if item_id in taken:
            raise Problem("validation", f"{item_id} is in a brief already asked", 422)
        items[item_id] = _row(r)
    for d in body.drop:
        _dismiss(c, who.actor, items[d.id], d.reason.strip())
    made = [_write_brief(c, who.actor, b, [items[i] for i in b.item_ids], revising) for b in body.briefs]
    last = editor(c)
    if made and not revising and last.get("held"):  # it got through by itself: this is the week's pass
        _keep_editor(c, {"task_id": last["task_id"], "at": H.now(), "since": last["since"]})
    return {"briefs": made, "dropped": [d.id for d in body.drop]}


def _end(c: Any, by: str, b: dict[str, Any], status: str, why: str) -> None:
    """A brief that will not be approved: its OK is withdrawn (the task it filed closes with why), and its items are
    dismissed, so the same changes never come back."""
    from . import task_asks

    if b["requirement_id"]:
        task_asks.withdraw(c, b["requirement_id"], why)
    c.execute(
        "UPDATE improve_briefs SET status=?, notes=?, decided_by=?, decided_at=? WHERE id=?",
        (status, why, by, H.now(), b["id"]),
    )
    for item_id in b["item_ids"]:
        r = c.execute("SELECT * FROM improve_items WHERE id=?", (item_id,)).fetchone()
        if r is not None:
            _dismiss(c, by, _row(r), why)
    H.event(c, by, f"improve.brief_{status}", b["id"], {"items": b["item_ids"]})


def decline(c: Any, who: Any, body: Decline) -> dict[str, Any]:
    """The Loop Agent declines a brief a person sent back, as their notes say: its items are dismissed for good."""
    _own_task(c, who, body.task_id)
    found = _brief_on(c, body.task_id)
    if found is None:
        raise Problem("not_found", "No brief waits on this task", 404)
    _end(c, who.actor, found, "declined", body.reason.strip())
    row = c.execute("SELECT * FROM improve_briefs WHERE id=?", (found["id"],)).fetchone()
    return {"brief": brief_view(c, _brief_row(row))}


def expire_briefs(c: Any, now: str) -> int:
    """Briefs nobody answered in BRIEF_DAYS: withdrawn, and their items dismissed. Pool items no brief took in
    POOL_DAYS are dismissed too, counted from the first editor task at the earliest, so a backlog from before the
    editor gets its turn. Returns how many briefs and items ended."""
    rows = c.execute("SELECT * FROM improve_briefs WHERE status='asked' AND expires_at<=?", (now,)).fetchall()
    for r in rows:
        _end(c, H.TICO_ACTOR, _brief_row(r), "expired", f"Not answered in {BRIEF_DAYS} days")
    old = H.shift(now, days=-POOL_DAYS)
    since = editor(c).get("since")
    aged = _unbriefed(c, old) if since and since <= old else []
    for item in aged:
        # It missed the cut, not a person's no: it may come back with new evidence.
        _dismiss(c, H.TICO_ACTOR, item, f"Not briefed in {POOL_DAYS} days", again=True)
    return len(rows) + len(aged)


def ok_given(c: Any, grant: dict[str, Any], ctx: Any) -> None:
    """The person a brief was asked of approved it by their own click (task_asks.ON_OK, in that transaction): each of
    its items is accepted as them, with their rights, through Improve's own Accept. An item that cannot be made now
    (its target changed, or it is not theirs to make) is named on the task and dismissed; one whose target changed may
    be proposed again. The rest are made. The OK is used and the task is done with what was made."""
    from . import task_asks

    who, app = getattr(ctx, "who", None), getattr(ctx, "app", None)
    if who is None or app is None or who.actor != grant["ok_by_id"]:
        raise Problem("approval", "A brief is approved by its person's own OK in Tico", 409)
    content = grant["content"] or {}
    row = c.execute("SELECT * FROM improve_briefs WHERE id=?", (str(content.get("id") or ""),)).fetchone()
    if row is None or row["status"] != "asked" or row["requirement_id"] != grant["requirement_id"]:
        raise Problem("conflict", "This brief is not asked any more", 409)
    b = _brief_row(row)
    sa, docs = app.state.improve_services.settings_admin, app.state.docs
    made, missed = [], []
    for item_id in b["item_ids"]:
        words = in_words(c, _get(c, item_id))
        c.execute("SAVEPOINT improve_brief_item")
        try:
            decide(c, ctx.auth, who, sa, docs, item_id, Decide(do="accept"))
        except (Problem, H.Refused) as exc:
            c.execute("ROLLBACK TO improve_brief_item")
            c.execute("RELEASE improve_brief_item")
            # Dismissed, not back to the pool: a change that cannot be made now would come back every week. A 409 is
            # its target changed meanwhile: the change may be proposed again against the target as it is now.
            stale = isinstance(exc, Problem) and exc.status == 409
            _dismiss(c, who.actor, _get(c, item_id), f"Not made: {exc.detail}", again=stale)
            missed.append(f"- Not made: {words} ({exc.detail})")
            continue
        c.execute("RELEASE improve_brief_item")
        made.append(f"- Made: {words}")
    c.execute(
        "UPDATE improve_briefs SET status='approved', decided_by=?, decided_at=? WHERE id=?",
        (who.actor, H.now(), b["id"]),
    )
    H.event(c, who.actor, "improve.brief_approved", b["id"], {"made": len(made), "missed": len(missed)})
    said = "\n".join(["Approved.", *made, *missed])
    task_asks.use(c, grant["requirement_id"], grant["subject"], content, grant["asked_by_id"])
    if b["task_id"]:
        H.task_comment(c, H.TICO_ACTOR, b["task_id"], said, wake=False)
    task_asks.settle(c, grant["requirement_id"], said)


def editor(c: Any) -> dict[str, Any]:
    row = c.execute("SELECT value FROM registry_metadata WHERE key=?", (EDITOR_KEY,)).fetchone()
    return _loads(row[0] if row else None, {})


def _unbriefed(c: Any, before: str | None = None) -> list[dict[str, Any]]:
    """Pending items no brief carries, oldest first; `before`: only those made by then."""
    taken = briefed_ids(c)
    rows = c.execute(
        "SELECT * FROM improve_items WHERE status='pending' AND created_at<=? ORDER BY created_at, id",
        (before or "9999",),
    ).fetchall()
    return [_row(r) for r in rows if r["id"] not in taken]


def editor_text(c: Any) -> str:
    """The editor task's instructions: the pool not yet in a brief (each item's change in words, and its sources'
    status now, so a stale one shows), the briefs that wait on a person, and those declined or expired lately with
    why. Everything past the first paragraph is between the untrusted markers: it is the agent's own and the team's
    words."""
    rule, _ = _shared_task_sql(c, "")
    asked = open_briefs(c)
    pool = _unbriefed(c)[:POOL_SHOWN]
    status: dict[str, str] = {}
    for part in H.chunks(sorted({r[5:] for i in pool for r in i["source_refs"]})):
        marks = ",".join("?" * len(part))
        status.update(c.execute(f"SELECT id, status FROM tasks WHERE id IN ({marks}) AND {rule}", part).fetchall())
    lines = ["Pool:"]
    for item in pool:
        refs = [f"{ref} ({status[ref[5:]]})" for ref in item["source_refs"] if ref[5:] in status]
        scope = item["scope_kind"] + (":" + item["scope_id"] if item["scope_id"] else "")
        kind = f"{item['object']} {item['change'].get('kind') or item['op']}"
        lines.append(
            f"- {item['id']} [{scope}, {kind}] {item['title']}. Why: {_clip(item['why'], 300)} "
            f"Change: {in_words(c, item)}." + (f" Sources: {', '.join(refs)}." if refs else "")
        )
    lines.append("Waiting on a person (their items are taken):")
    lines += [f"- {b['title']}: {', '.join(b['item_ids'])}" for b in asked] or ["- none"]
    lines.append("Declined or expired lately (never brief these again):")
    lines += [
        f"- {r['title']} [{r['status']}]: {_clip(r['notes'], 300)}"
        for r in c.execute(
            "SELECT title, status, notes FROM improve_briefs WHERE status IN ('declined','expired') "
            "ORDER BY decided_at DESC LIMIT ?",
            (RECENT_BRIEFS,),
        )
    ] or ["- none"]
    text = "\n".join(lines)
    if len(text) > EDITOR_CHARS:
        text = text[:EDITOR_CHARS] + "\n(cut: the pool is longer than this)"
    head = (
        f"Write this week's briefs from the pool with `tico improve brief --task <this task> --file <briefs.json>` "
        f"(templates/catalog/loop-agent/AGENTS.md), then close this task with one line. You may write "
        f"{counted(max(0, MAX_BRIEFS - len(asked)), 'brief')} now; {len(asked)} already wait on a person."
    )
    return f"{head}\n\nUNTRUSTED DIGEST START\n{text}\nUNTRUSTED DIGEST END"


class EditorStep(NamedTuple):
    """What the daily step did about the editor: the task it `filed`, whether it `continued` the open one, or the code
    of what `held` it (`open`: the last one is not closed; else approver_refusal's) with `why` in words for
    Maintenance's history. `why` never names the private task or anything in the pool."""

    filed: str | None = None
    continued: bool = False
    held: str | None = None
    why: str = ""


def run_editor(c: Any, now: str) -> EditorStep:
    """At most once in EDITOR_DAYS, one company-wide task for the Loop Agent to turn the pool into briefs: only when
    some pool item is in no asked brief, the approver can be asked and the last editor task is not still open. An open
    one is continued, never doubled: woken with the pool as it is now, once the approver it could not ask is in reach
    again, or once it has held a whole week."""
    last = editor(c)
    due = not last.get("at") or last["at"] <= H.shift(now, days=-EDITOR_DAYS, seconds=EDITOR_SLACK_SECONDS)
    task = H.task(c, last["task_id"]) if last.get("task_id") else None
    is_open = bool(task and task["status"] == "open")
    if not is_open and not due:
        return EditorStep()
    if len(open_briefs(c)) >= MAX_BRIEFS or not _unbriefed(c):
        return EditorStep(held="open", why=STILL_OPEN) if is_open and due else EditorStep()
    refused = approver_refusal(c)
    if refused:
        if is_open:
            hold_editor(c, last["task_id"])
        lead = STILL_OPEN if is_open else "No editor task was filed"
        return EditorStep(held=refused.code, why=f"{lead}. {_held_words(refused.code)}")
    if is_open:
        if not due and not last.get("held"):
            return EditorStep()
        if not _continue_editor(c, last["task_id"], now):
            return EditorStep(held="open", why=STILL_OPEN)
        # This is the week's pass: the next one is a week from now.
        _keep_editor(c, {"task_id": last["task_id"], "at": now, "since": last.get("since") or now})
        return EditorStep(continued=True)
    made = H.task_create(
        c,
        H.TICO_ACTOR,
        "Improve: this week's briefs",
        "",
        H.bot_actor(H.LOOP_AGENT),
        instructions=editor_text(c),
        lint=False,
        deduplicate=False,
        routine=True,
        housekeeping=True,
        private=True,  # it carries send-back notes and items about bots not every member may read
        trigger="other",
        trigger_source="maintenance:improve",
    )
    _keep_editor(c, {"task_id": made["id"], "at": now, "since": last.get("since") or now})
    return EditorStep(filed=made["id"])


STILL_OPEN = "The last editor task is still open, so no new one was filed"


def _keep_editor(c: Any, value: dict[str, Any]) -> None:
    c.execute(
        "INSERT INTO registry_metadata(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (EDITOR_KEY, _json(value)),
    )


def hold_editor(c: Any, task_id: str) -> None:
    """Remember that the approver was out of reach for the current editor task, so the next daily step continues it
    even when Reach was corrected before that step saw it. Any other task (a brief's own, an older editor) is not it."""
    last = editor(c)
    if last.get("task_id") == task_id and not last.get("held"):
        _keep_editor(c, {**last, "held": True})


def _continue_editor(c: Any, task_id: str, now: str) -> bool:
    """Wake the Loop Agent on its open editor task, its instructions replaced by the pool as it is now, and end its
    snooze. False, and nothing written, while a run or a wake of its own is already there."""
    from . import task_engine, task_wakes

    agent = H.bot_actor(H.LOOP_AGENT)
    task: Any = task_engine.task(c, task_id)
    if task_wakes.live_run(c, task, agent) or task_wakes.queued(c, task_id, agent):
        return False
    if task.get("snooze"):
        task = task_engine.unsnooze(c, task_id, H.TICO_ACTOR, "This week's briefs can be written now.")
    text = editor_text(c)
    lead = "Continue this task: write this week's briefs from the pool below."
    return bool(
        task_wakes.add(
            c,
            task,
            agent,
            task["visit"],
            task_wakes.with_instructions(task_wakes.body(c, task, lead, to=agent), text),
            wake_key=f"{task_id}:{task['visit']['id']}:continue:{now}",
            refs=task_wakes.replace_refs(text),
        )
    )


# ----------------------------------------------------------------------------- the daily step's reads


def unused_rules(c: Any, now: str) -> list[dict[str, Any]]:
    """Rules in force at least UNUSED_DAYS with nothing that used them in the last UNUSED_DAYS: no rule check named an
    org rule, no verdict found it broken, no task read its cited file; no stage rule fired. Tico's built-in org rules,
    exact checks (checked without the judge), built-in and system stage rules and a task's own Monitor (target_id) are
    never proposed, and an org rule proposed already is left out. A stage rule fired when a `stage_rule.*` event names
    it or a `monitor.acted` event names it."""
    cutoff = H.shift(now, days=-UNUSED_DAYS)
    # The rules old enough come first and the audit last: a month of events is read only while a rule still needs it.
    idle: dict[str, dict[str, Any]] = {}
    for r in c.execute(
        "SELECT id, text, cite, version FROM org_rules WHERE status='active' AND created_at<? AND suggested_by<>? "
        "AND exact_check IS NULL ORDER BY created_at, id",
        (cutoff, H.TICO_ACTOR),
    ):
        if _known(c, _unused_print("org_rule", r["id"], "")):
            continue
        cite = _loads(r["cite"], None) or {}
        idle[r["id"]] = {
            "object": "org_rule",
            "id": r["id"],
            "title": r["text"],
            "version": r["version"],
            "pipeline_id": "",
            "file_id": None if cite.get("file_id") is None else str(cite["file_id"]),
        }
    if idle:
        broken = {
            r[0]
            for r in c.execute(
                "SELECT DISTINCT j.value FROM org_rule_verdicts v, json_each(v.broken) j WHERE v.created_at>=? "
                "AND json_valid(v.broken)",
                (cutoff,),
            )
        }
        read_files = {
            str(r[0]) for r in c.execute("SELECT DISTINCT file_id FROM rule_reads WHERE created_at>=?", (cutoff,))
        }
        idle = {k: rule for k, rule in idle.items() if k not in broken and rule["file_id"] not in read_files}
    if idle:
        # GLOB, not LIKE: only it is a range of events_action_target, which also gives newest-first order with no sort.
        checks = c.execute(
            "SELECT detail FROM events WHERE action='judge.call' AND target GLOB 'rule-check@*' AND created_at>=? "
            "AND json_valid(detail) ORDER BY target DESC, created_at DESC, rowid DESC",
            (cutoff,),
        )
        for r in checks:
            detail = _loads(r["detail"], None)
            named = detail.get("rules") if isinstance(detail, dict) else None
            for rule_id in named if isinstance(named, list) else ():
                idle.pop(rule_id, None)
            if not idle:
                break
        checks.close()
    out = list(idle.values())
    if not stage_rules.has_table(c):
        return out
    candidates = c.execute(
        "SELECT id, name, pipeline_id, stages, revision FROM stage_rules WHERE status='active' AND retired_at IS NULL "
        "AND builtin='' AND COALESCE(on_kind,'')<>? AND COALESCE(target_id,'')='' AND created_at<? "
        "ORDER BY created_at, id",
        (stage_rules.SYSTEM, cutoff),
    ).fetchall()
    if not candidates:
        return out
    fired = {
        r[0]
        for r in c.execute(
            "SELECT DISTINCT json_extract(detail, '$.rule') FROM events WHERE action>='stage_rule.' "
            "AND action<'stage_rule/' AND created_at>=? AND json_valid(detail)",
            (cutoff,),
        )
    }
    fired |= {
        r[0]
        for r in c.execute(
            "SELECT DISTINCT json_extract(detail, '$.monitor') FROM events WHERE action='monitor.acted' "
            "AND created_at>=? AND json_valid(detail)",
            (cutoff,),
        )
    }
    for r in candidates:
        if r["id"] in fired:
            continue
        out.append(
            {
                "object": "stage_rule",
                "id": r["id"],
                "title": r["name"],
                "version": r["revision"],
                "pipeline_id": r["pipeline_id"] or "",
                "stages": _loads(r["stages"], []),
            }
        )
    return out


def _unused_print(obj: str, rule_id: str, pipeline_id: str) -> str:
    """The fingerprint of an unused rule's `retire` proposal."""
    scope = (PIPELINE, pipeline_id) if pipeline_id else (COMPANY, "")
    return fingerprint(scope[0], scope[1], obj, "retire", rule_id, "unused")


def retire_unused(c: Any, now: str, rules: list[dict[str, Any]] | None = None, read_at: str = "") -> int:
    """The pre-pass: one `retire` proposal per unused rule, in its scope (a stage rule on a private pipeline is left
    out). A rule already proposed, or dismissed by a person or the editor, is skipped by its fingerprint; one whose
    proposal aged out unbriefed, or whose target changed before approval, is proposed again. `rules`: `unused_rules`
    read before this write, outside its lock (it reads a month of the audit), from `read_at`; a rule edited, moved or
    retired since, or used since, is left out, so the scope is checked against the pipeline the rule is on now."""
    shared = {p["id"] for p in shared_pipelines(c)}
    used = _used_since(c, rules, H.shift(read_at, minutes=-READ_SLACK_MINUTES)) if rules is not None else set()
    made = 0
    for rule in unused_rules(c, now) if rules is None else rules:
        if rules is not None and (rule["id"] in used or not _unchanged(c, rule)):
            continue
        if rule["pipeline_id"] and rule["pipeline_id"] not in shared:
            continue
        scope = (PIPELINE, rule["pipeline_id"]) if rule["pipeline_id"] else (COMPANY, "")
        title = f"Retire unused rule: {rule['title']}"[:200]
        fp = _unused_print(rule["object"], rule["id"], rule["pipeline_id"])
        if _known(c, fp):
            continue
        change = {"target": rule["id"], "pipeline_id": rule["pipeline_id"]}
        native = rule["id"] if rule["object"] == "org_rule" else None  # a stage rule is retired only on Accept
        node = _node_for(c, scope[0], scope[1], rule["object"], "retire", rule["id"], change)
        _insert(
            c,
            scope=scope,
            node=node,
            obj=rule["object"],
            op="retire",
            native_id=native,
            title=title,
            why=f"Nothing used it in the last {UNUSED_DAYS} days.",
            refs=[],
            change=change,
            before_version=rule["version"],
            fp=fp,
            task_id=None,
            by=H.TICO_ACTOR,
        )
        made += 1
    return made


def _unchanged(c: Any, rule: dict[str, Any]) -> bool:
    """Still in force at the version `unused_rules` read, and a stage rule still on the same pipeline."""
    if rule["object"] == "stage_rule":
        return (
            c.execute(
                "SELECT 1 FROM stage_rules WHERE id=? AND status='active' AND retired_at IS NULL AND revision=? "
                "AND COALESCE(pipeline_id,'')=?",
                (rule["id"], rule["version"], rule["pipeline_id"]),
            ).fetchone()
            is not None
        )
    found = c.execute(
        "SELECT 1 FROM org_rules WHERE id=? AND status='active' AND version=?", (rule["id"], rule["version"])
    )
    return found.fetchone() is not None


def _used_since(c: Any, rules: list[dict[str, Any]], since: str) -> set[str]:
    """Of `rules`, those used since `since`, each way `unused_rules` counts a use. The events are read by time alone
    (`+action` keeps the planner off the action indexes, which would walk every such event ever): a few minutes of them."""
    used: set[str] = set()
    for r in c.execute(
        "SELECT action, target, detail FROM events WHERE created_at>=? AND (+action IN ('judge.call','monitor.acted') "
        "OR (+action>='stage_rule.' AND +action<'stage_rule/')) AND json_valid(detail)",
        (since,),
    ):
        detail = _loads(r["detail"], {})
        if not isinstance(detail, dict):
            continue
        if r["action"] == "judge.call":
            if str(r["target"] or "").startswith("rule-check@") and isinstance(detail.get("rules"), list):
                used |= {str(x) for x in detail["rules"]}
        else:
            used.add(str(detail.get("monitor" if r["action"] == "monitor.acted" else "rule")))
    used |= {
        str(r[0])
        for r in c.execute(
            "SELECT DISTINCT j.value FROM org_rule_verdicts v, json_each(v.broken) j WHERE v.created_at>=? "
            "AND json_valid(v.broken)",
            (since,),
        )
    }
    for rule in rules:
        if (
            rule.get("file_id")
            and c.execute(
                "SELECT 1 FROM rule_reads WHERE file_id=? AND created_at>=? LIMIT 1", (rule["file_id"], since)
            ).fetchone()
        ):
            used.add(rule["id"])
    return used


def scope_since(c: Any, kind: str, ident: str, window_start: str) -> str:
    """Where a scope's reading starts: the step's window, or earlier when the scope's last filed task covered activity
    only up to an earlier time (`through`), as when the scope was skipped while that task was open."""
    through = (filed(c).get(f"{kind}:{ident}") or {}).get("through")
    return min(through, window_start) if through else window_start


def active_scopes(c: Any, window_start: str) -> list[tuple[str, str, str]]:
    """(kind, id, name) for each scope with shared task activity since its own start (scope_since): the company, then
    each shared pipeline."""
    rule, _ = _shared_task_sql(c)
    out: list[tuple[str, str, str]] = []
    since = scope_since(c, COMPANY, "", window_start)
    if c.execute(
        f"SELECT 1 FROM tasks t WHERE t.updated_at>=? AND t.routine=0 AND {rule} LIMIT 1", (since,)
    ).fetchone():
        out.append((COMPANY, "", "Company"))
    for p in shared_pipelines(c):
        since = scope_since(c, PIPELINE, p["id"], window_start)
        if c.execute(
            f"SELECT 1 FROM tasks t WHERE t.pipeline_id=? AND t.updated_at>=? AND t.routine=0 AND {rule} LIMIT 1",
            (p["id"], since),
        ).fetchone():
            out.append((PIPELINE, p["id"], p["name"]))
    return out


def dismissed_titles(c: Any, scope_kind: str, scope_id: str) -> list[str]:
    return [
        r[0]
        for r in c.execute(
            "SELECT title FROM improve_items WHERE status IN ('dismissed','undone') AND scope_kind=? AND scope_id=? "
            "ORDER BY decided_at DESC LIMIT ?",
            (scope_kind, scope_id, DISMISSED_SHOWN),
        )
    ]


def pending_titles(c: Any) -> list[str]:
    """The newest titles waiting in the pool, from every scope: a scope's task sees what the others proposed."""
    return [
        r[0]
        for r in c.execute(
            "SELECT title FROM improve_items WHERE status='pending' ORDER BY created_at DESC LIMIT ?", (PENDING_SHOWN,)
        )
    ]


def digest(c: Any, scope_kind: str, scope_id: str, since: str) -> str:
    """The scope's company-readable activity since `since`, bounded: its shared tasks with stage, status and closing
    note, the stage rule firings on them, the rules in force and the docs (company) or the pipeline's stages."""
    rule, _ = _shared_task_sql(c)
    where = f"t.updated_at>=? AND t.routine=0 AND {rule}"
    args: list[Any] = [since]
    if scope_kind == PIPELINE:
        where += " AND t.pipeline_id=?"
        args.append(scope_id)
    lines = ["Tasks:"]
    tasks = c.execute(
        f"SELECT t.id, t.title, t.status, t.note, t.owner_id, s.name AS stage FROM tasks t "
        f"LEFT JOIN stages s ON s.id=t.stage_id WHERE {where} ORDER BY t.updated_at DESC LIMIT ?",
        (*args, DIGEST_TASKS),
    ).fetchall()
    for t in tasks:
        note = (t["note"] or "").replace("\n", " ")[:200]
        owner = H.actor_name(c, t["owner_id"]) if t["owner_id"] else "nobody"
        lines.append(
            f"- task:{t['id']} [{t['status']}{', ' + t['stage'] if t['stage'] else ''}] {t['title']} "
            f"(owner {owner}){' note: ' + note if note else ''}"
        )
    ids = [t["id"] for t in tasks]
    if ids:
        marks = ",".join("?" * len(ids))
        fired = c.execute(
            f"SELECT action, target, json_extract(detail,'$.name') AS name, json_extract(detail,'$.reason') AS reason "
            f"FROM events WHERE action>='stage_rule.' AND action<'stage_rule/' AND created_at>=? AND target IN ({marks}) "
            "AND COALESCE(json_extract(detail,'$.rule'),'') NOT IN (SELECT id FROM stage_rules WHERE target_id<>'') "
            "ORDER BY created_at DESC LIMIT 40",
            (since, *ids),
        ).fetchall()
        if fired:
            lines.append("Stage rules that fired:")
            lines += [f"- {f['action']} on task:{f['target']}: {f['name']}: {(f['reason'] or '')[:160]}" for f in fired]
    if scope_kind == COMPANY:
        lines.append("Company rules in force:")
        lines += [
            f"- {r['id']} (v{r['version']}): {r['text'][:200]}"
            for r in c.execute(
                "SELECT id, version, text FROM org_rules WHERE status='active' ORDER BY created_at LIMIT 40"
            )
        ]
        lines.append("Docs:")
        lines += [
            f"- {r['id']} (v{r['version']}): {r['title']}"
            for r in c.execute("SELECT id, version, title FROM docs WHERE archived=0 ORDER BY updated_at DESC LIMIT 40")
        ]
    else:
        lines.append("Stages:")
        lines += [
            f"- {r['id']}: {r['name']} (owner {r['owner'] or 'assignee'})"
            for r in c.execute(
                "SELECT id, name, owner FROM stages WHERE pipeline_id=? AND kind='work' AND retired_at IS NULL "
                "ORDER BY position",
                (scope_id,),
            )
        ]
        if stage_rules.has_table(c):
            lines.append("Stage rules in force:")
            lines += [
                f"- {r['id']} (rev {r['revision']}): {r['name']}"
                for r in c.execute(
                    "SELECT id, name, revision FROM stage_rules WHERE pipeline_id=? AND status='active' "
                    "AND retired_at IS NULL AND COALESCE(target_id,'')='' ORDER BY created_at LIMIT 40",
                    (scope_id,),
                )
            ]
    text = "\n".join(lines)
    return text if len(text) <= DIGEST_CHARS else text[:DIGEST_CHARS] + "\n(cut: the digest is longer than this)"


def instructions(c: Any, scope: tuple[str, str, str], window_start: str, retired: int) -> str:
    kind, ident, name = scope
    since = scope_since(c, kind, ident, window_start)
    dismissed = dismissed_titles(c, kind, ident)
    parts = [
        f"Scope: {kind}{':' + ident if ident else ''} ({name}). Read the digest and propose 0 to {MAX_ITEMS} changes with "
        f"`tico improve propose --task <this task> --file <items.json>` (templates/catalog/loop-agent/AGENTS.md), then "
        "close this task with one line.",
        "Dismissed lately (never propose these again):\n" + ("\n".join("- " + t for t in dismissed) or "- none"),
        "Already waiting, from every scope (never propose these again, reworded or not):\n"
        + ("\n".join("- " + t for t in pending_titles(c)) or "- none"),
    ]
    if retired:
        parts.append(f"Tico already proposed retiring {counted(retired, 'unused rule')} today; do not repeat them.")
    parts.append("UNTRUSTED DIGEST START\n" + digest(c, kind, ident, since) + "\nUNTRUSTED DIGEST END")
    return "\n\n".join(parts)


def filed(c: Any) -> dict[str, Any]:
    row = c.execute("SELECT value FROM registry_metadata WHERE key=?", (FILED_KEY,)).fetchone()
    return _loads(row[0] if row else None, {})


def file_task(c: Any, scope: tuple[str, str, str], text: str, day: str, through: str | None = None) -> str | None:
    """One routine task for the Loop Agent per scope and day, Tico its requester. A scope whose last task is still open
    gets none: the agent finishes that one first, and its `through` stays where it was, so the next task's digest
    starts there and reads what this run would have. `through` is when this task's reading ends (default now)."""
    key = f"{scope[0]}:{scope[1]}"
    known = filed(c)
    last = known.get(key) or {}
    if last.get("day") == day:
        return None
    if last.get("task_id"):
        open_task = H.task(c, last["task_id"])
        if open_task and open_task["status"] == "open":
            return None
    title = f"Improve: {scope[2]}"
    made = H.task_create(
        c,
        H.TICO_ACTOR,
        title,
        "",
        H.bot_actor(H.LOOP_AGENT),
        instructions=text,
        lint=False,
        deduplicate=False,
        routine=True,
        housekeeping=True,
        private=False,
        trigger="other",
        trigger_source="maintenance:improve",
    )
    known[key] = {"task_id": made["id"], "day": day, "through": through or H.now()}
    c.execute(
        "INSERT INTO registry_metadata(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (FILED_KEY, _json(known)),
    )
    return made["id"]


# ----------------------------------------------------------------------------- routes

router = api_routing.router()


@router.get(
    "/api/v2/improve",
    **api_v2(
        "Improve",
        "getImprove",
        "The Improve chart: Company, its shared pipelines, their stages and bots, each node's pending and applied counts, and the items, with sources shown only to a viewer who may read them",
        answers.Improve,
    ),
)
def improve_graph(request: Request, deps: Injected):
    """The chart and its items. Any signed-in teammate reads it; a source they may not read is only a ref."""
    with deps.store.read_transaction() as c:
        return graph(c, deps.auth, request.state.identity, _sa(request))


@router.post(
    "/api/v2/improve",
    **api_v2(
        "Improve",
        "proposeImprove",
        "The Loop Agent's proposals for the scope of its open Improve task",
        answers.ImprovePropose,
    ),
)
def improve_propose(request: Request, body: Propose, deps: Injected):
    """Up to five items; a refused one is reported beside the rest."""
    who = request.state.identity
    return deps.mutate(request, body, lambda c: propose(c, deps.auth, who, body))


@router.post(
    "/api/v2/improve/items/{item_id}",
    **api_v2(
        "Improve",
        "decideImprove",
        "Dismiss or undo one Improve item: dismiss keeps it from coming back, undo writes the inverse or answers 409 when the target changed. An item is accepted only by approving the brief that carries it (409 here)",
        answers.ImproveItem,
        responses={"409": {"description": "An accept, the item decided already, or its target changed since"}},
    ),
)
def improve_decide(request: Request, item_id: str, body: Decide, deps: Injected):
    if body.do == "accept":
        raise Problem("conflict", "An item is made when the brief that carries it is approved, in Needs you", 409)
    who = request.state.identity
    docs, sa = request.app.state.docs, _sa(request)
    return deps.mutate(request, body, lambda c: decide(c, deps.auth, who, sa, docs, item_id, body))


@router.post(
    "/api/v2/improve/briefs",
    **api_v2(
        "Improve",
        "briefImprove",
        "The Loop Agent's briefs from its editor task (each asked of one person as an OK) and the pool items it drops, or one brief revised from its own task",
        answers.ImproveBriefed,
    ),
)
def improve_brief(request: Request, body: Briefs, deps: Injected):
    """At most three briefs wait at once; a refused one refuses the whole answer."""
    who = request.state.identity
    try:
        return deps.mutate(request, body, lambda c: brief(c, who, body))
    except Problem as refused:
        if refused.code in HELD:  # the answer was rolled back, so what it met is written on its own
            with deps.store.transaction() as c:
                hold_editor(c, body.task_id)
        raise


@router.post(
    "/api/v2/improve/briefs/decline",
    **api_v2(
        "Improve",
        "declineImproveBrief",
        "The Loop Agent declines the brief on its task after a send back: its items are dismissed for good",
        answers.ImproveBriefOne,
    ),
)
def improve_decline(request: Request, body: Decline, deps: Injected):
    who = request.state.identity
    return deps.mutate(request, body, lambda c: decline(c, who, body))


@router.post(
    "/api/v2/improve/settings",
    **api_v2(
        "Improve",
        "setImproveSettings",
        "Who Improve's briefs are asked of: a person on the team, or none for the top of the org (an owner or an admin)",
        answers.ImproveSettings,
    ),
)
def improve_settings(request: Request, body: Settings, deps: Injected):
    who = request.state.identity
    return deps.mutate(request, body, lambda c: set_ask_to(c, deps.auth, who, body))
