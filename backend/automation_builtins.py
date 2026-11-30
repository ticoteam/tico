# pyright: strict
"""The built-in automations: the market briefing, Listening, the catalog's built-ins and the read-only mirrors of Tico's own system jobs, kept in step on every automations tick (`sync_system_mirrors`).

automations.py re-exports every name here, and the code reaches automations' own helpers and imports through `_AU()` at call time, so a test that patches `automations.<name>` still reaches it.
"""

import json
from typing import Any, cast


# What automations re-exports: the private ones too, which automations itself and its callers use.
__all__ = [
    "BUILTINS",
    "LIBRARIAN",
    "BRIEFING_KEY",
    "BRIEFING_PROMPT",
    "LISTENING_NAME",
    "LISTENING_MADE",
    "LISTENING_PROMPT",
    "briefing_flow",
    "is_briefing_routine",
    "_market_builtins",
    "listening_flow",
    "ensure_listening",
    "_posts_market",
    "_stands_down",
    "top_person",
    "_catalog",
    "ensure_builtins",
    "MIRROR_VIA",
    "MIRRORS_SQL",
    "HEALTH",
    "MIRROR_RETRY_SECONDS",
    "_mirror_failed",
    "_monotonic",
    "_health_mirror",
    "sync_system_mirrors",
]


def _AU() -> Any:
    from . import automations

    return cast(Any, automations)


# The automations Tico ships, made by the hub on the scheduler's pass (its first runs at startup) once the redesign is
# on, never by POST. Each is {key, name, owner, trigger, steps}. The first is `What wakes bots`, owned by the top of the
# org: the wake rules rules.py keeps in code, shown read-only (`readonly`: the engine never runs it, and pausing it
# leaves those rules working). The system jobs move here with their migration; until then the old jobs run as they do.
# With a Librarian on the team, `Market briefing` (daily at 07:00 team time: the Librarian's turn writes it and
# `post_update` posts it to Market and Updates). The top of the org pauses it; nobody deletes it. It stands down while
# the team's own Librarian automation does the same work (`_stands_down`), and starts paused while a Librarian
# briefing routine still runs (the converter adopts that routine into it). `Market listening` is not a built-in: it
# is made once (`ensure_listening`) and is its owner's to change or delete.
BUILTINS = ()


LIBRARIAN = "librarian"


BRIEFING_KEY = "market_briefing"


BRIEFING_PROMPT = (
    "Write today's market briefing from the graph: what changed since yesterday, what listening heard and "
    "which bets it touches. Start with a one-line title; then one bullet per point."
)


LISTENING_NAME = "Market listening"


LISTENING_MADE = "listening.ready_made"  # registry_metadata: the ready-made listening was made once; never again


LISTENING_PROMPT = (
    "What listening kept for Market:\n\n{{listening.text}}"
    "\n\nFor each item that changes what we know about the market, file it as evidence and change the graph "
    "through the market routes, citing its address. If none changes anything, say so and stop."
)


def briefing_flow(cron: Any = "0 7 * * *", tz: Any = None, prompt: Any = BRIEFING_PROMPT):
    """`Market briefing`: the Librarian's turn writes it; the run posts what it wrote to Market and Updates."""
    AU = _AU()
    from .redesign_migration import _zone  # pyright: ignore[reportPrivateUsage]

    return {
        "name": "Market briefing",
        "owner": "bot:" + AU.LIBRARIAN,
        "trigger": {"type": "schedule", "cron": cron, "tz": tz or cast(Any, _zone)()},
        "steps": [
            {"id": "brief", "type": "bot_turn", "bot": "bot:" + AU.LIBRARIAN, "prompt": prompt},
            {"id": "post", "type": "action", "do": "post_update", "args": {"to": ["market", "updates"]}},
        ],
    }


def is_briefing_routine(row: Any):
    """A Librarian routine that writes the market briefing on a schedule: the built-in does that now, so the
    converter adopts it (backend/redesign_migration.py) and, while it is live, the built-in starts paused."""
    AU = _AU()
    words = f"{row['title'] or ''} {row['routine_key'] or ''}".lower()
    return row["bot"] == AU.LIBRARIAN and not row["event_name"] and "briefing" in words


def _market_builtins(c: Any, settings: Any = None) -> Any:
    """The Librarian's built-in."""
    AU = _AU()
    found = AU.H.bot(c, AU.LIBRARIAN)
    if not found or found.get("state") == "archived":
        return cast("list[Any]", [])
    live = any(
        AU.is_briefing_routine(r)
        for r in c.execute(
            "SELECT bot, title, routine_key, event_name FROM schedules WHERE bot=? AND deleted_at IS NULL",
            (AU.LIBRARIAN,),
        )
    )
    return [{**AU.briefing_flow(), "key": AU.BRIEFING_KEY, "enabled": not live}]


