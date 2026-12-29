# pyright: strict
"""A task that depends on another one ("Blocked by #304"): it cannot go on until that task ends.

The dependency is a relation of kind `depends_on` on the waiting task (task_relations: `from_task` depends on
`to_task`), written with `tico task relate <id> depends_on <task>`, the MCP tool or the task page, all through
`task_relations.relate`; the other task reads it as "Blocks #307". Any pipeline, any stage, several at once, and no end
date. It is a named wait, not a state:

- `blockers`: the tasks it depends on that are still open. While there is one, `waiting_on.of` says only "Blocked by
  #304 Growth synced sources part 1, in Build" (and any OK or answer still asked of a person): nobody's turn, so no bot is
  woken and the never-stuck check passes it by. It holds no slot where a stage has a limit, is caught by a
  stage's timer rules only once what it waits on has gone quiet too (stage_rule_timers), does not move on by itself (task_engine.advance), and leaves its
  owner's Needs you. A reader who may not open the blocker reads "Blocked by a private task".
- `release`: when a task ends, every dependency on it comes off (a dependency holds until its task first ends, so a
  reopened task blocks nothing again), and each task that depended on it and has no other open dependency is read
  again: it moves on if everything its stage asks is met (task_engine.advance), else its owner is woken once, "#304 is
  done" or "#304 was closed without doing it" so they re-plan. A deleted task does the same, "#304 was deleted"
  (`deleted`), and so does a dependency someone takes off, "#304 no longer blocks this task" (`unlinked`), except
  that an owner bot who took it off itself is not woken for it. No poll and no date. Every dependency written or taken
  off leaves a history row on the waiting task.
- `check`: the writer must be able to change the waiting task and read the other one (task_relations.relate); a loop,
  or a dependency of or on a task that has ended, is refused.

Until released (`until` `released` on the relation, `tico task relate <id> depends_on <task> --until released`): the
dependency holds past the other task's Done, until production runs a release that holds that task's merged PRs. This is
how a Validate task waits for its work to reach production, with no snooze. It reads "Blocked by #304 ..., done, until
production runs its release". `in_production` asks it of the releases Tico has saved (the release that holds each merge
commit, item_sources.github.release_of, as stage_inputs reads it) and the release this server runs (releases.version,
in the repository of its release manifest), which `on_release` records at every start-up and checks then. While such a
dependency waits on a Done task, the background re-read of releases keeps reading that task's (`held_blockers`, in the
repo its pipeline's In a release reads) and checks again when it finds one holding a merge (`released_now`): the moment
the running release holds them all, the dependency comes off and the owner is woken once, "#304 is in production". No
new poll. When the other task is Done and production already runs its release (or nothing of it merged into the repository
production runs), it comes off at once, as a plain dependency does; closed without doing it, likewise. A dependency on
a Done task is refused only when there is nothing left to wait for: production runs its release already, or none of
its merges is in the repository production's release comes from (another product's work, whose production version
Tico does not see: its owner snoozes to the date they will look again).

Snooze stays for "look again on a date". A PR, main or a release is reached through the task that carries it.
"""

import logging
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any, cast

from . import read_cache
from .task_calls import PRIVATE_TASK, capital, named, named_line

if TYPE_CHECKING:
    import sqlite3

Row = dict[str, Any]
LOG = logging.getLogger(__name__)

RELATION = "depends_on"
KIND = "depends_on"  # the prefix of the wait's requirement id; never a stored requirement
LINE = "Blocked by {task}, in {stage}"
UNNAMED = f"Blocked by {PRIVATE_TASK}"
DONE = "{ref} is done"
CLOSED = "{ref} was closed without doing it"
DELETED = "{ref} was deleted"
UNLINKED = "{ref} no longer blocks this task"
REACHED_STAGE = "{ref} reached {stage}"
STAGE_THRESHOLD_CHANGED = "Blockers are now cleared for {stage}"
WAKE = "unblocked"
UNTIL = "released"  # task_relations.until: held past the other task's end, until production runs its release
RELEASED_LINE = "Blocked by {task}, done, until production runs its release"
IN_PRODUCTION = "{ref} is in production: it runs {version}"
# A held dependency whose task merged nothing into the repository production runs (the server first ran with no release
# manifest, or a Release stage's release repo changed): there is no release to wait for, and it is not "in production".
NOTHING_HERE = (
    "{ref} is done, and it merged nothing into {repo}, whose release this server runs: no release to wait for"
)
# registry_metadata: {"version", "repo"} of the release this server runs, as `on_release` saw it at start-up.
RUNNING = "depends-release-running"

