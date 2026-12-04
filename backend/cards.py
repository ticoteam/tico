"""Built-in cards and an agent's sidebar pins (docs/overview.md).

A card is one of Tico's own templates (TEMPLATES) with checked settings, never a query. Its numbers are worked out
when it is read, for the reader, from what the reader may already see: the same card shows each person their own
Needs you and only the tasks they could open. A card the reader may see nothing of reads as `hidden`.

A pin puts a page (`page:<file id>`) or a card (`card:<id>`) on an agent's sidebar, the one place: `bot:<slug>`. Its
rows follow the page and card widgets saved with the sidebar (backend/bot_task_tabs.py), which keeps their order. The
bot and the people who manage it arrange it; whoever may read the bot reads it.

Pinning never widens who may read a page: each page on a sidebar is still read with its reader's own rights, and one
they may not read leaves no trace. A bot pins only its own pages and cards. Every pin and unpin of a page is in the
file's activity. Pins at places retired since (the Dashboard, team, task, Growth and Company pages) stay in the
database but are no place: nothing reads them as one.
"""

import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import Request
from pydantic import Field

from . import api_routing
from . import groups as G
from . import models as M
from . import people as P
from . import read_cache
from .store import H, Problem, encode
from .api_contract import api_v2
from .deps import Injected, of as deps_of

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
    # The reader's own Needs you list, its first five (the team card is needs_you).
    "needs_attention": {"name": "Needs you", "fields": {}},
    "unread_threads": {"name": "Unread threads", "fields": {"count": (1, 10, 5)}},
    "my_tasks": {"name": "My tasks", "fields": {"count": (1, 10, 5)}},
    "updates": {"name": "Updates", "fields": {"count": (1, 10, 5)}},
}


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


class PlaceOrder(M.Contract):
    ids: list[str] = Field(max_length=PLACE_MAX)


def bad(message):
    return Problem("validation", message, 422)


def ago(**kw):
    return (datetime.now(timezone.utc) - timedelta(**kw)).strftime("%Y-%m-%dT%H:%M:%S")


def monday(at=None):
    at = at or datetime.now(timezone.utc)
    return (at - timedelta(days=at.weekday())).strftime("%Y-%m-%d")


class Ctx:
    """One reader's request: the org chart and what they may read, each worked out once however many cards ask."""

    def __init__(self, c, auth, who, settings=None, task_view=None, pages=None):
        self.c, self.auth, self.who, self.settings, self.task_view = c, auth, who, settings, task_view
        self.pages = pages  # backend/pages.py Pages: a pinned page's full read (status line, src)
        self._memo = {}

    def memo(self, key, make):
        if key not in self._memo:
            self._memo[key] = make()
        return self._memo[key]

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

    def led(self):
        return self.memo("led", lambda: G.led_groups(self.c, self.who.actor, self.roster) if self.person else set())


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
        else:
            low, high, default = kind
            value = default if value is None else value
            if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
                raise bad(f"{key.capitalize()} is a number from {low} to {high}")
        out[key] = value
    return out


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


def latest_pages(ctx, s):
    return {"pages": pages_for(ctx, s["team"], s["count"])}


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
        if item[:5] in ids:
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


def pin_view(ctx, pin, files_cache):
    """A pin as its reader gets it, or None when it shows them nothing: a page they may not read leaves no trace."""
    from . import files as F

    out = {k: pin.get(k) for k in ("id", "item", "position", "size", "made_by")}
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


def place_view(ctx, place, timings=None):
    from . import bot_task_tabs as T

    started = time.perf_counter()
    bot = require_view(ctx, place)
    place = "bot:" + bot
    pins = pins_at(ctx.c, place)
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
        shown.append(view)
        costs[name] = costs.get(name, 0) + ms
    if timings is not None:
        timings.update(prep=prep, cards=total, kinds=costs)
    # A position on an agent's sidebar counts its built-in sections too, and only what its reader may know is there
    # (bot_task_tabs.spot), as moving a pin there does: a pin moved to the position it is listed at stays put.
    spots = {w["id"]: at for at, w in enumerate(T.known(ctx, T.saved_widgets(ctx, bot)))}
    for at, view in enumerate(shown):
        view["position"] = spots.get(view["item"], at)
    return {"place": place, "kind": "bot", "saved": True, "can_edit": may_manage(ctx, bot), "pins": shown}


