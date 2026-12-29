"""Why an item is on someone's list: `GET /api/v2/origins/{ref}` (docs/assistant.md, "Why is this here").

A ref is a task (its id, or its first 8 or more characters) or a message (a bot's question). The answer says
what made it: who filed it, the cause (the automation that opened it, the org rule that asked for it, the parent task it
came from, or the bot that filed it alone), how many items that cause made in the last seven days and how many of them
are still open, and up to three commands that would stop the source. Every command is a `hub` line the caller can run.
A ref the caller cannot read answers 404, as if it did not exist.
"""

import json
import shlex

from fastapi import Request

from . import hubdb as H
from . import api_routing, task_relations, teammate_access, threads, views
from .store import Problem
from .api_contract import api_v2
from .deps import Injected

WINDOW_DAYS = 7
STOPS_MAX = 3


router = api_routing.router()


@router.get(
    "/api/v2/origins/{ref}",
    **api_v2(
        "Needs you",
        "getOrigin",
        "Why a task, bot question or approval is on your list: who made it, its cause (automation, rule, parent task or bot), its siblings in the last seven days and up to three commands that would stop the source; 404 when you cannot read it",
        "Origin",
    ),
)
def origin_show(request: Request, ref: str, deps: Injected):
    """Why this task or message is on the caller's list: its maker, its cause, its siblings in the last
    seven days and the commands that would stop the source."""
    store = deps.store
    auth = deps.auth
    who = request.state.identity
    with store.read_transaction() as c:
        return show(c, auth, who, ref)


def show(c, auth, who, ref):
    kind, item = resolve(c, auth, who, ref)
    known = teammate_access.Known(c, auth.run_viewer(c, who), auth)

    def see(task_id):
        return bool(views._readable_task_ids(c, auth.task_sql(c, who), [task_id]))

    if kind == "task":
        made_by = known.task(item)["requester_id"]
        created, cause = item["created_at"], task_cause(c, who, item, see)
        title = item["title"] or ""
        siblings, stops = siblings_and_stops(c, item, cause)
        task_id = item["id"]
        source_task = item
    else:  # a message: resolve answers one of the two or refuses
        made_by = known.name(item["sender_id"], item["conversation_id"])
        created, title, task_id = item["created_at"], (item["body"] or "")[:80], None
        source_task = H.task(c, H.message_task_id(item)) if H.message_task_id(item) else None
        cause = (
            task_cause(c, who, source_task, see)
            if source_task
            else {"type": "message", "conversation_id": item["conversation_id"]}
        )
        siblings, stops = {"days": WINDOW_DAYS, "made": 0, "open": 0}, stops_for(c, cause, None)
    if cause["type"] == "person":
        cause["person"] = known.task(source_task)["requester_id"]
    return {
        "ref": ref,
        "kind": kind,
        "id": item["id"],
        "title": title,
        "created_at": created,
        "made_by": {"actor": made_by, "name": H.actor_name(c, made_by) if made_by else ""},
        "task": task_id,
        "cause": cause,
        "siblings": siblings,
        "stop": stops[:STOPS_MAX],
    }


def resolve(c, auth, who, ref):
    """(kind, row) for the one thing `ref` names that the caller may read; 404 when none does."""
    if len(ref) >= 8:
        rows = [
            dict(r)
            for r in c.execute(f"SELECT * FROM {H.TASKS} tasks WHERE id=? OR id LIKE ? LIMIT 2", (ref, ref + "%"))
        ]
        if len(rows) == 1:
            visible = auth.task_sql(c, who)
            if views._readable_task_ids(c, visible, [rows[0]["id"]]):
                return "task", rows[0]
    message = H.message(c, ref)
    if message and threads.message_readable(c, threads.viewer(auth, who), message):
        return "message", message
    raise Problem("not_found", f"no task or message {ref} that you can read", 404)


def notice_refs(c, task):
    """The refs of the notice that told the task's owner about it (the first one that names an automation or a rule)."""
    if not task.get("conversation_id"):
        return {}
    for row in c.execute(
        "SELECT refs FROM messages WHERE conversation_id=? AND refs LIKE '%\"task\"%' ORDER BY created_at LIMIT 200",
        (task["conversation_id"],),
    ):
        refs = json.loads(row["refs"] or "{}") if row["refs"] else {}
        if isinstance(refs, dict) and refs.get("task") == task["id"] and ("automation" in refs or "rule" in refs):
            return refs
    return {}


def task_cause(c, who, task, see):
    """What made the task: an automation's run (its routine's marker, or the notice that opened it), an org rule, the
    parent task it was filed under, or a bot's own filing. `see(task_id)` says whether the caller may read a task; a parent
    the caller cannot read is named without its title or id."""
    refs = notice_refs(c, task)
    occurrence = (task.get("occurrence") or "").split(":", 1)[0]
    automation = occurrence or refs.get("automation")
    if automation:
        from . import automations

        if not automations.may_reference(c, who, automation):
            return {"type": "automation", "name": "an automation"}
        found = automation_info(c, automation)
        return {"type": "automation", **found, "run": refs.get("automation_run")}
    if refs.get("rule"):
        rule = c.execute("SELECT text, version FROM org_rules WHERE id=?", (refs["rule"],)).fetchone()
        return {
            "type": "rule",
            "id": refs["rule"],
            "text": (rule["text"] if rule else "")[:200],
            "version": rule["version"] if rule else 1,
        }
    parent = task_relations.parent_of(c, task["id"])
    if parent:
        if not see(parent):
            return {"type": "parent_task", "id": None, "title": "a task you can no longer see"}
        return {"type": "parent_task", "id": parent, "title": ((H.task(c, parent) or {}).get("title") or "")[:80]}
    if H.is_bot(task.get("requester_id")):
        return {"type": "bot", "bot": task["requester_id"]}
    return {"type": "person", "person": task.get("requester_id")}


