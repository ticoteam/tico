"""Strategy and brand.

Moved from clients/hubtools.py; clients/commands/__init__.py says how the table is put together."""

import json
from clients.tico import APIError

from clients.cli_spec import Arg, Command, Group
from clients.commands._registry import tool
from clients.commands._schemas import _key, _s
from clients.commands._requester import _as_person
from clients.renderers import brand_text


# ----------------------------------------------------------------------------- strategy
def _wrong_if(args):
    """The wrong-if the flags describe, {} to clear it when every flag is empty strings, None when none is sent."""
    if args.get("wrong_if") is not None:
        return args["wrong_if"]
    if args.get("wrong_if_thesis"):
        out = {"kind": "thesis", "market_id": args["wrong_if_thesis"]}
    elif args.get("wrong_if_text"):
        out = {"kind": "text", "text": args["wrong_if_text"]}
    else:
        return None
    if args.get("check_by"):
        out["check_by"] = args["check_by"]
    return out


def _draft_revision(api, args):
    if args.get("revision") is not None:
        return int(args["revision"])
    draft = _as_person(api).get("strategy").get("draft")
    if not draft:
        raise APIError(
            "forbidden",
            "Only the owner (or the Strategy Owner, on their words) writes the strategy; a bot proposes a change with "
            "tico_proposal_create, kind strategy_draft",
            403,
        )
    return draft["revision"]


# The fixed sections, in the page's order (backend/strategy.py FIXED_KEYS); any other key is an extra section.
STRATEGY_SECTIONS = ("serve", "sell", "proof", "now", "know", "how", "not")


BET_PROPS = {
    "why": _s("The reasoning, one or two sentences"),
    "rules_out": _s("What the bet refuses; an active bet needs one"),
    "wrong_if": {
        "type": "object",
        "description": "What would show it is wrong: {kind: thesis, market_id} or {kind: text, text, check_by}; "
        "check_by (YYYY-MM-DD) on either. An active bet needs one; {} clears it",
    },
    "wrong_if_thesis": _s("Instead of wrong_if: the market id it watches"),
    "wrong_if_text": _s("Instead of wrong_if: the observation, in words (needs check_by)"),
    "check_by": _s("YYYY-MM-DD: the day to look again"),
    "cites": {"type": "array", "items": {"type": "string"}, "description": "Market entity or page ids it rests on"},
    "status": {"type": "string", "enum": ["proposed", "active", "retired"], "description": "Proposed by default"},
    "rank": {"type": "integer", "description": "Its place in the list"},
    "task": _s("The Strategy Owner's: its task the owner wrote these words on"),
}


def _bet_body(args):
    body = {
        k: args.get(k)
        for k in ("statement", "why", "rules_out", "cites", "status", "rank", "revision", "task")
        if args.get(k) is not None
    }
    wrong = _wrong_if(args)
    if wrong is not None:
        body["wrong_if"] = wrong
    return body


@tool(
    "tico_strategy_show",
    "The team's live strategy: summary, vision, the seven sections, the bets with their "
    "wrong-ifs, each bet's goals and colour, the website, and proof_since (when How we know they "
    "want it last changed). The owner also gets the draft, the same words: every save is live. With `section`, only "
    "that section of the live strategy.",
    {
        "section": {
            "type": "string",
            "enum": list(STRATEGY_SECTIONS),
            "description": "Only this section of the live strategy, as text (proof: How we know they want it; "
            "now: Why now; how: How we sell)",
        }
    },
)
def strategy_show(api, args):
    strategy = _as_person(api).get("strategy")
    if not args.get("section"):
        return strategy
    current = strategy.get("current") if isinstance(strategy, dict) else None
    text = (current.get("sections") or {}).get(args["section"]) or "" if current else None
    return {"section": args["section"], "text": text}


@tool(
    "tico_strategy_summary",
    "The live strategy as the text every run's context carries: the summary, one line "
    "per active bet with what would show it wrong, what we won't do, the version.",
    {},
)
def strategy_summary(api, args):
    return api.get("strategy/summary")


