"""A bot's sidebar layout (Task-list tabs 2/3, Editable bot sidebar): the order of its widgets, which are hidden and how
tall each may grow, and the tabs over its task list, with their names, their order and what each one shows.

A layout belongs to the bot, not to whoever looks: everyone who opens the bot's page sees the same sidebar, and
changing one bot's never moves another's. The Assistant is the exception, since its list is each person's own: there
every person keeps a layout of their own. A bot without a saved layout shows Updates, Tasks and Files in that order (as
the web's agent page draws them, under what waits on the viewer) with the four default tabs (Needs you, Open, Waiting,
Assigned to others).

Needs you, Open and Waiting are editable filters with default conditions. Their built-in key preserves identity
for Reset to default. Done recently keeps its own view. What a task waits on is read from the engine
(`H.task_waits`), never stored or rebuilt in SQL: a filter on it narrows the bot's open tasks by their waits.
Filters are rows of field and value that a task must all match, over the
tasks the bot holds or asked for. The fields are a fixed list (FIELDS), not a query language. "me" and "others" mean
the person looking, so the server counts each filter for its viewer. There is no cap on how many tabs a bot keeps;
only the request body limit (backend/app.py) bounds one write. The layout is display state only: it changes no task
and no one's access, and a tab shows only tasks the viewer could already read.
"""

import json
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, cast

from fastapi import Request

from . import api_routing
from . import models as M
from .api_contract import api_v2
from .deps import Injected
from .store import H, Problem

ACTIVE = ["open"]
FINISHED = ("done", "closed")
# Finished tasks a filter shows unless it says Done within: the last two weeks, as Done recently.
RECENT_DAYS = 14
# Rows sent per filter tab in one read; its count is exact, and `next` reads the rest a page at a time.
ROWS = 200

DEFAULT_CONDITIONS = {
    "needs": [{"field": "needs", "value": "you"}],
    "active": [{"field": "assigned_to", "value": "this_bot"}, {"field": "status", "value": ["open"]}],
    "blocked": [{"field": "assigned_to", "value": "this_bot"}, {"field": "waiting_on", "value": "not_me"}],
}

DEFAULT = [
    {"builtin": "needs", "name": "Needs you", "show_count": True},
    {"builtin": "active", "name": "Open", "show_count": True},
    {"builtin": "blocked", "name": "Waiting", "show_count": True},
    {
        "name": "Assigned to others",
        "show_count": True,
        "conditions": [
            {"field": "asked_by", "value": "this_bot"},
            {"field": "assigned_to", "value": "others"},
            {"field": "status", "value": ACTIVE},
        ],
    },
]
# In the order the agent page draws them when nothing is saved; an old saved "routines" is dropped: they are automations.
# A built-in added later goes last, so a saved layout keeps its order and gains it at the bottom (widgets_of).
WIDGETS = ("updates", "tasks", "files", "tools")
DEFAULT_WIDGETS = [{"id": w, "hidden": False, "height": None} for w in WIDGETS]
# Pages and cards pinned to the sidebar (backend/cards.py): any number, beside or instead of the built-ins.
ITEM = re.compile(r"(page|card):[A-Za-z0-9_.-]{1,100}")

# field -> what its value is. Lists are "any of"; every row of a tab must match.
FIELDS = {
    "status": "statuses",
    "stage": "stages",
    "pipeline": "pipelines",
    "assigned_to": "party",
    "asked_by": "party",
    "waiting_on": "waiting",
    "needs": "attention",
    "created_within": "days",
    "updated_within": "days",
    "done_within": "days",
    "due": "due",
    "label": "label",
}
WAITING = ("any", "person", "bot", "me", "not_me")
# A row saved before Pipelines v3 names its field by the old word.
RENAMED = {"step": "stage", "type": "pipeline"}


def personal(settings, bot):
    """Whether this bot's layout is each viewer's own: only the Assistant's."""
    return bot == settings.assistant_bot


