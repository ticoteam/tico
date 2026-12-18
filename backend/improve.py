"""Improve (docs/improve.md): the company's feedback loop, one place where proposed changes wait for a person.

Each day Maintenance's Improve step (backend/maintenance_steps/improve.py) does two things for every scope with
activity: the company, and each active pipeline that is not private.
- A SQL pre-pass, with no model: a rule in force for 30 days with no check, verdict, read or firing in the last 30
  becomes a `retire` proposal.
- A routine task for the Loop Agent (templates/catalog/loop-agent), stateless, with the scope's digest and the titles a
  person dismissed lately. The agent calls `tico improve propose` with up to five items.

An item is one change to one native object: an org rule, a stage rule, a doc, a bot setting, or a `consider` (add,
retire or rewire a bot), which opens an Agent Ops task when accepted. Rule proposals are written natively as
suggestions when proposed, so the Rules pages show them too; everything else is written only on Accept. Accept writes
through the object's own path and keeps the versions around the write; Undo writes the inverse only when the object
still is at the version Accept left (409 otherwise: no merge). Dismiss keeps the item's fingerprint, which is unique,
so the same change never comes back.

The digest reads only what every member may read: tasks that are not private, have no restricted bot on them, are no
live or saved meeting's and no letter's, in pipelines that are not private, and no task's own Monitor. It never reads
chat, direct messages, mail, meetings or Slack. A source shown on Improve carries its excerpt only for a viewer the
task's own route would show it to, and a bot the viewer may not See or Read is not on their chart or in their items.
"""

import hashlib
import json
import re
from contextvars import ContextVar
from types import SimpleNamespace
from typing import Any, Literal

from fastapi import Request
from pydantic import Field

from . import api_routing, org_rules, stage_rules
from . import models as M
from . import models_team as MT
from .api_answers import improve as answers
from .api_contract import api_v2
from .deps import Injected
from .store import H, Problem

OBJECTS = ("org_rule", "stage_rule", "doc", "setting", "consider")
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
DIGEST_TASKS = 60
DIGEST_CHARS = 12000
EXCERPT_CHARS = 280
DIFF_CHARS = 4000
SHOWN_ITEMS = 200  # items the graph returns: pending first, then the newest decided
DECIDED_DAYS = 30  # decided items the graph keeps showing
# The item Improve's own decide is writing: settle_native leaves it to decide, which writes it and its one event.
_DECIDING: ContextVar[str | None] = ContextVar("improve_deciding", default=None)
FILED_KEY = "improve.filed"  # registry_metadata: each scope's last task, {scope: {task_id, day}}
COMPANY = "company"
PIPELINE = "pipeline"


class Proposal(M.Contract):
    object: Literal["org_rule", "stage_rule", "doc", "setting", "consider"]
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


def _chart(c: Any, seen: set[str]) -> list[dict[str, Any]]:
    """Company, then each shared pipeline with its work stages, each stage's bot, and a quiet Bots group under Company
    for the active bots no stage names. A bot on several stages is one node (one id) listed under each. Only the bots
    in `seen` (the viewer may See them) are nodes."""
    nodes: list[dict[str, Any]] = [{"kind": "company", "id": "", "name": "Company", "parents": []}]
    placed: dict[str, list[str]] = {}
    for p in shared_pipelines(c):
        nodes.append({"kind": "pipeline", "id": p["id"], "name": p["name"], "parents": ["company:"]})
        for s in c.execute(
            "SELECT id, name, owner FROM stages WHERE pipeline_id=? AND kind='work' AND retired_at IS NULL "
            "ORDER BY position, id",
            (p["id"],),
        ):
            nodes.append({"kind": "stage", "id": s["id"], "name": s["name"], "parents": ["pipeline:" + p["id"]]})
            owner = str(s["owner"] or "")
            if owner.startswith("bot:") and owner[4:] in seen:
                placed.setdefault(owner[4:], []).append("stage:" + s["id"])
    bots = [
        b
        for b in c.execute(
            "SELECT id, display_name FROM bots WHERE state NOT IN ('archived','planned') ORDER BY display_name, id"
        )
        if b["id"] in seen
    ]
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
    return H.task_untagged(c, ref[5:])  # the row auth.task_row checks, as the task route reads it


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


