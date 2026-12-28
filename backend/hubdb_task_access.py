# pyright: strict
"""Task access: who works a task and who may read a private one.

`task_private_readable`, the one rule for who reads a private task: its parties, its reader list (`task_readers`,
`set_task_readers`), bot parties' managers, the General Manager's narrow right and a shared Assistant run reading as
its person (`RunPrincipal`, `run_principal`, `read_as`). Around it: the stage readers a pipeline lets in
(`stage_read_held`, `refuse_stage_reader`), the one person a bot-only private task may reach (`task_reach`), whether
a new task is private (`new_task_private`), the built-in owners' slugs, a new bot's id and folder, and task numbers.

Split out of hubdb.py, which re-exports every name here, so `H.task_private_readable` and `from .hubdb import ...`
callers are unchanged. This module imports nothing from hubdb at load, so hubdb can import it; it reaches hubdb's names
(its own moved ones too) through `_H()` when it runs, so a test that patches `H.task` or `H.bot` patches every caller.
"""

import json
import os
import re
from collections.abc import Callable
from typing import Any, cast

from .hubdb_identity import writer_refusal
from .hubdb_core import hub as _H


# What hubdb re-exports: the private ones too, which hubdb itself and its callers use.
__all__ = [
    "GENERAL_MANAGER",
    "general_manager_acts",
    "task_private",
    "task_private_readable",
    "direct_task_human",
    "company_task_collaborator",
    "company_task_bot_collaborator",
    "company_task_role_bot",
    "company_task_stage_mover",
    "assigned_tasks",
    "stage_read_held",
    "STAGE_READ_FILED",
    "stage_read_only",
    "refuse_stage_reader",
    "assistant_turn_person",
    "task_readers",
    "reader_names",
    "task_reader",
    "reader_actors",
    "_reader_target",
    "RunPrincipal",
    "read_as",
    "running_as",
    "run_principal",
    "assistant_actor",
    "refuse_shared_assistant",
    "task_parties",
    "new_readers",
    "may_change_readers",
    "may_add_assignment_reader",
    "COMPANY_READERS_NOTE",
    "set_task_readers",
    "MAX_TASK_READERS",
    "bot_only",
    "task_reach_refusal",
    "subtask_flows_up",
    "task_reach",
    "_task_private_writer",
    "private_tasks_default",
    "new_task_private",
    "PRIVATE_BY_TEMPLATE",
    "RULES_OWNER",
    "DESIGN_OWNER",
    "TOOLS_OWNER",
    "LOOP_AGENT",
    "RELATIONSHIP_WORKER",
    "new_bot_id",
    "bot_folder",
    "bot_folders_taken",
    "free_bot_folder",
    "folder_clash",
    "bot_repository_name",
    "isolate_private_task",
    "task_reopen_hint",
    "_number_free",
    "_next_number",
    "number_task",
    "number_pipeline",
    "_labels",
]


GENERAL_MANAGER = "bot:general-manager"


def general_manager_acts(conn: Any, actor: Any, row: Any):
    """The General Manager's narrow mover right (docs/general-manager.md): on a task it may read it moves and closes it with
    a note, relates, comments and reassigns within the department. It is not a `mover` (no lane, number, labels or
    tags) and never a bot with rights on a bot, a credential, a send or spending. The slug alone is not
    enough: the bot behind it must be built from the general-manager template, so a bot someone names the same cannot ride on
    it. A private task it is not on stays unreadable (task_private_readable), so this never widens privacy."""
    H = _H()
    if actor != H.GENERAL_MANAGER or not row:
        return False
    built: dict[str, Any] | None = (
        H._one(conn, f"SELECT s.template AS template FROM bot_config bc {H.BS.JOIN} WHERE bot=?", ("general-manager",))
        if H._has_table(conn, "bot_config")
        else None
    )
    return (built or {}).get("template") == "general-manager" and H.task_private_readable(conn, actor, row)


def direct_task_human(actor: Any) -> bool:
    H = _H()
    return bool(H.is_human(actor) and not H.VIA.get())


def company_task_collaborator(actor: Any, row: Any) -> bool:
    """A direct person may collaborate after the caller has checked roster membership and task access."""
    return row.get("lane") == "company" and direct_task_human(actor)


def company_task_bot_collaborator(conn: Any, actor: Any, row: Any) -> bool:
    """An active, non-onboarding workspace bot that works tasks may edit normal fields on a non-private company task."""
    H = _H()
    if not H.is_bot(actor) or row.get("lane") != "company" or H.task_private(conn, row):
        return False
    slug = H.actor_id(actor)
    bot = H.bot(conn, slug)
    if not bot or bot.get("state") != "active" or H._onboarding(conn, slug):
        return False
    return H.task_taking_refusal(conn, H.TICO_ACTOR, actor) is None


def company_task_role_bot(conn: Any, actor: Any, row: Any) -> bool:
    """A bot a person put on a company task in a role (its developer, its QA) and that may collaborate on it."""
    if not company_task_bot_collaborator(conn, actor, row):
        return False
    held = conn.execute(
        "SELECT 1 FROM task_roles WHERE task_id=? AND actor=? AND added_by LIKE 'human:%' LIMIT 1", (row["id"], actor)
    ).fetchone()
    return held is not None


def company_task_stage_mover(conn: Any, actor: Any, row: Any) -> bool:
    """Who moves a company task between its stages without being able to work it: a direct teammate, or a bot a
    person put on it in a role. Neither finishes, closes or reopens it."""
    return company_task_collaborator(actor, row) or company_task_role_bot(conn, actor, row)


