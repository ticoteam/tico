"""Skill usage (Library › Skills, docs/skills.md): the daily rollup of `skill_usages` into `skill_usage_dailies`, the
90-day keep of the raw rows, and the reads behind the Skills page.

Raw rows arrive from the runner, the skills helper and typed `/name` messages (backend/skill_runtime.py,
backend/skill_devices.py). The rollup (scheduler FIXED, hourly) recomputes whole every day that a row created since its
last run touches, from the raw rows, so running it twice changes nothing; then it deletes raw rows older than 90 days.
A day that is partly pruned is never recomputed (its rollup was made while its rows were all there).

Reads count the days before the last rollup's day from the rollup and the rest from the raw rows, so a use shows at
once. Who used a skill is for admins: anyone else sees the totals and their own rows only. A use links to its task or thread only when
the caller may read that task or thread. Coverage says "unknown" where Tico has no data, never "unused": an install
is unused only when its target reports staging (a receipt), has had the install for 30 days, reports usage (a bot whose
harness reports every skill use, `skill_events`; a person's skills helper with reporting on), and shows no use in those
30 days.

Skills a bot used that the directory does not have are a daily count by name and bot only
(`unlisted_skill_usage_dailies`, written by backend/skill_runtime.py). Admins see them as `popular_elsewhere`; the rollup
deletes their days past 90; backend/skill_suggestions.py reads them, and the unused installs, for its suggestions.

Rows hold a skill, who, where and when. Nothing here reads or writes prompt text, arguments or file contents.
"""

from collections.abc import Collection, Mapping
from datetime import datetime, timedelta, timezone

from fastapi import Query, Request

from . import api_routing
from . import bot_settings as BS
from . import hubdb as H
from . import skill_catalog as SC
from . import skills as SK
from .harnesses import reports_skill_uses
from .store import Problem
from .api_contract import api_v2
from .deps import Injected

KEEP_DAYS = 90
WATERMARK_KEY = "skill_usage_rollup"  # registry_metadata: when the last rollup started
LATE = timedelta(hours=1)  # a row may commit a little after the time stamped on it
PRUNE_BATCH = 5_000
PRUNE_BATCHES = 20  # per run: a backlog drains over a few runs, never in one long transaction
WINDOWS = (7, 30)
TOP = 5
RECENT = 20
UNUSED_DAYS = 30
TRIGGERS = ("model", "person", "nested")
POPULAR = 10  # skills listed as popular outside the directory


def _stamp(at):
    return at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


def _day(at):
    return at.astimezone(timezone.utc).date().isoformat()


def _next_day(day):
    return (datetime.fromisoformat(day) + timedelta(days=1)).date().isoformat()


# ----------------------------------------------------------------------------- the rollup
def _watermark(c):
    row = c.execute("SELECT value FROM registry_metadata WHERE key=?", (WATERMARK_KEY,)).fetchone()
    return H.parse_ts(row[0]) if row else None


def roll_up_days(c, at):
    """Recompute the rollup for every day a raw row created since the last run touches (every day there is, the first
    time). Days at or before the 90-day cut are left alone. Returns the days recomputed."""
    since = _watermark(c)
    if since is None:
        rows = c.execute("SELECT DISTINCT substr(used_at, 1, 10) FROM skill_usages").fetchall()
    else:
        rows = c.execute(
            "SELECT DISTINCT substr(used_at, 1, 10) FROM skill_usages WHERE created_at >= ?", (_stamp(since - LATE),)
        ).fetchall()
    cut = _day(at - timedelta(days=KEEP_DAYS))
    days = sorted(r[0] for r in rows if r[0] and r[0] > cut)
    for day in days:
        c.execute("DELETE FROM skill_usage_dailies WHERE used_on=?", (day,))
        c.execute(
            "INSERT INTO skill_usage_dailies (used_on, skill_id, actor_type, actor_id, trigger, uses_count) "
            "SELECT ?, skill_id, actor_type, actor_id, trigger, COUNT(*) FROM skill_usages "
            "WHERE used_at >= ? AND used_at < ? GROUP BY skill_id, actor_type, actor_id, trigger",
            (day, day, _next_day(day)),
        )
    c.execute(
        "INSERT INTO registry_metadata(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (WATERMARK_KEY, _stamp(at)),
    )
    return days


