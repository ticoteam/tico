# pyright: strict
"""The built-in automations: Listening, the catalog's built-ins and the read-only mirrors of Tico's own system jobs, kept in step on every automations tick (`sync_system_mirrors`).

automations.py re-exports every name here, and the code reaches automations' own helpers and imports through `_AU()` at call time, so a test that patches `automations.<name>` still reaches it.
"""

import json
from typing import Any, cast


# What automations re-exports: the private ones too, which automations itself and its callers use.
__all__ = [
    "BUILTINS",
    "LIBRARIAN",
    "LISTENING_NAME",
    "LISTENING_MADE",
    "listening_flow",
    "ensure_listening",
    "top_person",
    "_catalog",
    "builtins_needed",
    "ensure_builtins",
    "MIRROR_VIA",
    "MIRRORS_SQL",
    "HEALTH",
    "MIRROR_RETRY_SECONDS",
    "_mirror_failed",
    "_monotonic",
    "_health_mirror",
    "system_mirrors_needed",
    "sync_system_mirrors",
]


def _AU() -> Any:
    from . import automations

    return cast(Any, automations)


# The automations Tico ships, made by the hub on the scheduler's pass (its first runs at startup) once the redesign is
# on, never by POST. Each is {key, name, owner, trigger, steps}. The first is `What wakes bots`, owned by the top of the
# org: the wake rules rules.py keeps in code, shown read-only (`readonly`: the engine never runs it, and pausing it
# leaves those rules working). The system jobs move here with their migration; until then the old jobs run as they do.
# `Listening` is not a built-in: it is made once (`ensure_listening`) and is its owner's to change or delete.
BUILTINS = ()


LIBRARIAN = "librarian"


LISTENING_NAME = "Listening"


LISTENING_MADE = "listening.ready_made"  # registry_metadata: the ready-made listening was made once; never again


def listening_flow(owner: Any):
    """The ready-made `Listening`: no sources yet, ten items a day, and one step: what was kept posted to Updates as
    its owner (the Librarian, else the top of the org)."""
    AU = _AU()
    step = {"id": "post", "type": "action", "do": "post_update", "args": {"text": "{{listening.text}}"}}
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
        AU.F.check(AU.listening_flow("bot:" + AU.LIBRARIAN if librarian else "person:" + top)),
        None,
    )
    c.execute("INSERT INTO registry_metadata VALUES(?,?)", (AU.LISTENING_MADE, json.dumps({"automation": aid})))
    return aid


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
    return [*wakes, *AU.BUILTINS]


def builtins_needed(c: Any, catalog: Any = None, settings: Any = None) -> bool:
    """Whether `ensure_builtins` has any built-in or ready-made listening left to create."""
    AU = _AU()
    for spec in AU._catalog(c, settings) if catalog is None else catalog:
        aid = "auto_builtin_" + spec["key"]
        if not c.execute("SELECT 1 FROM automations WHERE id=?", (aid,)).fetchone():
            return True
    if (
        catalog is None
        and not c.execute("SELECT 1 FROM registry_metadata WHERE key=?", (AU.LISTENING_MADE,)).fetchone()
    ):
        found = AU.H.bot(c, AU.LIBRARIAN)
        if (bool(found) and found.get("state") != "archived") or AU.top_person(c):
            return True
    return False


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


def _mirror_plan(c: Any) -> Any:
    """Classify current read-only mirrors against JOBS and Health Monitor (read-only)."""
    AU = _AU()
    from . import automation_overview as AO, system_routines as SR

    health = AU.H.bot(c, AU.H.HEALTH_MONITOR)
    health = dict(health) if health and health["state"] != "archived" else None
    jobs, retire, health_mirror = cast("dict[Any, Any]", {}), cast("list[Any]", []), cast(Any, None)
    for row in c.execute(AU.MIRRORS_SQL).fetchall():
        flow = AU.flow_of(row)
        name = str((flow.get("trigger") or cast("dict[Any, Any]", {})).get("name") or "")
        if name.startswith(cast(Any, AO).JOB_PREFIX):
            key = name[len(cast(Any, AO).JOB_PREFIX) :]
            if key not in cast(Any, SR).BY_KEY or key in jobs:
                retire.append(row)
            else:
                jobs[key] = (row, flow)
        elif name == AU.HEALTH:
            if not health or health_mirror:
                retire.append(row)
            else:
                health_mirror = (row, flow)
    return health, jobs, retire, health_mirror