def task_private(conn: Any, row: Any):
    """Read partial rows conservatively; callers often select only the task's identity fields."""
    H = _H()
    if not row:
        return True
    row = dict(row)
    if "private" in row:
        return bool(row["private"] is None or row["private"])
    found = H._one(conn, "SELECT private FROM tasks WHERE id=?", (row["id"],))
    return not found or bool(found["private"] is None or found["private"])


def task_private_readable(conn: Any, actor: Any, row: Any):
    """Private tasks admit their parties, a person assignee, their readers (`tasks.readers`, a group's by its members),
    bot parties’ org-chart managers, meeting participants and the Rules Owner page copies' readers."""
    H = _H()
    if not row:
        return False
    if isinstance(actor, tuple):  # a person and whom they act as (task_privacy.actor), filed OKs included
        from . import task_privacy

        return cast(Any, task_privacy).principals_read(conn, actor, row)
    if actor == H.bot_actor(H.RELATIONSHIP_WORKER) and not isinstance(actor, H.RunPrincipal):
        return False  # the relationship worker reads only in a run (Auth.relationship_scope)
    row = dict(row)
    nobody = own = False
    if isinstance(actor, H.RunPrincipal) and actor != H.assistant_actor(conn):
        if actor == H.bot_actor(H.RELATIONSHIP_WORKER):
            from . import channel_hooks, read_cache, relationship_runs

            # As Auth.relationship_scope reads it, from the same snapshot cache: a run whose sponsor may no longer read
            # the relationship reads nothing.
            auth = channel_hooks.calls().auth()
            bound = auth and read_cache.value(
                conn,
                ("relationship_read_scope", actor.attempt),
                lambda: (
                    b
                    if (b := relationship_runs.scope(conn, actor.attempt))
                    and relationship_runs.claimable(conn, auth, b)
                    else None
                ),
                shared=True,
            )
            return bool(
                bound
                and relationship_runs.task_matches(conn, bound, row)
                and H.task_private_readable(conn, bound.sponsor, row)
            )
        actor = str(actor)
    if isinstance(actor, H.RunPrincipal):
        # One Assistant serves everyone (rooms.run_scope): in a person's own chat it reads exactly what they read, by
        # their own rule (page copies included); a routine turn reads its own task and no other private one; a run whose
        # person may no longer sign in reads nothing; a run for nobody reads no private task (below).
        from .rooms import run_scope  # pyright: ignore[reportUnknownVariableType]

        kind, value = run_scope(conn, actor.attempt)
        if kind == "person":
            return H.task_private_readable(conn, value, row)
        if kind == "gone":
            return False
        # Its own routine turn is still a page copy's to deny (below), as Auth.task_sql denies it.
        own = kind == "task" and row.get("id") == value
        actor, nobody = str(actor), True
    from . import counsel

    copied = cast(Any, counsel).page_copies(conn).get(row["id"])
    if copied and (not copied["removed"] or copied["page"]["state"] == "deleted"):
        from . import teammate_access

        # Native hub connections autocommit. A read gate must not leave their later writes in a new transaction.
        outside = not conn.in_transaction
        try:
            if not cast(Any, counsel).page_copy_readable(
                conn, copied, cast(Any, teammate_access)._viewer_for(conn, actor)
            ):
                return False
        finally:
            if outside and conn.in_transaction:
                conn.rollback()
    if own or not H.task_private(conn, row):
        return True
    if "owner_id" not in row or "requester_id" not in row:
        row = H.task_untagged(conn, row["id"])
        if not row:
            return False
    if nobody:
        return False  # a run of the shared Assistant for nobody (above)
    if actor in (row["owner_id"], row["requester_id"]):
        return True
    if H.is_human(actor) and (
        actor == row["assignee_id"] if "assignee_id" in row else row["id"] in H.assigned_tasks(conn, actor)
    ):
        return True  # a person assignee reads it as its requester does; an agent assignee or a manager gains nothing
    # Guard S4: non-direct-human credentials never receive reporting-line chain inheritance on private tasks.
    # Full org-chain access (human & bot reports + Owner/Admin) requires `direct_human=True` below.
    from .channel_hooks import calls

    if row['id'] in calls().participant_tasks(conn, actor):
        return True
    task_id = row["id"]
    if "readers" not in row:
        extra = H._one(conn, "SELECT readers, assignee_id, live_meeting_id FROM tasks WHERE id=?", (task_id,)) or {}
        row = {**row, **extra}
    if H.task_reader(conn, actor, row):
        return True
    if calls().follow_up_reader(conn, actor, task_id):
        return True
    if getattr(actor, "direct_human", False):
        from . import visibility

        return visibility.task_chain_readable(conn, actor, row)
    return False


def assigned_tasks(conn: Any, actor: Any):
    """The ids of the tasks `actor` is the assignee of, read once per snapshot from tasks_assignee: a partial row
    (row_clock.PARTIES, task_privacy.STATUS_TASK_COLUMNS, whose covering indexes leave the column out) is checked
    without reading its whole task."""
    from . import read_cache

    return read_cache.value(
        conn,
        ("assigned_tasks", actor),
        lambda: frozenset(r[0] for r in conn.execute("SELECT id FROM tasks WHERE assignee_id=?", (actor,))),
        shared=True,
    )