def _now_value(c: Any, sa: Any, item: dict[str, Any]) -> Any:
    """What the item's target holds now, for its diff: a rule's text, a doc's body, a setting's value."""
    change, target = item["change"], item["change"].get("target")
    try:
        if item["object"] == "org_rule" and target:
            return org_rules._get(c, target)["text"]
        if item["object"] == "stage_rule" and target:
            rule = stage_rules.get(c, target)
            return _stage_text(rule) if rule and not rule.get("target_id") else None
        if item["object"] == "doc" and target:
            row = c.execute("SELECT substr(body, 1, ?) FROM docs WHERE id=?", (DIFF_CHARS + 1, target)).fetchone()
            return row[0] if row else None
        if item["object"] == "setting" and target and sa is not None:
            return _setting(c, sa, target, change.get("field"))[0]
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


def _cap(value: Any) -> Any:
    """A diff side as the page shows it: text past DIFF_CHARS is cut, with a line that says so."""
    if isinstance(value, str) and len(value) > DIFF_CHARS:
        return value[:DIFF_CHARS] + "\n(cut: longer than this)"
    return value


def item_view(c: Any, auth: Any, who: Any, sa: Any, item: dict[str, Any], memo: dict[str, Any]) -> dict[str, Any]:
    before = _now_value(c, sa, item) if item["status"] == "pending" else item["undo"].get("before")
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
        "decided_by_name": H.actor_name(c, item["decided_by"]) if item["decided_by"] else None,
        "decided_at": item["decided_at"],
    }


def _bot_levels(c: Any, auth: Any, who: Any) -> dict[str, dict[str, Any]]:
    """{bot id: {see, read, ...}} for the viewer, for every active bot (auth.bot_accesses)."""
    ids = [r[0] for r in c.execute("SELECT id FROM bots WHERE state NOT IN ('archived','planned')")]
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


def _visible_rows(c: Any, auth: Any, who: Any, *, pending_only: bool = False) -> tuple[list[dict[str, Any]], Any]:
    levels = _bot_levels(c, auth, who)
    since = H.shift(H.now(), days=-DECIDED_DAYS)
    where = (
        "status='pending'"
        if pending_only
        else ("status='pending' OR (status IN ('applied','undone') AND decided_at>=?)")
    )
    rows = c.execute(
        f"SELECT * FROM improve_items WHERE {where} "
        "ORDER BY status<>'pending', COALESCE(decided_at, created_at) DESC, id LIMIT ?",
        (SHOWN_ITEMS,) if pending_only else (since, SHOWN_ITEMS),
    ).fetchall()
    return [i for i in (_row(r) for r in rows) if _shown(i, levels)], levels


def graph(c: Any, auth: Any, who: Any, sa: Any) -> dict[str, Any]:
    """GET /api/v2/improve: the chart, each node's own pending and applied counts, and the items (pending first). A bot
    the viewer may not See is no node, and an item about a bot they may not Read is left out."""
    auth.domain(who)
    rows, levels = _visible_rows(c, auth, who)
    nodes = _chart(c, {b for b, level in levels.items() if level.get("see")})
    memo: dict[str, Any] = {}
    items = [item_view(c, auth, who, sa, r, memo) for r in rows]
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
    }


def pending_count(c: Any, auth: Any, who: Any) -> int:
    """The side rail's count: the pending items this viewer sees on the page."""
    auth.domain(who)
    return len(_visible_rows(c, auth, who, pending_only=True)[0])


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