# ---- writes


def make_card(ctx, template, title, settings):
    # A card of a retired template is nobody's (card_readable) and so is no one's to remove: it takes no room.
    live = ctx.c.execute(
        "SELECT count(*) FROM cards WHERE template IN (SELECT value FROM json_each(?))", (json.dumps(list(TEMPLATES)),)
    )
    if live.fetchone()[0] >= CARDS_MAX:
        raise Problem("too_many", f"This team keeps {CARDS_MAX} cards: remove some first", 409)
    settings = clean_settings(ctx, template, settings)
    cid, now = H.new_id(), H.now()
    ctx.c.execute(
        "INSERT INTO cards(id,template,settings,title,made_by_id,created_at,updated_at,updated_by_id) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (cid, template, json.dumps(settings), (title or "").strip(), ctx.who.actor, now, now, ctx.who.actor),
    )
    H.event(ctx.c, ctx.who.actor, "card.added", cid, {"template": template})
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


def check_item(ctx, item):
    """The pinning rule (module docstring) for one item on a sidebar: one the pinner may read, a bot's its own."""
    from . import files as F

    what, _, ident = str(item or "").partition(":")
    who = ctx.who
    if what == "card":
        row = card_row(ctx.c, ident)
        if not row:
            raise Problem("not_found", "No such card", 404)
        if who.role == "bot" and row["made_by_id"] != who.actor:
            raise Problem("forbidden", "A bot pins only cards it made", 403)
        if not card_readable(ctx, row):
            raise Problem("not_found", "No such card", 404)
        return
    if what != "page":
        raise bad("An item is page:<file id> or card:<id>")
    row = page_row(ctx.c, ident)
    if not row or not F.file_visible(ctx.c, ctx.auth, who, row, ctx.memo("file_cache", dict)):
        raise Problem("not_found", "No such page", 404)
    if who.role == "bot" and row["bot_id"] != H.actor_id(who.actor):
        raise Problem("forbidden", "A bot pins only its own pages; a person pins another bot's", 403)


def drop_pin(ctx, pin):
    """Take a pin out of the table: a sidebar's widget gone, or a pin at a retired place its card or page leaves."""
    ctx.c.execute("DELETE FROM pins WHERE id=?", (pin["id"],))
    if pin["item"].startswith("page:"):
        file_activity(ctx.c, pin["item"][5:], ctx.who.actor, "unpinned", pin["place"])
    elif pin["item"].startswith("card:"):
        on_sidebar = "SELECT 1 FROM pins WHERE item=? AND place LIKE 'bot:%'"
        if not ctx.c.execute(on_sidebar, (pin["item"],)).fetchone():  # on no sidebar: a retired pin keeps no card
            ctx.c.execute("DELETE FROM pins WHERE item=?", (pin["item"],))
            ctx.c.execute("DELETE FROM cards WHERE id=?", (pin["item"][5:],))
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
            check_item(ctx, item)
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


def card_bots(ctx, row):
    """The agents whose sidebars hold the card; a pin at a retired place counts for none."""
    out = []
    for (place,) in ctx.c.execute("SELECT place FROM pins WHERE item=?", ("card:" + row["id"],)):
        try:
            out.append(parse(ctx, place))
        except Problem:
            continue
    return out


def may_edit_card(ctx, row):
    """Whoever may arrange every sidebar it is on; its maker when it is on none."""
    bots = card_bots(ctx, row)
    if not bots:
        return row["made_by_id"] == ctx.who.actor
    return all(may_view(ctx, bot) and may_manage(ctx, bot) for bot in bots)


def personal_card(ctx, cid):
    """Whether the card is pinned to a person's own page from before a person's page was no place. That page was its
    person's alone, so a write to its card names nothing in the company's event log (log)."""
    return bool(ctx.c.execute("SELECT 1 FROM pins WHERE item=? AND place LIKE 'person:%'", ("card:" + cid,)).fetchone())


def log(ctx, action, target, detail, private=False):
    """The event a write leaves: with `private`, no card, template or fields, since the event log is the company's (the
    owner reads it whole, `tico sql` included)."""
    if private:
        H.event(ctx.c, ctx.who.actor, action, "", {})
    else:
        H.event(ctx.c, ctx.who.actor, action, target, detail)