def prune(store, at):
    """Delete raw rows older than 90 days, in short transactions. Returns how many went."""
    cut = _stamp(at - timedelta(days=KEEP_DAYS))
    gone = 0
    for _ in range(PRUNE_BATCHES):
        with store.transaction() as c:
            n = c.execute(
                "DELETE FROM skill_usages WHERE id IN (SELECT id FROM skill_usages WHERE used_at < ? LIMIT ?)",
                (cut, PRUNE_BATCH),
            ).rowcount
        gone += n
        if n < PRUNE_BATCH:
            break
    return gone


def prune_unlisted(c, at):
    """Delete the daily counts of skills outside the directory past 90 days. Returns how many days' rows went."""
    return c.execute(
        "DELETE FROM unlisted_skill_usage_dailies WHERE used_on <= ?", (_day(at - timedelta(days=KEEP_DAYS)),)
    ).rowcount


def run(store, at=None):
    """One rollup: recompute the touched days, then prune. {days, pruned, unlisted_pruned}."""
    at = at or datetime.now(timezone.utc)
    with store.transaction() as c:
        days = roll_up_days(c, at)
        unlisted = prune_unlisted(c, at)
    return {"days": len(days), "pruned": prune(store, at), "unlisted_pruned": unlisted}


# ----------------------------------------------------------------------------- reads
def _caller(c, auth, who):
    """(admin, (type, id)) of the caller."""
    return SK._admin(auth, who), SK._actor(c, who)


def _bounds(at, days):
    """(the first day counted, the last day counted: today)."""
    today = at.astimezone(timezone.utc).date()
    return (today - timedelta(days=days - 1)).isoformat(), today.isoformat()


def _uses_sql(c, days, at, skill_id=None):
    """A subquery of uses in the window, (skill_id, actor_type, actor_id, trigger, n, at), and its arguments, for one
    skill or all: the rollup's days before the day of its last run, and the raw rows from that day on. A day before
    the last run was recomputed whole from the rows it had then, so nothing is counted twice or missed (a late row
    waits for the next run)."""
    first = _bounds(at, days)[0]
    since = _watermark(c)
    split = max(first, _day(since)) if since else first
    one = " AND skill_id=?" if skill_id else ""
    sql = (
        "SELECT skill_id, actor_type, actor_id, trigger, uses_count AS n, used_on AS at FROM skill_usage_dailies "
        f"WHERE used_on >= ? AND used_on < ?{one} "
        "UNION ALL SELECT skill_id, actor_type, actor_id, trigger, 1 AS n, used_at AS at FROM skill_usages "
        f"WHERE used_at >= ?{one}"
    )
    return sql, [first, split, *([skill_id] if skill_id else []), split, *([skill_id] if skill_id else [])]


def _names(c, actors):
    """{(type, id): name} for these actors: a bot's display name, a person's name."""
    bots = sorted({i for t, i in actors if t == "Bot"})
    people = sorted({i for t, i in actors if t == "Human"})
    out = {}
    for start in range(0, len(bots), 500):
        part = bots[start : start + 500]
        for r in c.execute(f"SELECT id, slug, display_name FROM bots WHERE id IN ({','.join('?' * len(part))})", part):
            out[("Bot", r["id"])] = r["display_name"] or r["slug"] or r["id"]
    for start in range(0, len(people), 500):
        part = people[start : start + 500]
        for r in c.execute(f"SELECT id, name FROM humans WHERE id IN ({','.join('?' * len(part))})", part):
            out[("Human", r["id"])] = r["name"] or r["id"]
    return out


def _actor_view(names, typ, ident):
    return {"type": typ, "id": ident, "name": names.get((typ, ident), ident)}


def _days(value):
    if value not in WINDOWS:
        raise Problem("validation", "days is 7 or 30", 422)
    return value


