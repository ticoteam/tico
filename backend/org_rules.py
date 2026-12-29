"""Org rules (docs/dev/rules-plan.md §1, §5, §6): one sentence each, internal (between teammates) or external (what someone outside
requires of us). A rule says who follows it and, for an internal rule, with whom. Due dates live in backend/rule_due.py.

- Records: `org_rules` (its From, `source_entity_id`, is an organization entity: a rule source, see
  backend/entities/store.py), and `org_rule_holds` (the checks Decide runs on outputs fill it; nothing reads it yet).
  A rule with a `toward_scope` is structured: backend/entities/rules.py checks it in code, and `matching` skips it.
- Matching: `matching(c, author, recipients)` is the active rules that apply to one write. Groups are read through
  `people.group_chain`, so a nested group counts; `all_bots` covers any bot, including one made later. With is empty
  (any output) or names a recipient.
- Permissions: a bot suggests and never accepts, edits or retires. The owner and admins manage every rule. A lead of a
  group in Who, and whoever manages a bot in Who (its operator, its owners, or a person above it on the chart, as
  `Auth.bot_manager` says), manage the rules that name them. Everyone rules are the owner's and admins' alone. A party
  named in With reads a rule and cannot edit it.
- Visibility: every teammate reads every sentence and From. A quote shows only where its file is readable
  (backend/files.py `file_visible`), checked on every response, a replayed one included; otherwise the cite is
  {hidden: true}. A write's stored response carries no quote; the route reads the rule again after the write.
- Every write: one permission check, an audit_log row (`org_rule:<id>`, actor, via) and an event.
- A bot's settings (write audience, mail, spend, turns, task caps, the fixed limits) are read-only sentences on its
  Rules tab and in `--mine`. They are read from the modules that hold them and never stored as rules.
- Checked exactly: a rule may carry one stateless typed check (`exact_check`, `exact_check_in`): an allow list or a
  dollar cap on one action, adopted with exact params. `exact_broken` judges one action's params against it, and
  org_rule_check.exact_check runs it for a write; the sentence stays the rule people read.
- History (`history`): its versions from audit_log and the holds of it from its last 30 days the caller may read,
  each paged by its own cursor.
- Adopting a suggestion by OK (`ask_ok`, `ok_given`): a suggestion an agent makes in a run on a "Make this a rule" task
  is bound to that task (its `org_rule.added` event). From that run it asks one person who may add it and reads the
  task to OK exactly that version (task_asks subject `rule:<id>`, line OK_LINE); a revised draft replaces the last ask
  on the task. Their OK accepts it as them, with their own rights, only on its bound task.
- The constitution (`ensure_constitution`): a locked doc made once, recorded and read by its id (docs.CONSTITUTION_KEY),
  its path reserved; only people change a locked doc (backend/docs.py).

Unversioned and idempotent (`ensure`), like backend/rule_due.py.
"""

import json
from copy import deepcopy
from types import SimpleNamespace
from datetime import timedelta
from typing import Literal

from fastapi import Query, Request
from pydantic import Field

from . import audit_log
from . import bot_access as A
from . import groups as G
from . import hubdb as H
from . import people as P
from . import read_cache
from . import row_clock
from . import rule_due as D
from . import task_caps
from . import teammate_access as TA
from .models import Contract
from .entities import store as ES
from .store import Problem
from .api_contract import api_v2
from . import api_routing
from .deps import Injected

KINDS = ("internal", "external")
SOURCE_KINDS = ("vendor", "customer", "government", "other")
IF_BROKEN = ("block", "escalate", "warn")
STATUSES = ("suggested", "active", "retired")
TEXT_MAX = 1000
DESCRIPTION_MAX = 2000
NAME_MAX = 200
LIST_DEFAULT = 50
LIST_MAX = 100
DUE_LIST_MAX = 200
BOT_LIST_MAX = 50  # the rules a bot's tab shows per kind, per page (a page also stops at LIST_BYTES)
LIST_BYTES = 200_000  # the serialized size one page of rules may reach; a page always holds at least one row
SCOPE_MAX = 100  # the names one Who or With may hold, in all
DUE_PER_RULE = 20  # the due dates a rule's view names; the rest are counted (`due_more`)
SETTINGS_TASK_CAPS = 20  # the task limits a bot's settings name; the rest are counted
SCOPE_KEYS = ("everyone", "all_bots", "groups", "bots", "people", "names")
EXACT_KINDS = ("allow_list", "max_usd")
EXACT_NAME_MAX = 200  # an action's or a field's name
EXACT_VALUES_MAX = 100  # the values one allow list holds
EXACT_VALUE_MAX = 300
EXACT_USD_MAX = 1_000_000_000
HISTORY_DAYS = 30
HISTORY_PAGE = 50
OK_SUBJECT = "rule:"  # task_asks subject of a suggestion's OK
OK_LINE = "Approve this rule"  # the ask's line; the rule itself is in the bound preview


# ----------------------------------------------------------------------------- small helpers
def _text(value, limit, what):
    text = " ".join(str(value or "").split())
    if not text:
        raise Problem("validation", f"Write the {what} in one sentence", 422)
    if len(text) > limit:
        raise Problem("validation", f"Keep the {what} under {limit} characters", 422)
    return text


def _long(value, limit, what):
    text = str(value or "").strip()
    if len(text) > limit:
        raise Problem("validation", f"Keep the {what} under {limit} characters", 422)
    return text


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _has(scope):
    return bool(scope) and bool(
        scope.get("everyone")
        or scope.get("all_bots")
        or scope.get("groups")
        or scope.get("bots")
        or scope.get("people")
    )


WHERE_MAX = 20  # terms one rule's `where` may name
WHERE_THREAD_CHARS = 100


def _where_terms(c, value):
    """A rule's `where` as stored: `thread:<id>` (a conversation's id), `team:<group>` (by its id or name, resolved to
    the group's id), `kind:dm`, `kind:ask` (a bot's question to a person on a task) and `has_outside_members`. Any other term is refused, never kept: a rule that silently
    matched nothing would look like a rule that never fires."""
    if not value:
        return []
    if not isinstance(value, list) or len(value) > WHERE_MAX:
        raise Problem("validation", f"Where is a list of up to {WHERE_MAX} terms", 422)
    ctx, out = None, []
    for raw in value:
        text = str(raw or "").strip()
        head, sep, rest = text.partition(":")
        rest = rest.strip()
        if text in ("has_outside_members", "kind:dm", ASK, TASK_FOR_PERSON):
            term = text
        elif head == "thread" and sep and rest and len(rest) <= WHERE_THREAD_CHARS:
            term = "thread:" + rest
        elif head == "team" and sep and rest:
            ctx = ctx or _ctx(c)
            term = "team:" + _resolve(ctx, rest, ("group",))[1]
        else:
            raise Problem(
                "validation",
                f"Where takes thread:<id>, team:<group>, kind:dm, kind:ask, kind:task_for_person or has_outside_members, not {text or raw}",
                422,
            )
        if term not in out:
            out.append(term)
    if TASK_FOR_PERSON in out and len(out) > 1:
        raise Problem("validation", "kind:task_for_person cannot be combined with other Where terms", 422)
    return out


# A `where` term: a bot's question to a person on a task (task_rule_gate.TaskRules.check marks its place `ask`). Only
# that write meets it: no chat reply, comment or note does.
ASK = "kind:ask"
ASKS_ONLY = json.dumps([ASK], sort_keys=True, separators=(",", ":"))  # such a rule's where_terms, as `_json` stores it
# A `where` term: a bot filing a task for a person (backend/task_creation_rule.py). Never matched by ordinary
# org_rule_check holds: evaluated on its dedicated server-owned create path returning 422 ask_refused with zero holds.
TASK_FOR_PERSON = "kind:task_for_person"
TASK_FOR_PERSON_ONLY = json.dumps([TASK_FOR_PERSON], sort_keys=True, separators=(",", ":"))


def asks_only(terms):
    """Whether a rule's `where` is met only by a bot's question to a person: no live reply is ever checked by it."""
    return bool(terms) and all(term == ASK for term in terms)


def task_for_person_only(terms):
    """Whether a rule's `where` is met only by the server-owned bot->person task creation gate."""
    return bool(terms) and all(term == TASK_FOR_PERSON for term in terms)


def _exact_name(value, what):
    text = str(value or "").strip() if isinstance(value, str) else ""
    if not text or len(text) > EXACT_NAME_MAX:
        raise Problem("validation", f"A typed check names its {what} in up to {EXACT_NAME_MAX} characters", 422)
    return text


def _exact_value(value):
    return " ".join(str(value).split()).casefold()


def exact_check_in(value):
    """A typed check as stored, or None for none (`{}` or null): {kind: allow_list, action, field, values} or {kind:
    max_usd, action, field, max_usd}. Its params are exact: any other key, or a value of the wrong type, is refused, never
    dropped, so the check people OK'd is the check that runs. Allow-list values are kept trimmed and casefolded."""
    if not value:
        return None
    if not isinstance(value, dict) or value.get("kind") not in EXACT_KINDS:
        raise Problem("validation", "A typed check is an allow_list or a max_usd", 422)
    keys = {"kind", "action", "field", "values" if value["kind"] == "allow_list" else "max_usd"}
    if set(value) != keys:
        raise Problem("validation", "A typed check takes exactly " + ", ".join(sorted(keys)), 422)
    out = {
        "kind": value["kind"],
        "action": _exact_name(value["action"], "action"),
        "field": _exact_name(value["field"], "field"),
    }
    if value["kind"] == "allow_list":
        raw = value["values"]
        if not isinstance(raw, list) or not 0 < len(raw) <= EXACT_VALUES_MAX:
            raise Problem("validation", f"An allow list holds 1 to {EXACT_VALUES_MAX} values", 422)
        values = []
        for item in raw:
            if not isinstance(item, str) or not item.strip() or len(item) > EXACT_VALUE_MAX:
                raise Problem("validation", f"Each allowed value is text of up to {EXACT_VALUE_MAX} characters", 422)
            if _exact_value(item) not in values:
                values.append(_exact_value(item))
        out["values"] = values
    else:
        cap = value["max_usd"]
        if isinstance(cap, bool) or not isinstance(cap, (int, float)) or not 0 <= cap <= EXACT_USD_MAX:
            raise Problem("validation", f"max_usd is a number of dollars from 0 to {EXACT_USD_MAX}", 422)
        out["max_usd"] = cap
    return out


def exact_broken(check, action, params):
    """Why one action's params break a typed check, or None when they keep it or the check is about another action.
    Stateless: it reads only its arguments. A value it cannot read (missing, or not a number for a cap) breaks it."""
    if not check or check["action"] != action:
        return None
    field = check["field"]
    value = (params or {}).get(field)
    if check["kind"] == "max_usd":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return f"{field} is not given in dollars"
        # NaN compares false, so it never passes
        return None if value <= check["max_usd"] else f"{field} {value:g} is over ${check['max_usd']:g}"
    items = value if isinstance(value, list) else [] if value is None else [value]
    if not items:
        return f"{field} is not given"
    for item in items:
        if (
            not isinstance(item, (str, int, float))
            or isinstance(item, bool)
            or _exact_value(item) not in check["values"]
        ):
            return f"{field} {item} is not on the list"
    return None


def _where_hits(terms, place):
    """Whether a write's place meets a rule's `where`. No terms: every write. Otherwise one term must hold, and a write
    with no place (a task, a mail) meets none."""
    if not terms:
        return True
    if not place:
        return False
    for term in terms:
        if term == "has_outside_members":
            hit = bool(place.get("outside"))
        elif term == "kind:dm":
            hit = place.get("kind") == "dm"
        elif term == ASK:
            hit = bool(place.get("ask"))
        elif term == TASK_FOR_PERSON:
            hit = bool(place.get("task_for_person"))
        elif term.startswith("thread:"):
            # A sub-thread's write is in its root's thread too: a rule on the root names its sub-threads.
            wanted = term[len("thread:") :]
            hit = bool(wanted) and wanted in (place.get("thread"), place.get("root"))
        elif term.startswith("team:"):
            hit = term[len("team:") :] in (place.get("teams") or ())
        else:
            hit = False
        if hit:
            return True
    return False


def _row(r):
    d = dict(r)
    d["who"] = json.loads(d.pop("who") or "{}")
    d["with"] = json.loads(d.pop("with_scope") or "{}")
    d["where"] = json.loads(d.pop("where_terms", None) or "[]")
    d["cite"] = json.loads(d.pop("cite") or "null")
    # The From is the entity it names; the API keeps calling it source_id.
    d["source_id"] = d.pop("source_entity_id", None)
    d["toward_scope"] = json.loads(d.get("toward_scope") or "[]")
    d["exact_check"] = json.loads(d.get("exact_check") or "null")
    return d


def _get(c, rule_id):
    r = c.execute("SELECT * FROM org_rules WHERE id=?", (rule_id,)).fetchone()
    if not r:
        raise Problem("not_found", f"There is no rule {rule_id}", 404)
    return _row(r)


def _core(row):
    """The stored fields an audit row keeps (the derived views are not stored)."""
    keep = (
        "id",
        "kind",
        "text",
        "description",
        "source_id",
        "cite",
        "who",
        "with",
        "where",
        "if_broken",
        "reviewer",
        "exact_check",
        "status",
        "version",
    )
    return {k: row.get(k) for k in keep}


def _via(who):
    return who.via or H.VIA.get() or "api"


def redact_audit(c, auth, who, found):
    """The audit rows of org rules (backend/audit_log.py `rows`), with each cite's quote shown only where the reader may
    read its file now, as `view` shows it. Changed in place: `before` and `after` of each row."""
    memo, hidden, proofs = {}, {}, {}
    for item in found:
        if not str(item.get("object") or "").startswith("org_rule:"):
            continue
        for key in ("before", "after"):
            snap = item.get(key)
            if isinstance(snap, dict) and snap.get("due") and _due_hidden(c, auth, who, snap["due"], hidden):
                # A date of a task the reader does not read: only which date it was.
                due = snap["due"]
                item[key] = {"due": due["id"] if isinstance(due, dict) else due}
                continue
            if isinstance(snap, dict) and snap.get("due"):
                # A mark's proof as the reader reads it now: a file or email they cannot open loses its ref.
                if snap.get("proof"):
                    snap["proof"] = D.proof_view(c, auth, who, snap["proof"], proofs)
                if isinstance(snap["due"], dict) and snap["due"].get("history"):
                    snap["due"] = _shown_due(c, auth, who, snap["due"], proofs)
            cite = snap.get("cite") if isinstance(snap, dict) else None
            if not cite:
                continue
            snap["cite"] = _cite(c, auth, who, cite, memo)


def _due_hidden(c, auth, who, due, memo):
    """Whether an audit snapshot's due date (its view, or its id) belongs to a task `who` does not read. A view says
    which task it had then (a date moves between tasks in place, keeping its id); an id alone is read as it is now."""
    if isinstance(due, dict) and "task_id" in due:
        task_id = due["task_id"]
    else:
        due_id = due.get("id") if isinstance(due, dict) else due
        task_id = (D.one(c, str(due_id or "")) or {}).get("task_id")
    if not task_id:
        return False
    if task_id not in memo:
        memo[task_id] = not D.readable(c, auth, who, [{"task_id": task_id}])
    return memo[task_id]