# An open blocker holds a waiting task unless the waiting task's stage names `unblock_when_blocker_at` (a live,
# non-side work stage of the same pipeline) and the blocker is in a live, non-side work stage of that pipeline at or
# past that threshold's position. A `done` blocker with `until = 'released'` always holds until production runs its
# release (`on_release`).
_HOLDS = (
    "(blocker.status = 'open' AND NOT EXISTS ("
    "SELECT 1 FROM stages _ts "
    "JOIN stages _th ON _th.id = _ts.unblock_when_blocker_at "
    "JOIN stages _bs ON _bs.id = blocker.stage_id "
    "WHERE _ts.id = _w.stage_id "
    "AND _th.pipeline_id = _ts.pipeline_id AND _th.kind = 'work' AND _th.side = 0 AND _th.retired_at IS NULL "
    "AND _bs.pipeline_id = _ts.pipeline_id AND _bs.kind = 'work' AND _bs.side = 0 AND _bs.retired_at IS NULL "
    "AND _bs.position >= _th.position"
    ") OR blocker.status = 'done' AND dep.until = 'released')"
)

# A task, aliased by `%s`, with a dependency still blocking it in its current stage: for filters beside the open
# snooze's (hubdb.SNOOZED).
BLOCKED = (
    "EXISTS (SELECT 1 FROM task_relations dep "
    "JOIN tasks _w ON _w.id = dep.from_task "
    "JOIN tasks blocker ON blocker.id = dep.to_task "
    f"WHERE dep.from_task = %s.id AND dep.kind = 'depends_on' AND {_HOLDS})"
)

_OPEN = (
    "SELECT dep.from_task, dep.to_task, dep.created_at FROM task_relations dep "
    "JOIN tasks _w ON _w.id = dep.from_task "
    "JOIN tasks blocker ON blocker.id = dep.to_task "
    "WHERE dep.from_task IN (SELECT value FROM json_each(?)) AND dep.kind = 'depends_on' "
    f"AND {_HOLDS} "
    "ORDER BY dep.created_at, dep.rowid"
)


def _engine() -> Any:
    from . import task_engine

    return task_engine


def ref(row: Row | None) -> str:
    """How a line names a task: its label when the row carries the letters it was made with (`O561`), else `#304`, or
    its id's first eight characters when it has no number."""
    if not row:
        return "a task"
    number = row.get("number")
    return f"{row.get('prefix') or '#'}{number}" if number is not None else str(row["id"])[:8]


def _open_of(conn: "sqlite3.Connection", task_ids: list[str]) -> dict[str, list[tuple[str, str]]]:
    import json

    out: dict[str, list[tuple[str, str]]] = {task_id: [] for task_id in task_ids}
    if task_ids:  # one statement however many
        for found in conn.execute(_OPEN, (json.dumps(task_ids),)).fetchall():
            out[str(found[0])].append((str(found[1]), str(found[2])))
    return out


def blockers(conn: "sqlite3.Connection", task_id: str) -> list[tuple[str, str]]:
    """(task id, since) of each task this one depends on that is still open, oldest dependency first. Kept for the
    snapshot (`prime` reads a list's together)."""
    return read_cache.value(conn, (KIND, task_id), lambda: _open_of(conn, [task_id])[task_id], shared=True)