def listening_flow(owner: Any, librarian: Any):
    """The ready-made `Market listening`: no sources yet, ten items a day, and one step: the Librarian's turn on what
    was kept, or with no Librarian a post to Updates."""
    AU = _AU()
    step = (
        {"id": "update", "type": "bot_turn", "bot": "bot:" + AU.LIBRARIAN, "prompt": AU.LISTENING_PROMPT}
        if librarian
        else {"id": "post", "type": "action", "do": "post_update", "args": {"text": "{{listening.text}}"}}
    )
    return {
        "name": AU.LISTENING_NAME,
        "owner": owner,
        "trigger": {
            "type": "listening",
            "sources": [],
            "rules": [
                {
                    "do": "keep",
                    "tag": "competitor",
                    "text": "A competitor changed a price, a plan, a product or an offer",
                },
                {
                    "do": "keep",
                    "tag": "buyer",
                    "text": "A buyer describing a problem, a need or what they pay, in their own words",
                },
                {"do": "drop", "text": "Vendors promoting themselves. Job posts."},
            ],
            "limits": [{"count": 10, "per": "day"}],
        },
        "steps": [step],
    }


def ensure_listening(c: Any):
    """Make the ready-made listening once per company: its owner the Librarian, else the top of the org. The marker
    is written with it, so one its owner deleted is not made again. A company with neither yet waits for one."""
    AU = _AU()
    if c.execute("SELECT 1 FROM registry_metadata WHERE key=?", (AU.LISTENING_MADE,)).fetchone():
        return None
    found = AU.H.bot(c, AU.LIBRARIAN)
    librarian = bool(found) and found.get("state") != "archived"
    top = "" if librarian else AU.top_person(c) or ""
    if not librarian and not top:
        return None
    aid = "auto_" + AU.H.new_id()
    AU._save(
        c,
        AU.H.TICO_ACTOR,
        aid,
        AU.F.check(AU.listening_flow("bot:" + AU.LIBRARIAN if librarian else "person:" + top, librarian)),
        None,
    )
    c.execute("INSERT INTO registry_metadata VALUES(?,?)", (AU.LISTENING_MADE, json.dumps({"automation": aid})))
    return aid


def _posts_market(steps: Any):
    """Whether a step (nested paths included) posts to Market."""
    AU = _AU()
    for step in steps or cast("list[Any]", []):
        to = (step.get("args") or cast("dict[Any, Any]", {})).get("to") if step.get("do") == "post_update" else None
        if to == "market" or (isinstance(to, list) and "market" in to):
            return True
        if any(
            AU._posts_market(p.get("steps")) for p in step.get("paths") or cast("list[Any]", [])
        ) or AU._posts_market((step.get("otherwise") or cast("dict[Any, Any]", {})).get("steps")):
            return True
    return False


def _stands_down(c: Any, aid: Any, trigger: Any):
    """The market briefing does not run while the team's own Librarian automation posts to Market: one briefing a
    day."""
    AU = _AU()
    if aid != "auto_builtin_" + AU.BRIEFING_KEY:
        return False
    return any(
        AU._posts_market(AU.flow_of(r)["steps"])
        for r in c.execute(
            "SELECT flow FROM automations WHERE builtin=0 AND enabled=1 AND deleted_at IS NULL AND owner_id=? "
            "AND trigger_type=?",
            ("bot:" + AU.LIBRARIAN, trigger["type"]),
        )
    )


def top_person(c: Any):
    """The top of the org: the stored owner's person, else the roster's default person."""
    AU = _AU()
    from .access import OWNER

    row = c.execute("SELECT value FROM registry_metadata WHERE key=?", (OWNER,)).fetchone()
    try:
        email = str(json.loads(row[0]).get("email") or "").strip().lower() if row else ""
    except (TypeError, ValueError):
        email = ""
    person = c.execute("SELECT id FROM humans WHERE lower(email)=?", (email,)).fetchone() if email else None
    return person["id"] if person else AU.H.default_human(c)