def overview(c, auth, who, days, at=None, shipped=(), ships=None):
    """Per skill in the directory: uses by trigger, distinct people and bots, last used, the top actors (admins; anyone
    else sees only themselves there). Then each skill Tico ships (`shipped`, names) that the directory does not have:
    the daily counts of the bots whose role ships it (`ships`, {bot id: names}), the only record of those uses (no
    trigger, no people, no one named). A directory skill Tico also ships keeps those bots' last use from before the
    directory had it; Tico's own (its library's, `from_tico`) also adds their uses (runner calls: trigger model), each
    bot counted once."""
    at = at or datetime.now(timezone.utc)
    admin, me = _caller(c, auth, who)
    sub, args = _uses_sql(c, days, at)
    out = {}

    def entry(skill_id):
        return out.setdefault(
            skill_id,
            {
                "uses": 0,
                "by_trigger": dict.fromkeys(TRIGGERS, 0),
                "people": 0,
                "bots": 0,
                "last_used_at": None,
                "top": [],
            },
        )

    for r in c.execute(f"SELECT skill_id, trigger, SUM(n) AS uses FROM ({sub}) GROUP BY skill_id, trigger", args):
        e = entry(r["skill_id"])
        e["uses"] += r["uses"]
        e["by_trigger"][r["trigger"]] = e["by_trigger"].get(r["trigger"], 0) + r["uses"]
    for r in c.execute(
        f"SELECT skill_id, actor_type, COUNT(DISTINCT actor_id) AS n FROM ({sub}) GROUP BY skill_id, actor_type", args
    ):
        entry(r["skill_id"])["people" if r["actor_type"] == "Human" else "bots"] = r["n"]
    mine = "" if admin else " WHERE actor_type=? AND actor_id=?"
    top_args = args + ([] if admin else list(me))
    tops = c.execute(
        f"SELECT skill_id, actor_type, actor_id, SUM(n) AS uses FROM ({sub}){mine} "
        "GROUP BY skill_id, actor_type, actor_id ORDER BY skill_id, uses DESC, actor_id",
        top_args,
    ).fetchall()
    picked = {}
    for r in tops:
        rows = picked.setdefault(r["skill_id"], [])
        if len(rows) < TOP:
            rows.append(r)
    names = _names(c, {(r["actor_type"], r["actor_id"]) for rows in picked.values() for r in rows})
    for skill_id, rows in picked.items():
        entry(skill_id)["top"] = [
            {**_actor_view(names, r["actor_type"], r["actor_id"]), "uses": r["uses"]} for r in rows
        ]
    # Last used, whatever the window: the raw rows' newest, else the rollup's newest day (older than 90 days).
    for r in c.execute("SELECT skill_id, MAX(used_at) AS at FROM skill_usages GROUP BY skill_id"):
        entry(r["skill_id"])["last_used_at"] = r["at"]
    for r in c.execute("SELECT skill_id, MAX(used_on) AS at FROM skill_usage_dailies GROUP BY skill_id"):
        e = entry(r["skill_id"])
        e["last_used_at"] = e["last_used_at"] or r["at"]
    skills = c.execute(
        "SELECT s.id, s.name, " + SK._FROM_TICO + " AS from_tico FROM skills s "
        "LEFT JOIN skill_versions v ON v.id = s.latest_version_id WHERE s.deleted_at IS NULL ORDER BY s.name"
    ).fetchall()
    ships = ships or {}
    counted = shipped_usage(c, at, days, shipped, ships)
    both = [s for s in skills if s["name"] in counted]
    if both:
        # Uses before the directory had it are daily counts; since, they are rows: two records, never one use twice.
        before = _shipped_by_name(c, at, days, ships)
        bots = {}
        for r in c.execute(
            f"SELECT skill_id, actor_id FROM ({sub}) WHERE actor_type='Bot' GROUP BY skill_id, actor_id", args
        ):
            bots.setdefault(r["skill_id"], set()).add(r["actor_id"])
        for s in both:
            e, old = entry(s["id"]), before.get(s["name"])
            e["last_used_at"] = _later(e["last_used_at"], counted[s["name"]]["last_used_at"])
            if old and old["uses"] and s["from_tico"]:  # the company's own skill of the name is another skill
                e["uses"] += old["uses"]
                e["by_trigger"]["model"] += old["uses"]
                e["bots"] += len(old["bots"] - bots.get(s["id"], set()))
    listed = {s["name"] for s in skills}
    return {
        "days": days,
        "admin": admin,
        "skills": [{"name": s["name"], **entry(s["id"])} for s in skills]
        + [{"name": name, **counted[name]} for name in sorted(counted) if name not in listed],
        "popular_elsewhere": popular_elsewhere(c, at, exclude=ships) if admin else None,
    }


def _later(a, b):
    """The later of two stamps (a day or a time), either of which may be None."""
    return max(filter(None, (a, b)), default=None)


def _shipped_daily(c, first, ships, name=None):
    """[{name, bot_id, uses, days, last}] of the daily counts by name and bot that are uses of a skill Tico ships: by a
    bot whose role ships that name (`ships`, {bot id: names}). Another bot's skill of the same name is its own.
    `uses` and `days` count from `first`, `last` is the newest day on record."""
    where, args = ("WHERE name=? ", [name]) if name else ("", [])
    rows = c.execute(
        "SELECT name, bot_id, SUM(CASE WHEN used_on >= ? THEN uses_count ELSE 0 END) AS uses, "
        "SUM(CASE WHEN used_on >= ? THEN 1 ELSE 0 END) AS days, MAX(used_on) AS last "
        f"FROM unlisted_skill_usage_dailies {where}GROUP BY name, bot_id",
        [first, first, *args],
    ).fetchall()
    return [r for r in rows if r["name"] in ships.get(r["bot_id"], ())]