def blockers_of(conn: "sqlite3.Connection", task_ids: Iterable[str]) -> dict[str, list[tuple[str, str]]]:
    """`blockers` of many tasks in one statement, with or without the snapshot's cache (a list read outside a
    transaction keeps nothing between reads). A task `prime` or `blockers` read in this snapshot is not read again;
    each list is the caller's own."""
    ids = sorted({str(t) for t in task_ids if t})
    values = read_cache.cache(conn)
    if values is None:
        return _open_of(conn, ids)
    for task_id, found in _open_of(conn, [t for t in ids if (KIND, t) not in values]).items():
        values[(KIND, task_id)] = found
    return {t: list(values[(KIND, t)]) for t in ids}


def prime(conn: "sqlite3.Connection", task_ids: Iterable[str]) -> None:
    """Read the open dependencies of many tasks in one statement, for the `blockers` reads that follow."""
    import json

    values = read_cache.cache(conn)
    if values is None:
        return
    ids = {str(t) for t in task_ids if t}
    unread = sorted(t for t in ids if (KIND, t) not in values)
    for task_id, found in _open_of(conn, unread).items():
        values[(KIND, task_id)] = found
    # Each blocker's number, title and stage, for the "Blocked by #304 ..., in Build" lines that follow: one statement
    # for the list, not one per blocker.
    named = {blocker for t in ids for blocker, _ in values.get((KIND, t)) or ()}
    named = sorted(b for b in named if ("one", _NAMED, (b,)) not in values)
    if named:
        rows = conn.execute(_NAMED.replace("t.id=?", "t.id IN (SELECT value FROM json_each(?))"), (json.dumps(named),))
        found = {str(row[0]): row for row in rows}
        read_cache.prime(conn, _NAMED, {(blocker,): found.get(blocker) for blocker in named})


def blocked(conn: "sqlite3.Connection", task_id: str) -> bool:
    return bool(blockers(conn, task_id))


def wait_id(task_id: str, blocker_id: str) -> str:
    return f"{KIND}:{task_id}:{blocker_id}"


def is_wait(requirement_id: object) -> bool:
    """Whether a wait (waiting_on.Wait.requirement_id) is a dependency's."""
    return str(requirement_id or "").startswith(KIND + ":")


# The letters are the task's own (`tasks.prefix`, kept when it moves); one made before they were kept reads its pipeline's.
_NAMED = (
    "SELECT t.id, t.number, t.title, s.name, t.status, COALESCE(t.prefix, p.prefix) FROM tasks t "
    "LEFT JOIN stages s ON s.id = t.stage_id LEFT JOIN pipelines p ON p.id = t.pipeline_id WHERE t.id=?"
)


def line(conn: "sqlite3.Connection", blocker_id: str) -> str:
    """ "Blocked by E304 Growth synced sources part 1, in Build", or once it is Done and the dependency holds until its
    release, "Blocked by E304 Growth synced sources part 1, done, until production runs its release". A task with no
    number is named by its title alone: a person reads the line, and an id says nothing to them."""
    found = read_cache.one(conn, _NAMED, (blocker_id,))
    if not found:
        return UNNAMED
    title = str(found[2] or "").strip()
    named = ref({"id": found[0], "number": found[1], "prefix": found[5]}) if found[1] is not None else ""
    task = f"{named} {title}".strip() or ref({"id": found[0]})
    if found[4] != "open":
        return RELEASED_LINE.format(task=task)
    said = LINE.format(task=task, stage="")
    return said + str(found[3]) if found[3] else said.removesuffix(", in ")


_BLOCKING = (
    "SELECT d.to_task, d.from_task, w.number, d.created_at FROM task_relations d JOIN tasks w ON w.id = d.from_task "
    "WHERE d.to_task IN (SELECT value FROM json_each(?)) AND d.kind = 'depends_on' AND w.status = 'open' "
    "ORDER BY d.created_at, d.rowid"
)


