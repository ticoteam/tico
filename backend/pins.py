"""An agent's sidebar pins (docs/overview.md).

A pin puts a page (`page:<file id>`) on an agent's sidebar, the one place: `bot:<slug>`. Its rows follow the page
widgets saved with the sidebar (backend/bot_task_tabs.py), which keeps their order. The bot and the people who manage
it arrange it; whoever may read the bot reads it.

Pinning never widens who may read a page: each page on a sidebar is still read with its reader's own rights, and one
they may not read leaves no trace. A bot pins only its own pages. Every pin and unpin of a page is in the file's
activity. Pins at places retired since (the Dashboard, team, task, Growth and Company pages) stay in the database but
are no place: nothing reads them as one.
"""

from fastapi import Request
from pydantic import Field

from . import api_routing
from . import models as M
from . import read_cache
from .store import H, Problem, encode
from .api_contract import api_v2
from .deps import Injected, of as deps_of

SIZES = ("small", "medium", "large")
PLACE_MAX = 60  # pins at one place
# The furthest place a pin may be put: past the end of the fullest agent sidebar a layout may save, whose positions
# count its built-in sections too (models.SIDEBAR_WIDGETS), so every position listed is one a pin may be moved to.
SPOT_MAX = M.SIDEBAR_WIDGETS


class PinAdd(M.Contract):
    place: str = Field(max_length=200)
    item: str = Field(max_length=200)
    size: str = Field(default="medium", max_length=10)
    position: int | None = Field(default=None, ge=0, le=SPOT_MAX)


class PinEdit(M.Contract):
    size: str | None = Field(default=None, max_length=10)
    position: int | None = Field(default=None, ge=0, le=SPOT_MAX)


class PlaceOrder(M.Contract):
    ids: list[str] = Field(max_length=PLACE_MAX)


def bad(message):
    return Problem("validation", message, 422)


class Ctx:
    """One reader's request: what they may read, each worked out once however many pins ask."""

    def __init__(self, c, auth, who, settings=None, pages=None):
        self.c, self.auth, self.who, self.settings = c, auth, who, settings
        self.pages = pages  # backend/pages.py Pages: a pinned page's full read (status line, src)
        self._memo = {}

    def memo(self, key, make):
        if key not in self._memo:
            self._memo[key] = make()
        return self._memo[key]


def page_brief(row):
    return {
        "file_id": row["id"],
        "title": row["title"],
        "bot": row["bot_id"],
        "updated_at": row["last_activity_at"],
        "archived": bool(row["archived"]),
    }


def page_read(ctx, row, files_cache):
    """A pinned page as pageCard draws it: the contract's page read (status line fields and a fresh src)."""
    pages = ctx.pages
    found = None
    if pages is not None:
        known = ctx.memo("pages_found", dict)  # prime_pins reads the place's pages together
        if row["id"] not in known:
            known[row["id"]] = pages.rows(ctx.c, [row["id"]]).get(row["id"])
        found = known[row["id"]]
    if not found:
        return page_brief(row)
    return {**page_brief(row), **pages.view(ctx.c, ctx.who, found, pages.page_of(found), files_cache)}


_PAGE_COLS = (
    "f.id,f.title,f.bot_id,f.scope,f.task_id,f.conversation_id,f.state,f.archived,f.current_version,f.last_activity_at"
)
PAGE_ROW_SQL = (
    f"SELECT {_PAGE_COLS} FROM pages p JOIN bot_files f ON f.id=p.file_id WHERE p.file_id=? AND f.state<>'deleted'"
)


def page_row(c, fid):
    """A page's file, or None for anything that is not a page (or was deleted for good)."""
    return read_cache.one(c, PAGE_ROW_SQL, (fid,))


def pinned_places(ctx, fid):
    """The agent sidebars a page is pinned to that the reader may open: [{place, label}]."""
    from . import names, relationship_runs

    if ctx.who.actor == relationship_runs.ACTOR:
        return []
    out = []
    for (place,) in ctx.c.execute(
        "SELECT DISTINCT place FROM pins WHERE item=? AND place LIKE 'bot:%' ORDER BY place", ("page:" + fid,)
    ):
        try:
            ident = require_view(ctx, place)
        except Problem:
            continue
        out.append({"place": place, "label": names.lookup(ctx.c, {"bot:" + ident}).get("bot:" + ident) or ident})
    return out