def stage_read_held(conn: Any, actor: Any, row: Any):
    """The stage by whose hold alone `actor` reads private task `row`, or None. Either it holds the task's stage as
    the bot the pipeline names for it (task_engine.names), as its owner, and would not read the task otherwise; or it
    filed `row` (or a task above it) from a private task it read that way (`STAGE_READ_FILED`), so what it copied there
    is held as the source is. Such a bot reads the task and cannot share it: it adds no reader, gives the task to
    nobody, and what it files from it stays private with the task's readers (spec: a private task's stage bot can read
    it while it holds the stage)."""
    H = _H()
    if not row or not H.is_bot(actor):
        return None
    row = dict(row)
    if "owner_id" not in row or "requester_id" not in row or "stage_id" not in row:
        row = H.task_untagged(conn, row["id"]) or {}
    if not row or not H.task_private(conn, row):
        return None
    filed = H._one(
        conn,
        "SELECT note FROM history_events WHERE subject_type='task' AND subject_id=? AND kind=? AND new=? LIMIT 1",
        (row["id"], H.STAGE_READ_FILED, actor),
    )
    if filed:
        return filed["note"] or "its stage"
    if actor != row.get("owner_id"):
        return None
    stage = H._one(conn, "SELECT * FROM stages WHERE id=?", (row.get("stage_id"),)) if row.get("stage_id") else None
    from . import task_engine

    if not stage or not task_engine.names(stage, actor):
        return None
    return None if H.task_private_readable(conn, actor, {**row, "owner_id": None}) else stage["name"]


# The history kind that marks a task filed by a bot from a private task it read only by holding its stage; `new` is
# the bot, `note` the stage's name. The bot shares that task no more than its source.
STAGE_READ_FILED = "stage_read_filed"


def stage_read_only(conn: Any, actor: Any, row: Any):
    """Whether `actor` reads private task `row` only by holding a stage (`stage_read_held`)."""
    H = _H()
    return H.stage_read_held(conn, actor, row) is not None


def refuse_stage_reader(conn: Any, actor: Any, row: Any):
    """Refuse a share (a reader, a give, a new owner, a task for someone else) by a bot that reads the task only by
    holding a stage."""
    H = _H()
    held = H.stage_read_held(conn, actor, row)
    if held:
        H.refuse(
            conn,
            actor,
            "identity",
            f"You can read this while you hold {held}; only someone it is shared with can share it",
            task=row["id"],
        )


def assistant_turn_person(who: Any):
    """Whether `who` is a person's own Assistant turn: the person acts, and the Assistant's bot is its task actor."""
    return getattr(who, "via", "") == "assistant" and who.role in ("owner", "human")


# Who can see a private task: its requester and owner, and its reader list (`tasks.readers`, a JSON list of people,
# bots and `group:<id>`s). A group reader names everyone in it and in the groups under it, decided at each check, so
# leaving the group takes the access away. Anyone who may change the task changes the list (set_task_readers), and
# each add and remove is in the task's history. The inherited readers (bot parties' managers, meeting participants,
# The Rules Owner page copies) are task_private_readable's and are never listed.


def task_readers(row: Any):
    """The task's reader list as stored: people, bots and `group:<id>`s, in the order they were added."""
    H = _H()
    value = cast("dict[str, Any]", row or {}).get("readers")
    if isinstance(value, (list, tuple)):
        return list(cast("list[Any]", value))
    return [a for a in cast("list[Any]", H._json(value, []) or []) if isinstance(a, str) and a]


def reader_names(conn: Any, actor: Any):
    """The reader-list values that name `actor`: itself and every group it is in (its own and each one above it). The
    shared Assistant is named by itself alone: no group lends it a private task (refuse_shared_assistant)."""
    H = _H()
    from . import people as P, views

    if actor == H.assistant_actor(conn):
        return [actor]

    roster: Any = cast(Any, views).roster(conn, shared=True)
    if H.is_bot(actor):
        own = cast(Any, P).team_of(H.actor_id(actor), cast(Any, views).entries(conn, shared=True), roster) or ""
    elif H.is_human(actor):
        own = cast("dict[str, Any]", cast(Any, P).person(H.actor_id(actor), roster) or {}).get("team") or ""
    else:
        own = ""
    return [actor] + [
        "group:" + g for g in cast("list[Any]", cast(Any, P).group_chain(own, roster) or ([own] if own else []))
    ]


def task_reader(conn: Any, actor: Any, row: Any):
    """Whether `actor` is on the task's reader list, by name or through a group."""
    H = _H()
    readers = H.task_readers(row)
    if not readers or not actor:
        return False
    if actor in readers:
        return True
    return any(r.startswith("group:") for r in readers) and bool(set(readers) & set(H.reader_names(conn, actor)))


def reader_actors(conn: Any, row: Any):
    """The people and bots the reader list names, each group's by its members now."""
    H = _H()
    from .teammate_access import group_member_actors  # pyright: ignore[reportUnknownVariableType]

    out: set[Any] = set()
    for reader in H.task_readers(row):
        # A group lends the shared Assistant no private task (reader_names), so it is not among the group's readers.
        out |= (
            group_member_actors(conn, reader[6:]) - {H.assistant_actor(conn)}
            if reader.startswith("group:")
            else {reader}
        )
    return out


def _reader_target(conn: Any, actor: Any, value: Any):
    """A reader list value from what a caller named: a person, a bot or `group:<id>`; refused otherwise."""
    H = _H()
    value = str(value or "").strip()
    if value.startswith("group:"):
        from . import views

        if value[6:] not in (
            cast("dict[str, Any]", cast(Any, views).roster(conn, shared=True) or {}).get("org_groups") or {}
        ):
            H.refuse(conn, actor, "not-found", f"no group {value[6:]}")
        return value
    who = H.resolve_actor(conn, value)
    if not who or not (
        H.is_human(who) and H.human(conn, H.actor_id(who)) or H.is_bot(who) and H.bot(conn, H.actor_id(who))
    ):
        H.refuse(conn, actor, "not-found", f"{value} is not a person, bot or group on the team")
    return who