def _shipped_by_name(c, at, days, ships, name=None):
    """{name: {uses, bots (the ids that used it in the window), last_used_at}} from the daily counts (`_shipped_daily`)."""
    out = {}
    for r in _shipped_daily(c, _bounds(at, days)[0], ships, name):
        e = out.setdefault(r["name"], {"uses": 0, "bots": set(), "last_used_at": None})
        e["uses"] += r["uses"] or 0
        if r["days"]:
            e["bots"].add(r["bot_id"])
        e["last_used_at"] = _later(e["last_used_at"], r["last"])
    return out


def shipped_usage(c, at, days, names, ships: Mapping[str, Collection[str]]):
    """{name: {uses, bots, last_used_at, ...}} for skills Tico ships, from the daily counts by name and bot
    (`unlisted_skill_usage_dailies`, 90 days) of the bots whose role ships each (`ships`): bots' uses only, by day, with
    no trigger. People's uses of them are not reported, so `people` and `by_trigger` are None (unknown), never 0."""
    wanted = set(names)
    if not wanted:
        return {}
    return {
        name: {
            "uses": e["uses"],
            "by_trigger": None,
            "people": None,
            "bots": len(e["bots"]),
            "last_used_at": e["last_used_at"],
            "top": [],
        }
        for name, e in _shipped_by_name(c, at, days, ships).items()
        if name in wanted
    }


def unlisted_usage(c, at, days=UNUSED_DAYS, exclude: Mapping[str, Collection[str]] | None = None):
    """[{name, uses, bots: [(bot id, uses)]}] of the skills bots used in the last `days` that the directory does not
    have (a deleted skill counts as not there), leaving out each bot's uses of the names in `exclude` ({bot id: names}:
    the ones its role ships, which the Skills page lists already), the most used first, each bot the most using first."""
    exclude = exclude or {}
    first = _bounds(at, days)[0]
    out = {}
    for r in c.execute(
        "SELECT u.name, u.bot_id, SUM(u.uses_count) AS uses FROM unlisted_skill_usage_dailies u "
        "WHERE u.used_on >= ? AND NOT EXISTS (SELECT 1 FROM skills s WHERE s.name=u.name AND s.deleted_at IS NULL) "
        "GROUP BY u.name, u.bot_id",
        (first,),
    ):
        if r["name"] not in exclude.get(r["bot_id"], ()):
            out.setdefault(r["name"], []).append((r["bot_id"], r["uses"]))
    rows = [
        {"name": name, "uses": sum(n for _, n in bots), "bots": sorted(bots, key=lambda b: (-b[1], b[0]))}
        for name, bots in out.items()
    ]
    return sorted(rows, key=lambda r: (-r["uses"], r["name"]))


def popular_elsewhere(c, at, exclude: Mapping[str, Collection[str]] | None = None):
    """The skills bots used most in the last 30 days that are not in the directory, leaving out each bot's uses of the
    names its role ships (`exclude`, {bot id: names}): name, uses and the bots (the most using first). For admins: it
    names bots and what they ran."""
    rows = unlisted_usage(c, at, exclude=exclude)[:POPULAR]
    names = _names(c, {("Bot", b) for r in rows for b, _ in r["bots"][:TOP]})
    return [
        {
            "name": r["name"],
            "uses": r["uses"],
            "bots_count": len(r["bots"]),
            "bots": [{**_actor_view(names, "Bot", b), "uses": n} for b, n in r["bots"][:TOP]],
        }
        for r in rows
    ]


def _link(c, auth, who, viewer, row):
    """The use's task and thread ids, each only when the caller may read it."""
    task_id = thread_id = None
    if row["task_id"]:
        try:
            auth.task(c, who, row["task_id"])
            task_id = row["task_id"]
        except Problem:
            pass
    if row["thread_id"]:
        from . import threads

        try:
            if threads.readable(c, viewer, row["thread_id"]):
                thread_id = row["thread_id"]
        except Problem:
            pass
    return task_id, thread_id


