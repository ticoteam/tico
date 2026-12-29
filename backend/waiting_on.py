# pyright: strict
"""Whose turn a task is (docs/dev/pipelines-v3.md, "Whose turn it is: the ten states of an open task").

    waiting_on(conn, task_id) -> list[Wait]

One read. Every screen, every bot, the never-stuck check and Health call it; none of them works a task's state out for
itself. The list is in headline order, so the first entry is what a row shows and the task page lists the rest. It is
never empty for an open task, and empty for one that is Done or Closed. It reads tables only: no GitHub, no Jev, no
computer.

The ten states, in headline order:

    snoozed   someone set the task aside
    person    a requirement names them, a bot asked them, or the task is theirs
    paused    it is a bot's turn and the bot cannot run
    bot       a requirement is not met and a bot has it
    jev       Jev is checking a page
    github    checks are running, the PR is queued, or it merged and waits for a release
    tasks     tasks it filed are still open, a task it depends on ("Blocked by #304"), or one it merges after
    room      everything is met and the next stage is full
    pick      its stage picks from several bots and every one is at its limit (backend/stage_pick.py)
    by_hand   it sits in a stage that tasks leave by hand
"""

import json
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from itertools import chain
from typing import TYPE_CHECKING, Any, TypeVar

from . import (
    hubdb_core,
    merge_order,
    pipeline_rights,
    pr_conflicts,
    read_cache,
    task_depends,
)
from . import task_wakes
from . import task_engine as E
from . import task_requirements as R

if TYPE_CHECKING:
    import sqlite3

Row = dict[str, Any]

# hubdb_core is untyped: its actor helpers get their types here.
_core: Any = hubdb_core
actor_id: Callable[[object], str] = _core.actor_id
human_actor: Callable[[object], str] = _core.human_actor
is_bot: Callable[[object], bool] = _core.is_bot
is_human: Callable[[object], bool] = _core.is_human

SNOOZED, PERSON, PAUSED, BOT, JEV, SOURCE, TASKS, ROOM, PICK, BY_HAND = STATES = (
    "snoozed",
    "person",
    "paused",
    "bot",
    "jev",
    "source",
    "tasks",
    "room",
    "pick",  # a stage's "One of several" has nobody free yet: "Waiting for a free Reviewer" (backend/stage_pick.py)
    "by_hand",
)
_ORDER = {state: at for at, state in enumerate(STATES)}


@dataclass(frozen=True)
class Wait:
    """One thing a task waits on. `who` is an actor for `person`, `paused` and `bot`, a task id for `tasks`, the stage
    id for `room` and `by_hand`, whoever snoozed it for `snoozed`, and None for `jev` and `github`. `line` is one
    sentence. `until` is a snooze's end, where it has one. `ask` is set when a requirement names who it waits on (an
    OK or an answer); without it the wait is the task's own work, which whoever has the task has. `about` is the task
    it filed whose title (or why it was closed) the line says: it never leaves the server (`view`), and a reader who
    may not open that task is not told them (`unnamed`). `fix` is set on a Paused wait a person fixes before any bot
    can act (a requirement's `Standing.fix`, such as Connect GitHub): where they fix it. Nobody is woken for it. `href`
    is the page that shows a Paused bot's cause (task_wakes.cause_href: Settings > Computers for a bot with no computer,
    Billing when out of credit), for a link beside the line; it changes nothing about who is woken. `share` is who a
    private task waits on to be let in (the next stage's owner, or someone it asks, who can't see it): the person who
    has the task lets exactly them see it from their Needs you card (task #392; task_calls.task_let_see)."""

    state: str
    who: str | None = None
    line: str = ""
    requirement_id: str | None = None
    since: str | None = None
    until: str | None = None
    ask: bool = False
    about: str | None = None
    fix: str | None = None
    href: str | None = None
    share: tuple[str, ...] | None = None
    shared: bool = False  # an ask of one approver of a page several people approve (`of`); never leaves the server
    shots: tuple[tuple[str, str], ...] | None = (
        None  # (key, name) of each paid shot it asks to reconcile (`with_shots`)
    )


# What a reader who may not open a task this one filed is told of it (`unnamed`).
SUB_TASK = "A sub-task"
SUB_TASK_OPEN = "A sub-task is not finished"
SUB_TASK_CLOSED = "A sub-task was closed"

Said = TypeVar("Said", Wait, R.Standing)


def unnamed(said: Said, shown: Callable[[str], bool]) -> Said:
    """A wait or a requirement's standing as said to a reader who may open only the tasks `shown` says yes to. Its
    line may come from a task this one filed (`about`: its title, or why it was closed). To anyone who may not open
    that task it says only that a sub-task is open or was closed: never its title, its id or the reason. The one rule
    for every read and every wake that says what a task waits on (docs/dev/pipelines-v3.md, "Private tasks. Same
    engine. Who can see them doesn't change.")."""
    if not said.about or shown(said.about):
        return said
    if isinstance(said, Wait):
        if said.state == TASKS and merge_order.is_order_wait(said.requirement_id):
            return replace(said, who=None, line=merge_order.UNNAMED, about=None)
        if said.state == TASKS and task_depends.is_wait(said.requirement_id):
            # its id is the blocker's too (task_depends.wait_id): only the dependent's part is said
            kept = ":".join(str(said.requirement_id).split(":")[:2])
            return replace(said, who=None, line=task_depends.UNNAMED, about=None, requirement_id=kept)
        if said.state == TASKS:
            return replace(said, who=None, line=SUB_TASK, about=None)
        return replace(said, line=SUB_TASK_CLOSED, about=None)
    if said.state == R.WAITING and merge_order.is_order(said.requirement):
        return replace(said, on=None, line=merge_order.UNNAMED, about=None)
    if said.state == R.WAITING and said.requirement.get("condition") == "pr_merged":
        return replace(said, line=merge_order.NOT_QUEUED_UNNAMED, about=None)  # still GitHub's: held after a task
    if said.state == R.WAITING:
        return replace(said, on=None, line=SUB_TASK_OPEN, about=None)
    return replace(said, line=SUB_TASK_CLOSED, about=None)


def view(wait: Wait, shown: Callable[[str], bool]) -> Row:
    """A wait as JSON for a reader (`unnamed`), without `about`: which task a line came from is the server's. `href` only
    when the line has a page to fix it on."""
    out = asdict(unnamed(wait, shown))
    fix = out.pop("fix")
    del out["about"], out["shared"]
    # A Paused wait a person fixes first (Connect GitHub) links to that fix, as its Needs you item does.
    out["href"] = fix or out["href"]
    if out["href"] is None:
        del out["href"]
    if out["share"] is None:
        del out["share"]
    else:
        out["share"] = list(out["share"])
    if out["shots"] is None:
        del out["shots"]
    else:
        out["shots"] = [{"key": key, "name": name} for key, name in out["shots"]]
    return out


def person_for(conn: "sqlite3.Connection", row: Row) -> str | None:
    """The person a task falls to when no bot can take it further: the task's holder where that is a person, else its assignee where that is a person (who it is for, whoever holds this stage),
    else the pipeline's Manager where that is a person, else the first person
    above its Manager on the org chart (C16), else the company owner, else the person who has been here longest.
    Anyone on the way who left, was removed or cannot sign in is skipped, and on a private task anyone who cannot read
    it. A private task then falls to whoever asked for it, else a person on its reader list, a group's by its members
    now (`H.reader_actors`). None only when nobody can sign in, or nobody who can reads it. A Monitor's ask asks this
    same person (the Quiet floor, never_stuck.quiet_floor, never asks a person).
    One person's Needs you reads only `candidates`: a new way this names a person must be added there."""
    from . import hubdb

    H: Any = hubdb
    if not H.task_private(conn, row):
        return next(_people_for(conn, row), None)
    # A private task falls only to a person who may read it already: the engine never adds a reader. None when no
    # person on the way reads it (never_stuck: held, and counted in Health without naming it).
    found = (
        who for who in chain(_people_for(conn, row), _readers(conn, row)) if H.task_private_readable(conn, who, row)
    )
    return next(found, None)


def _readers(conn: "sqlite3.Connection", row: Row) -> Iterator[str]:
    """The people on a private task's reader list who can act, each group by its members now, in a stable order. Read
    only once the ladder's own people are passed over."""
    from . import hubdb

    H: Any = hubdb
    if "readers" not in row:
        found = conn.execute("SELECT readers FROM tasks WHERE id=?", (row["id"],)).fetchone()
        row = {**row, "readers": found[0] if found else None}
    for person in sorted(who for who in H.reader_actors(conn, row) if is_human(who)):
        if R.active_person(conn, person):
            yield str(person)


def _people_for(conn: "sqlite3.Connection", row: Row) -> Iterator[str]:
    """`person_for`'s people in order, each one that can act and each once; read lazily, so the first one costs only
    its own read. The ladder is whoever works it (the holder, as `holder` reads it without its fallback to this ladder:
    the owner, else the pipeline's Manager while it has no owner; then the assignee, who the task is for), the
    pipeline's Manager, the first person above the Manager on the org chart, then the company's person. A step that is
    empty, cannot act, is a bot or names someone already named passes to the next one."""
    seen: set[str] = set()
    for found in _ladder_steps(conn, row):
        if found not in seen:
            seen.add(found)
            yield found


def _ladder_steps(conn: "sqlite3.Connection", row: Row) -> Iterator[str]:
    pipe: Row = row.get("pipeline") or {}
    manager = pipe.get("manager_id")
    for found in (row.get("owner_id") or manager, row.get("assignee_id"), manager):
        if R.active_person(conn, found):
            yield str(found)
    # C16: then the first person above the Manager on the org chart, now; with none, the company's owner. Not the
    # person whose computer a bot runs on (that person fixes a bot that cannot run).
    above = manager_above(conn, manager)
    if above:
        yield above
    fallback = company_person(conn)
    if fallback:
        yield fallback
    # Only a private task gets this far (person_for skips who cannot read it): whoever asked for it reads it.
    if R.active_person(conn, row.get("requester_id")):
        yield str(row["requester_id"])


def person_above(conn: "sqlite3.Connection", bot: object, *, skip_inactive: bool = True) -> str | None:
    """The first person above a bot on the current org chart (people.org_parent: its `reports_to`, else its team's
    group or lead, else the founder) who can act; one who cannot is passed over for the next one up. None for anything
    that is not a bot, or when nobody above it can act. `skip_inactive=False` gives the first person on the chart as
    it stands, whether or not they can act: rights go to that person alone, never to whoever is next up."""
    return _first_above(conn, "bot", actor_id(bot), skip_inactive) if is_bot(bot) else None


def manager_above(conn: "sqlite3.Connection", manager: object) -> str | None:
    """The first person above a pipeline's Manager on the org chart who can act: above a bot as `person_above` reads
    it, above a person by their own `reports_to`. None when the Manager is empty or nobody above it can act."""
    if is_bot(manager):
        return person_above(conn, manager)
    return _first_above(conn, "person", actor_id(manager)) if is_human(manager) else None


def _first_above(conn: "sqlite3.Connection", kind: str, start: str, skip_inactive: bool = True) -> str | None:
    from . import hubdb, people, views

    # Untyped modules: their reads get their types here.
    H: Any = hubdb
    P: Any = people
    V: Any = views
    roster: Row = V.roster(conn, shared=True)
    entries: Row = V.entries(conn, shared=True)
    archived = H.archived_bots(conn)
    groups: Row = roster.get("org_groups") or {}
    node: str = P.org_parent(kind, start, roster, entries, archived, True)
    seen: set[str] = set()
    while node and node not in seen:
        seen.add(node)
        kind, _, ident = node.partition(":")
        if kind == "p":
            if not skip_inactive or R.active_person(conn, human_actor(ident)):
                return human_actor(ident)
            node = P.org_parent("person", ident, roster, entries, archived, True)
        elif kind == "g":
            group: Row = groups.get(ident) or {}
            node = f"p:{group['reports_to']}" if group.get("reports_to") else ""
        else:
            node = P.org_parent("bot", ident, roster, entries, archived, True)
    return None


