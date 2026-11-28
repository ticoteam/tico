# pyright: strict
"""Bot status: one live row per bot (`bot_status`), its history, and the counts on it.

`status_set` is also where a person lifts a quarantine or a pause; `_recount` keeps `open_tasks` and `needs_human`
current after anything that moves a task.

Split out of hubdb.py, which re-exports every name here, so `H.status_set` and `from .hubdb import ...` callers are
unchanged. This module imports nothing from hubdb at load, so hubdb can import it; it reaches hubdb's helpers
(`now`, `new_id`, `refuse`, `event`...) through `_H()` when it runs, so a test that patches `H.now` patches them too.
"""

from typing import Any

from . import hubdb_core
from .hubdb_core import TICO_ACTOR

_core: Any = hubdb_core  # its actor helpers are untyped: bound as Any, as strict modules read them
actor_id = _core.actor_id
actor_kind = _core.actor_kind
bot_actor = _core.bot_actor
is_bot = _core.is_bot
is_human = _core.is_human


# What hubdb re-exports: the private ones too, which hubdb itself and its callers use.
__all__ = [
    "status_set",
    "status_result",
    "status_counts",
    "_recount",
    "recount",
]


def _H() -> Any:
    from . import hubdb

    return hubdb


def status_set(
    conn: Any, actor: Any, bot_slug: Any, state: Any = None, focus: Any = None, task_id: Any = None, reason: Any = ""
):
    """One active row per bot; the old one moves to `bot_status_history` with `until`.

    `state="active"` is how a human clears a quarantine (deviation 4): it sets `bots.state`
    and leaves the live status `idle`. On a quarantined bot it lifts the quarantine alone: a pause the bot
    had before stays, and the bot is `paused` until someone resumes it. On any other bot it is a resume.
    """
    H = _H()
    H._writer(conn, actor, task_id=task_id)
    slug = actor_id(bot_slug) if actor_kind(bot_slug) else str(bot_slug).strip()
    if not H.bot(conn, slug):
        H.refuse(conn, actor, "not-found", f"no bot {slug}")
    lifting = actor == bot_actor(H.FLEET_MAINTAINER) and state == "active"  # Agent Ops ending a quarantine
    if is_bot(actor) and actor_id(actor) != slug and not lifting:
        H.refuse(conn, actor, "identity", f"{H.actor_name(conn, actor)} may only set its own status")
    if state is not None and state not in H.STATUS_STATES and state != "active":
        H.refuse(conn, actor, "kind", f"a state is {'|'.join(H.STATUS_STATES)}, not {state}")
    found: dict[str, Any] = H.bot(conn, slug) or {}
    quarantined = found.get("state") == "quarantined"
    if quarantined and state == "active" and not is_human(actor):
        # A quarantine for too many refusals lifts without a person (the cooldown,
        # or Agent Ops); only an escape (secrets, another bot's repo, reaching outside) waits for one.
        lifter = actor in (TICO_ACTOR, bot_actor(H.FLEET_MAINTAINER)) and actor != bot_actor(slug)
        if not lifter or H.quarantine_is_escape(conn, slug):
            H.refuse(conn, actor, "quarantined", f"only a person takes {slug} out of this quarantine")
    if quarantined and state == "active":
        from . import holds

        H.event(conn, actor, "quarantine.lifted", bot_actor(slug), {"reason": reason})
        H.quarantine_lifted_note(conn, slug)
        holds.release(conn, holds.QUARANTINE, "bot", slug, actor=actor, how=H.released_how(actor))
    if state == "active" and (quarantined or is_human(actor) or lifting and actor != bot_actor(slug)):
        from . import task_quarantine

        quarantines: Any = task_quarantine  # untyped: read through Any, as strict modules read it
        quarantines.release(conn, actor, bot=slug)
    if state == "quarantined" and not H.quarantine_hold(conn, slug):
        from . import holds

        # Set by hand (the status API): a hold like any other quarantine, which waits for a person.
        holds.put(conn, holds.QUARANTINE, "bot", slug, actor=actor, reason=reason or focus or "")
    if quarantined and state not in ("active", "quarantined"):
        # Lease expiry and completion are routine Tico updates. Neither can clear or mask
        # the human review required by quarantine.
        state = "quarantined"
        focus = None
    ts = H.now()
    old: dict[str, Any] | None = H._one(conn, "SELECT * FROM bot_status WHERE bot=?", (slug,))
    H._writer(conn, actor, task_id=task_id if task_id is not None else (old or {}).get("task_id"))
    if old:
        conn.execute(
            "INSERT INTO bot_status_history (id, bot, state, focus, task_id, started_at, ended_at, "
            "reason, by) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (H.new_id(), slug, old["state"], old["focus"], old["task_id"], old["changed_at"], ts, reason, actor),
        )
    live = state
    if state in ("active", "paused"):
        from . import company_pause  # a bot's own pause is a hold (backend/holds.py), kept with bots.state

        if state == "paused":
            company_pause.pause_bot(conn, actor, slug, reason or "")
        elif quarantined:  # the quarantine lifts (its hold was released above), not the bot's own pause
            from . import holds

            paused = bool(holds.get(conn, holds.PAUSED, "bot", slug))
            conn.execute(
                "UPDATE bots SET state=? WHERE id=? AND state='quarantined'", ("paused" if paused else "active", slug)
            )
            live = "paused" if paused else "idle"
        else:
            company_pause.resume_bot(conn, actor, slug)
            conn.execute("UPDATE bots SET state='active' WHERE id=?", (slug,))
            live = "idle"
    elif state == "quarantined":
        conn.execute("UPDATE bots SET state=? WHERE id=?", (state, slug))
    row = {
        "bot": slug,
        "state": live if live is not None else (old or {}).get("state") or "idle",
        "focus": focus if focus is not None else (old or {}).get("focus") or "",
        "task_id": task_id if task_id is not None else (old or {}).get("task_id"),
        "changed_at": ts if (not old or live not in (None, old["state"])) else old["changed_at"],
        "last_turn_at": (old or {}).get("last_turn_at"),
        "last_result": (old or {}).get("last_result"),
        "next_due_at": (old or {}).get("next_due_at"),
        "updated_at": ts,
    }
    conn.execute(
        "INSERT INTO bot_status (bot, state, focus, task_id, changed_at, last_turn_at, last_result, "
        "next_due_at, open_tasks, needs_human, updated_at) VALUES (:bot, :state, :focus, :task_id, "
        ":changed_at, :last_turn_at, :last_result, :next_due_at, 0, 0, :updated_at) "
        "ON CONFLICT(bot) DO UPDATE SET state=:state, focus=:focus, task_id=:task_id, changed_at=:changed_at, "
        "updated_at=:updated_at",
        row,
    )
    H.event(conn, actor, "status.set", slug, {"state": live, "focus": focus, "reason": reason})
    _recount(conn, bot_actor(slug))
    return H.status(conn, slug)