def _bots_reporting(c, bots):
    """The bots, of `bots`, whose harness reports every skill their model uses (Claude Code's Skill calls); a Codex
    bot reports only the skills its input names, so its installs stay unknown."""
    if not bots:
        return set()
    declared = BS.read_many(c, bots)
    return {b for b in bots if reports_skill_uses(declared.get(b, {}))}


def coverage(c, auth, who, skill, at):
    """The installs the caller may see, each with its uses in the last 30 days, whether Tico can tell it is used
    (used | unused | unknown), its pinned version (null for latest) and whether the caller may take it off
    (`removable`: the rights of installing it, backend/skills.py `_target`)."""
    since = _stamp(at - timedelta(days=UNUSED_DAYS))
    rows = [
        r
        for r in SK._installs(c, "i.skill_id=?", (skill["id"],))
        if SK._may_see(c, auth, who, r["target_type"], r["target_id"])
    ]
    sub, args = _uses_sql(c, UNUSED_DAYS, at, skill["id"])
    counts = {
        (r["actor_type"], r["actor_id"]): r["uses"]
        for r in c.execute(
            f"SELECT actor_type, actor_id, SUM(n) AS uses FROM ({sub}) GROUP BY actor_type, actor_id", args
        )
    }
    reporting = {
        r["person_id"]
        for r in c.execute(
            "SELECT DISTINCT person_id FROM skill_devices WHERE reporting_enabled=1 AND revoked_at IS NULL"
        )
    }
    bot_ids = {r["target_id"] for r in rows if r["target_type"] == "Bot"}
    reporting_bots = _bots_reporting(c, bot_ids)
    admin, me = SK._admin(auth, who), H.actor_id(who.actor)
    writable = (
        {b for b, level in auth.bot_accesses(c, who, sorted(bot_ids)).items() if level.get("write")}
        if bot_ids
        else set()
    )
    out = []
    for r in rows:
        uses = counts.get((r["target_type"], r["target_id"]), 0)
        reports = r["target_id"] in (reporting_bots if r["target_type"] == "Bot" else reporting)
        if uses:
            state = "used"
        elif r["staged_sha256"] and reports and r["created_at"] <= since:
            state = "unused"
        else:
            state = "unknown"
        view = SK._install_view(r)
        removable = r["target_id"] in writable if r["target_type"] == "Bot" else admin or r["target_id"] == me
        out.append(
            {
                "id": view["id"],
                "target": view["target"],
                "uses_30d": uses,
                "coverage": state,
                "pinned_version": view["pinned_version"],
                "removable": removable,
            }
        )
    return out


class _Everyone:
    """The maintenance run reading every install (no caller): coverage()'s visibility check passes for all of them."""

    role, via, actor = "owner", None, "system"

    def company_role(self, who):
        return "owner"

    def bot_access(self, c, who, bot_id):
        return {"see": True}

    def bot_accesses(self, c, who, bot_ids):
        return {b: {"see": True, "write": False} for b in bot_ids}


_EVERYONE = _Everyone()


def unused_installs(c, at):
    """Every install that coverage() calls unused, never one it calls unknown: [{id, skill_name, target_type,
    target_id}]. It reads coverage()'s answer rather than a copy of its rule, so a change to the rule holds here too."""
    out = []
    for skill in c.execute(
        "SELECT s.id, s.name FROM skills s WHERE s.deleted_at IS NULL AND EXISTS "
        "(SELECT 1 FROM skill_installs i WHERE i.skill_id=s.id) ORDER BY s.name"
    ).fetchall():
        for r in coverage(c, _EVERYONE, _EVERYONE, skill, at):
            if r["coverage"] == "unused":
                out.append(
                    {
                        "id": r["id"],
                        "skill_name": skill["name"],
                        "target_type": r["target"]["type"],
                        "target_id": r["target"]["id"],
                    }
                )
    return out