def _catalog(c: Any, settings: Any = None) -> Any:
    AU = _AU()
    from .redesign_migration import WAKES_BUILTIN, wakes_builtin  # pyright: ignore[reportUnknownVariableType] - untyped module

    top = AU.top_person(c)
    wakes = (
        [{**cast(Any, wakes_builtin)("person:" + top), "key": WAKES_BUILTIN[len("auto_builtin_") :]}]
        if top
        else cast("list[Any]", [])
    )
    return [*wakes, *AU.BUILTINS, *AU._market_builtins(c, settings)]


def ensure_builtins(c: Any, catalog: Any = None, settings: Any = None) -> Any:
    """Make each built-in that does not exist yet; one already made is left as its people changed it."""
    AU = _AU()
    made: list[Any] = []
    for spec in AU._catalog(c, settings) if catalog is None else catalog:
        aid = "auto_builtin_" + spec["key"]
        if c.execute("SELECT 1 FROM automations WHERE id=?", (aid,)).fetchone():
            continue
        flow = AU.F.check(
            {**{k: v for k, v in spec.items() if k != "key"}, "builtin": True, "enabled": spec.get("enabled", True)}
        )
        AU._save(c, AU.H.TICO_ACTOR, aid, flow, None)
        made.append(aid)
    if catalog is None and (aid := AU.ensure_listening(c)):
        made.append(aid)
    return made


MIRROR_VIA = "system mirror sync"


MIRRORS_SQL = (
    "SELECT * FROM automations WHERE deleted_at IS NULL AND builtin=1 AND json_extract(flow,'$.readonly')=1 "
    "ORDER BY created_at, id"
)


HEALTH = "tico.builtin.health"


MIRROR_RETRY_SECONDS = 3600  # a mirror write that failed is tried again after this, not every tick


_mirror_failed = {}  # (database file, what) -> _monotonic() of the failure, this process only


def _monotonic():
    import time

    return time.monotonic()


def _health_mirror(owner: Any, bot: Any) -> Any:
    AU = _AU()
    from . import redesign_migration as M

    return cast(Any, M)._mirror(
        "Health Monitor",
        owner,
        "health",
        {"on": bot.get("state") == "active", "bot": AU.H.HEALTH_MONITOR},
        {"kind": "bot", "id": AU.H.HEALTH_MONITOR},
        "Finds install problems and files them for Agent Ops.",
    )