def card_or_404(ctx, cid):
    row = card_row(ctx.c, cid)
    if not row or not card_readable(ctx, row):
        raise Problem("not_found", "No such card", 404)
    return row


def card_readable(ctx, row):
    """A card is known to whoever made it or reads a sidebar it is on. A card of a retired template is known to
    nobody."""
    if row["template"] not in TEMPLATES:
        return False
    return row["made_by_id"] == ctx.who.actor or any(may_view(ctx, bot) for bot in card_bots(ctx, row))


def edit_card(ctx, cid, title=None, settings=None):
    from . import events

    row = card_or_404(ctx, cid)
    if not may_edit_card(ctx, row):
        raise Problem("forbidden", "Whoever arranges the sidebars it is on changes a card", 403)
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
            personal_card(ctx, cid),
        )
        for bot in card_bots(ctx, row):  # an agent's open page draws it again
            events.sidebar_moved(ctx.c, bot)
    return card_view(ctx, card_row(ctx.c, cid))


def remove_card(ctx, cid):
    from . import bot_task_tabs as T

    row = card_or_404(ctx, cid)
    if not may_edit_card(ctx, row):
        raise Problem("forbidden", "Whoever arranges the sidebars it is on removes a card", 403)
    private = personal_card(ctx, cid)
    for pin in [dict(r) for r in ctx.c.execute("SELECT * FROM pins WHERE item=?", ("card:" + cid,))]:
        try:
            bot = parse(ctx, pin["place"])
        except Problem:
            drop_pin(ctx, pin)  # a pin at a retired place goes with its card
            continue
        T.remove_widget(ctx, bot, pin["item"])
    ctx.c.execute("DELETE FROM cards WHERE id=?", (cid,))
    log(ctx, "card.removed", cid, {"template": row["template"]}, private)
    return {"removed": cid}


def choices(ctx, team=""):
    """What the card and pin forms offer the reader: templates, teams, and the KPIs, pages, pipelines and agents they
    may pick."""
    from . import goal_routes, teammate_access

    hidden = goal_routes._hidden_owners(ctx.c, ctx.auth, ctx.who)
    kpis = [
        {"id": r["id"], "name": r["name"]}
        for r in ctx.c.execute("SELECT id, name, owner_id FROM kpis WHERE archived_at IS NULL ORDER BY name LIMIT 500")
        if r["owner_id"] not in hidden
    ]
    return {
        "templates": [{"id": k, "name": v["name"], "fields": list(v["fields"])} for k, v in TEMPLATES.items()],
        "teams": teammate_access.group_rows(ctx.c, ctx.who, ctx.groups, ctx.auth),
        "kpis": kpis,
        "pages": pages_for(ctx, team if team in ctx.groups else "", LIST_MAX),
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


@dataclass(frozen=True)
class Services:
    task_view: Callable[..., Any]


def wire(app: Any, task_view: Callable[..., Any]) -> None:
    """Where the old install stood: the task reader a card's context reads, on `app.state.cards_services`."""
    app.state.cards_services = Services(task_view=task_view)


def _services(request: Request) -> Services:
    return request.app.state.cards_services


router = api_routing.router()


def _context(c, request):
    services = deps_of(request)
    auth, settings = services.auth, services.settings
    task_view = _services(request).task_view
    who = request.state.identity
    auth.domain(who)
    return Ctx(c, auth, who, settings, task_view, getattr(request.app.state, "pages", None))


@router.get(
    "/api/v2/places/{place}",
    **api_v2(
        "Cards and pins",
        "getPlace",
        "An agent's sidebar pins in order (bot:<slug>), each card with what it shows the caller; unreadable pages "
        "are left out",
        "Place",
    ),
)
def place_show(request: Request, deps: Injected, place: str):
    """An agent's sidebar pins in order, each card with what it shows the caller; pages the caller may not read are
    left out."""
    timings = {}
    with deps.store.read_transaction() as c:
        out = place_view(_context(c, request), place, timings)
    request.state.server_timing = place_timing(timings)
    return out


@router.post(
    "/api/v2/places/{place}/order",
    **api_v2("Cards and pins", "orderPlace", "Put every pin on an agent's sidebar in this order", "Place"),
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
        "Cards and pins",
        "addPin",
        "Pin page:<file id> or card:<id> to an agent's sidebar (bot:<slug>): a bot its own, a person who manages the "
        "bot any they may read. Pinning never widens who may read a page",
        "Place",
    ),
)
def pin_add(request: Request, deps: Injected, body: PinAdd):
    """Pin a page or a card to an agent's sidebar (the pinning rule: module docstring)."""

    def work(c):
        ctx = _context(c, request)
        pid = add_pin(ctx, body.place, body.item, body.size, body.position)
        return {"id": pid, **place_view(ctx, body.place)}

    return deps.mutate(request, body, work)