def viewer_key(settings, who, bot):
    return who.actor if personal(settings, bot) else ""


def may_edit(c, auth, settings, who, bot):
    """The Assistant's layout: any person, for their own. Any other bot's: the bot in its own run, or a person who may
    manage it (the owner, an Admin, its owners, someone above it; `Auth.bot_manager`)."""
    if personal(settings, bot):
        return who.role in ("owner", "human")
    if who.role == "bot" and who.actor == "bot:" + bot and not who.via:
        return True
    return who.role == "owner" or auth.bot_manager(c, who, bot)


def renamed(rows):
    return [{**r, "field": RENAMED.get(r["field"], r["field"])} for r in rows]


def legacy(tab):
    """A tab as stored before filters had rows (Task-list tabs 2/3: types, states, whom it waits on, over the bot's
    own tasks), as the rows that show the same tasks; a row's old field name (RENAMED) as its new one."""
    if tab.get("builtin"):
        out = {"builtin": tab["builtin"], "name": tab["name"], "show_count": tab.get("show_count", True)}
        if tab["builtin"] in DEFAULT_CONDITIONS:
            out["conditions"] = renamed(tab.get("conditions", DEFAULT_CONDITIONS[tab["builtin"]]))
        return out
    if "conditions" in tab:
        return {
            "name": tab["name"],
            "show_count": tab.get("show_count", True),
            "conditions": renamed(tab["conditions"]),
        }
    rows = [{"field": "assigned_to", "value": "this_bot"}, {"field": "status", "value": list(tab.get("states") or [])}]
    if tab.get("types"):
        rows.append({"field": "pipeline", "value": list(tab["types"])})
    if tab.get("waiting_on"):
        rows.append({"field": "waiting_on", "value": tab["waiting_on"]})
    return {"name": tab["name"], "show_count": True, "conditions": rows}


def widgets_of(stored):
    """The saved widgets in order, built-ins, pages and cards, with any built-in the saved list lacks after them as it
    comes by default."""
    out, seen = [], set()
    for w in stored or []:
        wid = str(w.get("id") or "")
        if (wid in WIDGETS or ITEM.fullmatch(wid)) and wid not in seen:
            seen.add(w["id"])
            out.append({"id": w["id"], "hidden": bool(w.get("hidden")), "height": w.get("height")})
    return out + [dict(w) for w in DEFAULT_WIDGETS if w["id"] not in seen]


def stored(c, settings, who, bot):
    return c.execute(
        "SELECT tabs,widgets,updated_at,updated_by FROM bot_task_tabs WHERE bot=? AND viewer=?",
        (bot, viewer_key(settings, who, bot)),
    ).fetchone()


def read(c, settings, who, bot, ctx=None):
    """`ctx` (backend/cards.py Ctx) leaves out the pages its reader may not read, so a widget never names one."""
    row = stored(c, settings, who, bot)
    tabs = [legacy(t) for t in json.loads(row["tabs"])] if row else [legacy(t) for t in DEFAULT]
    widgets = widgets_of(json.loads(row["widgets"]) if row and row["widgets"] else None)
    if ctx is not None:
        from . import cards

        # Its pages read and checked a chunk at a time (as a place's pins are), not one by one in the loop.
        pages = [{"item": w["id"]} for w in widgets if w["id"].startswith("page:")]
        if pages:
            cards.prime_pins(ctx, pages, views=False)
        widgets = [w for w in widgets if cards.readable_item(ctx, w["id"])]
    return {
        "bot": bot,
        "tabs": tabs,
        "widgets": widgets,
        "saved": bool(row),
        "personal": personal(settings, bot),
        "updated_at": row["updated_at"] if row else None,
        "updated_by": row["updated_by"] if row else None,
    }


