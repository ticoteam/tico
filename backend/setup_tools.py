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
Not connected. A pick is connected (`connected`) when an API tool of that tool (`_same`: its vendor, and for one product
of a vendor with several, such as Google Calendar, that product) reads Working or Works (limited), or, for Slack, when
Slack's app is connected. After each check of an API tool (`checked`, from the two places that write a check's rows,
api_tools._record_checks and mcp_connect.check) and when Slack's app connects (slack_app.report), a Connect task whose
tool now reads connected is done by itself, and the row leaves Tools.

A company a setup file made before files were retired (`completed` with `live_owed`) still answers the step in its
first run: the answer is saved and the owner's finish makes its tasks and rule, without laying the company out again.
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


def _card(slug: str) -> tuple[str, str] | None:
    """The card tool an Other name names, by its id or its name: (id, name)."""
    for tools in CHOICES.values():
        for id_, name in tools:
            if slug in (id_, TS.slug(name)):
                return id_, name
    return None


def refuse_keys(named: list[dict[str, Any]]) -> None:
    """A name that reads as a key is refused as one, however long it is and however many names came with it: so before
    `clean`'s limits, and before the write starts, since it reads up to a whole request."""
    from . import task_text_keys

    if any(task_text_keys.any_in(" ".join(str(item.get(f) or "").split())) for item in named for f in ("name", "id")):
        raise Problem("looks_like_key", KEY_REFUSED, 422)


def clean(named: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The picks as stored: each a known tool on its own row, or an Other name with an id made from it; Tico's own and
    repeats dropped. A name that reads as a key is refused whole (`refuse_keys`, here on names within the limits)."""
    if len(named) > NAMED_MAX:
        raise Problem("validation", f"At most {NAMED_MAX} tools", 422)
    out: dict[str, dict[str, Any]] = {}
    for item in named:
        row, pick, name = (
            str(item.get("row") or ""),
            str(item.get("id") or ""),
            " ".join(str(item.get("name") or "").split()),
        )
        if row not in ROWS or not name or len(name) > NAME_MAX:
            raise Problem(
                "validation", f"A tool is a name of at most {NAME_MAX} characters on one of the card's rows", 422
            )
        refuse_keys([item])
        if row == "other":
            pick = TS.slug(name)[:NAME_MAX]
            if not pick:
                raise Problem("validation", "A tool's name has a letter or a digit", 422)
            # A card tool typed as Other ("Microsoft Teams", "linear") is that tool: one pick, one Connect task.
            card = _card(pick)
            if card:
                pick, name = card
        else:
            known = _known(row, pick)
            if known is None:
                raise Problem("validation", f"{pick or name} is not on the {row} row", 422)
            name = known
        if pick in OWN or (pick in out and (out[pick]["row"] != "other" or row == "other")):
            continue
        # The card's row wins over Other for one tool, whatever the order: a Tasks pick of Linear keeps its rule.
        out[pick] = {"id": pick, "name": name, "row": row}
    return list(out.values())


def save(record: dict[str, Any], named: list[dict[str, Any]], skip: bool) -> dict[str, Any]:
    """The record with the step answered: Done with `named`, or Skip. Once setup is complete it changes nothing, but for
    a setup file's company whose owner has not finished their first run (`live_owed`)."""
    tools = held(record)
    if record.get("completed") and not record.get("live_owed"):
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
    """Whether its check passed: Working or Works (limited), a key's coming expiry aside (that warning stays on its
    own Tools row; it does not keep a Connect task open). An expired key is never connected."""
    from . import api_tools

    today = api_tools._today()  # pyright: ignore[reportPrivateUsage] - api_tools' own clock
    keys: list[dict[str, Any]] = []
    for k in api_tools._keys(c, tool["id"]):  # pyright: ignore[reportPrivateUsage] - api_tools' own key read
        left = api_tools._days_left(k["expires_on"], today)  # pyright: ignore[reportPrivateUsage] - api_tools' own expiry read
        # A key that expires soon still connects; one already expired does not (its row reads Key expired).
        keys.append({**dict(k), "expires_on": None} if left is not None and left >= 0 else dict(k))
    return api_tools.state_of(c, tool, keys=keys)["text"] in FIXED


def _words(text: str) -> set[str]:
    return set(TS.slug(text).split("-")) if text else set()


def _same(pick: str, tool: Any) -> bool:
    """Whether `tool` is the named tool: by its own name or service ("Shopify Plus" is the Other pick shopify-plus), or
    of its vendor and, where the pick is one product of a vendor with several (Google Calendar, Google Drive), naming
    that product in its service or name ("Google Workspace Calendar"). A Drive tool never connects Calendar."""
    service, name = str(tool["service"] or ""), str(tool["name"] or "")
    if pick in {TS.slug(service) if service else "", TS.slug(name) if name else ""}:
        return True
    vendor = _vendor(pick)
    if _tool_vendor(tool) != vendor:
        return False
    if vendor == pick:
        return True
    product = set(pick.removeprefix(vendor + "-").split("-"))
    return product <= _words(service) or product <= _words(name)


def connected(c: Any, pick: str) -> bool:
    """Whether a named tool is connected: an API tool of that tool (`_same`) reads Working or Works (limited), or, for
    Slack, Slack's app is connected."""
    if _vendor(pick) == "slack":
        from . import channel_hooks

        try:
            if channel_hooks.slack().status(c)["state"] == "connected":
                return True
        except LookupError:  # Slack's module is not registered (a test's bare store)
            pass
    for tool in c.execute("SELECT * FROM tools WHERE kind='api'").fetchall():
        if _same(pick, tool) and _working(c, tool):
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


def settle(c: Any) -> list[str]:
    """Each open Connect task whose named tool now reads connected is done. Returns their ids."""
    tools = held(_stored(c))
    done: list[str] = []
    for pick in tools["named"]:
        task_id = tools["made"].get(pick["id"])
        if not task_id:
            continue
        task = H.task(c, task_id)
        if not task or task["status"] in ("done", "closed") or not connected(c, pick["id"]):
            continue
        # One refusal (a task in a side stage) undoes that task alone; the others still end.
        if H.attempt(c, H.task_done, H.TICO_ACTOR, task_id, f"{pick['name']} is connected.") is not None:
            done.append(task_id)
    return done


def checked(store: Any, tool_id: str = "") -> list[str]:
    """After a check wrote its rows (api_tools._record_checks, mcp_connect.check), or Slack's app connected (`tool_id`
    empty). Never fails the caller."""
    try:
        with store.transaction() as c:
            if tool_id:
                tool = c.execute("SELECT * FROM tools WHERE id=?", (tool_id,)).fetchone()
                if not tool or not _working(c, tool):
                    return []
            return settle(c)
    except Exception:  # the check or the connection stands either way
        log.exception("setup tools: settling Connect tasks failed")
        return []