def company_person(conn: "sqlite3.Connection") -> str | None:
    """The person the company falls back on: its owner while they can act, else the person who has been here longest
    (first on the roster, then anyone else in `humans` by id), so the choice is stable. None only when nobody can
    sign in. A Needs you build asks it for each task's ladder: within one read snapshot it is read once (read_cache)."""
    return read_cache.value(conn, ("company_person",), lambda: _company_person(conn), shared=True)


def _company_person(conn: "sqlite3.Connection") -> str | None:
    owner = pipeline_rights.company_owner(conn)
    if R.active_person(conn, owner):
        return owner
    roster = [
        str(found[0])
        for found in conn.execute(
            "SELECT json_extract(p.value, '$.id') FROM registry_metadata m, "
            "json_each(CASE WHEN json_valid(m.value) THEN m.value ELSE '{}' END, '$.people') p "
            "WHERE m.key='people' AND json_extract(p.value, '$.id') IS NOT NULL ORDER BY CAST(p.key AS INTEGER)"
        ).fetchall()
    ]
    rest = [str(found[0]) for found in conn.execute("SELECT id FROM humans ORDER BY id").fetchall()]
    for person in [*roster, *(p for p in rest if p not in roster)]:
        if R.active_person(conn, human_actor(person)):
            return human_actor(person)
    return None


def _bot_owner(conn: "sqlite3.Connection", bot: object) -> str | None:
    """The person who owns a bot, as an actor, while they are still here. None for a bot with no owner, one whose owner
    left, or anything that is not a bot."""
    if not is_bot(bot):
        return None
    found = read_cache.one(conn, _OWNER_SQL, (actor_id(bot),))  # `_blocked_bots` reads every bot's together
    owner_id = found["owner_id"] if found else None  # by name: Health primes this statement with whole bot_config rows
    if not owner_id:
        return None
    owner = str(owner_id) if is_human(owner_id) else human_actor(owner_id)
    return owner if R.active_person(conn, owner) else None


_OWNER_SQL = "SELECT owner_id FROM bot_config WHERE bot=?"


def holder(conn: "sqlite3.Connection", row: Row) -> str | None:
    """Who has the task's own work now, as an actor: the owner. A stalled task stays with its owner: its Monitors
    (the Stuck check, backend/stage_rule_timers.py) and the Quiet floor (backend/never_stuck.py) tell someone. A
    task with no owner is its pipeline manager's to hand out, unless it is a private task the manager bot may not read:
    then, as for a person who left or was removed, it falls to `person_for`. Never None while the company has a person.
    One person's Needs you reads only `candidates`: a new way this names a person must be added there."""
    from . import hubdb

    H: Any = hubdb
    pipe: Row = row.get("pipeline") or {}
    manager = pipe.get("manager_id")
    if is_human(row.get("owner_id")):
        return row["owner_id"] if R.active_person(conn, row["owner_id"]) else person_for(conn, row)
    if not row.get("owner_id"):
        if is_bot(manager) and (not H.task_private(conn, row) or H.task_private_readable(conn, manager, row)):
            return manager
        return manager if R.active_person(conn, manager) else person_for(conn, row)
    return row["owner_id"]


def _bound(conn: "sqlite3.Connection", requirement_id: str) -> bool:
    from . import task_asks

    return task_asks.bound(conn, requirement_id)


def _shown(conn: "sqlite3.Connection", row: Row, viewer: str, waits: list[Wait]) -> Callable[[str], bool]:
    """Whether `viewer` may open a task `row` filed, or another one these waits name (task_calls.hidden_named), for
    `unnamed`."""
    from . import task_calls

    hidden = set(task_calls.hidden_named(conn, row, viewer, [wait.about for wait in waits]))
    return lambda task_id: task_id not in hidden


def _private_line() -> str:
    from . import task_asks

    return task_asks.PRIVATE_LINE


def _turn(
    conn: "sqlite3.Connection",
    row: Row,
    who: str | None,
    line: str,
    requirement_id: str | None = None,
    since: str | None = None,
    ask: bool = False,
    seen: dict[str, str | None] | None = None,
    about: str | None = None,
    shown: bool = False,
) -> Wait:
    """The wait for something `who` has to do: a person's turn, a bot's turn, or Paused when that bot cannot run. A
    Paused wait's line is the cause as a sentence: "Builder has no computer". `shown`: see `of`."""
    if not who or is_human(who):
        return Wait(PERSON, who, line, requirement_id, since, ask=ask, about=about)
    stopped = task_wakes.shown_cause(conn, row["id"], who, seen) if shown else task_wakes.cannot_run(conn, who, seen)
    cause = stopped or task_wakes.task_cause(conn, row["id"], who)
    if cause:
        from . import holds

        limited = cause == task_wakes.RATE_LIMITED
        return Wait(
            PAUSED,
            who,
            task_wakes.cause_line(conn, who, cause),
            requirement_id,
            since,
            holds.task_limited_until(conn, row["id"], str(actor_id(who))) if limited else None,
            ask=ask,
            href=task_wakes.cause_href(cause),
        )
    return Wait(BOT, who, line, requirement_id, since, ask=ask, about=about)


def asked_of(conn: "sqlite3.Connection", row: Row, standing: R.Standing) -> list[str]:
    """Everyone a waiting OK or answer is asked of now: who it waits on. A page that names several approvers
    (`R.approvers`) is asked of every one of them who can still act, and the first answer settles it for all; with
    none left, of the company's owner or an Admin (`admin_person`), and Health says so (`unanswerable_pages`). Empty when it
    names nobody: the task's person has it (`person_for`). Read again when an answer is written, so an approver taken
    off the list since they looked can no longer answer."""
    requirement = standing.requirement
    if not R.shared(requirement):
        return [standing.on] if standing.on else []
    visit: Row = row.get("visit") or {}
    eligible = R.people_of(conn, requirement, str(visit.get("id") or ""))
    if standing.on is None:
        fallback = admin_person(conn)
        return [fallback] if fallback else []
    return eligible if standing.on in eligible else [standing.on]


def admin_person(conn: "sqlite3.Connection") -> str | None:
    """Who answers a page whose approvers have all gone: the company's owner while they can act, else the first Admin
    who can (access.owner_and_admin_emails, in its order), never an ordinary member. None when nobody can."""
    return read_cache.value(conn, ("admin_person",), lambda: _admin_person(conn), shared=True)


def _admin_person(conn: "sqlite3.Connection") -> str | None:
    from . import access

    for email in access.owner_and_admin_emails(conn):
        found = conn.execute("SELECT id FROM humans WHERE lower(email)=? ORDER BY id LIMIT 1", (email,)).fetchone()
        if found and R.active_person(conn, human_actor(found[0])):
            return human_actor(found[0])
    return None


def tell(conn: "sqlite3.Connection", people: Iterable[object]) -> None:
    """Move these people's Needs you: one `needs` change each, as the change log's triggers write (backend/events.py),
    for what a trigger cannot see: a stage's approvers edited, or the owner or Admin standing in for them."""
    from . import hubdb

    for who in sorted({str(p) for p in people if is_human(p)}):
        conn.execute(
            "INSERT INTO changes(topic,kind,subject_id,created_at) VALUES('needs','ask',?,?)", (who, hubdb.now())
        )


def tell_asked(conn: "sqlite3.Connection", visit: Row | None) -> None:
    """What a visit's shared page asks changed (an answer, a page attached or judged, the visit left): each of its
    approvers is told, and the owner or Admin standing in when none of them can act (`asked_of`). Called from the
    writes that change it: task_engine.changed, _open_visit and _close_visit."""
    if not visit or not visit.get("id"):
        return
    found = _dicts(
        conn.execute(
            "SELECT * FROM requirements WHERE person_ids IS NOT NULL AND withdrawn_at IS NULL "
            "AND (stage_id=? OR visit_id=?)",
            (visit.get("stage_id"), visit["id"]),
        )
    )
    told: list[object] = [who for r in found for who in R.approvers(r)]
    if any(not R.people_of(conn, r, str(visit["id"])) for r in found):
        told.append(admin_person(conn))
    tell(conn, told)


def unanswerable_pages(conn: "sqlite3.Connection") -> list[Row]:
    """The page approvals on a stage, or an open visit, whose approvers (`R.approvers`) are all gone: each is asked of
    the company's person instead (`asked_of`). For Health."""
    listed = _dicts(conn.execute(_SHARED_PAGES_SQL))
    return [r for r in listed if not any(not is_human(who) or R.active_person(conn, who) for who in R.approvers(r))]


# The page approvals that name a list of approvers, on a live stage of a live pipeline or on an open visit of an open
# task.
_SHARED_PAGES_SQL = (
    "SELECT r.* FROM requirements r LEFT JOIN stages s ON s.id = r.stage_id "
    "LEFT JOIN pipelines p ON p.id = s.pipeline_id LEFT JOIN visits v ON v.id = r.visit_id "
    "LEFT JOIN tasks t ON t.id = v.task_id WHERE r.person_ids IS NOT NULL AND r.withdrawn_at IS NULL "
    "AND ((s.id IS NOT NULL AND s.retired_at IS NULL AND p.retired_at IS NULL) "
    "OR (v.id IS NOT NULL AND v.left_at IS NULL AND t.status = 'open')) ORDER BY r.created_at, r.id"
)


def locked_out(conn: "sqlite3.Connection", row: Row, standing: R.Standing) -> list[str]:
    """Everyone a shared page is asked of (`asked_of`) when not one of them may open this private task, else []: the
    one check behind both the sharing card (`of`) and the ladder handing the task to whoever can share it
    (`unreadable`)."""
    everyone = asked_of(conn, row, standing)
    return everyone if everyone and all(E.not_shared(conn, row, who) for who in everyone) else []


def unreadable(conn: "sqlite3.Connection", row: Row, standings: Iterable[R.Standing]) -> str | None:
    """Who an OK or an answer this private task waits on names, when they may not open it: a stage edited to ask them,
    or the task's readers narrowed since. Nobody is made a reader, and they are told nothing: the ask falls to the
    task's person (`person_for`), and the never-stuck check hands the task to that person at once."""
    from . import hubdb

    H: Any = hubdb
    if not H.task_private(conn, row):
        return None
    for standing in standings:
        named = standing.on if standing.state == R.WAITING and not standing.met else None
        if R.shared(standing.requirement):
            # Its approvers are asked one by one: it is shared with them only when none can open it (`of`).
            locked = locked_out(conn, row, standing) if standing.state == R.WAITING and not R.outside(named) else []
            if locked:
                return locked[0]
            continue
        if (
            named
            and not R.outside(named)
            and standing.requirement["kind"] in ("ok", "page")
            and not H.task_private_readable(conn, named, row)
        ):
            return named
    return None


def names_of(conn: "sqlite3.Connection", whom: Sequence[str]) -> str:
    """'Reviewer 1', 'Reviewer 1 and Other', 'A, B and C'."""
    from . import hubdb

    H: Any = hubdb
    names = [str(H.actor_name(conn, who)) for who in whom]
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def _share_line(conn: "sqlite3.Connection", whom: Sequence[str]) -> str:
    """Why a private task waits on its person, in their words (task #392): `whom` (asked, or the next step's) can't
    see it. Their card's button lets exactly them see it (`Wait.share`)."""
    return f"{names_of(conn, whom)} can't see this task"


_FILED_OPEN_SQL = (
    "SELECT l.visit_id, t.id, t.title FROM links l JOIN tasks t ON t.id = l.to_task_id "
    "WHERE l.visit_id IN (%s) AND t.status='open' ORDER BY l.created_at, l.id"
)