def layout(c, auth, settings, who, bot, ctx=None):
    """The bot's sidebar as the caller may know it, and whether they may read the bot: its saved one when they may,
    else the defaults, none of its saved lists, pages or cards (as GET /api/v2/bots/{bot})."""
    if auth.require_see(c, who, bot)["read"]:
        return read(c, settings, who, bot, ctx), True
    return {
        "bot": bot,
        "tabs": [legacy(t) for t in DEFAULT],
        "widgets": [dict(w) for w in DEFAULT_WIDGETS],
        "saved": False,
        "personal": personal(settings, bot),
        "updated_at": None,
        "updated_by": None,
    }, False


def bad(message):
    return Problem("validation", message, 422)


def names(value, label):
    """A list value ("any of"), or one value; never empty."""
    values = [value] if isinstance(value, str) else value
    if not isinstance(values, list) or not values or not all(isinstance(v, str) and v for v in values):
        raise bad(f"{label} needs one or more values")
    return list(dict.fromkeys(values))


def days(value, label, low=1):
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= 3650:
        raise bad(f"{label} is a number of days from {low} to 3650")
    return value


def condition(c, row):
    """One row, checked and in its stored form: unknown fields and values are refused, named people and bots must
    exist."""
    field, value = row.field, row.value
    kind = FIELDS[field]
    if kind == "statuses":
        value = names(value, "Status")
        if unknown := [v for v in value if v not in ("open", "done", "closed")]:
            raise bad("A status is open, done or closed, not " + ", ".join(unknown))
    elif kind in ("stages", "pipelines"):
        value = names(value, "Stage" if kind == "stages" else "Pipeline")
        table = "stages" if kind == "stages" else "pipelines"
        known = {
            r[0]
            for r in c.execute(
                f"SELECT id FROM {table} WHERE id IN (SELECT value FROM json_each(?))", (json.dumps(value),)
            )
        }
        if unknown := [v for v in value if v not in known]:
            raise bad(f"Unknown {'stage' if kind == 'stages' else 'pipeline'}: " + ", ".join(unknown))
    elif kind == "party":
        mine = ("this_bot", "me", "others") if field == "assigned_to" else ("this_bot", "me")
        if not isinstance(value, str) or not value:
            raise bad("Pick whom for " + field.replace("_", " "))
        if value not in mine:
            found = H.resolve_bot(c, value) if H.is_bot(value) else None
            value = H.bot_actor(found["id"]) if found else value
            actor = value if H.actor_kind(value) in ("bot", "human") else None
            if not actor or H.resolve_actor(c, actor) != actor:
                raise bad("Unknown person or bot: " + value)
    elif kind == "waiting":
        if value not in WAITING:
            raise bad("Waiting on is any, person, bot, me or not_me")
    elif kind == "attention":
        if value != "you":
            raise bad("Needs is you")
    elif kind == "days":
        value = days(value, field.replace("_", " ").capitalize())
    elif kind == "due":
        if value != "overdue":
            value = days(value, "Due within", 0)
    elif kind == "label":
        if not isinstance(value, str) or not 1 <= len(value.strip()) <= 60:
            raise bad("A label is 1 to 60 characters")
        value = value.strip().lower()
    return {"field": field, "value": value}


def clean(c, tabs):
    """Each default tab at most once; every editable condition uses the same validation."""
    out, builtins = [], set()
    for tab in tabs:
        if tab.builtin:
            if tab.builtin in builtins:
                raise bad("Each built-in tab can be listed once")
            if tab.types or tab.states or tab.waiting_on or (tab.builtin == "done" and tab.conditions):
                raise bad("A built-in tab cannot use legacy fields; Done recently keeps its own filter")
            builtins.add(tab.builtin)
            item = {"builtin": tab.builtin, "name": tab.name, "show_count": tab.show_count}
            if tab.builtin in DEFAULT_CONDITIONS:
                item["conditions"] = (
                    [condition(c, r) for r in tab.conditions]
                    if "conditions" in tab.model_fields_set
                    else DEFAULT_CONDITIONS[tab.builtin]
                )
            out.append(item)
            continue
        if tab.conditions and (tab.types or tab.states or tab.waiting_on):
            raise bad("A tab has rows or types and states, not both")
        if not tab.conditions and (tab.types or tab.states or tab.waiting_on):
            # Task-list tabs 2/3's shape, from a client that still sends it.
            if not tab.states:
                raise bad("Pick at least one state for " + tab.name)
            rows = legacy({"name": tab.name, "types": tab.types, "states": tab.states, "waiting_on": tab.waiting_on})[
                "conditions"
            ]
            tab = tab.model_copy(update={"conditions": [M.BotTaskCondition(**r) for r in rows]})
        out.append(
            {"name": tab.name, "show_count": tab.show_count, "conditions": [condition(c, r) for r in tab.conditions]}
        )
    return out