class RunPrincipal(str):
    """The shared Assistant as the identity of one of its runs (task_privacy.actor): it reads a task as the person that
    run works for (task_private_readable). Equal to the plain actor everywhere else; a server-side check about the
    Assistant itself (a wake, a notice, an owner) passes the plain actor and is not narrowed."""

    attempt = ""

    def __repr__(self):
        # The cache key of a read made as it (threads, execution): one run's reads are never another's.
        return f"RunPrincipal({str(self)!r}, {self.attempt!r})"


def read_as(conn: Any, actor: Any):
    """The actor a read check names, as it sees: the person, for a run of the shared Assistant in their own chat
    (rooms.run_scope); "" for one whose person may no longer sign in; anyone else as themselves."""
    H = _H()
    if not isinstance(actor, H.RunPrincipal) or actor != H.assistant_actor(conn):
        return actor
    from .rooms import run_scope  # pyright: ignore[reportUnknownVariableType]

    kind, value = run_scope(conn, actor.attempt)
    return value if kind == "person" else "" if kind == "gone" else str(actor)


def running_as(conn: Any, actor: Any):
    """`actor`, as the run of the request reads (RUN): the shared Assistant's run is a RunPrincipal (rooms.run_scope)."""
    H = _H()
    attempt = H.RUN.get()
    return H.run_principal(actor, attempt) if attempt and actor == H.assistant_actor(conn) else actor


def run_principal(actor: Any, attempt: Any):
    H = _H()
    principal = H.RunPrincipal(actor)
    principal.attempt = attempt
    return principal


def assistant_actor(conn: Any = None):
    """The shared Assistant's actor: the connection's settings' `assistant_bot`, else TICO_ASSISTANT_BOT (as new_bot_id
    reads it)."""
    slug = getattr(getattr(conn, "settings", None), "assistant_bot", "") or os.environ.get("TICO_ASSISTANT_BOT", "")
    return "bot:" + (str(slug).strip() or "assistant")


def refuse_shared_assistant(conn: Any, actor: Any, *parties: Any, task: Any = None):
    """One Assistant serves everyone: a private task is never the shared Assistant's, as owner, requester, assignee or
    reader, or its background and routine runs would read one person's private work for all. Its person's work goes to a
    person or another agent. A group it is in or a bot that reports to it lends it no read of a private task
    (reader_names, task_rights.private_subjects), so those are not refused here."""
    H = _H()
    if H.assistant_actor(conn) in parties:
        H.refuse(
            conn,
            actor,
            "private",
            "A private task can't be the shared Assistant's: give it to a person or another agent",
            task=task,
        )


def task_parties(row: Any):
    """Who holds or reads a task: its owner, requester, assignee and readers (refuse_shared_assistant)."""
    H = _H()
    row = row or {}
    return (row.get("owner_id"), row.get("requester_id"), row.get("assignee_id"), *H.task_readers(row))


def new_readers(conn: Any, actor: Any, row: Any, names: Any):
    """The readers `names` would add to task `row`: not on its list yet, and not its requester or owner, who read it
    already. A bot adds people and bots only: a group may be the whole company, which only a person opens it to."""
    H = _H()
    have = set(H.task_readers(row)) | {row.get("owner_id"), row.get("requester_id")}
    added = [r for r in dict.fromkeys(H._reader_target(conn, actor, v) for v in names) if r not in have]
    H.refuse_shared_assistant(conn, actor, *added, task=row.get("id"))
    if H.is_bot(actor) and any(r.startswith("group:") for r in added):
        H.refuse(conn, actor, "identity", "Only a person adds a group to Who can see")
    return added


def may_change_readers(conn: Any, actor: Any, row: Any, mover: Any = None):
    """Whoever may change the task (task_update's identity rule) changes its readers: its parties, their managers and
    delegates, a party above it, or a task mover."""
    H = _H()
    if mover is None:
        mover = H.is_human(actor) and H.can_move(conn, actor)
    return actor == H.TICO_ACTOR or H._task_party(conn, actor, row) or bool(H.task_mover(conn, actor, row, mover))


def may_add_assignment_reader(conn: Any, actor: Any, row: Any, bot: Any, mover: Any = None) -> bool:
    """Whether an assignment may add a new bot to the reader list, using the assigner's existing access."""
    H = _H()
    if H.is_human(actor) and H.VIA.get():
        from .auth import CURRENT_CONFIRMED_IDENTITY

        confirmed = CURRENT_CONFIRMED_IDENTITY.get()
        if not confirmed or confirmed.actor != actor:
            return False
    return bool(
        actor
        and H.is_bot(bot)
        and bot != H.assistant_actor(conn)
        and bot != row.get("requester_id")
        and H.task_private(conn, row)
        and _can_write_task(conn, actor, row)
        and H.may_change_readers(conn, actor, row, mover)
        and not H.stage_read_only(conn, actor, row)
        and bot not in (readers := H.task_readers(row))
        and len(readers) < H.MAX_TASK_READERS
        and H._actor_exists(conn, bot)
        and writer_refusal(conn, actor, row["id"]) is None
    )


def add_assignment_reader(conn: Any, actor: Any, row: Any, bot: Any, mover: Any = None) -> bool:
    """Keep an assigned bot's access after it stops holding the task."""
    if not may_add_assignment_reader(conn, actor, row, bot, mover):
        return False
    before = _H().task_readers(row)
    _write_readers(conn, row["id"], actor, before, [*before, bot])
    return True


COMPANY_READERS_NOTE = "company task: visible to all"