def _mirror_waiting(c: Any, database: list[Any], what: Any) -> bool:
    """Whether `what` failed under MIRROR_RETRY_SECONDS ago in this process: it is not tried, nor warned, again."""
    AU = _AU()
    if not database:
        found = c.execute("PRAGMA database_list").fetchone()
        database.append(str(found[2]) if found else "")
    at = AU._mirror_failed.get((database[0], what))
    return at is not None and AU._monotonic() - at < AU.MIRROR_RETRY_SECONDS


def system_mirrors_needed(c: Any) -> bool:
    """Whether `sync_system_mirrors` would retire, update, or create any mirror right now (read-only)."""
    from . import redesign_migration as M, system_routines as SR

    health, jobs, retire, health_mirror = _mirror_plan(c)
    database: list[Any] = []
    if any(not _mirror_waiting(c, database, "retire:" + row["id"]) for row in retire):
        return True
    for key, (row, flow) in jobs.items():
        job = cast(Any, SR).BY_KEY[key]
        if (flow.get("name") != job.name[:120] or flow.get("description") != job.what[:500]) and not _mirror_waiting(
            c, database, "update:" + row["id"]
        ):
            return True
    if health_mirror:
        row, flow = health_mirror
        on = health.get("state") == "active"
        if bool(flow.get("enabled")) != on and not _mirror_waiting(c, database, "update:" + row["id"]):
            return True
    missing = [
        job
        for job in cast(Any, SR).JOBS
        if job.key not in jobs and not _mirror_waiting(c, database, "make:job:" + job.key)
    ]
    lost_health = bool(health and not health_mirror and not _mirror_waiting(c, database, "make:health"))
    if not (missing or lost_health):
        return False
    return bool(cast(Any, M)._owner_person(cast(Any, M).system_who(c)))


def sync_system_mirrors(c: Any) -> Any:
    """Keep the read-only mirrors (redesign_migration `_mirror`) in step with what Tico runs, in the caller's write, on
    every automations tick (its first pass runs at startup):
    - a system job (system_routines.JOBS) with no mirror gets one, owned by the top of the org, and so does the Health
      Monitor while its bot is there (restored after it was archived). Only once a person is there to own them;
    - a mirror of a job no longer in JOBS, a second mirror of one job, and the Health Monitor's once its bot is gone
      or archived are retired as a delete retires an automation (`remove`): off, soft-deleted, their unfinished runs
      skipped; their runs stay as history;
    - a job's mirror whose name or words are not the job's takes the job's; the Health Monitor's takes its bot's
      on/off.
    A job that cannot run on this install keeps its mirror: the reads hide it (automation_overview `hidden_jobs`).
    One read of the mirrors; writes only for what differs, so a second pass changes nothing. Never raises: a mirror
    that cannot be written is logged once and tried again after MIRROR_RETRY_SECONDS (per process). Returns {made,
    retired, renamed} automation ids."""
    AU = _AU()
    from . import redesign_migration as M, system_routines as SR

    done = {"made": cast("list[Any]", []), "retired": cast("list[Any]", []), "renamed": cast("list[Any]", [])}
    health, jobs, retire, health_mirror = _mirror_plan(c)
    database: list[Any] = []

    def what_of(what: Any) -> Any:
        if not database:
            found = c.execute("PRAGMA database_list").fetchone()
            database.append(str(found[2]) if found else "")
        return database[0], what

    def waiting(what: Any):
        return _mirror_waiting(c, database, what)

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
        on = health.get("state") == "active"
        if bool(flow.get("enabled")) != on:
            controls = {**(flow.get("controls") or cast("dict[Any, Any]", {})), "on": on}
            update(row, flow, {**flow, "enabled": on, "controls": controls})
    missing = [job for job in cast(Any, SR).JOBS if job.key not in jobs and not waiting("make:job:" + job.key)]
    lost_health = bool(health and not health_mirror and not waiting("make:health"))
    if not (missing or lost_health):
        return done  # the usual tick: one read, nothing to write
    who = cast(Any, M).system_who(c)
    owner = cast(Any, M)._owner_person(who)
    if not owner:
        return done  # nobody to own them yet: made once the first person is there
    cfg = cast(Any, SR).config(c) if missing else cast("dict[Any, Any]", {})

    def make(what: Any, flow: Any):
        def work():
            done["made"].append(cast(Any, M)._save(c, who, flow, via=AU.MIRROR_VIA))

        step(what, work)

    for job in missing:
        oid = "job:" + job.key
        controls = {"on": True, "schedule": job.schedule, **(cfg.get(job.key) or cast("dict[Any, Any]", {}))}
        flow = cast(Any, M)._mirror(
            job.name, owner, "job." + job.key, controls, {"kind": "system_job", "id": oid}, job.what
        )
        make("make:job:" + job.key, flow)
    if lost_health:
        make("make:health", AU._health_mirror(owner, health))
    return done
