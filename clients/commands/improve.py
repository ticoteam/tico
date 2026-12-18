"""Improve (backend/improve.py, docs/improve.md): `tico improve`. clients/commands/__init__.py says how the table is put
together.

The Loop Agent proposes up to five changes for the scope of its open Improve task into a hidden pool; once a week it
turns the pool into at most three briefs, each asked of one person as an OK. A person approves a brief in Needs you, and
dismisses or undoes an item on Improve."""

from clients.cli_spec import Arg, Command, Group
from clients.commands._registry import tool
from clients.commands._requester import BOTS, PEOPLE
from clients.commands._schemas import _key, _s
from clients.commands._shared import json_file

ITEM = {
    "type": "object",
    "properties": {
        "object": {"type": "string", "enum": ["org_rule", "stage_rule", "doc", "setting", "consider", "task"]},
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
            "(add_bot, retire_bot or edit_wiring) and detail; a task (add only) has title and body, and may name a "
            "shared pipeline and an owner (Agent Ops when none)",
        },
    },
    "required": ["object", "op", "title"],
}

# Only a bot's own run proposes (the server takes only the Loop Agent's); a person decides, never the Assistant alone.
AUDIENCE = {
    "tico_improve_propose": BOTS,
    "tico_improve_brief": BOTS,
    "tico_improve_decline": BOTS,
    "tico_improve_decide": PEOPLE,
    "tico_improve_ask_to": PEOPLE,
}

BRIEF = {
    "type": "object",
    "properties": {
        "title": _s("The brief's title, the one line the person reads in Needs you", maxLength=200),
        "problem": _s("What keeps going wrong, in plain words", maxLength=600),
        "proposal": _s("What the changes do about it, in plain words", maxLength=1000),
        "item_ids": {
            "type": "array",
            "items": _s("A pool item's id (imp_...)"),
            "minItems": 1,
            "maxItems": 50,
            "description": "The pool items this brief makes when approved",
        },
    },
    "required": ["title", "problem", "proposal", "item_ids"],
}
DROP = {
    "type": "object",
    "properties": {"id": _s("A pool item's id (imp_...)"), "reason": _s("Why: stale or a duplicate", maxLength=300)},
    "required": ["id", "reason"],
}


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
    "Dismiss or undo one Improve item. Dismiss keeps it from coming back; undo writes the inverse, or says the target "
    "changed since (409). An item is accepted only by approving the brief that carries it. A person only.",
    {
        "item_id": _s("The item's id (imp_...)"),
        "do": {"type": "string", "enum": ["dismiss", "undo"], "description": "What to do with it"},
    },
    required=["item_id", "do"],
    writes=True,
)
def improve_decide(api, args):
    return api.call("POST", f"improve/items/{args['item_id']}", {"do": args["do"]}, _key(args))


@tool(
    "tico_improve_brief",
    "The Loop Agent's answer to its weekly Improve editor task: at most 3 briefs (problem, proposal and the pool items "
    "each makes), each asked of one person as an OK, and the pool items to drop as stale or duplicate. From a brief's "
    "own task after a send back: that one brief, revised. Items must wait in the pool and be in no asked brief.",
    {
        "task_id": _s("Your open editor task, or the brief's own task"),
        "briefs": {"type": "array", "items": BRIEF, "maxItems": 3, "description": "The briefs, at most three"},
        "drop": {"type": "array", "items": DROP, "description": "Pool items to dismiss, with why"},
    },
    required=["task_id"],
    writes=True,
)
def improve_brief(api, args):
    body = {"task_id": args["task_id"], "briefs": args.get("briefs") or [], "drop": args.get("drop") or []}
    return api.call("POST", "improve/briefs", body, _key(args))


@tool(
    "tico_improve_decline",
    "Decline a brief a person sent back, as their note says: the brief ends and its pool items are dismissed for good.",
    {"task_id": _s("The brief's own task"), "reason": _s("Why, from the person's note", maxLength=1000)},
    required=["task_id", "reason"],
    writes=True,
)
def improve_decline(api, args):
    return api.call(
        "POST", "improve/briefs/decline", {"task_id": args["task_id"], "reason": args["reason"]}, _key(args)
    )


@tool(
    "tico_improve_ask_to",
    "Who Improve's briefs are asked of: a person on the team, or none for the top of the org. An owner or an admin.",
    {"ask_to": _s("The person (human:<id>, a name or an email); leave out for the top of the org")},
    writes=True,
)
def improve_ask_to(api, args):
    return api.call("POST", "improve/settings", {"ask_to": args.get("ask_to")}, _key(args))


def _brief_file(fields):
    """`--file` holds {"briefs": [...], "drop": [...]}, or only the list of briefs."""
    given = fields.get("briefs")
    if isinstance(given, dict):
        return {**fields, "briefs": given.get("briefs") or [], "drop": given.get("drop") or []}
    return fields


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
        "dismiss or undo one item (a person)",
        args=(Arg("item_id", positional=True), Arg("do", positional=True)),
        example="tico improve decide imp_01J... undo",
    ),
    Command(
        "improve brief",
        "the Loop Agent's briefs from a JSON file {briefs, drop}, for its editor task or one brief's own task",
        args=(
            Arg("task_id", "--task", metavar="ID"),
            Arg("briefs", "--file", action="store", type=json_file, metavar="FILE"),
        ),
        omit=("drop",),
        convert=_brief_file,
        example="tico improve brief --task 01J... --file briefs.json",
    ),
    Command(
        "improve decline",
        "decline a brief sent back to you; its items are dismissed",
        args=(Arg("task_id", "--task", metavar="ID"), Arg("reason", "--reason")),
        example="tico improve decline --task 01J... --reason 'Not worth it, per the note'",
    ),
    Command(
        "improve ask-to",
        "who briefs are asked of; leave the person out for the top of the org (an owner or an admin)",
        args=(Arg("ask_to", positional=True, nargs="?"),),
        example="tico improve ask-to human:01J...",
    ),
)
