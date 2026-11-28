"""Built-in cards and pins (docs/overview.md, Dashboard and team pages).

A card is one of Tico's own templates (TEMPLATES) with checked settings, never a query. Its numbers are worked out
when it is read, for the reader, from what the reader may already see: the same card on the Dashboard shows each person
their own Needs you and only the tasks they could open. A card the reader may see nothing of reads as `hidden`.

A pin puts a page (`page:<file id>`) or a card (`card:<id>`) at a place, in order and at a size:
- `dashboard`, the company's shared grid: everyone sees it and the owner and admins arrange it, through the API, CLI and
  tools only (no page in the app shows it).
- `growth`, the Growth page (`#/growth`): everyone who may see the Dashboard sees it; the owner, admins and a bot acting
  as itself arrange it, and a bot pins only its own cards there. Its growth cards read the month picked there.
- `team:<group>`, the team page: its audience (Everyone unless narrowed) sees it; the owner, admins and the people who
  lead the group or a group above it arrange it.
- `bot:<slug>`, the bot's sidebar: its rows follow the page and card widgets saved with the sidebar
  (backend/bot_task_tabs.py), which keeps their order.
- `task:<id>`, the top of a task: its owner, requester, people who may move tasks, and the org owner arrange it.
  Readers (people, or bots acting as themselves) may link pages they can read. Unpinning is for whoever pinned it,
  the task's owner or requester, or the org owner. A task pin widens nothing.
- `person:<id>`, a person's Company (`#/home`, the landing page): theirs alone. Only they read and arrange it,
  Agent Ops and the Assistant only when acting for them; an admin has no way in, and a card pinned there is known to no one
  else. `person:me` is the caller's own. Its cards are cards they made. Its first default card is the Floor (`floor`),
  which goes on no other place and once only.

A Dashboard, team page, Growth page or Company page nobody saved shows its default cards (DEFAULTS) as pins without
ids; saving it (PUT) makes them real, and every write saves it first.

The pinning rule keeps a page's data from spreading on its own: a bot pins only its own pages to its sidebar, and its
own cards to its sidebar or a task it holds or asked for. At a task it can read, it may link any page it can read.
A page a person pins to the Dashboard or a team page is readable by that place's audience (`widened`, read by
backend/files.py file_visible), so a private task's file is never pinned there, and every
pin and unpin of a page is in the file's activity. A pin on Company widens nothing: its owner is its only reader,
and each card and page there is still read with their own rights.
"""

import json
import re
import time
from datetime import datetime, timedelta, timezone

from fastapi import Request
from pydantic import Field

from . import bot_access as A
from . import groups as G
from . import models as M
from . import people as P
from . import read_cache
from .store import H, Problem, encode
from .api_contract import api_v2

SIZES = ("small", "medium", "large")
PLACE_MAX = 60  # pins at one place: a page of cards, not an archive
# The furthest place a pin may be put: past the end of the fullest agent sidebar a layout may save, whose positions
# count its built-in sections too (models.SIDEBAR_WIDGETS), so every position listed is one a pin may be moved to.
SPOT_MAX = M.SIDEBAR_WIDGETS
CARDS_MAX = 2000
LIST_MAX = 100
IDS_MAX = 50
PAGE_SCAN = 200  # newest pages read to find the ones a reader may see

# template -> its name and settings: "team" ("" is the company), "kpi", or (low, high, default) for a number.
TEMPLATES = {
    "tasks_by_status": {"name": "Tasks by status", "fields": {"team": "team"}},
    # A pipeline's open, not snoozed tasks by stage: `agent` (a bot; empty is everyone's) keeps the ones it has,
    # `count` titles each.
    "tasks_by_stage": {
        "name": "Tasks by stage",
        "fields": {"pipeline": "pipeline", "agent": "agent", "count": (1, 10, 3)},
    },
    "done_per_week": {"name": "Done per week", "fields": {"team": "team", "weeks": (4, 26, 8)}},
    "needs_you": {"name": "Needs you", "fields": {"team": "team"}},
    "spend": {"name": "Spend", "fields": {"team": "team"}},
    "kpi": {"name": "KPI", "fields": {"kpi": "kpi"}},
    "automation_runs": {"name": "Automation runs", "fields": {"team": "team"}},
    "latest_pages": {"name": "Latest pages", "fields": {"team": "team", "count": (1, 10, 5)}},
    # The reader's own Needs you list on Company: the product's one name for it (the team card is needs_you).
    "needs_attention": {"name": "Needs you", "fields": {}},
    "unread_threads": {"name": "Unread threads", "fields": {"count": (1, 10, 5)}},
    "my_tasks": {"name": "My tasks", "fields": {"count": (1, 10, 5)}},
    "updates": {"name": "Updates", "fields": {"count": (1, 10, 5)}},
    # Growth templates go on the Growth page only (`place`); `metric` and `channel` are checked by clean_settings.
    "growth_number": {"name": "Number", "place": "growth", "fields": {"metric": "metric", "channel": "channel"}},
    "growth_funnel": {"name": "Funnel", "place": "growth", "fields": {}},
    "growth_channels": {"name": "Channels", "place": "growth", "fields": {"count": (1, 20, 10)}},
    "growth_retention": {"name": "Retention", "place": "growth", "fields": {"months": (3, 12, 6)}},
    "growth_board": {"name": "Growth board", "place": "growth", "fields": {"count": (1, 5, 3)}},
    # The Company page's Floor: the page draws it from GET /api/v2/company/floor (backend/company_floor.py).
    "floor": {"name": "Floor", "place": "person", "fields": {}},
}
# Where a template homed to one place (`place` above) goes, in words.
HOMES = {"growth": "the Growth page", "person": "Company"}
# A metric: (label, format, the good direction or None, carried back over a month with none).
METRICS = {
    "new_customers": ("New customers", "count", "up", False),
    "spend": ("Spend", "usd", None, False),
    "bot_cost": ("Agent cost", "usd", None, False),
    "cac": ("CAC", "usd", "down", False),
    "revenue_month": ("Revenue / customer", "usd", "up", False),
    "margin_pct": ("Margin", "pct", "up", False),
    "ltv": ("LTV", "usd", "up", True),
    "ltv_cac": ("LTV:CAC", "ratio", "up", True),
    "payback_months": ("Payback", "months", "down", False),
    "kept_d30": ("Kept 30 days", "pct", "up", True),
    "kept_d90": ("Kept 90 days", "pct", "up", True),
    "kept_d180": ("Kept 180 days", "pct", "up", True),
}
GROWTH_GENERAL = ("kpi", "latest_pages")  # the general templates the Growth page's card form offers
GROWTH_MONTHS = 12  # the months a growth card reads back from the month picked
MONTH = re.compile(r"\d{4}-(0[1-9]|1[0-2])")
DEFAULTS = {
    "dashboard": [
        ("tasks_by_status", "medium"),
        ("done_per_week", "medium"),
        ("needs_you", "medium"),
        ("latest_pages", "medium"),
    ],
    "team": [("tasks_by_status", "medium"), ("done_per_week", "medium"), ("needs_you", "medium")],
    "person": [
        ("floor", "large"),
        ("needs_attention", "medium"),
        ("unread_threads", "medium"),
        ("my_tasks", "medium"),
        ("updates", "medium"),
        ("latest_pages", "medium"),
    ],
    # A default pin's third item is its card's settings beyond the template's own defaults. The Growth page draws
    # the one read (backend/modules/growth/growth_core.py, ui/app/growth-page.ts), not this place; it stays for the cards API until
    # the growth templates go.
    "growth": [("growth_board", "medium")],
}
WIDENING = ("dashboard", "team", "growth")


class CardAdd(M.Contract):
    template: str = Field(max_length=40)
    title: str = Field(default="", max_length=80)
    settings: dict = Field(default_factory=dict)
    place: str = Field(default="", max_length=200)
    size: str = Field(default="medium", max_length=10)
    position: int | None = Field(default=None, ge=0, le=SPOT_MAX)


class CardEdit(M.Contract):
    title: str | None = Field(default=None, max_length=80)
    settings: dict | None = None


class PinAdd(M.Contract):
    place: str = Field(max_length=200)
    item: str = Field(max_length=200)
    size: str = Field(default="medium", max_length=10)
    position: int | None = Field(default=None, ge=0, le=SPOT_MAX)


class PinEdit(M.Contract):
    size: str | None = Field(default=None, max_length=10)
    position: int | None = Field(default=None, ge=0, le=SPOT_MAX)


class PlaceAudience(M.Contract):
    everyone: bool = True
    people: list[str] = Field(default_factory=list, max_length=500)
    teams: list[str] = Field(default_factory=list, max_length=200)
    bots: list[str] = Field(default_factory=list, max_length=500)


class PlaceSave(M.Contract):
    audience: PlaceAudience | None = None


class PlaceOrder(M.Contract):
    ids: list[str] = Field(max_length=PLACE_MAX)


def bad(message):
    return Problem("validation", message, 422)


def month_of(value):
    """A YYYY-MM month from a query, or None when none was sent."""
    if value in (None, ""):
        return None
    if not MONTH.fullmatch(value):
        raise bad("month is YYYY-MM")
    return value


def ago(**kw):
    return (datetime.now(timezone.utc) - timedelta(**kw)).strftime("%Y-%m-%dT%H:%M:%S")


def monday(at=None):
    at = at or datetime.now(timezone.utc)
    return (at - timedelta(days=at.weekday())).strftime("%Y-%m-%d")


class Ctx:
    """One reader's request: the org chart and what they may read, each worked out once however many cards ask."""

    def __init__(self, c, auth, who, settings=None, task_view=None, pages=None, asked_month=None):
        self.c, self.auth, self.who, self.settings, self.task_view = c, auth, who, settings, task_view
        self.pages = pages  # backend/pages.py Pages: a pinned page's full read (status line, src)
        self.asked_month = asked_month  # YYYY-MM from the Growth page's month picker, or None
        self._memo = {}

    def memo(self, key, make):
        if key not in self._memo:
            self._memo[key] = make()
        return self._memo[key]

    def growth_sources(self):
        """Every Growth source by id, as its list row shows it (backend/modules/growth/growth_sync.py view): name, health, owner."""

        def make():
            from .modules.growth import growth_sync as GS

            rows = H._rows(self.c.execute(f"SELECT {GS.listed(self.c)} FROM gtm_sources"))  # never the stored files
            return {
                r["id"]: {**GS.view(r), "owner_ref": r.get("owner_ref"), "retired": bool(r.get("retired_at"))}
                for r in rows
            }

        return self.memo("growth_sources", make)

    @property
    def roster(self):
        return self.memo("roster", lambda: G._roster(self.c))

    @property
    def configs(self):
        return self.memo("configs", lambda: G._configs(self.c))

    @property
    def groups(self):
        return self.roster.get("org_groups") or {}

    @property
    def person(self):
        return self.who.role in ("owner", "human")

    @property
    def admin(self):
        return self.person and bool(self.auth.bot_admin(self.who))

    def visible(self):
        return self.memo("visible", lambda: self.auth.task_sql(self.c, self.who))

    def sees_bot(self, bot):
        return self.memo(("sees", bot), lambda: bool(self.auth.visible_bot(self.c, self.who, bot)))

    def team_bots(self, gid):
        def make():
            below = P.group_and_below(gid, self.roster)
            return {s for s in self.configs if P.team_of(s, self.configs, self.roster) in below}

        return self.memo(("bots", gid), make)

    def team_actors(self, gid):
        """The bots and people in the group and the groups under it, as actors; None is the whole company."""
        if not gid:
            return None

        def make():
            below = P.group_and_below(gid, self.roster)
            people = {"human:" + p["id"] for p in P.visible_people(self.roster) if p.get("team") in below}
            return {"bot:" + s for s in self.team_bots(gid)} | people

        return self.memo(("actors", gid), make)

    def chain(self):
        """The groups the reader is in, their own and the ones it is nested in."""

        def make():
            if self.person:
                own = (P.person(H.actor_id(self.who.actor), self.roster) or {}).get("team") or ""
            elif self.who.role == "bot":
                own = P.team_of(H.actor_id(self.who.actor), self.configs, self.roster) or ""
            else:
                own = ""
            return P.group_chain(own, self.roster) or ([own] if own else [])

        return self.memo("chain", make)

    def led(self):
        return self.memo("led", lambda: G.led_groups(self.c, self.who.actor, self.roster) if self.person else set())

    @property
    def month(self):
        """The month the Growth cards read: the one asked for, else the newest with cohort rows, else this month."""

        def make():
            if self.asked_month:
                return self.asked_month
            from .modules.growth import growth_numbers as GN

            newest = GN._window(self.c, 1)
            return newest[0] if newest else datetime.now(timezone.utc).strftime("%Y-%m")

        return self.memo("month", make)

    def growth(self, months=GROWTH_MONTHS):
        """growth_numbers' numbers for the newest `months` months up to the picked month, read once per size."""

        def make():
            from . import goal_routes
            from .modules.growth import growth_numbers as GN

            hidden = goal_routes._hidden_owners(self.c, self.auth, self.who)
            return GN.numbers(self.c, self.auth, self.who, months, hidden, until=self.month)

        return self.memo(("growth", months), make)


