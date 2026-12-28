"""Pool commands and their MCP tools."""

import argparse
from urllib.parse import quote

from clients.cli_spec import Arg, Command, Group
from clients.commands._registry import tool
from clients.commands._requester import _as_person
from clients.commands._schemas import _key, _s

POOL = {"pool": _s("Pool id or slug")}
MEMBER = {**POOL, "computer": _s("Computer label or id")}


def path(args):
    return "pools/" + quote(args["pool"], safe="")


@tool(
    "tico_pool_list",
    "List Pools with bot and computer counts.",
    {"offset": {"type": "integer", "minimum": 0, "description": "Next offset from the previous page"}},
)
def pool_list(api, args):
    return _as_person(api).get("pools", offset=args.get("offset", 0))


@tool(
    "tico_pool_show",
    "Show a Pool, its computers, assigned bots and how busy the last week was.",
    POOL,
    required=("pool",),
)
def pool_show(api, args):
    return _as_person(api).get(path(args))


@tool(
    "tico_pool_create",
    "Create a Pool as an owner or admin.",
    {"name": _s("Pool name")},
    required=("name",),
    writes=True,
)
def pool_create(api, args):
    return _as_person(api).post("pools", {"name": args["name"]}, key=_key(args))


SETTINGS = {
    "name": _s("New Pool name"),
    "tico_machines": {**_s("Tico machine scaling mode"), "enum": ["off", "auto", "fixed"]},
    "count": {"type": "integer", "minimum": 0, "maximum": 8, "description": "Fixed Tico machine count"},
    "min": {"type": "integer", "minimum": 0, "maximum": 8, "description": "Minimum automatic Tico machine count"},
    "size": _s("Tico machine size"),
    "always_on": {"type": "boolean", "description": "Keep Tico machines running when idle"},
    "pause_minutes": {"type": "integer", "minimum": 5, "maximum": 1440, "description": "Idle minutes before pausing"},
    "grow_storage": {"type": "boolean", "description": "Grow storage when nearly full"},
    "burst": {"type": "boolean", "description": "Allow overflow machines"},
    "guidance": _s("Where agents should run, in plain English; empty clears it"),
}
FIELDS = {
    "tico_machines": "tico_machines_mode",
    "count": "tico_machines_count",
    "min": "tico_machines_min",
    "size": "tico_machines_size",
    "burst": "burst_enabled",
}


@tool(
    "tico_pool_set", "Change Pool settings as an owner or admin.", {**POOL, **SETTINGS}, required=("pool",), writes=True
)
def pool_set(api, args):
    body = {FIELDS.get(k, k): args[k] for k in SETTINGS if args.get(k) is not None}
    if not body:
        raise ValueError("Choose a Pool setting to change")
    return _as_person(api).patch(path(args), body, key=_key(args))


@tool("tico_pool_delete", "Delete an empty, non-default Pool.", POOL, required=("pool",), writes=True)
def pool_delete(api, args):
    return _as_person(api).call("DELETE", path(args), None, key=_key(args))


@tool("tico_pool_add", "Add an enrolled computer to a Pool.", MEMBER, required=("pool", "computer"), writes=True)
def pool_add(api, args):
    return _as_person(api).post(path(args) + "/members", {"runner_id": args["computer"]}, key=_key(args))


@tool(
    "tico_pool_remove",
    "Drain or remove a computer without unenrolling it.",
    MEMBER,
    required=("pool", "computer"),
    writes=True,
)
def pool_remove(api, args):
    return _as_person(api).call(
        "DELETE", path(args) + "/members/" + quote(args["computer"], safe=""), None, key=_key(args)
    )


CLI = (
    Group("pool", "manage Pools of computers"),
    Command("pool list", "list Pools", example="tico pool list"),
    Command("pool show", "show a Pool", example="tico pool show dev"),
    Command("pool create", "create a Pool", example="tico pool create Dev"),
    Command(
        "pool set",
        "change Pool settings",
        args=tuple(
            Arg(k, action=argparse.BooleanOptionalAction, default=None) for k in ("always_on", "grow_storage", "burst")
        ),
        example="tico pool set dev --tico-machines auto --min 0",
    ),
    Command("pool delete", "delete an empty Pool", example="tico pool delete dev"),
    Command("pool add", "add a computer", example="tico pool add dev studio"),
    Command("pool remove", "drain or remove a computer", example="tico pool remove dev studio"),
)