def blocking(conn: "sqlite3.Connection", task_ids: Iterable[str]) -> dict[str, list[tuple[str, object, str]]]:
    """{task id: [(dependent id, its number, since)]}: the open tasks each of these blocks ("Blocks #307, #308"), oldest
    dependency first, in one statement however many. Read once a snapshot for each task, whoever asks: a caller leaves
    out the dependents its reader may not open."""
    import json

    ids = sorted({str(t) for t in task_ids if t})
    values = read_cache.cache(conn)
    kept: dict[Any, Any] = {} if values is None else values
    unread = [task_id for task_id in ids if ("blocking", task_id) not in kept]
    if unread:
        out: dict[str, list[tuple[str, object, str]]] = {task_id: [] for task_id in unread}
        for found in conn.execute(_BLOCKING, (json.dumps(unread),)):
            out[str(found[0])].append((str(found[1]), found[2], str(found[3])))
        kept.update({("blocking", task_id): found for task_id, found in out.items()})
    return {task_id: list(kept[("blocking", task_id)]) for task_id in ids}


def dependents(conn: "sqlite3.Connection", task_id: str) -> list[str]:
    """The tasks that depend on this one."""
    return [
        str(r[0])
        for r in conn.execute(
            "SELECT from_task FROM task_relations WHERE to_task=? AND kind=? ORDER BY created_at, rowid",
            (task_id, RELATION),
        )
    ]


def _depends_on(conn: "sqlite3.Connection", task_id: str) -> list[str]:
    return [
        str(r[0])
        for r in conn.execute(
            "SELECT to_task FROM task_relations WHERE from_task=? AND kind=? ORDER BY created_at, rowid",
            (task_id, RELATION),
        )
    ]


def already_met(conn: "sqlite3.Connection", later: Row, blocker: Row, until: str | None = None) -> bool:
    """True when `later` is open and `blocker` is already Done (and already in production when `until == 'released'`).
    Adding `depends_on` in this state is a harmless already-met no-op rather than a `task_ended` refusal."""
    if later.get("status") != "open" or blocker.get("status") != "done":
        return False
    if until == UNTIL:
        return bool(in_production(conn, str(blocker["id"])))
    return True


def check(conn: "sqlite3.Connection", actor: str, later: Row, blocker: Row, until: str | None = None) -> None:
    """Refuse a dependency that cannot hold: of a task that has ended, on one that has ended, or a loop (#304 already
    depends on #307, however far round). Until released, a Done task may be depended on while production does not run
    its release yet. The writer's rights are checked by the caller (task_relations.relate)."""
    from . import hubdb

    H: Any = hubdb
    E = _engine()
    said = named(conn, blocker["id"], ref(blocker))  # a refusal is kept on record: a private task is not named
    if until == UNTIL and blocker["status"] == "done":
        shipped = in_production(conn, str(blocker["id"]))
        if shipped == "":
            where = running(conn)[1] or "the repository"
            H.refuse(
                conn,
                actor,
                "task_ended",
                capital(
                    f"{said} merged nothing into {where}, whose release this server runs: until released cannot "
                    "wait for it. Another product's release is not seen here: snooze to the date you will look again."
                ),
            )
        if shipped is not None:
            ended = capital(f"{said} is in production already: there is nothing to wait for")
            H.refuse(conn, actor, "task_ended", ended)
        blocker = {**blocker, "status": "open"}
    for row, what in ((later, "The task"), (blocker, capital(said))):
        if row["status"] != "open":
            H.refuse(conn, actor, "task_ended", f"{what} has ended: there is nothing to wait for")
    path = _path(conn, str(blocker["id"]), str(later["id"]))
    if path:
        names = " → ".join(named(conn, t, ref(E.task(conn, t) or {"id": t})) for t in [str(later["id"]), *path])
        H.refuse(
            conn,
            actor,
            "kind",
            f"That would make a loop ({names}): {said} already depends on {named(conn, later['id'], ref(later))}.",
        )


