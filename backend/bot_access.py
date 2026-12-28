"""Who may see, read and write to each bot: three audiences per bot, stored on the bot.

    see    the bot in the org chart and in bot lists: its name, role, who runs it, who it reports to
    read   its activity: tasks, updates, files, status and run log, routines, its shared rooms
    write  send it messages, ask it, give it tasks or notes, comment on its tasks

Each level names an audience: everyone, or lists of people (roster ids), groups (stored under `teams`, the
name they had first) and bots (ids). `bot_config.access` holds the three; NULL means Open
(everyone for all three), which is what every new bot starts with. Whoever may read or write can
see, whatever the See list says. The rules that decide a caller live in `Auth.bot_access`
(backend/auth.py); this module is the pure part: the stored shape and who an audience names.
"""

import json
from functools import lru_cache

from .store import Problem

LEVELS = ("see", "read", "write")
LISTS = ("people", "teams", "bots")
OPEN_LEVEL = {"everyone": True, "people": [], "teams": [], "bots": []}
MAX_ENTRIES = 500


def q(value):
    return "'" + str(value).replace("'", "''") + "'"


def qlist(values):
    # SQLite accepts an empty IN list: `x IN ()` is false and `x NOT IN ()` is true.
    return "(" + ",".join(q(v) for v in values) + ")"


def _names(values):
    out = []
    for value in values or []:
        item = str(value or "").strip()
        if item and item not in out:
            out.append(item)
    return out


def audience(value):
    """One level in its stored shape. Anything unreadable is Open, never a locked-out bot."""
    if not isinstance(value, dict):
        return dict(OPEN_LEVEL, people=[], teams=[], bots=[])
    if value.get("everyone"):
        return {"everyone": True, "people": [], "teams": [], "bots": []}
    return {"everyone": False, **{key: _names(value.get(key)) for key in LISTS}}


def document(raw):
    """The three levels from the stored JSON text (or a parsed value); NULL and junk are Open."""
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        value = None
    value = value if isinstance(value, dict) else {}
    return {level: audience(value.get(level)) for level in LEVELS}


def is_open(doc):
    return all(doc[level]["everyone"] for level in LEVELS)


@lru_cache(maxsize=1024)
def limits(raw):
    """A stored access's three levels, or None when it is Open. Kept by its text, which every reader's check of every
    bot parses again, so the levels are read only."""
    doc = document(raw)
    return None if is_open(doc) else doc


def is_private(doc):
    """Whether this bot is Private (hidden from people outside its audience): none of see/read/write is everyone."""
    return not (doc["see"]["everyone"] or doc["read"]["everyone"] or doc["write"]["everyone"])


def is_private_raw(raw):
    """Whether a stored `bot_config.access` value marks a Private bot."""
    return bool(raw) and is_private(document(raw))


def is_private_bot(c, ref):
    """Whether `ref` names a bot whose stored access policy is Private."""
    text = str(ref or "").strip()
    if not text or text.startswith(("human:", "person:", "seat:")):
        return False
    bot = text[4:] if text.startswith("bot:") else text
    row = c.execute("SELECT access FROM bot_config WHERE bot=?", (bot,)).fetchone()
    return bool(row and is_private_raw(row["access"]))


def check_live_leaf_invariant(c, bot):
    """Refuse activating/restoring `bot` if it reports to a Private bot or is itself Private with live reports."""
    cfg = c.execute("SELECT reports_to, access FROM bot_config WHERE bot=?", (bot,)).fetchone()
    if not cfg:
        return
    if is_private_bot(c, cfg["reports_to"]):
        raise Problem("private_manager", "A Private agent cannot have direct reports; change its manager first", 422)
    if is_private_raw(cfg["access"]) and has_reports(c, bot):
        raise Problem("private_has_reports", "A Private agent cannot have direct reports; move its reports first", 422)