def _filed_open_of(conn: "sqlite3.Connection", visit_ids: list[str]) -> dict[str, list[tuple[str, str]]]:
    out: dict[str, list[tuple[str, str]]] = {visit_id: [] for visit_id in visit_ids}
    if visit_ids:  # one statement however many (the ids go in as one JSON list)
        listed = (json.dumps(visit_ids),)
        for found in conn.execute(_FILED_OPEN_SQL % "SELECT value FROM json_each(?)", listed).fetchall():
            out[str(found[0])].append((str(found[1]), str(found[2] or "")))
    return out


def _filed_open(conn: "sqlite3.Connection", visit_id: str) -> list[tuple[str, str]]:
    """(id, title) of the tasks filed during a visit that are still open, oldest first."""
    return read_cache.value(conn, ("filed_open", visit_id), lambda: _filed_open_of(conn, [visit_id])[visit_id])


def _seen(conn: "sqlite3.Connection") -> dict[str, str | None]:
    """ "Can this bot run" for every read in this snapshot: a page asks it of the same bots from several lists. A write
    discards it (read_cache)."""
    if read_cache.cache(conn) is None:
        return {}
    return read_cache.value(conn, ("bots_can_run",), dict[str, str | None], shared=True)


def of(
    conn: "sqlite3.Connection",
    row: Row,
    seen: dict[str, str | None] | None = None,
    standings: Sequence[R.Standing] | None = None,
    shown: bool = False,
) -> list[Wait]:
    """`waiting_on` for a task already read with `task_engine.task()`. `seen` keeps "can this bot run" for one pass
    over many tasks; without it, the snapshot keeps them (`_seen`). `standings` saves reading them again when the
    caller has them. `shown`: for a reader, so an agent's usage limit is Paused only on a task whose own turn it holds
    (task_wakes.shown_cause); the engine's passes, which wake and pick by the agent, leave it out.
    One person's Needs you reads only `candidates`: a new way this names a person must be added there."""
    seen = _seen(conn) if seen is None else seen
    stage = row["stage"]
    if stage["kind"] != "work":
        return []
    visit = row["visit"]
    entered = visit["entered_at"]
    out: list[Wait] = []
    snooze = row.get("snooze")
    if snooze:
        out.append(
            Wait(SNOOZED, snooze["by_id"], snooze.get("why") or "", None, snooze["created_at"], snooze["until_at"])
        )
    if not row.get("owner_id") and visit.get("pick_state") == "full":
        # Everyone the stage picks from is at their limit: the task waits for the first with room, and until then it
        # is nobody's turn (task_engine.pick_again, on the never-stuck pass).
        from . import stage_pick

        out.append(Wait(PICK, stage["id"], stage_pick.waiting_line(conn, stage), None, entered))
        return out
    by_hand = bool(stage.get("by_hand"))
    unmet = [s for s in (R.standings(conn, row) if standings is None else standings) if not s.met]
    # A bot that has the task may have left it waiting on something it started: an OK it added, or a task it filed. Until that ends, the rest of what is missing is nobody's turn. A person's own task stays theirs.
    has = holder(conn, row) if unmet and not by_hand else None
    theirs = is_bot(has)
    asked = theirs and any(
        s.state == R.WAITING and s.requirement.get("visit_id") and s.requirement.get("added_by_id") == has
        for s in unmet
    )
    filed: list[tuple[str, str]] | None = None
    on_tasks: set[str] = set()

    def on_filed(requirement_id: str, since: str | None) -> bool:
        """Whether a requirement waits on the first open task the bot filed this visit (one line per such task)."""
        nonlocal filed
        if filed is None:
            filed = _filed_open(conn, visit["id"]) if theirs else []
        if not filed:
            return False
        first, title = filed[0]
        if first not in on_tasks:
            on_tasks.add(first)
            out.append(Wait(TASKS, first, title, requirement_id, since, about=first))
        return True

    # While it waits on a task it merges after, GitHub's "Not queued until #40 merges" is that same wait (merge_order).
    ordered = any(merge_order.is_order(s.requirement) for s in unmet)
    asked_out = unreadable(conn, row, unmet)  # asked, and may not open it
    shut: tuple[str, ...] | None = (asked_out,) if asked_out else None
    for standing in unmet:
        requirement = standing.requirement
        # An ask's wait counts from when it was asked (a page's version, once Jev looked), else when the stage began,
        # or when its requirement was added to the stage, if later.
        since = standing.since or (
            requirement["created_at"]
            if requirement.get("visit_id")
            else max(str(entered), str(requirement.get("created_at") or ""))
        )
        line = standing.line or standing.name
        if requirement["kind"] == "ok" and requirement.get("visit_id") and _bound(conn, requirement["id"]):
            # A bound OK's line may name what it is for: what the task waits on goes to everyone who reads the task,
            # its lists and briefs, so it only says that it waits on a person (task_asks.PRIVATE_LINE).
            line = _private_line()
        if requirement["kind"] == pr_conflicts.KIND:
            # A PR that conflicts before Merge is the bot's that built it, whoever has the stage (pr_conflicts). While
            # the stage waits on a person's answer it is held for them: nobody's turn, and their ask says so (`needs`).
            if not pr_conflicts.held(standing):
                out.append(_turn(conn, row, standing.on or has, line, None, since, False, seen, shown=shown))
            continue
        if standing.state == R.WAITING and merge_order.is_order(requirement):
            # It goes after a task that has not merged: that task's, like a filed task; nobody is woken (merge_order).
            out.append(Wait(TASKS, standing.on, line, merge_order.wait_id(row["id"]), since, about=standing.about))
            continue
        if standing.state == R.WAITING and requirement["kind"] == "linked_done":
            if standing.on not in on_tasks:
                on_tasks.add(standing.on or "")
                out.append(Wait(TASKS, standing.on, line, requirement["id"], since, about=standing.about))
        elif standing.state == R.WAITING and standing.on == R.JEV:
            out.append(Wait(JEV, None, line, requirement["id"], since))
        elif standing.state == R.WAITING and R.outside(standing.on):
            if ordered and requirement.get("condition") == "pr_merged":
                continue
            out.append(Wait(SOURCE, standing.on, line, requirement["id"], since))  # who: the source, e.g. github
        elif standing.state == R.WAITING:
            # An OK or an answer waits on whoever it names: a person, or a bot that was named to approve. One that names
            # nobody, or a person who left (`person_of` skips them), is the task's person's. A page naming several
            # approvers is asked of each of them (`asked_of`). One given to someone, or asked again after a send back,
            # waits from then.
            since = max(since or "", R.given_at(conn, requirement, str(visit["id"])) or "") or None
            everyone = asked_of(conn, row, standing)
            if R.shared(requirement):
                # Asked of each approver who can open the task; only when none can, of whoever shares it with them.
                # With nobody at all who can act, it waits on nobody, and Health says so.
                if not requirement.get("visit_id") and not any(map(is_bot, everyone)):
                    if on_filed(requirement["id"], since):
                        continue
                if locked_out(conn, row, standing):
                    shared = _share_line(conn, tuple(everyone))
                    out.append(
                        Wait(PERSON, person_for(conn, row), shared, requirement["id"], since, share=tuple(everyone))
                    )
                    continue
                readable = [who for who in everyone if not E.not_shared(conn, row, who)]
                for who in readable or [None]:
                    asked = _turn(conn, row, who, line, requirement["id"], since, True, seen, shown=shown)
                    out.append(replace(asked, shared=True) if who and asked.state == PERSON else asked)
                continue
            named = standing.on or person_for(conn, row)
            if not requirement.get("visit_id") and not is_bot(named) and on_filed(requirement["id"], since):
                # The stage's own OK or answer waits on a task its bot filed this visit (a review of what the person
                # is to OK): the person is asked once that has ended, not on what the review may still change.
                continue
            if shut and named and E.not_shared(conn, row, named):
                # Someone who may not open it: the task's person shares it first. Work of theirs, not an ask.
                line = _share_line(conn, (named,))
                out.append(Wait(PERSON, person_for(conn, row), line, requirement["id"], since, share=(named,)))
                continue
            out.append(_turn(conn, row, named, line, requirement["id"], since, True, seen, shown=shown))
        elif by_hand or asked:
            continue  # in a by-hand stage nobody is chased for what is not met
        elif standing.fix and is_bot(has):
            # Nobody can meet it until a person fixes its cause (Connect GitHub): the bot is Paused on it, without a
            # turn, and the person who fixes it has one row for every task it holds up (`needs_by_person`).
            out.append(Wait(PAUSED, has, line, requirement["id"], since, fix=standing.fix))
        else:
            if on_filed(requirement["id"], since):
                continue
            # Not met: whoever has the task's work has this too.
            out.append(_turn(conn, row, has, line, requirement["id"], since, False, seen, standing.about, shown))
    # A task blocked by one it depends on waits on that alone (below): no room in the next stage is read for it.
    blockers = task_depends.blockers(conn, str(row["id"]))
    if by_hand and not unmet and not blockers and E.not_held_by_hand(conn, row):
        ahead = E.next_stage(conn, row)
        name = ahead["name"] if ahead else "the next stage"
        out.append(Wait(ROOM, ahead["id"] if ahead else None, f"Moving to {name}", None, entered))
    elif by_hand:
        out.append(Wait(BY_HAND, stage["id"], f"Leaves {stage['name']} by hand", None, entered))
    elif not unmet and not blockers:
        # Everything is met; the engine moves it forward on its next pass.
        ahead = E.next_stage(conn, row)
        name = ahead["name"] if ahead else "the next stage"
        line = f"Moving to {name}"
        held = E.shut_out(conn, row, ahead) if ahead else None
        share = None
        if held:
            # The next stage's owner, or someone it asks, cannot read this private task: it waits until someone who
            # can see it shares it (the engine never adds a reader). Who that is, and why.
            from . import hubdb

            H: Any = hubdb
            sharer = person_for(conn, row)
            by = str(H.actor_name(conn, sharer)) if sharer else "someone who can see it"
            line = f"Waits on {by}: {held['cause']}"
            # A company task turning private has no reader to add (a company task is seen by everyone): no share button.
            if H.task_private(conn, row):
                shut = shut or tuple(held["whom"])
                share = tuple(held["whom"])
        out.append(Wait(ROOM, ahead["id"] if ahead else None, line, None, entered, share=share))
    if not by_hand and shut and not any(w.state == PERSON and w.share for w in out):
        # It waits on someone who may not open it and no ask above already says so: only a person who reads it can
        # let them in, so it is in that person's list, and the first thing it says is why.
        line = f"Stuck in {stage['name']}: {_share_line(conn, shut)}"
        since = visit.get("last_change_at") or entered
        out.insert(0, Wait(PERSON, person_for(conn, row), line, None, since, share=shut))
    if blockers:
        # It depends on a task still open: that is all it waits on, nobody's turn, until the task ends (task_depends).
        # An OK or an answer asked of a person, and a cause a person fixes first, stay theirs, as under a bot's snooze.
        # A snooze left open does not show: blocked wins, and the snooze's wait is back when the last blocker ends.
        out = [wait for wait in out if (wait.state == PERSON and wait.ask) or wait.fix] + [
            Wait(
                TASKS,
                blocker,
                task_depends.line(conn, blocker),
                task_depends.wait_id(str(row["id"]), blocker),
                since,
                about=blocker,
            )
            for blocker, since in blockers
        ]
    # Two requirements missing for the same reason ("No PR linked" for PR open and Checks pass) are one line.
    # A shared page's ask is kept by its requirement: an ordinary ask of the same person with the same line never
    # takes its place (`head_for` finds it by its mark).
    once: dict[tuple[str, str | None, tuple[str, str | None]], Wait] = {}
    for wait in out:
        kept = ("shared", wait.requirement_id) if wait.shared else ("line", wait.line)
        once.setdefault((wait.state, wait.who, kept), wait)
    # Among Paused waits a company's fix (Connect GitHub) comes first: the headline links to what unblocks every bot.
    return sorted(once.values(), key=lambda wait: (_ORDER[wait.state], wait.state == PAUSED and not wait.fix))