# ---- settings


def clean_settings(ctx, template, given, kept=frozenset()):
    """`given` checked and normalised. `kept`: the keys an edit left as saved, which may name what the editor may not
    see (a hidden agent): those are kept as they are, and no error names their value."""
    if template not in TEMPLATES:
        raise bad("Unknown card: " + str(template) + ". Cards are " + ", ".join(TEMPLATES))
    fields = TEMPLATES[template]["fields"]
    given = dict(given or {})
    if unknown := sorted(set(given) - set(fields)):
        raise bad(f"{TEMPLATES[template]['name']} has no setting " + ", ".join(unknown))
    out = {}
    for key, kind in fields.items():
        value = given.get(key)

        def missing(word, value, key=key):
            return bad(f"Its saved {word} is gone: pick another" if key in kept else f"Unknown {word}: {value}")

        if kind == "agent" and key in kept:
            out[key] = value  # as saved: its editor's See is checked on the agent they name, not one they left
            continue
        if kind == "team":
            value = str(value or "").strip()
            if value and value not in ctx.groups:
                raise missing("team", value)
        elif kind == "kpi":
            value = str(value or "").strip()
            if not value:
                raise bad("Pick a KPI")
            if not kpi_record(ctx, value):
                raise Problem("not_found", "Unknown KPI", 404)
        elif kind == "pipeline":
            value = str(value or "").strip()
            # Its id, then its name, then its name in any case.
            found = ctx.c.execute(
                "SELECT id FROM pipelines WHERE (id=? OR lower(name)=lower(?)) AND retired_at IS NULL "
                "ORDER BY id<>?, name<>? LIMIT 1",
                (value, value, value, value),
            ).fetchone()
            if not found:
                raise bad("Pick a pipeline") if not value else missing("pipeline", value)
            value = found["id"]
        elif kind == "agent":
            value = str(value or "").strip()
            if value:
                found = H.resolve_bot(ctx.c, value)
                if not found or not ctx.sees_bot(found["id"]):  # a hidden agent is as unknown as a missing one
                    raise missing("agent", value)
                value = found["id"]
        elif kind == "metric":
            value = str(value or "").strip()
            if value not in METRICS:
                raise bad("Pick a metric: " + ", ".join(METRICS))
        elif kind == "channel":
            from .modules.growth import growth as G

            value = str(value or "").strip()
            if value and value not in {ch["slug"] for ch in G.channels(ctx.c)}:
                raise missing("channel", value)
        else:
            low, high, default = kind
            value = default if value is None else value
            if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
                raise bad(f"{key.capitalize()} is a number from {low} to {high}")
        out[key] = value
    return out


def homed_elsewhere(template, kind):
    """A template that goes on one place only (`place` in TEMPLATES) is refused at any other."""
    home = TEMPLATES.get(template, {}).get("place")
    if home and home != kind:
        raise bad(TEMPLATES[template]["name"] + " goes on " + HOMES[home])


def kpi_record(ctx, kid):
    from . import goal_routes, kpis as K

    record = K.kpi(ctx.c, kid)
    if not record or record.get("owner_id") in goal_routes._hidden_owners(ctx.c, ctx.auth, ctx.who):
        return None
    return record


# ---- what a card shows its reader


def owner_sql(actors):
    if actors is None:
        return "1", []
    return "owner_id IN (SELECT value FROM json_each(?))", [json.dumps(sorted(actors))]


def tasks_by_status(ctx, s):
    where, args = owner_sql(ctx.team_actors(s["team"]))
    visible = ctx.visible()
    counts = {"open": 0, "done": 0}
    counts["open"] = ctx.c.execute(
        f"SELECT count(*) FROM tasks WHERE ({visible}) AND {where} AND status='open'", args
    ).fetchone()[0]
    # A range of tasks_done_at; a task with no done_at is never at or after a date, so it counts nowhere.
    counts["done"] = ctx.c.execute(
        f"SELECT count(*) FROM tasks WHERE ({visible}) AND {where} AND status='done' AND done_at>=?",
        (*args, monday()),
    ).fetchone()[0]
    return {"counts": counts}


def tasks_by_stage(ctx, s):
    """A pipeline's open, not snoozed tasks the reader may read, by stage in the pipeline's order: each stage with any,
    its count and its first `count` titles in the stage list's queue order; with `agent`, only the tasks that agent
    has. One read over the reader's visibility (as the board's), so a private task they may not read is in no count
    and no row; nothing to show (no such pipeline, or no task the reader may read) is None, so the card stays out of
    sight."""
    c = ctx.c
    pipeline = c.execute(
        "SELECT id, name FROM pipelines WHERE id=? AND retired_at IS NULL", (s["pipeline"],)
    ).fetchone()
    if not pipeline:
        return None
    from . import task_depends

    where, args = ["pipeline_id=?", "status='open'"], [pipeline["id"]]
    visible = ctx.visible()
    if visible and visible != "1":
        where.append(f"({visible})")
    if s["agent"]:
        where.append("+owner_id=?")  # `+`: the stage index, not every task the agent has (tasks_open_owner_flow)
        args.append(H.bot_actor(s["agent"]))
    # The board's snoozed rule (H.tasks snoozed="hide"): a blocked task is listed, a snoozed one is not.
    where.append(f"NOT ({H.SNOOZED % 'tasks'} AND NOT {task_depends.BLOCKED % 'tasks'})")
    # One read from the pipeline's stages: each one's count and then its first titles, both through the stage index
    # (tasks_stage), so it reads this pipeline's tasks and sorts no more than a stage; MATERIALIZED, so each count is
    # taken once. The order's bare columns are the task's: `counts` has none of those names.
    match, order = " AND ".join(where), H.TASK_ORDERS["queue"]
    rows = c.execute(
        "WITH counts AS MATERIALIZED (SELECT st.id AS stage_id, st.name AS stage_name, st.position AS stage_at, "
        f"(SELECT COUNT(*) FROM tasks WHERE stage_id=st.id AND {match}) AS n "
        "FROM stages st WHERE st.pipeline_id=? AND st.retired_at IS NULL) "
        "SELECT counts.stage_id, counts.stage_name, counts.n, t.id, t.number, t.pipeline_id, t.title, t.updated_at "
        "FROM counts JOIN tasks t "
        f"ON t.id IN (SELECT id FROM tasks WHERE stage_id=counts.stage_id AND {match} ORDER BY {order} LIMIT ?) "
        f"WHERE counts.n>0 ORDER BY counts.stage_at, counts.stage_id, {order}",
        (*args, pipeline["id"], *args, s["count"]),
    ).fetchall()
    stages = []
    for r in rows:
        if not stages or stages[-1]["id"] != r["stage_id"]:
            stages.append({"id": r["stage_id"], "name": r["stage_name"], "count": r["n"], "tasks": []})
        stages[-1]["tasks"].append(
            {k: r[k] for k in ("id", "number", "pipeline_id", "updated_at")} | {"title": r["title"] or ""}
        )
    if not stages:
        return None
    return {"pipeline": pipeline["name"], "count": sum(st["count"] for st in stages), "stages": stages}


def done_per_week(ctx, s):
    where, args = owner_sql(ctx.team_actors(s["team"]))
    weeks = [(datetime.now(timezone.utc) - timedelta(weeks=n)) for n in range(s["weeks"] - 1, -1, -1)]
    starts = [monday(w) for w in weeks]
    out = {start: 0 for start in starts}
    for day, n in ctx.c.execute(
        f"SELECT substr(done_at,1,10), count(*) FROM tasks WHERE ({ctx.visible()}) AND {where} AND status='done' "
        "AND done_at>=? GROUP BY substr(done_at,1,10)",
        (*args, starts[0]),
    ):
        week = monday(datetime.strptime(day, "%Y-%m-%d"))
        if week in out:
            out[week] += n
    return {"weeks": [{"week": w, "done": n} for w, n in out.items()]}


def needs_list(ctx):
    from . import views

    return ctx.memo("needs", lambda: views.needs_shown(ctx.c, ctx.auth, ctx.who, ctx.task_view))


def needs_act(it):
    """What a Needs you row asks of the reader, as ui/app/decide.ts decideKind sorts it: ok, reply, fix. An ask is an
    OK or a page's OK (a question is a ❓, answered in the chat). A task row is one a person must fix before it can
    move (a private task to let someone see): Needs you lists no task only because it is the reader's
    (waiting_on.needs)."""
    kind = it.get("kind")
    if kind == "ask":
        return "ok"
    if kind == "question":  # a bot's ❓: answered in the chat
        return "reply"
    return "fix"


def needs_brief(items, n):
    """The first `n` Needs you items (views.needs_items) as a card's rows. A row is titled by what an OK is about
    (`about`, for a task filed for an OK), else its task's title, from the brief needs_items gives for a task the reader
    may read; a Paused cause and an item without a task by its own `line`.
    `line` (the ask, the missing work, the cause, the ❓'s line) goes along as the row's tooltip, and `act`
    (needs_act) as the word at its right."""
    return [
        {
            "id": it.get("id"),
            "kind": it.get("kind"),
            "title": it.get("about")
            or (it.get("kind") != "paused" and (it.get("task") or {}).get("title"))
            or it.get("line")
            or "",
            "line": it.get("line") or "",
            "act": needs_act(it),
            "task_id": it.get("task_id") or (it.get("id") if it.get("kind") == "task" else None),
        }
        for it in items[:n]
    ]


def needs_you(ctx, s):
    """The reader's own Needs you; with a team, the items its bots are behind."""
    if not ctx.person or not ctx.task_view:
        return None
    from . import views

    items = needs_list(ctx)
    if s["team"]:
        bots = {"bot:" + b for b in ctx.team_bots(s["team"])}
        items = [it for it in items if views.needs_actor(it, ctx.who.actor) in bots]
    return {"count": len(items), "items": needs_brief(items, 3)}


def needs_attention(ctx, s):
    """The reader's own Needs you list, its first five: what waits on them, wherever it came from."""
    if not ctx.person or not ctx.task_view:
        return None
    items = needs_list(ctx)
    return {"count": len(items), "items": needs_brief(items, 5)}