def has_reports(c, bot):
    """Whether `bot` has any direct reports (non-archived bots, open seats including seats under closed intermediate
    seats matching lifecycle.org_parent, or visible people/groups)."""
    bot_actor = "bot:" + bot
    if c.execute(
        "SELECT 1 FROM bot_config bc JOIN bots b ON b.id=bc.bot WHERE b.state<>'archived' "
        "AND (bc.reports_to=? OR bc.reports_to=?) LIMIT 1",
        (bot, bot_actor),
    ).fetchone():
        return True
    seats = {
        str(r["id"]): (str(r["reports_to"] or "").strip(), r["closed_at"])
        for r in c.execute("SELECT id, reports_to, closed_at FROM seats").fetchall()
    }
    for sid, (rep, closed_at) in seats.items():
        if closed_at is not None:
            continue
        cur, seen = rep, {sid}
        while cur.startswith("seat:"):
            pid = cur[5:]
            parent = seats.get(pid)
            if not parent or pid in seen or parent[1] is None:
                cur = ""
                break
            seen.add(pid)
            cur = parent[0]
        if cur in (bot, bot_actor):
            return True
    row = c.execute("SELECT value FROM registry_metadata WHERE key='people'").fetchone()
    if row and row[0]:
        try:
            roster = json.loads(row[0])
        except ValueError:
            roster = {}
        if isinstance(roster, dict):
            for person in roster.get("people") or []:
                if not person.get("hidden") and str(person.get("reports_to") or "").strip() in (bot, bot_actor):
                    return True
            for group in (roster.get("org_groups") or {}).values():
                if isinstance(group, dict) and str(group.get("reports_to") or "").strip() in (bot, bot_actor):
                    return True
    return False


def stored(doc):
    """What `access` holds: NULL for Open, so a bot nobody restricted has no row to keep."""
    return None if is_open(doc) else json.dumps(doc, sort_keys=True, separators=(",", ":"))


def parse(body, roster_ids, teams, bots):
    """A PUT body checked against who exists. `roster_ids`, `teams` and `bots` are sets."""
    doc = {}
    for level in LEVELS:
        raw = body.get(level) if isinstance(body, dict) else None
        if not isinstance(raw, dict):
            raise Problem("access", f"Say who may {level}: everyone, or people, teams and bots", 422)
        unknown = sorted(set(raw) - {"everyone", *LISTS})
        if unknown:
            raise Problem("access", f"{level}: unknown field {unknown[0]}", 422)
        one = audience(raw)
        for key, known, label in (("people", roster_ids, "person"), ("teams", teams, "group"), ("bots", bots, "bot")):
            if len(one[key]) > MAX_ENTRIES:
                raise Problem("access", f"{level}: at most {MAX_ENTRIES} {key}", 422)
            missing = [item for item in one[key] if item not in known]
            if missing:
                raise Problem("not_found", f"Unknown {label}: " + ", ".join(missing), 404)
        doc[level] = one
    return doc


def names(level, person="", team="", bot=""):
    """Whether one level's audience names this person, group or bot. `team` is the person's group, or every group
    they are in (their own and the ones it is nested in): naming a group names everyone in it and in the groups under it."""
    if level["everyone"]:
        return True
    groups = [team] if isinstance(team, str) else list(team or ())
    return bool(
        (person and person in level["people"])
        or any(g and g in level["teams"] for g in groups)
        or (bot and bot in level["bots"])
    )


def owner_ids(raw):
    """The people a bot's owners list names (`bot_config.bot_owners`); the creator and any co-owners."""
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return []
    return _names(value) if isinstance(value, list) else []


def summary(doc):
    """The three levels as short words, for the audit trail: 'everyone' or a count of entries."""

    def word(level):
        return (
            "everyone"
            if level["everyone"]
            else "; ".join(f"{len(level[key])} {key}" for key in LISTS if level[key]) or "nobody"
        )

    return {level: word(doc[level]) for level in LEVELS}