def heads(waits: Sequence[Wait]) -> list[Wait]:
    """Whose turn a task is: its headline wait (the first), and each approver's ask of a page several people approve
    (`Wait.shared`), wherever it stands in the list."""
    return [*waits[:1], *(w for w in waits[1:] if w.shared)]


def head_for(waits: Sequence[Wait], viewer: object = None) -> Wait | None:
    """The wait a task's row and read show `viewer` as its turn: their ask of a page several people approve when they
    are one of its approvers, else the headline. The same shape for every reader; only whose name it carries differs.
    `viewer` is whoever the read is for: `who.task_actor or who.actor` (`turn_viewer`)."""
    mine = next((w for w in waits if w.shared and viewer and w.who == viewer), None)
    return mine or (waits[0] if waits else None)


def turn_viewer(who: object) -> str | None:
    """Whom a read's `turn` is said to: the caller's person (`who.actor`), also when an agent acts for them
    (`who.task_actor`, the Assistant or Agent Ops), so their read shows that person's turn. Access is decided apart."""
    found = getattr(who, "actor", None)
    return str(found) if found else None


def turns(conn: "sqlite3.Connection", row: Row, waits: Sequence[Wait] | None = None) -> set[str]:
    """The bots whose turn it is on this task: each bot it waits on (Paused ones too: their wake waits until they can
    run). A bot Paused on a cause a person fixes first (`Wait.fix`) has no turn: nothing it could do would help, so it
    is not woken, and it is woken once when the cause goes (never_stuck's lost-wake recovery)."""
    if row["stage"]["kind"] != "work":
        return set()
    found = of(conn, row) if waits is None else waits
    return {str(wait.who) for wait in found if wait.state in (BOT, PAUSED) and wait.who and not wait.fix}


def turn(
    conn: "sqlite3.Connection", row: Row, waits: Sequence[Wait] | None = None, *, paused: bool = False
) -> str | None:
    """The one bot to wake about this task now: the bot with the task's own work, before a bot that was only asked for
    an OK or an answer. With `paused`, a bot that cannot run yet is picked when no other can: its wake waits for it."""
    if row["stage"]["kind"] != "work":
        return None
    found = of(conn, row) if waits is None else waits
    states = (BOT, PAUSED) if paused else (BOT,)
    bots = sorted(
        (w for w in found if w.state in states and w.who and not w.fix), key=lambda w: (w.state != BOT, w.ask)
    )
    return bots[0].who if bots else None


def on_person(
    conn: "sqlite3.Connection", row: Row, waits: Sequence[Wait], seen: dict[str, str | None] | None = None
) -> bool:
    """Whether the task waits only on a person's OK or answer, so it gives up its slot in a stage with a limit
    (docs/dev/pipelines-v3.md, "Limits"): every wait on it is an ask of a person, and none is a bot's, Jev's, GitHub's or a
    sub-task's. A task whose owner bot cannot run (Paused) is stuck work, not review: it keeps its slot, or freeing it
    would hide it."""
    if row.get("snooze"):
        return False
    if not waits or any(wait.state != PERSON or not wait.ask for wait in waits):
        return False
    owner = row.get("owner_id")
    return not (is_bot(owner) and task_wakes.cannot_run(conn, owner, _seen(conn) if seen is None else seen))


def on_person_many(conn: "sqlite3.Connection", waits: Mapping[str, Sequence[Wait]]) -> set[str]:
    """`on_person` for each task of a list, from its waits (`waiting_on_many`): the ids of those that wait only on a
    person's OK or answer. One read of the tasks whose every wait is an ask of a person (their owner and open snooze,
    all `on_person` reads of a task), and "can this bot run" once per owner bot: never a read per row,
    with or without a snapshot's cache (list rows, task_reads.brief)."""
    asked = [task_id for task_id, found in waits.items() if found and all(w.state == PERSON and w.ask for w in found)]
    if not asked:
        return set()
    seen = _seen(conn)
    out: set[str] = set()
    cache = read_cache.cache(conn)
    remaining: list[str] = []
    if cache is not None:
        full_sql, snooze_sql = _TASK_READS[0][0], _TASK_READS[2][0]
        for task_id in asked:
            skey = ("one", snooze_sql, (task_id,))
            if skey not in cache:
                remaining.append(task_id)
                continue
            fkey, slim_key = ("one", full_sql, (task_id,)), ("one", SLIM_TASK_SQL, (task_id,))
            if fkey in cache:
                trow = cache[fkey]
            elif slim_key in cache:
                trow = cache[slim_key]
            else:
                remaining.append(task_id)
                continue
            if trow is None:
                continue
            row: Row = {"owner_id": trow["owner_id"], "snooze": cache[skey] or None}
            if on_person(conn, row, waits[task_id], seen):
                out.add(task_id)
    else:
        remaining = asked
    if remaining:
        for task_id, owner, snoozed in conn.execute(
            "SELECT t.id, t.owner_id, EXISTS (SELECT 1 FROM snoozes s WHERE s.task_id = t.id "
            "AND s.ended_at IS NULL) FROM tasks t WHERE t.id IN (SELECT value FROM json_each(?))",
            (json.dumps(remaining),),
        ).fetchall():
            row = {"owner_id": owner, "snooze": snoozed or None}
            if on_person(conn, row, waits[str(task_id)], seen):
                out.add(str(task_id))
    return out


def waiting_on(conn: "sqlite3.Connection", task_id: str) -> list[Wait]:
    """What the task waits on, headline first. Never empty for an open task; empty for a Done or Closed one, and for a
    task that is not on the engine."""
    row = E.task(conn, task_id)
    return of(conn, row) if row else []


# The columns waiting_on.of, task_engine checks and bot_rows.task_flow read from a task row: no body, title,
# acceptance, note or checkpoint, so hot reads (GET /api/v2/bots) stay on the covering partial index.
SLIM_TASK_COLUMNS = (
    "id,owner_id,requester_id,status,conversation_id,private,readers,"
    "pipeline_id,stage_id,assignee_id,version,created_at,live_meeting_id"
)
SLIM_TASK_COL_NAMES = tuple(SLIM_TASK_COLUMNS.split(","))
SLIM_TASK_SQL = f"SELECT {SLIM_TASK_COLUMNS} FROM tasks WHERE id=?"

# task_engine.task()'s reads, word for word, so `prime` can seed them.
# visits_open and snoozes_open are unique partial indexes on task_id, so each task has at most one open row
# and no ORDER BY rowid sort is needed. CROSS JOIN keeps the requested ids first even after ANALYZE.
_TASK_READS = (
    ("SELECT * FROM tasks WHERE id=?", "SELECT * FROM tasks WHERE id IN (SELECT value FROM json_each(?))", "id"),
    (
        "SELECT * FROM visits WHERE task_id=? AND left_at IS NULL",
        "SELECT v.* FROM json_each(?) j CROSS JOIN "
        "(SELECT * FROM visits INDEXED BY visits_open WHERE left_at IS NULL) v ON v.task_id=j.value",
        "task_id",
    ),
    (
        "SELECT * FROM snoozes WHERE task_id=? AND ended_at IS NULL",
        "SELECT s.* FROM json_each(?) j CROSS JOIN snoozes s INDEXED BY snoozes_open "
        "ON s.task_id=j.value WHERE s.ended_at IS NULL",
        "task_id",
    ),
)


def prime_slim_tasks(conn: "sqlite3.Connection", rows: Iterable[Any]) -> None:
    """Seed SLIM_TASK_SQL in this snapshot without putting partial rows into SELECT * caches."""
    read_cache.prime(
        conn, SLIM_TASK_SQL, {(str(row["id"]),): read_cache.projected(row, SLIM_TASK_COL_NAMES) for row in rows}
    )


def _engine_task(conn: "sqlite3.Connection", raw: Any) -> Row | None:
    """Assemble an engine task dict from an already-read task row (full or slim) using the primed visit/stage/pipeline/snooze."""
    if not raw or not raw["pipeline_id"]:
        return None
    row: Row = dict(raw)
    task_id = str(row["id"])
    row["visit"] = read_cache.one_dict(conn, _TASK_READS[1][0], (task_id,))
    row["stage"] = E.stage(conn, row["stage_id"])
    row["pipeline"] = E.pipeline(conn, row["pipeline_id"])
    row["snooze"] = read_cache.one_dict(conn, _TASK_READS[2][0], (task_id,))
    return row


def _prime_reads(conn: "sqlite3.Connection", values: dict[Any, Any], ids: list[str], reads: Any) -> None:
    """Seed these `_TASK_READS` for the tasks `ids`: one statement a read however many (the ids go in as one JSON list)."""
    for one_sql, many_sql, column in reads:
        unread = [task_id for task_id in ids if ("one", one_sql, (task_id,)) not in values]
        if unread:
            found: dict[str, Any] = {}
            listed = (json.dumps(unread),)
            for row in conn.execute(many_sql, listed).fetchall():
                found.setdefault(str(row[column]), row)
            read_cache.prime(conn, one_sql, {(task_id,): found.get(task_id) for task_id in unread})


def _prime_parts(
    conn: "sqlite3.Connection",
    values: dict[Any, Any],
    ids: list[str],
    stored: list[Any],
    no_waits: set[str] | None = None,
    *,
    include_ended_visits: bool = False,
) -> list[Any]:
    """Prime the current visit, snooze, stage and pipeline for each engine task the caller needs."""
    engine: list[Any] = []
    no_visit: dict[tuple[str], None] = {}
    no_snooze: dict[tuple[str], None] = {}
    for task_id, row in zip(ids, stored, strict=True):
        if row and row["pipeline_id"] and row["status"] == "open":
            engine.append(row)
            continue
        # Moving ends a snooze, and snoozing an ended task reopens it first.
        no_snooze[(task_id,)] = None
        if no_waits is not None:
            no_waits.add(task_id)
        if not row or not row["pipeline_id"]:
            no_visit[(task_id,)] = None
        elif no_waits is None:
            engine.append(row)
    if no_visit:
        read_cache.prime(conn, _TASK_READS[1][0], no_visit)
    if no_snooze:
        read_cache.prime(conn, _TASK_READS[2][0], no_snooze)
    # Done and Closed still have a current visit. A displayed brief needs its stage_since even though it
    # has no waits. The misses above keep non-engine visits and ended snoozes out of both batches.
    if engine or include_ended_visits:
        wanted = ids if include_ended_visits else [str(r["id"]) for r in engine]
        _prime_reads(conn, values, wanted, _TASK_READS[1:])
    if engine:
        E.prime_parts(conn, (r["stage_id"] for r in engine), (r["pipeline_id"] for r in engine))
    return engine


def _prime_engine_rows(conn: "sqlite3.Connection", task_ids: Iterable[str]) -> None:
    """Seed `task_engine.task()` (the row, its open visit and snooze, its stage and pipeline) and the untagged row
    `task_engine.shut_out` reads, for these tasks: a few statements in all. Nothing outside a snapshot."""
    values = read_cache.cache(conn)
    ids = sorted({str(task_id) for task_id in task_ids if task_id})
    if values is None or not ids:
        return
    from . import hubdb as H

    H.prime_tasks(conn, ids, with_tags=False)  # TASK_SQL and TASK_ROW_SQL, which is _TASK_READS[0][0]
    stored = [values.get(("one", _TASK_READS[0][0], (task_id,))) for task_id in ids]
    _prime_parts(conn, values, ids, stored)


_PRIMED = ("waiting_on.prime",)  # the tasks whose waits this snapshot has read already
_PRIMED_REVIEWS = ("waiting_on.prime.reviews",)  # those of them read with `reviews`


