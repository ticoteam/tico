"""The Growth page's numbers: one read that tells the story of growth, for anyone signed in.

`GET /api/v2/growth/numbers?months=12&month=YYYY-MM` (1 to 24, default 12; `month`, the last month read, default the
newest with numbers):
- `months`: the newest N months with cohort rows, oldest first.
- `series`: one per month, every channel together (growth.economics' total, with revenue and margin from
  growth.aggregate over the same rows). A figure not recorded is null, never 0.
- `channels`: each live channel in its sort order with the months it has cohort rows for, then Unknown when it has any.
  Each month carries the channel's own figures, revenue and margin included.
- `kpis`: the KPI tree by growth role, each with its last 24 readings as the sparkline plots them (one value per period,
  partials left out, oldest first). A KPI with no growth field is left out; `other` holds one with a stage or loop but
  no role.
- `markers`: when a marketing idea's test started (it moved into a Growth Experiments Running stage, or, never having
  been in Growth Experiments, took a `growth:running` or `idea:live` label) or the idea finished (done: `kept`, with its
  `result` tag when it has one; closed: `dropped`), newest first, at most 200 (backend/modules/growth/marketing_tasks.py). Each is one marker, so an
  idea started twice gives two. The window is the first month's start to now (the last twelve months when there are no
  cohorts).

The tasks, KPIs and channels are read as their own routes read them: a marker shows only a task the reader may see
(auth.task_sql, as task lists do). `may_edit` is who may record cohorts: an admin or a bot (growth.py's cohort rule).
`you_may` (what the caller may do per action) and `setup` (what is left to set up) as every Growth read
(backend/modules/growth/growth_setup.py). `line`: the picked month joined source to KPI, as the page draws it above its cards
(backend/modules/growth/growth_line.py); null with no channel.
"""

import re
from datetime import datetime, timezone

from fastapi import Request

from . import growth as G
from ... import api_routing
from . import growth_line as GL
from . import growth_setup as GS
from ... import hubdb as H
from ... import kpis as K
from . import marketing_tasks as MT
from ... import models as M
from ...brand import admin
from ...store import Problem
from ...api_contract import api_v2
from ...deps import Injected

MONTHS_DEFAULT, MONTHS_MIN, MONTHS_MAX = 12, 1, 24
MONTH_RE = re.compile(r"\d{4}-(0[1-9]|1[0-2])")
MARKERS_MAX = 200
KPI_KEYS = (
    "id",
    "name",
    "unit",
    "latest",
    "latest_at",
    "target",
    "goal_id",
    "parent_kpi_id",
    "growth_role",
    "stage",
    "loop_name",
    "loop_step",
)
SERIES_KEYS = (
    "spend",
    "bot_cost",
    "new_customers",
    "cac",
    "kept_d30",
    "kept_d90",
    "kept_d180",
    "expected_months",
    "ltv",
    "ltv_cac",
    "payback_months",
    "quality",
    "revenue_month",
    "margin_pct",
    "origins",  # each number's origin (backend/modules/growth/growth_sync.py origins_view); {} for every channel together
)


# A figure worked out from others is computed when any of them came from customer facts (growth.beside), else typed.
KEPT = ("kept_d30", "kept_d90", "kept_d180")
MADE_FROM = {
    "cac": ("new_customers",),
    "expected_months": KEPT,
    "ltv": KEPT,
    "ltv_cac": ("new_customers", *KEPT),
    "payback_months": ("new_customers",),
}


def origins(row):
    """{figure: computed or typed} for each figure a channel's month has."""
    given = row.get("computed_or_typed") or {}
    out = {}
    for key in SERIES_KEYS:
        if key == "quality" or row.get(key) is None:
            continue
        made = [given.get(k) for k in MADE_FROM.get(key, (key,))]
        out[key] = "computed" if "computed" in made else "typed"
    return out


def total_origins(rows):
    """Every channel together: computed or typed when every channel's figure is, else mixed."""
    found = {}
    for row in rows:
        for key, origin in origins(row).items():
            found.setdefault(key, set()).add(origin)
    return {key: origin.pop() if len(origin) == 1 else "mixed" for key, origin in found.items()}