def thread_rows(ctx, limit):
    """The reader's unread threads, from core's sidebar (`threads.sidebar`, docs/dev/threads-contract.md §10), most
    recent first: [{id, title, unread, activity, updated}]. A root row speaks for its subtree, and other bots' posts
    (activity alone) are not unread. The sidebar lists only threads the reader may read. A DM's row says who it is with
    and a row with something new in a sub-thread says where, as the sidebar's own rows do."""
    from . import threads

    viewer = threads.viewer(ctx.auth, ctx.who)
    data = threads.sidebar(ctx.c, viewer, limit=50)
    rows = []
    for t in (data.get("attention") or []) + (data.get("threads") or []) + (data.get("dms") or []):
        me = t.get("me") or {}
        if t.get("id") and me.get("unread") and t["id"] not in {r["id"] for r in rows}:
            rows.append(
                {
                    "id": t["id"],
                    "title": t.get("name") or t.get("title") or "",
                    "unread": int(me.get("unread") or 0),
                    "activity": bool(me.get("activity")),
                    "updated_at": t.get("last_message_at"),
                    "seq": t.get("activity_seq") or t.get("last_seq") or 0,
                    "audience": t.get("audience"),
                    **{k: t[k] for k in ("dm_with", "dm_with_count", "new_at") if t.get(k) is not None},
                }
            )
    rows.sort(key=lambda r: r["seq"], reverse=True)
    return [{k: v for k, v in r.items() if k != "seq"} for r in rows[:limit]]


def unread_threads(ctx, s):
    """Threads with something for the reader: a human message or one addressed to them (bot activity is not unread)."""
    if ctx.who.role not in ("owner", "human", "bot"):
        return None
    rows = thread_rows(ctx, 50)
    return {"count": sum(1 for r in rows if r["unread"]), "threads": rows[: s["count"]]}


def my_tasks(ctx, s):
    """The open tasks the reader owns and may read, the soonest due first."""
    if ctx.who.role not in ("owner", "human", "bot"):
        return None
    where = f"({ctx.visible()}) AND owner_id=? AND status='open'"
    args = (ctx.who.actor,)
    count = ctx.c.execute(f"SELECT count(*) FROM tasks WHERE {where}", args).fetchone()[0]
    rows = ctx.c.execute(
        f"SELECT id, title, status, due_at, updated_at FROM tasks WHERE {where} "
        "ORDER BY due_at IS NULL, due_at, updated_at DESC, id LIMIT ?",
        (*args, s["count"]),
    ).fetchall()
    return {
        "count": count,
        "tasks": [
            {
                "id": r["id"],
                "title": r["title"] or "",
                "status": r["status"],
                "due_at": r["due_at"],
                "updated_at": r["updated_at"],
            }
            for r in rows
        ],
    }


def updates_card(ctx, s):
    """The newest updates the reader may read (backend/updates.py visible_authors) and how many they have not read."""
    from . import updates as U

    if ctx.who.role not in ("owner", "human", "bot"):
        return None
    readable = U.visible_authors(ctx.c, ctx.auth, ctx.who)
    found = U.listing(
        ctx.c,
        ctx.who.actor,
        readable,
        limit=s["count"],
        may_read=readable,
        meetings=U.meeting_reader(ctx.who),
        brief=True,
    )
    return {
        "unread": found["unread"],
        "updates": [
            {
                "id": u["id"],
                "author": u["bot"],
                "kind": u["kind"],
                "day": u["day"],
                "headline": u["headline"],
                "created_at": u["created_at"],
                "read": u["read"],
            }
            for u in found["updates"][: s["count"]]
        ],
    }


def spend(ctx, s):
    """This month's spend against its budget: the owner and admins, or a lead for a team they lead."""
    if not ctx.person or not (ctx.admin or (s["team"] and s["team"] in ctx.led())):
        return None
    from . import usage_limits as U

    default = ctx.memo("spend_default", lambda: U.company(ctx.c))
    scope = "group:" + s["team"] if s["team"] else U.COMPANY
    _, start, end = U.bounds()["monthly"]
    spent = U.pool_spent(ctx.c, scope, start, end, default["count_subscription"], default)
    budget = (U.pools(ctx.c, default).get(scope) or {}).get("monthly_usd")
    return {"spent": round(spent, 2), "budget": budget, "month": start[:7]}


def kpi(ctx, s):
    from . import kpis as K

    record = kpi_record(ctx, s["kpi"])
    if not record:
        return None
    view = K.view(record, K.readings(ctx.c, record["id"], effective=True))
    latest = view.get("latest") or {}
    return {
        "kpi": record["id"],
        "name": view["name"],
        "unit": view.get("unit") or "",
        "value": latest.get("value"),
        "at": latest.get("period_end"),
        "spark": view.get("spark") or [],
        "status": view.get("status"),
        "freshness": view.get("freshness"),
    }


def automation_runs(ctx, s):
    from . import automations as AU

    chart = ctx.memo("chart", lambda: AU.Chart(ctx.c))
    actors = ctx.team_actors(s["team"])
    groups = {"group:" + g for g in P.group_and_below(s["team"], ctx.roster)} if s["team"] else None
    keys = {AU._key(a) for a in actors or ()}
    names = {}
    for row in ctx.c.execute("SELECT id, name, owner_id, group_id, flow FROM automations WHERE deleted_at IS NULL"):
        if groups is not None and row["group_id"] not in groups and AU._key(row["owner_id"]) not in keys:
            continue
        if AU.may_see(ctx.c, ctx.who, AU.flow_of(row), chart, aid=row["id"]):
            names[row["id"]] = row["name"]
    if not names:
        return {"total": 0, "failed": 0, "running": 0, "runs": []}
    # Counted over the whole day; only the five rows shown (failures first, then the newest) are read.
    window = "FROM automation_runs WHERE started_at>=? AND automation_id IN (SELECT value FROM json_each(?))"
    args = (ago(hours=24), json.dumps(sorted(names)))
    total, failed, running = ctx.c.execute(
        "SELECT count(*), coalesce(sum(status='failed'),0), coalesce(sum(status IN ('queued','running')),0) " + window,
        args,
    ).fetchone()
    shown = [
        dict(r)
        for r in ctx.c.execute(
            "SELECT id, automation_id, status, started_at, finished_at "
            + window
            + " ORDER BY status<>'failed', started_at DESC LIMIT 5",
            args,
        )
    ]
    return {
        "total": total,
        "failed": failed,
        "running": running,
        "runs": [{**r, "name": names[r["automation_id"]]} for r in shown],
    }


def pages_for(ctx, team="", limit=5):
    """The newest current pages (backend/pages.py) the reader may read, a team's bots' only when `team` is set: not
    archived, not deleted, not replaced by a newer page."""
    from . import files as F

    bots = ctx.team_bots(team) if team else None
    rows = ctx.c.execute(
        "SELECT f.* FROM pages p JOIN bot_files f ON f.id=p.file_id WHERE p.archived=0 "
        "AND p.replaced_by_id IS NULL AND f.archived=0 AND f.state<>'deleted' "
        "ORDER BY f.last_activity_at DESC, f.id DESC LIMIT ?",
        (PAGE_SCAN,),
    ).fetchall()
    rows = [r for r in rows if bots is None or r["bot_id"] in bots]
    F.prime_visible(ctx.c, rows)
    cache = ctx.memo("file_cache", dict)
    out = []
    for row in rows:
        if F.file_visible(ctx.c, ctx.auth, ctx.who, row, cache):
            out.append(page_brief(row))
            if len(out) >= limit:
                break
    return out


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


PAGE_ROW_SQL = "SELECT f.* FROM pages p JOIN bot_files f ON f.id=p.file_id WHERE p.file_id=? AND f.state<>'deleted'"


def page_row(c, fid):
    """A page's file, or None for anything that is not a page (or was deleted for good)."""
    return read_cache.one(c, PAGE_ROW_SQL, (fid,))


PLACE_WORDS = {"dashboard": "Dashboard"}


def pinned_places(ctx, fid):
    """Where a page is pinned, as the places the reader may open: [{place, label}], the Dashboard first."""
    from . import names, relationship_runs

    out = []
    for (place,) in ctx.c.execute("SELECT DISTINCT place FROM pins WHERE item=? ORDER BY place", ("page:" + fid,)):
        if ctx.who.actor == relationship_runs.ACTOR and not place.startswith("task:"):
            continue
        try:
            kind, ident = parse(ctx, place)
        except Problem:
            continue
        if not may_view(ctx, kind, ident):
            continue
        if kind == "dashboard":
            label = "Dashboard"
        elif kind == "growth":
            label = "Growth page"
        elif kind == "team":
            label = ctx.groups[ident].get("name") or ident
        elif kind == "bot":
            label = names.lookup(ctx.c, {"bot:" + ident}).get("bot:" + ident) or ident
        elif kind == "person":
            label = "Company"
        else:
            label = (H.task(ctx.c, ident) or {}).get("title") or "Task"
        out.append({"place": place, "label": label})
    return sorted(out, key=lambda p: p["place"] != "dashboard")


def latest_pages(ctx, s):
    return {"pages": pages_for(ctx, s["team"], s["count"])}


# ---- the Growth page's cards: growth_numbers' reads for the picked month (ctx.month), as the page draws them


def months_between(first, last):
    """Every month from `first` to `last` (YYYY-MM), a month with no cohorts included."""
    at = int(first[:4]) * 12 + int(first[5:7]) - 1
    end = int(last[:4]) * 12 + int(last[5:7]) - 1
    return [f"{i // 12:04d}-{i % 12 + 1:02d}" for i in range(at, end + 1)]


def figure(values, cal, month, carry):
    """One figure over the calendar, as the Growth page draws it (ui/app/growth-page.ts grFigure): its value in `month`
    or, with `carry`, the newest earlier one, which `from` names (empty when it is the month's own), and the value of
    the month before it."""
    at = cal.index(month)
    if carry:
        while at > 0 and values[at] is None:  # a cohort that joined this month has not reached 30 days yet
            at -= 1
    value = values[at]
    return {
        "value": value,
        "prev": values[at - 1] if at > 0 else None,
        "from": cal[at] if value is not None and cal[at] != month else "",
    }


def kpi_upto(view, month):
    """A KPI view as of the end of `month` (YYYY-MM): its series cut there, its latest the last point left."""
    points = [p for p in view["series"] if str(p["at"])[:7] <= month]
    return {**view, "series": points, "latest": points[-1]["value"] if points else None}


def kpi_reading(view):
    """A KPI's latest reading and the one before it on its own series (partials left out, as the sparkline is)."""
    points, value = view["series"], view.get("latest")
    if points and points[-1]["value"] == value:
        return value, points[-2]["value"] if len(points) > 1 else None
    return value, points[-1]["value"] if points else None


# A figure's origin line names where its numbers came from. A number a person types or a source syncs is its own; a
# worked-out figure (backend/modules/growth/growth.py economics_row) names the numbers it is worked out from.
METRIC_INPUTS = {
    "cac": ("spend", "bot_cost", "new_customers"),
    "ltv": ("revenue_month", "margin_pct", "kept_d30", "kept_d90", "kept_d180"),
    "ltv_cac": (
        "spend",
        "bot_cost",
        "new_customers",
        "revenue_month",
        "margin_pct",
        "kept_d30",
        "kept_d90",
        "kept_d180",
    ),
    "payback_months": ("spend", "bot_cost", "new_customers", "revenue_month", "margin_pct"),
}
ORIGIN_CONFLICTS = 5  # conflicts a card lists; `conflict_count` has them all