def prime(
    conn: "sqlite3.Connection",
    task_ids: Iterable[str],
    *,
    slim: bool = False,
    reviews: bool = False,
    no_waits: set[str] | None = None,
    include_ended_visits: bool = False,
) -> dict[str, Row]:
    """Read many tasks as `task_engine.task()` and `task_requirements.standings` read each one, a few statements in
    all, for the reads of each task that follow in this snapshot: a list of waits costs what one task's does. Gives
    the tasks it read, by id (none where nothing is kept for the snapshot). `slim=True` reads only SLIM_TASK_COLUMNS
    for unread tasks and reuses any already-primed full or slim row. `reviews`: task_requirements._prime_pages.
    With `no_waits`, return only open engine tasks and put the other ids in that set.
    `include_ended_visits` also primes the current visits of ended tasks for task_reads.brief."""
    import sqlite3

    values = read_cache.cache(conn)
    if values is None or conn.row_factory is not sqlite3.Row:
        return {}
    ids = sorted({str(task_id) for task_id in task_ids if task_id})
    full_sql = _TASK_READS[0][0]
    if slim:
        unread_tasks = [
            task_id
            for task_id in ids
            if ("one", full_sql, (task_id,)) not in values and ("one", SLIM_TASK_SQL, (task_id,)) not in values
        ]
        if unread_tasks:
            found_tasks: dict[str, Any] = {}
            for raw in conn.execute(
                f"SELECT {SLIM_TASK_COLUMNS} FROM tasks WHERE id IN (SELECT value FROM json_each(?))",
                (json.dumps(unread_tasks),),
            ).fetchall():
                found_tasks.setdefault(str(raw["id"]), raw)
            read_cache.prime(conn, SLIM_TASK_SQL, {(task_id,): found_tasks.get(task_id) for task_id in unread_tasks})
        stored = [
            values.get(("one", full_sql, (task_id,))) or values.get(("one", SLIM_TASK_SQL, (task_id,)))
            for task_id in ids
        ]
    else:
        _prime_reads(conn, values, ids, _TASK_READS[:1])
        stored = [read_cache.one(conn, full_sql, (task_id,)) for task_id in ids]
    engine = _prime_parts(conn, values, ids, stored, no_waits, include_ended_visits=include_ended_visits)
    rows = [row for row in (_engine_task(conn, r) for r in engine) if row]
    # What follows reads for each task only once a snapshot: Needs you primes the whole list, then its briefs and the
    # reader's views prime parts of it again. The set lives in the read cache, so a write drops it with the rest.
    primed: set[str] = values.setdefault(_PRIMED, set())
    fresh = [row for row in rows if str(row["id"]) not in primed]
    returned = {str(row["id"]): row for row in rows}
    # A task primed without `reviews` has only those left to read: R.prime reads nothing the snapshot already keeps.
    primed_reviews: set[str] = values.setdefault(_PRIMED_REVIEWS, set())
    again = (
        [row for row in rows if str(row["id"]) in primed and str(row["id"]) not in primed_reviews] if reviews else []
    )
    if fresh or again:
        R.prime(conn, [*fresh, *again], reviews=reviews)
    if reviews:
        primed_reviews.update(returned)
    rows = fresh
    ids = [str(row["id"]) for row in rows]
    if not ids:
        return returned
    task_wakes.prime_holds(conn, ids)  # each task's worktree wait and held run: a bot's turn may be Paused on it
    task_depends.prime(conn, ids)  # the tasks each depends on that are still open
    # Whether a task filed each person's request in a by-hand stage that moves requests on (task_engine.not_held_by_hand).
    requests = [
        str(row["id"])
        for row in rows
        if row["stage"].get("by_hand") and row["stage"].get("requests_move_on") and is_human(row.get("requester_id"))
    ]
    if requests:
        filed = {
            str(found[0])
            for found in conn.execute(
                "SELECT DISTINCT to_task_id FROM links WHERE to_task_id IN (SELECT value FROM json_each(?))",
                (json.dumps(requests),),
            )
        }
        read_cache.prime(conn, E.FILED_SQL, {(task_id,): (1,) if task_id in filed else None for task_id in requests})
    # "Can this bot run" for each bot whose turn a task may be: its owner, or its pipeline's manager.
    bots: list[str] = []
    for row in rows:
        pipeline: dict[str, Any] = row.get("pipeline") or {}
        bots += [str(a) for a in (row.get("owner_id"), pipeline.get("manager_id")) if a]
    task_wakes.prime_bots(conn, bots)
    visits = sorted({str(row["visit"]["id"]) for row in rows if row.get("visit")})
    from . import task_asks

    # The requirements are already in the snapshot. Include stage OKs too, so earlier_page and about
    # need no individual grant lookups, even for a stage with no grant.
    stages = {str(row["stage_id"]) for row in rows if row.get("visit")}
    oks = {str(req["id"]) for stage in stages for req in R.on_stage(conn, stage) if req["kind"] == "ok"}
    oks.update(str(req["id"]) for visit in visits for req in R.on_visit(conn, visit) if req["kind"] == "ok")
    grants = {
        str(row["requirement_id"]): row
        for row in conn.execute(
            task_asks.GRANT_SQL.replace("requirement_id=?", "requirement_id IN (SELECT value FROM json_each(?))"),
            (json.dumps(sorted(oks)),),
        )
    }
    read_cache.prime(conn, task_asks.BOUND_SQL, {(rid,): (1,) if rid in grants else None for rid in oks})
    read_cache.prime(conn, task_asks.GRANT_SQL, {(rid,): grants.get(rid) for rid in oks})
    unread = [visit_id for visit_id in visits if ("filed_open", visit_id) not in values]
    for visit_id, filed in _filed_open_of(conn, unread).items():
        values.setdefault(("filed_open", visit_id), filed)
    primed.update(ids)  # only once every read above is kept: one that raised is read again by the next prime
    return returned


def waiting_on_many(conn: "sqlite3.Connection", task_ids: Iterable[str], shown: bool = False) -> dict[str, list[Wait]]:
    """`waiting_on` for each task of a list, by task id. `shown`: see `of`."""
    ids = list(task_ids)
    no_waits: set[str] = set()
    read = prime(conn, ids, slim=True, no_waits=no_waits, include_ended_visits=shown)
    seen = _seen(conn)  # "can this bot run", once for the whole list
    if shown and len(ids) > 1:
        task_wakes.prime_shown(conn, {task_id: row for task_id, row in read.items() if row})
    out: dict[str, list[Wait]] = {}
    for task_id in ids:
        if task_id in no_waits:
            out[task_id] = []
            continue
        row = read[task_id] if task_id in read else E.task(conn, task_id)
        out[task_id] = of(conn, row, seen, shown=shown) if row else []
    return out


def headline(conn: "sqlite3.Connection", task_id: str) -> Wait | None:
    """The first wait: what a row shows. None for an ended task."""
    waits = waiting_on(conn, task_id)
    return waits[0] if waits else None


def all_met(waits: list[Wait]) -> bool:
    """Whether a task's waits say it is ready to move on: nothing is missing and it only waits for a slot."""
    return bool(waits) and all(wait.state == ROOM for wait in waits)


def reconcile_of(conn: "sqlite3.Connection", task_id: str, cards: Mapping[str, list[Row]]) -> Row | None:
    """A card row's paid shots to reconcile, apart from its turn and status line: {who, line} ("Reconcile N shots", the
    person it waits on), done and closed cards too; None with none. `cards` is paid_renders.cards."""
    shots = cards.get(str(task_id))
    row = E.task(conn, str(task_id)) if shots else None
    if not shots or not row:
        return None
    from . import paid_renders

    return {"who": person_for(conn, row), "line": paid_renders.line(shots)}


def with_shots(
    conn: "sqlite3.Connection", task_id: str, waits: Sequence[Wait], cards: Mapping[str, list[Row]] | None = None
) -> list[Wait]:
    """`waits` as the card's reads and Needs you show them: with its paid shots to reconcile, a wait on the card's
    person to check Gateway usage and mark them reconciled (backend/paid_renders.py), first among people's asks. Never
    in `of`: whose turn it is, wakes, Late and moves never see it, so it holds up no agent and no stage. `cards` is
    paid_renders.cards for a list's reads; one card reads its own. A card that ended shows it too, while it has any."""
    from . import paid_renders

    shots = cards.get(str(task_id)) if cards is not None else paid_renders.unsettled(conn, str(task_id))
    row = E.task(conn, str(task_id)) if shots else None
    if not shots or not row:
        return list(waits)
    keys = tuple((str(shot["key"]), str(shot["name"])) for shot in shots)
    line, since = paid_renders.line(shots), shots[-1]["since"]
    wait = Wait(PERSON, person_for(conn, row), line, paid_renders.WAIT + str(task_id), since, ask=True, shots=keys)
    return sorted([wait, *waits], key=lambda found: _ORDER[found.state])


def _visit_id(row: Row) -> str | None:
    visit: Row = row.get("visit") or {}
    return str(visit["id"]) if visit.get("id") else None


def ask_id(entry: Row) -> str:
    """The id of one ask in Needs you: its task's visit and the requirement. A stage's requirement is the same on every
    task in the stage, so the requirement alone names no one ask; `requirement_id` is still what answers it."""
    return f"{entry['visit_id']}:{entry['requirement_id']}"


# The open tasks Needs you reads: on the engine, open, and not set aside by a person (a bot's snooze hides no ask,
# `listed`). `%s` is what to select; the predicate is the partial index tasks_open_pipeline's, word for word.
_OPEN_SQL = (
    "SELECT %s FROM tasks t WHERE t.pipeline_id IS NOT NULL AND t.status='open' "
    "AND NOT EXISTS (SELECT 1 FROM snoozes s WHERE s.task_id = t.id AND s.ended_at IS NULL "
    "AND s.by_id NOT LIKE 'bot:%%') ORDER BY t.id"
)
# What `candidates` reads of every open task when the person may be on its ladder (`_ladder_people`).
_OPEN_ROWS = "t.id, t.owner_id, t.requester_id, t.private, t.readers, t.pipeline_id, t.stage_id, v.id AS visit_id"
_OPEN_JOIN = "tasks t LEFT JOIN visits v ON v.task_id = t.id AND v.left_at IS NULL"
# Of the requirements of every stage and of every open visit, what says whether a task may fall to its ladder.
_STAGE_ASKS = (
    "SELECT stage_id, kind, person_id, condition FROM requirements WHERE stage_id IS NOT NULL AND withdrawn_at IS NULL"
)
_VISIT_ASKS = (
    "SELECT r.visit_id, r.kind, r.person_id, r.condition FROM visits v JOIN requirements r ON r.visit_id = v.id "
    "WHERE v.left_at IS NULL AND r.withdrawn_at IS NULL"
)
# GitHub conditions whose standing names the task's owner, GitHub or nobody's turn, never a person by the ladder.
_NAMED_CONDITIONS = ("pr_open", "checks_pass", "pr_merged")
_ASK_KINDS = ("ok", "page")


def _listed(values: Iterable[str]) -> tuple[str]:
    return (json.dumps(sorted({str(value) for value in values if value})),)


def _ladder_ask(conn: "sqlite3.Connection", requirement: Row, private: bool = False) -> bool:
    """Whether a requirement may wait on nobody it names, so the task's person (`person_for`) has it: an OK, a
    question or a page naming nobody, or a person who left; GitHub's release condition when only a person can act. On
    a private task, any ask: whoever it names may not read the task (`unreadable`)."""
    kind, named = requirement["kind"], requirement["person_id"]
    if kind in _ASK_KINDS:
        return private or not named or (is_human(named) and not R.active_person(conn, named))
    return kind == "item" and requirement["condition"] not in _NAMED_CONDITIONS


def _ladder_people(conn: "sqlite3.Connection", person: str) -> tuple[bool, set[str]]:
    """(whether `person` is the company's person, the pipelines whose ladder reaches them): the pipelines they manage,
    or whose Manager they are the first person above. A task falls to someone else's ladder only through them, a
    private task's requester and readers aside."""
    company = company_person(conn) == person
    pipelines: set[str] = set()
    above: dict[str, str | None] = {}
    for found in conn.execute("SELECT id, manager_id FROM pipelines").fetchall():
        pid, manager = str(found[0]), found[1]
        if not manager:
            continue
        if person == manager:
            pipelines.add(pid)
            continue
        if manager not in above:
            above[manager] = manager_above(conn, manager)
        if above[manager] == person:
            pipelines.add(pid)
    return company, pipelines