def set_task_readers(
    conn: Any,
    actor: Any,
    task_id: Any,
    add: Any = (),
    remove: Any = (),
    *,
    replace: Any = None,
    mover: Any = None,
    check: Any = None,
):
    """Add and remove readers of private task `task_id` (or `replace` the whole list); each change is a task event.
    `check(added)` may refuse the readers being added (task_privacy.require_readers). Returns the list as it is now."""
    H = _H()
    H._writer(conn, actor, task_id=task_id)
    row = H.task_untagged(conn, task_id)
    if not row:
        H.refuse(conn, actor, "not-found", f"no task {task_id}")
    H._task_private_writer(conn, actor, row)
    if not H.task_private(conn, row):
        return []
    H.refuse_stage_reader(conn, actor, row)
    if not H.may_change_readers(conn, actor, row, mover):
        H.refuse(
            conn,
            actor,
            "identity",
            "Only the requester, owner, their managers or a task mover change who sees a private task",
        )
    before = H.task_readers(row)
    if replace is not None:
        fresh = H.new_readers(conn, actor, row, replace)
        wanted = [
            r for r in dict.fromkeys(H._reader_target(conn, actor, v) for v in replace) if r in before or r in fresh
        ]
    else:
        gone = {
            H._reader_target(conn, actor, v) if str(v).startswith("group:") else H.resolve_actor(conn, v) or v
            for v in remove
        }
        kept = [r for r in before if r not in gone]
        fresh = [r for r in H.new_readers(conn, actor, row, add) if r not in kept]
        wanted = kept + fresh
    if fresh and check:
        check(fresh)
    if len(wanted) > H.MAX_TASK_READERS:
        H.refuse(conn, actor, "lint", f"A private task lists at most {H.MAX_TASK_READERS} readers: add a group instead")
    _write_readers(conn, task_id, actor, before, wanted)
    return wanted


def _write_readers(conn: Any, task_id: str, actor: str, before: list[str], wanted: list[str]) -> None:
    if wanted == before:
        return
    H = _H()
    conn.execute(
        "UPDATE tasks SET readers=?, updated_at=? WHERE id=?", (H._dump(wanted) if wanted else None, H.now(), task_id)
    )
    for reader in before:
        if reader not in wanted:
            H._task_event(conn, task_id, actor, "reader", reader, None, "")
    for reader in wanted:
        if reader not in before:
            H._task_event(conn, task_id, actor, "reader", None, reader, "")


MAX_TASK_READERS = 50


# A private task with no person on it (a bot's task for another bot, or for itself) would have no way to reach anyone:
# every hand-off from its runs is refused because nobody it could go to reads it. Its owning bot may bring in ONE
# person by handing them work: a subtask under it, or an ask on it. That person becomes a reader
# of that task and nothing else: not its parent, its other subtasks, or anything the run also carries. Once a person
# reads it, a hand-off to anyone else is refused: a person on the task widens it (Who can see), not the bot.


def bot_only(row: Any):
    """No person on this task: its requester and owner are both bots (the same bot for a bot's task to itself), and
    no person is on its reader list."""
    H = _H()
    return (
        H.is_bot(row.get("requester_id") or "")
        and H.is_bot(row.get("owner_id") or "")
        and not any(H.is_human(r) for r in H.task_readers(row))
    )


def task_reach_refusal(conn: Any, actor: Any, row: Any, person: Any):
    """Why `actor` may not make `person` a reader of private task `row`, or None when it may (or they already read
    it). The words are the refusal a create or an ask gives, and a dry-run gives the same."""
    H = _H()
    if not row or not H.task_private(conn, row) or H.task_private_readable(conn, person, row):
        return None
    row = H.task_untagged(conn, row["id"]) or row
    who = H.actor_id(person)
    if not H.is_human(person) or not H.human(conn, who):
        return f"{person} is not a person on the team"
    people = [r for r in H.task_readers(row) if H.is_human(r)]
    if people and H.is_bot(row.get("requester_id") or "") and H.is_bot(row.get("owner_id") or ""):
        names = ", ".join(H.actor_name(conn, p) for p in people)
        return (
            f"This private task already reached {names}, and {who} cannot read it: hand this to {names}, or ask "
            "a person on the task to add them under Who can see"
        )
    if not H.bot_only(row):
        return "Private task content stays with its requester and current owner"
    if not H.task_represents(conn, actor, row["owner_id"]):
        return "Only the bot that owns a private task or its managers bring a person into it"
    for parent_id in H.TR.ancestors(conn, row["id"]):
        parent = H.task_untagged(conn, parent_id)
        if (
            parent
            and H.task_private(conn, parent)
            and not H.bot_only(parent)
            and not H.task_private_readable(conn, person, parent)
        ):
            return (
                f"A private task above this one has a person on it whom {who} cannot read, so its work "
                f"cannot reach {who}"
            )
    return None


def subtask_flows_up(conn: Any, row: Any, parent: Any):
    """Whether private subtask `row`'s words may reach readers of `parent`, its private parent, who cannot read the
    subtask: every party and reader of the subtask reads the parent. The person a bot handed a subtask or an ask
    under its task reads that task, so their answer comes back to the task it was asked for, and to nobody that task
    does not already have."""
    H = _H()
    if not row or not parent or not H.task_private(conn, parent) or H.TR.parent_of(conn, row["id"]) != parent["id"]:
        return False
    row = H.task_untagged(conn, row["id"]) or {}
    parties = [p for p in (row.get("requester_id"), row.get("owner_id")) if p] + sorted(H.reader_actors(conn, row))
    return bool(parties) and all(H.task_private_readable(conn, p, parent) for p in parties)