def clean_widgets(widgets):
    ids = [w.id for w in widgets]
    if len(ids) != len(set(ids)):
        raise bad("Each widget can be listed once")
    return widgets_of([w.model_dump() for w in widgets])


def keep_unread(ctx, before, after):
    """The saved pages a writer may not read stay where they were: a save never drops what it could not see."""
    from . import cards

    sent = {w["id"] for w in after}
    out = list(after)
    for at, w in enumerate(before):
        if w["id"] not in sent and not cards.readable_item(ctx, w["id"]):
            out.insert(min(at, len(out)), w)
    return out


def write_widgets(ctx, bot, widgets):
    """Save the sidebar's widgets (the tabs as they are, the defaults when none are saved) and its pins with them."""
    from . import cards

    c, settings, who = ctx.c, ctx.settings, ctx.who
    if any(ITEM.fullmatch(w["id"]) for w in widgets) and personal(settings, bot):
        raise bad("The Assistant's sidebar holds its own widgets; pin pages to another agent's sidebar")
    was = stored(c, settings, who, bot)
    tabs = was["tabs"] if was else json.dumps([legacy(t) for t in DEFAULT])
    c.execute(
        "INSERT INTO bot_task_tabs(bot,viewer,tabs,widgets,updated_at,updated_by) VALUES(?,?,?,?,?,?) "
        "ON CONFLICT(bot,viewer) DO UPDATE SET widgets=excluded.widgets,updated_at=excluded.updated_at,"
        "updated_by=excluded.updated_by",
        (bot, viewer_key(settings, who, bot), tabs, json.dumps(widgets), H.now(), who.actor),
    )
    if not personal(settings, bot):
        from . import events

        cards.sync_bot(ctx, bot, widgets)
        events.sidebar_moved(c, bot)


def saved_widgets(ctx, bot):
    row = stored(ctx.c, ctx.settings, ctx.who, bot)
    return widgets_of(json.loads(row["widgets"]) if row and row["widgets"] else None)


def known(ctx, widgets):
    """The widgets this reader may know are there, as `read` gives them: a page they may not read leaves no trace."""
    from . import cards

    return [w for w in widgets if cards.readable_item(ctx, w["id"])]


def spot(ctx, widgets, position):
    """Where in the saved list a widget put at `position` goes. A position counts the widgets its reader may know,
    0 the top: before the one there, or after them all, so a page they may not read keeps its place among the rest."""
    seen = known(ctx, widgets)
    if position is None or position >= len(seen):
        return len(widgets)
    return next(i for i, w in enumerate(widgets) if w["id"] == seen[position]["id"])


def add_widget(ctx, bot, item, position=None):
    widgets = saved_widgets(ctx, bot)
    if any(w["id"] == item for w in widgets):
        raise Problem("conflict", "Already pinned here", 409)
    if len([w for w in widgets if ITEM.fullmatch(w["id"])]) >= M.SIDEBAR_ITEMS:
        raise Problem("too_many", f"A sidebar holds {M.SIDEBAR_ITEMS} pages and cards", 409)
    widgets.insert(spot(ctx, widgets, position), {"id": item, "hidden": False, "height": None})
    write_widgets(ctx, bot, widgets)


