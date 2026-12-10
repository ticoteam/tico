"""Goals and proposals.

Moved from clients/hubtools.py; clients/commands/__init__.py says how the table is put together."""

import argparse
import json
import re

from clients.cli_spec import Arg, Command, Group
from clients.commands._registry import tool
from clients.commands._schemas import GOAL_STATUSES, PROPOSAL_KINDS, _key, _s, _target
from clients.commands._requester import _asked
from clients.commands._shared import json_file, text_file


# ----------------------------------------------------------------------------- goals
GOAL_YES = _s("The person's message this write answers: turn or its message id.")


@tool(
    "tico_goal_read_back",
    "Tico writes and stores the read-back in the owner's chat, with a Confirm card under it. Saves "
    "nothing until the owner taps Confirm, which saves exactly the steps read back, once. Read back the whole "
    "plan at once. Returns message_id, text, the exact method/path/body steps and the card (action). Kinds: "
    "goal_create, goal_update, suggestion.",
    {
        "changes": {
            "type": "array",
            "items": {"type": "object"},
            "minItems": 1,
            "maxItems": 500,
            "description": "the whole plan, 1 to 500 changes, each its kind and that change's fields (on a command line, "
            "as JSON)",
        }
    },
    required=("changes",),
    writes=True,
)
def goal_read_back(api, args):
    changes = args["changes"]
    if isinstance(changes, str):
        try:
            changes = json.loads(changes)
        except ValueError:
            raise ValueError("changes must be a JSON array of 1 to 500 change objects") from None
    if not isinstance(changes, list) or not 1 <= len(changes) <= 500 or any(not isinstance(c, dict) for c in changes):
        raise ValueError("changes must be a JSON array of 1 to 500 change objects")
    return api.post("goals/read-back", {"changes": changes}, key=_key(args))


@tool(
    "tico_goal_save",
    "Record the owner's \"no\" to a suggestion you made in chat (path /api/v2/proposals/turned-down, with kind, "
    "goal_id, payload and the owner's words as reason), citing their message. A goal change is never "
    "saved here: read it back (tico_goal_read_back) and the owner's tap on its Confirm card saves it.",
    {
        "method": {"type": "string", "enum": ["POST"]},
        "path": _s("/api/v2/proposals/turned-down"),
        "body": _s("The JSON body: kind, goal_id, payload and reason"),
        "on_behalf_of": GOAL_YES,
    },
    required=("method", "path", "body", "on_behalf_of"),
    writes=True,
)
def goal_save(api, args):
    # Playbooks cloned before the rename still name /api/v2/goal-proposals/turned-down: taken, sent as the canonical path.
    if args["method"] != "POST" or not re.fullmatch(r"/api/v2/(?:goal-)?proposals/turned-down", args["path"]):
        raise ValueError("path must be /api/v2/proposals/turned-down")
    if not args.get("on_behalf_of"):
        raise ValueError("cite the owner's message with on_behalf_of")
    try:
        body = json.loads(args["body"])
    except ValueError:
        raise ValueError("body must be a JSON object") from None
    if not isinstance(body, dict):
        raise ValueError("body must be a JSON object")
    return _asked(api, args).post("proposals/turned-down", body, key=_key(args))


@tool(
    "tico_goal_list",
    "What you are for: your goals in order, the goals they support, and your reports' goals. Read this before you read a task. `all` is every "
    "live goal in the team.",
    {
        "owner": _s("Someone else's: a bot slug or a person id; default is yourself"),
        "all": {"type": "boolean", "default": False},
        "status": _s("With `all`: only these, comma-separated (red,yellow,green,gray,done,dropped)"),
    },
    pack='core',
)
def goals(api, args):
    if args.get("all"):
        return api.get("goals", all="1", status=args.get("status") or None)["goals"]
    return api.get("goals", owner=_target(api, args["owner"]) if args.get("owner") else None)


@tool(
    "tico_goal_show",
    "One goal: its body, its check-ins, the goals it serves and "
    "the goals under it, the tasks naming it, and its history.",
    {"id": _s("Goal id")},
    required=("id",),
)
def goal_show(api, args):
    return api.get("goals/" + args["id"])["goal"]


