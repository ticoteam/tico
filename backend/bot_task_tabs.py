"""A bot's sidebar layout (Editable bot sidebar): the order of its widgets, which are hidden and how tall each may
grow, and the four fixed tabs over its task list.

A layout belongs to the bot, not to whoever looks: everyone who opens the bot's page sees the same sidebar, and
changing one bot's never moves another's. The Assistant is the exception, since its list is each person's own: there
every person keeps a layout of their own. A bot without a saved layout shows Updates, Tasks and Files in that order (as
the web's agent page draws them, under what waits on the viewer).

The tabs are fixed (TABS): Needs you, Open, Waiting and Assigned to others, over the tasks the bot holds or asked for.
"Needs you" and "Assigned to others" mean the person looking, so the server counts each tab for its viewer. What a task
waits on is read from the engine (`H.task_waits`), never stored or rebuilt in SQL. The `tabs` column of a saved layout
held editable filters once; it is never read, so a layout saved with them reads as any other. The layout is display
state only: it changes no task and no one's access, and a tab shows only tasks the viewer could already read.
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

# Finished tasks a tab shows: the last two weeks, as Done recently.
RECENT_DAYS = 14
# Rows sent per tab in one read; its count is exact, and `next` reads the rest a page at a time.
ROWS = 200

# key -> name, in the order the page lists them.
TABS = {"needs": "Needs you", "active": "Open", "blocked": "Waiting", "others": "Assigned to others"}
# What each tab showed when tabs were editable filters, kept on the read so a client of the stable API still finds
# its fields: `builtin` (none for Assigned to others, as then), `show_count` and the rows (`conditions`) it matches.
SHOWN = {
    "needs": {"builtin": "needs", "conditions": [{"field": "needs", "value": "you"}]},
    "active": {
        "builtin": "active",
        "conditions": [{"field": "assigned_to", "value": "this_bot"}, {"field": "status", "value": ["open"]}],
    },
    "blocked": {
        "builtin": "blocked",
        "conditions": [{"field": "assigned_to", "value": "this_bot"}, {"field": "waiting_on", "value": "not_me"}],
    },
    "others": {
        "conditions": [
            {"field": "asked_by", "value": "this_bot"},
            {"field": "assigned_to", "value": "others"},
            {"field": "status", "value": ["open"]},
        ]
    },
}
# In the order the agent page draws them when nothing is saved; an old saved "routines" is dropped: they are automations.
# A built-in added later goes last, so a saved layout keeps its order and gains it at the bottom (widgets_of).
WIDGETS = ("updates", "tasks", "files", "tools")
DEFAULT_WIDGETS = [{"id": w, "hidden": False, "height": None} for w in WIDGETS]
# Pages and cards pinned to the sidebar (backend/cards.py): any number, beside or instead of the built-ins.
ITEM = re.compile(r"(page|card):[A-Za-z0-9_.-]{1,100}")


def tabs():
    return [{"key": k, "name": n, "show_count": True, **SHOWN[k]} for k, n in TABS.items()]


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
        "SELECT widgets,updated_at,updated_by FROM bot_task_tabs WHERE bot=? AND viewer=?",
        (bot, viewer_key(settings, who, bot)),
    ).fetchone()


def unsaved(settings, bot):
    return {
        "bot": bot,
        "tabs": tabs(),
        "widgets": [dict(w) for w in DEFAULT_WIDGETS],
        "saved": False,
        "personal": personal(settings, bot),
        "updated_at": None,
        "updated_by": None,
    }


def read(c, settings, who, bot, ctx=None):
    """`ctx` (backend/cards.py Ctx) leaves out the pages its reader may not read, so a widget never names one. A row
    saved with no widgets (only the filters it once held) is no saved layout."""
    row = stored(c, settings, who, bot)
    if not (row and row["widgets"]):
        return unsaved(settings, bot)
    widgets = widgets_of(json.loads(row["widgets"]))
    if ctx is not None:
        from . import cards

        # Its pages read and checked a chunk at a time (as a place's pins are), not one by one in the loop.
        pages = [{"item": w["id"]} for w in widgets if w["id"].startswith("page:")]
        if pages:
            cards.prime_pins(ctx, pages, views=False)
        widgets = [w for w in widgets if cards.readable_item(ctx, w["id"])]
    return {
        **unsaved(settings, bot),
        "widgets": widgets,
        "saved": True,
        "updated_at": row["updated_at"],
        "updated_by": row["updated_by"],
    }


def bad(message):
    return Problem("validation", message, 422)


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
    """Save the sidebar's widgets and its pins with them."""
    from . import cards

    c, settings, who = ctx.c, ctx.settings, ctx.who
    if any(ITEM.fullmatch(w["id"]) for w in widgets) and personal(settings, bot):
        raise bad("The Assistant's sidebar holds its own widgets; pin pages to another agent's sidebar")
    # `tabs` is never read (the module's docstring); a new row stores none, an old one keeps what it held.
    c.execute(
        "INSERT INTO bot_task_tabs(bot,viewer,tabs,widgets,updated_at,updated_by) VALUES(?,?,'[]',?,?,?) "
        "ON CONFLICT(bot,viewer) DO UPDATE SET widgets=excluded.widgets,updated_at=excluded.updated_at,"
        "updated_by=excluded.updated_by",
        (bot, viewer_key(settings, who, bot), json.dumps(widgets), H.now(), who.actor),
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
    write: nothing else in it changes. A position counts the widgets its reader may know (spot),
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


def ago(n):
    return (datetime.now(timezone.utc) - timedelta(days=n)).strftime("%Y-%m-%dT%H:%M:%S")


def waits_ids(c, bot, value, viewer):
    """The bot's open tasks (held or asked for) that wait as `value` says, from the engine's reads (`H.task_waits`):
    `you` (Needs you) the viewer's own open tasks and every one that waits on them, `not_me` (Waiting) those waiting on
    anyone or anything but the bot and the viewer."""
    from . import waiting_on as W

    me = "bot:" + bot
    owners = dict(
        c.execute("SELECT id, owner_id FROM tasks WHERE status='open' AND (owner_id=? OR requester_id=?)", (me, me))
    )
    out = []
    for task_id, waits in H.task_waits(c, list(owners)).items():
        if value == "you":
            hit = owners.get(task_id) == viewer or any(w.state == W.PERSON and w.who == viewer for w in waits)
        else:
            hit = bool(waits) and getattr(waits[0], "who", None) not in (me, viewer)
        if hit:
            out.append(task_id)
    return out


def tab_sql(c, key, bot, viewer):
    """A tab's WHERE over the bot's tasks (TABS), then finished tasks only from the last two weeks and never a
    routine's finished runs."""
    me = "bot:" + bot
    where = ["id IN (SELECT id FROM tasks WHERE owner_id=? UNION SELECT id FROM tasks WHERE requester_id=?)"]
    args: list[Any] = [me, me]
    if key == "needs":
        where.append("id IN (SELECT value FROM json_each(?))")
        args.append(json.dumps(waits_ids(c, bot, "you", viewer)))
    elif key == "active":
        where.append("owner_id=? AND status='open'")
        args.append(me)
    elif key == "blocked":
        where.append("owner_id=? AND id IN (SELECT value FROM json_each(?))")
        args += [me, json.dumps(waits_ids(c, bot, "not_me", viewer))]
    else:  # others
        where.append("requester_id=? AND coalesce(owner_id,'') NOT IN (?,?) AND status='open'")
        args += [me, viewer, me]
    finished = "status IN ('done','closed')"
    where.append(f"(NOT {finished} OR coalesce(done_at,closed_at,updated_at,'')>=?)")
    args.append(ago(RECENT_DAYS))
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
        "A bot's sidebar: its widgets (built-ins, pinned pages and cards) in order and its task tabs, as the caller "
        "sees it",
        "BotSidebar",
    ),
)
def task_tabs(request: Request, bot: str, deps: Injected):
    """The bot's sidebar: its widgets in order (the defaults until someone saves a layout) and its tabs, and whether
    the caller may change the layout. The Assistant's is the caller's own. One who may see the bot but not read it gets
    the defaults: none of its pages or cards (as GET /api/v2/bots/{bot})."""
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
        if not auth.require_see(c, who, bot)["read"]:
            return {**unsaved(settings, bot), "can_edit": False}
        out = read(c, settings, who, bot, Ctx(c, auth, who, settings))
        return {**out, "can_edit": may_edit(c, auth, settings, who, bot)}