def _month(row, month, origin=None):
    """A channel's or the total's figures for one month, and whether each is computed or typed."""
    return {
        "month": month,
        **{key: row.get(key) for key in SERIES_KEYS},
        "origin": origins(row) if origin is None else origin,
    }


def _window(c, months, until=None):
    """The newest `months` months with cohort rows or customer facts, oldest first; `until` (YYYY-MM) leaves out the months after it."""
    return sorted(G.cohort_months(c, until)[:months])


def _since(window):
    """Where the markers' window starts: the first month's first day, else the first day of the last twelve months."""
    if window:
        return window[0] + "-01T00:00:00"
    now = datetime.now(timezone.utc)
    index = now.year * 12 + now.month - 12
    return f"{index // 12:04d}-{index % 12 + 1:02d}-01T00:00:00"


def _money(c, month, conf):
    """Revenue and margin for one month, per channel and in total, over the rows growth.economics adds up."""
    groups = {}
    rows = G.cohorts(c, month=month, limit=G.COHORTS_MAX)
    for row in rows:
        groups.setdefault(row["channel"] or G.UNKNOWN, []).append(row)
    return {slug: G.aggregate(group, conf) for slug, group in groups.items()}, G.aggregate(rows, conf)


def _with_money(row, money):
    return {**row, "revenue_month": money["revenue_month"], "margin_pct": money["margin_pct"]}


def _channels(c, window, by_month):
    live = H._rows(
        c.execute(
            "SELECT slug, name, stage, owner_ref FROM growth_channels WHERE retired_at IS NULL "
            "ORDER BY sort, name COLLATE NOCASE"
        )
    )

    def series(slug):
        return [_month(by_month[m][slug], m) for m in window if slug in by_month[m]]

    out = [{**channel, "series": series(channel["slug"])} for channel in live]
    if any(G.UNKNOWN in by_month[m] for m in window):
        out.append(
            {"slug": G.UNKNOWN, "name": "Unknown", "stage": None, "owner_ref": None, "series": series(G.UNKNOWN)}
        )
    return out


def _points(readings):
    """A KPI's series as kpis.spark plots it: one value per period (a later reading of a period replaces an earlier
    one), partial readings left out, oldest first, the last K.SPARK."""
    by_period = {}
    for r in readings:
        if r.get("quality") != "partial":
            by_period[r["period_end"]] = r
    return [{"at": period, "value": by_period[period]["value"]} for period in sorted(by_period)][-K.SPARK :]


def _kpis(c, hidden):
    tree = [
        k
        for k in G.kpis(c, hidden)["kpis"]
        if k["growth_role"] or k["stage"] or k["loop_name"] or k["loop_step"] is not None
    ]
    readings = K.effective_many(c, [k["id"] for k in tree])
    views = [{**{key: k[key] for key in KPI_KEYS}, "series": _points(readings.get(k["id"], []))} for k in tree]
    return {
        "north_star": next((v for v in views if v["growth_role"] == "north_star"), None),
        "inputs": [v for v in views if v["growth_role"] == "input"],
        "guardrails": [v for v in views if v["growth_role"] == "guardrail"],
        "other": [v for v in views if not v["growth_role"]],
    }


def _has_any(labels, values):
    """SQL: the JSON list of labels `labels` holds one of `values` (bound in order)."""
    return f"EXISTS (SELECT 1 FROM json_each({labels}) WHERE value IN ({','.join('?' * len(values))}))"


# A test starts when a label change takes an idea from none of the running labels to one of them. Adding or swapping
# to the other running label while it runs is the same test.
STARTED_SQL = (
    _has_any("coalesce(e.new, '[]')", MT.STARTED) + " AND NOT " + _has_any("coalesce(e.old, '[]')", MT.STARTED)
)