# Every bot the company has, and every bot an open task (owner or assignee: a conflicting PR's builder), a stage, a
# pipeline or an ask names, as bot ids.
_NAMED_BOTS = (
    "SELECT id FROM bots UNION SELECT substr(owner_id, 5) FROM tasks WHERE owner_id LIKE 'bot:%' AND status='open' "
    "UNION SELECT substr(assignee_id, 5) FROM tasks WHERE assignee_id LIKE 'bot:%' AND status='open' "
    "UNION SELECT substr(person_id, 5) FROM requirements WHERE person_id LIKE 'bot:%' AND withdrawn_at IS NULL "
    "UNION SELECT substr(manager_id, 5) FROM pipelines WHERE manager_id LIKE 'bot:%' "
    "UNION SELECT substr(owner, 5) FROM stages WHERE owner LIKE 'bot:%' AND retired_at IS NULL "
    "UNION SELECT substr(notes, 5) FROM answers WHERE answer='give' AND notes LIKE 'bot:%' AND undone_at IS NULL"
)


def _blocked_bots(conn: "sqlite3.Connection", person: str, company: bool) -> set[str]:
    """The bots that cannot run whose fixer (`_fixer`) is `person`: the bots they own, and for the company's person
    every bot (a cause that stops them all, an owner who left), and every bot a task or a stage still names that has
    no `bots` row (task_wakes: "was removed", which only the company's person fixes)."""
    owners = {str(row["bot"]): row["owner_id"] for row in read_cache.configs(conn)}
    if company:
        bots = [str(found[0]) for found in conn.execute(_NAMED_BOTS).fetchall()]
    else:
        bots = [bot for bot, owner in owners.items() if owner in (person, actor_id(person))]
    actors = [f"bot:{bot}" for bot in bots]
    task_wakes.prime_bots(conn, actors)
    # Each bot that cannot run asks who owns it (`_fixer`): every one's owner is primed together.
    read_cache.prime(
        conn,
        _OWNER_SQL,
        {(bot,): read_cache.one_col("owner_id", owners[bot]) if bot in owners else None for bot in bots},
    )
    seen = _seen(conn)
    out: set[str] = set()
    for bot in actors:
        cause = task_wakes.cannot_run(conn, bot, seen)
        if cause and _fixer(conn, bot, cause) == person:
            out.add(bot)
    return out


def _held_tasks(conn: "sqlite3.Connection") -> set[str]:
    """The tasks one of whose bots is held on them (task_wakes.task_cause): a held run, runs that can't start, or a
    worktree wait. Few at any time."""
    from . import holds

    TW: Any = task_wakes  # its held-runs read for every task, as task_wakes.prime_holds reads it
    out = {str(found[0]) for found in conn.execute(TW._held_runs_sql(many=True)).fetchall()}
    out |= {str(found[0]) for found in conn.execute(holds.cant_start_sql(many=True)).fetchall()}
    return out | set(task_wakes.worktree_holds(conn))


def candidates(conn: "sqlite3.Connection", person: str, shots: bool = False) -> list[str]:
    """The open tasks that can put something in `person`'s Needs you, in id order: every task `needs_by_person` would
    list for them, and others it reads to be sure. A task reaches a person in one of these ways (`of`,
    `needs_by_person`):

    - it is theirs (its owner), they are its assignee (on its ladder after the holder, `person_for`), the ladder
      already brought it to them (its visit's person), or a requirement on its stage or visit names them (one of a
      page's approvers too), or was given to them;
    - a page on it that names nobody asks again whoever sent it back or whose OK lapsed (an answer of theirs);
    - a bot they fix cannot run (`_fixer`) and the task is that bot's turn: its owner, its pipeline's manager, a
      requirement naming or given to it, a page's reviewer, a conflicting PR's builder;
    - a bot of it is held on the task itself (task_wakes.task_cause);
    - nobody it names can act, so it falls to its person (`person_for`), and they are on its ladder: they own or manage
      its pipeline, are the first person above its manager bot, are the company's person, or ask for or read it;
    - for the company's person, a cause they fix first (`Wait.fix`, Connect GitHub);
    - for the owner or the Admin who stands in (`admin_person`), a page whose approvers have all gone;
    - with `shots`, a paid shot on it whose outcome is unknown waits on its person (`with_shots`,
      backend/paid_renders.py).

    Most people own or manage no pipeline, so only their own rows are read, by index. Someone whose ladder reaches a
    pipeline reads a few columns of each of its open tasks, and works out in full only those that may fall to them."""
    company, pipelines = _ladder_people(conn, person)
    blocked = _blocked_bots(conn, person, company)
    named = {person, *blocked}
    found: set[str] = set(_held_tasks(conn))
    visits: set[str] = set()
    stages: set[str] = set()
    found |= {
        str(row[0])
        for row in conn.execute(
            "SELECT id FROM tasks WHERE owner_id IN (SELECT value FROM json_each(?)) AND status='open'", _listed(named)
        ).fetchall()
    }
    found |= {
        str(row[0])
        for row in conn.execute("SELECT id FROM tasks WHERE assignee_id=? AND status='open'", (person,)).fetchall()
    }
    for stage_id, visit_id in conn.execute(
        "SELECT stage_id, visit_id FROM requirements WHERE person_id IN (SELECT value FROM json_each(?1)) "
        "AND withdrawn_at IS NULL UNION SELECT stage_id, visit_id FROM requirements r WHERE person_ids IS NOT NULL "
        "AND withdrawn_at IS NULL AND EXISTS (SELECT 1 FROM json_each(r.person_ids) j WHERE j.value IN "
        "(SELECT value FROM json_each(?1)))",
        _listed(named),
    ).fetchall():
        if stage_id:
            stages.add(str(stage_id))
        if visit_id:
            visits.add(str(visit_id))
    if admin_person(conn) == person:
        # A page whose approvers have all gone is the owner's, or an Admin's (`asked_of`).
        for page in unanswerable_pages(conn):
            if page["stage_id"]:
                stages.add(str(page["stage_id"]))
            if page["visit_id"]:
                visits.add(str(page["visit_id"]))
    visits |= {
        str(row[0])
        for row in conn.execute(
            "SELECT visit_id FROM answers WHERE answer='give' AND notes IN (SELECT value FROM json_each(?)) "
            "AND undone_at IS NULL",
            _listed(named),
        ).fetchall()
    }
    stage_asks = conn.execute(_STAGE_ASKS).fetchall()
    # A page that names nobody asks whoever sent it back, or whose OK lapsed: on any visit of the task.
    pages = {str(row[0]) for row in stage_asks if row[1] == "page" and not row[2]}
    paged = [
        str(row[0])
        for row in conn.execute(
            "SELECT v.task_id FROM visits v JOIN requirements r ON r.visit_id = v.id WHERE v.left_at IS NULL "
            "AND r.kind='page' AND r.person_id IS NULL AND r.withdrawn_at IS NULL "
            "UNION SELECT task_id FROM visits WHERE left_at IS NULL AND stage_id IN (SELECT value FROM json_each(?))",
            _listed(pages),
        ).fetchall()
    ]
    if paged:
        found |= {
            str(row[0])
            for row in conn.execute(
                "SELECT DISTINCT v.task_id FROM visits v JOIN answers a ON a.visit_id = v.id "
                "WHERE v.task_id IN (SELECT value FROM json_each(?)) AND a.by_id=?",
                (json.dumps(paged), person),
            ).fetchall()
        }
    if blocked:
        # A blocked bot may be asked as a page's reviewer (task_requirements.delta_reviewer) or as the builder of a PR
        # that conflicts (pr_conflicts.builder): every task with a page, and every task with a conflicting PR.
        stages |= {str(row[0]) for row in stage_asks if row[1] == "page"}
        found |= {
            str(row[0])
            for row in conn.execute(
                "SELECT v.task_id FROM visits v JOIN requirements r ON r.visit_id = v.id WHERE v.left_at IS NULL "
                "AND r.kind='page' AND r.withdrawn_at IS NULL"
            ).fetchall()
        }
        found |= set(paged)
        found |= set(pr_conflicts.all_conflicts(conn))
        managed = {
            str(row[0])
            for row in conn.execute(
                "SELECT id FROM pipelines WHERE manager_id IN (SELECT value FROM json_each(?))", _listed(blocked)
            ).fetchall()
        }
        if managed:
            found |= {
                str(row[0])
                for row in conn.execute(
                    "SELECT id FROM tasks WHERE pipeline_id IN (SELECT value FROM json_each(?)) AND status='open'",
                    _listed(managed),
                ).fetchall()
            }
    if company:
        from .item_sources import github as GS

        if GS.first_fix(conn):
            stages |= {str(row[0]) for row in stage_asks if row[1] == "item"}
            found |= {
                str(row[0])
                for row in conn.execute(
                    "SELECT v.task_id FROM visits v JOIN requirements r ON r.visit_id = v.id WHERE v.left_at IS NULL "
                    "AND r.kind='item' AND r.withdrawn_at IS NULL"
                ).fetchall()
            }
    found |= _ladder_tasks(conn, person, company, pipelines, stage_asks)
    from . import paid_renders

    # Few, and worked out in full: `_lists` keeps this person's. A card that ended still asks (`with_shots`).
    shot_cards = sorted(paid_renders.cards(conn)) if shots else []
    if stages:
        visits |= {
            str(row[0])
            for row in conn.execute(
                "SELECT id FROM visits WHERE stage_id IN (SELECT value FROM json_each(?)) AND left_at IS NULL",
                _listed(stages),
            ).fetchall()
        }
    if visits:
        found |= {
            str(row[0])
            for row in conn.execute(
                "SELECT task_id FROM visits WHERE id IN (SELECT value FROM json_each(?)) AND left_at IS NULL",
                _listed(visits),
            ).fetchall()
        }
    if shot_cards:
        shot_cards = [
            str(row[0])
            for row in conn.execute(
                "SELECT id FROM tasks WHERE pipeline_id IS NOT NULL AND id IN (SELECT value FROM json_each(?))",
                _listed(shot_cards),
            )
        ]
    if not found:
        return shot_cards
    return sorted(
        {
            *shot_cards,
            *(
                str(row[0])
                for row in conn.execute(
                    _OPEN_SQL.replace("ORDER BY", "AND t.id IN (SELECT value FROM json_each(?)) ORDER BY") % "t.id",
                    _listed(found),
                ).fetchall()
            ),
        }
    )


def _dicts(cursor: "sqlite3.Cursor") -> list[Row]:
    names = [d[0] for d in cursor.description]
    return [dict(zip(names, found, strict=True)) for found in cursor.fetchall()]


def _asks_by(rows: Iterable[Any]) -> dict[str, list[Row]]:
    out: dict[str, list[Row]] = {}
    for found in rows:
        out.setdefault(str(found[0]), []).append({"kind": found[1], "person_id": found[2], "condition": found[3]})
    return out


def _falls(
    conn: "sqlite3.Connection", row: Row, asks: dict[str, list[Row]], visit_asks: dict[str, list[Row]]
) -> bool | None:
    """Whether an open task may fall to its person (`person_for`) in `of`: nobody owns it, or its owner left (`holder`);
    or a requirement on it waits on nobody it names, or on someone who may not read this private task (`_ladder_ask`);
    or it is private and its next stage's owner, or someone that stage asks, may not read it (`_shut_out_ahead`).
    None when only that last check, which reads the task whole, can tell."""
    owner = row["owner_id"]
    if not owner:
        return True
    if is_human(owner) and not R.active_person(conn, owner):
        return True
    private = row["private"] is None or bool(row["private"])
    requirements = chain(asks.get(str(row["stage_id"]), ()), visit_asks.get(str(row["visit_id"]), ()))
    if any(_ladder_ask(conn, requirement, private) for requirement in requirements):
        return True
    if not private:
        return False
    # A skip can only move forward. Without another work stage there is nobody to shut out.
    stage = E.stage(conn, row["stage_id"])
    plain = E.plain_next(conn, {**row, "stage": stage})
    if not plain or plain["kind"] != "work":
        return False
    return None