@tool(
    "tico_strategy_draft",
    "The owner: change the strategy, only the fields sent (\"\" clears one); the save is live at once as the next "
    "version. The Strategy Owner writes it "
    "too, only what the owner told it, naming the task they said it on (task). Any other bot proposes instead: "
    "tico_proposal_create, kind strategy_draft.",
    {
        "task": _s("The Strategy Owner's: its task the owner wrote these words on"),
        "summary": _s("At most 400 characters: what every bot reads"),
        "vision": _s("One or two sentences"),
        "sections": {
            "type": "object",
            "description": "{serve, sell, proof, now, know, how, not, extra: {key: {title, body}}}, any of them",
        },
        "section": {
            "type": "array",
            "items": {"type": "string"},
            "description": "KEY=TEXT, instead of sections: serve, sell, proof, now, know, how, not, or an extra "
            "section's key; KEY= clears it",
        },
        "revision": {"type": "integer", "description": "The draft's revision you read; default the current one"},
    },
    writes=True,
)
def strategy_draft(api, args):
    sections = dict(args.get("sections") or {})
    for item in args.get("section") or []:
        key, _, text = str(item).partition("=")
        if key.strip() in STRATEGY_SECTIONS:
            sections[key.strip()] = text
        else:
            sections.setdefault("extra", {})[key.strip()] = (
                {"title": key.strip().replace("-", " ").capitalize(), "body": text} if text else ""
            )
    body = {"revision": _draft_revision(api, args)}
    for k in ("summary", "vision", "task"):
        if args.get(k) is not None:
            body[k] = args[k]
    if sections:
        body["sections"] = sections
    return _as_person(api).call("PUT", "strategy/draft", body, _key(args))["draft"]


@tool(
    "tico_strategy_vision",
    "The Strategy Owner only: save the vision the owner sent on your vision question (\"What is this team for?\"), "
    "in their own words; saving it closes the question. Never a vision of your own.",
    {
        "task": _s("The vision question's task"),
        "vision": _s("The vision, as the owner wrote it on that task"),
    },
    required=("task", "vision"),
    writes=True,
)
def strategy_vision(api, args):
    return api.call("POST", "strategy/vision", {"task": args["task"], "vision": args["vision"]}, _key(args))


@tool(
    "tico_strategy_versions",
    "The strategy versions, newest first (each save that changed something is one); with n, that version whole.",
    {"n": {"type": "integer", "description": "One version's number"}},
)
def strategy_versions(api, args):
    return api.get(f"strategy/versions/{int(args['n'])}") if args.get("n") else api.get("strategy/versions")


@tool(
    "tico_strategy_diff",
    "What changed between two versions: fields, and bets added, retired or changed.",
    {
        "from_n": {"type": "integer", "description": "The older version's number"},
        "to_n": {"type": "integer", "description": "The newer version's number"},
    },
    required=("from_n", "to_n"),
)
def strategy_diff(api, args):
    return api.get("strategy/diff", **{"from": int(args["from_n"]), "to": int(args["to_n"])})


@tool(
    "tico_strategy_bet_add",
    "Owner only: a new bet, proposed unless status says otherwise. The Strategy Owner adds one on the owner's words "
    "with `task`; any other bot proposes one with tico_proposal_create, kind strategy_draft.",
    {"statement": _s("One sentence that could turn out wrong"), **BET_PROPS},
    required=("statement",),
    writes=True,
)
def strategy_bet_add(api, args):
    return _as_person(api).post("strategy/bets", _bet_body(args), key=_key(args))


@tool(
    "tico_strategy_bet_update",
    "Owner only, or the Strategy Owner on the owner's words (`task`): change a bet, only the fields sent.",
    {"id": _s("Bet id"), "statement": _s("One sentence that could turn out wrong"), **BET_PROPS},
    required=("id",),
    writes=True,
)
def strategy_bet_update(api, args):
    return _as_person(api).post("strategy/bets/" + args["id"], _bet_body(args), key=_key(args))


