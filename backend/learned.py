"""What a person's chat bot has learned (docs/assistant.md, docs/strategy-bot.md; spec: Strategy Owner v3, section 10.7),
in two layers.

- The personal layer: how one person likes things ranked and summarised. One per person, kept by their Assistant, so it
  goes with them when ownership moves on. Private to
  that person: only they read it, change it or delete it, and only a turn in their own chat is handed it. No one else,
  the owner and admins included, reads it, and it is not in SQL (backend/sql.py denies a table it does not name).
- The company layer: the vision, the company's priorities (its live company goals) and what the owner taught it about
  the company. Only the owner reads it and adds to it: on their own click, or in their own Assistant chat, whose turn
  there acts as them. The vision and the goals are changed where they live, on Goals. Only the owner's Assistant uses
  it, in the owner's chat; nobody else's Assistant sees it.

Teaching happens in chat: the bot saves one short line with `tico assistant learn` (POST /api/v2/assistant/learned) and
says so. The person edits and deletes entries on "What it has learned" (ui/app/learned.ts). Nothing is cached: each turn
in a person's chat is handed both layers as they are when it starts (`for_turn`, backend/execution.py), so an entry
deleted now is gone from the next turn. A deleted entry is deleted, not kept: its audit event names it by id only, as do
the others, so no entry's words are in the audit log.

Unversioned and idempotent, like the task tabs (backend/bot_task_tabs.py): an older release never reads the table."""

import logging
import sqlite3

from fastapi import Request

from . import api_routing, strategy_bot, rooms, routine_principal
from . import goals as G
from . import company as C
from . import models as M
from .deps import Injected
from .store import H, Problem

log = logging.getLogger("tico.learned")

TEXT_MAX = 280  # one short line
LAYER_MAX = 100  # entries in one layer: every turn in the chat is handed all of them
PRIORITIES_MAX = 10  # live company goals in the company layer, in their order on Goals
LAYERS = ("personal", "company")


def _person(who, settings, read=False):
    """The person whose layers these are: a person, on their own or through a turn of their own Assistant (backend/auth.py
    assistant_principal), and for a `read`, a turn of their own routine too (backend/routine_principal.py), which reads
    their lines and never changes them. Never a bot, nor a bot that borrows the person's rights for other work: Agent
    Ops doing what they asked is not their chat."""
    own_turn = (
        who.via in (("assistant", routine_principal.VIA) if read else ("assistant",))
        and not who.confirmed
        and bool(who.attempt_id)
        and who.task_actor == "bot:" + settings.assistant_bot
    )
    if who.role not in ("owner", "human") or not H.is_human(who.actor) or (who.via and not own_turn):
        raise Problem(
            "forbidden",
            "What a chat bot has learned belongs to its person: only they, or their own chat's turn, read or change it",
            403,
        )
    return who.actor


def company_reader(c, who, settings):
    """The owner, once the company has its Strategy Owner: on their own, or in their own Assistant chat. Nobody else's
    Assistant, and no borrowed rights (Agent Ops acting for the owner)."""
    if who.role != "owner" or not H.is_human(who.actor):
        return False
    row = H.bot(c, strategy_bot.SLUG)
    if not row or row["state"] in ("archived", "planned"):
        return False
    return not who.via or (
        who.via == "assistant"
        and not who.confirmed
        and bool(who.attempt_id)
        and who.task_actor == "bot:" + settings.assistant_bot
    )