def task_reach(conn: Any, actor: Any, row: Any, person: Any):
    """Make `person` a reader of private task `row` (task_reach_refusal said yes); a no-op when they already read it.
    Recorded in the task's history, so its parties see who it reached."""
    H = _H()
    if H.task_private_readable(conn, person, row):
        return
    readers = H.task_readers(H.task_untagged(conn, row["id"]))
    conn.execute("UPDATE tasks SET readers=? WHERE id=?", (H._dump(readers + [person]), row["id"]))
    H._task_event(conn, row["id"], actor, "reader", None, person, "")


def _can_write_task(conn: Any, actor: Any, row: Any) -> bool:
    # Tico performs internal maintenance; it is never an authenticated task reader.
    H = _H()
    if H.actor_kind(actor) == "integration":
        from . import issue_sync

        # Two-way issue sync's integration writes only the task its active pair syncs, which its owner consented to.
        return bool(issue_sync.integration_task(conn, actor, row["id"]))
    return bool(actor == H.TICO_ACTOR or H.task_private_readable(conn, actor, row))


def _task_private_writer(conn: Any, actor: Any, row: Any):
    if not _can_write_task(conn, actor, row):
        _H().refuse(conn, actor, "not-found", "Task not found")


def private_tasks_default(conn: Any, actor: Any, declared: Callable[[Any], Any] | None = None):
    """`declared(slug)` answers from bot configurations already read (backend/bot_rows.py)."""
    H = _H()
    if not H.is_bot(actor) or not H._has_table(conn, "bot_config"):
        return False
    from .shared_bots import declared as stored, source_of  # pyright: ignore[reportUnknownVariableType]

    declared = declared or (lambda slug: cast(Any, stored)(conn, slug))
    config = declared(H.actor_id(actor))
    if source_of(config):
        config = declared(source_of(config))
    return config.get("private_tasks_default", config.get("template") in H.PRIVATE_BY_TEMPLATE) is True


def new_task_private(
    conn: Any,
    actor: Any,
    target: Any,
    private: Any = None,
    *,
    bot: Any = None,
    parent: Any = None,
    pipeline: Any = None,
):
    """Whether a task `actor` is about to file for `target` is private: the one rule every create uses (task_create,
    the route's task_privacy.new_task, the private_readers.will_be_private preview). Whoever files it chooses; privacy
    never spreads to it from where it came from, so neither a private parent nor a run on private work makes it
    private. In order:

    1. a container that holds it privately wins whatever was asked: a private `pipeline` (backend/private_pipelines.py),
       or a `parent` its filer reads only by holding that parent's stage (`stage_read_held`; task_create seals it);
    2. an explicit choice (`private` True or False) wins, except that a bot's `false` never publishes past a sensitive
       default;
    3. else a sensitive default: the filer's, the acting `bot`'s or the owner's template (`private_tasks_default`);
    4. else it is not private.

    `bot` is the bot filing it, itself or for a person (any truthy value when it is not named): its `false` is no
    choice against a sensitive default. A thread's or a meeting's narrower audience is its caller's choice of
    `private=True` (thread_tasks.private, meeting_items.push_task)."""
    H = _H()
    from . import private_pipelines

    if private_pipelines.is_private(pipeline) or (parent and H.stage_read_held(conn, actor, parent)):
        return True
    sensitive = (
        H.private_tasks_default(conn, actor)
        or bool(target and H.private_tasks_default(conn, target))
        or bool(isinstance(bot, str) and bot and H.private_tasks_default(conn, bot))
    )
    if private is not None and not (private is False and bot and sensitive):
        return bool(private)
    return sensitive


# The templates whose tasks are private unless their config says otherwise: a general counsel's, and the Rules Owner's (a
# document's text and a can-I question are a company's own, so a teammate who cannot read the source cannot read them).
PRIVATE_BY_TEMPLATE = ("general-counsel", "rules-owner")


# The built-in Rules Owner's slug (backend/counsel.py): reserved under Tico's own name, so a company's own bot named
# "counsel" (a legal team's, say) is never taken for it.
RULES_OWNER = "rules-owner"


# The built-in Design Owner's slug (docs/onboarding.md): it owns design and keeps the brand book.
DESIGN_OWNER = "design-owner"


# The built-in Tools Owner's slug: it owns the Tools page, its chat and its key cards (backend/page_owners.py).
TOOLS_OWNER = "tools-owner"


# The built-in Loop Agent's slug: it reads a scope's Improve digest and proposes changes (backend/improve.py).
LOOP_AGENT = "loop-agent"


RELATIONSHIP_WORKER = "relationship-worker"


def new_bot_id(slug: Any):
    """The id a new bot is created with: its slug for a product bot (PRODUCT_BOT_SLUGS, or the Assistant an install
    names with TICO_ASSISTANT_BOT), else a UUIDv7."""
    H = _H()
    assistant = os.environ.get("TICO_ASSISTANT_BOT", "").strip()
    if slug == H.AGENT_OPS_SLUG:
        return H.FLEET_MAINTAINER
    return slug if slug in H.PRODUCT_BOT_SLUGS or (assistant and slug == assistant) else H.uuid7()


def bot_folder(bot_id: Any, declared: Any):
    """The folder a bot's checkout has on a computer, as recorded: its config's `folder` for a bot made with a UUID id
    (named once, when it was made), else `bot-<id>` for an older bot, whose id is its first slug (a computer that
    still has that bot's older `emp-<id>` folder finds it, clients/manifest.py folder_dir)."""
    folder = (
        str(cast("dict[str, Any]", declared or {}).get("folder") or "").strip() if isinstance(declared, dict) else ""
    )
    return folder or "bot-" + str(bot_id)


