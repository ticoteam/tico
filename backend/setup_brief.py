"""The onboarding brief, version 1: what a visitor built at tico.dev/start before signing up (the company, its one top
goal, a light plan, the people, one owner per bet with their plan, agents and first draft, rules, limits and tool
names). HQ runs the same checks on its side; core checks it again before storing it (backend/setup_brief_apply.py,
docs/onboarding.md).

`validate` returns the brief in its one canonical shape, or raises BriefError. Every string is trimmed and capped at
its length (a longer one is cut, never refused); a list past its size, a wrong type, an unknown key, an index that
names no bet or owner, or a name that is no one in `people` is refused. A key left out reads as its empty value (none,
an empty string or an empty list), except `version` and `plan.bets`, which every brief has.

Standard library only: `setup/cell.py` checks a brief with it on the host, before anything is made."""

import json
import math

VERSION = 1
MAX_BYTES = 128 * 1024  # a brief file or body larger than this is refused before it is parsed
SOURCES = ("draft", "import")
LIMIT_KINDS = ("spend", "ai_daily", "approve")
AIS = ("claude", "chatgpt", "antigravity", "api_key")
AGENT, YOU = "agent", "you"


class BriefError(ValueError):
    """Why a brief was refused: `where` is the path of the part at fault, like `owners[1].who`."""

    def __init__(self, where, why):
        self.where, self.why = where, why
        super().__init__(f"{where}: {why}" if where else why)


def _text(value, cap, where, nullable=False):
    if value is None:
        if nullable:
            return None
        return ""
    if not isinstance(value, str):
        raise BriefError(where, "must be text")
    return value.strip()[:cap].strip()


def _keys(value, allowed, where):
    if not isinstance(value, dict):
        raise BriefError(where, "must be an object")
    unknown = sorted(str(k) for k in set(value) - set(allowed))
    if unknown:
        raise BriefError(f"{where}.{unknown[0]}" if where else unknown[0], "is not a key of the brief")
    return value


def _list(value, most, where, least=0):
    value = [] if value is None else value
    if not isinstance(value, list):
        raise BriefError(where, "must be a list")
    if not least <= len(value) <= most:
        raise BriefError(where, f"holds {least} to {most}" if least else f"holds at most {most}")
    return value


def _index(value, size, where, nullable=False):
    if value is None and nullable:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value < size:
        raise BriefError(where, f"must be a number from 0 to {size - 1}" if size else "names nothing")
    return value


def _amount(value, where):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise BriefError(where, "must be a number of dollars, 0 or more")
    return value


def _choice(value, allowed, where, nullable=False):
    if value is None and nullable:
        return None
    if value not in allowed:
        raise BriefError(where, "must be one of " + ", ".join(allowed))
    return value


def _who(value, people, where, allowed):
    """`you`, `agent` (owners only) or a name from `people`, as written there."""
    text = _text(value, 40, where)
    if text in allowed or text in people:
        return text
    raise BriefError(where, "must be " + " or ".join(f'"{a}"' for a in allowed) + " or a name from people")


def _or_empty(value):
    return {} if value is None else value