def _view(row):
    return {
        "id": row["id"],
        "layer": row["layer"],
        "text": row["text"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "taught_in_chat": bool(row["via"]),
    }


def entries(c, layer, person=""):
    return [
        _view(r)
        for r in c.execute(
            "SELECT * FROM learned_entries WHERE layer=? AND person=? ORDER BY created_at",
            (layer, person if layer == "personal" else ""),
        )
    ]


def priorities(c):
    return [
        {"id": g["id"], "title": g["title"], "status": g.get("status")}
        for g in G.goals(c, owner=G.COMPANY, live_only=True)[:PRIORITIES_MAX]
    ]


def company_layer(c):
    """The owner's alone (`company_reader`), so the vision is their strategy draft's (backend/strategy.py)."""
    from . import strategy

    profile = C.profile(c)
    return {
        "vision": strategy.vision(c, editor=True),
        "description": profile["description"],
        "priorities": priorities(c),
        "entries": entries(c, "company"),
    }


def view(c, who, settings):
    person = _person(who, settings, read=True)
    return {
        "personal": entries(c, "personal", person),
        "company": company_layer(c) if company_reader(c, who, settings) else None,
    }


def for_turn(c, settings, conversation, bot, auth=None, reader=None):
    """What a turn in a person's own chat is handed, read now: their personal layer, and in the owner's own Assistant
    chat the company layer too. Neither for any other turn (a task, a shared room, the Strategy Owner's goals session).
    Every turn, whoever it is for, also carries `strategy` (`ambient`): the team's live strategy, the goals the bot
    serves and the org rules it follows, once there is any; None when there is nothing to hand over. `reader`: whom the
    turn reads as (`ambient`)."""
    layers = _layers(c, settings, conversation, bot)
    text = ambient(c, bot, auth, reader)
    if text:
        layers = {**(layers or {}), "strategy": text}
    if growth_facing(c, bot):
        # The brand, for the bots whose words reach customers (backend/brand.py).
        from . import brand

        text = brand.summary_text(c)
        if text:
            layers = {**(layers or {}), "brand": text}
    return layers


# The runner puts `strategy` in the standing part of the prompt, whose cached prefix is keyed by its text
# (runner-rs/src/prompt.rs Part::Standing): nothing here changes between two turns unless a goal, a rule or the
# strategy itself does. No colours, times or counts.
AMBIENT_MAX = 4000
AMBIENT_GOALS = 5
AMBIENT_GOALS_CHARS = 450
AMBIENT_PLANS_CHARS = 450
AMBIENT_TITLE = 80  # a goal's title in its line: one line from each level always fits AMBIENT_GOALS_CHARS
AMBIENT_RULES = 8
AMBIENT_RULES_CHARS = 1600
NO_STRATEGY = "No strategy saved yet."
MORE_RULES = "(+{n} more; tico rules list --mine)"
WONT = "We won't: "  # backend/strategy.py summary_text: kept whole however long the rest is


def ambient(c, bot, auth=None, reader=None):
    """The strategy summary, then `Plans:`, `Your goals:` and `Rules you always follow:` for this bot, within
    AMBIENT_MAX characters; "" when there is none. The goals and plan pointers always fit, then the strategy, then as
    many whole rules as are left room for. `reader`: whom the turn reads as (the person of an Assistant turn), who must
    be able to read every goal and plan named; the bot when None."""
    from . import strategy

    boss = _direct_boss(c, bot)
    goals = _ambient_goals(c, bot, auth, reader, boss=boss)
    plans = _ambient_plans(c, bot, auth, reader, boss=boss)
    rules, total = _ambient_rules(c, bot)
    text = strategy.summary_text(c)
    if not (text or goals or plans or rules):
        return ""
    blocks = []
    if plans:
        blocks.append("Plans:\n" + "\n".join(plans))
    if goals:
        blocks.append("Your goals:\n" + "\n".join(goals))
    fixed = "\n\n".join(blocks)
    room = AMBIENT_MAX - (len(fixed) + 2 if fixed else 0)
    head = _fit_strategy(text or NO_STRATEGY, room) if (text or goals or rules) else ""
    body = "\n\n".join(part for part in (head, fixed) if part)
    shown = list(rules)
    while shown:
        more = [MORE_RULES.format(n=total - len(shown))] if len(shown) < total else []
        listed = "Rules you always follow:\n" + "\n".join([*(f"- {r}" for r in shown), *more])
        if len(body) + 2 + len(listed) <= AMBIENT_MAX:
            return body + "\n\n" + listed
        shown.pop()
    return body


def _fit_strategy(text, room):
    """The strategy summary within `room` characters: its won't-do line and version whole, and as many whole lines
    of the summary and bets before them as fit, then "…"."""
    if len(text) <= room:
        return text
    cut = text.rfind("\n\n" + WONT)
    cut = cut if cut >= 0 else text.rfind("\n\nversion ")
    head, tail = (text[:cut], text[cut:]) if cut >= 0 else (text, "")
    left = room - len(tail) - 1
    if left <= 0:
        return tail.lstrip("\n")[:room]
    kept = []
    for line in head.split("\n"):
        if len("\n".join([*kept, line])) > left:
            break
        kept.append(line)
    return ("\n".join(kept).rstrip() or head[:left]) + "…" + tail


def _direct_boss(c, bot):
    """The nearest manager above `bot` on the org chart, or None if unreadable."""
    resolved = H.resolve_bot(c, str(bot or ""))
    actor = "bot:" + (resolved["id"] if resolved else str(bot or ""))
    try:
        from . import views

        roster, entries, archived = views.roster(c), views.entries(c), H.archived_bots(c)
        return next(iter(G.above(actor, roster, entries, archived, True)), None)
    except (sqlite3.Error, LookupError, TypeError, ValueError, AttributeError):
        # An org chart that does not parse leaves out the manager's goals/plan, never the turn.
        log.warning("manager lookup failed for %s", bot, exc_info=True)
        return None


def _ambient_goals(c, bot, auth, reader=None, *, boss=None):
    """Up to AMBIENT_GOALS live goals, AMBIENT_GOALS_CHARS in all, as lines with their ids: the bot's own, its
    manager's (the nearest one above it on the org chart) and the company's, one line from each level first, then
    the rest in that order. A goal is named only when the bot, and the turn's reader, may read it. Shown company
    first, as the chain reads top down."""
    actor = "bot:" + str(bot or "")
    if boss is None:
        boss = _direct_boss(c, bot)
    if boss and H.is_bot(boss) and auth is None:
        boss = None  # with no auth to ask, a bot manager's goals stay out
    groups = [("Yours", G.goals(c, owner=actor, live_only=True))]
    if boss:
        groups.append((f"{H.actor_name(c, boss)}'s (your manager)", G.goals(c, owner=boss, live_only=True)))
    groups.append(("Company", G.goals(c, owner=G.COMPANY, live_only=True)))
    if auth is not None:
        from . import goal_routes
        from .auth import Identity

        readers = [Identity(actor, "bot"), *([reader] if reader is not None and reader.actor != actor else [])]
        for who in readers:
            groups = [(label, goal_routes.readable_goals(c, auth, who, rows)) for label, rows in groups]
    lines = {
        label: [f"- {label}: {_clip(' '.join(str(row['title']).split()))} (id {row['id']})" for row in rows]
        for label, rows in groups
    }
    picked, used = {label: [] for label, _ in groups}, 0
    # A line from each level first: five goals of its own never crowd out the company's or its manager's.
    for label, _ in groups:
        if lines[label]:
            line = lines[label].pop(0)
            picked[label].append(line)
            used += len(line) + 1
    for label, _ in groups:
        for line in lines[label]:
            if sum(map(len, picked.values())) >= AMBIENT_GOALS:
                break
            if used + len(line) + 1 > AMBIENT_GOALS_CHARS:
                continue
            picked[label].append(line)
            used += len(line) + 1
    return [line for label, _ in reversed(groups) for line in picked[label]]


def _ambient_plans(c, bot, auth, reader=None, *, boss=None):
    """Up to 3 cache-stable plan pointers (Company, direct manager, self) within AMBIENT_PLANS_CHARS: title and page
    id only, no counts or timestamps. Emitted only when both the bot and the turn's reader may read the page."""
    from . import files, page_links

    resolved = H.resolve_bot(c, str(bot or ""))
    actor = "bot:" + (resolved["id"] if resolved else str(bot or ""))
    if boss is None:
        boss = _direct_boss(c, bot)
    targets = [(page_links.COMPANY_TARGET, "Company plan")]
    if boss and (auth is not None or not H.is_bot(boss)):
        boss_row = H.resolve_bot(c, boss[4:]) if H.is_bot(boss) else None
        boss_target = ("bot:" + boss_row["id"]) if boss_row else boss
        targets.append((boss_target, "Manager plan"))
    targets.append((actor, "Your plan"))
    marks = ",".join("?" * len(targets))
    rows = c.execute(
        "SELECT l.target, f.id, f.title, f.bot_id, f.scope, f.task_id, f.conversation_id, f.state, "
        "f.archived, f.current_version "
        "FROM page_links l JOIN bot_files f ON f.id=l.page_id JOIN pages p ON p.file_id=f.id "
        f"WHERE l.role='plan' AND l.target IN ({marks}) AND f.state<>'deleted' AND f.archived=0 AND p.archived=0",
        [t for t, _ in targets],
    ).fetchall()
    by_target = {r["target"]: r for r in rows}
    if not by_target:
        return []
    readers = []
    if auth is not None:
        from .auth import Identity

        readers = [Identity(actor, "bot"), *([reader] if reader is not None and reader.actor != actor else [])]
        files.prime_visible(c, list(by_target.values()))
    out, used = [], 0
    for target, label in targets:
        row = by_target.get(target)
        if not row:
            continue
        if readers and not all(files.file_visible(c, auth, who, row, {}) for who in readers):
            continue
        title = _clip(" ".join(str(row["title"] or "").split()))
        line = f"- {label}: {title} ({row['id']})"
        if used + len(line) + 1 > AMBIENT_PLANS_CHARS:
            continue
        out.append(line)
        used += len(line) + 1
    return out


def _clip(title):
    return title if len(title) <= AMBIENT_TITLE else title[: AMBIENT_TITLE - 1].rstrip() + "…"


def _ambient_rules(c, bot):
    """The Who-only org rules this bot follows, as the run header ranks them, up to AMBIENT_RULES and
    AMBIENT_RULES_CHARS, and how many it follows in all."""
    from . import run_header

    ranked = run_header.org_rules_ranked(c, str(bot or ""))
    shown, used = [], 0
    for text in ranked:
        if len(shown) >= AMBIENT_RULES or (shown and used + len(text) > AMBIENT_RULES_CHARS):
            break
        shown.append(text)
        used += len(text)
    return shown, len(ranked)


GROWTH_TEAMS = ("market", "sales", "growth", "partner", "design", "brand", "support")


def growth_facing(c, bot):
    """Whether a bot faces customers: it, or a team it sits in (up the team tree), is named for marketing, sales,
    growth, partnerships, design, brand or support."""
    try:
        from . import people, views

        label = (H.bot(c, bot) or {}).get("slug") or str(bot or "")
        if any(word in label.lower() for word in GROWTH_TEAMS):
            return True
        roster = views.roster(c)
        groups = (roster or {}).get("org_groups") or {}
        gid, seen = people.team_of(bot, views.entries(c), roster), set()
        while gid and gid not in seen:
            seen.add(gid)
            group = groups.get(gid) or {}
            if any(word in f"{gid} {group.get('name') or ''}".lower() for word in GROWTH_TEAMS):
                return True
            gid = group.get("parent")
    except (sqlite3.Error, LookupError, TypeError, ValueError, AttributeError):
        # A roster that does not parse leaves the turn without the brand, never without a turn.
        log.warning("growth-facing check failed for %s", bot, exc_info=True)
    return False


def _layers(c, settings, conversation, bot):
    conversation = conversation or {}
    owner = str(conversation.get("owner_id") or "")
    if conversation.get("scope") != rooms.PERSONAL or not H.is_human(owner) or conversation.get("closed_at"):
        return None
    if bot != settings.assistant_bot or conversation.get("room_key") != rooms.ASSISTANT_ROOM:
        return None
    layers = {"personal": [e["text"] for e in entries(c, "personal", owner)]}
    if _is_owner(c, settings, owner):
        layers["company"] = {
            **{k: v for k, v in company_layer(c).items() if k != "entries"},
            "priorities": [g["title"] for g in priorities(c)],
            "taught": [e["text"] for e in entries(c, "company")],
        }
    return layers


def _is_owner(c, settings, actor):
    """Whether this person is the owner now, with the Strategy Owner there (the company layer's reader, `company_reader`):
    a turn in a former owner's chat is handed no company layer."""
    from . import access

    row = H.bot(c, strategy_bot.SLUG)
    if not row or row["state"] in ("archived", "planned"):
        return False
    owner = access.load_owner(c, settings)["email"]
    email = str((H.human(c, H.actor_id(actor)) or {}).get("email") or "").strip().lower()
    return bool(owner) and email == owner


def _clean(text):
    text = " ".join(str(text or "").split())
    if not text:
        raise Problem("validation", "Say what it learned in a few words", 422)
    if len(text) > TEXT_MAX:
        raise Problem("validation", f"Keep it to one short line, under {TEXT_MAX} characters", 422)
    return text


def _may_write(c, who, layer, settings):
    person = _person(who, settings)
    if layer == "company" and not company_reader(c, who, settings):
        raise Problem(
            "forbidden",
            "Only the owner teaches their " + settings.assistant_name + " about the company, on "
            "their own or in their own chat with it; an admin or a member cannot",
            403,
        )
    return person if layer == "personal" else ""


def add(c, who, layer, text, settings):
    if layer not in LAYERS:
        raise Problem("validation", "The layer is personal or company", 422)
    person = _may_write(c, who, layer, settings)
    text = _clean(text)
    H._writer(c, who.actor)
    same = c.execute(
        "SELECT * FROM learned_entries WHERE layer=? AND person=? AND text=?", (layer, person, text)
    ).fetchone()
    if same:
        return _view(same)  # taught twice is one entry
    if (
        c.execute("SELECT count(*) FROM learned_entries WHERE layer=? AND person=?", (layer, person)).fetchone()[0]
        >= LAYER_MAX
    ):
        raise Problem(
            "too_many", f"That layer holds {LAYER_MAX} entries: delete some on What it has learned first", 409
        )
    row = {
        "id": H.new_id(),
        "layer": layer,
        "person": person,
        "text": text,
        "created_at": H.now(),
        "created_by": who.actor,
        "via": (who.task_actor or "") if who.via else None,
    }
    c.execute(
        "INSERT INTO learned_entries(id,layer,person,text,created_at,created_by,via) "
        "VALUES(:id,:layer,:person,:text,:created_at,:created_by,:via)",
        row,
    )
    H.event(c, who.actor, "learned.added", row["id"], {"layer": layer})
    return _view({**row, "updated_at": None})


def _own_entry(c, who, eid, settings):
    """The entry, when it is this person's to change on their own click: their personal entry, or a company entry for
    the owner. Anyone else's is not found, so a refusal never says it is there."""
    if who.via:
        raise Problem("forbidden", "The person edits and deletes what it learned, on What it has learned", 403)
    person = _person(who, settings)
    row = c.execute("SELECT * FROM learned_entries WHERE id=?", (eid,)).fetchone()
    if (
        not row
        or (row["layer"] == "personal" and row["person"] != person)
        or (row["layer"] == "company" and not company_reader(c, who, settings))
    ):
        raise Problem("not_found", "No such entry", 404)
    return row


def edit(c, who, eid, text, settings):
    row = _own_entry(c, who, eid, settings)
    text = _clean(text)
    H._writer(c, who.actor)
    c.execute(
        "UPDATE learned_entries SET text=?, updated_at=?, updated_by=? WHERE id=?", (text, H.now(), who.actor, eid)
    )
    H.event(c, who.actor, "learned.edited", eid, {"layer": row["layer"]})
    return _view(c.execute("SELECT * FROM learned_entries WHERE id=?", (eid,)).fetchone())


def delete(c, who, eid, settings):
    row = _own_entry(c, who, eid, settings)
    H._writer(c, who.actor)
    c.execute("DELETE FROM learned_entries WHERE id=?", (eid,))
    H.event(c, who.actor, "learned.deleted", eid, {"layer": row["layer"]})
    return {"deleted": eid}


router = api_routing.router()


@router.get("/api/v2/assistant/learned")
def learned_show(request: Request, deps: Injected):
    """What the caller's chat bot has learned: their personal layer, and for the owner the company layer."""
    store = deps.store
    auth = deps.auth
    who = request.state.identity
    auth.domain(who)
    with store.read() as c:
        return view(c, who, store.settings)


@router.post("/api/v2/assistant/learned")
def learned_add(request: Request, body: M.LearnedAdd, deps: Injected):
    """Save one thing the person taught their chat bot, in their personal layer or (the owner only) the company's."""
    store = deps.store
    auth = deps.auth
    mutate = deps.mutate
    who = request.state.identity

    def work(c):
        auth.domain(who)
        return {"entry": add(c, who, body.layer, body.text, store.settings)}

    return mutate(request, body, work)


@router.patch("/api/v2/assistant/learned/{eid}")
def learned_edit(request: Request, eid: str, body: M.LearnedEdit, deps: Injected):
    store = deps.store
    auth = deps.auth
    mutate = deps.mutate
    who = request.state.identity

    def work(c):
        auth.domain(who)
        return {"entry": edit(c, who, eid, body.text, store.settings)}

    return mutate(request, body, work)


@router.delete("/api/v2/assistant/learned/{eid}")
def learned_delete(request: Request, eid: str, deps: Injected):
    store = deps.store
    auth = deps.auth
    mutate = deps.mutate
    who = request.state.identity

    def work(c):
        auth.domain(who)
        return delete(c, who, eid, store.settings)

    return mutate(request, M.Empty(), work)