def edit_widget(ctx, bot, wid, hidden=None, position=None):
    """Hide, show or move one widget (a built-in, or a pinned page or card) in the saved list, as it stands in this
    write: nothing else in it, and none of the tabs, changes. A position counts the widgets its reader may know (spot),
    0 the top."""
    widgets = saved_widgets(ctx, bot)
    at = next((i for i, w in enumerate(widgets) if w["id"] == wid), None)
    if at is None:
        raise Problem("not_found", "Not on this sidebar", 404)
    seen = [w["id"] for w in known(ctx, widgets)]
    entry = widgets.pop(at)
    if hidden is not None:
        entry["hidden"] = bool(hidden)
    # Moved to where its reader already sees it: it stays put, a page they may not read beside it too.
    stays = position is None or wid in seen and seen.index(wid) == position
    widgets.insert(at if stays else spot(ctx, widgets, position), entry)
    write_widgets(ctx, bot, widgets)


def remove_widget(ctx, bot, item):
    write_widgets(ctx, bot, [w for w in saved_widgets(ctx, bot) if w["id"] != item])


def order_widgets(ctx, bot, items):
    """The pages and cards in this order, in the slots they hold among the built-ins."""
    widgets = saved_widgets(ctx, bot)
    by_id, queue = {w["id"]: w for w in widgets}, iter(items)
    write_widgets(ctx, bot, [by_id[next(queue)] if ITEM.fullmatch(w["id"]) else w for w in widgets])


# ---- what a filter shows


def ago(n):
    return (datetime.now(timezone.utc) - timedelta(days=n)).strftime("%Y-%m-%dT%H:%M:%S")


def party_sql(column, value, bot, viewer):
    if value == "this_bot":
        return f"{column}=?", ["bot:" + bot]
    if value == "me":
        return f"{column}=?", [viewer]
    if value == "others":
        return f"coalesce({column},'') NOT IN (?,?)", [viewer, "bot:" + bot]
    return f"{column}=?", [value]


def waits_ids(c, bot, value, viewer):
    """The bot's open tasks (held or asked for) that wait as `value` says, from the engine's reads (`H.task_waits`):
    `any` on someone or something other than the bot itself, `person` on a person, `bot` on another bot, `me` on the
    viewer, `not_me` on anyone or anything but the bot and the viewer, `you` (Needs you) the viewer's own open tasks
    and every one that waits on them."""
    from . import waiting_on as W

    ids = [
        r[0]
        for r in c.execute(
            "SELECT id FROM tasks WHERE status='open' AND (owner_id=? OR requester_id=?)", ("bot:" + bot, "bot:" + bot)
        )
    ]
    owners = dict(
        c.execute(
            "SELECT id, owner_id FROM tasks WHERE id IN (SELECT value FROM json_each(?))", (json.dumps(ids),)
        ).fetchall()
    )
    me, out = "bot:" + bot, []
    for task_id, waits in H.task_waits(c, ids).items():
        head = waits[0] if waits else None
        who = getattr(head, "who", None)
        state = getattr(head, "state", None)
        if value == "you":
            hit = owners.get(task_id) == viewer or any(w.state == W.PERSON and w.who == viewer for w in waits)
        elif value == "me":
            hit = any(w.state == W.PERSON and w.who == viewer for w in waits)
        elif value == "person":
            hit = state == W.PERSON and who != me
        elif value == "bot":
            hit = state in (W.BOT, W.PAUSED) and bool(who) and who != me
        elif value == "any":
            hit = bool(head) and who != me
        else:  # not_me
            hit = bool(head) and who not in (me, viewer)
        if hit:
            out.append(task_id)
    return out