def _native_propose(
    c: Any, auth: Any, who: Any, scope: tuple[str, str], p: Proposal
) -> tuple[Any, Any, dict[str, Any]]:
    """Check one proposal against its object and write what is written at once: a rule's suggestion. Returns
    (native_id, before_version, change)."""
    change = {k: v for k, v in p.change.items() if k != "target"}
    if p.op != "add" or p.object in ("setting",) or (p.object == "consider" and p.change.get("kind") != "add_bot"):
        if not p.target:
            raise Problem("validation", f"A {p.object} {p.op} names its target", 422)
        change["target"] = p.target
    if p.object == "org_rule":
        if p.op == "add":
            text = str(change.get("text") or "").strip()
            body = {
                "kind": "internal",
                "text": text,
                "who": change.get("who") or {},
                "if_broken": change.get("if_broken") or "warn",
                "description": change.get("description") or None,
            }
            made = org_rules.add_rule(c, auth, who, body)
            return made["id"], made.get("version", 1), change
        rule = org_rules._get(c, p.target)
        if rule["status"] != "active":
            raise Problem("validation", "Only a rule in force is changed or retired", 422)
        if p.op == "update" and not str(change.get("text") or "").strip():
            raise Problem("validation", "A rule update says its new text", 422)
        return p.target, rule["version"], change
    if p.object == "stage_rule":
        pipeline_id = scope[1] if scope[0] == PIPELINE else ""
        fields = {
            k: v
            for k, v in change.items()
            if k in ("name", "stages", "event", "then", "then_params", "cond", "timer", "jev", "reason")
        }
        if "then_do" in change and "then" not in fields:
            fields["then"] = change["then_do"]
        params = fields.get("then_params")
        if isinstance(params, dict) and "retire" in params:
            # The retirement marker makes accepting the suggestion retire the rule: only a `retire` item carries it.
            raise Problem("validation", "A stage rule is retired by a retire item, not by an update", 422)
        from . import stage_rules_api

        stage_rules_api._stages_ok(c, pipeline_id, fields.get("stages"))  # the native route's stage check
        if p.op == "add" and not fields.get("stages"):
            raise Problem("validation", stage_rules_api.ON_A_STAGE, 422)
        if p.op == "add":
            made = stage_rules.add(c, who.actor, {**fields, "pipeline_id": pipeline_id})
            return made["id"], made.get("revision"), {**change, **fields, "pipeline_id": pipeline_id}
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
        made = (
            stage_rules.edit(c, who.actor, target, fields)
            if p.op == "update"
            else stage_rules.retire(c, who.actor, target, p.why or "Unused")
        )
        return made["id"], rule["revision"], {**change, "pipeline_id": pipeline_id}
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


def propose(c: Any, auth: Any, who: Any, body: Propose) -> dict[str, Any]:
    """The Loop Agent's proposals for the scope of the task it is working. Each item is checked and written on its own:
    one refused item is reported and the rest are kept. A change already proposed, applied or dismissed is skipped."""
    if who.role != "bot" or who.actor != H.bot_actor(H.LOOP_AGENT):
        raise Problem("forbidden", "Only the Loop Agent proposes on Improve", 403)
    task = H.task(c, body.task_id)
    if not task or task["owner_id"] != who.actor or task["status"] != "open":
        raise Problem("not_found", "Propose on an open Improve task of yours", 404)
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
    """A person acting as themselves: never a bot, the Assistant or Agent Ops acting for them (`via`, `task_actor`, a
    run's lease), nor support's app access."""
    return not (
        who.role not in ("owner", "human")
        or getattr(who, "support", None) == "app"
        or getattr(who, "via", "")
        or getattr(who, "task_actor", "")
        or getattr(who, "attempt_id", "")
    )


def _person(who: Any) -> None:
    if not _is_person(who):
        raise Problem("forbidden", "A person decides on Improve, signed in as themselves", 403)


def _as(who: Any) -> Any:
    """The request shape Docs.edit reads its caller from."""
    return SimpleNamespace(state=SimpleNamespace(identity=who))


def _doc_edit(docs: Any, c: Any, who: Any, doc_id: str, **fields: Any) -> dict[str, Any]:
    from .docs import DocEdit

    return docs.edit(_as(who), doc_id, DocEdit(note="Improve", **fields))(c)["doc"]