def detail(c, auth, who, name, days, at=None, ships=None):
    """One skill's usage: totals, per actor (admins all; anyone else themselves), the last uses (admins all; anyone
    else their own and the ones they asked a bot for), and the coverage of the installs they may see. When Tico also
    ships it, `last_used_at` keeps the last use by a bot whose role ships it (`ships`) from before the directory had
    it; when it is Tico's own (`from_tico`), those bots' uses from then (their daily counts: trigger model) count too,
    in the totals and per actor (a bot's own row joins them), under the same visibility."""
    at = at or datetime.now(timezone.utc)
    skill = SK._skill_or_404(c, name)
    admin, me = _caller(c, auth, who)
    sub, args = _uses_sql(c, days, at, skill["id"])
    totals = {"uses": 0, "by_trigger": dict.fromkeys(TRIGGERS, 0), "people": 0, "bots": 0, "last_used_at": None}
    actors = {}
    for r in c.execute(
        f"SELECT actor_type, actor_id, trigger, SUM(n) AS uses, MAX(at) AS last FROM ({sub}) "
        "GROUP BY actor_type, actor_id, trigger",
        args,
    ):
        totals["uses"] += r["uses"]
        totals["by_trigger"][r["trigger"]] = totals["by_trigger"].get(r["trigger"], 0) + r["uses"]
        key = (r["actor_type"], r["actor_id"])
        a = actors.setdefault(key, {"uses": 0, "by_trigger": dict.fromkeys(TRIGGERS, 0), "last_used_at": None})
        a["uses"] += r["uses"]
        a["by_trigger"][r["trigger"]] = a["by_trigger"].get(r["trigger"], 0) + r["uses"]
        a["last_used_at"] = max(filter(None, (a["last_used_at"], r["last"])), default=None)
    before = _shipped_daily(c, _bounds(at, days)[0], ships or {}, skill["name"])
    if SK._from_tico(c, skill):  # the company's own skill of a shipped name is another skill: none of these
        for r in before:
            if not r["days"]:
                continue
            totals["uses"] += r["uses"]
            totals["by_trigger"]["model"] += r["uses"]
            a = actors.setdefault(
                ("Bot", r["bot_id"]), {"uses": 0, "by_trigger": dict.fromkeys(TRIGGERS, 0), "last_used_at": None}
            )
            a["uses"] += r["uses"]
            a["by_trigger"]["model"] += r["uses"]
            a["last_used_at"] = _later(a["last_used_at"], r["last"])
    totals["people"] = sum(1 for t, _ in actors if t == "Human")
    totals["bots"] = sum(1 for t, _ in actors if t == "Bot")
    last = c.execute("SELECT MAX(used_at) FROM skill_usages WHERE skill_id=?", (skill["id"],)).fetchone()[0]
    totals["last_used_at"] = (
        last or c.execute("SELECT MAX(used_on) FROM skill_usage_dailies WHERE skill_id=?", (skill["id"],)).fetchone()[0]
    )
    for r in before:
        totals["last_used_at"] = _later(totals["last_used_at"], r["last"])
    shown = {k: v for k, v in actors.items() if admin or k == me}
    first = _bounds(at, days)[0]
    own = "" if admin else " AND ((actor_type=? AND actor_id=?) OR requested_by_id=?)"
    recent_args = [skill["id"], first] + ([] if admin else [me[0], me[1], me[1] if me[0] == "Human" else None])
    recent = c.execute(
        "SELECT actor_type, actor_id, requested_by_id, trigger, source, task_id, thread_id, used_at "
        f"FROM skill_usages WHERE skill_id=? AND used_at >= ?{own} ORDER BY used_at DESC, id DESC LIMIT ?",
        recent_args + [RECENT],
    ).fetchall()
    names = _names(
        c,
        set(shown)
        | {(r["actor_type"], r["actor_id"]) for r in recent}
        | {("Human", r["requested_by_id"]) for r in recent if r["requested_by_id"]},
    )
    from . import threads

    viewer = threads.viewer(auth, who)
    uses = []
    for r in recent:
        task_id, thread_id = _link(c, auth, who, viewer, r)
        uses.append(
            {
                "actor": _actor_view(names, r["actor_type"], r["actor_id"]),
                "requested_by": _actor_view(names, "Human", r["requested_by_id"]) if r["requested_by_id"] else None,
                "trigger": r["trigger"],
                "source": r["source"],
                "used_at": r["used_at"],
                "task_id": task_id,
                "thread_id": thread_id,
            }
        )
    ordered = sorted(shown.items(), key=lambda kv: (-kv[1]["uses"], kv[0][1]))
    return {
        "skill": skill["name"],
        "days": days,
        "admin": admin,
        "totals": totals,
        "actors": [{**_actor_view(names, t, i), **v} for (t, i), v in ordered],
        "recent": uses,
        "installs": coverage(c, auth, who, skill, at),
    }