def tab_sql(c, tab, bot, viewer):
    """A filter's WHERE over the bot's tasks: every row, then finished tasks only for the window it names (two weeks
    when it names none) and never a routine's finished runs."""
    where, args, window = (
        ["id IN (SELECT id FROM tasks WHERE owner_id=? UNION SELECT id FROM tasks WHERE requester_id=?)"],
        ["bot:" + bot, "bot:" + bot],
        RECENT_DAYS,
    )
    for row in tab["conditions"]:
        field, value = row["field"], row["value"]
        many = lambda column: (f"{column} IN (SELECT value FROM json_each(?))", [json.dumps(value)])
        if field == "status":
            part = many("status")
        elif field == "stage":
            part = many("stage_id")
        elif field == "pipeline":
            part = many("pipeline_id")
        elif field == "assigned_to":
            part = party_sql("owner_id", value, bot, viewer)
        elif field == "asked_by":
            part = party_sql("requester_id", value, bot, viewer)
        elif field in ("needs", "waiting_on"):
            found = waits_ids(c, bot, "you" if field == "needs" else value, viewer)
            part = "id IN (SELECT value FROM json_each(?))", [json.dumps(found)]
        elif field == "created_within":
            part = "created_at>=?", [ago(value)]
        elif field == "updated_within":
            part = "updated_at>=?", [ago(value)]
        elif field == "done_within":
            window = None
            part = "coalesce(done_at,closed_at,'')>=?", [ago(value)]
        elif field == "due":
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            if value == "overdue":
                part = (
                    "coalesce(due_at,'')!='' AND substr(due_at,1,10)<? AND status='open'",
                    [today],
                )
            else:
                until = (datetime.now(timezone.utc) + timedelta(days=value)).strftime("%Y-%m-%d")
                part = "coalesce(due_at,'')!='' AND substr(due_at,1,10) BETWEEN ? AND ?", [today, until]
        else:  # label
            part = (
                "EXISTS (SELECT 1 FROM task_tags JOIN tags ON tags.id=task_tags.tag_id "
                "WHERE task_tags.task_id=tasks.id AND tags.key=?)",
                [value],
            )
        where.append(part[0])
        args += part[1]
    finished = "status IN ('done','closed')"
    if window:
        where.append(f"(NOT {finished} OR coalesce(done_at,closed_at,updated_at,'')>=?)")
        args.append(ago(window))
    where.append(
        f"NOT ({finished} AND (EXISTS (SELECT 1 FROM schedule_occurrences s WHERE s.task_id=tasks.id) "
        "OR coalesce(body,'') LIKE '%from schedule%'))"
    )
    return " AND ".join(where), args


BRIEF = (
    "body",
    "acceptance_criteria",
    "acceptance",
    "public_title",
    "public_summary",
    "requester_count",
    "external_requesters",
    "internal_requesters",
    "important_requesters",
    "organization",
    "size",
)


@dataclass(frozen=True)
class Services:
    task_views: Callable[..., Any] | None


def wire(app: Any, task_views: Callable[..., Any] | None = None) -> None:
    app.state.bot_task_tabs_services = Services(task_views=task_views)


def services(request: Request) -> Services:
    return request.app.state.bot_task_tabs_services


router = api_routing.router()


@router.get(
    "/api/v2/bots/{bot}/task-tabs",
    **api_v2(
        "Bots",
        "getBotSidebar",
        "A bot's sidebar: its widgets (built-ins, pinned pages and cards) and task tabs in order, as the caller sees it",
        "BotSidebar",
    ),
)
def task_tabs(request: Request, bot: str, deps: Injected):
    """The bot's sidebar: its widgets in order and its task tabs in order (the defaults until someone saves a
    layout), and whether the caller may change them. The Assistant's are the caller's own. One who may see the bot
    but not read it gets the defaults: none of its saved lists, pages or cards (as GET /api/v2/bots/{bot})."""
    from .cards import Ctx

    store = deps.store
    auth = deps.auth
    settings = deps.settings
    who = request.state.identity
    auth.domain(who)
    with store.read_transaction() as c:
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
        if not H.bot(c, bot):
            raise Problem("not_found", "Bot not found", 404)
        out, readable = layout(c, auth, settings, who, bot, Ctx(c, auth, who, settings))
        return {**out, "can_edit": readable and may_edit(c, auth, settings, who, bot)}