@tool(
    "tico_goal_create",
    "Set a goal for yourself, under a goal you own, or for someone below you on the org chart. A "
    "parent is optional: with none the goal is not linked; with one it supports that goal. It "
    "starts with no colour; its data or a person (its owner, the owner of the goal it serves, or "
    "someone above them) sets it.",
    {
        "owner": _s("`me`, a bot slug, or a person id (`company` is the owner's)"),
        "title": _s("Plain English: what you are going for"),
        "parent_id": _s("The goal this one supports, if any; leave it out when there is none"),
        "body": _s("What it means, what counts, what does not", default=""),
        "top": {"type": "boolean", "default": False, "description": "Put it first in the owner's order"},
        "bet_id": _s("The strategy bet it serves (`strategy show` lists them)"),
        "on_behalf_of": GOAL_YES,
    },
    required=("owner", "title"),
    writes=True,
)
def goal_create(api, args):
    return _asked(api, args).post(
        "goals",
        {
            "owner": _target(api, args["owner"]),
            "title": args["title"],
            "parent_id": args.get("parent_id"),
            "body": args.get("body") or "",
            "top": bool(args.get("top")),
            "bet_id": args.get("bet_id") or None,
        },
        key=_key(args),
    )["goal"]


@tool(
    "tico_goal_status",
    "Set a goal's colour by hand: red, yellow or green with one honest sentence; "
    "done when reached, dropped when it stops mattering. A colour set by hand sticks, with your name and "
    "note, until a person hands it back (status `auto`); the Strategy Owner only suggests a different one. "
    "`auto` lets the Strategy Owner set the colour again: it ends a colour set by hand and works the automatic one "
    "out now, from its owner's check-ins and tasks. The goal's owner, the owner of the goal "
    "it serves, or someone above them.",
    {
        "id": _s("Goal id"),
        "status": {"type": "string", "enum": list(GOAL_STATUSES) + ["auto"]},
        "note": _s("One sentence: why it is this colour"),
    },
    required=("id", "status"),
    writes=True,
)
def goal_status(api, args):
    if args["status"] == "auto":
        return api.post(f"goals/{args['id']}/status/auto", {}, key=_key(args))["goal"]
    return api.post(
        f"goals/{args['id']}/status", {"status": args["status"], "note": args.get("note") or ""}, key=_key(args)
    )["goal"]


@tool(
    "tico_goal_refresh",
    "The Strategy Owner's status pass: work the automatic colour of every live goal (or "
    "the ones named) out again. A goal whose colour a person set only gets a visible suggestion. "
    "Returns {changed, suggested, checked}. The Strategy Owner or the team owner.",
    {"goal_ids": {"type": "array", "items": {"type": "string"}, "description": "Only these goals; default all"}},
    writes=True,
)
def goal_refresh(api, args):
    return api.post("goals/refresh", {"goal_ids": args.get("goal_ids") or None}, key=_key(args))


@tool(
    "tico_goal_checkin",
    "Record how the owner says a goal is going, in their words. It colours the goal. The goal's owner, someone above "
    "them, or the Strategy Owner recording an owner's answer (`from_actor`).",
    {
        "id": _s("Goal id"),
        "body": _s("What is going on, in a sentence or two"),
        "signal": {"type": "string", "enum": ["on_track", "at_risk", "off_track"]},
        "from_actor": _s("Whose words these are, when you record them for someone else: a bot slug or a person id"),
    },
    required=("id", "body"),
    writes=True,
)
def goal_checkin(api, args):
    body = {
        "body": args["body"],
        "signal": args.get("signal"),
        "from_actor": _target(api, args["from_actor"]) if args.get("from_actor") else None,
    }
    return api.post(f"goals/{args['id']}/checkins", body, key=_key(args))["checkin"]


@tool("tico_goal_checkin_list", "A goal's check-ins, newest first.", {"id": _s("Goal id")}, required=("id",))
def goal_checkins(api, args):
    return api.get(f"goals/{args['id']}/checkins")


@tool(
    "tico_goal_needs_you",
    "What waits on you among goals: proposals you are asked to confirm.",
    {},
)
def goal_needs_you(api, args):
    return api.get("goals/needs-you")