def _path(conn: "sqlite3.Connection", start: str, goal: str) -> list[str]:
    """The tasks from `start` to `goal` along "depends on", both ends included, or [] when there is no such path."""
    back: dict[str, str | None] = {start: None}
    frontier = [start]
    while frontier:
        nxt: list[str] = []
        for tid in frontier:
            for other in _depends_on(conn, tid):
                if other in back:
                    continue
                back[other] = tid
                if other == goal:
                    out = [goal]
                    cursor = back[goal]
                    while cursor is not None:
                        out.append(cursor)
                        cursor = back[cursor]
                    return list(reversed(out))
                nxt.append(other)
        frontier = nxt
    return []


def release(conn: "sqlite3.Connection", ended_id: str, by: str) -> int:
    """`ended_id` ended: each dependency on it comes off, with a history row on both tasks, so a dependency holds only
    until its task first ends (reopening that task blocks nothing again). A dependency until released on a Done task
    stays while production does not run its release (`in_production`; `on_release` takes it off then). Then each task
    that depended on it and has no open dependency left moves on, or its owner is woken once (`release_one`). Returns
    how many were released."""
    found: Any = conn.execute("SELECT number, status FROM tasks WHERE id=?", (ended_id,)).fetchone()
    done = bool(found and found[1] == "done")
    named = ref({"id": ended_id, "number": found[0] if found else None})
    waiting = dependents(conn, ended_id)
    held: set[str] = set(_until_released(conn, ended_id)) if done else set()
    shipped = in_production(conn, ended_id) if held else None
    if shipped is None:  # they stay blocked until production runs its release (on_release)
        waiting = [task_id for task_id in waiting if task_id not in held]
    _off(conn, waiting, ended_id, by, "it ended")
    said = named_line(conn, DONE if done else CLOSED, ended_id, named)  # kept: named only if not private
    live = named_line(conn, IN_PRODUCTION, ended_id, named, version=shipped) if shipped else said
    return sum(release_one(conn, task_id, ended_id, live if task_id in held else said) for task_id in waiting)


def _off(conn: "sqlite3.Connection", waiting: list[str], ended_id: str, by: str, note: str) -> None:
    from . import task_relations

    TR: Any = task_relations  # untyped module
    for task_id in waiting:
        conn.execute(
            "DELETE FROM task_relations WHERE from_task=? AND to_task=? AND kind=?", (task_id, ended_id, RELATION)
        )
        TR._history(conn, by, task_id, ended_id, RELATION, False, note)


def _until_released(conn: "sqlite3.Connection", task_id: str) -> list[str]:
    return [
        str(r[0])
        for r in conn.execute(
            "SELECT from_task FROM task_relations WHERE to_task=? AND kind=? AND until=? ORDER BY created_at, rowid",
            (task_id, RELATION, UNTIL),
        )
    ]


# ----------------------------------------------------------------------------- until released
def running(conn: "sqlite3.Connection") -> tuple[str, str]:
    """(version, repository) of the release this server runs, as the last start-up saw it ("", "" before any)."""
    import json

    found = conn.execute("SELECT value FROM registry_metadata WHERE key=?", (RUNNING,)).fetchone()
    try:
        value: Any = json.loads(found[0]) if found else {}
    except ValueError:
        value = {}
    if not isinstance(value, dict):
        return "", ""
    saved: dict[str, Any] = cast("dict[str, Any]", value)
    return str(saved.get("version") or ""), str(saved.get("repo") or "")


def in_production(conn: "sqlite3.Connection", task_id: str) -> str | None:
    """Whether production runs a release that holds every merged PR of the task: the version it runs when it does, ""
    when nothing of the task merged into the repository production runs (nothing to wait for), None while a merge is in
    no release yet or in one newer than the running release. Each merge is looked for in the repo its pipeline's In a
    release reads (item_sources.github.release_reads: the `release_repo` setting, else the PR's own). A release holds a
    merge when its saved history holds the merge commit (item_sources.github.release_of, pre-releases counted, as
    stage_inputs reads it); it runs in production when its tag is the running version or older (releases.parse: rc.10
    after rc.9)."""
    from . import releases
    from .item_sources import github as G

    GS: Any = G
    RL: Any = releases  # untyped module
    version, repo = running(conn)
    have = RL.parse(version)
    held: list[str] = []
    for wait in GS.release_reads(conn, task_id):
        if repo and str(wait["repo"]).lower() != repo.lower():
            continue  # another product's code: this server's release never holds it
        release: Row | None = GS.release_of(conn, str(wait["repo"]), str(wait["sha"]), prereleases=True)
        tag = RL.parse(release["tag"]) if release else None
        if not (have and tag and tag <= have):
            return None
        held.append(str(release["tag"]) if release else "")
    return version if held else ""