def shipped_detail(c, auth, who, name, days, at=None, ships=None):
    """One skill Tico ships that the directory does not have: the uses, from the daily counts by name and bot, of the
    bots whose role ships it (`ships`, {bot id: names}). Admins see each bot; a bot sees itself; anyone else the totals.
    No trigger, no people and no single uses are recorded for it, so those are None (unknown) and `recent` is empty; it
    has no installs."""
    at = at or datetime.now(timezone.utc)
    admin, me = _caller(c, auth, who)
    every = _shipped_daily(c, _bounds(at, days)[0], ships or {}, name)
    rows = [r for r in every if r["days"]]
    last = max((r["last"] for r in every), default=None)
    shown = [r for r in rows if admin or ("Bot", r["bot_id"]) == me]
    names = _names(c, {("Bot", r["bot_id"]) for r in shown})
    actors = sorted(
        (
            {**_actor_view(names, "Bot", r["bot_id"]), "uses": r["uses"], "by_trigger": None, "last_used_at": r["last"]}
            for r in shown
        ),
        key=lambda a: (-a["uses"], a["id"]),
    )
    return {
        "skill": name,
        "source": "tico",
        "days": days,
        "admin": admin,
        "totals": {
            "uses": sum(r["uses"] for r in rows),
            "by_trigger": None,
            "people": None,
            "bots": len(rows),
            "last_used_at": last,
        },
        "actors": actors,
        "recent": [],
        "installs": [],
    }


def _writable_bots(c, auth, who):
    """[{id, name}] of the bots the caller may write (so install skills on), by name."""
    rows = {r["id"]: r for r in H.bots(c) if r.get("state") != "archived"}
    levels = auth.bot_accesses(c, who, sorted(rows)) if rows else {}
    return sorted(
        (
            {"id": i, "name": rows[i].get("display_name") or rows[i].get("slug") or i}
            for i, level in levels.items()
            if i in rows and level.get("write")
        ),
        key=lambda b: b["name"].lower(),
    )


def installed(c, auth, who):
    """The caller's own installs and those of the bots they may write: what each asks for, what is staged, and
    whether a pinned install has a newer version."""
    admin, me = _caller(c, auth, who)
    bots = [b["id"] for b in _writable_bots(c, auth, who)]
    clauses, args = [], []
    if me[0] == "Human":
        clauses.append("(i.target_type='Human' AND i.target_id=?)")
        args.append(me[1])
    for start in range(0, len(bots), 500):
        part = bots[start : start + 500]
        clauses.append(f"(i.target_type='Bot' AND i.target_id IN ({','.join('?' * len(part))}))")
        args.extend(part)
    if not clauses:
        return {"installs": []}
    rows = SK._installs(c, " OR ".join(clauses), args)[: SK.LIST_CAP * 4]
    out = []
    for r in rows:
        view = SK._install_view(r)
        view["latest"] = r["latest_number"]
        view["update_available"] = bool(
            r["version_policy"] == "pinned"
            and r["latest_number"]
            and r["pinned_number"]
            and r["latest_number"] > r["pinned_number"]
        )
        out.append(view)
    return {"installs": out}


def targets(c, auth, who, has_it: Collection[str] = ()):
    """Who the caller may install a skill for: bots they can write, people (an admin: everyone; anyone else:
    themselves), and each team as its current members the caller may install for (nested teams included). The bots in
    `has_it` (whose role ships the skill: they have it in their repository) are left out everywhere."""
    from . import people as P
    from . import teammate_access
    from . import views

    admin, me = _caller(c, auth, who)
    bots = [b for b in _writable_bots(c, auth, who) if b["id"] not in has_it]
    roster = views.roster(c, shared=True)
    shown = P.visible_people(roster)
    if admin:
        people = [{"id": p["id"], "name": p.get("name") or p["id"]} for p in shown]
    elif me[0] == "Human":
        person = next((p for p in shown if p["id"] == me[1]), None)
        people = [{"id": me[1], "name": (person or {}).get("name") or me[1]}]
    else:
        people = []
    people.sort(key=lambda p: p["name"].lower())
    writable = {b["id"] for b in bots}
    allowed = {p["id"] for p in people}
    teams = []
    entries = views.entries(c, shared=True)
    for gid, group in sorted(
        (roster.get("org_groups") or {}).items(), key=lambda kv: (kv[1].get("name") or kv[0]).lower()
    ):
        members = []
        for actor in sorted(teammate_access.group_member_actors(c, gid, roster, entries)):
            kind, ident = actor.split(":", 1)
            if kind == "bot":
                bot = H.resolve_bot(c, ident)
                if bot and bot["id"] in writable:
                    members.append({"target_type": "Bot", "target_id": bot["id"]})
            elif kind == "human" and ident in allowed:
                members.append({"target_type": "Human", "target_id": ident})
        if members:
            teams.append({"id": gid, "name": group.get("name") or gid, "targets": members})
    return {"admin": admin, "me": {"type": me[0], "id": me[1]}, "bots": bots, "people": people, "teams": teams}


