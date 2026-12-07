# pyright: strict
"""Setup's "What tools do you use?" step (docs/onboarding.md): in the app's first run, after Email, the owner names the
tools the company uses, names only. Nothing here connects anything or asks for a key or a sign-in.

The card offers a fixed list (`CHOICES`: team chat, tasks, CRM and a few starters) and an Other name. Done saves the
picks on the setup record as `tools.named` ([{id, name, row}], at most NAMED_MAX, each name at most NAME_MAX
characters); Skip saves none. Tico's own Tasks pick and None save nothing: Tico tasks are already the record. A name
the key detector (backend/task_text_keys.py) reads as a key is refused with 422 `looks_like_key`, "Names only, no keys",
and nothing is saved; the value is never repeated.

Finishing setup (`finish`, from Onboarding.complete) makes, once each:
- a "Connect <tool>" task for each named tool not connected yet, owned and asked by the owner. It is only theirs, so it
  is not in Needs you. Its line links to the tool's Tools entry.
- one company rule when the Tasks pick is Linear, Jira or Asana (`TASKS_RULE`): Tico tasks stay the record, agents work
  in that tool through its connector, and nothing syncs between them. No sync job exists.
What was made is kept on the record (`made`: pick id -> task id; `rule`), so a second finish or a reload makes nothing
twice.

Until a named tool is connected, Tools lists it under "Named in setup" (`index_rows`, kind `named`, the owner only) as
Not connected. A pick is connected (`connected`) when an API tool of its vendor (tool_services.vendor_of) reads Working or
Works (limited), or, for Slack, when Slack's app is connected. After each check of an API tool (`checked`, from
api_tools.check_tool) a Connect task whose tool now reads connected is done by itself, and the row leaves Tools.
"""

import json
import logging
from typing import Any

from . import hubdb
from . import store as _store
from . import tool_services as _tool_services

H: Any = hubdb
Problem: Any = _store.Problem
TS: Any = _tool_services

log = logging.getLogger(__name__)

# The card's rows and their tools (id, name). None is no pick.
CHOICES: dict[str, tuple[tuple[str, str], ...]] = {
    "chat": (("slack", "Slack"), ("teams", "Microsoft Teams")),
    "tasks": (("tico", "Tico"), ("linear", "Linear"), ("jira", "Jira"), ("asana", "Asana")),
    "crm": (("hubspot", "HubSpot"), ("pipedrive", "Pipedrive"), ("attio", "Attio")),
    "also": (("google-calendar", "Google Calendar"), ("google-drive", "Google Drive"), ("notion", "Notion")),
}
ROWS = (*CHOICES, "other")
NAMED_MAX = 12
NAME_MAX = 40
# Tico's own tasks: the record already, nothing to connect.
OWN = frozenset({"tico"})
# A Tasks pick that is not Tico: the team tracks work there, and agents work in it through its connector.
OUTSIDE_TASKS = frozenset({"linear", "jira", "asana"})
TASKS_RULE = (
    "We track work in {tool}. Tico tasks stay the record; agents work in {tool} through its connector. "
    "Nothing syncs between them."
)
KEY_REFUSED = "Names only, no keys"
NOT_CONNECTED = {"tone": "idle", "text": "Not connected"}
FIXED = ("Working", "Works (limited)")
EVENT = "setup.tools_named"


def held(record: dict[str, Any]) -> dict[str, Any]:
    """The step's part of a stored setup record, with every field present."""
    tools: Any = record.get("tools")
    tools = tools if isinstance(tools, dict) else {}
    named: Any = tools.get("named")
    made: Any = tools.get("made")
    return {
        "named": [dict(x) for x in named if isinstance(x, dict)] if isinstance(named, list) else [],
        "answered": str(tools.get("answered") or ""),
        "made": {str(k): str(v) for k, v in made.items()} if isinstance(made, dict) else {},
        "rule": str(tools.get("rule") or ""),
    }


def shown(record: dict[str, Any]) -> dict[str, Any]:
    """What GET /api/v2/setup answers of the step: the names and whether it was answered, never what it made."""
    tools = held(record)
    return {"named": tools["named"], "answered": tools["answered"]}


def _known(row: str, pick: str) -> str | None:
    return next((name for id_, name in CHOICES.get(row, ()) if id_ == pick), None)