def on_release(conn: "sqlite3.Connection", version: str, repo: str) -> list[str]:
    """Start-up: record the release this server runs (`version`, of `repo`, from releases.version and the release
    manifest), then take off each dependency until released whose task is Done and whose merged PRs that release holds
    (`in_production`), and release each task that waited on it (`release_one`: it moves on, or its owner is woken once,
    "#304 is in production: it runs 0.6.0-rc.10"). Every start-up checks, and so does the background re-read when it
    finds a release holding a merge of the Done task (`released_now`); a dependency that came off is not there to wake
    anyone twice. Returns the tasks released."""
    import json

    conn.execute(
        "INSERT OR REPLACE INTO registry_metadata VALUES(?,?)",
        (RUNNING, json.dumps({"version": version, "repo": repo})),
    )
    return _ship(conn, None, version)


def held_blockers(conn: "sqlite3.Connection") -> list[str]:
    """The Done tasks an open task still depends on until released: whose releases the background re-read keeps
    reading after Done (item_sources.github._release_waits), so a task that reached Done before its release was read
    does not keep its dependent blocked for good."""
    return [
        str(r[0])
        for r in conn.execute(
            "SELECT DISTINCT d.to_task FROM task_relations d JOIN tasks b ON b.id = d.to_task "
            "JOIN tasks w ON w.id = d.from_task WHERE d.kind = ? AND d.until = ? AND b.status = 'done' "
            "AND w.status = 'open' ORDER BY d.to_task",
            (RELATION, UNTIL),
        )
    ]


def released_now(conn: "sqlite3.Connection", blocker_id: str) -> list[str]:
    """The re-read just found a release holding a merge of `blocker_id` (Done, depended on until released): if the
    release production runs (as the last start-up saw it) now holds all its merges, release what waits on it, as
    `on_release` does. Returns the tasks released."""
    return _ship(conn, blocker_id, running(conn)[0])


def _ship(conn: "sqlite3.Connection", blocker: str | None, version: str) -> list[str]:
    found = conn.execute(
        "SELECT d.from_task, d.to_task, b.number FROM task_relations d JOIN tasks b ON b.id = d.to_task "
        "WHERE d.kind = ? AND d.until = ? AND b.status = 'done' AND (? IS NULL OR d.to_task = ?) "
        "ORDER BY d.created_at, d.rowid",
        (RELATION, UNTIL, blocker, blocker),
    ).fetchall()
    shipped: dict[str, str | None] = {}
    out: list[str] = []
    for task_id, blocker_id, number in found:
        blocker_id = str(blocker_id)
        if blocker_id not in shipped:
            shipped[blocker_id] = in_production(conn, blocker_id)
        if shipped[blocker_id] is None:
            continue
        named = ref({"id": blocker_id, "number": number})
        if shipped[blocker_id]:
            note = "its release runs in production"
            said = named_line(conn, IN_PRODUCTION, blocker_id, named, version=version)
        else:
            repo = running(conn)[1] or "the repository"
            note = "it merged nothing to release here"
            said = named_line(conn, NOTHING_HERE, blocker_id, named, repo=repo)
        _off(conn, [str(task_id)], blocker_id, str(_engine().SYSTEM), note)
        if release_one(conn, str(task_id), blocker_id, said):
            out.append(str(task_id))
    return out