def growth_origin(ctx, metric, month, channel=""):
    """Where one figure's numbers in `month` came from, over one channel or all of them: each synced source with its
    newest sync and health (a synced customers source a figure was computed from among them), the typed numbers
    (newest typer, estimate when any is), and the numbers a source disagrees with (spec AC-10, AC-12) or a typed actual
    differs from the computed figure on (`against: computed`, computed retention AC-14). A number typed before origins were kept counts as typed by nobody named (revenue and margin
    aside: those may be Settings' figure). None with none."""
    from .brand import admin

    fields = METRIC_INPUTS.get(metric, (metric,))
    known = ctx.growth_sources()
    synced, typed, conflicts = {}, [], []
    for ch in ctx.growth()["channels"]:
        if channel and ch["slug"] != channel:
            continue
        point = next((p for p in ch["series"] if p["month"] == month), None) or {}
        for field in fields:
            o = (point.get("origins") or {}).get(field)
            if not o:
                # Revenue and margin with no origin may be Settings' figure for every channel, typed nowhere.
                if point.get(field) is not None and field not in ("revenue_month", "margin_pct"):
                    typed.append({"by": None, "at": "", "quality": point.get("quality") or "actual"})
                continue
            if o["origin"] == "synced" and o.get("source_id"):
                synced[o["source_id"]] = max(synced.get(o["source_id"], ""), o.get("at") or "")
            elif o["origin"] == "computed":
                # Computed from customer facts: a synced customers source shows as a synced one, with its health.
                for src in o.get("sources") or []:
                    if src.get("source_id"):
                        synced[src["source_id"]] = max(synced.get(src["source_id"], ""), src.get("at") or "")
            else:
                typed.append({"by": o.get("by"), "at": o.get("at") or "", "quality": o.get("quality") or "actual"})
            differs = o.get("differs")
            if differs and differs.get("chosen") is None:
                # A typed actual beside the computed figure: the channel's owner or an admin keeps one (AC-14).
                conflicts.append(
                    {
                        "channel": ch["slug"],
                        "channel_name": ch["name"],
                        "month": month,
                        "field": field,
                        "typed": differs.get("typed"),
                        "value": point.get(field),
                        "source": f"{o.get('computed_from')} customers",
                        "against": "computed",
                        "may": admin(ctx.auth, ctx.who)
                        or bool(ch.get("owner_ref") and ch["owner_ref"] == ctx.who.actor),
                    }
                )
            held = o.get("conflict")
            if held:
                src = known.get(held.get("source_id") or "") or {}
                conflicts.append(
                    {
                        "channel": ch["slug"],
                        "channel_name": ch["name"],
                        "month": month,
                        "field": field,
                        "typed": point.get(field),
                        "value": held.get("value"),
                        "source": held.get("source"),
                        "may": admin(ctx.auth, ctx.who) or src.get("owner_ref") == ctx.who.actor,
                    }
                )
    if not synced and not typed and not conflicts:
        return None
    sources = []
    for sid, at in synced.items():
        src = known.get(sid) or {}
        sources.append(
            {
                "source_id": sid,
                "source": src.get("name") or "",
                "at": at,
                "health": None if src.get("retired") else src.get("health"),
                "since": src.get("health_since"),
            }
        )
    newest = max(typed, key=lambda t: t["at"]) if typed else None
    return {
        "fields": list(fields) if metric in METRIC_INPUTS else [],
        "synced": sorted(sources, key=lambda x: x["source"].lower()),
        "typed": {
            "count": len(typed),
            "by": newest["by"],
            "at": newest["at"] or None,
            "quality": "estimate" if any(t["quality"] == "estimate" for t in typed) else "actual",
        }
        if newest
        else None,
        "conflicts": conflicts[:ORIGIN_CONFLICTS],
        "conflict_count": len(conflicts),
    }


def growth_number(ctx, s):
    """One metric for the picked month, over the months up to it: the company's, or one channel's when `channel` is set."""
    nums = ctx.growth()
    if not nums["months"]:
        return None
    metric = s["metric"]
    label, fmt, good, carry = METRICS[metric]
    rows = nums["series"]
    if s.get("channel"):
        rows = next((ch["series"] for ch in nums["channels"] if ch["slug"] == s["channel"]), [])
    by = {r["month"]: r.get(metric) for r in rows}
    origin = {r["month"]: (r.get("origin") or {}).get(metric) for r in rows}
    cal = months_between(nums["months"][0], ctx.month)
    values = [by.get(m) for m in cal]
    fig = figure(values, cal, ctx.month, carry)
    channel_name = next((ch["name"] for ch in nums["channels"] if ch["slug"] == s.get("channel")), "")
    return {
        "metric": metric,
        "label": label,
        "format": fmt,
        "good": good,
        "month": ctx.month,
        "channel": s.get("channel") or "",
        "channel_name": channel_name,
        "value": fig["value"],
        "prev": fig["prev"],
        "from": fig["from"],
        # computed (from customer facts), typed, or mixed (every channel together, some of each)
        "basis": origin.get(fig["from"] or ctx.month) if fig["value"] is not None else None,
        "series": [{"month": m, "value": v} for m, v in zip(cal, values, strict=True)],
        "origin": growth_origin(ctx, metric, fig["from"] or ctx.month, s.get("channel") or ""),
    }


MONEY_UNITS = {"usd", "$", "eur", "€", "gbp", "£", "dollars"}


def _unit_kind(unit):
    """A KPI unit's kind, for the Funnel's share: money, a percent, a time or a ratio, else a count ("", "visits")."""
    u = (unit or "").strip().lower()
    if u in MONEY_UNITS:
        return "money"
    if u in ("%", "pct", "percent"):
        return "percent"
    if u in ("months", "mo", "days", "weeks", "hours"):
        return "time"
    if u in ("ratio", "x", "×"):
        return "ratio"
    return "count"


def growth_funnel(ctx, s):
    """The five stages, each with the KPI the growth tree names for it (the first with that stage, the North Star
    included), its reading, and the share of the stage before; the North Star on its own."""
    kpis = ctx.growth()["kpis"]
    # A month picked on the page reads each KPI as it stood at that month's end; else its latest reading.
    upto = (lambda v: kpi_upto(v, ctx.asked_month)) if ctx.asked_month else (lambda v: v)
    north = upto(kpis["north_star"]) if kpis["north_star"] else None
    views = ([north] if north else []) + [upto(v) for v in kpis["inputs"] + kpis["guardrails"] + kpis["other"]]
    # A share of the stage before only between two KPIs of the same kind of unit (_unit_kind): visits to bookings is a
    # conversion, customers over dollars means nothing.
    stages, last, last_unit = [], None, None
    for key, label in (
        ("reach", "Reach"),
        ("acquire", "Acquire"),
        ("activate", "Activate"),
        ("retain", "Retain"),
        ("refer", "Refer"),
    ):
        view = next((v for v in views if v["stage"] == key), None)
        value, prev = kpi_reading(view) if view else (None, None)
        stages.append(
            {
                "stage": key,
                "label": label,
                "kpi": view["id"] if view else None,
                "name": view["name"] if view else "",
                "unit": view["unit"] if view else "",
                "value": value,
                "prev": prev,
                "conv": round(value / last * 100, 1)
                if value is not None and last and view and _unit_kind(view["unit"]) == _unit_kind(last_unit)
                else None,
                "north_star": bool(view and north and view["id"] == north["id"]),
                "series": [p["value"] for p in view["series"]] if view else [],
            }
        )
        last, last_unit = value, (view["unit"] if view else None)
    star = None
    if north:
        value, prev = kpi_reading(north)
        star = {
            "id": north["id"],
            "name": north["name"],
            "unit": north["unit"],
            "value": value,
            "prev": prev,
            "target": north.get("target"),
        }
    if all(st["value"] is None for st in stages) and (star is None or star["value"] is None):
        return None
    return {"stages": stages, "north_star": star}


def channel_names(ctx):
    from .modules.growth import growth as G

    return {ch["slug"]: ch["name"] for ch in G.channels(ctx.c, include_retired=True)}


def marketing_tasks(ctx):
    """The open marketing tasks the reader may read, each with its stage (idea, building, testing, scaling, measuring
    or paused), owner and channel slugs, most recently updated first. A task in a work stage of the Growth Experiments
    or Growth Monitoring pipeline stands where that stage says; any other stands at the furthest of its idea labels
    (backend/modules/growth/marketing_tasks.py). A task with both is listed once, at its pipeline stage."""
    from .modules.growth import marketing_tasks as MT

    def make():
        order = [stage for stage, _labels in MT.STAGES]
        marks = ",".join("?" * len(MT.LABELS))
        presets = ",".join("?" * len(MT.PIPELINE_STAGES))
        visible = ctx.visible()
        found = {}

        def task_of(r):
            return found.setdefault(
                r["id"],
                {
                    "id": r["id"],
                    "title": r["title"] or "",
                    "owner_id": r["owner_id"],
                    "stage": None,
                    "updated_at": r["updated_at"] or "",
                    "channels": [],
                },
            )

        piped = set()
        for r in ctx.c.execute(
            "SELECT t.id, t.title, t.owner_id, t.updated_at, t.stage_id, p.id AS pipeline_id, p.preset FROM tasks t "
            "JOIN stages s ON s.id=t.stage_id JOIN pipelines p ON p.id=s.pipeline_id "
            f"WHERE t.status='open' AND s.kind='work' AND p.preset IN ({presets}) "
            f"AND t.id IN (SELECT id FROM tasks WHERE {visible})",
            tuple(MT.PIPELINE_STAGES),
        ):
            task = task_of(r)
            task["stage"] = MT.pipeline_stage(r["preset"], r["pipeline_id"], r["stage_id"])
            if MT.stage_key(r["preset"], r["pipeline_id"], r["stage_id"]) == MT.SLIPPING:
                task["slipping"] = True
            piped.add(r["id"])
        for r in ctx.c.execute(
            "SELECT t.id, t.title, t.owner_id, t.updated_at, tg.key FROM tasks t "
            "JOIN task_tags tt ON tt.task_id=t.id JOIN tags tg ON tg.id=tt.tag_id "
            f"WHERE t.status='open' AND (tg.key IN ({marks}) OR tg.key LIKE 'channel:%') "
            "AND t.id IN (SELECT x.task_id FROM task_tags x JOIN tags g ON g.id=x.tag_id "
            f"WHERE g.key IN ({marks})) AND t.id IN (SELECT id FROM tasks WHERE {visible}) ORDER BY t.id, tg.key",
            (*MT.LABELS, *MT.LABELS),
        ):
            task = task_of(r)
            if r["key"] in MT.LABELS:
                stage = MT.LABELS[r["key"]]
                if r["id"] not in piped and (task["stage"] is None or order.index(stage) > order.index(task["stage"])):
                    task["stage"] = stage
            else:
                task["channels"].append(r["key"][len("channel:") :])
        # A pipeline task with no stage label: its channels, read on their own.
        bare = [tid for tid in piped if not found[tid]["channels"]]
        for i in range(0, len(bare), 500):
            part = bare[i : i + 500]
            for tid, key in ctx.c.execute(
                "SELECT tt.task_id, tg.key FROM task_tags tt JOIN tags tg ON tg.id=tt.tag_id "
                f"WHERE tt.task_id IN ({','.join('?' * len(part))}) AND tg.key LIKE 'channel:%' ORDER BY tg.key",
                part,
            ):
                found[tid]["channels"].append(key[len("channel:") :])
        return sorted(found.values(), key=lambda t: (t["updated_at"], t["id"]), reverse=True)

    return ctx.memo("marketing", make)