@tool(
    "tico_goal_company",
    "The company's Vision and Description (the Company section at the top of Goals, "
    "where the Strategy Owner is on), empty until a person writes them. Read-only: only the owner or an admin "
    "changes them.",
    {},
)
def goal_company(api, args):
    return api.get("company")


@tool(
    "tico_goal_strategy_bot",
    "The Strategy Owner's name.",
    {},
)
def goal_strategy_bot(api, args):
    return api.get("strategy-bot")


@tool(
    "tico_goal_update",
    "Edit a goal: title, body, the goal it serves, its owner, or its place in "
    "the owner's order. Moving it is for the parent's owner or someone above.",
    {
        "id": _s("Goal id"),
        "title": _s("New title"),
        "body": _s("New body"),
        "parent_id": _s("The goal it supports; an empty string unlinks it"),
        "owner": _s("New owner: a bot slug or a person id"),
        "rank": {"type": "integer", "description": "Position in the owner's order"},
        "top": {"type": "boolean", "default": False},
        "bet_id": _s("The strategy bet it serves; an empty string unlinks it"),
        "on_behalf_of": GOAL_YES,
    },
    required=("id",),
    writes=True,
)
def goal_update(api, args):
    body = {k: args.get(k) for k in ("title", "body", "parent_id", "rank", "bet_id")}
    body["owner"] = _target(api, args["owner"]) if args.get("owner") else None
    body["top"] = bool(args.get("top"))
    return _asked(api, args).post("goals/" + args["id"], body, key=_key(args))["goal"]


@tool(
    "tico_proposal_create",
    "Propose a change you may not make yourself, for the owner to confirm: clearer "
    "goal wording (goal_wording: payload title/body), or a flag (flag: payload issue vague|duplicate), or, where the Strategy Owner "
    "is on, a goal's Why (goal_why: "
    "payload why, one line tying the goal to the company's vision), or, "
    "from any bot, a change to the strategy draft (strategy_draft: payload "
    "summary, vision, sections {serve, sell, proof, now, know, how, not, extra: {key: {title, body}}}, bets [{id?, "
    "statement, why, rules_out, wrong_if, cites, status}], each optional; a bet with an id changes only the fields sent, one "
    "without is new; source bet_tripped when a tripped bet prompted it; confirmed, the owner's draft and bets "
    "change, nothing is published), or a change to the brand draft (brand_draft: payload "
    "{sections: {name: value or null}}; confirmed by an admin, merged into the draft, never published). "
    "goal_wording may be only {bet_id} to link a goal to a bet.",
    {
        "kind": {"type": "string", "enum": list(PROPOSAL_KINDS)},
        "goal_id": _s("The goal it is about"),
        "payload": {"type": "object", "description": "The proposed change"},
        "reason": _s("One sentence: why"),
    },
    required=("kind",),
    writes=True,
)
def proposal_create(api, args):
    return api.post(
        "proposals",
        {
            "kind": args["kind"],
            "goal_id": args.get("goal_id"),
            "payload": args.get("payload") or {},
            "reason": args.get("reason") or "",
        },
        key=_key(args),
    )["proposal"]


@tool(
    "tico_proposal_list",
    "Proposals waiting for a decision (or `status`: confirmed, rejected, all).",
    {
        "status": _s("pending (default), confirmed, rejected or all", enum=["pending", "confirmed", "rejected", "all"]),
        "goal_id": _s("Only this goal's"),
    },
)
def proposal_list(api, args):
    return api.get(
        "proposals",
        status=args.get("status") or None,
        goal_id=args.get("goal_id") or None,
    )


@tool(
    "tico_proposal_decide",
    "Confirm or reject a proposal. A person's own decision, made by whoever owns "
    "the goal: a bot is refused. Confirming makes the change as that person.",
    {
        "id": _s("Proposal id"),
        "decision": {"type": "string", "enum": ["confirm", "reject"]},
        "note": _s("Why, optionally"),
        "on_behalf_of": GOAL_YES,
    },
    required=("id", "decision"),
    writes=True,
)
def proposal_decide(api, args):
    body = {"decision": args["decision"], "note": args.get("note") or ""}
    return _asked(api, args).post(f"proposals/{args['id']}/decide", body, key=_key(args))["proposal"]