def _audit(c, actor, rule_id, before, after, who):
    audit_log.write(c, actor, "org_rule:" + rule_id, before, after, _via(who))


def _event(c, actor, action, rule_id, detail=None):
    H.event(c, actor, "org_rule." + action, "org_rule:" + rule_id, detail or {})


def _due_task(*rows):
    """A due date's task (and the one it had, when moved) for its event: the events view shows a row that names a task
    only to that task's readers."""
    tasks = [r["task_id"] for r in rows if r and r.get("task_id")]
    out = {"task_id": tasks[-1]} if tasks else {}
    if len(set(tasks)) > 1:
        out["was_task_id"] = tasks[0]
    return out


def _save(c, rule_id, status=None, extra=None):
    """One UPDATE that bumps the version: the fields `extra` names, and the status when given."""
    sets, values = ["version=version+1", "updated_at=?"], [H.now()]
    if status:
        sets.append("status=?")
        values.append(status)
    for key, value in (extra or {}).items():
        sets.append(f"{key}=?")
        values.append(value)
    c.execute(f"UPDATE org_rules SET {', '.join(sets)} WHERE id=?", (*values, rule_id))


def _check_version(row, version):
    if version is not None and int(version) != int(row["version"]):
        raise Problem(
            "conflict",
            f"The rule changed since you opened it (version {row['version']}, not {version}); "
            "reload it and make your change again",
            409,
            extra={"version": row["version"]},
        )


def _page(rows, cursor, limit, render=None):
    """One page: at most `limit` rows and at most LIST_BYTES of JSON, whichever comes first. `render` turns a chunk of
    rows into their views (the chunk is at most `limit` rows, so one lookup serves it). `next_cursor` is the offset of
    the first row not on the page; a page always holds one row, so a list cannot stall on a large one."""
    try:
        start = int(cursor or 0)
        if start < 0:
            raise ValueError
    except ValueError:
        raise Problem("validation", "That cursor is not valid", 422) from None
    chunk = rows[start : start + limit]
    items = render(chunk) if render else chunk
    out, used = [], 0
    for item in items:
        size = len(json.dumps(item, ensure_ascii=False, default=str).encode())
        if out and used + size > LIST_BYTES:
            break
        out.append(item)
        used += size
    end = start + len(out)
    return out, (str(end) if end < len(rows) else None)


def _limit(value, default=LIST_DEFAULT, cap=LIST_MAX):
    try:
        n = int(value or default)
    except (TypeError, ValueError):
        raise Problem("validation", "limit is a whole number", 422) from None
    return max(1, min(n, cap))


# ----------------------------------------------------------------------------- the roster and names
def _bot_rows(c):
    return read_cache.rows(c, row_clock.BOTS)


_CTX_PARTS = {
    "roster": lambda ctx: G._roster(ctx.c, shared=True),
    "configs": lambda ctx: G._configs(ctx.c),
    "people": lambda ctx: ctx["roster"].get("people") or [],
    # Reversed: the first of two entries with one id names it.
    "person_names": lambda ctx: {p["id"]: p.get("name") or p["id"] for p in reversed(ctx["people"])},
    "groups": lambda ctx: {gid: g.get("name") or gid for gid, g in (ctx["roster"].get("org_groups") or {}).items()},
    "bots": lambda ctx: {r["id"]: r["display_name"] or r["slug"] for r in _bot_rows(ctx.c)},
    "bot_slugs": lambda ctx: {r["slug"]: r["id"] for r in _bot_rows(ctx.c)},
    "sources": lambda ctx: {
        r["id"]: {"id": r["id"], "name": r["name"], "kind": r["kind"]} for r in ES.rule_sources(ctx.c)
    },
}


class _Ctx(dict):
    """The roster and names one request reads its rules with. Each part (_CTX_PARTS) is read when first asked by key,
    because every write is matched against the rules by the roster alone: reading every bot and every rule source there
    was the slowest statement of a message. The parts are neutral rows, shared for the snapshot (read_cache), so nothing
    changes them. What a caller adds for its own reader (`led_by`, `readable`, `bound`) stays on this context alone."""

    def __init__(self, c):
        super().__init__()
        self.c = c

    def __bool__(self):
        return True  # `ctx or _ctx(c)`: a context nothing was read from yet is still the caller's

    def __missing__(self, part):
        build = _CTX_PARTS[part]
        value = self[part] = read_cache.value(self.c, ("org_rules_ctx", part), lambda: build(self), shared=True)
        return value


def _ctx(c):
    return _Ctx(c)


def _person_name(ctx, pid):
    return ctx["person_names"].get(pid, pid)


def _scope_view(ctx, scope, *, flags=True):
    out = {
        "groups": [{"id": g, "name": ctx["groups"].get(g, g)} for g in scope.get("groups", [])],
        "bots": [{"id": b, "name": ctx["bots"].get(b, b)} for b in scope.get("bots", [])],
        "people": [{"id": p, "name": _person_name(ctx, p)} for p in scope.get("people", [])],
    }
    if flags:
        out = {"everyone": bool(scope.get("everyone")), "all_bots": bool(scope.get("all_bots")), **out}
    return out


def _one_hit(hits, text, what):
    unique = sorted(set(hits))
    if len(unique) > 1:
        raise Problem("ambiguous", f"{text} is more than one {what}: use the {what}'s id", 400)
    return unique[0] if unique else None


def _find_group(ctx, text):
    t = text.casefold()
    return _one_hit(
        [gid for gid, name in ctx["groups"].items() if gid == text or str(name).casefold() == t], text, "group"
    )


def _find_person(ctx, text):
    t = text.casefold()
    return _one_hit(
        [
            p["id"]
            for p in ctx["people"]
            if p["id"] == text or str(p.get("name") or "").casefold() == t or str(p.get("email") or "").casefold() == t
        ],
        text,
        "person",
    )


def _find_bot(ctx, text):
    t = text.casefold()
    return _one_hit(
        [
            ident
            for ident, name in ctx["bots"].items()
            if ident == text or ctx["bot_slugs"].get(text) == ident or str(name).casefold() == t
        ],
        text,
        "bot",
    )


_FINDERS = {"group": _find_group, "person": _find_person, "bot": _find_bot}
_PREFIXES = (("group:", "group"), ("bot:", "bot"), ("person:", "person"), ("human:", "person"))


def _resolve(ctx, text, kinds=("group", "person", "bot")):
    """One teammate named in a Who, With or filter, as (kind, id). A `group:`, `person:` (or `human:`) or `bot:` prefix says
    which kind it is, and must be one of `kinds`. A bare name must match one teammate, of one kind: a name that is a group
    and a bot is ambiguous (400) until it carries a prefix."""
    text = str(text or "").strip()
    for prefix, kind in _PREFIXES:
        if text.startswith(prefix):
            if kind not in kinds:
                raise Problem("validation", f"{text} names a {kind}, and this takes {' or '.join(kinds)}", 422)
            name = text[len(prefix) :].strip()
            found = _FINDERS[kind](ctx, name)
            if not found:
                raise Problem("not_found", f"Unknown {kind}: {name}", 404)
            return kind, found
    hits = [(kind, found) for kind in kinds for found in [_FINDERS[kind](ctx, text)] if found]
    if len(hits) > 1:
        raise Problem(
            "ambiguous",
            f"{text} is a "
            + " and a ".join(kind for kind, _ in hits)
            + "; write "
            + " or ".join(f"{kind}:{text}" for kind, _ in hits),
            400,
        )
    if not hits:
        raise Problem("not_found", f"Unknown {'/'.join(kinds)}: {text}", 404)
    return hits[0]


def _strip(text, prefix):
    return text[len(prefix) :] if text.startswith(prefix) else text


def scope_in(c, value, *, flags):
    """A Who or With as the API takes it, stored as ids. Each list names a group, person or bot by id or name (with an
    optional `bot:`, `human:` or `person:` prefix); `names` takes any of them (a group, then a person, then a bot).
    Who may say everyone and all_bots; With may not. Anything unknown is refused, never kept."""
    raw = value if isinstance(value, dict) else {}
    unknown = sorted(set(raw) - set(SCOPE_KEYS))
    if unknown:
        raise Problem("validation", f"Unknown field {unknown[0]} in who or with", 422)
    if not flags and (raw.get("everyone") or raw.get("all_bots")):
        raise Problem("validation", "With names teammates: not everyone or all bots", 422)
    ctx = _ctx(c)
    out = {
        "everyone": bool(raw.get("everyone")) if flags else False,
        "all_bots": bool(raw.get("all_bots")) if flags else False,
        "groups": [],
        "bots": [],
        "people": [],
    }

    def add(kind, found):
        key = {"group": "groups", "bot": "bots", "person": "people"}[kind]
        if found not in out[key]:
            out[key].append(found)

    for field, kinds in (("groups", ("group",)), ("people", ("person",)), ("bots", ("bot",)), ("names", None)):
        for text in raw.get(field) or []:
            kind, found = _resolve(ctx, text, kinds or ("group", "person", "bot"))
            add(kind, found)
    if out["everyone"]:
        out["groups"], out["bots"], out["people"] = [], [], []
    for key in ("groups", "bots", "people"):
        out[key] = sorted(out[key])
    if len(out["groups"]) + len(out["bots"]) + len(out["people"]) > SCOPE_MAX:
        raise Problem("validation", f"Keep one Who or With to {SCOPE_MAX} names", 422)
    return out


def owner_actor(c, value):
    """A due date's owner as an actor: `bot:<id>` or `human:<id>`, given by id or name."""
    text = str(value or "").strip()
    if not text:
        raise Problem("validation", "Say who owns the due date", 422)
    kind, found = _resolve(_ctx(c), text, ("person", "bot"))
    return ("human:" if kind == "person" else "bot:") + found


def who_key(c, actor, ctx=None):
    """A teammate as the matcher reads it: its bot id or person id, and the groups it is in (nested ones too)."""
    ctx = ctx or _ctx(c)
    roster = ctx["roster"]
    kind, _, ident = str(actor or "").partition(":")
    if kind == "bot":
        team = "" if ident in G.SYSTEM_BOTS else P.team_of(ident, ctx["configs"], roster)
        return {"bot": ident, "person": None, "chain": P.group_chain(team, roster) if team else []}
    if kind in ("human", "person"):
        team = (P.person(ident, roster) or {}).get("team")
        return {"bot": None, "person": ident, "chain": P.group_chain(team, roster) if team else []}
    return {"bot": None, "person": None, "chain": []}


def _hits(scope, key):
    """Whether a teammate is named by a Who or With scope: everyone, all bots, its bot, its person, or a group it is in."""
    if scope.get("everyone"):
        return True
    if scope.get("all_bots") and key["bot"]:
        return True
    if key["bot"] and key["bot"] in scope.get("bots", ()):
        return True
    if key["person"] and key["person"] in scope.get("people", ()):
        return True
    return bool(set(key["chain"]) & set(scope.get("groups", ())))


ACTIVE_SQL = "SELECT * FROM org_rules WHERE status='active' ORDER BY created_at, id"


def _build_active(c, statement):
    rows = tuple(c.execute(statement))
    # Compare the stored JSON exactly as the indexed existence checks do, including legacy encodings.
    terms = frozenset(row["where_terms"] for row in rows) - {TASK_FOR_PERSON_ONLY}
    return tuple(_row(row) for row in rows), terms


def _active_data(c):
    return row_clock.active_rules(c, ACTIVE_SQL, _build_active)


def _active(c):
    return [deepcopy(row) for row in _active_data(c)[0]]


_default_active = _active


def active_shared(c):
    """Active rules in order for read-only use, honoring the same overrides as mutable reads."""
    if _active is not _default_active:
        return _active(c)
    return _active_data(c)[0]


def any_active(c, ask=False):
    """Task creation has its own gate. An ask-only rule applies only to a bot's question to a person."""
    terms = _active_data(c)[1]
    return bool(terms) if ask else any(term != ASKS_ONLY for term in terms)


def any_where(c):
    """Whether a rule in force names a place (`where`): a write's place is read only then."""
    return any(term != "[]" for term in _active_data(c)[1])


def task_creation_rules(c, author, recipient):
    """Active internal/company task-creation rules (`kind:task_for_person`) matching `author` (bot) and `recipient`
    (human) for the dedicated server-owned task-creation gate (backend/task_creation_rule.py)."""
    rows = _active_data(c)[0]
    if not any(TASK_FOR_PERSON in (row.get("where") or ()) for row in rows):
        return []
    ctx = _ctx(c)
    author_key = who_key(c, author, ctx)
    recipient_key = who_key(c, recipient, ctx)
    out = []
    for row in rows:
        if row["toward_scope"] or TASK_FOR_PERSON not in (row.get("where") or ()):
            continue
        if not _hits(row["who"], author_key):
            continue
        if _has(row["with"]) and not _hits(row["with"], recipient_key):
            continue
        out.append(deepcopy(row))
    return out


def matching(c, author, recipients=(), place=None):
    """The active rules that apply to one write: the author is in Who, With is empty or names a recipient, and Where is
    empty or meets the write's place (`place`, from org_rule_check.place_for). With no rule in force it reads nothing
    more; the recipients are looked up only once a rule's Who names the author."""
    if not any_active(c, ask=bool((place or {}).get("ask"))):
        return []
    ctx = _ctx(c)
    author_key = who_key(c, author, ctx)
    keys = None
    out = []
    for row in _active_data(c)[0]:
        # A structured rule (toward_scope) is checked in code by backend/entities/rules.py; the judge never reads it.
        if row["toward_scope"] or TASK_FOR_PERSON in (row.get("where") or ()):
            continue
        if not _hits(row["who"], author_key) or not _where_hits(row["where"], place):
            continue
        if _has(row["with"]):
            keys = [who_key(c, r, ctx) for r in recipients] if keys is None else keys
            if not any(_hits(row["with"], k) for k in keys):
                continue
        out.append(deepcopy(row))
    return out


def _names(rule, key):
    """Whether a rule's Who names a teammate, and whether its With does (an empty With names no one). The one check
    `applies_to` and `teammate_rules` both read, so the two cannot drift apart."""
    return _hits(rule["who"], key), _has(rule["with"]) and _hits(rule["with"], key)


def applies_to(c, bot, rules, ctx=None):
    """The rules a bot reads as its own: those whose Who names it, and those whose With names it.
    Excludes `kind:task_for_person` (phrased as a server-side refusal condition, not a norm to follow)."""
    key = who_key(c, "bot:" + bot, ctx)
    return [r for r in rules if TASK_FOR_PERSON not in (r.get("where") or ()) and any(_names(r, key))]


def followed_by(c, bot, rules, ctx=None):
    """Active rules this bot itself must follow (Who only — excludes rules where another actor targets this bot via With,
    and excludes `kind:task_for_person` server-side refusal conditions)."""
    key = who_key(c, "bot:" + bot, ctx)
    return [r for r in rules if TASK_FOR_PERSON not in (r.get("where") or ()) and _names(r, key)[0]]