def _setting(c: Any, sa: Any, bot: str, field: Any) -> tuple[Any, int]:
    from . import start_places

    config = sa._config(c, bot)
    declared = _loads(config["config"], {}) or {}
    value = start_places.bot_limit(declared) if field == "turns_at_once" else declared.get(field)
    return value, config["revision"]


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
        if op == "add":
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
        if op == "add":
            out = stage_rules.accept(c, who.actor, native)
            return native, out.get("revision"), {"before": None}
        rule = stage_rules.get(c, target)
        if not rule or rule.get("retired_at") or rule["revision"] != item["before_version"]:
            raise Problem("conflict", "The rule changed since this was proposed; propose it again", 409)
        stage_rules.accept(c, who.actor, native)
        after = stage_rules.get(c, target) or {}
        return (
            native,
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


def _dismiss_native(c: Any, who: Any, item: dict[str, Any]) -> None:
    """A rule suggestion written at propose time is skipped with the item; one decided on Rules already stays."""
    native = item["native_id"]
    if item["object"] == "org_rule" and item["op"] == "add" and native:
        rule = org_rules._get(c, native)
        if rule["status"] == "suggested":
            org_rules._save(c, native, status="retired", extra={"decided_by": who.actor, "decided_at": H.now()})
            org_rules._event(c, who.actor, "skipped", native, {"via": "improve"})
    if item["object"] == "stage_rule" and native:
        rule = stage_rules.get(c, native)
        if rule and rule["status"] == "suggested" and not rule.get("retired_at"):
            stage_rules.skip(c, who.actor, native)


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
        _dismiss_native(c, who, item)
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


# ----------------------------------------------------------------------------- the daily step's reads


def unused_rules(c: Any, now: str) -> list[dict[str, Any]]:
    """Rules in force at least UNUSED_DAYS with nothing that used them in the last UNUSED_DAYS: no rule check named an
    org rule, no verdict found it broken, no task read its cited file; no stage rule fired. Tico's built-in org rules,
    exact checks (checked without the judge), built-in and system stage rules and a task's own Monitor (target_id) are
    never proposed. A stage rule fired when a `stage_rule.*` event names it or a `monitor.acted` event names it."""
    cutoff = H.shift(now, days=-UNUSED_DAYS)
    used = {
        r[0]
        for r in c.execute(
            "SELECT DISTINCT j.value FROM events e, json_each(e.detail, '$.rules') j WHERE e.action='judge.call' "
            "AND e.created_at>=? AND e.target LIKE 'rule-check@%' AND json_valid(e.detail)",
            (cutoff,),
        )
    }
    used |= {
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
    out = []
    for r in c.execute(
        "SELECT id, text, cite, version FROM org_rules WHERE status='active' AND created_at<? AND suggested_by<>? "
        "AND exact_check IS NULL ORDER BY created_at, id",
        (cutoff, H.TICO_ACTOR),
    ):
        cite = _loads(r["cite"], None) or {}
        if r["id"] in used or (cite.get("file_id") is not None and str(cite["file_id"]) in read_files):
            continue
        out.append(
            {
                "object": "org_rule",
                "id": r["id"],
                "title": r["text"],
                "version": r["version"],
                "pipeline_id": "",
                "file_id": None if cite.get("file_id") is None else str(cite["file_id"]),
            }
        )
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
    if stage_rules.has_table(c):
        for r in c.execute(
            "SELECT id, name, pipeline_id, stages, revision FROM stage_rules WHERE status='active' AND retired_at IS NULL "
            "AND builtin='' AND COALESCE(on_kind,'')<>? AND COALESCE(target_id,'')='' AND created_at<? "
            "ORDER BY created_at, id",
            (stage_rules.SYSTEM, cutoff),
        ):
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


def retire_unused(c: Any, now: str, rules: list[dict[str, Any]] | None = None, read_at: str = "") -> int:
    """The pre-pass: one `retire` proposal per unused rule, in its scope (a stage rule on a private pipeline is left
    out). A rule already proposed, or dismissed once, is skipped by its fingerprint. `rules`: `unused_rules` read before
    this write, outside its lock (it reads a month of the audit), from `read_at`; a rule edited, moved or retired since,
    or used since, is left out, so the scope is checked against the pipeline the rule is on now."""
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
        fp = fingerprint(scope[0], scope[1], rule["object"], "retire", rule["id"], "unused")
        if _known(c, fp):
            continue
        change = {"target": rule["id"], "pipeline_id": rule["pipeline_id"]}
        native = rule["id"]
        if rule["object"] == "stage_rule":
            native = stage_rules.retire(c, H.bot_actor(H.LOOP_AGENT), rule["id"], "Unused")["id"]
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
    ]
    if retired:
        parts.append(f"Tico already proposed retiring {retired} unused rule(s) today; do not repeat them.")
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
    with deps.store.read() as c:
        return graph(c, deps.auth, request.state.identity, _sa(request))


@router.get(
    "/api/v2/improve/count",
    **api_v2(
        "Improve",
        "countImprove",
        "How many Improve items wait for a decision among those the caller sees: the side rail's count, without the chart",
        answers.ImproveCount,
    ),
)
def improve_count(request: Request, deps: Injected):
    with deps.store.read() as c:
        return {"pending": pending_count(c, deps.auth, request.state.identity)}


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
        "Accept, dismiss or undo one Improve item: accept writes through the object's own path, dismiss keeps it from coming back, undo writes the inverse or answers 409 when the target changed",
        answers.ImproveItem,
        responses={"409": {"description": "The item was decided already, or its target changed since"}},
    ),
)
def improve_decide(request: Request, item_id: str, body: Decide, deps: Injected):
    who = request.state.identity
    docs, sa = request.app.state.docs, _sa(request)
    return deps.mutate(request, body, lambda c: decide(c, deps.auth, who, sa, docs, item_id, body))