# The idea's labels when a move was made: the last label change before it, else what the first one after it changed
# from, else the labels it has now (it never changed them).
LABELS_THEN = (
    "coalesce((SELECT l.new FROM history_events l WHERE l.subject_type='task' AND l.subject_id=e.subject_id "
    "AND l.kind='labels' AND l.rowid<e.rowid ORDER BY l.rowid DESC LIMIT 1), "
    "(SELECT l.old FROM history_events l WHERE l.subject_type='task' AND l.subject_id=e.subject_id "
    "AND l.kind='labels' AND l.rowid>e.rowid ORDER BY l.rowid LIMIT 1), "
    "(SELECT json_group_array(tg.key) FROM task_tags tt JOIN tags tg ON tg.id=tt.tag_id WHERE tt.task_id=e.subject_id))"
)


def _experiment_stages(c):
    """The stage ids of every Growth Experiments pipeline, retired ones too (history names them): all of them, and
    the Running ones."""
    every, running = [], []
    for sid, pid, preset in c.execute(
        "SELECT s.id, s.pipeline_id, p.preset FROM stages s JOIN pipelines p ON p.id=s.pipeline_id "
        "WHERE p.preset=? AND s.kind='work'",
        (MT.EXPERIMENTS,),
    ):
        every.append(sid)
        if MT.stage_key(preset, pid, sid) == MT.RUNNING:
            running.append(sid)
    return every, running


def _marks(n):
    return ",".join("?" * n)


def _markers(c, auth, who, since):
    visible = auth.task_sql(c, who)
    every, running = _experiment_stages(c)
    # A start is a label change onto a running label, or a move into a Growth Experiments Running stage from anywhere
    # else (or a task filed straight into it). A task that has been in Growth Experiments starts by its moves alone,
    # so one with both forms starts once: its pipeline stage wins over its label. A finish is a move that ended the task (into Done or Closed, by a
    # person, a bot or a close of the task above it) while it was an idea or from a Growth Experiments stage. A task
    # put back from the trash as it ended did not end again, nor start again.
    rows = H._rows(
        c.execute(
            "SELECT e.kind AS event, e.subject_id AS task_id, e.created_at, e.old, e.new, s.kind AS stage, t.title, "
            "t.goal_id FROM history_events e JOIN tasks t ON t.id=e.subject_id "
            "LEFT JOIN stages s ON e.kind='move' AND s.id=e.new "
            f"WHERE e.subject_type='task' AND e.created_at>=? AND ((e.kind='labels' AND {STARTED_SQL} "
            "AND NOT EXISTS (SELECT 1 FROM history_events m WHERE m.subject_type='task' "
            f"AND m.subject_id=e.subject_id AND m.kind='move' AND m.new IN ({_marks(len(every))}))) "
            "OR (e.kind='move' AND coalesce(json_extract(e.data, '$.move'), '')!='restored' AND ("
            f"(e.new IN ({_marks(len(running))}) AND coalesce(e.old, '') NOT IN ({_marks(len(running))})) "
            f"OR (s.kind IN ('done','closed') AND ({_has_any(LABELS_THEN, MT.LABELS)} "
            f"OR e.old IN ({_marks(len(every))})))))) "
            f"AND t.id IN (SELECT id FROM tasks WHERE {visible}) ORDER BY e.created_at DESC, e.rowid DESC LIMIT ?",
            [since, *MT.STARTED, *MT.STARTED, *every, *running, *running, *MT.LABELS, *every, MARKERS_MAX],
        )
    )
    tags, results = {}, {}
    ids = list(dict.fromkeys(r["task_id"] for r in rows))
    if ids:
        for task_id, key in c.execute(
            "SELECT tt.task_id, tg.key FROM task_tags tt JOIN tags tg ON tg.id=tt.tag_id "
            f"WHERE tt.task_id IN ({_marks(len(ids))}) AND (tg.key LIKE 'channel:%' OR tg.key IN ({_marks(len(MT.RESULTS))})) "
            "ORDER BY tg.key",
            [*ids, *MT.RESULTS],
        ):
            if key in MT.RESULTS:
                results[task_id] = key[len("result:") :]
            else:
                tags.setdefault(task_id, []).append(key[len("channel:") :])
    out = []
    for r in rows:
        finished = r["stage"] in ("done", "closed")
        out.append(
            {
                "task_id": r["task_id"],
                "title": r["title"],
                "kind": "finished" if finished else "started",
                "outcome": ("kept" if r["stage"] == "done" else "dropped") if finished else None,
                # What its Results page found (result:failed, worked-once or watching), on a test that was kept.
                "result": results.get(r["task_id"]) if r["stage"] == "done" else None,
                "at": r["created_at"],
                "channels": tags.get(r["task_id"], []),
                "goal_id": r["goal_id"],
            }
        )
    return out