# ---- the place: an agent's sidebar


def parse(ctx, place):
    """The bot of a `bot:<slug>` place that exists, else 404."""
    kind, _, ident = str(place or "").strip().partition(":")
    if kind == "bot" and ident:
        ident = (H.resolve_bot(ctx.c, ident) or {}).get("id", ident)
        if H.bot(ctx.c, ident):
            return ident
    raise Problem("not_found", "No such place: a place is an agent's sidebar, bot:<slug>", 404)


def may_view(ctx, bot):
    return ctx.who.role in ("owner", "human", "bot") and bool(ctx.auth.bot_access(ctx.c, ctx.who, bot)["read"])


def may_manage(ctx, bot):
    """The bot and the people who manage it; the Assistant's sidebar holds its own widgets, never pins."""
    from . import bot_task_tabs as T

    return not T.personal(ctx.settings, bot) and T.may_edit(ctx.c, ctx.auth, ctx.settings, ctx.who, bot)


def require_view(ctx, place):
    bot = parse(ctx, place)
    if not may_view(ctx, bot):
        raise Problem("forbidden", "Not shared with you", 403)
    return bot


def require_manage(ctx, place):
    bot = require_view(ctx, place)
    if not may_manage(ctx, bot):
        raise Problem("forbidden", "The bot and the people who manage it arrange its sidebar", 403)
    return bot


def pins_at(c, place):
    return [dict(r) for r in c.execute("SELECT * FROM pins WHERE place=? ORDER BY position, created_at, id", (place,))]


def prime_pins(ctx, pins, views=True):
    """Read the pages `pins` point at, one query a chunk, and seed read_cache with them, so the per-pin reads in
    pin_view take no statement of their own. Each row is the one its own lookup would read. `views=False` stops at the
    page rows and who may read them (all a sidebar's layout asks), not each page's full read."""
    from . import files as F

    c = ctx.c
    ids = {pin["item"][5:] for pin in pins if (pin.get("item") or "").startswith("page:")}
    pages = {}
    sql = (
        f"SELECT {_PAGE_COLS} FROM pages p JOIN bot_files f ON f.id=p.file_id "
        "WHERE p.file_id IN (%s) AND f.state<>'deleted'"
    )
    for part in H.chunks(sorted(ids)):
        for row in c.execute(sql % ",".join("?" * len(part)), part):
            pages[row["id"]] = row
    read_cache.prime(c, PAGE_ROW_SQL, {(fid,): pages.get(fid) for fid in ids})
    if pages:
        from . import pages as PG

        F.prime_visible(c, list(pages.values()))
        if not views:
            return
        PG.prime_views(c, list(pages.values()))
        if ctx.pages is not None:
            found = ctx.pages.rows(c, sorted(pages))
            ctx.memo("pages_found", dict).update({fid: found.get(fid) for fid in ids})


def pin_view(ctx, pin, files_cache):
    """A pin as its reader gets it, or None when it shows them nothing: a page they may not read leaves no trace."""
    from . import files as F

    kind, _, ident = (pin["item"] or "").partition(":")
    if kind != "page":
        return None
    row = page_row(ctx.c, ident)
    if not row or not F.file_visible(ctx.c, ctx.auth, ctx.who, row, files_cache):
        return None
    return {
        **{k: pin.get(k) for k in ("id", "item", "position", "size", "made_by")},
        "page": page_read(ctx, row, files_cache),
    }


def place_view(ctx, place):
    from . import bot_task_tabs as T

    bot = require_view(ctx, place)
    place = "bot:" + bot
    pins = pins_at(ctx.c, place)
    prime_pins(ctx, pins)
    cache = ctx.memo("file_cache", dict)
    shown = [view for view in (pin_view(ctx, pin, cache) for pin in pins) if view]
    # A position on an agent's sidebar counts its built-in sections too, and only what its reader may know is there
    # (bot_task_tabs.spot), as moving a pin there does: a pin moved to the position it is listed at stays put.
    spots = {w["id"]: at for at, w in enumerate(T.known(ctx, T.saved_widgets(ctx, bot)))}
    for at, view in enumerate(shown):
        view["position"] = spots.get(view["item"], at)
    return {"place": place, "kind": "bot", "saved": True, "can_edit": may_manage(ctx, bot), "pins": shown}