@tool(
    "tico_strategy_bet_retire",
    "Owner only: retire a bet. Its goals keep their link; the owner is asked what to do with them.",
    {"id": _s("Bet id")},
    required=("id",),
    writes=True,
)
def strategy_bet_retire(api, args):
    return _as_person(api).post("strategy/bets/" + args["id"], {"status": "retired"}, key=_key(args))


# ----------------------------------------------------------------------------- brand
BRAND_SECTIONS = ("name", "positioning", "voice", "tone", "words", "naming", "visual", "claims", "examples")


@tool(
    "tico_brand_show",
    "The brand page: the published version, the version list, and for the owner and admins the "
    "draft. With section, only that section's value.",
    {
        "section": {"type": "string", "enum": list(BRAND_SECTIONS), "description": "Only this section"},
        "version": {"type": "integer", "description": "A published version's number; default the latest"},
    },
)
def brand_show(api, args):
    if args.get("version"):
        page = _as_person(api).get(f"brand/versions/{int(args['version'])}")
        body = page.get("body") or {}
    else:
        page = _as_person(api).get("brand")
        body = ((page.get("published") or {}).get("body")) or {}
    if args.get("section"):
        return {
            "section": args["section"],
            "n": page.get("n") or (page.get("published") or {}).get("n"),
            "value": body.get(args["section"]),
        }
    return page


@tool("tico_brand_summary", "The published brand page as the short text a growth-facing bot's turn carries.", {})
def brand_summary(api, args):
    return api.get("brand/summary")


def _brand_sections(args):
    """`sections` as an object, or one `section` with its `body` as JSON text (the CLI's --section/--body)."""
    sections = dict(args.get("sections") or {})
    if args.get("section"):
        raw = args.get("body")
        try:
            sections[args["section"]] = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError:
            raise APIError("body", "--body must be JSON: a string in quotes, a list or an object") from None
    return sections


@tool(
    "tico_brand_draft",
    "Owner or admin only: change sections of the brand draft (a section set to null is removed); "
    "publish makes it a version. A bot proposes instead: tico_proposal_create, kind brand_draft, payload "
    "{sections: {...}}.",
    {
        "sections": {"type": "object", "description": "{section: value or null}: " + ", ".join(BRAND_SECTIONS)},
        "section": {"type": "string", "enum": list(BRAND_SECTIONS), "description": "One section, with body"},
        "body": _s("That section's value as JSON text; null removes it"),
        "revision": {"type": "integer", "description": "The draft's revision you read; stale is refused"},
    },
    writes=True,
)
def brand_draft(api, args):
    body = {"sections": _brand_sections(args)}
    if args.get("revision") is not None:
        body["revision"] = int(args["revision"])
    return _as_person(api).call("PUT", "brand/draft", body, _key(args))


@tool(
    "tico_brand_publish",
    "Owner or admin only: the brand draft becomes the next numbered version.",
    {"note": _s("What this version changes, in a line", default="")},
    writes=True,
)
def brand_publish(api, args):
    return _as_person(api).post("brand/publish", {"note": args.get("note") or ""}, key=_key(args))


@tool(
    "tico_brand_check",
    "Check a draft (a post, an email, an ad) against the published brand: words to avoid, wrong "
    "spellings of names, claims the brand never makes. Each hit has kind, match, rule, level "
    "(block or warn) and index. Fix every block before it goes out.",
    {"text": _s("The draft, whole (on a command line, a file holding it, or - for standard input)")},
    required=("text",),
)
def brand_check(api, args):
    return api.post("brand/check", {"text": args["text"]})


# ----------------------------------------------------------------------------- the `tico strategy` and `tico brand` commands
def _strategy_text(args, result):
    """`strategy show`: one section as text with `--section`, else the strategy as JSON."""
    if not args.section:
        return json.dumps(result, indent=2)
    return "No strategy yet." if result["text"] is None else result["text"]