def _shut_out_ahead(conn: "sqlite3.Connection", task_id: str) -> bool:
    """Whether the private task's next stage's owner, or someone that stage asks, may not read it (`E.shut_out`)."""
    full = E.task(conn, task_id)
    ahead = E.next_stage(conn, full) if full else None
    return bool(full and ahead and E.shut_out(conn, full, ahead))


def _ladder_tasks(
    conn: "sqlite3.Connection", person: str, company: bool, pipelines: set[str], stage_asks: list[Any]
) -> set[str]:
    """The open tasks that may fall to `person` by the ladder (`_falls`), reading a few columns of each open task of
    the pipelines whose ladder reaches them (every pipeline, for the company's person), and of private tasks they ask
    for or read. Anyone but the company's person reads only those rows and the requirements of their visits: a manager
    of one small pipeline does not read every open task and visit to keep a few."""
    sql, args = _OPEN_SQL.replace("FROM tasks t", "FROM " + _OPEN_JOIN), ()
    if not company:
        # Their pipelines' tasks, and the private tasks they ask for or whose reader list may name them (`_reads`:
        # a group is read by its members now, so any list may).
        mine = "(t.private IS NOT 0 AND (t.requester_id=? OR t.readers IS NOT NULL))"
        if pipelines:
            mine, args = f"(t.pipeline_id IN (SELECT value FROM json_each(?)) OR {mine})", (*_listed(pipelines), person)
        else:
            args = (person,)
        sql = sql.replace("WHERE ", f"WHERE {mine} AND ", 1)
    rows = [
        row
        for row in _dicts(conn.execute(sql % _OPEN_ROWS, args))
        if company or row["pipeline_id"] in pipelines or _reads(conn, person, row)
    ]
    if not rows:
        return set()
    asks = _asks_by(stage_asks)
    if company:
        visit_asks = _asks_by(conn.execute(_VISIT_ASKS).fetchall())
    else:
        visit_asks = _asks_by(
            conn.execute(
                "SELECT visit_id, kind, person_id, condition FROM requirements WHERE withdrawn_at IS NULL "
                "AND visit_id IN (SELECT value FROM json_each(?))",
                _listed(str(row["visit_id"]) for row in rows if row["visit_id"]),
            ).fetchall()
        )
    private = [row for row in rows if row["owner_id"] and (row["private"] is None or bool(row["private"]))]
    E.prime_parts(conn, (row["stage_id"] for row in private), (row["pipeline_id"] for row in private))
    falls = {str(row["id"]): _falls(conn, row, asks, visit_asks) for row in rows}
    # The tasks only a whole read settles (`_shut_out_ahead`) are read together, not a few statements each.
    _prime_engine_rows(conn, [task_id for task_id, fell in falls.items() if fell is None])
    return {task_id for task_id, fell in falls.items() if fell or (fell is None and _shut_out_ahead(conn, task_id))}


def _reads(conn: "sqlite3.Connection", person: str, row: Row) -> bool:
    """Whether a private task falls to `person` last on its ladder: they asked for it, or are on its reader list."""
    from . import hubdb

    H: Any = hubdb
    if not (row["private"] is None or row["private"]):
        return False
    return row["requester_id"] == person or person in H.reader_actors(conn, row)


def needs(
    conn: "sqlite3.Connection",
    person: str,
    snoozed: str = "hide",
    *,
    among: Callable[[list[str]], list[str]] | None = None,
    shots: bool = False,
) -> list[Row]:
    """Needs you, for one person, oldest first: only what someone asks of them. Each OK or answer that names them is its
    own entry (`kind` "ask"). A task whose own work is theirs, with nothing asked of them, is not listed: it lives in
    Tasks, and so does a task of theirs that others depend on (its row says "Blocks #307"). A stalled task stays with its
    bot: its Monitors may ask a person in a comment that @mentions them, in their Inbox's Threads (the Quiet floor never does). Two things a person must fix before anything can move are listed too: a private task
    that waits on someone who may not open it, once, for the person who can let them in (`kind` "task", its wait's
    `share`); and a bot that cannot run, one entry per cause (`kind` "paused") for the person who can fix it, with the
    tasks it holds up, not one per task; a cause the company's Owner fixes first (Connect GitHub, `Wait.fix`) is
    theirs, with `href` to where. A read: nothing is stored, so nothing can fall out of step with the tasks. A task a
    person snoozed is set aside and is not listed. A bot's snooze hides no ask: each OK or answer still asked of a
    person stays in their list (Acme rc.5, Nov 11: a manager bot's snooze took a people-only OK out of the person's
    list for two days). An ask the stage's merge conflict waits on says so in one more sentence (pr_conflicts.held).

    Read from the tasks that can put something in this person's list (`candidates`), each worked out as
    `needs_by_person` works out every task, so the list is the one it gives this person, item for item.

    An ask the person snoozed for themselves (`inbox_snoozes`) is left out until its time, or until it is asked again;
    `snoozed` "keep" lists it too, with its `snoozed_until`, and "only" lists only those.

    `among` narrows the tasks worked out (it is given the candidates and returns those to keep): Risk asks only about
    the tasks that carry a risk (backend/risk.py)."""
    if not is_human(person):
        return []
    found = candidates(conn, person, shots)
    if among is not None:
        found = among(found)
    return _lists(conn, found, person, snoozed=snoozed, shots=shots).get(person, [])


def needs_by_person(conn: "sqlite3.Connection") -> dict[str, list[Row]]:
    """Every person's Needs you (`needs`), by person, from one pass over the open tasks: each task and its waits are
    read once, whoever they are for, where asking `needs` for each person reads every task again for each. A person
    with nothing to act on has no key. "Can this bot run" is kept for the snapshot (`_seen`)."""
    return _lists(conn, [str(found[0]) for found in conn.execute(_OPEN_SQL % "t.id").fetchall()])


class _Everyone:
    """`only` for `_lists` when every person's list is wanted."""

    def __contains__(self, person: object) -> bool:
        return True


# An ask a person snoozed for themselves (backend/inbox_marks.py: a snoozed row of their Inbox marks, `inbox_marks`),
# while its time is to come: who, the item (`ask:<visit>:<requirement>` for an ask on a task, the Needs-you id for any
# other row), the version the snooze saw (`<asked_at>|<ask_version>`), and until when. An ask on a task ends early once
# the bot that asked writes on the task's thread after it: the bot's message is read against when the snooze was set
# (`state_at`), which a pin alone never moves. A thread's or a mail's mark is the Inbox's own, never an ask.
_ASK_VISIT = "substr(s.item_ref, 5, instr(substr(s.item_ref, 5), ':') - 1)"
_ASK_REQUIREMENT = "substr(s.item_ref, 5 + instr(substr(s.item_ref, 5), ':'))"
_INBOX_SNOOZES = (
    "SELECT person_id, item_ref, at_version, until FROM inbox_marks s "
    "WHERE state = 'snoozed' AND until > ? AND item_ref NOT LIKE 'thread:%' AND item_ref NOT LIKE 'mail:%' "
    "AND NOT (item_ref LIKE 'ask:%' AND EXISTS (SELECT 1 FROM requirements r "
    f"JOIN visits v ON v.id = {_ASK_VISIT} JOIN tasks t ON t.id = v.task_id "
    "JOIN messages m ON m.conversation_id = t.conversation_id AND m.sender_id = r.added_by_id "
    f"WHERE r.id = {_ASK_REQUIREMENT} AND r.added_by_id LIKE 'bot:%' AND m.created_at > s.state_at))"
)


def inbox_snoozes(conn: "sqlite3.Connection", *people: str) -> dict[tuple[str, str], tuple[str, str, str]]:
    """The Inbox items people snoozed for themselves that are still snoozed, other than threads and mail, {(person, ask
    id): (asked_at, ask_version, snoozed_until)}, of `people` (everyone's with none). A snooze whose time has come is not read: the ask is back with nothing to clear.
    Read once a snapshot for the same people (read_cache: a write on the connection drops it, so a snooze written in
    the same transaction is read again); each caller gets its own dict, without a snooze whose time came since."""
    from . import hubdb

    def build() -> dict[tuple[str, str], tuple[str, str, str]]:
        sql, args = _INBOX_SNOOZES, [hubdb.now()]
        if people:
            sql += " AND person_id IN (%s)" % ",".join("?" * len(people))
            args += list(people)
        from . import inbox_marks

        out: dict[tuple[str, str], tuple[str, str, str]] = {}
        for r in conn.execute(sql, args).fetchall():
            asked_at, _, version = str(r[2]).partition("|")
            out[(str(r[0]), inbox_marks.ask_id_of(str(r[1])))] = (asked_at, version, str(r[3]))
        return out

    kept = read_cache.value(conn, ("inbox_snoozes", tuple(sorted(set(people)))), build, shared=True)
    now = hubdb.now()
    return {key: found for key, found in kept.items() if found[2] > now}


def prime_file_versions(conn: "sqlite3.Connection", file_ids: Iterable[str]) -> None:
    """Batch-read `bot_files.current_version` for unversioned `page:` refs into the snapshot's read cache, so
    computing `ask_version` for every ask in a Needs-you build does one query instead of one per ask."""
    ids = sorted({str(fid) for fid in file_ids if fid})
    if not ids:
        return
    cached = read_cache.cache(conn)
    if cached is None:
        return
    known: dict[str, int | None] = cached.setdefault(("ask_file_versions",), {})
    missing = [fid for fid in ids if fid not in known]
    if not missing:
        return
    marks = ",".join("?" * len(missing))
    for fid in missing:
        known[fid] = None
    for row in conn.execute(f"SELECT id, current_version FROM bot_files WHERE id IN ({marks})", missing):
        known[str(row[0])] = row[1]


def _pinned(conn: "sqlite3.Connection", ask: Row) -> list[str] | None:
    """What the ask shows, its page first, with every page ref pinned to a version (`page:<file id>@<n>`): an
    unversioned one at the page's current version. None when a page ref names no page with a version."""
    refs = [str(ref) for ref in ask.get("shows") or []]
    page: Row = ask.get("page") or {}
    if page.get("ref") and str(page["ref"]) not in refs:
        refs.insert(0, str(page["ref"]))
    cached = read_cache.cache(conn)
    known: dict[str, int | None] | None = cached.get(("ask_file_versions",)) if cached is not None else None
    out: list[str] = []
    for ref in refs:
        if not ref.startswith("page:"):
            out.append(ref)
            continue
        file_id, _, version = ref[len("page:") :].partition("@")
        if not version.isdigit():
            if known is not None and file_id in known:
                cur = known[file_id]
                if not cur:
                    return None
                version = str(cur)
            else:
                found = conn.execute("SELECT current_version FROM bot_files WHERE id=?", (file_id,)).fetchone()
                if not found or not found[0]:
                    return None
                version = str(found[0])
        out.append(f"page:{file_id}@{int(version)}")
    return out


def prime_earlier_pages(conn: "sqlite3.Connection", rows: Iterable[Row]) -> None:
    """Batch the earlier pages and their audience rows for stage OKs that name no page of their own."""
    from . import files, task_pages

    pairs = [
        (str(row["id"]), str(row["visit"]["id"]))
        for row in rows
        if row.get("visit") and any(r["kind"] == "ok" and not r.get("shows") for r in R.on_stage(conn, row["stage_id"]))
    ]
    pages = task_pages.prime_earlier(conn, pairs)
    if pages:
        files.restricted_page_rows(conn, {p["file_id"] for p in pages})
        E.prime_parts(conn, (p["stage_id"] for p in pages), ())