def bot_folders_taken(conn: Any):
    """Every folder name a bot's checkout has or may have on a computer, lowercased (a Mac's disk ignores case): each
    bot's recorded folder, its older `emp-<id>` one, and the folder its recorded repository clones into."""
    H = _H()
    taken: set[str] = set()
    for row in conn.execute(
        f"SELECT b.id, {H.BS.CONFIG} AS config, bc.repo FROM bots b LEFT JOIN bot_config bc ON bc.bot=b.id {H.BS.JOIN}"
    ):
        try:
            declared: Any = json.loads(row["config"]) if row["config"] else {}
        except ValueError:
            declared = {}
        taken.add(H.bot_folder(row["id"], declared).lower())
        taken.add(("emp-" + str(row["id"])).lower())
        repo = str(row["repo"] or "").strip().rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")
        if repo:
            taken.add(repo.lower())
    return taken


def free_bot_folder(conn: Any, slug: Any, bot_id: Any):
    """The folder for a new bot with a UUID id: `bot-<slug>`, or `bot-<slug>-<8 hex of its id>` when another bot's
    checkout has or had that name (a bot renamed away from this slug keeps its folder). The id's last hex digits are
    its random part; its first ones are the time it was made, which two bots made within a minute share."""
    H = _H()
    taken = H.bot_folders_taken(conn)
    folder = "bot-" + slug
    if folder.lower() not in taken:
        return folder
    tail = str(bot_id).replace("-", "")
    for width in (8, 12, 16, len(tail)):
        folder = f"bot-{slug}-{tail[-width:]}"
        if folder.lower() not in taken:
            return folder
    raise ValueError(f"no free folder for {slug}")


_RUNNER_BOTS_SQL = "SELECT b.id, b.slug FROM assignments a JOIN bots b ON b.id=a.bot WHERE a.runner_id=?"


def folder_clash(conn: Any, bot_id: Any, runner_id: Any):
    """The slug of another bot on this computer whose checkout would be this bot's folder, or None. A branch of a bot
    with branches works in its original's checkout by design (shared_from), so it neither clashes nor is clashed with.
    A pool computer's claim asks it for every queued job, so the declarations come from the roster's shared map and the
    computer's bots are read once a snapshot. A connection that cannot share the map builds them in the statement."""
    from . import read_cache, roster_clock

    H = _H()

    def declared(raw: Any) -> dict[str, Any]:
        try:
            value: Any = json.loads(raw) if raw else {}
        except ValueError:
            value = {}
        return cast("dict[str, Any]", value) if isinstance(value, dict) else {}

    configs = cast(Any, roster_clock).configs(conn)
    if configs is None:
        mine = H._one(conn, H.BS.ONE_SQL, (bot_id,))
        config = declared(mine["config"] if mine else None)
    else:
        config = declared(configs.get(bot_id))
    if config.get("shared_from"):
        return None
    folder = H.bot_folder(bot_id, config).lower()
    if configs is None:
        rows = conn.execute(
            f"SELECT b.id, b.slug, {H.BS.CONFIG} AS config FROM assignments a JOIN bots b ON b.id=a.bot "
            f"LEFT JOIN bot_config bc ON bc.bot=a.bot {H.BS.JOIN} WHERE a.runner_id=? AND a.bot<>?",
            (runner_id, bot_id),
        )
    else:
        rows = cast(Any, read_cache).rows(conn, _RUNNER_BOTS_SQL, (runner_id,))
    for row in rows:
        if row["id"] == bot_id:
            continue
        other = declared(row["config"] if configs is None else configs.get(row["id"]))
        if not other.get("shared_from") and H.bot_folder(row["id"], other).lower() == folder:
            return row["slug"]
    return None


def bot_repository_name(conn: Any, ref: Any):
    """The GitHub repository name a bot's repository is created under: for a bot with a recorded folder, its recorded
    repository's name (the folder's, unless a person gave another), so two bots that were once given the same slug
    never share one; for an older bot, `bot-<its slug>`."""
    H = _H()
    found = H.resolve_bot(conn, ref)
    slug = str(cast("dict[str, Any]", found or {}).get("slug") or ref or "").removeprefix("emp-")
    if not found:
        return "bot-" + slug
    row = H._one(
        conn, f"SELECT {H.BS.CONFIG} AS config,bc.repo FROM bot_config bc {H.BS.JOIN} WHERE bc.bot=?", (found["id"],)
    )
    try:
        declared: Any = json.loads(row["config"]) if row and row["config"] else {}
    except ValueError:
        declared = {}
    if not isinstance(declared, dict) or not cast("dict[str, Any]", declared).get("folder"):
        return "bot-" + slug
    repo = str(row["repo"] or "").strip().rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")
    return repo if re.fullmatch(r"[A-Za-z0-9._-]+", repo or "") else str(cast("dict[str, Any]", declared)["folder"])


def isolate_private_task(conn: Any, row: Any):
    """Move tracked task messages intact out of broader rooms and revoke former thread members."""
    H = _H()
    if not H.task_private(conn, row):
        return row
    conv = H.conversation(conn, row["conversation_id"])
    parties = list(dict.fromkeys([row["requester_id"], row["owner_id"]]))
    if not conv or conv.get("kind") != "task" or conv.get("task_id") != row["id"]:
        thread = H._task_room(conn, row, parties)
        if conv:
            for message in H._rows(conn.execute("SELECT * FROM messages WHERE conversation_id=?", (conv["id"],))):
                if H.message_task_id(message, conv) == row["id"]:
                    conn.execute("UPDATE messages SET conversation_id=? WHERE id=?", (thread["id"], message["id"]))
        conv = thread
    conn.execute("UPDATE conversations SET participants=? WHERE id=?", (H._dump(parties), conv["id"]))
    return H.task_untagged(conn, row["id"])