def growth_channels(ctx, s):
    """Each live channel's new customers and CAC for the picked month, its LTV:CAC carried back, its last six months of
    new customers, and up to three of its open marketing tasks (Working, then Live, In development and On deck). Unknown
    comes last, when it has a row that month."""
    from .modules.growth import growth as G

    nums = ctx.growth(GROWTH_MONTHS)
    live = [ch for ch in nums["channels"] if ch["slug"] != G.UNKNOWN]
    if not live:
        return None
    month = ctx.month
    cal = months_between(nums["months"][0], month) if nums["months"] else [month]
    tasks = {}
    # A channel's open tests, most advanced first; paused ones are left out.
    rank = {"scaling": 0, "testing": 1, "measuring": 2, "building": 3, "idea": 4}
    for task in sorted((t for t in marketing_tasks(ctx) if t["stage"] in rank), key=lambda t: rank[t["stage"]]):
        for slug in task["channels"]:
            tasks.setdefault(slug, []).append({"id": task["id"], "title": task["title"], "stage": task["stage"]})
    shown = live[: s["count"]]
    unknown = next((ch for ch in nums["channels"] if ch["slug"] == G.UNKNOWN), None)
    if unknown and any(r["month"] == month for r in unknown["series"]):
        shown.append(unknown)
    rows = []
    for ch in shown:
        by = {r["month"]: r for r in ch["series"]}
        here = by.get(month, {})
        ltv = figure([by.get(m, {}).get("ltv_cac") for m in cal], cal, month, True)
        mine = tasks.get(ch["slug"], [])
        origin = here.get("origin") or {}
        rows.append(
            {
                "slug": ch["slug"],
                "name": ch["name"],
                "new_customers": here.get("new_customers"),
                "cac": here.get("cac"),
                "ltv_cac": ltv["value"],
                "ltv_from": ltv["from"],
                # each figure computed from customer facts or typed (growth_numbers.origins)
                "origin": {
                    "new_customers": origin.get("new_customers"),
                    "cac": origin.get("cac"),
                    "ltv_cac": (by.get(ltv["from"] or month, {}).get("origin") or {}).get("ltv_cac"),
                },
                "series": [by.get(m, {}).get("new_customers") for m in cal[-6:]],
                "tasks": mine[:3],
                "more": max(0, len(mine) - 3),
            }
        )
    return {"month": month, "rows": rows}


def growth_retention(ctx, s):
    """Each of the newest cohort months' share kept at 30, 90 and 180 days, the newest last. With customer facts, also
    `computed`: the picked month's cohorts by channel, monthly (growth_computed.computed, no keys), which the web's Cut
    by and Weekly / Monthly switches read again from GET /api/v2/growth/computed."""
    from .modules.growth import growth_computed as GX

    nums = ctx.growth(s["months"])
    kept = ("kept_d30", "kept_d90", "kept_d180")
    rows = [
        {"month": r["month"], "new_customers": r["new_customers"], "kept": [r[k] for k in kept]} for r in nums["series"]
    ]
    computed = GX.computed(ctx.c, ctx.auth, ctx.who, month=ctx.month) if GX.has_facts(ctx.c) else None
    if computed is not None and not computed["cohorts"]:
        computed = None  # a month with no customer facts reads its typed rows, as before facts were loaded
    if computed is None and not any(v is not None for row in rows for v in row["kept"]):
        return None
    out = {"columns": ["30 days", "90 days", "180 days"], "rows": rows}
    if computed is not None:
        computed["typed"] = typed_retention(ctx, kept)
        out["computed"] = computed
    return out


def typed_retention(ctx, kept):
    """The picked month's channels with typed retention and no customer facts, which the web lists beside the computed
    cohorts, each marked typed."""
    from .modules.growth import growth as G

    out = []
    for r in G.cohorts(ctx.c, month=ctx.month, limit=G.COHORTS_MAX):
        if "computed_from" in r or all(r.get(k) is None for k in ("new_customers", *kept)):
            continue
        out.append(
            {
                "value": r["channel"] or G.UNKNOWN,
                "new_customers": r.get("new_customers"),
                "kept": [r.get(k) for k in kept],
                "origin": "typed",
            }
        )
    return out


def floor(ctx, s):
    """Always shown: the page reads the floor itself, with the reader's rights (GET /api/v2/company/floor)."""
    return {}


def growth_board(ctx, s):
    """Open marketing tasks by stage: Live, Working, Measuring, In development, then On deck; each lane's count and
    newest few."""
    tasks, names = marketing_tasks(ctx), channel_names(ctx)
    lanes = []
    for stage, label in (
        ("testing", "Live"),
        ("scaling", "Working"),
        ("measuring", "Measuring"),
        ("building", "In development"),
        ("idea", "On deck"),
    ):
        mine = [t for t in tasks if t["stage"] == stage]
        lanes.append(
            {
                "stage": stage,
                "label": label,
                "count": len(mine),
                "cards": [
                    {
                        "id": t["id"],
                        "title": t["title"],
                        "owner_id": t["owner_id"],
                        "channel": names.get(t["channels"][0], t["channels"][0]) if t["channels"] else "",
                        **({"slipping": True} if t.get("slipping") else {}),
                    }
                    for t in mine[: s["count"]]
                ],
            }
        )
    if not any(lane["count"] for lane in lanes):
        return None
    return {"lanes": lanes}


DATA = {
    "tasks_by_status": tasks_by_status,
    "tasks_by_stage": tasks_by_stage,
    "done_per_week": done_per_week,
    "needs_you": needs_you,
    "spend": spend,
    "kpi": kpi,
    "automation_runs": automation_runs,
    "latest_pages": latest_pages,
    "needs_attention": needs_attention,
    "unread_threads": unread_threads,
    "my_tasks": my_tasks,
    "updates": updates_card,
    "growth_number": growth_number,
    "growth_funnel": growth_funnel,
    "growth_channels": growth_channels,
    "growth_retention": growth_retention,
    "growth_board": growth_board,
    "floor": floor,
}


def card_data(ctx, template, settings):
    """What a card of this template and these settings shows its reader, or None when it shows nothing. Cards that
    agree on both read the same rows, so one request works each out once (ctx.memo)."""

    def make():
        try:
            return DATA[template](ctx, settings)
        except Problem:
            return None

    return ctx.memo(("data", template, json.dumps(settings, sort_keys=True)), make)


def card_view(ctx, row):
    """A card for its reader: its settings and what it shows them, or `hidden` when that is nothing."""
    settings = json.loads(row["settings"]) if isinstance(row.get("settings"), str) else row["settings"]
    template = row["template"]
    team = settings.get("team") or ""
    data = None
    # A card about an agent its reader may not see shows them nothing, and not which agent it is.
    unseen = bool(settings.get("agent")) and not ctx.sees_bot(settings["agent"])
    if unseen:
        settings = {k: v for k, v in settings.items() if k != "agent"}
    if template in DATA and (not team or team in ctx.groups) and not unseen:
        data = card_data(
            ctx,
            template,
            {**{k: v[2] for k, v in TEMPLATES[template]["fields"].items() if isinstance(v, tuple)}, **settings},
        )
    name = TEMPLATES.get(template, {}).get("name", template)
    return {
        "id": row.get("id"),
        "template": template,
        "title": row.get("title") or "",
        "settings": settings,
        "name": name,
        "heading": row.get("title") or name,
        "team_name": (ctx.groups.get(team) or {}).get("name") or team if team else "",
        "hidden": data is None,
        "data": data,
        "made_by_id": row.get("made_by_id"),
    }


# ---- places


def parse(ctx, place):
    """(kind, ident) of a place that exists, else 404."""
    place = str(place or "").strip()
    kind, _, ident = place.partition(":")
    if place in ("dashboard", "growth"):
        return place, ""
    if kind == "team" and ident in ctx.groups:
        return kind, ident
    if kind == "bot" and ident:
        ident = (H.resolve_bot(ctx.c, ident) or {}).get("id", ident)
        if H.bot(ctx.c, ident):
            return kind, ident
    if kind == "task" and ident and H.task(ctx.c, ident):
        return kind, ident
    if kind == "person" and ident:
        if ident == "me" and ctx.person:
            ident = H.actor_id(ctx.who.actor)
        if ident != "me" and H.human(ctx.c, ident):
            return kind, ident
    raise Problem(
        "not_found", "No such place: places are dashboard, team:<group>, bot:<slug>, task:<id> and person:me", 404
    )


def place_row(c, place):
    return c.execute("SELECT * FROM pin_places WHERE place=?", (place,)).fetchone()


def audience_of(c, place):
    """Who sees a team page: its group's Read (teammate_access.migrate_team_pages moved the old page audiences there)."""
    from . import teammate_access

    if place.startswith("team:"):
        return teammate_access.document(c, "group:" + place[5:])["read"]
    row = place_row(c, place)
    return A.audience(json.loads(row["audience"]) if row and row["audience"] else {"everyone": True})


def own_person(ctx, ident):
    """Whether `person:<ident>` is the reader's own Company page: the person, or Agent Ops or the Assistant acting for
    them (both carry the person's actor)."""
    return ctx.person and ctx.who.actor == H.human_actor(ident)


def someone_elses(ctx, places):
    """Whether any of these places is another person's Company page, which no admin right reaches."""
    for place in places:
        kind, _, ident = place.partition(":")
        if kind == "person" and not own_person(ctx, ident):
            return True
    return False


def may_view(ctx, kind, ident):
    who = ctx.who
    if who.role not in ("owner", "human", "bot"):
        return False
    if kind in ("dashboard", "growth"):
        return True
    if kind == "person":
        return own_person(ctx, ident)
    if kind == "team":
        if may_manage(ctx, kind, ident):
            return True
        from . import teammate_access

        # A team page is read by whoever may read its group (backend/teammate_access.py): "Seen by" is the group's Read.
        return teammate_access.can(ctx.c, who, "read", "group:" + ident, ctx.auth)
    if kind == "bot":
        return bool(ctx.auth.bot_access(ctx.c, who, ident)["read"])
    try:
        ctx.auth.task(ctx.c, who, ident)
        return True
    except Problem:
        return False


def may_manage(ctx, kind, ident):
    """Who arranges a place (module docstring); a bot only its own sidebar and the tasks it holds or asked for."""
    who = ctx.who
    if kind == "dashboard":
        return ctx.admin
    if kind == "growth":
        return ctx.admin or (who.role == "bot" and not who.via)
    if kind == "person":
        return own_person(ctx, ident)
    if kind == "team":
        return ctx.admin or (ctx.person and ident in ctx.led())
    if kind == "bot":
        from . import bot_task_tabs as T

        return not T.personal(ctx.settings, ident) and T.may_edit(ctx.c, ctx.auth, ctx.settings, who, ident)
    try:
        row = ctx.auth.task(ctx.c, who, ident)
    except Problem:
        return False
    if who.role == "bot":
        return not who.via and who.actor in (row["owner_id"], row["requester_id"])
    return ctx.person and (
        who.role == "owner" or who.actor in (row["owner_id"], row["requester_id"]) or H.can_move(ctx.c, who.actor)
    )


def may_link(ctx, kind, ident):
    """Only adding a page link to a task uses the reader's rights instead of the place manager's."""
    return kind == "task" and (ctx.person or (ctx.who.role == "bot" and not ctx.who.via)) and may_view(ctx, kind, ident)


def may_unpin(ctx, pin, kind, ident):
    if kind != "task":
        return may_manage(ctx, kind, ident)
    if not ctx.person and (ctx.who.role != "bot" or ctx.who.via):
        return False
    row = ctx.auth.task(ctx.c, ctx.who, ident)
    return ctx.who.role == "owner" or ctx.who.actor in (pin["made_by"], row["owner_id"], row["requester_id"])