@router.patch("/api/v2/pins/{pid}", **api_v2("Cards and pins", "updatePin", "Resize or move a pin", "Place"))
def pin_edit(request: Request, deps: Injected, pid: str, body: PinEdit):
    def work(c):
        ctx = _context(c, request)
        edit_pin(ctx, pid, body.size, body.position)
        return place_view(ctx, c.execute("SELECT place FROM pins WHERE id=?", (pid,)).fetchone()[0])

    return deps.mutate(request, body, work)


@router.delete(
    "/api/v2/pins/{pid}",
    **api_v2("Cards and pins", "removePin", "Unpin from an agent's sidebar; a card pinned nowhere else goes with it"),
)
def pin_remove(request: Request, deps: Injected, pid: str):
    """Unpin. A card pinned nowhere else goes with its pin."""

    def work(c):
        return remove_pin(_context(c, request), pid)

    return deps.mutate(request, M.Empty(), work)


@router.get(
    "/api/v2/cards",
    **api_v2(
        "Cards and pins",
        "listCards",
        "Cards the caller made or sees pinned, with their data; `ids` reads up to 50",
        "CardList",
    ),
)
def cards_list(request: Request, deps: Injected, ids: str = "", limit: int = 50, cursor: str = ""):
    """Cards the caller made or sees pinned, newest first, each with what it shows them. `ids` reads up to 50."""
    with deps.store.read_transaction() as c:
        ctx = _context(c, request)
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


@router.get(
    "/api/v2/cards/choices",
    **api_v2(
        "Cards and pins",
        "getCardChoices",
        "Card templates and their settings, the teams, and the KPIs, pages, pipelines and agents the caller may pick",
    ),
)
def cards_choices(request: Request, deps: Injected, team: str = ""):
    """The card templates and their settings, the teams, and the KPIs and pages the caller may pick."""
    with deps.store.read_transaction() as c:
        return choices(_context(c, request), team)


@router.post(
    "/api/v2/cards",
    **api_v2("Cards and pins", "addCard", "A built-in card, pinned to an agent's sidebar (`place`) in the same write"),
)
def card_add(request: Request, deps: Injected, body: CardAdd):
    """A new card; with `place` it is pinned to that sidebar in the same write (who may arrange it)."""

    def work(c):
        ctx = _context(c, request)
        if body.place:
            require_manage(ctx, body.place)
        elif not ctx.person and ctx.who.role != "bot":
            raise Problem("forbidden", "A person or a bot makes cards", 403)
        cid = make_card(ctx, body.template, body.title, body.settings)
        out = {"card": card_view(ctx, card_row(c, cid))}
        if body.place:
            out["pin"] = add_pin(ctx, body.place, "card:" + cid, body.size, body.position)
        return out

    return deps.mutate(request, body, work)


@router.patch("/api/v2/cards/{cid}", **api_v2("Cards and pins", "updateCard", "Change a card's heading or settings"))
def card_edit(request: Request, deps: Injected, cid: str, body: CardEdit):
    def work(c):
        return {"card": edit_card(_context(c, request), cid, body.title, body.settings)}

    return deps.mutate(request, body, work)


@router.delete("/api/v2/cards/{cid}", **api_v2("Cards and pins", "removeCard", "Remove a card and every pin of it"))
def card_remove(request: Request, deps: Injected, cid: str):
    """Remove a card and every pin of it."""

    def work(c):
        return remove_card(_context(c, request), cid)

    return deps.mutate(request, M.Empty(), work)