def sync_system_mirrors(c: Any) -> Any:
    """Keep the read-only mirrors (redesign_migration `_builtins`) in step with what Tico runs, in the caller's write.
    The cutover made them once; this keeps them right after it, on every automations tick:
    - a system job (system_routines.JOBS) with no mirror gets one, of the cutover's shape, owner and id scheme, marked
      in `redesign_migrated` as the cutover marks it, and so does the Health Monitor once its bot is back (restored
      after it was archived). Only once the cutover is done and has a person to own it (`owner_wait` is `catch_up`'s);
    - a mirror of a job no longer in JOBS, a second mirror
      of one job, and the Health Monitor's once its bot is gone or archived are retired as a delete retires an
      automation (`remove`): off, soft-deleted, their unfinished runs skipped; their runs stay as history. A mark that
      named a retired twin names the one kept, so the cutover report does not call the job deleted;
    - a job's mirror whose name or words are not the job's takes the job's; the Health Monitor's takes its bot's
      on/off.
    A job that cannot run on this install keeps its mirror: the reads hide it (automation_overview `hidden_jobs`).
    One read of the mirrors; writes only for what differs, so a second pass changes nothing. Never raises: a mirror
    that cannot be written is logged once and tried again after MIRROR_RETRY_SECONDS (per process). Returns {made,
    retired, renamed} automation ids."""
    AU = _AU()
    from . import automation_overview as AO, redesign_migration as M, system_routines as SR

    done = {"made": cast("list[Any]", []), "retired": cast("list[Any]", []), "renamed": cast("list[Any]", [])}
    try:
        record = cast(Any, M).state(c)
    except Exception:  # noqa: BLE001 - a database from before the converter
        return done
    if record.get("state") != "done":
        return done
    health = AU.H.bot(c, AU.H.HEALTH_MONITOR)
    health = dict(health) if health and health["state"] != "archived" else None
    jobs, retire, twins, health_mirror = (
        cast("dict[Any, Any]", {}),
        cast("list[Any]", []),
        cast("dict[Any, Any]", {}),
        cast(Any, None),
    )
    for row in c.execute(AU.MIRRORS_SQL).fetchall():
        flow = AU.flow_of(row)
        name = str((flow.get("trigger") or cast("dict[Any, Any]", {})).get("name") or "")
        if name.startswith(cast(Any, AO).JOB_PREFIX):
            key = name[len(cast(Any, AO).JOB_PREFIX) :]
            if key in jobs:
                twins[row["id"]] = jobs[key][0]["id"]
            if key not in cast(Any, SR).BY_KEY or key in jobs:
                retire.append(row)
            else:
                jobs[key] = (row, flow)
        elif name == AU.HEALTH:
            if not health or health_mirror:
                retire.append(row)
            else:
                health_mirror = (row, flow)

    database: list[Any] = []

    def what_of(what: Any) -> Any:
        if not database:
            found = c.execute("PRAGMA database_list").fetchone()
            database.append(str(found[2]) if found else "")
        return database[0], what

    def waiting(what: Any):
        """Whether `what` failed under MIRROR_RETRY_SECONDS ago in this process: it is not tried, nor warned, again."""
        at = AU._mirror_failed.get(what_of(what))
        return at is not None and AU._monotonic() - at < AU.MIRROR_RETRY_SECONDS

    def step(what: Any, work: Any):
        """`work()` in a savepoint of its own: True when it was written."""
        if waiting(what):
            return False
        c.execute("SAVEPOINT mirror_sync")
        try:
            work()
            c.execute("RELEASE mirror_sync")
            AU._mirror_failed.pop(what_of(what), None)
            return True
        except Exception as exc:  # noqa: BLE001 - one mirror must not stop the tick; it is tried again in an hour
            c.execute("ROLLBACK TO mirror_sync")
            c.execute("RELEASE mirror_sync")
            AU._mirror_failed[what_of(what)] = AU._monotonic()
            AU.log.warning("The system mirror %s could not be synced: %s", what, type(exc).__name__)
            return False

    def retire_one(row: Any):
        AU.remove(c, AU.H.TICO_ACTOR, row, via=AU.MIRROR_VIA)
        if row["id"] in twins and AU.H._has_table(c, "redesign_migrated"):
            c.execute("UPDATE redesign_migrated SET automation=? WHERE automation=?", (twins[row["id"]], row["id"]))

    def update(row: Any, flow: Any, changed: Any):
        if step(
            "update:" + row["id"], lambda: AU._save(c, AU.H.TICO_ACTOR, row["id"], changed, flow, via=AU.MIRROR_VIA)
        ):
            done["renamed"].append(row["id"])

    for row in retire:
        if step("retire:" + row["id"], lambda row=row: retire_one(row)):
            done["retired"].append(row["id"])
    for key, (row, flow) in jobs.items():
        job = cast(Any, SR).BY_KEY[key]
        name, words = job.name[:120], job.what[:500]
        if flow.get("name") != name or flow.get("description") != words:
            # Only its words change, never what it is: no new version, and its owner is not checked again.
            update(row, flow, {**flow, "name": name, "description": words})
    if health_mirror:
        row, flow = health_mirror
        on = cast(Any, health).get("state") == "active"
        if bool(flow.get("enabled")) != on:
            controls = {**(flow.get("controls") or cast("dict[Any, Any]", {})), "on": on}
            update(row, flow, {**flow, "enabled": on, "controls": controls})
    missing = [job for job in cast(Any, SR).JOBS if job.key not in jobs and not waiting("make:job:" + job.key)]
    lost_health = bool(health and not health_mirror and not waiting("make:health"))
    if not (missing or lost_health) or record.get("owner_wait"):
        return done  # the usual tick: one read, nothing to write
    who = cast(Any, M).system_who(c)
    owner = cast(Any, M)._owner_person(who)
    if not owner:
        return done
    mid = record.get("migration") or "mig_" + AU.H.new_id()
    cfg = cast(Any, SR).config(c) if missing else cast("dict[Any, Any]", {})

    def make(what: Any, flow: Any, kind: Any, ident: Any, title: Any):
        def work():
            made = cast(Any, M)._save(c, who, flow)
            cast(Any, M)._mark(c, kind, ident, mid, made, title=title)
            done["made"].append(made)

        step(what, work)

    for job in missing:
        oid = "job:" + job.key
        controls = {"on": True, "schedule": job.schedule, **(cfg.get(job.key) or cast("dict[Any, Any]", {}))}
        flow = cast(Any, M)._mirror(
            job.name, owner, "job." + job.key, controls, {"kind": "system_job", "id": oid}, job.what
        )
        make("make:job:" + job.key, flow, "system_job", oid, job.name)
    if lost_health:
        make(
            "make:health",
            AU._health_mirror(owner, health),
            "health_monitor",
            "bot:" + AU.H.HEALTH_MONITOR,
            "Health Monitor",
        )
    return done