def status_result(
    conn: Any, actor: Any, bot_slug: Any, last_result: Any = None, last_turn_at: Any = None, next_due: Any = None
):
    """Tico's side of a status row: what came out of the last turn, and when the next is."""
    H = _H()
    H._writer(conn, actor)
    slug = actor_id(bot_slug) if actor_kind(bot_slug) else str(bot_slug).strip()
    if not H.status(conn, slug):
        status_set(conn, actor, slug, state="idle")
    for field, value in (("last_result", last_result), ("last_turn_at", last_turn_at), ("next_due_at", next_due)):
        if value is not None:
            conn.execute(f"UPDATE bot_status SET {field}=?, updated_at=? WHERE bot=?", (value, H.now(), slug))
    if last_turn_at:
        conn.execute("UPDATE bots SET last_turn_at=? WHERE id=?", (last_turn_at, slug))
    return H.status(conn, slug)


def status_counts(conn: Any, actor: Any):
    """`(open_tasks, needs_human)` for a bot, as they are now.

    `needs_human` is one per thing of the bot's that waits on a person: an open task it asked a person for, and an
    ask it put on a task (an OK or a question naming a person) that is still unanswered."""
    H = _H()
    live = H.ACTIVE_STATUSES
    marks = ",".join("?" * len(live))
    open_tasks = conn.execute(
        f"SELECT COUNT(*) FROM tasks WHERE owner_id=? AND status IN ({marks})", (actor, *live)
    ).fetchone()[0]
    waits = conn.execute(
        f"SELECT COUNT(*) FROM tasks t WHERE t.status IN ({marks}) AND t.requester_id=? AND t.owner_id LIKE 'human:%'",
        (*live, actor),
    ).fetchone()[0]
    asks = conn.execute(
        "SELECT COUNT(*) FROM requirements r JOIN visits v ON v.id = r.visit_id AND v.left_at IS NULL "
        "JOIN tasks t ON t.id = v.task_id AND t.status = 'open' "
        "WHERE r.added_by_id=? AND r.withdrawn_at IS NULL AND r.person_id LIKE 'human:%' AND NOT EXISTS "
        "(SELECT 1 FROM answers a WHERE a.requirement_id = r.id AND a.visit_id = v.id AND a.undone_at IS NULL "
        "AND a.answer NOT IN ('give', 'again'))",
        (actor,),
    ).fetchone()[0]
    # And each open ❓ of the bot's (backend/question_marks.py): on an open task's chat, or in a direct chat.
    marked = conn.execute(
        "SELECT COUNT(*) FROM question_marks q LEFT JOIN tasks t ON t.id = q.task_id "
        "WHERE q.bot_id=? AND q.cleared_at IS NULL AND (q.task_id = '' OR t.status = 'open')",
        (actor,),
    ).fetchone()[0]
    return open_tasks, waits + asks + marked


def _recount(conn: Any, actor: Any):
    """`open_tasks` and `needs_human` on a bot's status row, after anything that moves a task."""
    H = _H()
    if not is_bot(actor):
        return
    slug = actor_id(actor)
    if not H._one(conn, "SELECT bot FROM bot_status WHERE bot=?", (slug,)):
        return
    open_tasks, waiting = status_counts(conn, actor)
    conn.execute(
        "UPDATE bot_status SET open_tasks=?, needs_human=?, updated_at=? WHERE bot=?",
        (open_tasks, waiting, H.now(), slug),
    )


def recount(conn: Any, actors: Any):
    """`_recount` for each bot among `actors` (task deletes and restores)."""
    for actor in dict.fromkeys(a for a in actors if a):
        _recount(conn, actor)