# ---- writes


def size_of(value):
    if value not in SIZES:
        raise bad("A size is small, medium or large")
    return value


def file_activity(c, fid, actor, action, place):
    row = c.execute("SELECT task_id FROM bot_files WHERE id=?", (fid,)).fetchone()
    H._writer(c, actor, task_id=row["task_id"] if row else None)
    c.execute(
        "INSERT INTO bot_file_activity(file_id,actor,action,created_at,detail) VALUES(?,?,?,?,?)",
        (fid, actor, action, H.now(), encode({"place": place})),
    )


def check_item(ctx, item):
    """The pinning rule (module docstring) for one item on a sidebar: a page the pinner may read, a bot's its own."""
    from . import files as F

    what, _, ident = str(item or "").partition(":")
    who = ctx.who
    if what != "page" or not ident:
        raise bad("An item is page:<file id>")
    row = page_row(ctx.c, ident)
    if not row or not F.file_visible(ctx.c, ctx.auth, who, row, ctx.memo("file_cache", dict)):
        raise Problem("not_found", "No such page", 404)
    if who.role == "bot" and row["bot_id"] != H.actor_id(who.actor):
        raise Problem("forbidden", "A bot pins only its own pages; a person pins another bot's", 403)


def drop_pin(ctx, pin):
    """Take a pin out of the table: a sidebar's widget gone."""
    ctx.c.execute("DELETE FROM pins WHERE id=?", (pin["id"],))
    if pin["item"].startswith("page:"):
        file_activity(ctx.c, pin["item"][5:], ctx.who.actor, "unpinned", pin["place"])
    for at, kept in enumerate(pins_at(ctx.c, pin["place"])):
        ctx.c.execute("UPDATE pins SET position=? WHERE id=?", (at, kept["id"]))


def add_pin(ctx, place, item, size="medium", position=None):
    from . import bot_task_tabs as T

    bot = require_manage(ctx, place)
    check_item(ctx, item)
    T.add_widget(ctx, bot, item, position)
    pin = ctx.c.execute("SELECT * FROM pins WHERE place=? AND item=?", ("bot:" + bot, item)).fetchone()
    if size != "medium":
        ctx.c.execute("UPDATE pins SET size=? WHERE id=?", (size_of(size), pin["id"]))
    return pin["id"]


def pin_or_404(ctx, pid):
    row = ctx.c.execute("SELECT * FROM pins WHERE id=?", (pid,)).fetchone()
    if not row:
        raise Problem("not_found", "No such pin", 404)
    bot = parse(ctx, row["place"])  # a pin at a retired place is no pin
    if not may_view(ctx, bot):
        raise Problem("not_found", "No such pin", 404)
    return dict(row), bot


def edit_pin(ctx, pid, size=None, position=None):
    from . import bot_task_tabs as T

    pin, bot = pin_or_404(ctx, pid)
    require_manage(ctx, pin["place"])
    if size is not None:
        ctx.c.execute("UPDATE pins SET size=? WHERE id=?", (size_of(size), pid))
    if position is not None:
        # On an agent's sidebar a position counts everything drawn there, its built-ins too, as pinning one does.
        T.edit_widget(ctx, bot, pin["item"], position=position)
    return pid


def remove_pin(ctx, pid):
    from . import bot_task_tabs as T

    pin, bot = pin_or_404(ctx, pid)
    if not may_manage(ctx, bot):
        raise Problem("forbidden", "You cannot unpin here", 403)
    T.remove_widget(ctx, bot, pin["item"])
    H.event(ctx.c, ctx.who.actor, "pin.removed", pin["place"], {"item": pin["item"]})
    return {"removed": pid}


def reorder(ctx, place, ids):
    from . import bot_task_tabs as T

    bot = require_manage(ctx, place)
    pins = pins_at(ctx.c, "bot:" + bot)
    if sorted(ids) != sorted(p["id"] for p in pins):
        raise bad("Send every pin at the place once, in the new order")
    items = {p["id"]: p["item"] for p in pins}
    T.order_widgets(ctx, bot, [items[i] for i in ids])
    for at, pid in enumerate(ids):
        ctx.c.execute("UPDATE pins SET position=? WHERE id=?", (at, pid))