def _reader(request, auth):
    who = request.state.identity
    auth.domain(who)
    if who.role not in SK.PEOPLE_AND_BOTS:
        raise Problem("forbidden", "Skills are read by people and bots", 403)
    return who


# The read routes. Included before backend/skills.py's, so `skills/usage`, `skills/installed` and
# `skills/install-targets` are not read as a skill's name.
router = api_routing.router()


@router.get(
    "/api/v2/skills/usage",
    **api_v2(
        "Skills",
        "listSkillUsage",
        "Each skill's use over 7 or 30 days: by trigger, people and bots, last used, top users (admins; others see themselves)",
        "SkillUsageOverview",
    ),
)
def skills_usage(request: Request, deps: Injected, days: int = Query(default=30)):
    """Each skill's use over the last 7 or 30 days: by trigger, how many people and bots, last used, and the top
    users (admins; anyone else sees only themselves there)."""
    store = deps.store
    auth = deps.auth
    who = _reader(request, auth)
    shipped = SC.shipped(store.settings.catalog_dir)
    with store.read() as c:
        ships = SC.shipped_to(c, store.settings.catalog_dir)
        return overview(c, auth, who, _days(days), shipped=shipped, ships=ships)


@router.get(
    "/api/v2/skills/install-targets",
    **api_v2(
        "Skills",
        "listSkillInstallTargets",
        "Who the caller may install a skill for: writable bots, people, and teams as current members",
        "SkillInstallTargets",
    ),
)
def skills_install_targets(
    request: Request,
    deps: Injected,
    skill: str = Query(default="", max_length=80, description="Leave out the bots whose role ships this skill"),
):
    """Who the caller may install for: bots they can write, people, and teams as their current members. With
    `skill`, the bots whose role already ships a skill of that name are left out: they have it in their repository,
    and installing it would give them a second copy (backend/skills.py refuses it)."""
    store = deps.store
    auth = deps.auth
    who = _reader(request, auth)
    with store.read() as c:
        has_it = (
            {b for b, names in SC.shipped_to(c, store.settings.catalog_dir).items() if skill in names}
            if skill
            else set()
        )
        return targets(c, auth, who, has_it)


@router.get(
    "/api/v2/skills/installed",
    **api_v2(
        "Skills",
        "listMySkillInstalls",
        "Your installs and those of the bots you may write, desired and staged, with updates available",
    ),
)
def skills_installed(request: Request, deps: Injected):
    """The caller's installs and those of the bots they may write, with desired and staged versions."""
    store = deps.store
    auth = deps.auth
    who = _reader(request, auth)
    with store.read() as c:
        return installed(c, auth, who)


@router.get(
    "/api/v2/skills/{name}/usage",
    **api_v2(
        "Skills",
        "getSkillUsage",
        "One skill's use: totals, per actor, the last 20 uses with readable links, and install coverage",
        "SkillUsageDetail",
    ),
)
def skill_usage(request: Request, deps: Injected, name: str, days: int = Query(default=30)):
    """One skill's use: totals, per actor and the last 20 uses (admins see everyone; anyone else their own), each
    use's task or thread when the caller may read it, and the installs' coverage (used, unused or unknown). For a
    skill Tico ships that the directory does not have, its bots' daily counts (`source: tico`)."""
    store = deps.store
    auth = deps.auth
    who = _reader(request, auth)
    shipped = SC.shipped(store.settings.catalog_dir)
    with store.read() as c:
        ships = SC.shipped_to(c, store.settings.catalog_dir) if name in shipped else {}
        listed = SK._skill(c, name)
        if name in shipped and not (listed and not listed["deleted_at"]):
            return shipped_detail(c, auth, who, name, _days(days), ships=ships)
        return detail(c, auth, who, name, _days(days), ships=ships)


def words(found):
    """The run's result in words for Settings > Routines."""
    unlisted = found.get("unlisted_pruned", 0)
    if not found["days"] and not found["pruned"] and not unlisted:
        return None
    parts = []
    if found["days"]:
        parts.append(f"{found['days']} day{'s' if found['days'] != 1 else ''} rolled up")
    if found["pruned"]:
        parts.append(f"{found['pruned']} old use{'s' if found['pruned'] != 1 else ''} deleted")
    if unlisted:
        parts.append(f"{unlisted} old count{'s' if unlisted != 1 else ''} outside the directory deleted")
    return ", ".join(parts)