def deleted(conn: "sqlite3.Connection", task_id: str, number: object, by: str) -> int:
    """`task_id` is being deleted: each dependency on it comes off (a history row on the task that waited), and each
    task left with no open dependency moves on, or its owner is woken once, "#304 was deleted". Call it before the
    relation rows go."""
    from . import hubdb

    H: Any = hubdb
    waiting = dependents(conn, task_id)
    for waiter in waiting:
        conn.execute(
            "DELETE FROM task_relations WHERE from_task=? AND to_task=? AND kind=?", (waiter, task_id, RELATION)
        )
        H._task_event(conn, waiter, by, RELATION, task_id, None, "it was deleted")
    said = named_line(conn, DELETED, task_id, ref({"id": task_id, "number": number}))
    return sum(release_one(conn, waiter, task_id, said) for waiter in waiting)


def restores(conn: "sqlite3.Connection", row: Row, restored_id: str) -> bool:
    """Whether a trashed dependency goes back with the task restored from the trash. A dependency on that task does not:
    the tasks that waited on it were released when it was deleted (`deleted`), and their owners may have moved on.
    One of that task on another goes back only while the other is still open: a dependency holds until its task first
    ends."""
    if str(row["to_task"]) == restored_id:
        return False
    found = conn.execute("SELECT status FROM tasks WHERE id=?", (row["to_task"],)).fetchone()
    return bool(found) and found[0] == "open"


def unlinked(conn: "sqlite3.Connection", task_id: str, blocker_id: str, by: str) -> int:
    """`by` took the dependency of `task_id` on `blocker_id` off (task_relations.relate): what the blocker's end does
    (`release_one`), "#304 no longer blocks this task", on the same wake key, so the owner hears of that blocker once a
    visit however it stops blocking. The owner bot that took it off itself is not woken: it knows. 1 when released."""
    row: Row | None = _engine().task(conn, task_id)
    if not row:
        return 0
    found: Any = conn.execute("SELECT number FROM tasks WHERE id=?", (blocker_id,)).fetchone()
    said = named_line(conn, UNLINKED, blocker_id, ref({"id": blocker_id, "number": found[0] if found else None}))
    return release_one(conn, task_id, blocker_id, said, tell=row.get("owner_id") != by)


def _stage_meets_threshold(
    conn: "sqlite3.Connection", blocker_stage: Row | None, pipeline_id: str, threshold_id: str | None
) -> bool:
    """Whether `blocker_stage` clears a stage's `unblock_when_blocker_at` threshold in `pipeline_id`."""
    if not blocker_stage or not threshold_id:
        return False
    if (
        blocker_stage.get("pipeline_id") != pipeline_id
        or blocker_stage.get("kind") != "work"
        or blocker_stage.get("side")
        or blocker_stage.get("retired_at")
    ):
        return False
    threshold: Row | None = _engine().stage(conn, threshold_id)
    if (
        not threshold
        or threshold.get("pipeline_id") != pipeline_id
        or threshold.get("kind") != "work"
        or threshold.get("side")
        or threshold.get("retired_at")
    ):
        return False
    return int(blocker_stage["position"]) >= int(threshold["position"])