def sync_bot(ctx, slug, widgets):
    """Make the bot place's pins the page widgets of its saved sidebar, in their order."""
    place = "bot:" + slug
    wanted = [w["id"] for w in widgets if w["id"].startswith("page:")]
    for pin in pins_at(ctx.c, place):
        if pin["item"] not in wanted:
            drop_pin(ctx, pin)
    have = {p["item"]: p for p in pins_at(ctx.c, place)}
    for at, item in enumerate(wanted):
        if item in have:
            ctx.c.execute("UPDATE pins SET position=? WHERE id=?", (at, have[item]["id"]))
        else:
            check_item(ctx, item)
            ctx.c.execute(
                "INSERT INTO pins(id,place,item,position,size,made_by,created_at) VALUES(?,?,?,?,?,?,?)",
                (H.new_id(), place, item, at, "medium", ctx.who.actor, H.now()),
            )
            file_activity(ctx.c, item[5:], ctx.who.actor, "pinned", place)


def readable_item(ctx, item):
    """Whether the reader may know a sidebar widget's item is there: a built-in, or a page they may read."""
    from . import files as F

    if not item.startswith("page:"):
        return True
    row = page_row(ctx.c, item[5:])
    return bool(row) and F.file_visible(ctx.c, ctx.auth, ctx.who, row, ctx.memo("file_cache", dict))


router = api_routing.router()


def _context(c, request):
    services = deps_of(request)
    who = request.state.identity
    services.auth.domain(who)
    return Ctx(c, services.auth, who, services.settings, getattr(request.app.state, "pages", None))


@router.get(
    "/api/v2/places/{place}",
    **api_v2(
        "Pins", "getPlace", "An agent's sidebar pins in order (bot:<slug>); unreadable pages are left out", "Place"
    ),
)
def place_show(request: Request, deps: Injected, place: str):
    """An agent's sidebar pins in order; pages the caller may not read are left out."""
    with deps.store.read_transaction() as c:
        return place_view(_context(c, request), place)


@router.post(
    "/api/v2/places/{place}/order",
    **api_v2("Pins", "orderPlace", "Put every pin on an agent's sidebar in this order", "Place"),
)
def place_order(request: Request, deps: Injected, place: str, body: PlaceOrder):
    """Put every pin on the sidebar in this order."""

    def work(c):
        ctx = _context(c, request)
        reorder(ctx, place, body.ids)
        return place_view(ctx, place)

    return deps.mutate(request, body, work)


@router.post(
    "/api/v2/pins",
    **api_v2(
        "Pins",
        "addPin",
        "Pin page:<file id> to an agent's sidebar (bot:<slug>): a bot its own, a person who manages the bot any they "
        "may read. Pinning never widens who may read a page",
        "Place",
    ),
)
def pin_add(request: Request, deps: Injected, body: PinAdd):
    """Pin a page to an agent's sidebar (the pinning rule: module docstring)."""

    def work(c):
        ctx = _context(c, request)
        pid = add_pin(ctx, body.place, body.item, body.size, body.position)
        return {"id": pid, **place_view(ctx, body.place)}

    return deps.mutate(request, body, work)


@router.patch("/api/v2/pins/{pid}", **api_v2("Pins", "updatePin", "Resize or move a pin", "Place"))
def pin_edit(request: Request, deps: Injected, pid: str, body: PinEdit):
    def work(c):
        ctx = _context(c, request)
        edit_pin(ctx, pid, body.size, body.position)
        return place_view(ctx, c.execute("SELECT place FROM pins WHERE id=?", (pid,)).fetchone()[0])

    return deps.mutate(request, body, work)


@router.delete("/api/v2/pins/{pid}", **api_v2("Pins", "removePin", "Unpin a page from an agent's sidebar"))
def pin_remove(request: Request, deps: Injected, pid: str):
    """Unpin."""

    def work(c):
        return remove_pin(_context(c, request), pid)

    return deps.mutate(request, M.Empty(), work)