# ----------------------------------------------------------------------------- permissions
def _led(ctx, actor):
    """The groups this actor leads, read once per context (a list of rules asks once per rule)."""
    led_by = ctx.setdefault("led_by", {})
    if actor not in led_by:
        roster, configs = ctx["roster"], ctx["configs"]
        led = set()
        for gid in ctx["groups"]:
            lead = G.lead_of(gid, roster, configs)
            if lead and task_caps.actor(lead) == actor:
                led.add(gid)
        led_by[actor] = led
    return led_by[actor]


def may_manage(c, auth, who, scope, ctx=None):
    """Accept, edit, retire, skip, and add or change due dates: the owner, admins, a lead of a group in Who, a manager of a
    bot in Who (`Auth.bot_manager`: its operator and owners, and a person above it). Never a bot. Everyone rules are the
    owner's and admins' alone. A conversation member of a bot is not its manager."""
    if who.role == "bot":
        return False
    if auth.bot_admin(who):
        return True
    if who.role != "human" or scope.get("everyone"):
        return False
    if set(scope.get("groups") or ()) & _led(ctx or _ctx(c), who.actor):
        return True
    return any(auth.bot_manager(c, who, slug) for slug in scope.get("bots") or ())


def _check_manage(c, auth, who, scope, ctx=None):
    if not may_manage(c, auth, who, scope, ctx):
        raise Problem(
            "forbidden",
            "Only the owner, an admin, a lead of a group in Who or an owner of a bot in Who changes this rule",
            403,
        )


# ----------------------------------------------------------------------------- views
def _cite_visible(c, auth, who, row, memo):
    """Whether a cite of this file shows its quote to `who`: they may read the file now. The Rules Owner reads it as the people
    its run answers would (counsel.cite_readers), so a quote never enters a run whose asker could not read the file."""
    from . import counsel
    from . import files as F

    if not row:
        return False
    if not counsel.is_counsel(who):
        return F.file_visible(c, auth, who, row, memo.setdefault("files", {}))
    if "readers" not in memo:
        memo["readers"] = counsel.cite_readers(c, auth, who)
    return bool(memo["readers"]) and all(
        F.file_visible(c, auth, reader, row, memo.setdefault(reader.actor, {})) for reader in memo["readers"]
    )


def _cite(c, auth, who, cite, memo=None):
    if not cite:
        return None
    from .files import page_ref_denials

    denied = page_ref_denials(c, auth, who, cite)
    if "A deleted page" in denied.values():
        return {"removed": True, "label": "A deleted page"}
    fid, cited = cite.get("file_id"), (memo or {}).get("cited", {})  # a list's cited files, read at once (_prime_cites)
    row = cited[fid] if fid in cited else c.execute("SELECT * FROM bot_files WHERE id=?", (fid,)).fetchone()
    if not _cite_visible(c, auth, who, row, memo if memo is not None else {}):
        return {"hidden": True}
    return {
        "file_id": cite.get("file_id"),
        "version": cite.get("version"),
        "section": cite.get("section"),
        "quote": cite.get("quote"),
    }


def _prime_cites(c, rows, memo):
    """Read together what `_cite` reads for each of these rules: the cited files (None for one that is gone), and the
    pages and tombstones the cites name. `_cite` still decides each cite."""
    from . import files as F

    cites = [r["cite"] for r in rows if r.get("cite")]
    ids = sorted({cite["file_id"] for cite in cites if cite.get("file_id")})
    if not ids:
        return
    found = c.execute(
        f"SELECT id, bot_id, scope, task_id, conversation_id FROM bot_files WHERE id IN {F.ANY_OF}",
        (json.dumps(ids),),
    ).fetchall()
    memo.setdefault("cited", {}).update({**dict.fromkeys(ids), **{r["id"]: r for r in found}})
    pages = F.page_references(cites, c)
    F.deleted_page_refs(c, pages)
    F.prime_visible(c, [*found, *F.page_rows(c, pages).values()])


def _readable_task(c, auth, who, task_id, ctx=None):
    """The task's id when the caller, as it acts (a bot as itself, not only its principal), passes the task read check
    (auth.task, reading no tags), and a Rules Owner run only for a task it carries (counsel.read_refused's scope, as the
    task route applies it); else None: a private clerk task's id is not shown to others. `ctx` keeps the run's carried
    tasks for the rest of the request, so a list reads them once."""
    from . import counsel

    if not task_id:
        return None
    if counsel.is_counsel(who):
        carried = ctx.get("run_tasks") if ctx is not None else None
        if carried is None:
            carried = _run_tasks(c, who)
            if ctx is not None:
                ctx["run_tasks"] = carried
        if task_id not in carried:
            return None
    try:
        auth.task(c, who, task_id, tags=False)
    except Problem:
        return None
    return task_id


def bound_tasks(c, rule_ids):
    """The clerk task of each of these rules that has one, in one read (a list's chunk; `bound_task` for one)."""
    ids = ["org_rule:" + r for r in rule_ids]
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    rows = c.execute(
        f"SELECT target, json_extract(detail,'$.clerk_task') FROM events WHERE action='org_rule.added' "
        f"AND target IN ({marks})",
        ids,
    ).fetchall()
    return {str(target)[len("org_rule:") :]: task for target, task in rows if task}


def _bound_view(c, auth, who, row, ctx):
    """A clerk's draft (`bound`): added only by its OK on its task, whose id (`clerk_task`) only its readers get. A list
    reads its chunk's clerk tasks once (`_renderer` puts them in ctx["bound"]) and checks each task once."""
    if row["status"] != "suggested":
        return {"bound": False, "clerk_task": None}
    known = ctx.get("bound")
    task = (
        known.get(row["id"])
        if known is not None and row["id"] in ctx.get("bound_read", ())
        else bound_task(c, row["id"])
    )
    if not task:
        return {"bound": False, "clerk_task": None}
    readable = ctx.setdefault("readable", {})
    if task not in readable:
        readable[task] = _readable_task(c, auth, who, task, ctx)
    return {"bound": True, "clerk_task": readable[task]}