def require_view(ctx, place):
    kind, ident = parse(ctx, place)
    if not may_view(ctx, kind, ident):
        if kind == "task":
            raise Problem("not_found", "Task not found", 404)
        if kind == "person":
            raise Problem("not_found", "No such place", 404)
        raise Problem("forbidden", "Not shared with you", 403)
    return kind, ident


def require_manage(ctx, place):
    kind, ident = require_view(ctx, place)
    if not may_manage(ctx, kind, ident):
        raise Problem(
            "forbidden",
            {
                "dashboard": "The owner and admins arrange the Dashboard",
                "growth": "The owner, admins and bots arrange the Growth page",
                "team": "The owner, admins and the team's leads arrange a team page",
                "bot": "The bot and the people who manage it arrange its sidebar",
                "task": "A task's people arrange what is pinned to it",
                "person": "Only its person arranges this page",
            }[kind],
            403,
        )
    if kind == "task":
        H._writer(ctx.c, ctx.who.actor, task_id=ident)
    return kind, ident


def canonical(kind, ident):
    return kind if kind in ("dashboard", "growth") else kind + ":" + ident


def pins_at(c, place):
    return [dict(r) for r in c.execute("SELECT * FROM pins WHERE place=? ORDER BY position, created_at, id", (place,))]


CARD_ROW_SQL = "SELECT * FROM cards WHERE id=?"


def card_row(c, cid):
    row = read_cache.one(c, CARD_ROW_SQL, (cid,))
    return dict(row) if row else None


def prime_pins(ctx, pins, views=True):
    """Read the cards and pages `pins` point at, one query a chunk each, and seed read_cache with them, so the per-pin
    reads in pin_view take no statement of their own. Each row is the one its own lookup would read. `views=False`
    stops at the page rows and who may read them (all a sidebar's layout asks), not each page's full read."""
    from . import files as F

    c = ctx.c
    ids = {"card:": set(), "page:": set()}
    for pin in pins:
        item = pin.get("item") or ""
        if pin.get("card") is None and item[:5] in ids:
            ids[item[:5]].add(item[5:])
    cards, pages = {}, {}
    for kind, found, sql in (
        ("card:", cards, "SELECT * FROM cards WHERE id IN (%s)"),
        (
            "page:",
            pages,
            "SELECT f.* FROM pages p JOIN bot_files f ON f.id=p.file_id WHERE p.file_id IN (%s) AND f.state<>'deleted'",
        ),
    ):
        wanted = sorted(ids[kind])
        for part in H.chunks(wanted):
            for row in c.execute(sql % ",".join("?" * len(part)), part):
                found[row["id"]] = row
    read_cache.prime(c, CARD_ROW_SQL, {(cid,): cards.get(cid) for cid in ids["card:"]})
    read_cache.prime(c, PAGE_ROW_SQL, {(fid,): pages.get(fid) for fid in ids["page:"]})
    if pages:
        from . import pages as PG

        F.prime_visible(c, list(pages.values()))
        if not views:
            return
        PG.prime_views(c, list(pages.values()))
        if ctx.pages is not None:
            found = ctx.pages.rows(c, sorted(pages))
            ctx.memo("pages_found", dict).update({fid: found.get(fid) for fid in ids["page:"]})


def default_settings(kind, ident, template):
    """A default card's settings: a team page's cards are its team's; the rest are the company's or the reader's."""
    return {"team": ident if kind == "team" else ""} if "team" in TEMPLATES[template]["fields"] else {}


def default_pins(kind, ident):
    out = []
    for i, entry in enumerate(DEFAULTS.get(kind, [])):
        template, size = entry[0], entry[1]
        settings = {**default_settings(kind, ident, template), **(entry[2] if len(entry) > 2 else {})}
        out.append(
            {
                "id": None,
                "place": canonical(kind, ident),
                "item": None,
                "position": i,
                "size": size,
                "made_by": None,
                "card": {
                    "id": None,
                    "template": template,
                    "settings": json.dumps(settings),
                    "title": "",
                    "made_by_id": None,
                },
            }
        )
    return out


def pin_view(ctx, pin, files_cache):
    """A pin as its reader gets it, or None when it shows them nothing: a page they may not read leaves no trace."""
    from . import files as F

    out = {k: pin.get(k) for k in ("id", "item", "position", "size", "made_by")}
    if pin.get("card") is not None:
        return {**out, "card": card_view(ctx, pin["card"])}
    kind, _, ident = (pin["item"] or "").partition(":")
    if kind == "card":
        row = card_row(ctx.c, ident)
        return {**out, "card": card_view(ctx, row)} if row else None
    row = page_row(ctx.c, ident)
    if not row or not F.file_visible(ctx.c, ctx.auth, ctx.who, row, files_cache):
        return None
    return {**out, "page": page_read(ctx, row, files_cache)}


def place_timing(timings):
    entries = [f"{kind};dur={timings[kind]:.1f}" for kind in ("prep", "cards")]
    for kind, ms in sorted(timings["kinds"].items(), key=lambda item: -item[1])[:8]:
        entry = f"card-{kind};dur={ms:.1f}"
        # Leave room for the separator the middleware adds to the existing timings.
        if len(", ".join([*entries, entry])) > 298:
            break
        entries.append(entry)
    return ", ".join(entries)


def view_home(ctx):
    """A bot's read-only view (backend/app_view.py) opening Company page (person:me, a person's own page): one card of
    the bot's own open tasks, headed with its name, which nobody arranges."""
    row = {"id": None, "template": "my_tasks", "settings": {"count": 10}, "title": "", "made_by_id": None}
    card = {**card_view(ctx, row), "heading": f"{H.actor_name(ctx.c, ctx.who.actor)}'s tasks"}
    pin = {"id": None, "item": None, "position": 0, "size": "large", "made_by": None, "card": card}
    return {"place": "person:me", "kind": "person", "saved": False, "can_edit": False, "pins": [pin]}


def place_view(ctx, place, timings=None):
    if ctx.who.view and str(place or "").strip() == "person:me":
        if timings is not None:
            timings.update(prep=0.0, cards=0.0, kinds={})
        return view_home(ctx)
    started = time.perf_counter()
    kind, ident = require_view(ctx, place)
    place = canonical(kind, ident)
    saved = kind not in DEFAULTS or bool(place_row(ctx.c, place))
    pins = pins_at(ctx.c, place) if saved else default_pins(kind, ident)
    prime_pins(ctx, pins)
    cache = ctx.memo("file_cache", dict)
    prep = (time.perf_counter() - started) * 1000
    shown, costs, total = [], {}, 0
    for pin in pins:
        began = time.perf_counter()
        view = pin_view(ctx, pin, cache)
        ms = (time.perf_counter() - began) * 1000
        total += ms
        if not view:
            continue
        if "card" in view:
            template = view["card"]["template"]
            # Only built-in kinds enter the header, never a card's title or id.
            template = template if template in TEMPLATES else "unknown"
            name = re.sub(r"[^a-z0-9-]+", "-", template.lower()).strip("-") or "unknown"
        else:
            name = "page"
        view["position"] = len(shown)
        shown.append(view)
        costs[name] = costs.get(name, 0) + ms
    if timings is not None:
        timings.update(prep=prep, cards=total, kinds=costs)
    if kind == "bot":
        from . import bot_task_tabs as T

        # A position on an agent's sidebar counts its built-in sections too, and only what its reader may know is there
        # (bot_task_tabs.spot), as moving a pin there does: a pin moved to the position it is listed at stays put.
        spots = {w["id"]: at for at, w in enumerate(T.known(ctx, T.saved_widgets(ctx, ident)))}
        for view in shown:
            view["position"] = spots.get(view["item"], view["position"])
    if kind == "task":
        by_id = {p["id"]: p for p in pins}
        for pin in shown:
            pin["can_unpin"] = may_unpin(ctx, by_id[pin["id"]], kind, ident)
    out = {"place": place, "kind": kind, "saved": saved, "can_edit": may_manage(ctx, kind, ident), "pins": shown}
    if kind == "task":
        out["can_link"] = may_link(ctx, kind, ident)
    if kind == "growth":
        # The month picker: the month the cards read, and the newest months with cohort rows, oldest first.
        from .modules.growth import growth_numbers as GN

        out.update(month=ctx.month, months=GN._window(ctx.c, GN.MONTHS_MAX))
    if kind == "team":
        out.update(group=ident, name=ctx.groups[ident].get("name") or ident, audience=audience_of(ctx.c, place))
    return out


# ---- writes


def log(ctx, action, target, detail, private=False):
    """The event a write leaves. A write to someone's Company page names nothing: no card, page or place, since the
    event log is the company's (the owner reads it whole, `tico sql` included) and the Company page is its person's alone."""
    if private:
        H.event(ctx.c, ctx.who.actor, action, "", {})
    else:
        H.event(ctx.c, ctx.who.actor, action, target, detail)


def on_person_place(places):
    return any(p.startswith("person:") for p in places)


def ensure(ctx, kind, ident):
    """Save a Dashboard or team page's defaults the first time it is changed, so the pins have ids."""
    place = canonical(kind, ident)
    if kind not in DEFAULTS or place_row(ctx.c, place):
        return
    now = H.now()
    ctx.c.execute(
        "INSERT INTO pin_places(place, audience, saved_at, saved_by) VALUES(?,?,?,?)", (place, None, now, ctx.who.actor)
    )
    for pin in default_pins(kind, ident):
        cid = make_card(ctx, pin["card"]["template"], "", json.loads(pin["card"]["settings"]), private=kind == "person")
        insert_pin(ctx, place, "card:" + cid, pin["size"], pin["position"])


def make_card(ctx, template, title, settings, private=False):
    if ctx.c.execute("SELECT count(*) FROM cards").fetchone()[0] >= CARDS_MAX:
        raise Problem("too_many", f"This team keeps {CARDS_MAX} cards: remove some first", 409)
    settings = clean_settings(ctx, template, settings)
    cid, now = H.new_id(), H.now()
    ctx.c.execute(
        "INSERT INTO cards(id,template,settings,title,made_by_id,created_at,updated_at,updated_by_id) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (cid, template, json.dumps(settings), (title or "").strip(), ctx.who.actor, now, now, ctx.who.actor),
    )
    log(ctx, "card.added", cid, {"template": template}, private)
    return cid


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


def check_item(ctx, kind, item):
    """The pinning rule (module docstring) for one item at a place of `kind`."""
    from . import files as F

    what, _, ident = str(item or "").partition(":")
    who = ctx.who
    if what == "card":
        row = card_row(ctx.c, ident)
        if not row:
            raise Problem("not_found", "No such card", 404)
        if who.role == "bot" and row["made_by_id"] != who.actor:
            raise Problem("forbidden", "A bot pins only cards it made", 403)
        homed_elsewhere(row["template"], kind)
        if not card_readable(ctx, row):
            raise Problem("not_found", "No such card", 404)
        if kind == "person" and row["made_by_id"] != who.actor:
            raise Problem("forbidden", "This page holds only cards you made", 403)
        return
    if what != "page":
        raise bad("An item is page:<file id> or card:<id>")
    row = page_row(ctx.c, ident)
    if not row or not F.file_visible(ctx.c, ctx.auth, who, row, ctx.memo("file_cache", dict)):
        raise Problem("not_found", "No such page", 404)
    if who.role == "bot" and kind == "growth":
        raise Problem("forbidden", "A bot pins only cards on the Growth page", 403)
    if who.role == "bot" and kind != "task" and row["bot_id"] != H.actor_id(who.actor):
        raise Problem("forbidden", "A bot pins only its own pages; a person pins another bot's", 403)
    if kind in WIDENING and row["task_id"] and H.task_private(ctx.c, H.task(ctx.c, row["task_id"])):
        raise Problem("privacy", "Private task files stay on their task", 403)


