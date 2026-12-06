"""Improve (backend/improve.py, docs/improve.md): `tico improve`. clients/commands/__init__.py says how the table is put
together.

The Loop Agent proposes up to five changes for the scope of its open Improve task; a person reads the chart and
accepts, dismisses or undoes each item."""

from clients.cli_spec import Arg, Command, Group
from clients.commands._registry import tool
from clients.commands._requester import BOTS, NOT_ASSISTANT, PEOPLE
from clients.commands._schemas import _key, _s
from clients.commands._shared import json_file

ITEM = {
    "type": "object",
    "properties": {
        "object": {"type": "string", "enum": ["org_rule", "stage_rule", "doc", "setting", "consider"]},
        "op": {"type": "string", "enum": ["add", "update", "retire"]},
        "title": _s("One short line a person reads on the chart", maxLength=200),
        "why": _s("One or two sentences that point at the digest", maxLength=1000),
        "source_refs": {
            "type": "array",
            "items": _s("A shared task from the digest, task:<id>"),
            "maxItems": 10,
        },
        "target": _s("The rule, doc or bot id an update or retire changes, copied from the digest"),
        "change": {
            "type": "object",
            "description": "What to write: an org_rule add has text; a stage_rule add has name, stages, event and then; "
            "a doc add has title and body, an update has body; a setting has field and value; a consider has kind "
            "(add_bot, retire_bot or edit_wiring) and detail",
        },
    },
    "required": ["object", "op", "title"],
}

# Only a bot's own run proposes (the server takes only the Loop Agent's); a person decides, never the Assistant alone.
AUDIENCE = {"tico_improve_propose": BOTS, "tico_improve_decide": PEOPLE, "tico_improve_show": NOT_ASSISTANT}


@tool(
    "tico_improve_show",
    "Improve: the company's org chart (Company, its shared pipelines, their stages and bots) with each node's pending "
    "and applied changes, and the items with why, sources and diff. A source you may not read is only its ref.",
    {},
)
def improve_show(api, args):
    return api.get("improve")


@tool(
    "tico_improve_propose",
    "The Loop Agent's proposals for the scope of its open Improve task: 0 to 5 items, each one change to an org rule, a "
    "stage rule, a doc, a bot setting, or a consider (add, retire or rewire a bot). Never propose a dismissed title "
    "again. Each item is checked on its own; a refused one comes back with its reason.",
    {
        "task_id": _s("Your open Improve task"),
        "items": {"type": "array", "items": ITEM, "maxItems": 5, "description": "The proposals, at most five"},
    },
    required=["task_id"],
    writes=True,
)
def improve_propose(api, args):
    return api.call("POST", "improve", {"task_id": args["task_id"], "items": args.get("items") or []}, _key(args))


@tool(
    "tico_improve_decide",
    "Accept, dismiss or undo one Improve item. Accept writes through the object's own path; dismiss keeps it from "
    "coming back; undo writes the inverse, or says the target changed since (409). A person only.",
    {
        "item_id": _s("The item's id (imp_...)"),
        "do": {"type": "string", "enum": ["accept", "dismiss", "undo"], "description": "What to do with it"},
    },
    required=["item_id", "do"],
    writes=True,
)
def improve_decide(api, args):
    return api.call("POST", f"improve/items/{args['item_id']}", {"do": args["do"]}, _key(args))


CLI = (
    Group("improve", "Improve: the changes proposed for the company and each shared pipeline"),
    Command("improve show", "the chart, its pending and applied changes, and each item", example="tico improve show"),
    Command(
        "improve propose",
        "the Loop Agent's proposals for its open Improve task, from a JSON file of up to five items",
        args=(
            Arg("task_id", "--task", metavar="ID"),
            Arg("items", "--file", action="store", type=json_file, metavar="FILE"),
        ),
        example="tico improve propose --task 01J... --file items.json",
    ),
    Command(
        "improve decide",
        "accept, dismiss or undo one item (a person)",
        args=(Arg("item_id", positional=True), Arg("do", positional=True)),
        example="tico improve decide imp_01J... accept",
    ),
)