def view(c, auth, who, row, ctx, dues=None, quote=True, dues_filtered=False):
    """A rule as the caller reads it. `quote=False` is what a write stores: the cite is re-read after the write, so a
    replayed response never carries a quote its file no longer lets the caller see. `dues_filtered`: `dues` holds only
    dates the caller may read already (`_renderer` checks its chunk's at once)."""
    dues = dues if dues is not None else D.views(c, D.live_rows(c, [row["id"]]))
    if not dues_filtered:
        dues = D.readable(c, auth, who, dues)  # a date of a task only to that task's readers
    reviewer = None
    if row["reviewer"]:
        reviewer = {"id": row["reviewer"], "name": _person_name(ctx, row["reviewer"])}
    out = {
        "id": row["id"],
        "kind": row["kind"],
        "text": row["text"],
        "description": row["description"],
        "who": _scope_view(ctx, row["who"]),
        "with": _scope_view(ctx, row["with"], flags=False) if row["kind"] == "internal" else None,
        "where": row["where"],
        "source": ctx["sources"].get(row["source_id"]) if row["source_id"] else None,
        "if_broken": row["if_broken"],
        "reviewer": reviewer,
        "exact_check": row["exact_check"],
        **_bound_view(c, auth, who, row, ctx),
        "status": row["status"],
        "suggested_by": row["suggested_by"],
        "decided_by": row["decided_by"],
        "decided_at": row["decided_at"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "due": [
            {
                "id": d["id"],
                "title": d["title"],
                "basis": d["basis"],
                "due_on": d["due_on"],
                "status": d["status"],
                "repeats": d["repeats"],
                "task_days": d["task_days"],
            }
            for d in dues[:DUE_PER_RULE]
        ],
        "due_more": max(0, len(dues) - DUE_PER_RULE),
        # Whether this caller may accept, edit, retire or add due dates (the UI hides what it can't use).
        "can_edit": row["status"] != "retired" and may_manage(c, auth, who, row["who"], ctx),
    }
    if row.get("cite"):
        out["cite"] = _cite(c, auth, who, row["cite"], ctx.setdefault("cite_memo", {})) if quote else {"pending": True}
    return out


# ----------------------------------------------------------------------------- settings as sentences
PERIOD_WORDS = {"per_30m": "30 minutes", "hourly": "hour", "daily": "day", "weekly": "week", "monthly": "month"}
WINDOW_WORDS = (("turns_per_hour", "hour"), ("turns_per_day", "day"))  # a turn budget's window, in words


def _join(words):
    if len(words) <= 1:
        return "".join(words)
    return ", ".join(words[:-1]) + " and " + words[-1]


def settings_for(c, bot, ctx=None, *, auth=None, who=None):
    """The bot's settings as sentences, read from the modules that hold them. Each is {text, source, edit}; `edit` names
    the page and anchor where the setting is changed, or is null when no one changes it in the product."""
    from . import hubdb as HD
    from . import turn_budgets
    from . import usage_limits

    ctx = ctx or _ctx(c)
    name = ctx["bots"].get(bot, bot)
    out = []

    row = c.execute("SELECT access FROM bot_config WHERE bot=?", (bot,)).fetchone()
    write = A.document(row["access"] if row else None)["write"]
    if write["everyone"]:
        text = f"Everyone can message {name}"
    else:
        names = (
            [ctx["groups"].get(g, g) for g in write["teams"]]
            + [ctx["bots"].get(b, b) for b in write["bots"]]
            + [_person_name(ctx, p) for p in write["people"]]
        )
        text = f"Only {_join(names)} can message {name}" if names else f"Nobody can message {name}"
    out.append({"text": text, "source": "bot_access", "edit": {"page": "bot", "anchor": "access"}})

    from . import channel_hooks
    from .google_workspace import permissions

    mode = (
        channel_hooks.mail().send_policy(c, bot=bot)["mode"] if permissions(c)["send_mail"] else "never"
    )  # the company's Send mail too
    out.append(
        {
            "text": f"{name} "
            + {
                "on_their_own": "sends mail on its own",
                "ask_first": "asks before sending mail",
                "never": "cannot send mail",
            }[mode],
            "source": "mail_settings",
            "edit": {"page": "settings", "anchor": "people"},
        }
    )

    bot_limits_edit = {"page": "limits", "href": f"/limits?scope=bot:{bot}", "path": "/api/v2/limits"}
    company_limits_edit = {"page": "limits", "href": "/limits", "path": "/api/v2/limits"}

    default = usage_limits.company(c)
    limits, source = usage_limits.effective(c, bot, default)
    for key, value in limits.items():
        period = key[:-4]
        if not value:
            continue
        if source.get(period) == "bot":
            out.append(
                {
                    "text": f"Spends up to ${value:g} a {PERIOD_WORDS[period]}",
                    "source": "usage_limits",
                    "edit": bot_limits_edit,
                }
            )
        elif source.get(period) == "company":
            out.append(
                {
                    "text": f"Follows the company limit: up to ${value:g} a {PERIOD_WORDS[period]}",
                    "source": "usage_limits",
                    "edit": company_limits_edit,
                }
            )
    found = usage_limits.pools(c, default)
    for scope in usage_limits.scopes_of(c, bot, default):
        caps = found[scope]
        label = usage_limits.label(c, scope, default)
        pool_edit = (
            company_limits_edit
            if scope == usage_limits.COMPANY
            else {"page": "limits", "href": f"/limits?scope=team:{scope.split(':', 1)[1]}", "path": "/api/v2/limits"}
        )
        for key in usage_limits.KEYS:
            if caps.get(key):
                out.append(
                    {
                        "text": f"Spends up to ${caps[key]:g} a {PERIOD_WORDS[key[:-4]]} across {label}",
                        "source": "usage_limits",
                        "edit": pool_edit,
                    }
                )

    own = turn_budgets.own_for_bot(c, bot)
    shared = turn_budgets.limits(c, bot)
    for key, word in WINDOW_WORDS:
        if not shared[key]:
            continue
        if own[key] is not None:
            text = f"Up to {shared[key]} turns per {word}"
            tb_edit = bot_limits_edit
        else:
            text = f"Team default: {shared[key]} turns per {word}"
            tb_edit = company_limits_edit
        out.append({"text": text, "source": "turn_budgets", "edit": tb_edit})

    all_caps = [
        (receiver, per_day)
        for receiver, per_day in task_caps.for_sender(c, "bot:" + bot)
        if not (
            auth is not None
            and who is not None
            and receiver.startswith("bot:")
            and not auth.visible_bot(c, who, receiver.partition(":")[2])
        )
    ]
    for receiver, per_day in all_caps[:SETTINGS_TASK_CAPS]:
        kind, _, ident = receiver.partition(":")
        who_name = _person_name(ctx, ident) if kind == "human" else ctx["bots"].get(ident, ident)
        text = f"Can't send tasks to {who_name}" if per_day == 0 else f"Up to {per_day} tasks a day to {who_name}"
        out.append({"text": text, "source": "task_caps", "edit": bot_limits_edit})
    more = len(all_caps) - SETTINGS_TASK_CAPS
    if more > 0:
        out.append({"text": f"{more} more task limits", "source": "task_caps", "edit": bot_limits_edit})

    from . import ci_runs

    out.extend(ci_runs.sentences(c))

    out.append(
        {
            "text": f"At most {HD.UNSOLICITED_PER_DAY} unasked messages a day to each person",
            "source": "hubdb",
            "edit": None,
        }
    )
    from . import limits as RL

    chat_cap = RL.ceilings("bot.message", conn=c).get("hr", HD.CAP_PER_HOUR)
    if chat_cap:
        out.append(
            {
                "text": f"{chat_cap} bot-to-bot messages an hour in one chat",
                "source": "hubdb",
                "edit": company_limits_edit,
            }
        )
    return out


# ----------------------------------------------------------------------------- writes
def _if_broken(value):
    if value not in IF_BROKEN:
        raise Problem("validation", "If broken is " + ", ".join(IF_BROKEN), 422)
    return value


def _reviewer(c, value):
    if value in (None, ""):
        return None
    _, pid = _resolve(_ctx(c), value, ("person",))
    return pid


def _source_named(c, value):
    """A From by id or by name (case-insensitive), for the list filter."""
    text = str(value or "").strip()
    rows = ES.rule_source_named(c, text)
    if len(rows) > 1:
        raise Problem("validation", f"{text} is more than one source: use its id", 422)
    if not rows:
        raise Problem("not_found", f"There is no source {text}", 404)
    return str(rows[0]["id"])


def _scope_checked(c, auth, who, value):
    """A Who as written. An Everyone rule is the owner's and admins' alone."""
    scope = scope_in(c, value, flags=True)
    if not _has(scope):
        raise Problem("validation", "Say who follows it: everyone, all bots, a group, a bot or a person", 422)
    if scope["everyone"] and not auth.bot_admin(who):
        raise Problem("forbidden", "Only the owner and admins make a rule Everyone", 403)
    return scope


NO_EXACT_WITH_TOWARD = "A rule checked in code by its toward scope takes no typed check"


def _exact_fits(toward, check):
    """Refuse a typed check on a rule that never runs it: one checked in code (toward scope). Checked on the check a
    rule ends with, on add, edit and accept."""
    if check and toward:
        raise Problem("validation", NO_EXACT_WITH_TOWARD, 422)


def _task_for_person_fits(where, text, if_broken, exact_check, toward_scope=None):
    """Enforce the dedicated Task Creation Rule contract on add and edit: plain-English text <= 500 chars,
    if_broken='warn' or 'block', no exact_check, no toward_scope, and kind:task_for_person alone."""
    if TASK_FOR_PERSON not in (where or ()):
        return
    from . import monitor_core

    if len(where) > 1:
        raise Problem("validation", "kind:task_for_person cannot be combined with other Where terms", 422)
    if len(str(text or "").strip()) > monitor_core.ASK_CHARS:
        raise Problem(
            "validation",
            f"A task creation rule must be at most {monitor_core.ASK_CHARS} characters",
            422,
        )
    if if_broken not in ("warn", "block"):
        raise Problem("validation", "A task creation rule uses if_broken=warn or block", 422)
    if exact_check:
        raise Problem("validation", "A task creation rule does not take an exact_check", 422)
    if toward_scope:
        raise Problem("validation", "A task creation rule does not take a toward_scope", 422)


def _exact_json(value):
    check = exact_check_in(value)
    return _json(check) if check else None


def _structured_terms(toward, applies):
    """A structured rule's toward_scope (its terms, as backend/entities/rules.py reads them) and applies_when (a
    condition on self). A rule with no toward_scope is judged, so it takes no applies_when."""
    from .entities import rules as DR

    terms = [str(t).strip() for t in toward or []]
    try:
        DR.parse_scope(terms)
        if applies:
            DR.parse_condition(applies)
    except DR.ScopeError as exc:
        raise Problem("validation", str(exc), 422) from exc
    if applies and not terms:
        raise Problem("validation", "A rule with a condition needs a toward scope", 422)
    return terms, (str(applies).strip() if applies else None)


def add_rule(c, auth, who, body):
    H._writer(c, who.actor)
    kind = body["kind"]
    if kind not in KINDS:
        raise Problem("validation", "Kind is internal or external", 422)
    text = _text(body.get("text"), TEXT_MAX, "rule")
    description = _long(body.get("description"), DESCRIPTION_MAX, "description")
    source_id = None
    if kind == "external":
        if not body.get("source_id"):
            raise Problem("validation", "An external rule says who it is from: source_id", 422)
        if body.get("with"):
            raise Problem("validation", "With is for internal rules", 422)
        source_id = _source_named(c, body["source_id"])
    elif body.get("source_id"):
        raise Problem("validation", "Only an external rule has a From (source_id)", 422)
    cite = body.get("cite")
    if cite and kind != "external":
        raise Problem("validation", "Only an external rule cites a document", 422)
    if cite and cite.get("file_id") is None:
        raise Problem("validation", "A cite names its file", 422)
    ctx = _ctx(c)
    given = scope_in(c, body.get("who") or {}, flags=True)
    clerk = _bind(c, who)
    if who.role == "bot" and (not _has(given) or clerk):
        # A clerk's draft may name anyone, Everyone too: the person whose OK adds it must be allowed to (decide_rule).
        # The Rules Owner names no Who when no department is named: the suggestion is stored with none, and the owner sets it
        # when they accept (decide_rule refuses an accept with no Who).
        scope = given
    else:
        scope = _scope_checked(c, auth, who, body.get("who") or {})
    with_scope = (
        scope_in(c, body.get("with") or {}, flags=False)
        if kind == "internal"
        else {"groups": [], "bots": [], "people": []}
    )
    where = _where_terms(c, body.get("where"))
    toward, applies = _structured_terms(body.get("toward_scope"), body.get("applies_when"))
    exact_parsed = exact_check_in(body.get("exact_check"))
    _exact_fits(toward, exact_parsed)
    if_broken_val = _if_broken(body.get("if_broken") or "block")
    _task_for_person_fits(where, text, if_broken_val, exact_parsed, toward)
    # A bot's add is a suggestion, and so is a person's add they may not manage (the rule is theirs to suggest). Whoever may
    # manage the rule, Everyone included, makes it active at once.
    status = "active" if who.role != "bot" and may_manage(c, auth, who, scope, ctx) else "suggested"
    now = H.now()
    row = {
        "id": H.new_id(),
        "kind": kind,
        "text": text,
        "description": description,
        "source_id": source_id,
        "cite": _json(cite) if cite else None,
        "who": _json(scope),
        "with_scope": _json(with_scope),
        "where_terms": _json(where),
        "toward_scope": _json(toward),
        "applies_when": applies,
        "if_broken": _if_broken(body.get("if_broken") or "block"),
        "reviewer": _reviewer(c, body.get("reviewer")),
        "exact_check": _exact_json(body.get("exact_check")),
        "questions": _questions_json(body.get("questions")),
        "status": status,
        "suggested_by": who.actor,
        "decided_by": who.actor if status == "active" else None,
        "decided_at": now if status == "active" else None,
        "via": _via(who),
        "version": 1,
        "created_at": now,
        "updated_at": now,
    }
    c.execute(
        "INSERT INTO org_rules (id, kind, text, description, source_entity_id, cite, who, with_scope, "
        "where_terms, toward_scope, applies_when, if_broken, reviewer, exact_check, questions, status, suggested_by, "
        "decided_by, decided_at, via, version, created_at, updated_at) VALUES (:id, :kind, :text, :description, "
        ":source_id, :cite, :who, :with_scope, :where_terms, :toward_scope, :applies_when, :if_broken, :reviewer, "
        ":exact_check, :questions, :status, "
        ":suggested_by, "
        ":decided_by, :decided_at, :via, :version, :created_at, :updated_at)",
        row,
    )
    stored = _get(c, row["id"])
    _audit(c, who.actor, row["id"], None, _core(stored), who)
    clerk = clerk if status == "suggested" else None
    _event(
        c, who.actor, "added", row["id"], {"kind": kind, "status": status, **({"clerk_task": clerk} if clerk else {})}
    )
    if clerk:
        _supersede(c, clerk, row["id"])
    return view(c, auth, who, stored, ctx, quote=False)


def edit_rule(c, auth, who, rule_id, body):
    row = _get(c, rule_id)
    if row["status"] == "retired":
        raise Problem("conflict", "A retired rule is not edited", 409)
    if who.role == "bot":
        raise Problem("forbidden", "A bot suggests a change to a rule; a person edits it", 403)
    ctx = _ctx(c)
    _check_manage(c, auth, who, row["who"], ctx)
    changes = {}
    if body.get("who") is not None:
        scope = _scope_checked(c, auth, who, body["who"])
        _check_manage(c, auth, who, scope, ctx)
        changes["who"] = _json(scope)
    _check_version(row, body.get("version"))
    if body.get("text") is not None:
        changes["text"] = _text(body["text"], TEXT_MAX, "rule")
    if body.get("description") is not None:
        changes["description"] = _long(body["description"], DESCRIPTION_MAX, "description")
    if body.get("with") is not None:
        if row["kind"] != "internal":
            raise Problem("validation", "With is for internal rules", 422)
        changes["with_scope"] = _json(scope_in(c, body["with"], flags=False))
    if body.get("if_broken") is not None:
        changes["if_broken"] = _if_broken(body["if_broken"])
    if body.get("questions") is not None:
        changes["questions"] = _questions_json(body["questions"])
    if body.get("reviewer") is not None:
        changes["reviewer"] = _reviewer(c, body["reviewer"])
    if body.get("where") is not None:
        changes["where_terms"] = _json(_where_terms(c, body["where"]))
    if body.get("exact_check") is not None:
        check = _exact_json(body["exact_check"])
        if check != (_json(row["exact_check"]) if row["exact_check"] else None):
            changes["exact_check"] = check
    if body.get("source_id") is not None:
        if row["kind"] != "external":
            raise Problem("validation", "Only an external rule has a From", 422)
        changes["source_entity_id"] = _source_named(c, body["source_id"])
    final_check = json.loads(changes["exact_check"] or "null") if "exact_check" in changes else row["exact_check"]
    _exact_fits(row["toward_scope"], final_check)  # the check the rule ends with
    final_where = json.loads(changes["where_terms"]) if "where_terms" in changes else (row.get("where") or [])
    final_text = changes.get("text", row["text"])
    final_broken = changes.get("if_broken", row["if_broken"])
    _task_for_person_fits(final_where, final_text, final_broken, final_check, row["toward_scope"])
    if not changes:
        return view(c, auth, who, row, ctx, quote=False)
    before = _core(row)
    _save(c, rule_id, extra=changes)
    stored = _get(c, rule_id)
    _audit(c, who.actor, rule_id, before, _core(stored), who)
    _event(c, who.actor, "edited", rule_id, {"fields": sorted(changes)})
    return view(c, auth, who, stored, ctx, quote=False)


def decide_rule(c, auth, who, rule_id, body, action, by_ok=False, decide=None):
    """accept | skip | retire. Accept and skip act on a suggestion; retire on a rule in force. A clerk's draft bound to
    its task is accepted only by its OK there (`by_ok`, ok_given): what was shown is what is added. An accepted Block or
    Escalate rule with questions needs Decide, as on create and edit (`needs_decide`); `decide` is (settings, the
    decision model) as the route has them, else the server's own."""
    row = _get(c, rule_id)
    if who.role == "bot":
        raise Problem("forbidden", "A bot suggests a rule; a person accepts, skips or retires it", 403)
    if action == "accept" and not by_ok and (task := bound_task(c, rule_id)):
        readable = _readable_task(c, auth, who, task)
        raise Problem(
            "conflict",
            "This draft is added by its OK on its task",
            409,
            extra={"task_id": readable} if readable else None,
        )
    if action == "accept" and body.get("who") is None and not _has(row["who"]):
        raise Problem("validation", "Say who follows it: a suggestion with no Who is accepted with one", 422)
    ctx = _ctx(c)
    _check_manage(c, auth, who, row["who"], ctx)
    if action == "accept":
        if row["status"] != "suggested":
            raise Problem("conflict", "Only a suggested rule is accepted", 409)
        scope = _scope_checked(c, auth, who, body["who"]) if body.get("who") is not None else row["who"]
        _check_manage(c, auth, who, scope, ctx)
        _exact_fits(row["toward_scope"], row["exact_check"])  # the check it is accepted with
        _check_version(row, body.get("version"))
        if decide is None:
            from . import judge as B

            decide = (auth.settings, B.primary_engine(auth.settings))
        needs_decide(c, decide[0], decide[1], row.get("questions"), row.get("if_broken"))
        before = _core(row)
        extra = {"decided_by": who.actor, "decided_at": H.now()}
        if scope != row["who"]:
            extra["who"] = _json(scope)
        _save(c, rule_id, status="active", extra=extra)
        event = "accepted"
    elif action == "skip":
        if row["status"] != "suggested":
            raise Problem("conflict", "Only a suggested rule is skipped", 409)
        _check_version(row, body.get("version"))
        before = _core(row)
        _save(c, rule_id, status="retired", extra={"decided_by": who.actor, "decided_at": H.now()})
        event = "skipped"
    else:
        if row["status"] == "retired":
            raise Problem("conflict", "The rule is already retired", 409)
        _check_version(row, body.get("version"))
        before = _core(row)
        _save(c, rule_id, status="retired", extra={"decided_by": who.actor, "decided_at": H.now()})
        event = "retired"
    if action != "accept":
        _withdraw_ok(c, rule_id, "Set aside")  # retired either way: its OK, if any, no longer waits on anyone
    stored = _get(c, rule_id)
    _audit(c, who.actor, rule_id, before, _core(stored), who)
    _event(c, who.actor, event, rule_id, {})
    from . import improve

    improve.settle_native(c, "org_rule", rule_id, action, who.actor)  # the Improve item that proposed it stops waiting
    if action == "retire":
        H.hook(
            c,
            "org_rule.retired",
            rule_id,
            lambda: {
                "id": rule_id,
                "kind": stored["kind"],
                "text": stored["text"],
                "source_id": stored["source_id"],
                "retired_by": who.actor,
            },
            who.actor,
        )
    memo = {}
    due = [_shown_due(c, auth, who, d, memo) for d in D.readable(c, auth, who, D.views(c, D.live_rows(c, [rule_id])))]
    return {"rule": view(c, auth, who, stored, ctx, quote=False), "due": due}


def due_row(c, auth, who, text):
    """A due date from its id, or from a rule that has exactly one due date in force. A date of a task the caller does
    not read is not there for them."""
    found = D.one(c, text)
    if found:
        if not D.readable(c, auth, who, [found]):
            raise Problem("not_found", f"There is no due date {text}", 404)
        return found
    rows = D.readable(c, auth, who, D.live_rows(c, [text]))
    if not rows:
        raise Problem("not_found", f"There is no due date {text}", 404)
    if len(rows) > 1:
        raise Problem("validation", "That rule has more than one due date: give the due date's id", 422)
    return rows[0]


def _due_facts(c, auth, who, body, row=None):
    """The title, basis and task a due date's add or edit sets, as columns: only the ones given. A task is one the
    caller reads (its id, number or label); null or '' takes it off. `row` is the date an edit changes."""
    out = {}
    if body.get("title") is not None:
        title = " ".join(str(body["title"]).split())
        if len(title) > D.TITLE_MAX:
            raise Problem("validation", f"A title is at most {D.TITLE_MAX} characters", 422)
        out["title"] = title
    if body.get("basis") is not None:
        if body["basis"] not in ("", *D.BASES):
            raise Problem("validation", "basis is " + ", ".join(D.BASES) + ", or '' for none", 422)
        out["basis"] = body["basis"]
    if "task_id" in body:
        ident = str(body["task_id"] or "").strip()
        if ident:
            task_id = auth.resolve_task(c, who, ident)
            auth.task(c, who, task_id, tags=False)
            out["task_id"] = task_id
        else:
            out["task_id"] = None
        if row is not None and out["task_id"] == row.get("task_id"):
            del out["task_id"]
    return out


def _check_due_owner(c, auth, who, rule, owner):
    """Who may own a due date: its routine makes the due date's tasks as that owner, outside `task_caps`, so the caller
    names only themselves, a teammate the rule's Who names, or someone they manage (a person below them on the chart,
    a bot they manage). The owner and Admins name anyone."""
    if owner == who.actor or auth.bot_admin(who):
        return
    if _hits(rule["who"], who_key(c, owner)):
        return
    kind, _, ident = owner.partition(":")
    if kind == "human" and auth.manages(c, who, "person", ident):
        return
    if kind == "bot" and auth.bot_manager(c, who, ident):
        return
    raise Problem("forbidden", "A due date's owner is you, a teammate the rule's Who names, or someone you manage", 403)


def add_due(c, auth, who, rule_id, body):
    row = _get(c, rule_id)
    if row["status"] == "retired":
        raise Problem("conflict", "A retired rule takes no due date", 409)
    if who.role == "bot":
        raise Problem("forbidden", "A bot suggests a due date; a person adds it", 403)
    _check_manage(c, auth, who, row["who"])
    first = D.parse_date(body.get("first_due"), "first_due")
    repeats = D.parse_repeats(body.get("repeats"))
    zone = D.parse_zone(body.get("timezone"))
    owner = owner_actor(c, body.get("owner"))
    _check_due_owner(c, auth, who, row, owner)
    facts = _due_facts(c, auth, who, body)
    from . import rule_due_routine as RR

    days = RR.task_days_of(body)
    due_id = D.add(c, who.actor, rule_id, first.isoformat(), repeats, zone, owner, **facts)
    if days is not RR.UNCHANGED and days is not None:
        RR.sync(c, who.actor, D.one(c, due_id), row["text"], days, _via(who))
    after = D.views(c, [D.one(c, due_id)])[0]
    _audit(c, who.actor, rule_id, None, {"due": after}, who)
    _event(c, who.actor, "due_added", rule_id, {"due": due_id, **_due_task(after)})
    return _shown_due(c, auth, who, after)


def edit_due(c, auth, who, due_text, body):
    row = due_row(c, auth, who, due_text)
    if row["retired_at"] or row["ended_on"]:
        raise Problem("not_found", f"There is no due date {due_text}", 404)
    rule = _get(c, row["rule_id"])
    if who.role == "bot":
        raise Problem("forbidden", "A bot suggests a due date change; a person makes it", 403)
    _check_manage(c, auth, who, rule["who"])
    changes = {}
    if body.get("first_due") is not None:
        changes["first_due_on"] = D.parse_date(body["first_due"], "first_due").isoformat()
    if body.get("repeats") is not None:
        changes["repeats"] = D.parse_repeats(body["repeats"])
    if body.get("timezone") is not None:
        changes["timezone"] = D.parse_zone(body["timezone"])
    if body.get("owner") is not None:
        changes["owner"] = owner_actor(c, body["owner"])
        if changes["owner"] != row["owner"]:
            # A changed owner passes the same test as a new one; an owner kept as it is is never asked again.
            _check_due_owner(c, auth, who, rule, changes["owner"])
    changes.update(_due_facts(c, auth, who, body, row))
    from . import rule_due_routine as RR

    days = RR.task_days_of(body)
    if days is RR.UNCHANGED:
        days = RR.current_days(c, row)
    before = D.views(c, [row])[0]
    replaced = (
        changes.get("first_due_on", row["first_due_on"]) != row["first_due_on"]
        or changes.get("repeats", row["repeats"]) != row["repeats"]
    )
    if replaced:
        new_id = D.restart(c, who.actor, row, changes)
    else:
        D.update_in_place(c, row["id"], changes)
        new_id = row["id"]
    # The routine follows the row it now belongs to: the same automation, with this row's days, owner, zone and id.
    if days is not None or row["routine_id"]:
        RR.sync(c, who.actor, D.one(c, new_id), rule["text"], days, _via(who))
    after = D.views(c, [D.one(c, new_id)])[0]
    replaces = row["id"] if replaced else None
    _audit(c, who.actor, rule["id"], {"due": before}, {"due": after}, who)
    _event(c, who.actor, "due_edited", rule["id"], {"due": new_id, "replaces": replaces, **_due_task(before, after)})
    return {**_shown_due(c, auth, who, after), "replaces": replaces}


def remove_due(c, auth, who, due_text):
    row = due_row(c, auth, who, due_text)
    if row["retired_at"]:
        raise Problem("not_found", f"There is no due date {due_text}", 404)
    rule = _get(c, row["rule_id"])
    if who.role == "bot":
        raise Problem("forbidden", "A bot suggests a removal; a person removes a due date", 403)
    _check_manage(c, auth, who, rule["who"])
    if row["ended_on"]:
        # An edit ended this row and started another (replaced_by), which now holds the routine: remove that one.
        later = c.execute("SELECT id FROM rule_due_dates WHERE replaces=?", (row["id"],)).fetchone()
        raise Problem(
            "ended",
            f"Due date {row['id']} was replaced by an edit; remove the one in force",
            409,
            extra={"replaced_by_id": later["id"] if later else None},
        )
    before = D.views(c, [row])[0]
    D.remove(c, row["id"])
    from . import rule_due_routine as RR

    RR.off(c, who.actor, row, _via(who))
    stored = D.one(c, row["id"])
    _audit(c, who.actor, rule["id"], {"due": before}, {"due": D.views(c, [stored])[0]}, who)
    _event(c, who.actor, "due_removed", rule["id"], {"due": row["id"], **_due_task(row)})
    return {"id": row["id"], "retired_at": stored["retired_at"]}


def satisfy_due(c, auth, who, due_text, due_on=None, outcome="met", proof=None, note=""):
    """Mark an occurrence: met (with proof, or without), waived (a person, with a note) or missed. `proof` is
    {kind, ref}: a file the caller can read, a sent email, or an https link."""
    row = due_row(c, auth, who, due_text)
    if row["retired_at"] or row["ended_on"]:
        raise Problem("not_found", f"There is no due date {due_text}", 404)
    rule = _get(c, row["rule_id"])
    if who.actor != row["owner"] and (who.role == "bot" or not may_manage(c, auth, who, rule["who"])):
        raise Problem("forbidden", "Only the due date's owner, or whoever can edit the rule, marks it satisfied", 403)
    if outcome == "waived" and who.role == "bot":
        raise Problem("forbidden", "A person waives a date; a bot says what it found", 403)
    checked = D.check_proof(c, auth, who, proof.get("kind"), proof.get("ref")) if proof else None
    day = D.satisfy(c, who.actor, row, due_on, via="person", outcome=outcome, proof=checked, note=note)
    mark = dict(
        c.execute("SELECT * FROM rule_due_status WHERE due_date_id=? AND due_on=?", (row["id"], day)).fetchone()
    )
    fields = D.mark_fields(mark)
    _audit(c, who.actor, rule["id"], None, {"due": row["id"], "satisfied": day, **fields}, who)
    _event(
        c,
        who.actor,
        "due_satisfied",
        rule["id"],
        {"due": row["id"], "due_on": day, "outcome": fields["outcome"], **_due_task(row)},
    )
    current = D.one(c, row["id"]) or row
    memo = {}
    return {
        "due": _shown_due(c, auth, who, D.views(c, [current])[0], memo),
        "satisfied": day,
        "mark": {
            "due_on": day,
            "satisfied_by": mark["satisfied_by"],
            "satisfied_at": mark["satisfied_at"],
            **fields,
            "proof": D.proof_view(c, auth, who, fields["proof"], memo),
        },
        "state": D.occurrence_state(current["basis"], D.parse_date(day), D.local_today(current["timezone"]), mark),
    }


def add_source(c, who, body):
    H._writer(c, who.actor)
    name = _text(body.get("name"), NAME_MAX, "name")
    kind = body.get("kind")
    if kind not in SOURCE_KINDS:
        raise Problem("validation", "Kind is " + ", ".join(SOURCE_KINDS), 422)
    known = {r["id"] for r in ES.rule_sources(c)}
    row = dict(ES.rule_source_add(c, who.actor, name, kind))
    if row["id"] not in known:
        audit_log.write(c, who.actor, "rule_source:" + row["id"], None, row, _via(who))
        H.event(c, who.actor, "rule_source.added", "rule_source:" + row["id"], {"kind": kind})
    return row


def seed_external(c, who, text, source_name, source_kind):
    """An active external rule the system registers once: an outside obligation Finance tracks, such as a tax filing.
    Everyone sees it and its due dates carry their owners, so no one has to accept it. Found again by its text and its
    source, so a second seed adds nothing. Returns the rule's id."""
    source = add_source(c, who, {"name": source_name, "kind": source_kind})
    found = c.execute(
        "SELECT id FROM org_rules WHERE kind='external' AND text=? AND source_entity_id=?", (text, source["id"])
    ).fetchone()
    if found:
        return str(found["id"])
    scope = {"everyone": True, "all_bots": False, "groups": [], "bots": [], "people": []}
    now = H.now()
    row = {
        "id": H.new_id(),
        "kind": "external",
        "text": text,
        "description": "",
        "source_id": source["id"],
        "cite": None,
        "who": _json(scope),
        "with_scope": _json({"groups": [], "bots": [], "people": []}),
        "where_terms": "[]",
        "if_broken": "warn",
        "reviewer": None,
        "status": "active",
        "suggested_by": who.actor,
        "decided_by": who.actor,
        "decided_at": now,
        "via": _via(who),
        "version": 1,
        "created_at": now,
        "updated_at": now,
    }
    c.execute(
        "INSERT INTO org_rules (id, kind, text, description, source_entity_id, cite, who, with_scope, "
        "where_terms, if_broken, reviewer, status, suggested_by, decided_by, decided_at, via, version, "
        "created_at, updated_at) VALUES (:id, :kind, :text, :description, :source_id, :cite, :who, "
        ":with_scope, :where_terms, :if_broken, :reviewer, :status, :suggested_by, :decided_by, :decided_at, "
        ":via, :version, :created_at, :updated_at)",
        row,
    )
    _audit(c, who.actor, row["id"], None, _core(_get(c, row["id"])), who)
    _event(c, who.actor, "added", row["id"], {"kind": "external", "status": "active"})
    return row["id"]


# The built-in rule "Asks to a person" (Tasks spec "Bots ask people a question with choices", AC-7 and AC-8): added
# once to every team, on, followed by all bots and met only by a bot's question to a person (`kind:ask`). The team edits
# it or turns it off on the Rules page like any rule; the marker stays, so it is never added again.
# It is the judge of ask readability. It only warns: a style rule never stops a question reaching its person (the ask is delivered
# and the bot is told the rule). A team's stored copy still in earlier built-in words is brought up to date by
# migrations 20261116234252_asks_to_a_person_choices_optional and 20261120223442_asks_to_a_person_warns; one the team
# edited keeps its words and its setting.
ASKS_TO_A_PERSON = (
    "A bot's ask or task for a person is in plain words, says in one line why it matters, and uses no Markdown or "
    "file paths. Choices are optional."
)
ASKS_TO_A_PERSON_ADDED = "rules.asks_to_a_person"  # registry_metadata: added once; never again
TASK_FOR_PERSON_TEXT = "It is an FYI or the bot's own work, not real work for the person."
TASK_FOR_PERSON_ADDED = "rules.task_for_person"  # registry_metadata: added once; never again


def ensure_task_creation_rule(c):
    """Add the editable/removable Internal Task Creation Rule once per team, active: its marker is written with it,
    so a rule the team edited, turned off or deleted is left as they left it."""
    if c.execute("SELECT 1 FROM registry_metadata WHERE key=?", (TASK_FOR_PERSON_ADDED,)).fetchone():
        return None
    now = H.now()
    row = {
        "id": H.new_id(),
        "kind": "internal",
        "text": TASK_FOR_PERSON_TEXT,
        "description": "Built in. Checks tasks a bot files for a person and records a warning when the rule is broken.",
        "who": _json({"everyone": False, "all_bots": True, "groups": [], "bots": [], "people": []}),
        "with_scope": _json({"groups": [], "bots": [], "people": []}),
        "where_terms": TASK_FOR_PERSON_ONLY,
        "if_broken": "warn",
        "status": "active",
        "suggested_by": H.TICO_ACTOR,
        "decided_by": H.TICO_ACTOR,
        "decided_at": now,
        "version": 1,
        "created_at": now,
        "updated_at": now,
    }
    c.execute(
        "INSERT INTO org_rules (id, kind, text, description, who, with_scope, where_terms, if_broken, status, "
        "suggested_by, decided_by, decided_at, version, created_at, updated_at) VALUES (:id, :kind, :text, "
        ":description, :who, :with_scope, :where_terms, :if_broken, :status, :suggested_by, :decided_by, :decided_at, "
        ":version, :created_at, :updated_at)",
        row,
    )
    c.execute(
        "INSERT INTO registry_metadata VALUES(?,?)", (TASK_FOR_PERSON_ADDED, _json({"rule": row["id"], "at": now}))
    )
    _event(c, H.TICO_ACTOR, "added", row["id"], {"kind": "internal", "status": "active", "built_in": True})
    return row["id"]


def ensure_builtin(c):
    """Add built-in company rules once per team, active: their markers are written with them, so any rule the team
    edited, turned off or deleted is left as they left it. Returns the Asks-to-a-person rule id when it was added now,
    else None."""
    ensure_task_creation_rule(c)
    if c.execute("SELECT 1 FROM registry_metadata WHERE key=?", (ASKS_TO_A_PERSON_ADDED,)).fetchone():
        return None
    now = H.now()
    row = {
        "id": H.new_id(),
        "kind": "internal",
        "text": ASKS_TO_A_PERSON,
        "description": "Built in. A question a bot asks a person on a task is checked against it before it is asked.",
        "who": _json({"everyone": False, "all_bots": True, "groups": [], "bots": [], "people": []}),
        "with_scope": _json({"groups": [], "bots": [], "people": []}),
        "where_terms": ASKS_ONLY,
        "if_broken": "warn",
        "status": "active",
        "suggested_by": H.TICO_ACTOR,
        "decided_by": H.TICO_ACTOR,
        "decided_at": now,
        "version": 1,
        "created_at": now,
        "updated_at": now,
    }
    c.execute(
        "INSERT INTO org_rules (id, kind, text, description, who, with_scope, where_terms, if_broken, status, "
        "suggested_by, decided_by, decided_at, version, created_at, updated_at) VALUES (:id, :kind, :text, "
        ":description, :who, :with_scope, :where_terms, :if_broken, :status, :suggested_by, :decided_by, :decided_at, "
        ":version, :created_at, :updated_at)",
        row,
    )
    c.execute(
        "INSERT INTO registry_metadata VALUES(?,?)", (ASKS_TO_A_PERSON_ADDED, _json({"rule": row["id"], "at": now}))
    )
    _event(c, H.TICO_ACTOR, "added", row["id"], {"kind": "internal", "status": "active", "built_in": True})
    return row["id"]


CONSTITUTION = """# Constitution

People change this page. Agents read it and never edit it.

## 1. People decide
People make, change and retire rules. An agent suggests a rule, and a person adds it.

## 2. Act, then tell
Agents act on steps that can be undone or that protect the company, and leave a note. They ask first only for spend
over budget, a new payee or bank change, an outgoing send, a signature, a legal commitment, an action that cannot be
undone, and security.

## 3. Say no out loud
A rule that stops something says which rule, why, how to fix it and how to appeal. Nothing is dropped in silence, and
an owner's instruction is never refused in silence.

## 4. Exact where it counts
A limit on money, or on who may receive something, is checked exactly when it can be. The decision model reads the
rest.

## 5. Rules are open
Every teammate reads every rule and its history. Private work stays private.

## Order of law
When two rules disagree, the higher one wins:
1. The law, and orders of a court or an agency
2. This constitution
3. What we agreed with someone outside: contracts and terms
4. Company rules
5. An instruction on a task
"""


def ensure_constitution(c):
    """The constitution, once per company (a completed company's start makes it, whoever owns Rules; "Make this a rule"
    makes sure of it too): Tico's own locked doc, so only people change it (backend/docs.py locks), recorded under
    docs.CONSTITUTION_KEY and read by that id. Its path is reserved; a doc someone put there before keeps it, and the
    constitution goes beside it. A doc a person changed, moved or archived stays as they left it. Returns the doc's id
    when it was made now, else None."""
    from . import docs

    if docs.constitution_id(c):
        return None
    taken = c.execute(
        "SELECT 1 FROM docs WHERE archived=0 AND path=? COLLATE NOCASE", (docs.CONSTITUTION_PATH,)
    ).fetchone()
    path = None if taken else docs.CONSTITUTION_PATH
    doc_id = docs.Docs(None, None, None, None).insert(
        c, H.TICO_ACTOR, "Constitution", CONSTITUTION, path, note="Built in"
    )["id"]
    c.execute("UPDATE docs SET locked=1 WHERE id=?", (doc_id,))
    c.execute(
        "INSERT INTO registry_metadata VALUES(?,?)", (docs.CONSTITUTION_KEY, _json({"doc": doc_id, "at": H.now()}))
    )
    return doc_id


def constitution(c):
    """The recorded constitution as it reads now ({id, title, body}), or None when there is none or it was archived."""
    from . import docs

    doc_id = docs.constitution_id(c)
    row = (
        c.execute("SELECT id, title, body FROM docs WHERE id=? AND archived=0", (doc_id,)).fetchone()
        if doc_id
        else None
    )
    return dict(row) if row else None


# ----------------------------------------------------------------------------- history
def history(c, auth, who, rule_id, versions_cursor=None, holds_cursor=None):
    """One rule's history: its versions (the audit rows that carry one, newest first; its due dates' rows are on the
    due dates) and the holds of it from its last HISTORY_DAYS days that the caller may read, each a page with its own
    cursor."""
    from . import org_rule_check as OC

    auth.domain(who)
    _get(c, rule_id)
    versions = audit_log.rows(c, obj="org_rule:" + rule_id, limit=HISTORY_PAGE, before=versions_cursor, versions=True)
    redact_audit(c, auth, who, versions["rows"])
    since = H.shift(H.now(), days=-HISTORY_DAYS)
    holds, more = OC.holds_of_rule(c, who, rule_id, since, holds_cursor, auth=auth)
    return {"versions": versions["rows"], "versions_next": versions["next"], "holds": holds, "holds_next": more}


# ----------------------------------------------------------------------------- adopted by OK
MAKE_LABEL = "make-rule"  # a "Make this a rule" task: a normal task filed for the Rules page's owner with this label


def _labels(task):
    """A task's label keys: its tags (hubdb.hydrate_task_tags), as a label filed with it is kept."""
    return {str(tag.get("key")) for tag in task.get("tags") or []}


def clerk_task(c, task_id):
    """Whether a task is a "Make this a rule" task: it carries MAKE_LABEL."""
    task = H.task(c, task_id)
    return bool(task) and MAKE_LABEL in _labels(task)


def _run_tasks(c, who):
    from . import task_privacy

    return set(task_privacy.carried_tasks(c, who.attempt_id)) if who.attempt_id else set()


def _primary_task(c, who):
    """The task the run itself is on (its message's task, as execution.work_task_id reads it), or None."""
    if not who.attempt_id:
        return None
    row = c.execute(
        "SELECT j.message_id FROM attempts a JOIN jobs j ON j.id=a.job_id WHERE a.id=?", (who.attempt_id,)
    ).fetchone()
    message = H.message(c, row[0]) if row else None
    if not message:
        return None
    return H.message_task_id(message, H.conversation(c, message["conversation_id"]))


def _bind(c, who):
    """The clerk task a bot's suggestion is made for, when its run carries "Make this a rule" tasks it owns: the run's
    own task when it is one of them, else the only one. More than one and none the run's own: refused, so a clerk's write
    never leaves a draft bound to no task."""
    if who.role != "bot":
        return None
    found = [
        t for t in sorted(_run_tasks(c, who)) if clerk_task(c, t) and (H.task(c, t) or {}).get("owner_id") == who.actor
    ]
    if len(found) <= 1:
        return found[0] if found else None
    primary = _primary_task(c, who)
    if primary in found:
        return primary
    raise Problem("conflict", "This run carries more than one Make this a rule task: draft from the run on one", 409)


def bound_task(c, rule_id):
    """The clerk task a suggestion was bound to when it was made, or None."""
    row = c.execute(
        "SELECT detail FROM events WHERE action='org_rule.added' AND target=? LIMIT 1", ("org_rule:" + rule_id,)
    ).fetchone()
    return (json.loads(row[0] or "{}") or {}).get("clerk_task") if row else None


def _people_to_ask(c, task):
    """The task's requester, then the owner and each Admin (access.owner_and_admin_emails), as person actors."""
    from . import access

    out = [task.get("requester_id") or ""]
    for email in access.owner_and_admin_emails(c):
        found = c.execute("SELECT id FROM humans WHERE lower(email)=?", (email,)).fetchone()
        if found:
            out.append(H.human_actor(found["id"]))
    return list(dict.fromkeys(p for p in out if H.is_human(p)))


def _adopter(c, auth, asker, task):
    """Who is asked: the first of the requester, the owner and the Admins who is the owner or an Admin (a clerk's draft
    becomes company law: only they adopt it), is here, can already read the task (an ask shares it with nobody) and is
    within the asker's reach for this task (reach.check, as the ask itself checks). None when nobody is: sharing the
    task with someone who may is a person's step."""
    from types import SimpleNamespace as NS

    from . import org_rule_check as OC
    from . import reach

    for person in _people_to_ask(c, task):
        if not OC._present(c, person) or not H.task_private_readable(c, person, task):
            continue
        try:
            ident = auth.identity_for_actor(c, person)
            if not auth.bot_admin(ident):
                continue
            reach.check(c, NS(role="bot", actor=asker), person, "task", task_id=task["id"])
        except Problem:
            continue
        return person
    return None


def ask_ok(c, auth, who, rule_id, task_id):
    """Ask one person to OK a suggestion exactly as it is now, on the clerk task it is bound to, from the run on that
    task (task_asks subject `rule:<id>`, line OK_LINE; the preview carries the rule and every field that enforces it).
    The person is the first owner or Admin (the requester first, when they are one) who reads the task and is in reach.
    One ask waits on the task: saving a revised draft set the earlier ones aside (`_supersede`)."""
    from . import task_asks

    task_id = auth.resolve_task(c, who, task_id)
    auth.task(c, who, task_id)
    row = _get(c, rule_id)
    if row["status"] != "suggested":
        raise Problem("conflict", "Only a suggestion waits for an OK", 409)
    if row["suggested_by"] != who.actor:
        raise Problem("forbidden", "Whoever suggested a rule asks for its OK", 403)
    if bound_task(c, rule_id) != task_id:
        raise Problem("conflict", "This suggestion was not made on that task: suggest it from that task's run", 409)
    if task_id not in _run_tasks(c, who):
        raise Problem("forbidden", "Ask from your run on that task", 403)
    if not _has(row["who"]):
        raise Problem("validation", "Say who follows it: suggest it again with a Who", 422)
    if row["toward_scope"] or row["applies_when"]:
        # the OK card shows every field it binds; a rule checked in code is added on Rules, not through a clerk's OK
        raise Problem("validation", "A clerk's draft takes no toward scope or condition", 422)
    task = H.task(c, task_id) or {}
    person = _adopter(c, auth, who.actor, task)
    if not person:
        raise Problem(
            "conflict",
            "Nobody who can read this task may add this rule: say so on the task, so its requester shares it with "
            "the owner or an Admin, then ask again",
            409,
        )
    ctx = _ctx(c)
    content = {
        "rule": rule_id,
        "version": row["version"],
        "text": row["text"],
        "who": _scope_view(ctx, row["who"]),
        "with": _scope_view(ctx, row["with"], flags=False),
        "where": row["where"],
        "if_broken": row["if_broken"],
        "reviewer": {"id": row["reviewer"], "name": _person_name(ctx, row["reviewer"])} if row["reviewer"] else None,
        "exact_check": row["exact_check"],
    }
    subject = OK_SUBJECT + rule_id
    was = task_asks.latest(c, subject)
    asked = task_asks.ask_ok(
        c,
        who.actor,
        person,
        OK_LINE,
        shows=[subject],
        subject=subject,
        content=content,
        task_id=task_id,
        # asked of someone else now (the last one lost access): a new ask, not the old one back
        renew=bool(was) and was["asked_of_id"] != person,
    )
    _event(c, who.actor, "ok_asked", rule_id, {"task_id": task_id, "to": person})
    return {**asked, "asked_of": person}


def _withdraw_ok(c, rule_id, why, advance=True):
    """Take back the OK still asked for this draft (task_asks subject `rule:<id>`), if any. `advance` False: its task
    does not move on for it (a revised draft replaced it, and its own ask comes next)."""
    from . import task_asks

    for (rid,) in c.execute(
        "SELECT requirement_id FROM ok_grants WHERE subject=? AND used_at IS NULL", (OK_SUBJECT + rule_id,)
    ).fetchall():
        task_asks.withdraw(c, rid, why, advance=advance)


def _supersede(c, task_id, by_id):
    """A revised draft saved on a clerk task, in its own transaction: every earlier draft bound to that task, whoever
    drafted it (a reassigned task's first clerk included), is set aside and its ask withdrawn, so one ask waits."""
    for (target,) in c.execute(
        "SELECT target FROM events WHERE action='org_rule.added' AND json_extract(detail,'$.clerk_task')=?",
        (task_id,),
    ).fetchall():
        old_id = str(target)[len("org_rule:") :]
        if old_id != by_id:
            _replaced(c, old_id, by_id)


def _replaced(c, old_id, by_id):
    """A draft a revised one replaced is set aside, as a person's Skip would, and its OK withdrawn."""
    old = _get(c, old_id)
    if old["status"] != "suggested":
        return
    _withdraw_ok(c, old_id, "A revised draft replaces it", advance=False)
    _save(c, old_id, status="retired", extra={"decided_by": H.TICO_ACTOR, "decided_at": H.now()})
    _audit(c, H.TICO_ACTOR, old_id, _core(old), _core(_get(c, old_id)), SimpleNamespace(via="", actor=H.TICO_ACTOR))
    _event(c, H.TICO_ACTOR, "replaced", old_id, {"by": by_id})


def retire_for_tico(c, rule_id, why, who=None):
    """Tico retires a rule that can no longer apply (a migration does, when what its Who named is gone), as a person's
    Retire or Skip would: its history gains a version by Tico, an OK still waiting on it is withdrawn the normal way (its
    task moves on if that was all it waited for), and an active rule's retirement reaches the webhooks. `who`, when
    given, is the Who it is stored with from then on. A rule already retired is left as it is."""
    old = _get(c, rule_id)
    if old["status"] == "retired":
        return
    _withdraw_ok(c, rule_id, why)
    extra = {"decided_by": H.TICO_ACTOR, "decided_at": H.now()}
    if who is not None:
        extra["who"] = _json(who)
    _save(c, rule_id, status="retired", extra=extra)
    stored = _get(c, rule_id)
    _audit(c, H.TICO_ACTOR, rule_id, _core(old), _core(stored), SimpleNamespace(via="", actor=H.TICO_ACTOR))
    _event(c, H.TICO_ACTOR, "retired" if old["status"] == "active" else "skipped", rule_id, {"why": why})
    if old["status"] == "active":
        H.hook(
            c,
            "org_rule.retired",
            rule_id,
            lambda: {
                "id": rule_id,
                "kind": stored["kind"],
                "text": stored["text"],
                "source_id": stored["source_id"],
                "retired_by": H.TICO_ACTOR,
            },
            H.TICO_ACTOR,
        )


def ok_given(c, grant, ctx):
    """The person OK'd a suggestion from its preview (task_asks.ON_OK), in that transaction: it is accepted as them, with
    their own rights, only on the clerk task it is bound to and while it is still the version they were shown. The OK is
    used and its task is done."""
    from . import task_asks

    who = getattr(ctx, "who", None)
    if who is None or who.actor != grant["ok_by_id"]:
        raise Problem("approval", "A rule is OK'd from its preview in Tico", 409)
    content = grant["content"] or {}
    row = _get(c, str(content.get("rule") or ""))
    rid = grant["requirement_id"]
    task_id = task_asks.task_of(c, rid)
    if not task_id or bound_task(c, row["id"]) != task_id:
        raise Problem("conflict", "This OK is not on the task the rule was drafted on", 409)
    if row["status"] != "suggested" or row["version"] != content.get("version"):
        raise Problem("conflict", "This suggestion changed after it was asked: it needs a new ask", 409)
    if not ctx.auth.bot_admin(who):
        raise Problem("forbidden", "Only the owner or an Admin adds a clerk's draft", 403)
    decide_rule(c, ctx.auth, who, row["id"], {"version": row["version"]}, "accept", by_ok=True)
    task_asks.use(c, rid, grant["subject"], content, grant["asked_by_id"])
    H.attempt(c, H.task_done, H.TICO_ACTOR, task_id, f"Added: {row['text']}"[:500])


def _party(ctx, text):
    """A teammate named in a filter, as the key its scope keeps it under."""
    kind, found = _resolve(ctx, text)
    return {"group": "groups", "person": "people", "bot": "bots"}[kind], found


def _own_bot(who, bot):
    """The bot `--mine` reads: the caller's own bot (a bot's own actor), or the one named (for a person)."""
    if bot:
        return _strip(bot, "bot:")
    if who.role == "bot" and str(who.actor).startswith("bot:"):
        return who.actor[4:]
    raise Problem("validation", "Say which bot: bot=<slug>", 422)


def _list_rules(c, auth, who, args):
    auth.domain(who)
    kind = args.get("kind") or None
    if kind and kind not in KINDS:
        raise Problem("validation", "Kind is internal or external", 422)
    status = args.get("status") or "active"
    if status not in STATUSES + ("any",):
        raise Problem("validation", "Status is suggested, active, retired or any", 422)
    ctx = _ctx(c)
    sql, params = "SELECT * FROM org_rules WHERE 1=1", []
    if status != "any":
        sql += " AND status=?"
        params.append(status)
    if kind:
        sql += " AND kind=?"
        params.append(kind)
    if args.get("source"):
        sql += " AND source_entity_id=?"
        params.append(_source_named(c, args["source"]))
    rows = [_row(r) for r in c.execute(sql + " ORDER BY created_at DESC, id DESC", params)]
    if args.get("who"):
        key, ident = _party(ctx, args["who"])
        rows = [r for r in rows if ident in r["who"].get(key, ())]
    if args.get("with"):
        key, ident = _party(ctx, args["with"])
        rows = [r for r in rows if ident in r["with"].get(key, ())]
    bot = None
    if args.get("mine"):
        bot = _own_bot(who, args.get("bot"))
    elif args.get("bot"):
        bot = _strip(args["bot"], "bot:")
    if bot:
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
        if bot not in ctx["bots"]:
            raise Problem("not_found", f"Unknown bot: {bot}", 404)
        auth.require_see(c, who, bot)
        rows = applies_to(c, bot, rows, ctx)
    page, nxt = _page(rows, args.get("cursor"), _limit(args.get("limit")), _renderer(c, auth, who, ctx))
    out = {"rules": page, "next_cursor": nxt}
    if args.get("mine"):
        out["bot"] = bot
        out["settings"] = settings_for(c, bot, ctx, auth=auth, who=who)
    return out


def _renderer(c, auth, who, ctx):
    """Rows to views, with their due dates and cited files read once for the chunk."""

    def render(chunk):
        live = D.due_rows(c, [r["id"] for r in chunk])
        dues = {}
        for due in D.readable(c, auth, who, [d for found in live.values() for d in found]):
            dues.setdefault(due["rule_id"], []).append(due)
        _prime_cites(c, chunk, ctx.setdefault("cite_memo", {}))
        suggested = [r["id"] for r in chunk if r["status"] == "suggested"]
        bound = bound_tasks(c, suggested)
        H.prime_tasks(c, bound.values(), with_tags=False)  # their read checks read each task row once, no tags
        ctx.setdefault("bound", {}).update(bound)
        ctx.setdefault("bound_read", set()).update(suggested)
        return [view(c, auth, who, r, ctx, dues.get(r["id"], []), dues_filtered=True) for r in chunk]

    return render


def bot_rules(c, auth, who, bot, cursors=None, limit=BOT_LIST_MAX):
    """A bot's Rules tab: its settings as sentences, then its internal rules and its external rules, each a page of its
    own (`cursors` by kind, `next_cursor` for the next page), so every rule that applies is reachable. Every teammate
    reads it; a bot the caller cannot see is not found."""
    auth.domain(who)
    auth.require_see(c, who, bot)
    ctx = _ctx(c)
    rows = applies_to(c, bot, _active(c), ctx)
    cursors = cursors or {}
    out = {"bot": bot, "settings": settings_for(c, bot, ctx, auth=auth, who=who)}
    for kind in KINDS:
        part = [r for r in rows if r["kind"] == kind]
        page, nxt = _page(part, cursors.get(kind), limit, _renderer(c, auth, who, ctx))
        out[kind] = {"rules": page, "next_cursor": nxt}
    return out


def _split(rules, keys):
    """{name: {"who": [rule ids], "with": [rule ids]}} for each `keys` entry ({name: who_key}), over `rules`. A name no
    rule names is left out."""
    out = {}
    for name, key in keys.items():
        who_ids, with_ids = [], []
        for r in rules:
            names_who, names_with = _names(r, key)
            if names_who:
                who_ids.append(r["id"])
            if names_with:
                with_ids.append(r["id"])
        if who_ids or with_ids:
            out[name] = {"who": who_ids, "with": with_ids}
    return out


def teammate_rules(c, auth, who):
    """The rules each teammate follows, for the Rules view of the org chart. `rules`: every rule in force that the caller
    may read (GET /api/v2/rules answers the same set: every teammate reads every sentence), each with whether the caller
    may edit it. `bots` and `people`: the bots and people the caller may see, as GET /api/v2/org shows them, each with the
    ids of the rules whose Who or With names it, and only those that name it. The matching is `applies_to`'s, from one
    context: a group, a group nested in it, everyone and all bots (all bots reaches bots, never a person)."""
    auth.domain(who)
    ctx = _ctx(c)
    rules = _active(c)
    # Visibility as GET /api/v2/org applies it: a bot is keyed by its id (bot_config's key; the slug is only its label),
    # and a person left off the chart or unseen by the caller is out.
    access = auth.bot_accesses(c, who)
    bot_keys = {
        row["slug"]: who_key(c, "bot:" + row["id"], ctx)
        for row in H.bots(c)
        if row.get("state") != "archived" and access.get(row["id"], auth.FULL)["see"]
    }
    unseen_people, _ = TA.unseen(c, who, auth)
    person_keys = {
        p["id"]: who_key(c, "human:" + p["id"], ctx)
        for p in P.visible_people(ctx["roster"])
        if p["id"] not in unseen_people
    }
    return {
        "rules": [
            {
                "id": r["id"],
                "kind": r["kind"],
                "text": r["text"],
                "if_broken": r["if_broken"],
                "can_edit": may_manage(c, auth, who, r["who"], ctx),
            }
            for r in rules
        ],
        "bots": [{"slug": slug, **found} for slug, found in sorted(_split(rules, bot_keys).items())],
        "people": [{"id": pid, **found} for pid, found in sorted(_split(rules, person_keys).items())],
    }


def _shown_proofs(c, auth, who, marks, memo, files=None, emails=None):
    """Marks with each proof as the caller reads it (rule_due.proof_view): a file or email they cannot open loses its
    ref. `files` and `emails` are what rule_due.proof_rows read for a whole list."""
    return [{**m, "proof": D.proof_view(c, auth, who, m.get("proof"), memo, files, emails)} for m in marks]


def _shown_due(c, auth, who, due, memo=None):
    """A due date's view with the proofs in its history as the caller reads them."""
    return {**due, "history": _shown_proofs(c, auth, who, due.get("history") or [], {} if memo is None else memo)}


def due_list(c, auth, who, args):
    """Due dates of rules in force: overdue always; the rest that fall due within `next` days."""
    auth.domain(who)
    text = str(args.get("next") or "90d").rstrip("d")
    try:
        horizon = int(text)
    except ValueError:
        raise Problem("validation", "next is a number of days, such as 90d", 422) from None
    want = args.get("status") or None
    if want and want not in D.STATUSES:
        raise Problem("validation", "Status is " + ", ".join(D.STATUSES), 422)
    ctx = _ctx(c)
    active = {r["id"]: r for r in _active(c)}
    rows, shown = [], []
    memo = {}
    live = D.readable(c, auth, who, [r for r in D.live_rows(c) if r["rule_id"] in active])
    for found in D.views(c, live):
        if want and found["status"] != want:
            continue
        today = D.local_today(found["timezone"])
        if found["status"] != "overdue" and D.parse_date(found["due_on"]) > today + timedelta(days=horizon):
            continue
        shown.append(found)
    files, emails = D.proof_rows(c, [m for found in shown for m in found["history"]])
    for found in shown:
        rule = active[found["rule_id"]]
        manage = may_manage(c, auth, who, rule["who"], ctx)
        rows.append(
            {
                "id": found["id"],
                "rule": {
                    "id": rule["id"],
                    "text": rule["text"],
                    "kind": rule["kind"],
                    "source": ctx["sources"].get(rule["source_id"]),
                },
                "title": found["title"],
                "basis": found["basis"],
                "task_id": found["task_id"],
                "due_on": found["due_on"],
                "repeats": found["repeats"],
                "owner": found["owner"],
                "first_due_on": found["first_due_on"],
                "timezone": found["timezone"],
                "routine_id": found["routine_id"],
                "task_days": found["task_days"],
                "status": found["status"],
                "open": found["open"],
                "history": _shown_proofs(c, auth, who, found["history"], memo, files, emails),
                "can_edit": manage,
                "can_satisfy": manage or who.actor == found["owner"],
            }
        )
    rows.sort(key=lambda r: (r["due_on"], r["id"]))
    page, nxt = _page(rows, args.get("cursor"), _limit(args.get("limit"), 100, DUE_LIST_MAX))
    return {"due": page, "next_cursor": nxt}


def due_show(c, auth, who, due_id):
    """One due date in full, with its rule's sentence, its chain of edits and the occurrences still open."""
    auth.domain(who)
    row = D.one(c, due_id)
    if not row or not D.readable(c, auth, who, [row]):
        raise Problem("not_found", f"There is no due date {due_id}", 404)
    rule = _get(c, row["rule_id"])
    # The same check as the Due list's rows; a row that ended (edited or removed) or a retired rule is read only.
    live = rule["status"] == "active" and not row["retired_at"] and not row["ended_on"]
    manage = live and may_manage(c, auth, who, rule["who"])
    found = D.detail(c, row)
    memo = {}
    found["history"] = _shown_proofs(c, auth, who, found["history"], memo)
    # A date moved to (or from) a task by an edit: the rows of a task the caller does not read are left out.
    found["chain"] = D.readable(c, auth, who, found["chain"])
    for link in found["chain"]:
        link["satisfied"] = _shown_proofs(c, auth, who, link["satisfied"], memo)
    return {
        **found,
        "rule": {"id": rule["id"], "text": rule["text"], "kind": rule["kind"], "status": rule["status"]},
        "can_edit": manage,
        "can_satisfy": manage or (live and who.actor == row["owner"]),
    }


def counts(c, auth, who):
    auth.domain(who)
    rows = _active(c)
    active = {r["id"] for r in rows}
    dues = D.readable(c, auth, who, [r for r in D.live_rows(c) if r["rule_id"] in active])
    return {
        "internal": sum(1 for r in rows if r["kind"] == "internal"),
        "external": sum(1 for r in rows if r["kind"] == "external"),
        "due": len(dues),
        "suggested": c.execute("SELECT count(*) FROM org_rules WHERE status='suggested'").fetchone()[0],
        "constitution": {k: v for k, v in (constitution(c) or {}).items() if k != "body"} or None,
    }


# ----------------------------------------------------------------------------- HTTP
class RuleScope(Contract):
    everyone: bool = False
    all_bots: bool = False
    groups: list[str] = Field(default_factory=list, max_length=100)
    bots: list[str] = Field(default_factory=list, max_length=100)
    people: list[str] = Field(default_factory=list, max_length=100)
    names: list[str] = Field(default_factory=list, max_length=100)


class RuleCite(Contract):
    """The part of a document a rule rests on: a Files version (`file_id`, `version`; the current one by default), the
    section it is in, and the quote, which must appear in that version's text (backend/counsel.py `check_cite`)."""

    file_id: str = Field(min_length=1, max_length=100)
    version: int | None = Field(default=None, ge=1)
    section: str = Field(default="", max_length=300)
    quote: str = Field(min_length=1, max_length=2000)


EXACT_FIELD = (
    "A typed check, checked exactly: {kind: allow_list, action, field, values} (the field's value, or each of a list, "
    "is one of the values) or {kind: max_usd, action, field, max_usd} (the field is a number of dollars at most that)"
)


# Typed questions are not a stable API: a rule's create takes none, and its edit only takes off the ones it has, so the
# v2 document and the MCP tool table never write them.
QUESTIONS_FIELD = "Only [], which takes off the typed Decide questions a rule already has; new ones are not taken here"


def _questions_json(value):
    """Typed questions are removed; only empty values are accepted."""
    if value in (None, [], {}):
        return "[]"
    raise Problem("validation", "Typed questions are removed: write the plain-English rule text instead.", 422)


def needs_decide(c, settings, primary, questions, if_broken):
    """No-op: typed questions on org_rules are removed."""
    return None


class RuleCreate(Contract):
    kind: Literal["internal", "external"]
    text: str = Field(min_length=1, max_length=TEXT_MAX)
    description: str = Field(default="", max_length=DESCRIPTION_MAX)
    who: RuleScope | None = None
    with_: RuleScope | None = Field(default=None, alias="with")
    source_id: str | None = Field(default=None, max_length=100)
    cite: RuleCite | None = None
    if_broken: Literal["block", "escalate", "warn"] | None = None
    reviewer: str | None = Field(default=None, max_length=200)
    where: list[str] = Field(default_factory=list, max_length=WHERE_MAX)
    toward_scope: list[str] = Field(default_factory=list, max_length=WHERE_MAX)
    applies_when: str | None = Field(default=None, max_length=200)
    exact_check: dict | None = Field(default=None, description=EXACT_FIELD)


class RuleEdit(Contract):
    version: int = Field(ge=1)
    text: str | None = Field(default=None, max_length=TEXT_MAX)
    description: str | None = Field(default=None, max_length=DESCRIPTION_MAX)
    who: RuleScope | None = None
    with_: RuleScope | None = Field(default=None, alias="with")
    source_id: str | None = Field(default=None, max_length=100)
    if_broken: Literal["block", "escalate", "warn"] | None = None
    reviewer: str | None = Field(default=None, max_length=200)
    where: list[str] | None = Field(default=None, max_length=WHERE_MAX)
    exact_check: dict | None = Field(default=None, description=EXACT_FIELD + "; {} takes it off")
    questions: list[dict] | None = Field(default=None, max_length=0, description=QUESTIONS_FIELD)


class RuleOk(Contract):
    task_id: str = Field(min_length=1, max_length=100, description="The task the suggestion was made for")


class RuleDecide(Contract):
    version: int | None = Field(default=None, ge=1)
    who: RuleScope | None = None


BASIS_FIELD = Field(
    default=None,
    description="Where the date comes from: law, order (a court or arbitrator), agency (a government letter), contract, "
    "ours (we promised it), asked (the other side wants it), theirs (the other side owes it); '' for none",
)


class DueAdd(Contract):
    first_due: str = Field(min_length=10, max_length=10)
    repeats: Literal["once", "weekly", "monthly", "quarterly", "yearly"]
    timezone: str | None = Field(default=None, max_length=64)
    owner: str = Field(min_length=1, max_length=200)
    task_days: int | None = Field(
        default=None,
        ge=0,
        le=366,
        description="Open the owner's task this many days before each due day (a routine); absent or null for none",
    )
    title: str | None = Field(default=None, max_length=300, description="What is due, such as Paiva records")
    basis: Literal["", "law", "order", "agency", "contract", "ours", "asked", "theirs"] | None = BASIS_FIELD
    task_id: str | None = Field(
        default=None, max_length=100, description="The one task (a matter) it belongs to; only its readers see the date"
    )


class DueEdit(Contract):
    first_due: str | None = Field(default=None, max_length=10)
    repeats: Literal["once", "weekly", "monthly", "quarterly", "yearly"] | None = None
    timezone: str | None = Field(default=None, max_length=64)
    owner: str | None = Field(default=None, max_length=200)
    task_days: int | None = Field(
        default=None,
        ge=0,
        le=366,
        description="The routine's lead time in days; null turns the routine off, absent leaves it as it is",
    )
    title: str | None = Field(default=None, max_length=300)
    basis: Literal["", "law", "order", "agency", "contract", "ours", "asked", "theirs"] | None = BASIS_FIELD
    task_id: str | None = Field(default=None, max_length=100, description="The task it belongs to; null or '' for none")


class DueProof(Contract):
    kind: Literal["file", "email", "link"]
    ref: str = Field(min_length=1, max_length=2000, description="The file's id, the sent email's id, or the https link")


class DueSatisfied(Contract):
    due_on: str | None = Field(default=None, max_length=10)
    outcome: Literal["met", "waived", "missed"] = Field(
        default="met", description="met (the default), waived (a person, with a note) or missed"
    )
    proof: DueProof | None = Field(
        default=None, description="A file you can read, an email that was sent, or an https link"
    )
    note: str = Field(default="", max_length=2000, description="Why; a waiver needs one")


class DueRemove(Contract):
    due_on: str | None = Field(default=None, max_length=10, description="Ignored; kept so old callers still work")


class RuleSourceCreate(Contract):
    name: str = Field(min_length=1, max_length=NAME_MAX)
    kind: Literal["vendor", "customer", "government", "other"]


def _fresh(store, auth, who, rule_id):
    """The rule as the caller reads it now: its cite is checked against the file's access on this request, even when the
    write's response was replayed from the idempotency cache."""
    with store.read_transaction() as c:
        return view(c, auth, who, _get(c, rule_id), _ctx(c))


def _with_scopes(body, *keys):
    data = body.model_dump(by_alias=True)
    if "who" in keys:
        data["who"] = None if body.who is None else body.who.model_dump()
    if "with" in keys:
        data["with"] = None if body.with_ is None else body.with_.model_dump()
    return data


router = api_routing.router()


@router.get(
    "/api/v2/rules/counts",
    **api_v2(
        "Rules",
        "getRulesCounts",
        "Internal and external rules in force, due dates open, suggestions waiting",
        "RuleCounts",
    ),
)
def rules_counts(request: Request, deps: Injected):
    """The tab counts: internal and external rules in force, the due dates kept, the suggestions waiting, and the
    constitution (a completed company's start makes it: onboarding.complete_company)."""
    store = deps.store
    auth = deps.auth
    with store.read_transaction() as c:
        return counts(c, auth, request.state.identity)


@router.get(
    "/api/v2/rules/due",
    **api_v2(
        "Rules",
        "listRuleDue",
        "Due dates of rules in force: overdue, then those falling due within next days",
        "RuleDueList",
    ),
)
def rules_due(
    request: Request,
    deps: Injected,
    next: str = "90d",
    status: str | None = None,
    cursor: str | None = None,
    limit: int = 100,
):
    """Due dates of rules in force. `next=90d` lists those falling due within 90 days (overdue ones always come);
    `status` narrows to overdue, due_soon, upcoming or satisfied."""
    store = deps.store
    auth = deps.auth
    args = {"next": next, "status": status, "cursor": cursor, "limit": limit}
    with store.read_transaction() as c:
        return due_list(c, auth, request.state.identity, args)


# Declared before /api/v2/rules/{rule_id}, which would otherwise take "by-teammate" for a rule id.
@router.get(
    "/api/v2/rules/by-teammate",
    **api_v2(
        "Rules",
        "listRulesByTeammate",
        "The rules in force the caller may read, each with can_edit; and per bot and per person the caller may see, the ids of the rules whose Who (who) or With (with) names it, only those with one",
        "RulesByTeammate",
    ),
)
def rules_by_teammate(request: Request, deps: Injected):
    """The rules in force, and for each bot and person the caller may see, the ids of the rules whose Who or With names
    it (only those with one). `can_edit` says whether the caller may change a rule."""
    store = deps.store
    auth = deps.auth
    with store.read_transaction() as c:
        return teammate_rules(c, auth, request.state.identity)


@router.get(
    "/api/v2/rules",
    **api_v2(
        "Rules",
        "listRules",
        "The org rules, newest first, paged; mine=true adds the bot's settings as sentences",
        "RuleList",
    ),
)
def rules_list(
    request: Request,
    deps: Injected,
    kind: str | None = None,
    status: str | None = "active",
    who: str | None = None,
    with_: str | None = Query(default=None, alias="with"),
    source: str | None = None,
    bot: str | None = None,
    mine: bool = False,
    cursor: str | None = None,
    limit: int = LIST_DEFAULT,
):
    """The rules, newest first, paged. `kind` internal|external; `status` suggested|active|retired|any (active by
    default); `who` and `with` name a group, person or bot; `source` a From; `bot` the rules that apply to a bot;
    `mine=true` the same for the caller's bot (or `bot`), plus its settings as sentences. Every teammate reads every
    sentence and From; a quote shows only where its file is readable."""
    store = deps.store
    auth = deps.auth
    args = {
        "kind": kind,
        "status": status,
        "who": who,
        "with": with_,
        "source": source,
        "bot": bot,
        "mine": mine,
        "cursor": cursor,
        "limit": limit,
    }
    with store.read_transaction() as c:
        return _list_rules(c, auth, request.state.identity, args)


@router.post(
    "/api/v2/rules",
    **api_v2(
        "Rules",
        "addRule",
        "Add an org rule: a bot's is a suggestion; only owners and admins add Everyone",
        "RuleAdded",
    ),
)
def rules_add(request: Request, body: RuleCreate, deps: Injected):
    """Add a rule: internal (Who, optionally With) or external (Who and From). A bot's add lands as suggested; a
    person's lands active when they may manage the rule, and as a suggestion when they may not. Only the owner and
    admins add an Everyone rule. A cite is checked first: a quote that is not in its file is not stored, and the
    answer says `dropped` instead of a rule (the drop is counted in the events)."""
    store = deps.store
    auth = deps.auth
    mutate = deps.mutate
    from . import counsel

    who = request.state.identity
    data = _with_scopes(body, "who", "with")
    blobs = request.app.state.blobs

    def work(c):
        if data.get("cite"):
            cite = counsel.check_cite(c, auth, who, blobs, data["cite"])
            if cite is None:
                return {
                    "rule": None,
                    "dropped": {"reason": "quote_not_in_source", "file_id": data["cite"]["file_id"]},
                }
            data["cite"] = cite
        return {"rule": add_rule(c, auth, who, data), "dropped": None}

    result = mutate(request, body, work)
    if result["dropped"] is not None:
        return result
    return _fresh(store, auth, who, result["rule"]["id"])


@router.get(
    "/api/v2/rule-due/{due_id}",
    **api_v2(
        "Rules",
        "getRuleDue",
        "One due date in full: its status, open occurrences, and its chain of edits (ended and removed rows included)",
        "RuleDue",
    ),
)
def rule_due_show(request: Request, due_id: str, deps: Injected):
    """One due date in full: its first date, repeat, zone, owner and routine, its status today, the occurrences still
    open, and its chain of edits. An edit ends a row and starts the next, which points back at it (`replaces`); ended
    and removed rows stay in the chain, so their satisfied occurrences stay in reach."""
    store = deps.store
    auth = deps.auth
    with store.read_transaction() as c:
        return due_show(c, auth, request.state.identity, due_id)


@router.get(
    "/api/v2/rules/{rule_id}",
    **api_v2("Rules", "getRule", "One rule, its due dates, and the quote it cites where its file is readable"),
)
def rules_show(request: Request, rule_id: str, deps: Injected):
    """One rule, with its due dates and, where its file is readable, the quote it cites."""
    store = deps.store
    auth = deps.auth
    who = request.state.identity
    with store.read_transaction() as c:
        auth.domain(who)
        return view(c, auth, who, _get(c, rule_id), _ctx(c))


@router.post(
    "/api/v2/rules/{rule_id}",
    **api_v2("Rules", "updateRule", "Edit a rule against its version; a bot cannot edit", "RuleView"),
)
def rules_edit(request: Request, rule_id: str, body: RuleEdit, deps: Injected):
    """Edit a rule: only the fields sent. `version` is the rule's as read; another answers 409. A bot cannot edit;
    a party named in With cannot edit."""
    store = deps.store
    auth = deps.auth
    mutate = deps.mutate
    who = request.state.identity
    data = _with_scopes(body, "who", "with")

    def work(c):
        row = _get(c, rule_id)
        questions = _questions_json(data["questions"]) if data.get("questions") is not None else row.get("questions")
        if row["status"] == "active":
            needs_decide(
                c, store.settings, request.app.state.judge, questions, data.get("if_broken") or row["if_broken"]
            )
        return edit_rule(c, auth, who, rule_id, data)

    mutate(request, body, work)
    return _fresh(store, auth, who, rule_id)


@router.get(
    "/api/v2/rules/{rule_id}/history",
    **api_v2(
        "Rules",
        "getRuleHistory",
        "One rule's versions, newest first, and the holds of it from its last 30 days you may read, each paged",
        "RuleHistory",
    ),
)
def rules_history(
    request: Request, rule_id: str, deps: Injected, versions_cursor: str | None = None, holds_cursor: str | None = None
):
    """The rule's versions (from the audit log, newest first) and the holds of it from its last 30 days you may
    read, as summaries. Each is a page: pass `versions_next` as `versions_cursor`, `holds_next` as `holds_cursor`."""
    store = deps.store
    auth = deps.auth
    with store.read_transaction() as c:
        return history(c, auth, request.state.identity, rule_id, versions_cursor, holds_cursor)


@router.post(
    "/api/v2/rules/{rule_id}/ok",
    **api_v2(
        "Rules",
        "askRuleOk",
        "Ask a person to OK your suggestion exactly as it is, on its task; their OK adds it as them",
    ),
)
def rules_ask_ok(request: Request, rule_id: str, body: RuleOk, deps: Injected):
    """Whoever suggested a rule asks one person to OK it, on the task it was made for: the task's requester, else
    the owner or an Admin. Their OK, from its preview, adds exactly the version they were shown, with their rights."""
    auth = deps.auth
    mutate = deps.mutate
    who = request.state.identity
    return mutate(request, body, lambda c: ask_ok(c, auth, who, rule_id, body.task_id))


@router.post(
    "/api/v2/rules/{rule_id}/accept",
    **api_v2("Rules", "acceptRule", "Accept a suggestion, optionally changing its Who; a person only", "RuleDecided"),
)
def rules_accept(request: Request, rule_id: str, body: RuleDecide, deps: Injected):
    """Accept a suggestion, optionally changing its Who first. Bots never accept."""
    store = deps.store
    auth = deps.auth
    mutate = deps.mutate
    who = request.state.identity
    data = {"version": body.version, "who": None if body.who is None else body.who.model_dump()}

    def work(c):
        return decide_rule(c, auth, who, rule_id, data, "accept", decide=(store.settings, request.app.state.judge))

    result = mutate(request, body, work)
    return {"rule": _fresh(store, auth, who, rule_id), "due": result["due"]}


@router.post("/api/v2/rules/{rule_id}/skip", **api_v2("Rules", "skipRule", "Set a suggestion aside", "RuleDecided"))
def rules_skip(request: Request, rule_id: str, body: RuleDecide, deps: Injected):
    """Skip a suggestion: it is set aside, not in force."""
    store = deps.store
    auth = deps.auth
    mutate = deps.mutate
    who = request.state.identity

    def work(c):
        return decide_rule(c, auth, who, rule_id, {"version": body.version}, "skip")

    result = mutate(request, body, work)
    return {"rule": _fresh(store, auth, who, rule_id), "due": result["due"]}


@router.post(
    "/api/v2/rules/{rule_id}/retire",
    **api_v2("Rules", "retireRule", "Retire a rule in force; its due dates come back", "RuleDecided"),
)
def rules_retire(request: Request, rule_id: str, body: RuleDecide, deps: Injected):
    """Retire a rule. Its due dates come back, so the caller can ask whether to remove them too."""
    store = deps.store
    auth = deps.auth
    mutate = deps.mutate
    who = request.state.identity

    def work(c):
        return decide_rule(c, auth, who, rule_id, {"version": body.version}, "retire")

    result = mutate(request, body, work)
    return {"rule": _fresh(store, auth, who, rule_id), "due": result["due"]}


@router.post(
    "/api/v2/rules/{rule_id}/due",
    **api_v2(
        "Rules",
        "addRuleDue",
        "Add a due date to a rule: first day, repeat, owner, routine lead time",
        "RuleDueSaved",
    ),
)
def rules_due_add(request: Request, rule_id: str, body: DueAdd, deps: Injected):
    """Add a due date to a rule: a first day, a repeat, an owner (a bot or a person), and the routine's lead time."""
    auth = deps.auth
    mutate = deps.mutate
    who = request.state.identity

    def work(c):
        return add_due(c, auth, who, rule_id, body.model_dump())

    return mutate(request, body, work)


@router.post(
    "/api/v2/rule-due/{due_id}",
    **api_v2(
        "Rules",
        "updateRuleDue",
        "Edit a due date; a change to first day or repeat starts a new row",
        "RuleDueSaved",
    ),
)
def rules_due_edit(request: Request, due_id: str, body: DueEdit, deps: Injected):
    """Edit a due date. A change to first_due or repeats ends this row and starts a new one, so its history stays."""
    auth = deps.auth
    mutate = deps.mutate
    who = request.state.identity

    def work(c):
        return edit_due(c, auth, who, due_id, body.model_dump(exclude_unset=True))

    return mutate(request, body, work)


@router.post(
    "/api/v2/rule-due/{due_id}/remove",
    **api_v2("Rules", "removeRuleDue", "Remove a due date; its history is kept", "RuleDueRemoved"),
)
def rules_due_remove(request: Request, due_id: str, body: DueRemove, deps: Injected):
    """Remove a due date. Its history is kept."""
    auth = deps.auth
    mutate = deps.mutate
    who = request.state.identity

    def work(c):
        return remove_due(c, auth, who, due_id)

    return mutate(request, body, work)


@router.post(
    "/api/v2/rule-due/{due_id}/satisfied",
    **api_v2(
        "Rules",
        "markRuleDueSatisfied",
        "Mark an occurrence met (with proof), waived or missed; due_on when two are open",
        "RuleDueSatisfied",
    ),
)
def rules_due_satisfied(request: Request, due_id: str, body: DueSatisfied, deps: Injected):
    """Mark an occurrence Satisfied. With more than one open occurrence, `due_on` says which one. `due_id` may be the
    rule's id when it has exactly one due date. `proof` is a file you can read, a sent email or an https link;
    `outcome` waived (a person, with a `note`) or missed. A day marked already takes proof, a waiver or a miss only
    while its mark has no proof."""
    auth = deps.auth
    mutate = deps.mutate
    who = request.state.identity
    proof = body.proof.model_dump() if body.proof else None

    def work(c):
        return satisfy_due(c, auth, who, due_id, body.due_on, body.outcome, proof, body.note)

    return mutate(request, body, work)


@router.get(
    "/api/v2/rule-sources",
    **api_v2("Rules", "listRuleSources", "Where external rules come from (From), by name", "RuleSources"),
)
def rule_sources_list(request: Request, deps: Injected, cursor: str | None = None, limit: int = LIST_DEFAULT):
    """Where external rules come from (From), by name."""
    store = deps.store
    auth = deps.auth
    auth.domain(request.state.identity)
    with store.read_transaction() as c:
        rows = ES.rule_sources(c)
    page, nxt = _page(rows, cursor, _limit(limit))
    return {"sources": page, "next_cursor": nxt}


@router.post(
    "/api/v2/rule-sources",
    **api_v2("Rules", "addRuleSource", "Add a From; one that exists by name is returned", "RuleSourceSaved"),
)
def rule_sources_add(request: Request, body: RuleSourceCreate, deps: Injected):
    """Add a From (a vendor, customer, government or other). Adding one that exists by name returns it."""
    mutate = deps.mutate
    who = request.state.identity

    def work(c):
        return {"source": add_source(c, who, body.model_dump())}

    return mutate(request, body, work)


@router.get(
    "/api/v2/bots/{bot}/rules",
    **api_v2(
        "Rules",
        "getBotRules",
        "A bot's Rules tab: its settings as sentences, then internal and external rules, each paged by its own cursor",
        "BotRules",
    ),
)
def bot_rules_show(
    request: Request,
    bot: str,
    deps: Injected,
    internal_cursor: str | None = None,
    external_cursor: str | None = None,
    limit: int = BOT_LIST_MAX,
):
    """A bot's Rules tab: its settings as sentences (each with the place it is changed), then its internal and its
    external rules, each paged: pass that kind's `next_cursor` as its cursor for the rest."""
    store = deps.store
    auth = deps.auth
    who = request.state.identity
    cursors = {"internal": internal_cursor, "external": external_cursor}
    with store.read_transaction() as c:
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
        return bot_rules(c, auth, who, bot, cursors, _limit(limit, BOT_LIST_MAX, BOT_LIST_MAX))


__all__ = [
    "matching",
    "applies_to",
    "may_manage",
    "scope_in",
    "settings_for",
    "view",
    "counts",
    "redact_audit",
    "due_show",
]