def numbers(c, auth, who, months, hidden, until=None, with_line=False):
    """The numbers for the newest `months` months with rows up to `until` (default: all of them); `with_line`: and the
    Growth line for `until` (else the newest month)."""
    window = _window(c, months, until)
    conf = G.settings(c)
    totals, by_month, total_origin = {}, {}, {}
    for m in window:
        econ = G.economics(c, m)
        per, total = _money(c, m, conf)
        totals[m] = _with_money(econ["total"], total)
        by_month[m] = {row["channel"]: _with_money(row, per[row["channel"]]) for row in econ["rows"]}
        total_origin[m] = total_origins(econ["rows"])
    out = {
        "months": window,
        "series": [_month(totals[m], m, total_origin[m]) for m in window],
        "channels": _channels(c, window, by_month),
        "kpis": _kpis(c, hidden),
        "markers": _markers(c, auth, who, _since(window)),
        "may_edit": who.role == "bot" or admin(auth, who),
    }
    if with_line:
        out["line"] = GL.line(c, until or (window[-1] if window else None), hidden)
    return out


router = api_routing.router()


@router.get(
    "/api/v2/growth/numbers",
    **api_v2(
        "KPIs",
        "getGrowthNumbers",
        "The Growth page's numbers: the newest months (1 to 24, default 12) up to `month` (YYYY-MM, default the newest "
        "with numbers), every channel's and the total's CAC, LTV and retention, revenue and margin per month (null "
        "where not recorded), the KPI tree with each KPI's last 24 readings, the marketing tests that started or "
        "finished, newest first, and `line`: that month joined source to KPI as the page draws it (null with no channel)",
        "GrowthNumbers",
    ),
)
def growth_numbers(request: Request, deps: Injected, months: int = MONTHS_DEFAULT, month: str | None = None):
    """The Growth page's numbers: the months, every channel's and the total's CAC, LTV, retention, revenue and
    margin, the KPI tree with its last readings, the marketing ideas whose test started or that finished, and the
    Growth line for the last month (backend/modules/growth/growth_line.py). `months`: the newest 1 to 24 months; `month`
    (YYYY-MM): the last month read, default the newest with numbers."""
    from ...goal_routes import _hidden_owners

    store = deps.store
    auth = deps.auth
    who = request.state.identity
    auth.domain(who)
    if not MONTHS_MIN <= months <= MONTHS_MAX:
        raise Problem("validation", "months is between 1 and 24", 422)
    if month is not None and not MONTH_RE.fullmatch(month):
        raise Problem("validation", "month is YYYY-MM", 422)
    with store.read() as c:
        out = numbers(c, auth, who, months, _hidden_owners(c, auth, who), until=month, with_line=True)
    return GS.attach(store, auth, who, out, seen=True)


@router.post("/api/v2/growth/line/used")
def growth_line_used(request: Request, body: M.GrowthLineUse, deps: Injected):
    """A person or bot opened a number's trace (`trace`) or selected a source (`source`) on the Growth line:
    counted once per day each, for the share of Growth's weekly viewers who use it."""
    auth = deps.auth
    mutate = deps.mutate
    who = request.state.identity

    def work(c):
        auth.domain(who)
        GL.used(c, who.actor, body.use)
        return {"ok": True}

    return mutate(request, body, work)