def on_stage(conn: "sqlite3.Connection", blocker_id: str, old_stage: Row | None, new_stage: Row | None) -> int:
    """`blocker_id` moved between work stages (or pipelines) while staying open. For each open task that depends on it
    and sits in a stage with `unblock_when_blocker_at`: if this move newly cleared the threshold and no other blocker
    holds it, move it on or wake its owner once; if this move re-blocked it (e.g. moved back or to a side stage), drop
    stale wakes and sync its wait span. Returns how many dependents were newly released."""
    waiting = dependents(conn, blocker_id)
    if not waiting:
        return 0
    E = _engine()
    blocker_row: Row | None = E.task(conn, blocker_id)
    if not blocker_row or blocker_row["status"] != "open":
        return 0
    blocker_ref = ref(blocker_row)
    blocker_visit = str((blocker_row.get("visit") or {}).get("id") or "")
    stage_name = str((new_stage or {}).get("name") or "")
    released = 0
    for task_id in waiting:
        row: Row | None = E.task(conn, task_id)
        if not row or row["status"] != "open" or not row.get("visit"):
            continue
        stage: Row = row.get("stage") or {}
        threshold_id = str(stage.get("unblock_when_blocker_at") or "") or None
        if not threshold_id:
            continue
        pid = str(row.get("pipeline_id") or "")
        was_cleared = _stage_meets_threshold(conn, old_stage, pid, threshold_id)
        now_cleared = _stage_meets_threshold(conn, new_stage, pid, threshold_id)
        if not was_cleared and now_cleared:
            said = named_line(conn, REACHED_STAGE, blocker_id, blocker_ref, stage=stage_name)
            wake_key = f"{WAKE}:{blocker_id}:stage:{blocker_visit}" if blocker_visit else f"{WAKE}:{blocker_id}"
            released += release_one(conn, task_id, blocker_id, said, wake_key=wake_key)
        elif was_cleared and not now_cleared:
            E.changed(conn, task_id, E.SYSTEM)
            E._drop_stale(conn, task_id)
    return released


def on_pipeline_change(conn: "sqlite3.Connection", pipeline_id: str) -> int:
    """A pipeline's stage blocker thresholds or stage order changed: re-evaluate open tasks in `pipeline_id` that have
    dependencies, releasing any that are now unblocked and syncing any that became blocked."""
    E = _engine()
    rows = conn.execute(
        "SELECT DISTINCT t.id FROM tasks t "
        "JOIN task_relations d ON d.from_task = t.id AND d.kind = ? "
        "WHERE t.pipeline_id = ? AND t.status = 'open' ORDER BY t.created_at, t.id",
        (RELATION, pipeline_id),
    ).fetchall()
    released = 0
    for (raw_id,) in rows:
        task_id = str(raw_id)
        row: Row | None = E.task(conn, task_id)
        if not row or row["status"] != "open" or not row.get("visit"):
            continue
        if _open_of(conn, [task_id])[task_id]:
            E._drop_stale(conn, task_id)
            continue
        stage: Row = row.get("stage") or {}
        threshold_id = str(stage.get("unblock_when_blocker_at") or "")
        if not threshold_id:
            continue
        said = STAGE_THRESHOLD_CHANGED.format(stage=stage.get("name") or "this stage")
        released += release_one(
            conn, task_id, threshold_id, said, wake_key=f"{WAKE}:stage:{stage.get('id')}:{threshold_id}"
        )
    return released


def release_one(
    conn: "sqlite3.Connection",
    task_id: str,
    ended_id: str,
    said: str,
    *,
    tell: bool = True,
    wake_key: str | None = None,
) -> int:
    """One task whose dependency `ended_id` came off (or cleared its stage's threshold). Still blocked by another:
    nothing, and nobody is woken. Else it moves on if everything is met and there is room; if not, its owner is woken
    once with `said` (unless not `tell`). A move the engine refuses is logged and the owner is told instead: a
    dependent never stops its blocker from moving or ending. 1 when it was released."""
    E = _engine()
    row: Row | None = E.task(conn, task_id)
    if not row or row["status"] != "open" or not row.get("visit"):
        return 0
    if _open_of(conn, [task_id])[task_id]:
        return 0
    E.changed(conn, task_id, E.SYSTEM)
    from . import hubdb

    H: Any = hubdb
    try:
        conn.execute("SAVEPOINT depends_release")
        moved = E.advance(conn, task_id)
        conn.execute("RELEASE depends_release")
    except H.Refused as refused:  # advance logged it (task_engine.log_refused_move)
        conn.execute("ROLLBACK TO depends_release")
        conn.execute("RELEASE depends_release")
        LOG.info("dependency released %s but its move was refused: %s", task_id, refused)
        moved = None
    if moved:
        return 1
    if tell:
        E.tell_owner(conn, task_id, said, wake_key or f"{WAKE}:{ended_id}")
    return 1