def insert_pin(ctx, place, item, size, position=None):
    count = ctx.c.execute("SELECT count(*) FROM pins WHERE place=?", (place,)).fetchone()[0]
    if count >= PLACE_MAX:
        raise Problem("too_many", f"A place holds {PLACE_MAX} pins", 409)
    if ctx.c.execute("SELECT 1 FROM pins WHERE place=? AND item=?", (place, item)).fetchone():
        raise Problem("conflict", "Already pinned here", 409)
    position = count if position is None else min(position, count)
    ctx.c.execute("UPDATE pins SET position=position+1 WHERE place=? AND position>=?", (place, position))
    pid = H.new_id()
    ctx.c.execute(
        "INSERT INTO pins(id,place,item,position,size,made_by,created_at) VALUES(?,?,?,?,?,?,?)",
        (pid, place, item, position, size_of(size), ctx.who.actor, H.now()),
    )
    if item.startswith("page:") and not place.startswith("person:"):  # a person's Company page is theirs alone
        file_activity(ctx.c, item[5:], ctx.who.actor, "pinned", place)
    return pid


def renumber(c, place):
    for at, pin in enumerate(pins_at(c, place)):
        c.execute("UPDATE pins SET position=? WHERE id=?", (at, pin["id"]))


def drop_pin(ctx, pin):
    ctx.c.execute("DELETE FROM pins WHERE id=?", (pin["id"],))
    if pin["item"].startswith("page:"):
        if pin["place"].startswith("task:"):
            ctx.c.execute("DELETE FROM page_links WHERE id=?", ("pin:" + pin["id"],))
        if not pin["place"].startswith("person:"):
            file_activity(ctx.c, pin["item"][5:], ctx.who.actor, "unpinned", pin["place"])
    elif pin["item"].startswith("card:"):
        cid = pin["item"][5:]
        if not ctx.c.execute("SELECT 1 FROM pins WHERE item=?", (pin["item"],)).fetchone():
            ctx.c.execute("DELETE FROM cards WHERE id=?", (cid,))  # pinned nowhere: it was only that pin
    renumber(ctx.c, pin["place"])


def add_pin(ctx, place, item, size="medium", position=None):
    kind, ident = require_view(ctx, place)
    if kind == "task":
        H._writer(ctx.c, ctx.who.actor, task_id=ident)
    if kind == "task" and item.startswith("page:"):
        if not may_link(ctx, kind, ident):
            raise Problem("forbidden", "You cannot link pages here", 403)
    else:
        require_manage(ctx, place)
    check_item(ctx, kind, item)
    place = canonical(kind, ident)
    ensure(ctx, kind, ident)  # an unsaved page's defaults are real first: they may hold the Floor
    if (
        item.startswith("card:")
        and (card_row(ctx.c, item[5:]) or {}).get("template") == "floor"
        and floor_at(ctx.c, place)
    ):
        raise Problem("conflict", "The Floor is already on this page", 409)
    if kind == "bot":
        from . import bot_task_tabs as T

        T.add_widget(ctx, ident, item, position)
        pin = ctx.c.execute("SELECT * FROM pins WHERE place=? AND item=?", (place, item)).fetchone()
        if size != "medium":
            ctx.c.execute("UPDATE pins SET size=? WHERE id=?", (size_of(size), pin["id"]))
        return pin["id"]
    pid = insert_pin(ctx, place, item, size, position)
    log(ctx, "pin.added", place, {"item": item}, kind == "person")
    return pid


def floor_at(c, place):
    """Whether the place already holds a Floor card."""
    return bool(
        c.execute(
            "SELECT 1 FROM pins p JOIN cards k ON p.item='card:'||k.id WHERE p.place=? AND k.template='floor'", (place,)
        ).fetchone()
    )


def pin_or_404(ctx, pid):
    row = ctx.c.execute("SELECT * FROM pins WHERE id=?", (pid,)).fetchone()
    if not row:
        raise Problem("not_found", "No such pin", 404)
    kind, ident = parse(ctx, row["place"])
    if not may_view(ctx, kind, ident):
        raise Problem("not_found", "No such pin", 404)
    return dict(row), kind, ident


def edit_pin(ctx, pid, size=None, position=None):
    pin, kind, ident = pin_or_404(ctx, pid)
    require_manage(ctx, pin["place"])
    if size is not None:
        ctx.c.execute("UPDATE pins SET size=? WHERE id=?", (size_of(size), pid))
    if position is not None and kind == "bot":
        from . import bot_task_tabs as T

        # On an agent's sidebar a position counts everything drawn there, its built-ins too, as pinning one does.
        T.edit_widget(ctx, ident, pin["item"], position=position)
    elif position is not None:
        order = [p["id"] for p in pins_at(ctx.c, pin["place"]) if p["id"] != pid]
        order.insert(min(position, len(order)), pid)
        reorder(ctx, pin["place"], order)
    return pid


def remove_pin(ctx, pid):
    pin, kind, ident = pin_or_404(ctx, pid)
    if not may_unpin(ctx, pin, kind, ident):
        raise Problem(
            "forbidden",
            "Only whoever pinned it, the task's owner or requester, or the org owner unpins it"
            if kind == "task"
            else "You cannot unpin here",
            403,
        )
    if kind == "task":
        H._writer(ctx.c, ctx.who.actor, task_id=ident)
    if kind == "bot":
        from . import bot_task_tabs as T

        T.remove_widget(ctx, ident, pin["item"])
    else:
        drop_pin(ctx, pin)
    log(ctx, "pin.removed", pin["place"], {"item": pin["item"]}, kind == "person")
    return {"removed": pid}


def reorder(ctx, place, ids):
    kind, ident = require_manage(ctx, place)
    place = canonical(kind, ident)
    have = [p["id"] for p in pins_at(ctx.c, place)]
    if sorted(ids) != sorted(have):
        raise bad("Send every pin at the place once, in the new order")
    if kind == "bot":
        from . import bot_task_tabs as T

        items = {p["id"]: p["item"] for p in pins_at(ctx.c, place)}
        T.order_widgets(ctx, ident, [items[i] for i in ids])
    for at, pid in enumerate(ids):
        ctx.c.execute("UPDATE pins SET position=? WHERE id=?", (at, pid))


def sync_bot(ctx, slug, widgets):
    """Make the bot place's pins the page and card widgets of its saved sidebar, in their order."""
    place = "bot:" + slug
    wanted = [w["id"] for w in widgets if w["id"].startswith(("page:", "card:"))]
    for pin in pins_at(ctx.c, place):
        if pin["item"] not in wanted:
            drop_pin(ctx, pin)
    have = {p["item"]: p for p in pins_at(ctx.c, place)}
    for at, item in enumerate(wanted):
        if item in have:
            ctx.c.execute("UPDATE pins SET position=? WHERE id=?", (at, have[item]["id"]))
        else:
            check_item(ctx, "bot", item)
            ctx.c.execute(
                "INSERT INTO pins(id,place,item,position,size,made_by,created_at) VALUES(?,?,?,?,?,?,?)",
                (H.new_id(), place, item, at, "medium", ctx.who.actor, H.now()),
            )
            if item.startswith("page:"):
                file_activity(ctx.c, item[5:], ctx.who.actor, "pinned", place)


def readable_item(ctx, item):
    """Whether the reader may know a sidebar widget's item is there: a page they may read, or any card."""
    from . import files as F

    if not item.startswith("page:"):
        return True
    row = page_row(ctx.c, item[5:])
    return bool(row) and F.file_visible(ctx.c, ctx.auth, ctx.who, row, ctx.memo("file_cache", dict))


def card_places(ctx, row):
    return [r[0] for r in ctx.c.execute("SELECT place FROM pins WHERE item=?", ("card:" + row["id"],))]


def may_edit_card(ctx, row):
    """The owner and admins, unless it is on another person's Company page; else whoever may arrange every place it is
    pinned to (its maker when it is nowhere)."""
    places = card_places(ctx, row)
    if ctx.admin and not someone_elses(ctx, places):
        return True
    if not places:
        return row["made_by_id"] == ctx.who.actor
    for place in places:
        try:
            kind, ident = parse(ctx, place)
        except Problem:
            continue
        if not may_manage(ctx, kind, ident):
            return False
    return True


def card_or_404(ctx, cid):
    row = card_row(ctx.c, cid)
    if not row or not card_readable(ctx, row):
        raise Problem("not_found", "No such card", 404)
    return row


def card_readable(ctx, row):
    """A card is known to whoever made it, may edit it, or sees a place it is pinned to. Another person's Company page
    is no way in, an admin's included."""
    places = card_places(ctx, row)
    if row["made_by_id"] == ctx.who.actor or (ctx.admin and not someone_elses(ctx, places)):
        return True
    for place in places:
        try:
            if may_view(ctx, *parse(ctx, place)):
                return True
        except Problem:
            continue
    return False


def edit_card(ctx, cid, title=None, settings=None):
    row = card_or_404(ctx, cid)
    if not may_edit_card(ctx, row):
        raise Problem("forbidden", "Whoever arranges the places it is pinned to changes a card", 403)
    for place in card_places(ctx, row):
        kind, _, ident = place.partition(":")
        if kind == "task":
            H._writer(ctx.c, ctx.who.actor, task_id=ident)
    fields = {}
    if title is not None:
        fields["title"] = title.strip()
    if settings is not None:
        saved = json.loads(row["settings"])
        merged = {**saved, **settings}
        fields["settings"] = json.dumps(
            clean_settings(ctx, row["template"], merged, kept=frozenset(saved) - frozenset(settings))
        )
    if fields:
        fields.update(updated_at=H.now(), updated_by_id=ctx.who.actor)
        ctx.c.execute("UPDATE cards SET " + ",".join(k + "=?" for k in fields) + " WHERE id=?", (*fields.values(), cid))
        log(
            ctx,
            "card.changed",
            cid,
            {"fields": sorted(k for k in fields if k != "updated_at")},
            on_person_place(card_places(ctx, row)),
        )
        from . import events

        for place in card_places(ctx, row):
            if place.startswith("bot:"):  # an agent's open page draws it again
                events.sidebar_moved(ctx.c, place[4:])
    return card_view(ctx, card_row(ctx.c, cid))


def remove_card(ctx, cid):
    row = card_or_404(ctx, cid)
    if not may_edit_card(ctx, row):
        raise Problem("forbidden", "Whoever arranges the places it is pinned to removes a card", 403)
    for place in card_places(ctx, row):
        kind, _, ident = place.partition(":")
        if kind == "task":
            H._writer(ctx.c, ctx.who.actor, task_id=ident)
    private = on_person_place(card_places(ctx, row))
    for pin in [dict(r) for r in ctx.c.execute("SELECT * FROM pins WHERE item=?", ("card:" + cid,))]:
        kind, ident = parse(ctx, pin["place"])
        if kind == "bot":
            from . import bot_task_tabs as T

            T.remove_widget(ctx, ident, pin["item"])
        else:
            drop_pin(ctx, pin)
    ctx.c.execute("DELETE FROM cards WHERE id=?", (cid,))
    log(ctx, "card.removed", cid, {"template": row["template"]}, private)
    return {"removed": cid}