@router.get("/api/v2/bots/{bot}/task-tabs/tasks")
def task_tabs_tasks(request: Request, bot: str, deps: Injected, tab: str = "", before: str = "", match_ids: str = ""):
    """What each tab shows the caller: its count and its newest tasks, among the tasks the bot holds or asked for
    that the caller may read, with `next` when it has more. `tab` (a key of TABS) reads that tab alone and `before`
    (a tab's `next`) its next page. `match_ids` optionally checks supplemental question IDs against Needs you, so its
    count can deduplicate even beyond the current page."""
    store = deps.store
    auth = deps.auth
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
        auth.require_see(c, who, bot)
        visible = auth.task_sql(c, who)
        out, ids = [], []
        for key, name in TABS.items():
            if tab and tab != key:
                continue
            where, args = tab_sql(c, key, bot, who.actor)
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
                    "name": name,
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
def task_tabs_save(request: Request, bot: str, body: M.BotSidebarLayout, deps: Injected):
    """Save the bot's sidebar widgets in order; `widgets: null` goes back to the defaults, keeping the pages its writer
    may not read."""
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
        if body.widgets is None:
            write_widgets(ctx, bot, keep_unread(ctx, saved_widgets(ctx, bot), list(DEFAULT_WIDGETS)))
            if not any(ITEM.fullmatch(w["id"]) for w in saved_widgets(ctx, bot)):
                c.execute("UPDATE bot_task_tabs SET widgets=NULL WHERE bot=? AND viewer=?", (bot, viewer))
        else:
            widgets = keep_unread(ctx, saved_widgets(ctx, bot), clean_widgets(body.widgets))
            # Built-ins left out come back, and pages its writer may not read stay: the whole list is what positions
            # count, so it never runs past the furthest position a pin may be moved to.
            if len(widgets) > M.SIDEBAR_WIDGETS:
                raise bad(f"A sidebar holds {M.SIDEBAR_WIDGETS} widgets, its built-in sections among them")
            write_widgets(ctx, bot, widgets)
        if not viewer:
            count = None if body.widgets is None else len(body.widgets)
            H.event(c, who.actor, "bot.task_tabs_changed", bot, {"widgets": count})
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
    """One widget hidden, shown or moved in the same write that reads the list, so a pin saved meanwhile stays."""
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