def automation_info(c, aid):
    row = c.execute("SELECT name, trigger_type, enabled, flow FROM automations WHERE id=?", (aid,)).fetchone()
    if not row:
        return {"id": aid, "name": "", "trigger": None, "enabled": None}
    trigger = (json.loads(row["flow"] or "{}") or {}).get("trigger") or {}
    keep = {k: trigger[k] for k in ("type", "cron", "every", "tz", "event") if k in trigger}
    return {
        "id": aid,
        "name": row["name"],
        "trigger": keep or {"type": row["trigger_type"]},
        "enabled": bool(row["enabled"]),
    }


def siblings_and_stops(c, task, cause):
    """(siblings, stops) for a task: the same cause's items made in the window, how many of them are open, and stops."""
    since = H.shift(H.now(), days=-WINDOW_DAYS)
    if cause["type"] in ("automation", "rule"):
        made = set()
        key = "automation" if cause["type"] == "automation" else "rule"
        if not cause.get("id"):
            return {"days": WINDOW_DAYS, "made": 0, "open": 0}, []
        # An automation's seek messages_refs_automation; a LIKE on refs read every message in the window. A rule's
        # still read them that way: nearly every message to a bot names the rule that judged it (rules.stamp), so an
        # index on it would cover the whole table.
        if key == "automation":
            sql = (
                "SELECT refs FROM messages WHERE json_extract(refs,'$.automation')=? AND created_at>=? "
                "ORDER BY created_at LIMIT 5000"
            )
            args = (cause["id"], since)
        else:
            sql = "SELECT refs FROM messages WHERE created_at>=? AND refs LIKE ? ORDER BY created_at LIMIT 5000"
            args = (since, f'%"{key}": "{cause["id"]}"%')
        for row in c.execute(sql, args):
            refs = json.loads(row["refs"] or "{}") if row["refs"] else {}
            # A list task ref (sent by a bot, or copied from one) names its first task, as in hubdb._task_ref.
            tid = H._task_ref(refs.get("task")) if isinstance(refs, dict) else None
            if isinstance(refs, dict) and refs.get(key) == cause["id"] and tid:
                made.add(tid)
    elif cause["type"] == "parent_task":
        kids = task_relations.child_ids(c, cause["id"]) if cause.get("id") else []
        made = {
            r["id"]
            for part in H.chunks(kids)
            for r in c.execute(
                f"SELECT id FROM tasks WHERE id IN ({','.join('?' * len(part))}) AND created_at>=?", (*part, since)
            )
        }
    else:
        made = {
            r["id"]
            for r in c.execute(
                "SELECT id FROM tasks WHERE requester_id=? AND title=? AND created_at>=?",
                (task["requester_id"], task["title"], since),
            )
        }
    open_now = 0
    for part in H.chunks(sorted(made)):
        marks = ",".join("?" * len(part))
        open_now += c.execute(f"SELECT COUNT(*) FROM tasks WHERE id IN ({marks}) AND status='open'", part).fetchone()[0]
    siblings = {"days": WINDOW_DAYS, "made": len(made), "open": open_now}
    return siblings, stops_for(c, cause, task)


def stops_for(c, cause, task):
    """Up to three `hub` lines that stop the source: each `{how, command, note}`, and every command parses with clients/hubcli."""
    kind = cause.get("type")
    if kind == "automation" and cause.get("id"):
        return [
            {
                "how": "Turn the automation off",
                "command": f"tico automation update {cause['id']} --disable",
                "note": "its runs stop; `--enable` turns it back on",
            },
            {
                "how": "Change what it does",
                "command": f"tico automation update {cause['id']} --file -",
                "note": "a JSON object with the fields to change, on stdin; a change to its steps is a new version",
            },
        ]
    if kind == "rule" and cause.get("id"):
        return [
            {
                "how": "Retire the rule",
                "command": f"tico rules retire {cause['id']} --version {cause.get('version', 1)}",
                "note": "its due dates come back",
            }
        ]
    if kind == "bot" and cause.get("bot"):
        slug = (H.bot(c, H.actor_id(cause["bot"])) or {}).get("slug") or H.actor_id(cause["bot"])
        title = (task or {}).get("title") or "its work"
        return [
            {"how": "Pause the bot until its source is fixed", "command": f"tico bot pause {shlex.quote(slug)}"},
            {
                "how": "Have Agent Ops fix the bot's source",
                "command": "tico task create --owner botops --title "
                + shlex.quote(f"Stop {slug} filing: {title[:60]}"),
                "note": "Agent Ops reads the cause and files the fix in the bot's code",
            },
        ]
    if kind == "parent_task" and cause.get("id"):
        return [
            {
                "how": "Close the parent task",
                "command": f"tico task close {cause['id']}",
                "note": "its open children stay as they are",
            }
        ]
    return []