def save_place(ctx, place, audience=None):
    kind, ident = require_manage(ctx, place)
    if kind not in DEFAULTS:
        raise bad("Only the Dashboard, team pages and Company are saved whole")
    ensure(ctx, kind, ident)
    place = canonical(kind, ident)
    if audience is not None:
        if kind == "person":
            raise bad("Company is yours alone")
        if kind != "team":
            raise bad("Everyone sees the Growth page" if kind == "growth" else "Everyone sees the Dashboard")
        # The page's audience is its group's Read (See, being on the chart, is left as it is): set there, with the
        # group's Manage check and audit row.
        from . import teammate_access

        target = "group:" + ident
        level = A.audience(audience.model_dump())
        current = teammate_access.document(ctx.c, target)
        if current["read"] != level:
            teammate_access.save(
                ctx.c,
                ctx.who,
                target,
                {**current, "read": level, "revision": teammate_access.revision(ctx.c, target)},
                ctx.auth,
            )
        ctx.c.execute("UPDATE pin_places SET saved_at=?, saved_by=? WHERE place=?", (H.now(), ctx.who.actor, place))
        H.event(ctx.c, ctx.who.actor, "place.audience", place, {"everyone": level["everyone"]})
    return place


def widened(c, auth, who, fid, cache):
    """Whether a person reads this file because a person pinned it to the Dashboard or a team page they see."""
    if who.role not in ("owner", "human"):
        return False
    if "pins" not in cache:
        found = {}
        for item, place in c.execute(
            "SELECT item, place FROM pins WHERE item LIKE 'page:%' AND made_by LIKE 'human:%' "
            "AND (place IN ('dashboard', 'growth') OR place LIKE 'team:%')"
        ):
            found.setdefault(item[5:], []).append(place)
        cache["pins"] = found
    places = cache["pins"].get(fid)
    if not places:
        return False
    if any(place in ("dashboard", "growth") for place in places):
        return True
    ctx = Ctx(c, auth, who)
    return any(place[5:] in ctx.groups and may_view(ctx, "team", place[5:]) for place in places)


def choices(ctx, team="", place=""):
    """What the card and pin forms offer the reader: templates for this place, teams, the KPIs and pages they may read,
    and the Growth page's metrics and live channels."""
    from .modules.growth import growth as G
    from . import kpis as K  # noqa: F401
    from . import goal_routes, teammate_access

    hidden = goal_routes._hidden_owners(ctx.c, ctx.auth, ctx.who)
    kpis = [
        {"id": r["id"], "name": r["name"]}
        for r in ctx.c.execute("SELECT id, name, owner_id FROM kpis WHERE archived_at IS NULL ORDER BY name LIMIT 500")
        if r["owner_id"] not in hidden
    ]
    # The Growth page offers its own templates plus custom numbers (kpi) and pages; another place offers the general
    # templates and its own (the Company page's Floor, person:me).
    kind = place.partition(":")[0]
    offered = (
        (lambda k, v: v.get("place") == "growth" or k in GROWTH_GENERAL)
        if place == "growth"
        else (lambda k, v: v.get("place") in (None, kind or None))
    )
    templates = [
        {"id": k, "name": v["name"], "fields": [f for f in v["fields"]]} for k, v in TEMPLATES.items() if offered(k, v)
    ]
    return {
        "templates": templates,
        "teams": teammate_access.group_rows(ctx.c, ctx.who, ctx.groups, ctx.auth),
        "kpis": kpis,
        "pages": pages_for(ctx, team if team in ctx.groups else "", LIST_MAX),
        "metrics": [{"id": k, "label": v[0]} for k, v in METRICS.items()],
        "channels": [{"slug": ch["slug"], "name": ch["name"]} for ch in G.channels(ctx.c)],
        # Tasks by stage: its pipelines, and the agents its reader may see.
        "pipelines": [
            {"id": r["id"], "name": r["name"]}
            for r in ctx.c.execute("SELECT id, name FROM pipelines WHERE retired_at IS NULL ORDER BY name, id")
        ],
        "agents": [
            {"id": r["id"], "slug": r["slug"], "name": r["display_name"] or r["slug"]}
            for r in ctx.c.execute(
                "SELECT id, slug, display_name FROM bots WHERE state IS NOT 'archived' ORDER BY slug"
            )
            if ctx.sees_bot(r["id"])
        ],
    }


def install(app, store, auth, mutate, settings, task_view):
    def context(c, request, month=None):
        who = request.state.identity
        auth.domain(who)
        return Ctx(c, auth, who, settings, task_view, getattr(app.state, "pages", None), month)

    @app.get(
        "/api/v2/places/{place}",
        **api_v2(
            "Cards and pins",
            "getPlace",
            "A place's pins in order (dashboard, growth, team:<group>, bot:<id>, task:<id>, person:me for Company), each card with what it shows the caller; unreadable pages are left out. growth takes `month` (YYYY-MM) and answers `month` and `months`, the picker's choices",
            "Place",
        ),
    )
    def place_show(request: Request, place: str, month: str | None = None):
        """A place's pins in order, each card with what it shows the caller; pages the caller may not read are left
        out. A Dashboard, team page or Company page nobody saved shows its default cards, pins without ids (`saved`
        false). The Growth page takes `month` (YYYY-MM): the month its cards read, and the months it may pick from."""
        timings = {}
        with store.read_transaction() as c:
            out = place_view(context(c, request, month_of(month)), place, timings)
        request.state.server_timing = place_timing(timings)
        if place == "growth":  # opening the Growth page: its first open, and its numbers seen once set up
            from .modules.growth.growth_setup import attach

            return attach(store, auth, request.state.identity, out, seen=True)
        return out

    @app.put(
        "/api/v2/places/{place}",
        **api_v2(
            "Cards and pins",
            "savePlace",
            "Save a Dashboard, team page or Company page (its default cards become pins); a team page's audience sets its group's Read",
            "Place",
        ),
    )
    def place_save(request: Request, place: str, body: PlaceSave):
        """Save a Dashboard, team page or Company page (its default cards become real pins) and, for a team page, who
        sees it."""

        def work(c):
            ctx = context(c, request)
            return place_view(ctx, save_place(ctx, place, body.audience))

        return mutate(request, body, work)

    @app.post(
        "/api/v2/places/{place}/order",
        **api_v2("Cards and pins", "orderPlace", "Put every pin at a place in this order", "Place"),
    )
    def place_order(request: Request, place: str, body: PlaceOrder):
        """Put every pin at the place in this order."""

        def work(c):
            ctx = context(c, request)
            kind, ident = require_manage(ctx, place)
            ensure(ctx, kind, ident)
            reorder(ctx, place, body.ids)
            return place_view(ctx, place)

        return mutate(request, body, work)

    @app.post(
        "/api/v2/pins",
        **api_v2(
            "Cards and pins",
            "addPin",
            "Pin page:<file id> or card:<id> at a place: a bot its own, to its sidebar or task; any person who may read a task there, without widening page access; a person who arranges the Dashboard or a team page there",
            "Place",
        ),
    )
    def pin_add(request: Request, body: PinAdd):
        """Pin a page or a card at a place (the pinning rule: module docstring)."""

        def work(c):
            ctx = context(c, request)
            pid = add_pin(ctx, body.place, body.item, body.size, body.position)
            return {"id": pid, **place_view(ctx, body.place)}

        return mutate(request, body, work)

    @app.patch("/api/v2/pins/{pid}", **api_v2("Cards and pins", "updatePin", "Resize or move a pin", "Place"))
    def pin_edit(request: Request, pid: str, body: PinEdit):
        def work(c):
            ctx = context(c, request)
            edit_pin(ctx, pid, body.size, body.position)
            return place_view(ctx, c.execute("SELECT place FROM pins WHERE id=?", (pid,)).fetchone()[0])

        return mutate(request, body, work)

    @app.delete(
        "/api/v2/pins/{pid}",
        **api_v2(
            "Cards and pins",
            "removePin",
            "Unpin; on a task, whoever pinned it, its owner or requester, or the org owner; a card pinned nowhere else goes with it",
        ),
    )
    def pin_remove(request: Request, pid: str):
        """Unpin. A card pinned nowhere else goes with its pin."""

        def work(c):
            return remove_pin(context(c, request), pid)

        return mutate(request, M.Empty(), work)

    @app.get(
        "/api/v2/cards",
        **api_v2(
            "Cards and pins",
            "listCards",
            "Cards the caller made or sees pinned, with their data; `ids` reads up to 50",
            "CardList",
        ),
    )
    def cards_list(request: Request, ids: str = "", limit: int = 50, cursor: str = ""):
        """Cards the caller made or sees pinned, newest first, each with what it shows them. `ids` reads up to 50."""
        with store.read_transaction() as c:
            ctx = context(c, request)
            if ids:
                wanted = [i for i in dict.fromkeys(ids.split(",")) if i][:IDS_MAX]
                rows = [r for r in (card_row(c, i) for i in wanted) if r and card_readable(ctx, r)]
                return {"cards": [card_view(ctx, r) for r in rows], "next": None}
            limit = max(1, min(limit, LIST_MAX))
            out, last = [], None
            sql, args = "SELECT * FROM cards", []
            if cursor:
                sql += " WHERE (created_at<? OR created_at=? AND id<?)"
                at, _, cid = cursor.partition("|")
                args += [at, at, cid]
            for row in c.execute(sql + " ORDER BY created_at DESC, id DESC", args):
                row = dict(row)
                if card_readable(ctx, row):
                    if len(out) == limit:
                        return {"cards": out, "next": f"{last['created_at']}|{last['id']}"}
                    out.append(card_view(ctx, row))
                    last = row
            return {"cards": out, "next": None}

    @app.get(
        "/api/v2/cards/choices",
        **api_v2(
            "Cards and pins",
            "getCardChoices",
            "Card templates and their settings, the teams, the KPIs and pages the caller may pick, the Growth page's metrics and channels; `place=growth` adds its templates",
        ),
    )
    def cards_choices(request: Request, team: str = "", place: str = ""):
        """The card templates and their settings, the teams, and the KPIs and pages the caller may pick. `place`
        (growth, or person:me) adds that place's own templates."""
        with store.read_transaction() as c:
            return choices(context(c, request), team, place)

    @app.post(
        "/api/v2/cards", **api_v2("Cards and pins", "addCard", "A built-in card, pinned at `place` in the same write")
    )
    def card_add(request: Request, body: CardAdd):
        """A new card; with `place` it is pinned there in the same write (who may arrange the place)."""

        def work(c):
            ctx = context(c, request)
            if body.place:
                kind, ident = require_manage(ctx, body.place)
                homed_elsewhere(body.template, kind)
                ensure(ctx, kind, ident)
            elif not ctx.person and ctx.who.role != "bot":
                raise Problem("forbidden", "A person or a bot makes cards", 403)
            private = bool(body.place) and parse(ctx, body.place)[0] == "person"
            cid = make_card(ctx, body.template, body.title, body.settings, private)
            out = {"card": card_view(ctx, card_row(c, cid))}
            if body.place:
                out["pin"] = add_pin(ctx, body.place, "card:" + cid, body.size, body.position)
            return out

        return mutate(request, body, work)

    @app.patch("/api/v2/cards/{cid}", **api_v2("Cards and pins", "updateCard", "Change a card's heading or settings"))
    def card_edit(request: Request, cid: str, body: CardEdit):
        def work(c):
            return {"card": edit_card(context(c, request), cid, body.title, body.settings)}

        return mutate(request, body, work)

    @app.delete("/api/v2/cards/{cid}", **api_v2("Cards and pins", "removeCard", "Remove a card and every pin of it"))
    def card_remove(request: Request, cid: str):
        """Remove a card and every pin of it."""

        def work(c):
            return remove_card(context(c, request), cid)

        return mutate(request, M.Empty(), work)