def clean(named: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The picks as stored: each a known tool on its own row, or an Other name with an id made from it; Tico's own and
    repeats dropped. A name that reads as a key is refused whole."""
    from . import task_text_keys

    if len(named) > NAMED_MAX:
        raise Problem("validation", f"At most {NAMED_MAX} tools", 422)
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in named:
        row, pick, name = (
            str(item.get("row") or ""),
            str(item.get("id") or ""),
            " ".join(str(item.get("name") or "").split()),
        )
        if task_text_keys.found(name) or task_text_keys.found(pick):
            raise Problem("looks_like_key", KEY_REFUSED, 422)
        if row not in ROWS or not name or len(name) > NAME_MAX:
            raise Problem(
                "validation", f"A tool is a name of at most {NAME_MAX} characters on one of the card's rows", 422
            )
        if row == "other":
            pick = TS.slug(name)[:NAME_MAX]
            if not pick:
                raise Problem("validation", "A tool's name has a letter or a digit", 422)
        else:
            known = _known(row, pick)
            if known is None:
                raise Problem("validation", f"{pick or name} is not on the {row} row", 422)
            name = known
        if pick in OWN or pick in seen:
            continue
        seen.add(pick)
        out.append({"id": pick, "name": name, "row": row})
    return out


def save(record: dict[str, Any], named: list[dict[str, Any]], skip: bool) -> dict[str, Any]:
    """The record with the step answered: Done with `named`, or Skip. Once setup is complete it changes nothing."""
    tools = held(record)
    if record.get("completed"):
        return record
    picks = [] if skip else clean(named)
    return {**record, "tools": {**tools, "named": picks, "answered": "skipped" if skip else "done"}}


def _vendor(pick: str) -> str:
    return str(TS.vendor_of(pick) or pick)


def _tool_vendor(tool: Any) -> str:
    from . import api_tools

    host = tool["base_url"] or api_tools._field(tool, "mcp_url") or ""  # pyright: ignore[reportPrivateUsage] - api_tools' own optional-column read
    return str(TS.vendor_of(tool["service"], tool["name"], host=host) or "")


def _working(c: Any, tool: Any) -> bool:
    from . import api_tools

    return api_tools.state_of(c, tool)["text"] in FIXED


def connected(c: Any, pick: str) -> bool:
    """Whether a named tool is connected: an API tool of its vendor reads Working or Works (limited), or, for Slack,
    Slack's app is connected."""
    vendor = _vendor(pick)
    if vendor == "slack":
        from . import channel_hooks

        try:
            if channel_hooks.slack().status(c)["state"] == "connected":
                return True
        except LookupError:  # Slack's module is not registered (a test's bare store)
            pass
    for tool in c.execute("SELECT * FROM tools WHERE kind='api'").fetchall():
        if _tool_vendor(tool) == vendor and _working(c, tool):
            return True
    return False


def _href(pick: str) -> str:
    return "/library/tools?tool=named%3A" + pick


def _task_body(name: str, pick: str) -> str:
    return (
        f"You named {name} in setup. Connect it on Tools so agents can use it: {_href(pick)}. "
        "This task is done by itself once it is connected."
    )


def finish(c: Any, auth: Any, who: Any, record: dict[str, Any]) -> dict[str, Any]:
    """At setup's finish: a Connect task for each named tool not connected yet and, for a Tasks tool other than Tico,
    the rule. Each is made once (`made`, `rule` on the record). Returns the record with them."""
    tools = held(record)
    if tools["answered"] != "done" or not tools["named"]:
        return record
    owner = auth.owner_id(c)
    if not owner:
        return record
    actor = "human:" + owner
    made = dict(tools["made"])
    for pick in tools["named"]:
        if pick["id"] in made or connected(c, pick["id"]):
            continue
        task = H.task_create(
            c, actor, "Connect " + pick["name"], _task_body(pick["name"], pick["id"]), actor, lint=False
        )
        made[pick["id"]] = task["id"]
    rule = tools["rule"]
    outside = next((p for p in tools["named"] if p["row"] == "tasks" and p["id"] in OUTSIDE_TASKS), None)
    if outside and not rule:
        rule = _rule(c, auth, who, outside["name"])
    if made != tools["made"] or rule != tools["rule"]:
        H.event(c, who.actor, EVENT, "", {"tasks": sorted(made), "rule": bool(rule)})
    return {**record, "tools": {**tools, "made": made, "rule": rule}}


def _rule(c: Any, auth: Any, who: Any, name: str) -> str:
    """The Tasks-tool rule, active, for every bot: the owner adds it, so it needs no OK."""
    from . import org_rules

    text = TASKS_RULE.format(tool=name)
    found = c.execute("SELECT id FROM org_rules WHERE text=? AND status='active'", (text,)).fetchone()
    if found:
        return str(found["id"])
    added = org_rules.add_rule(
        c, auth, who, {"kind": "internal", "text": text, "who": {"all_bots": True}, "if_broken": "warn"}
    )
    return str(added["id"])


def _stored(c: Any) -> dict[str, Any]:
    from . import onboarding

    row = c.execute("SELECT value FROM registry_metadata WHERE key=?", (onboarding.KEY,)).fetchone()
    try:
        found: Any = json.loads(row[0]) if row else {}
    except ValueError:
        return {}
    return found if isinstance(found, dict) else {}


def index_rows(c: Any, who: Any) -> list[dict[str, Any]]:
    """Tools' "Named in setup" rows: each named tool not connected yet, for the owner alone."""
    if who.role != "owner" or getattr(who, "support", False):
        return []
    from . import api_tools

    out: list[dict[str, Any]] = []
    for pick in held(_stored(c))["named"]:
        if connected(c, pick["id"]):
            continue
        out.append(
            api_tools._index_row(  # pyright: ignore[reportPrivateUsage] - Tools' own row shape
                "named:" + pick["id"],
                "named",
                pick["name"],
                NOT_CONNECTED,
                "#/tools/named:" + pick["id"],
                way="Named in setup",
                needs_you=False,
                service=pick["id"],
                vendor=_vendor(pick["id"]),
            )
        )
    return out


def settle(c: Any, tool: Any) -> list[str]:
    """After a check of `tool`: each open Connect task whose named tool it now connects is done. Returns their ids."""
    if not _working(c, tool):
        return []
    vendor = _tool_vendor(tool)
    tools = held(_stored(c))
    done: list[str] = []
    for pick in tools["named"]:
        task_id = tools["made"].get(pick["id"])
        if not task_id or _vendor(pick["id"]) != vendor:
            continue
        task = H.task(c, task_id)
        if not task or task["status"] in ("done", "closed"):
            continue
        H.task_done(c, H.TICO_ACTOR, task_id, f"{pick['name']} is connected: its check passed.")
        done.append(task_id)
    return done


def checked(store: Any, tool_id: str) -> list[str]:
    """After a check wrote its rows (api_tools.check_tool). Never fails the check."""
    try:
        with store.transaction() as c:
            tool = c.execute("SELECT * FROM tools WHERE id=?", (tool_id,)).fetchone()
            return settle(c, tool) if tool else []
    except Exception:  # the check stands either way
        log.exception("setup tools: settling Connect tasks after a check failed")
        return []