# ----------------------------------------------------------------------------- the `tico goal` commands
_TO = Arg("goal_id", "--goal")
_YES = Arg("on_behalf_of", metavar="MESSAGE_ID")

_BODY = (Arg("body"), Arg("body", "--body-file", type=text_file, metavar="FILE"))
_GOAL_FLAGS = (*_BODY, Arg("parent_id", "--parent"), Arg("bet_id", "--bet"))

GOAL = (
    Group("goal", "goals: list, read-back, create and edit"),
    Command(
        "goal read-back",
        "Saves nothing until the owner taps Confirm: posts the whole plan (1 to 500 changes) as Tico's read-back in "
        "the owner's chat with a Confirm card, which saves exactly those steps, once.",
        args=(Arg("changes", action="store"),),
        example="""tico goal read-back '[{"kind": "goal_create", "owner": "me", "title": "Ship 0.6"}]'""",
    ),
    Command(
        "goal save",
        "record the owner's no to a suggestion, citing their reply with --on-behalf-of",
        args=(Arg("on_behalf_of", "--on-behalf-of"),),
        example="tico goal save POST /api/v2/proposals/turned-down '{\"kind\": \"flag\"}' --on-behalf-of turn",
    ),
    Command(
        "goal list",
        "what you are for: your goals, the chain above them, your reports' goals",
        example="tico goal list --all --status red,yellow",
    ),
    Command("goal show", "one goal and its check-ins", example="tico goal show g_1"),
    Command(
        "goal create",
        "set a goal; a parent is optional, and it starts with no colour",
        args=(Arg("owner", "--owner"), Arg("title", "--title"), *_GOAL_FLAGS, _YES),
        example="tico goal create --owner me --title 'Ship 0.6' --parent g_1",
    ),
    Command(
        "goal status",
        "set the colour by hand; it sticks until a person hands it back (`auto`)",
        args=(Arg("note", positional=True, nargs="?", default=""),),
        example="tico goal status g_1 yellow 'two specs late'",
    ),
    Command(
        "goal update",
        "change a goal's title, body, parent, owner, order or bet",
        args=(*_GOAL_FLAGS, _YES),
        example="tico goal update g_1 --title 'Ship 0.6 by Friday'",
    ),
    Command(
        "goal refresh",
        "the Strategy Owner's status pass: work automatic colours out again",
        args=(Arg("goal_ids", "--goal"),),
        example="tico goal refresh --goal g_1",
    ),
    Command(
        "goal checkin",
        "how the owner says the goal is going, in their words",
        args=(Arg("from_actor", "--from"),),
        example="tico goal checkin g_1 'two customers live' --signal on_track",
    ),
    Command("goal checkin-list", "a goal's check-ins, newest first", example="tico goal checkin-list g_1"),
    Command(
        "goal needs-you",
        "proposals to confirm",
        example="tico goal needs-you",
    ),
    Command("goal company", "the company's Vision and Description (read-only)", example="tico goal company"),
    Command(
        "goal strategy-bot",
        "the Strategy Owner's name",
        example="tico goal strategy-bot",
    ),
)


# ----------------------------------------------------------------------------- the `tico proposal` commands
def _json(text):
    """`--payload`: the proposed change, as JSON."""
    try:
        return json.loads(text)
    except ValueError:
        raise argparse.ArgumentTypeError("--payload must be JSON") from None


PROPOSAL = (
    Group("proposal", "a change you may not make yourself, for the owner to confirm"),
    Command(
        "proposal create",
        "propose a change for the owner to confirm",
        args=(
            Arg("kind", "--kind"),
            _TO,
            Arg("payload", "--payload", type=_json, metavar="JSON"),
            Arg("payload", "--payload-file", type=json_file, metavar="FILE"),
        ),
        example="tico proposal create --kind goal_wording --goal g_1 --payload '{\"title\": \"Ship 0.6\"}'",
    ),
    Command(
        "proposal list",
        "proposals waiting for a decision",
        args=(Arg("status", default="pending"), _TO),
        example="tico proposal list --status all",
    ),
    Command(
        "proposal decide",
        "a person's own decision; a bot is refused",
        args=(_YES,),
        example="tico proposal decide p_1 confirm --note 'clearer'",
    ),
)