def validate(raw):
    """The brief in its canonical shape, or BriefError."""
    brief = _keys(raw, ("version", "company", "goal", "plan", "people", "owners", "rules", "limits", "tools", "ai"), "")
    version = brief.get("version")
    if type(version) is not int or version != VERSION:
        raise BriefError("version", f"must be {VERSION}")
    # Left out (None) is empty; anything else must be an object (_keys refuses it).
    company = _keys(_or_empty(brief.get("company")), ("name", "site", "about"), "company")
    plan = _keys(_or_empty(brief.get("plan")), ("source", "file", "text", "bets"), "plan")
    bets = []
    for n, bet in enumerate(_list(plan.get("bets"), 5, "plan.bets", least=1)):
        bet = _keys(bet, ("name", "why"), f"plan.bets[{n}]")
        bets.append(
            {
                "name": _text(bet.get("name"), 80, f"plan.bets[{n}].name"),
                "why": _text(bet.get("why"), 240, f"plan.bets[{n}].why"),
            }
        )
    people = []
    for n, person in enumerate(_list(brief.get("people"), 8, "people")):
        person = _keys(person, ("name", "job", "email"), f"people[{n}]")
        name = _text(person.get("name"), 40, f"people[{n}].name")
        if not name:
            raise BriefError(f"people[{n}].name", "is empty")
        if name in (AGENT, YOU) or name in [p["name"] for p in people]:
            raise BriefError(f"people[{n}].name", "is already taken")
        people.append(
            {
                "name": name,
                "job": _text(person.get("job"), 80, f"people[{n}].job"),
                "email": _text(person.get("email"), 200, f"people[{n}].email", nullable=True) or None,
            }
        )
    names = {p["name"] for p in people}
    owners = []
    for n, owner in enumerate(_list(brief.get("owners"), 5, "owners")):
        at = f"owners[{n}]"
        owner = _keys(owner, ("bet", "title", "goal", "who", "approver", "plan", "agents", "draft"), at)
        agents = []
        for m, agent in enumerate(_list(owner.get("agents"), 4, at + ".agents")):
            agent = _keys(agent, ("name", "job"), f"{at}.agents[{m}]")
            agents.append(
                {
                    "name": _text(agent.get("name"), 40, f"{at}.agents[{m}].name"),
                    "job": _text(agent.get("job"), 160, f"{at}.agents[{m}].job"),
                }
            )
        draft = owner.get("draft")
        if draft is not None:
            draft = _keys(draft, ("title", "body"), at + ".draft")
            draft = {
                "title": _text(draft.get("title"), 80, at + ".draft.title"),
                "body": _text(draft.get("body"), 1200, at + ".draft.body"),
            }
        owners.append(
            {
                "bet": _index(owner.get("bet"), len(bets), at + ".bet"),
                "title": _text(owner.get("title"), 40, at + ".title"),
                "goal": _text(owner.get("goal"), 140, at + ".goal"),
                "who": _who(owner.get("who"), names, at + ".who", (AGENT,)),
                "approver": _who(owner.get("approver"), names, at + ".approver", (YOU,)),
                "plan": [
                    _text(step, 120, f"{at}.plan[{m}]")
                    for m, step in enumerate(_list(owner.get("plan"), 6, at + ".plan"))
                ],
                "agents": agents,
                "draft": draft,
            }
        )
    limits = []
    for n, limit in enumerate(_list(brief.get("limits"), 8, "limits")):
        at = f"limits[{n}]"
        limit = _keys(limit, ("text", "kind", "amount_usd", "approver", "owner"), at)
        approver = limit.get("approver")
        limits.append(
            {
                "text": _text(limit.get("text"), 160, at + ".text"),
                "kind": _choice(limit.get("kind"), LIMIT_KINDS, at + ".kind"),
                "amount_usd": _amount(limit.get("amount_usd"), at + ".amount_usd"),
                "approver": None if approver is None else _who(approver, names, at + ".approver", (YOU,)),
                "owner": _index(limit.get("owner"), len(owners), at + ".owner", nullable=True),
            }
        )
    return {
        "version": VERSION,
        "company": {
            "name": _text(company.get("name"), 80, "company.name"),
            "site": _text(company.get("site"), 200, "company.site", nullable=True) or None,
            "about": _text(company.get("about"), 400, "company.about"),
        },
        "goal": _text(brief.get("goal"), 140, "goal"),
        "plan": {
            "source": _choice(plan.get("source"), SOURCES, "plan.source"),
            "file": _text(plan.get("file"), 120, "plan.file", nullable=True) or None,
            "text": _text(plan.get("text"), 20000, "plan.text", nullable=True) or None,
            "bets": bets,
        },
        "people": people,
        "owners": owners,
        "rules": [_text(rule, 160, f"rules[{n}]") for n, rule in enumerate(_list(brief.get("rules"), 8, "rules"))],
        "limits": limits,
        "tools": [_text(tool, 40, f"tools[{n}]") for n, tool in enumerate(_list(brief.get("tools"), 12, "tools"))],
        "ai": _choice(brief.get("ai"), AIS, "ai", nullable=True),
    }


def parse(data):
    """A brief from the bytes of a JSON file or body: validated, or BriefError."""
    if len(data) > MAX_BYTES:
        raise BriefError("", f"is larger than {MAX_BYTES // 1024} KB")
    try:
        raw = json.loads(data)
    except (UnicodeDecodeError, ValueError) as exc:
        raise BriefError("", "is not JSON") from exc
    return validate(raw)


def encode(brief):
    """The canonical text of a validated brief: the same brief is always the same bytes."""
    return json.dumps(brief, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