def _brand_text(args, result):
    return brand_text(args.fn, result)


def _read_draft(fields):
    """`brand check <file>`: the draft the file holds, or standard input for `-`, read as the command runs."""
    import sys
    from pathlib import Path

    path = fields["text"]
    return {**fields, "text": sys.stdin.read() if path == "-" else Path(path).read_text()}


_WHOLE = Arg("wrong_if", type=json.loads, metavar="JSON")
_BET = (
    Arg("wrong_if_thesis", metavar="MARKET_ID"),
    Arg("wrong_if_text", metavar="TEXT"),
    Arg("check_by", metavar="DATE"),
    Arg("cites", "--cite", metavar="MARKET_ID"),
    _WHOLE,
)

STRATEGY = (
    Group("strategy", "the team's strategy: its bets, its sections, the versions"),
    Command(
        "strategy show",
        "the live strategy, its bets and their goals; the owner also gets the draft",
        render=_strategy_text,
        example="tico strategy show --section serve",
    ),
    Command("strategy summary", "the text every run's context carries", example="tico strategy summary"),
    Command(
        "strategy draft",
        "owner only: change the strategy, live at once; a bot proposes instead (proposal create --kind strategy_draft)",
        args=(Arg("sections", type=json.loads, metavar="JSON"), Arg("section", metavar="KEY=TEXT")),
        example="tico strategy draft --section 'serve=Small offices with one IT person' --revision 4",
    ),
    Command(
        "strategy vision",
        "the Strategy Owner only: save the vision the owner sent on its question, in their words",
        args=(Arg("task", "--task"), Arg("vision", positional=True)),
        example="tico strategy vision --task t_1 'Every small landlord runs on bots'",
    ),
    Command(
        "strategy versions",
        "the versions, newest first; with N, that version whole",
        args=(Arg("n", positional=True, nargs="?"),),
        example="tico strategy versions 3",
    ),
    Command(
        "strategy diff",
        "what changed between two versions",
        args=(Arg("from_n", "--from"), Arg("to_n", "--to")),
        example="tico strategy diff --from 2 --to 3",
    ),
    Group("strategy bet", "owner only: add, change or retire a bet"),
    Command(
        "strategy bet add",
        "a new bet, proposed unless --status says otherwise",
        args=(Arg("statement", "--statement"), *_BET),
        example="tico strategy bet add --statement 'Small offices buy without a demo' --wrong-if-text 'No small "
        "office buys without a demo by March' --check-by 2027-03-31",
    ),
    Command(
        "strategy bet update",
        "change a bet; only the flags given change",
        args=_BET,
        example="tico strategy bet update b_1 --status active --rules-out 'enterprise deals'",
    ),
    Command("strategy bet retire", "retire a bet; its goals keep their link", example="tico strategy bet retire b_1"),
)

BRAND = (
    Group("brand", "the brand: voice, words, names, claims"),
    Command(
        "brand show",
        "the published page; owner and admins also get the draft",
        args=(Arg("version", metavar="N"),),
        render=_brand_text,
        example="tico brand show --section voice",
    ),
    Command(
        "brand summary",
        "the text a growth-facing bot's turn carries",
        render=_brand_text,
        example="tico brand summary",
    ),
    Command(
        "brand check",
        "check a draft against the published brand",
        args=(Arg("text", metavar="file"),),
        convert=_read_draft,
        render=_brand_text,
        example="tico brand check post.md",
    ),
    Command(
        "brand draft",
        "owner or admin: change the draft, one section with --section and --body or several with --sections; a bot "
        "proposes instead (proposal create --kind brand_draft)",
        args=(Arg("sections", type=json.loads, metavar="JSON"),),
        render=_brand_text,
        example="""tico brand draft --section voice --body '"plain, warm, short"' --revision 2""",
    ),
    Command(
        "brand publish",
        "owner or admin: the draft becomes the next version",
        render=_brand_text,
        example="tico brand publish --note 'new claims'",
    ),
)