@router.get("/api/v2/bots/{bot}/task-tabs/tasks")
def task_tabs_tasks(request: Request, bot: str, deps: Injected, tab: str = "", before: str = "", match_ids: str = ""):
    """What each filter tab shows the caller: its count and its newest tasks, among the tasks the bot holds or
    asked for that the caller may read, with `next` when it has more. `tab` (a key, c0, c1…) reads that tab alone
    and `before` (a tab's `next`) its next page. Default filters use their stable built-in keys;
    Done recently is drawn by the page from its own reads. `match_ids` optionally checks supplemental
    question IDs against Needs you, so its count can deduplicate even beyond the current page."""
    store = deps.store
    auth = deps.auth
    settings = deps.settings
    task_views = services(request).task_views
    who = request.state.identity
    auth.domain(who)
    after = before.rsplit("|", 1) if before else None
    if after is not None and (not tab or len(after) != 2):
        raise bad("before needs its tab and is a tab's next")
    with store.read_transaction() as c:
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
        if not H.bot(c, bot):
            raise Problem("not_found", "Bot not found", 404)
        tabs = layout(c, auth, settings, who, bot)[0]["tabs"]  # one who only sees the bot: the default lists
        visible = auth.task_sql(c, who)
        out, ids = [], []
        for at, layout_tab in enumerate(tabs):
            key = layout_tab.get("builtin") or "c" + str(at)
            if key == "done" or tab and tab != key:
                continue
            where, args = tab_sql(c, layout_tab, bot, who.actor)
            where = f"({visible}) AND {where}"
            count = cast(sqlite3.Row, c.execute(f"SELECT count(*) FROM tasks WHERE {where}", args).fetchone())[0]
            page, page_args = where, list(args)
            if after:
                page += " AND (created_at<? OR created_at=? AND id<?)"
                page_args += [after[0], after[0], after[1]]
            found = c.execute(
                f"SELECT id, created_at FROM tasks WHERE {page} ORDER BY created_at DESC, id DESC LIMIT ?",
                (*page_args, ROWS + 1),
            ).fetchall()
            more = len(found) > ROWS
            found = found[:ROWS]
            matched = []
            if key == "needs" and match_ids:
                matched = [
                    r[0]
                    for r in c.execute(
                        f"SELECT id FROM tasks WHERE {where} AND id IN (SELECT value FROM json_each(?))",
                        (*args, json.dumps(match_ids.split(","))),
                    )
                ]
            out.append(
                {
                    "key": key,
                    "name": layout_tab["name"],
                    "count": count,
                    "ids": [r[0] for r in found],
                    "next": f"{found[-1][1]}|{found[-1][0]}" if more else None,
                    **({"matched_ids": matched} if key == "needs" else {}),
                }
            )
            ids += [r[0] for r in found]
        unique = list(dict.fromkeys(ids))
        rows = H.tasks(c, ids=unique, limit=max(1, len(unique)), visible=visible) if unique else []
        rows = task_views(rows, c, who, visible) if task_views else rows
        for row in rows:
            for field in BRIEF:
                row.pop(field, None)
        return {"bot": bot, "tabs": out, "tasks": rows}