def _earlier(conn: "sqlite3.Connection", item: Row, requirement: Row) -> Row | None:
    """The page a stage's OK that names nothing to show shows from an earlier stage (task_calls.earlier_page): only a
    page with no audience of its own, which reads as its task does, so the version is one for everyone it asks."""
    from . import files, task_calls

    ask: Row = item.get("ask") or {}
    if ask.get("kind") != "ok" or ask.get("shows") or ask.get("page"):
        return None
    visit_id, _, _ = str(item["id"]).partition(":")
    found: Row | None = task_calls.earlier_page(conn, str(item["task_id"]), visit_id, requirement)
    if not found or files.restricted_page_rows(conn, [found["file_id"]]):
        return None
    return found


def ask_version(conn: "sqlite3.Connection", row: Row, wait: "Wait", requirement: Row | None = None) -> str:
    """What `wait`'s ask asks now, as a short hash: its sentence, the requirement's line and what it shows, each page
    at its current version, and the page an OK that names nothing shows from an earlier stage. A comment on the task is
    not in it, and nothing in it depends on who reads it. The keys a question once filled stay in, always None, so an
    ask a person snoozed before keeps its hash (`snoozed_until`). `requirement` is the ask's, when the caller has it;
    "" when the task's open visit has no such requirement."""
    import hashlib

    from . import task_calls

    if requirement is None:
        requirement = next(
            (s.requirement for s in R.standings(conn, row) if str(s.requirement["id"]) == str(wait.requirement_id)),
            None,
        )
    visit_id = _visit_id(row)
    if requirement is None or not visit_id:
        return ""
    asked = task_calls.ask_shown(conn, row, requirement)
    item: Row = {"id": f"{visit_id}:{requirement['id']}", "task_id": row["id"], "requirement_id": requirement["id"]}
    item.update(ask=asked)
    refs = _pinned(conn, asked)
    shown_before = _earlier(conn, item, requirement) if refs is not None else None
    if refs is not None and shown_before:
        refs = [*refs, str(shown_before["ref"])]
    shown: Row = {key: asked.get(key) for key in ("kind", "line")}
    shown.update(dict.fromkeys(("choices", "brief", "title", "typed")))
    shown.update(refs=list(asked["shows"]) if refs is None else refs, said=wait.line)
    return hashlib.sha1(json.dumps(shown, sort_keys=True, default=str).encode()).hexdigest()[:16]


def snoozed_until(
    conn: "sqlite3.Connection",
    snoozes: Mapping[tuple[str, str], tuple[str, str, str]],
    person: str,
    row: Row,
    wait: "Wait",
    requirement: Row | None = None,
) -> str | None:
    """When the person's snooze of this ask ends, or None when it is not snoozed for them: a snooze holds only while
    the ask is the one they snoozed, asked at the same moment and asking the same (`ask_version`: its words, its
    each page it shows at the same version), so a new ask or a new page version is never hidden."""
    visit_id = _visit_id(row)
    if not wait.ask or not visit_id:
        return None
    found = snoozes.get((person, f"{visit_id}:{wait.requirement_id}"))
    if not found or found[0] != str(wait.since or ""):
        return None
    return found[2] if found[1] == ask_version(conn, row, wait, requirement) else None


def _lists(
    conn: "sqlite3.Connection",
    task_ids: list[str],
    *only_people: str,
    snoozed: str = "hide",
    shots: bool = False,
) -> dict[str, list[Row]]:
    """Needs you from these open tasks (in id order), for every person, or only for `only_people`: each task's waits
    are worked out whoever they are for, and only the chosen people's entries are kept. An ask a person snoozed for
    themselves is left out of their list (`snoozed` "hide"), listed with its `snoozed_until` ("keep"), or the only kind
    listed ("only"). `shots`: the list a person is shown, with paid shots to reconcile (`with_shots`); never a count
    or budget the engine weighs."""
    only: Any = set(only_people) if only_people else _Everyone()
    snoozes = inbox_snoozes(conn, *only_people)
    out: dict[str, list[Row]] = {}
    paused: dict[str, dict[str, Row]] = {}
    seen = _seen(conn)
    fixers: dict[str, str | None] = {}
    from . import paid_renders

    from . import approval_asks

    cards = paid_renders.cards(conn) if shots else {}
    # The engine's slim rows: no body, acceptance or checkpoint, which no wait reads. An entry names its task by number
    # and title, read beside them in one statement. `reviews`: what the linked PRs' reviews covered, which a page's ask
    # reads (task_requirements._new_heads); a pass that reads no page would pay for it.
    read = prime(conn, task_ids, slim=True, reviews=True)
    if snoozes:
        snoozed_visits = {ref.partition(":")[0] for _, ref in snoozes}
        prime_earlier_pages(conn, (row for row in read.values() if _visit_id(row) in snoozed_visits))
    names = _numbers_and_titles(conn, task_ids)
    # Each Paused entry's bots and tasks, as sets beside its ordered lists: a cause many tasks share is looked up once.
    members: dict[tuple[str, str], tuple[set[str], set[str]]] = {}
    for task_id in task_ids:
        row = read[str(task_id)] if str(task_id) in read else E.task(conn, task_id)
        if row is None:  # the query lists only tasks on the engine
            raise LookupError(f"task {task_id} is not on the engine")
        standings = R.standings(conn, row) if row.get("visit") else []
        waits = listed(with_shots(conn, task_id, of(conn, row, seen, standings), cards), row)
        held = next((s for s in standings if pr_conflicts.held(s)), None)
        asks: dict[str, Row] = {str(s.requirement["id"]): s.requirement for s in standings}
        people = sorted({str(wait.who) for wait in waits if wait.state == PERSON and wait.who and wait.who in only})
        for person in people:
            mine = [wait for wait in waits if wait.state == PERSON and wait.who == person]
            if any(wait.about for wait in mine):  # said to them: a sub-task they may not open is not named
                shown = _shown(conn, row, person, mine)
                mine = [unnamed(wait, shown) for wait in mine]
            # What is asked of them, each OK or answer its own entry. The task's own work is not: a task they have with
            # nothing asked lives in Tasks. A task that waits on someone being let in is theirs to share (`share`),
            # once: nothing else can move it.
            work = [wait for wait in mine if not wait.ask and wait.share]
            for wait in [wait for wait in mine if wait.ask] + work[:1]:
                asked = asks.get(str(wait.requirement_id))
                if (
                    wait.ask
                    and asked
                    and approval_asks.gate(asked)
                    and not approval_asks.carded(conn, row, standings, asked)
                ):
                    continue  # a stage's Human approval is asked in a comment on the task (approval_asks)
                until = snoozed_until(conn, snoozes, person, row, wait, asked) if snoozes else None
                if (snoozed == "hide" and until) or (snoozed == "only" and not until):
                    continue
                line = wait.line
                if held and wait.ask:
                    line = R.sentences(line, pr_conflicts.ask_line(conn, held))
                out.setdefault(person, []).append(
                    {
                        "kind": "ask" if wait.ask else "task",
                        "task_id": task_id,
                        "number": names.get(str(task_id), row).get("number"),
                        "title": names.get(str(task_id), row).get("title"),
                        "pipeline_id": row["pipeline_id"],
                        "stage_id": row["stage_id"],
                        "requirement_id": wait.requirement_id if wait.ask else None,
                        "visit_id": _visit_id(row) if wait.ask else None,
                        "line": line,
                        "missing": [each.line for each in (work if not wait.ask else [wait])],
                        "since": min((each.since or "" for each in work), default="") if not wait.ask else wait.since,
                        **({"snoozed_until": until} if until else {}),
                    }
                )
        if snoozed == "only":
            continue  # only the asks a person snoozed: no Paused cause
        for wait in waits:
            if wait.state != PAUSED or not wait.who:
                continue
            if wait.line.endswith(task_wakes.BEING_SET_UP) and _agent_ops_reviews(conn, wait.who):
                continue  # Agent Ops is setting it up, and its task starts when the bot is live: no person row
            if wait.line.endswith(task_wakes.RUN_HELD) and _agent_ops_reviews(conn, wait.who):
                continue  # Agent Ops has the held run's review task (execution._hand_to_maintainer): no person row
            if wait.line.endswith(task_wakes.ENDS_BY_ITSELF):
                # Agent Ops has the task to find why its runs can't start (bot_stops.cant_start), or the hold on its run or
                # on this task lifts by itself (a claim hold's wait, a quarantine's cooldown): no person row
                continue
            if task_wakes.cannot_run(conn, wait.who, seen) in task_wakes.STARTS_BY_ITSELF:
                continue  # its cloud machine is on its way, or its login's usage limit resets: no person row
            if wait.fix:
                # A cause of the company's (Connect GitHub): its Owner fixes it, once for every task it holds up.
                fixer = company_person(conn)
            else:
                if wait.who not in fixers:
                    fixers[wait.who] = _fixer(conn, wait.who, seen.get(actor_id(wait.who)))
                fixer = fixers[wait.who]
            if not fixer or fixer not in only:
                continue
            fresh: Row = {"kind": "paused", "line": wait.line, "bots": [], "tasks": [], "since": wait.since or ""}
            if wait.fix or wait.href:
                fresh["href"] = wait.fix or wait.href
            entry = paused.setdefault(fixer, {}).setdefault(wait.line, fresh)
            bots, tasks = members.setdefault((fixer, wait.line), (set(), set()))
            if wait.who not in bots:
                bots.add(wait.who)
                entry["bots"].append(wait.who)
            if task_id not in tasks:
                tasks.add(task_id)
                entry["tasks"].append(task_id)
            entry["since"] = min(entry["since"], wait.since or "")
    for fixer, entries in paused.items():
        out.setdefault(fixer, []).extend(entries.values())
    return {
        person: sorted(items, key=lambda item: (item["since"] or "", item.get("task_id") or "", item["line"]))
        for person, items in out.items()
    }


def _numbers_and_titles(conn: "sqlite3.Connection", task_ids: list[str]) -> dict[str, Row]:
    """{task id: {"number", "title"}} for these tasks, one statement: what a Needs you entry names its task by."""
    return {
        str(row[0]): {"number": row[1], "title": row[2]}
        for row in conn.execute(
            "SELECT id,number,title FROM tasks WHERE id IN (SELECT value FROM json_each(?))",
            (json.dumps([str(task_id) for task_id in task_ids]),),
        )
    }


def listed(waits: list[Wait], row: Row) -> list[Wait]:
    """The waits of a task that go in Needs you. A task a bot snoozed lists only what is asked of a person, the OKs and
    answers and a cause they fix first (`Wait.fix`): a bot's snooze never hides an ask, and sets the rest aside. Any
    other task, all of them (a task a person snoozed is not listed)."""
    snooze: Row = row.get("snooze") or {}
    if not snooze:
        return waits
    if not is_bot(snooze.get("by_id")):
        return []
    return [wait for wait in waits if (wait.state == PERSON and wait.ask) or wait.fix]


def _agent_ops_reviews(conn: "sqlite3.Connection", bot: str) -> bool:
    """Whether Agent Ops reviews this bot's held runs: it is in the company and the bot is not Agent Ops itself."""
    from . import hubdb

    maintainer = str(hubdb.FLEET_MAINTAINER)
    return actor_id(bot) != maintainer and bool(read_cache.one(conn, "SELECT 1 FROM bots WHERE id=?", (maintainer,)))


def _fixer(conn: "sqlite3.Connection", bot: str, cause: str | None) -> str | None:
    """The person who can get a bot running again: the company's owner for a cause that stops every bot, else the
    bot's owner while they are still here, else the company's owner. An owner who cannot act gives the person the
    company falls back on (`company_person`).
    One person's Needs you reads only `candidates`: a new way this names a person must be added there."""
    if cause not in task_wakes.COMPANY_WIDE:
        owner = _bot_owner(conn, bot)
        if owner:
            return owner
    return company_person(conn)