def task_reopen_hint(conn: Any, actor: Any, row: Any):
    """Name a next move the caller is allowed to make; closure retains its own authority."""
    H = _H()
    closer = row.get('closed_by_id') or row['requester_id']
    if row['status'] == 'closed' and H.is_bot(actor) and (actor != row['requester_id'] or H.is_human(closer)):
        return f"ask {H.actor_name(conn, closer)} to reopen it, or file a new task"
    if actor == row['owner_id'] or H.is_human(actor) or (actor == row['requester_id'] and row['status'] == 'closed'):
        return f"reopen it with `tico task move {row['id']} reopen -m \"why\" --version N`, or file a new task"
    return f"ask the owner to reopen it with `tico task move {row['id']} reopen`, or file a new task"


def _number_free(conn: Any, actor: Any, number: Any):
    """A number a mover gives a task: a positive whole number no other task has (one sequence for the team)."""
    H = _H()
    if isinstance(number, bool) or not isinstance(number, int) or not 1 <= number <= 999_999_999:
        H.refuse(conn, actor, "kind", "A task number is a whole number from 1 to 999999999")
    taken = H._one(conn, "SELECT id FROM tasks WHERE number=?", (number,))
    if taken:
        H.refuse(conn, actor, "duplicate", f"#{number} is already another task's number; a number belongs to one task")
    # A deleted task keeps its number in the trash (backend/task_delete.py), restored or purged.
    if H._one(conn, "SELECT 1 FROM task_trash WHERE number=?", (number,)):
        H.refuse(conn, actor, "duplicate", f"#{number} belongs to a deleted task; a number belongs to one task")
    return number


def _next_number(conn: Any, actor: Any, task_id: Any, pipeline_id: Any, note: Any = ""):
    """The team's next number (the highest yet, plus one) for a task without one in a pipeline that numbers its tasks
    (one with a prefix)."""
    H = _H()
    numbered = H._one(conn, "SELECT 1 FROM pipelines WHERE id=? AND prefix IS NOT NULL AND prefix<>''", (pipeline_id,))
    # A deleted task keeps its number in the trash, so a restore never meets it on another task.
    top = (
        "(SELECT MAX(n) FROM (SELECT COALESCE(MAX(number), 0) AS n FROM tasks "
        "UNION ALL SELECT COALESCE(MAX(number), 0) FROM task_trash))"
    )
    if (
        numbered
        and conn.execute(
            f"UPDATE tasks SET number={top} + 1 WHERE id=? AND number IS NULL AND {top}<999999999", (task_id,)
        ).rowcount
    ):
        number = H._one(conn, "SELECT number FROM tasks WHERE id=?", (task_id,))["number"]
        # Tico gives the number, not whoever filed the task: its history line is the system's (a number a mover gives,
        # `_number_free`, stays theirs).
        H._task_event(conn, task_id, H.TICO_ACTOR, "number", None, number, note)
    elif numbered and H._one(conn, "SELECT 1 FROM tasks WHERE id=? AND number IS NULL", (task_id,)):
        H.refuse(conn, actor, "number", "The team's task numbers have reached 999999999")


def number_task(conn: Any, actor: Any, task_id: Any, pipeline_id: Any, note: Any = ""):
    """Give a task with no number one in a pipeline that numbers its tasks, its label's letters with it: a task made
    while its pipeline had no prefix keeps none ('' or NULL), so it takes the pipeline's now (`ticket_refs`)."""
    H = _H()
    found = H._one(conn, "SELECT prefix FROM pipelines WHERE id=?", (pipeline_id,))
    prefix = cast("dict[str, Any]", found or {}).get("prefix")
    if not prefix:
        return
    conn.execute(
        "UPDATE tasks SET prefix=? WHERE id=? AND number IS NULL AND COALESCE(prefix, '')=''", (prefix, task_id)
    )
    H._next_number(conn, actor, task_id, pipeline_id, note)


def number_pipeline(conn: Any, actor: Any, pipeline_id: Any, note: Any = ""):
    """Number every task of a pipeline that has a prefix and no number yet (open, done and closed), oldest first, after
    the team's highest number: a pipeline that gets its prefix late numbers the tasks it already holds. A number
    already given never changes. Each numbered task has one history row; nobody is woken. Returns how many it
    numbered."""
    H = _H()
    if not H._one(conn, "SELECT 1 FROM pipelines WHERE id=? AND prefix IS NOT NULL AND prefix<>''", (pipeline_id,)):
        return 0
    ids = [
        row["id"]
        for row in H._rows(
            conn.execute(
                "SELECT id FROM tasks WHERE pipeline_id=? AND number IS NULL ORDER BY created_at, id", (pipeline_id,)
            )
        )
    ]
    for task_id in ids:
        H.number_task(conn, actor, task_id, pipeline_id, note)
    return len(ids)


def _labels(labels: Any):
    """Labels are lower-case free text, one word or a hyphenated few, unique, in the order given. A key is the same
    when normalized again (tag_create does), so a cut that leaves a trailing hyphen cannot pass a gate as one key and
    be stored as another."""
    out: list[str] = []
    for raw in cast("list[Any]", labels) if isinstance(labels, (list, tuple)) else str(labels or "").split(","):
        one = re.sub(r"\s+", "-", str(raw or "").strip().lower()).strip("-")[:40].rstrip("-")
        if one and one not in out:
            out.append(one)
    return out[:20]