@router.put("/api/v2/bots/{bot}/task-tabs")
def task_tabs_save(request: Request, bot: str, body: M.BotTaskTabs, deps: Injected):
    """Save the bot's sidebar: the whole tab list in order and, when sent, the widgets in order. `tabs: null` goes
    back to the defaults, widgets and all; leaving `widgets` out keeps the saved ones."""
    from .cards import Ctx

    store = deps.store
    auth = deps.auth
    mutate = deps.mutate
    settings = deps.settings
    with store.read() as c:
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)

    def work(c):
        who = request.state.identity
        if not H.bot(c, bot):
            raise Problem("not_found", "Bot not found", 404)
        auth.require_see(c, who, bot)
        if not may_edit(c, auth, settings, who, bot):
            raise Problem("forbidden", "Only the bot or a person who manages it changes its sidebar", 403)
        viewer = viewer_key(settings, who, bot)
        ctx = Ctx(c, auth, who, settings)
        if body.tabs is None:
            c.execute("DELETE FROM bot_task_tabs WHERE bot=? AND viewer=?", (bot, viewer))
            if not viewer:
                from . import cards

                from . import events

                cards.sync_bot(ctx, bot, DEFAULT_WIDGETS)
                events.sidebar_moved(c, bot)
        else:
            if not body.tabs:
                raise bad("Keep at least one tab")
            was = stored(c, settings, who, bot)
            tabs = json.dumps(clean(c, body.tabs))
            c.execute(
                "INSERT INTO bot_task_tabs(bot,viewer,tabs,widgets,updated_at,updated_by) "
                "VALUES(?,?,?,?,?,?) ON CONFLICT(bot,viewer) DO UPDATE SET tabs=excluded.tabs,"
                "updated_at=excluded.updated_at,updated_by=excluded.updated_by",
                (bot, viewer, tabs, was["widgets"] if was else None, H.now(), who.actor),
            )
            if "widgets" in body.model_fields_set:
                if body.widgets is None:
                    write_widgets(ctx, bot, keep_unread(ctx, saved_widgets(ctx, bot), list(DEFAULT_WIDGETS)))
                    if not any(ITEM.fullmatch(w["id"]) for w in saved_widgets(ctx, bot)):
                        c.execute("UPDATE bot_task_tabs SET widgets=NULL WHERE bot=? AND viewer=?", (bot, viewer))
                else:
                    widgets = keep_unread(ctx, saved_widgets(ctx, bot), clean_widgets(body.widgets))
                    # Built-ins left out come back, and pages its writer may not read stay: the whole list is what
                    # positions count, so it never runs past the furthest position a pin may be moved to.
                    if len(widgets) > M.SIDEBAR_WIDGETS:
                        raise bad(f"A sidebar holds {M.SIDEBAR_WIDGETS} widgets, its built-in sections among them")
                    write_widgets(ctx, bot, widgets)
        if not viewer:
            H.event(c, who.actor, "bot.task_tabs_changed", bot, {"tabs": None if body.tabs is None else len(body.tabs)})
        return {**read(c, settings, who, bot, ctx), "can_edit": True}

    return mutate(request, body, work)


@router.patch(
    "/api/v2/bots/{bot}/task-tabs/widgets/{widget}",
    **api_v2(
        "Bots",
        "updateBotSidebarWidget",
        "Hide, show or move one thing on a bot's sidebar (updates, tasks, files, tools, page:<id> or card:<id>); "
        "a position counts everything there, 0 the top",
        "BotSidebar",
    ),
)
def task_tabs_widget(request: Request, bot: str, widget: str, body: M.BotSidebarWidgetEdit, deps: Injected):
    """One widget hidden, shown or moved in the same write that reads the list, so a pin or a tab saved meanwhile
    stays."""
    from .cards import Ctx

    store = deps.store
    auth = deps.auth
    mutate = deps.mutate
    settings = deps.settings
    with store.read() as c:
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)

    def work(c):
        who = request.state.identity
        if not H.bot(c, bot):
            raise Problem("not_found", "Bot not found", 404)
        auth.require_see(c, who, bot)
        if not may_edit(c, auth, settings, who, bot):
            raise Problem("forbidden", "Only the bot or a person who manages it changes its sidebar", 403)
        from . import cards

        ctx = Ctx(c, auth, who, settings)
        if not cards.readable_item(ctx, widget):
            raise Problem("not_found", "Not on this sidebar", 404)
        edit_widget(ctx, bot, widget, body.hidden, body.position)
        if not viewer_key(settings, who, bot):
            H.event(c, who.actor, "bot.task_tabs_changed", bot, {"widget": widget})
        return {**read(c, settings, who, bot, ctx), "can_edit": True}

    return mutate(request, body, work)
