# pyright: strict
"""The never-stuck check (docs/dev/pipelines-v3.md, "The never-stuck check").

    check(conn, now=None) -> dict[str, int]      one pass over every open task, on the Heartbeat every 10 seconds
    check_read_first(store, locked, now, failures)   the Heartbeat's pass: in a read snapshot first, under the write
                                                 lock only for the tasks and steps that have something to write
    rules_hold(conn) -> list[str]                the seven rules that hold at all times; empty when they do (each
                                                 sentence a `Break`, carrying the ids of the tasks it is about)

`check` reads tables only: no GitHub, no Jev, no computer, no model. It looks at state, not events, so a lost wake or a
crash only delays things until the next pass. For every open task it asks what is missing, who has it, and whether they
are on it:

- Everything is met and there is room: the task moves.
- A bot's turn: nothing while the bot has a live run or a wake queued for the task. A wake that was lost is written
  again once per change (`_recover`), and a run that was cut off (a crash, a limit) starts again once, 2 minutes after
  it stopped (`_cut_off`). Nothing more: whether a stalled task needs its owner woken, its manager told or a person
  asked is its Monitors' to judge (the default Stuck check, backend/stage_rule_timers.py). Under every Monitor is the
  Quiet floor (`quiet_floor`): a bot's task with no activity and no Monitor action for 72 hours is put to a person who
  reads it, once a week at most; with nobody who reads it, it is held for Health.
- Paused, a person's turn, other tasks, room, by-hand stages and snoozed tasks: nothing. `waiting_on` shows them. A
  person's request is not held in a by-hand stage: it moves on when the next stage has room (`_requests`). Nobody
  is told that a stage has room.
- A snooze whose date came ends, and the owner is woken once.
- Stage rules whose When is a timer (N h in the stage, N h quiet, N h waiting on a person) and the Monitors are judged
  after the tasks (backend/stage_rule_timers.py), blocked tasks included: a timer rule tells the manager bot (one wake
  an hour), tells the owner bot or moves the task back, and a Monitor does what its answers say. Support's reply-time
  alerts are such rules; a stage has no expected time of its own.
- A snooze the owner bot set on its own task ends when everything is met and there is room, and the task moves
  (`_ready_snoozes`).
- Each task's open wait span (backend/wait_spans.py) is compared with the waits the pass read, and the spans of tasks
  that ended are closed: the backstop for a flip no write made (checks finished, a bot out of credit, room).

A pass is one write transaction, opened by the caller. Each task is done on its own inside it: a task the check cannot
work out is left as it was and named in `failures`, and the pass goes on to the next one. Doing a pass twice is
harmless: every wake has a key made from the task's visit and when the task last changed or its run stopped.

The Heartbeat runs the pass in a read snapshot first (`check_read_first`), where every statement that would write is
refused. Nearly every pass writes nothing (TIDY, Nov 19: 27 of 3,037 passes did something, each holding the write lock
about 0.4 s, 5-95 s on a busy host). Such a pass is done: it is the pass a write transaction at that snapshot would have
run. In a pass that asks to write, only the units that asked (a task, a step, a task under the timer rules) run again
under the write lock, each read afresh, a few tasks to a transaction: running the whole pass again there held every
writer 10-49 s (TIDY, Dec 1). A task that has work only because another one moved in the same pass (room in a stage) is
found by the next pass.

Names and signatures are in docs/dev/pipelines-v3-build.md.
"""

import json
import logging
import sqlite3
import threading
from collections.abc import Callable, Generator, Iterable
from contextlib import AbstractContextManager, contextmanager, nullcontext
from typing import TYPE_CHECKING, Any, cast

from . import (
    batch_work,
    hubdb_core,
    question_marks,
    stage_rule_timers,
    stage_skips,
    task_depends,
    task_wakes,
    wait_spans,
)
from . import task_engine as E
from . import task_requirements as R
from . import waiting_on as W

if TYPE_CHECKING:
    from .store import Store

Row = dict[str, Any]

# hubdb_core is untyped: its actor helpers get their types here.
_core: Any = hubdb_core
is_bot: Callable[[object], bool] = _core.is_bot
is_human: Callable[[object], bool] = _core.is_human
_batch: Any = batch_work
storage_error: Callable[[BaseException], bool] = _batch.storage_error
SYSTEM: str = E.SYSTEM

QUIET = 8  # tasks in a row that changed nothing before the pass reads ahead again (`check`)
HOPS = 20  # stages one task is taken through in one pass, at most
CUT_OFF = ("expired", "failed", "interrupted")
# A cut-off run older than this is not started again by the pass: its Monitors judge the task.
CUT_OFF_WITHIN_S = 6 * 3600

_OPEN = (
    "SELECT t.id FROM tasks t JOIN visits v ON v.task_id = t.id AND v.left_at IS NULL "
    "JOIN stages s ON s.id = t.stage_id "
    "WHERE t.pipeline_id IS NOT NULL AND t.status='open' AND s.kind='work' AND s.by_hand=0 "
    "AND NOT EXISTS (SELECT 1 FROM snoozes z WHERE z.task_id = t.id AND z.ended_at IS NULL) "
    # A task blocked by one it depends on is nobody's turn and goes on when that ends (task_depends); a stall rule
    # catches one whose blockers went quiet (stage_rule_timers).
    f"AND NOT {task_depends.BLOCKED % 't'} "
    # Nobody waits on an auto dream: its release policy and the auto pass end it, never a manager (dream_auto.py).
    "AND NOT EXISTS(SELECT 1 FROM events e WHERE e.action='dream.auto' AND e.target=t.id) "
    "ORDER BY v.entered_at, v.id"
)
# The same, for the tasks a read pass found work on (`Redo`), given as one JSON list.
_OPEN_OF = _OPEN.replace(
    " ORDER BY v.entered_at", " AND t.id IN (SELECT value FROM json_each(?)) ORDER BY v.entered_at"
)
CHUNK = 20  # tasks one write transaction of a redo holds, at most (`check_read_first`)


def _h() -> Any:
    from . import hubdb

    return hubdb


def _part(row: Row, key: str) -> Row:
    found: Row | None = row.get(key)
    return found or {}


def _name(conn: "sqlite3.Connection", actor: str | None) -> str:
    return str(_h().actor_name(conn, actor)) if actor else "Nobody"


def _event(conn: "sqlite3.Connection", task_id: str, kind: str, old: str | None, new: str | None, data: Row) -> None:
    _h().history_event(conn, "task", task_id, SYSTEM, kind, old, new, None, data)


def _usable(conn: "sqlite3.Connection", bot: str | None, seen: dict[str, str | None]) -> bool:
    """A bot that can be handed a task now."""
    return is_bot(bot) and task_wakes.cannot_run(conn, bot, seen) is None


def _reads(conn: "sqlite3.Connection", actor: str | None, row: Row) -> bool:
    """Whether `actor` may read this task already. The engine never adds a reader (docs/dev/pipelines-v3.md: private
    tasks, "Who can see them doesn't change"), so a bot that cannot read a private task is never woken for it."""
    return bool(actor) and bool(_h().task_private_readable(conn, actor, row))


# ----------------------------------------------------------------------------- the pass
def check(
    conn: "sqlite3.Connection",
    now: str | None = None,
    failures: list[tuple[str, Exception]] | None = None,
    *,
    plan: "_Plan | None" = None,
    redo: "Redo | None" = None,
) -> dict[str, int]:
    """One pass. Returns what it did: snoozes ended, tasks moved, bots woken, quiet tasks put to a person
    (`flagged`). A task that raised is rolled back on its own and added to
    `failures` with its error; without the list, the error is raised. `plan` is the read pass's (`check_read_first`):
    it notes each unit of the pass (a task, a step) that asked to write. `redo` runs only the units a read pass
    noted, each read again, under the write lock."""
    H = _h()
    at: str = now or H.now()
    done = {"snoozes_ended": 0, "moved": 0, "woken": 0, "flagged": 0}
    seen: dict[str, str | None] = {}

    def unit(key: str) -> AbstractContextManager[None]:
        return plan.unit(key, done) if plan is not None else nullcontext()

    def runs(key: str) -> bool:
        return redo is None or key in redo.steps

    live = task_wakes.live_bots(conn, at)  # a pass starts no run: read once
    _ready_snoozes(conn, done, failures, unit, None if redo is None else redo.steps)
    # A ❓ whose person can no longer answer it (a change the roster and readers hooks did not see) goes nowhere.
    if runs("clear_gone"):
        with unit("clear_gone"):
            question_marks.clear_gone(conn)
    from . import dream_auto  # lazy: dream_auto reads the views, which read this module

    # An auto dream that never ran goes quietly: nobody waits on it, and the pass passes it over (_OPEN).
    stamp = H.parse_ts(at)
    if stamp is not None and runs("close_stale"):
        with unit("close_stale"):
            dream_auto.close_stale(conn, stamp)
    # Each task's open wait span, compared with what the pass reads of it. A redo with no task reads none.
    spans = wait_spans.open_spans(conn) if redo is None or redo.tasks or "wait_spans" in redo.steps else {}
    wanted: dict[str, wait_spans.Key | None] = {}  # and the span each should have, written after every read
    # A snooze of a task that was deleted, or is not on the engine, is no task's: it is left alone.
    due = conn.execute(
        "SELECT z.task_id FROM snoozes z JOIN tasks t ON t.id = z.task_id AND t.pipeline_id IS NOT NULL "
        "WHERE z.ended_at IS NULL AND z.until_at IS NOT NULL AND z.until_at <= ? ORDER BY z.until_at, z.id",
        (at,),
    ).fetchall()
    todo = [(str(found[0]), True) for found in due]
    if redo is None:
        todo += [(str(found[0]), False) for found in conn.execute(_OPEN).fetchall()]
        # The open tasks the pass does not check (by hand, blocked, snoozed): only their wait spans are kept, from
        # the same first read.
        listed = {each for each, _ in todo}
        others = [str(found[0]) for found in conn.execute(wait_spans.OPEN_TASKS) if str(found[0]) not in listed]
    else:
        # Only the tasks the read pass would have written for, each still one the pass checks: no whole-hub read
        # under the write lock.
        mine = set(redo.tasks)
        todo = [each for each in todo if each[0] in mine]
        todo += [(str(found[0]), False) for found in conn.execute(_OPEN_OF, (json.dumps(redo.tasks),)).fetchall()]
        listed = {each for each, _ in todo}
        others = (
            [str(found[0]) for found in conn.execute(wait_spans.OPEN_TASKS) if str(found[0]) not in listed]
            if "wait_spans" in redo.steps
            else []
        )
    ahead: Ahead | None = None
    quiet = 0  # tasks in a row that changed nothing
    for n, (task_id, wake_up) in enumerate(todo):
        read: tuple[Row, list[R.Standing], list[W.Wait]] | None = None
        if not wake_up:
            # Every task still to do is read together. A task that changed something (a move may make room in a
            # stage, a wake is a new row) makes what was read old. The tasks after it are read one at a time until
            # QUIET in a row changed nothing, then read ahead again, twice as many as went by quietly: a pass where
            # most tasks change something reads no more than one task at a time would.
            if ahead is None or ahead.changes != conn.total_changes or task_id not in ahead.asked:
                rest = [each for each, woke in todo[n:] if not woke]
                if ahead is None:
                    ahead = read_ahead(conn, rest, seen, others)
                elif quiet >= QUIET:
                    ahead = read_ahead(conn, rest[: 2 * quiet], seen)
            if ahead and ahead.changes == conn.total_changes:
                read = ahead.found.get(task_id)
        changes = conn.total_changes
        with unit(f"task:{task_id}"):
            _keeping_reads(conn, "SAVEPOINT never_stuck_task")
            rolled_back = False
            try:
                if wake_up:
                    E.unsnooze(conn, task_id, SYSTEM, expired_at=at)
                    done["snoozes_ended"] += 1
                else:
                    read = read or _read(conn, task_id, seen)  # the one read `_one` and the span check share
                    flagged = done["flagged"]
                    _one(conn, task_id, at, done, seen, live, read)
                    # A flip no write made (checks finished, out of credit, room). What was read still holds after a
                    # wake; a ❓ the Quiet floor asked can change who it waits on, so then the task is read again. A
                    # move synced its own span.
                    fresh = flagged == done["flagged"]
                    wanted[task_id] = wait_spans.want_of(conn, task_id, read if fresh else None)
            except Exception as error:
                # SQLite may already have ended the transaction (a full disk, an I/O error): that stops the pass.
                if failures is None or not conn.in_transaction or storage_error(error):
                    raise
                conn.execute("ROLLBACK TO never_stuck_task")
                rolled_back = True
                failures.append((task_id, error))
            finally:
                if conn.in_transaction:
                    if rolled_back:
                        conn.execute("RELEASE never_stuck_task")
                    else:
                        _keeping_reads(conn, "RELEASE never_stuck_task")
        quiet = quiet + 1 if conn.total_changes == changes else 0

    def room() -> int:
        # The queued requests are among the open tasks the pass does not check: read with them, as one read (nothing
        # more when the pass's read ahead took them already and nothing was written since).
        W.prime(conn, others)
        return _requests(conn)

    if runs("room"):
        with unit("room"):
            done["moved"] += _step(conn, "room", failures, room)
    # Stage rules whose When is a timer: tables only, no model (backend/stage_rule_timers.py).
    # Each task under the rules is its own unit, and the managers' wakes another (stage_rule_timers.sweep): a redo
    # judges only the tasks that asked to write, not every open task under every rule again, a few to a write
    # transaction, and wakes the managers once, in its last (Redo.chunks).
    timers: Any = stage_rule_timers
    judged = None if redo is None else {step.split(":", 1)[1] for step in redo.steps if step.startswith("stage_rules:")}
    if runs("stage_rules") or judged:
        _step(
            conn,
            "stage_rules",
            failures,
            lambda: timers.sweep(conn, at, unit=unit, only=judged, wakes=runs("stage_rules")),
        )

    def write_spans() -> int:
        # Every other open task's span. The read pass plans its writes, and a redo makes them against the spans they
        # were planned from: one that moved since is left for the next pass (wait_spans.write).
        every = {**wanted, **wait_spans.wants(conn, others)}
        if plan is not None:
            plan.spans(every, spans)
            return 0
        if redo is None:
            return wait_spans.write(conn, every, spans)
        planned = {task_id: want for task_id, want in redo.spans.items() if task_id not in every}
        return wait_spans.write(conn, every, spans) + wait_spans.write(conn, planned, redo.have)

    if redo is None or redo.tasks or redo.spans or "wait_spans" in redo.steps:
        with unit("wait_spans"):
            _step(conn, "wait_spans", failures, write_spans)
    # Then those of tasks that ended. Nobody is woken for them.
    if runs("ended_spans"):
        with unit("ended_spans"):
            _step(conn, "ended_spans", failures, lambda: wait_spans.close_ended(conn))
    return done


def _read(
    conn: "sqlite3.Connection", task_id: str, seen: dict[str, str | None]
) -> "tuple[Row, list[R.Standing], list[W.Wait]] | None":
    """A task the pass did not read ahead, read as `read_ahead` reads each one: its row, standings and waits."""
    row = E.task(conn, task_id)
    if not row:
        return None
    standings = R.standings(conn, row)
    return row, standings, W.of(conn, row, seen, standings)


def _step(
    conn: "sqlite3.Connection", name: str, failures: list[tuple[str, Exception]] | None, work: Callable[[], Any]
) -> Any:
    """One step of the pass after the tasks, in its own savepoint: a step that raises is undone alone and named in
    `failures` (without the list, the error is raised). Returns what `work` returns, 0 when it raised."""
    _keeping_reads(conn, f"SAVEPOINT never_stuck_{name}")
    rolled_back = False
    try:
        return work()
    except Exception as error:
        if failures is None or not conn.in_transaction or storage_error(error):
            raise
        conn.execute(f"ROLLBACK TO never_stuck_{name}")
        rolled_back = True
        failures.append((name, error))
        return 0
    finally:
        if conn.in_transaction and rolled_back:
            conn.execute(f"RELEASE never_stuck_{name}")
        elif conn.in_transaction:
            _keeping_reads(conn, f"RELEASE never_stuck_{name}")  # what the pass read stays for the next step


# ----------------------------------------------------------------------------- the pass in a read snapshot first
# What a pass may do in a read snapshot: read, and mark and undo its own savepoints. Anything else would change the
# database (or a connection's lasting state), so it is refused and the pass is run under the write lock.
_READ_ACTIONS = {
    sqlite3.SQLITE_SELECT,
    sqlite3.SQLITE_READ,
    sqlite3.SQLITE_FUNCTION,
    getattr(sqlite3, "SQLITE_RECURSIVE", 33),
    sqlite3.SQLITE_SAVEPOINT,
}
# By name, whatever their argument: a pragma with no argument can still change the file (incremental_vacuum).
_READ_PRAGMAS = {"data_version", "table_info", "table_xinfo", "index_list", "index_info", "index_xinfo"}


class _Refused:
    """The read snapshot's authorizer: it allows reads and refuses, and counts, every statement that would write.
    SQLite asks it as each statement is compiled, and installing it recompiles any statement the connection kept, so
    no write runs unasked. The pass may catch the refusal as an error of its own: `denied` still says it wanted to."""

    def __init__(self) -> None:
        self.denied = 0

    def __call__(self, action: int, first: str | None, second: str | None, _db: str | None, _source: str | None) -> int:
        if action in _READ_ACTIONS or (action == sqlite3.SQLITE_PRAGMA and first in _READ_PRAGMAS):
            return sqlite3.SQLITE_OK
        self.denied += 1
        return sqlite3.SQLITE_DENY


class Redo:
    """The units of a pass a read pass found work on, run again under the write lock (`check(redo=...)`): `tasks` in
    the pass's order, the `steps` by name (`snoozed:<task id>` for a bot's own snooze), and the wait spans it planned
    (`spans`, each against the open span it was planned from, `have`)."""

    def __init__(self) -> None:
        self.tasks: list[str] = []
        self.steps: set[str] = set()
        self.spans: dict[str, wait_spans.Key | None] = {}
        self.have: dict[str, wait_spans.Key] = {}

    def __bool__(self) -> bool:
        return bool(self.tasks or self.steps or self.spans)

    def chunks(self, most: int | None = None) -> "list[Redo]":
        """The redo as write transactions of at most `most` units each, in order: the tasks, then each task's stage
        rule timers (`stage_rules:<task id>`, stage_rule_timers.sweep). The steps before the tasks go with the first;
        the steps after them, the planned spans and the managers' wakes (`stage_rules`, once a pass, after every timer)
        with the last."""
        most = most or CHUNK
        timers = sorted(step for step in self.steps if step.startswith("stage_rules:"))
        steps = self.steps - set(timers) | ({"stage_rules"} if timers else set())
        parts: list[tuple[list[str], list[str]]] = [
            (self.tasks[n : n + most], []) for n in range(0, len(self.tasks), most)
        ] + [([], timers[n : n + most]) for n in range(0, len(timers), most)] or [([], [])]
        before = {step for step in steps if step in _BEFORE_TASKS or step.startswith("snoozed:")}
        out: list[Redo] = []
        for n, (tasks, judged) in enumerate(parts):
            part = Redo()
            part.tasks = tasks
            first, last = n == 0, n == len(parts) - 1
            part.steps = set(judged) | (before if first else set()) | (steps - before if last else set())
            if last:
                part.spans, part.have = self.spans, self.have
            out.append(part)
        return out


_BEFORE_TASKS = {"clear_gone", "close_stale"}


class _Plan:
    """The read pass's eye on each unit of the pass (a task, a step). A unit that asked to write (a refused statement),
    left after-commit work or raised is noted in `redo`, and what it did in the read pass is taken back: its counts,
    its held log lines, its failure. Each other unit wrote nothing, so the read pass is its whole run."""

    conn: "sqlite3.Connection"
    held: "_HeldLogs"

    def __init__(self, refused: _Refused, tried: list[Any]) -> None:
        self.refused, self.tried = refused, tried
        self.redo = Redo()
        self.denied = 0  # the refusals inside units: any other means a write the units cannot account for

    def _after(self) -> list[Any]:
        found: list[Any] | None = getattr(self.conn, "after_commit", None)
        return found if found is not None else []

    @contextmanager
    def unit(self, key: str, done: dict[str, int]) -> Generator[None]:
        denied, after, tried, logged, counted = (
            self.refused.denied,
            len(self._after()),
            len(self.tried),
            len(self.held.records),
            dict(done),
        )
        failed = False
        try:
            yield
        except Exception as error:
            # SQLite may have ended the snapshot (a full disk, an I/O error): the whole pass goes to the write lock.
            if not self.conn.in_transaction or storage_error(error):
                raise
            failed = True
        self.denied += self.refused.denied - denied
        if failed or self.refused.denied != denied or len(self._after()) != after or len(self.tried) != tried:
            if key.startswith("task:"):
                self.redo.tasks.append(key.removeprefix("task:"))
            else:
                self.redo.steps.add(key)
            done.clear()
            done.update(counted)
            del self._after()[after:]
            del self.tried[tried:]
            del self.held.records[logged:]

    def spans(self, wanted: dict[str, wait_spans.Key | None], have: dict[str, wait_spans.Key]) -> None:
        """The span writes the read pass found, for tasks it is not running again (those write their own)."""
        again = set(self.redo.tasks)
        self.redo.spans = {
            task_id: want for task_id, want in wanted.items() if task_id not in again and want != have.get(task_id)
        }
        self.redo.have = {task_id: have[task_id] for task_id in self.redo.spans if task_id in have}


class _HeldLogs(logging.Filter):
    """The read pass's log lines, held back: a pass that writes nothing logs them as the pass, and one run again under
    the write lock drops them (that run logs its own; a refused write must not read as a refused move)."""

    def __init__(self) -> None:
        super().__init__()
        self.thread, self.records = threading.get_ident(), list[logging.LogRecord]()

    def filter(self, record: logging.LogRecord) -> bool:
        if record.thread != self.thread:
            return True
        if not self.records or self.records[-1] is not record:  # one record is offered to every root handler
            self.records.append(record)
        return False


@contextmanager
def _held_logs() -> Generator[_HeldLogs]:
    # A server with no handler of its own logs through `lastResort`, which no logger lists.
    held = _HeldLogs()
    handlers = [*logging.getLogger().handlers, *([logging.lastResort] if logging.lastResort else [])]
    for handler in handlers:
        handler.addFilter(held)
    try:
        yield held
    finally:
        for handler in handlers:
            handler.removeFilter(held)


def check_read_first(
    store: "Store",
    locked: "Callable[[], AbstractContextManager[sqlite3.Connection]]",
    now: str | None = None,
    failures: list[tuple[str, Exception]] | None = None,
) -> dict[str, int]:
    """`check`, first in one read snapshot with every write refused. Each unit of the pass (a task, a step) that wrote
    nothing (asked for no write, left no after-commit work, failed on nothing) is done: it is what a write transaction
    at that snapshot would have run. The units that asked to write are run again, read afresh, in `locked()` (the
    step's write transaction), at most CHUNK tasks to a transaction; a pass with no such unit takes the lock only when
    a write transaction has work of its own to do before committing. A write the units cannot account for, or a read
    pass that failed, runs the whole pass again in `locked()`."""
    at: str = now or _h().now()
    tried: list[tuple[str, Exception]] = []
    refused, done = _Refused(), None
    plan = _Plan(refused, tried)
    # The snapshot is taken behind every writer already queued, as the write transaction would have been: a due snooze
    # a writer ahead of the pass is committing is in it.
    gate: Any = store.writer
    gate.acquire()
    gate.release()
    with _held_logs() as held:
        # The authorizer stays on this connection for its read only: the pool closes a connection given back with it.
        snapshot = cast("AbstractContextManager[sqlite3.Connection]", store.read_transaction())
        with snapshot as c:
            c.set_authorizer(refused)
            try:
                plan.conn, plan.held = c, held
                done = check(c, at, tried, plan=plan)
            except Exception:  # noqa: BLE001 - any error: the pass runs again under the write lock, which raises it
                done = None
            finally:
                c.set_authorizer(None)
            after: list[Any] = getattr(c, "after_commit", None) or []
            # A write asked for outside every unit (the pass's own reads) cannot be run again alone: the whole pass is.
            stray = refused.denied != plan.denied or bool(after) or bool(tried)
            owed = _owed(c)
            after.clear()
        whole = done is None or stray
        records = [] if whole else held.records
    for record in records:
        logging.getLogger(record.name).handle(record)
    if whole or done is None:
        with locked() as c:
            return check(c, at, failures)
    if not plan.redo:
        if owed:
            with locked():
                pass  # the write transaction does the owed work before it commits
        return done
    # Only the units that asked to write, each read again under the lock, a few tasks to a transaction: a pass where
    # one task moves holds the lock for that task, not for a read of every open task.
    for part in plan.redo.chunks():
        with locked() as c:
            more = check(c, at, failures, redo=part)
        for key, n in more.items():
            done[key] = done.get(key, 0) + n
    return done


def _owed(c: "sqlite3.Connection") -> bool:
    """Work every write transaction does before it commits (Store.transaction): message links left dirty, or a WAL sync
    that failed earlier. The pass's own write transaction would have done it, so a pass that finds it runs as one."""
    core: Any = _h()
    if getattr(core, "_OWED", None):
        return True
    try:
        return c.execute("SELECT 1 FROM message_links_dirty LIMIT 1").fetchone() is not None
    except sqlite3.OperationalError:
        return False


# ----------------------------------------------------------------------------- a bot's snooze on a ready task
# Open tasks on the engine, in a stage that is not by hand, set aside by a snooze their owner bot set itself.
_OWN_SNOOZES = (
    "SELECT t.id FROM tasks t JOIN snoozes z ON z.task_id = t.id AND z.ended_at IS NULL AND z.by_id = t.owner_id "
    "JOIN stages s ON s.id = t.stage_id "
    "WHERE t.pipeline_id IS NOT NULL AND t.status='open' AND s.kind='work' AND s.by_hand=0 "
    "AND z.wait_thread_id IS NULL AND t.owner_id LIKE 'bot:%' ORDER BY z.created_at, z.id"
)


def _ready_snoozes(
    conn: "sqlite3.Connection",
    done: dict[str, int],
    failures: "list[tuple[str, Exception]] | None",
    unit: "Callable[[str], AbstractContextManager[None]]" = lambda _key: nullcontext(),
    only: "set[str] | None" = None,
) -> None:
    """A snooze the owner bot set on its own task does not hold it once everything the stage asks is met and the next
    stage has room: the bot was waiting for that (its PR's checks), so the snooze ends and the task moves on
    (`task_engine.move_on_past_own_snooze`). This catches what no event ended: checks that finished before the snooze
    was written, a result that was lost. A person's snooze, another bot's, or a task still missing something stays.
    *Nov 12: Tico Team's Build tasks sat for hours, snoozed "until checks pass", with their checks passed.*"""
    for (task_id,) in conn.execute(_OWN_SNOOZES).fetchall():
        key = f"snoozed:{task_id}"
        if only is not None and key not in only:
            continue
        with unit(key):
            _keeping_reads(conn, "SAVEPOINT never_stuck_snoozed")
            try:
                if E.move_on_past_own_snooze(conn, str(task_id), "Everything this stage asks is met"):
                    done["snoozes_ended"] += 1
                    done["moved"] += 1
            except Exception as error:
                if failures is None or not conn.in_transaction or storage_error(error):
                    raise
                conn.execute("ROLLBACK TO never_stuck_snoozed")
                failures.append((str(task_id), error))
            finally:
                if conn.in_transaction:
                    conn.execute("RELEASE never_stuck_snoozed")


# ----------------------------------------------------------------------------- room after a by-hand stage
# A person's request still on its first visit to a by-hand stage that moves requests on (task_engine.not_held_by_hand),
# oldest first.
_REQUESTS = (
    "SELECT t.id FROM tasks t JOIN visits v ON v.task_id = t.id AND v.left_at IS NULL "
    "JOIN stages s ON s.id = t.stage_id "
    "WHERE t.pipeline_id IS NOT NULL AND t.status='open' AND s.kind='work' AND s.by_hand=1 AND s.retired_at IS NULL "
    "AND s.requests_move_on=1 "
    "AND v.entered_how='new' AND t.requester_id LIKE 'human:%' "
    "AND NOT EXISTS (SELECT 1 FROM snoozes z WHERE z.task_id = t.id AND z.ended_at IS NULL) "
    f"AND NOT {task_depends.BLOCKED % 't'} "
    "ORDER BY v.entered_at, v.id"
)


def _requests(conn: "sqlite3.Connection") -> int:
    """A task a person files into a by-hand stage whose "a person's request moves on" setting is on (Product's Ideas)
    is not held there: the person already picked it. Once the stage's own requirements are met (Ideas has none) it moves
    into the next stage as soon as that has room, oldest first. Nobody is told about room (C10): the move is the whole
    of it, and the owner's turn in the next stage wakes them as any move does. Ideas a bot filed stay until a person
    picks them, and so does every task in a by-hand stage with the setting off (Growth's Ideas, Monitoring's Watching).
    Returns how many moved."""
    moved = 0
    for (task_id,) in conn.execute(_REQUESTS).fetchall():
        row = E.task(conn, str(task_id))
        if not row or not E.not_held_by_hand(conn, row) or R.unmet(conn, row):
            continue
        nxt, skips = stage_skips.resolve_next(conn, row)
        # A request no task filed rides with no filer (E.not_held_by_hand), so the stage's room is one read for all.
        # Done is reached only through a stage its Skip this stage when rule passes over.
        if not nxt or (nxt["kind"] != "work" and not skips) or not E.has_room(conn, nxt) or E.shut_out(conn, row, nxt):
            continue
        if stage_skips.holds(conn, row):
            continue  # the decision model's answer on skipping the next stage comes first, for WAIT_S at most
        E.move(conn, row["id"], E.NEXT, SYSTEM, seen_version=row.get("version"), engine=True)
        moved += 1
    return moved


def _keeping_reads(conn: "sqlite3.Connection", statement: str) -> None:
    """SAVEPOINT or RELEASE inside the pass's transaction: neither changes a row nor starts a snapshot, but a pooled
    connection empties its read cache on both (store._pooled). What the pass read ahead stays: the cache is set aside
    while the statement runs. A ROLLBACK TO empties it as it should."""
    kept: dict[Any, Any] | None = getattr(conn, "read_cache", None)
    if kept is None or not conn.in_transaction:
        conn.execute(statement)
        return
    setattr(conn, "read_cache", {})  # noqa: B010 - the pooled connection's own attribute
    try:
        conn.execute(statement)
    finally:
        setattr(conn, "read_cache", kept)  # noqa: B010


class Ahead:
    """What a pass read ahead for many tasks (`read_ahead`, the ids `asked`): for each task id its row
    (`task_engine.task`), standings and waits. It holds while nothing was written since (`changes`, the connection's
    total changes then)."""

    def __init__(self, changes: int, asked: list[str]) -> None:
        self.changes = changes
        self.asked = set(asked)
        self.found: dict[str, tuple[Row, list[R.Standing], list[W.Wait]]] = {}


_PART_READS = (
    (
        "SELECT * FROM stages WHERE id=?",
        "SELECT stage_id FROM visits WHERE left_at IS NULL AND task_id IN (SELECT value FROM json_each(?))",
    ),
    (
        "SELECT * FROM pipelines WHERE id=?",
        "SELECT pipeline_id FROM tasks WHERE id IN (SELECT value FROM json_each(?))",
    ),
)
_SNOOZE_ENDED = "SELECT MAX(ended_at) FROM snoozes WHERE visit_id=? AND ended_at IS NOT NULL"


def read_ahead(
    conn: "sqlite3.Connection", task_ids: list[str], seen: dict[str, str | None], also: list[str] | None = None
) -> Ahead:
    """Read what the pass needs for every one of these tasks in a fixed number of statements, however many tasks there
    are: each one-task read the check makes is made once for the list and kept in the snapshot's read cache
    (`read_cache`), where the one-task read finds it. Then each task's row, standings and waits are worked out from it.
    A connection with no read cache reads each task as before. `also` are tasks read with them for later in the pass
    (wait_spans.reconcile), whose waits are not worked out here."""
    import json

    from . import read_cache

    RC: Any = read_cache
    ahead = Ahead(conn.total_changes, task_ids)
    if not task_ids or RC.cache(conn) is None:
        return ahead
    listed = json.dumps(task_ids)
    # Each task's stage and pipeline (task_engine.task reads them by id), then the tasks as task_engine.task reads each
    # one and what standings and waits read for each (waiting_on.prime).
    for sql, of_tasks in _PART_READS:
        parts = {(str(row["id"]),): row for row in conn.execute(sql.replace("id=?", f"id IN ({of_tasks})"), (listed,))}
        RC.prime(conn, sql, parts)
    W.prime(conn, [*task_ids, *(also or ())])
    tasks = [row for row in (E.task(conn, each) for each in task_ids) if row and row.get("visit")]
    visits: list[Row] = [row["visit"] for row in tasks]
    visit_ids = json.dumps([str(visit["id"]) for visit in visits])
    marks = E.PROGRESS_SQL.replace("SELECT v.task_id,", "SELECT v.id, v.task_id,").replace(
        "v.id=?", "v.id IN (SELECT value FROM json_each(?))"
    )
    RC.prime(conn, E.PROGRESS_SQL, {(str(row[0]),): tuple(row[1:]) for row in conn.execute(marks, (visit_ids,))})
    ended = {
        str(row[0]): row[1]
        for row in conn.execute(
            "SELECT visit_id, MAX(ended_at) FROM snoozes WHERE visit_id IN (SELECT value FROM json_each(?)) "
            "AND ended_at IS NOT NULL GROUP BY visit_id",
            (visit_ids,),
        )
    }
    RC.prime(conn, _SNOOZE_ENDED, {(str(visit["id"]),): (ended.get(str(visit["id"])),) for visit in visits})
    # Whose wakes and runs the pass asks about: the bots with a turn on each task, and its pipeline's manager bot.
    bots: dict[str, set[str]] = {}
    # A task the check cannot work out is left to `_one`, which reports it: what was worked out before it still holds
    # (the savepoint undoes anything its read wrote), and the tasks from it on are read one at a time.
    _keeping_reads(conn, "SAVEPOINT never_stuck_ahead")
    for n, row in enumerate(tasks):
        task_id = str(row["id"])
        try:
            standings = R.standings(conn, row)
            waits = W.of(conn, row, seen, standings)
            turns = W.turns(conn, row, waits)
        except Exception as error:
            if not conn.in_transaction or storage_error(error):
                raise
            conn.execute("ROLLBACK TO never_stuck_ahead")
            conn.execute("RELEASE never_stuck_ahead")
            ahead.changes = conn.total_changes
            ahead.asked -= {str(each["id"]) for each in tasks[n:]}
            return ahead
        ahead.found[task_id] = (row, standings, waits)
        manager = _part(row, "pipeline").get("manager_id")
        bots[task_id] = turns | ({str(manager)} if is_bot(manager) else set())
    _keeping_reads(conn, "RELEASE never_stuck_ahead")
    task_wakes.prime(conn, tasks, bots)
    return ahead


def _one(
    conn: "sqlite3.Connection",
    task_id: str,
    at: str,
    done: dict[str, int],
    seen: dict[str, str | None],
    live: set[str],
    ahead: "tuple[Row, list[R.Standing], list[W.Wait]] | None" = None,
) -> None:
    row = ahead[0] if ahead else E.task(conn, task_id)
    if not row or row["status"] != "open" or row.get("snooze") or row["stage"].get("by_hand"):
        return  # a move earlier in this pass took it
    if not row.get("owner_id") and row["visit"].get("pick_state"):
        # It waits for a stage's pick (One of several): the first bot with room gets the oldest such task, and it is
        # woken then. While everyone is full, nobody is chased.
        if E.pick_again(conn, task_id):
            done["woken"] += 1
            return
        if row["visit"].get("pick_state") == "full":
            return
    standings = ahead[1] if ahead else R.standings(conn, row)
    waits = ahead[2] if ahead else W.of(conn, row, seen, standings)
    if W.all_met(waits) and E.advance(conn, task_id):
        done["moved"] += 1
        for _ in range(HOPS):  # stages that need nothing are passed in the same step
            if not E.advance(conn, task_id):
                break
        return
    if W.unreadable(conn, row, standings):
        # It waits on someone who may not open it: its first wait names a person who reads it and can let them in
        # (waiting_on.of), and a private task nobody who reads it can move is held for Health (`rules_hold`, rule 3).
        return
    _keep(conn, row, waits, E.progress_mark(conn, row["visit"]["id"], standings), at, done, live)


# ----------------------------------------------------------------------------- mechanical housekeeping
def _keep(
    conn: "sqlite3.Connection",
    row: Row,
    waits: list[W.Wait],
    mark: str,
    at: str,
    done: dict[str, int],
    live: set[str],
) -> None:
    """What the pass does for an open task that did not move: a change nothing announced is noted (`E.changed`), every
    bot with a turn gets back a wake it lost (`_recover`), a run that was cut off starts again once (`_cut_off`), and
    a bot's task quiet for QUIET_FLOOR_S is put to a person once (`quiet_floor`). Whether a stalled task needs more is
    its Monitors' to judge (the Stuck check, backend/stage_rule_timers.py), never a count of tries here."""
    visit = row["visit"]
    kept = visit.get("progress_mark")
    if kept is None:
        conn.execute("UPDATE visits SET progress_mark=? WHERE id=?", (mark, visit["id"]))
    elif kept != mark:
        # The task changed and nothing announced it: a bot did part of the work in a run, or its checks finished.
        if _settling(conn, row, waits, at, live):
            return  # read again on a later pass, once the run's own writes have settled
        E.changed(conn, row["id"], SYSTEM)
        _turn_back(conn, str(row["id"]), waits, at, done, live)
        return
    target = W.turn(conn, row, waits)
    epoch: str = visit.get("last_change_at") or visit["entered_at"]
    woken = _recover(conn, row, target, waits, epoch, at, done, live)
    if target and target not in woken and _reads(conn, target, row):
        _cut_off(conn, row, target, at, done, live)
    if woken or (target and waits and waits[0].state == W.BOT and task_wakes.queued(conn, str(row["id"]), target)):
        # A wake on its way is the bot's next go: the Quiet floor waits for what it does. A paused bot's wake waits
        # with it, so it hides nothing.
        return
    quiet_floor(conn, row, waits, at, done)


def _recover(
    conn: "sqlite3.Connection",
    row: Row,
    target: str | None,
    waits: list[W.Wait],
    epoch: str,
    at: str,
    done: dict[str, int],
    live: set[str],
) -> set[str]:
    """Write again the lost wake of every bot that has a turn and is not on it: no live run, no queued wake, no wake
    unread in its own inbox. The same words, once per bot and change (the key holds the change): when that one is lost
    too, nothing more is written until the task changes, and its Monitors and the Quiet floor see it stall. A bot named
    on an ask that was never woken for it (the ask came while a person had the task) gets that wake now. Returns the
    bots woken.

    For the bot whose turn it is (`target`) a wake is lost only since the last change: after a change the change's own
    wake is the one that counts. Any other bot (one named on an OK or an answer) is woken by nothing else, so its newest
    wake in the whole visit counts: it gets a turn back only when the task leaves a person or a snooze ends."""
    visit = row["visit"]
    woken: set[str] = set()
    for bot in sorted(W.turns(conn, row, waits)):
        if task_wakes.live_run(conn, row, bot, at, live) or task_wakes.queued(conn, row["id"], bot):
            continue
        inbox = task_wakes.inbox(conn, row, bot)
        if inbox and not inbox["read_at"]:
            continue
        lost = task_wakes.lost(conn, row, bot, whole_visit=bot != target)
        if not lost:
            asks = [w.requirement_id for w in waits if w.who == bot and w.ask and w.requirement_id]
            if any([task_wakes.ask(conn, row, R.get(conn, rid), bot) for rid in asks]) or _first_turn(conn, row, bot):
                done["woken"] += 1
                woken.add(bot)
            continue
        key = f"{row['id']}:{visit['id']}:lost:{_slug(bot)}:{epoch}"
        # The lost wake's references ride on (an automation's run and step, what woke it), so the run on the new one
        # is still that work: its turn answers the automation and is charged to it.
        refs = lost["refs"]
        trigger = refs.get("trigger") if refs.get("trigger") != "task_turn" else None
        if task_wakes.add(
            conn,
            row,
            bot,
            visit,
            lost["body"],
            wake_key=key,
            refs=refs,
            trigger=trigger,
            source=refs.get("trigger_source"),
        ):
            done["woken"] += 1
            woken.add(bot)
    return woken


def _first_turn(conn: "sqlite3.Connection", row: Row, bot: str) -> bool:
    """A bot whose turn came with no wake at all in this visit (it was Paused on a cause a person fixed, Connect
    GitHub) is woken once for the visit. True when it was."""
    if task_wakes.woken_in_visit(conn, row, bot) or not _reads(conn, bot, row):
        return False
    visit = row["visit"]
    key = f"{row['id']}:{visit['id']}:turn:{_slug(bot)}"
    text = task_wakes.body(conn, row, "It is your turn on this task now.", to=bot)
    return bool(task_wakes.add(conn, row, bot, visit, text, wake_key=key))


def _cut_off(conn: "sqlite3.Connection", row: Row, target: str, at: str, done: dict[str, int], live: set[str]) -> None:
    """A run cut off before it could say where the task stands (a crash, a limit, a lease that expired) starts again
    once, E.FIRST_TRY_S after it stopped, when nothing else is on the way: no live run, no queued wake, no wake unread
    in the bot's own inbox. Once per cut-off run (the key holds when it stopped), and only within CUT_OFF_WITHIN_S of
    it: an older one is its Monitors' to judge. The run it starts is an automatic run like any other, charged to
    `task.auto_run` at its claim, so a task whose runs keep failing waits behind that limit, never loops."""
    H = _h()
    if task_wakes.live_run(conn, row, target, at, live) or task_wakes.queued(conn, row["id"], target):
        return
    inbox = task_wakes.inbox(conn, row, target)
    if inbox and not inbox["read_at"]:
        return
    last = task_wakes.last_run(conn, row, target) or {}
    stopped = str(last.get("finished_at") or "")
    if last.get("state") not in CUT_OFF or not stopped:
        return
    if at < str(H.shift(stopped, seconds=E.FIRST_TRY_S)) or stopped < str(H.shift(at, seconds=-CUT_OFF_WITHIN_S)):
        return
    visit = row["visit"]
    key = f"{row['id']}:{visit['id']}:cut_off:{_slug(target)}:{stopped}"
    text = task_wakes.body(conn, row, "Your last run on this task was cut off. Carry on.", to=target)
    if task_wakes.add(conn, row, target, visit, text, wake_key=key):
        done["woken"] += 1


def _turn_back(
    conn: "sqlite3.Connection", task_id: str, waits: list[W.Wait], at: str, done: dict[str, int], live: set[str]
) -> None:
    """The task changed with nobody announcing it while its bot was not running (its PR's checks finished failed, a
    source moved, its PR was closed by hand): the turn is the bot's again and nothing told it, so it is woken once for
    this change, never sooner than E.FIRST_TRY_S after its last run ended (`_settling`)."""
    row = E.task(conn, task_id)
    if not row:
        return
    target = W.turn(conn, row, waits)
    if not target or not _reads(conn, target, row):
        return
    if task_wakes.live_run(conn, row, target, at, live) or task_wakes.queued(conn, task_id, target):
        return
    inbox = task_wakes.inbox(conn, row, target)
    if inbox and not inbox["read_at"]:
        return
    visit = row["visit"]
    epoch = visit.get("last_change_at") or visit["entered_at"]
    key = f"{task_id}:{visit['id']}:changed:{_slug(target)}:{epoch}"
    text = task_wakes.body(conn, row, "This task changed since your last run and is not finished. Carry on.", to=target)
    if task_wakes.add(conn, row, target, visit, text, wake_key=key):
        done["woken"] += 1


def _settling(conn: "sqlite3.Connection", row: Row, waits: list[W.Wait], at: str, live: set[str]) -> bool:
    """Whether an unannounced change is held for a later pass: the bot whose turn it is is still running on it, or
    stopped less than E.FIRST_TRY_S ago, so its run's writes (a push, a PR it opened) may still be landing. Held, the
    change is read once they have, and wakes the bot at most once for all of them (`_turn_back`), never once per
    write."""
    target = W.turn(conn, row, waits)
    if not target:
        return False
    if task_wakes.live_run(conn, row, target, at, live):
        return True
    stopped = str((task_wakes.last_run(conn, row, target) or {}).get("finished_at") or "")
    return bool(stopped) and at < str(_h().shift(stopped, seconds=E.FIRST_TRY_S))


def _slug(actor: str) -> str:
    """A bot's id without "bot:", as a wake key holds it."""
    return str(_h().actor_id(actor))


# ----------------------------------------------------------------------------- the Quiet floor
# A bot's open task with no activity and no Monitor action for this long is put to a person once (`quiet_floor`).
QUIET_FLOOR_S = 72 * 3600
QUIET_FLAG = "quiet.flag"  # the limited action: one Needs-you line a task a week (backend/limits.py)
QUIET_UNREACHABLE = "quiet.unreachable"  # the event: no person who reads the task can be asked (rules_hold rule 3)
MONITOR_UNREACHABLE = "monitor.unreachable"  # the same, found by a Monitor's ask (monitor_actions.UNREACHABLE)
QUIET_ASK = "Quiet for {days} days on {stage}: {what}. Can you look at it or tell me what to do?"
QUIET_WHY = "Nothing has happened on this task for three days and no Monitor acted on it."
# A task's last activity besides its visit's own marks: someone other than Tico wrote in its room (not a Monitor's own
# note: `refs.monitor`), or a snooze of this visit ended.
_LAST_ACTIVE = (
    "SELECT MAX(COALESCE((SELECT MAX(m.created_at) FROM messages m WHERE m.conversation_id = t.conversation_id "
    "AND m.sender_id <> 'keeper' AND json_extract(m.refs, '$.monitor') IS NULL), ''), "
    "COALESCE((SELECT MAX(z.ended_at) FROM snoozes z WHERE z.task_id = t.id AND z.visit_id = ?), '')) "
    "FROM tasks t WHERE t.id = ?"
)
# Any Monitor's action on the target that was not to leave it alone (monitor_checks.last_acted_at).
_MONITOR_ACTED = "SELECT 1 FROM monitor_checks WHERE target_id=? AND last_acted_at > ? LIMIT 1"


def quiet_floor(conn: "sqlite3.Connection", row: Row, waits: list[W.Wait], at: str, done: dict[str, int]) -> bool:
    """The floor under every Monitor: a task whose turn is a bot's (its first wait is BOT or PAUSED; never a snoozed
    or blocked one, which the pass does not read), with no activity for QUIET_FLOOR_S and no Monitor action other than
    leaving it alone in that time, is put to a person who reads it (`waiting_on.person_for`) with one ❓ in their Needs
    you, at most once a week a task (limits `quiet.flag`). A Monitor's repeated "leave it alone" never hides a task
    for ever. With nobody who reads it, it is held for Health (`QUIET_UNREACHABLE`, rules_hold rule 3). A task already
    asking a person (an open ❓) is not asked again, nor is one held on a cause a person fixes first (`Wait.fix`,
    Connect GitHub): that person has its row in Needs you already. Returns whether it asked."""
    H = _h()
    if not waits or waits[0].state not in (W.BOT, W.PAUSED) or waits[0].fix:
        return False
    visit = row["visit"]
    since = str(H.shift(at, seconds=-QUIET_FLOOR_S))
    if max(str(visit.get("entered_at") or ""), str(visit.get("last_change_at") or "")) > since:
        return False  # the cheap read first: most tasks moved within the three days
    found = conn.execute(_LAST_ACTIVE, (visit["id"], row["id"])).fetchone()
    if found and str(found[0] or "") > since:
        return False
    if _monitors_ready(conn) and conn.execute(_MONITOR_ACTED, (row["id"], since)).fetchone():
        return False
    if question_marks.on_task(conn, row["id"]):
        return False
    person = W.person_for(conn, row)
    if not person:
        if not conn.execute(
            "SELECT 1 FROM events WHERE action=? AND target=? AND json_extract(detail, '$.visit')=? LIMIT 1",
            (QUIET_UNREACHABLE, row["id"], visit["id"]),
        ).fetchone():
            H.event(conn, H.TICO_ACTOR, QUIET_UNREACHABLE, row["id"], {"visit": visit["id"]})
        return False
    owner = row.get("owner_id")
    bot = waits[0].who if is_bot(waits[0].who) else owner if is_bot(owner) else None
    author = bot if bot and _usable(conn, bot, {}) else _agent_ops(conn) or bot
    if not author:
        return False  # nobody to ask for it: the week's flag is not used up
    from . import limits

    stamp = limits.ms(at)
    week = stamp // (limits.WINDOWS["wk"] * 1000)
    key = f"quiet:{row['id']}:{visit['id']}:{week}"
    taken = limits.take(conn, key, {f"task:{row['id']}": QUIET_FLAG}, now_ms=stamp)
    if not isinstance(taken, limits.Admit) or taken.already:
        return False
    days = QUIET_FLOOR_S // 86_400
    what = "I stopped without finishing it" if author == bot else f"{_name(conn, bot)} stopped without finishing it"
    line = QUIET_ASK.format(days=days, stage=row["stage"]["name"], what=what)
    try:
        # Never let a person into a private task here: `person_for` picked one who reads it already.
        question_marks.ask(
            conn,
            author,
            str(row["id"]),
            person,
            f"{line}\n\n{QUIET_WHY}",
            checked=False,
            let_in=False,
            refs={"monitor": "quiet"},
        )
    except H.Refused:
        limits.release_action(conn, key)  # nobody was asked, so the week's flag is not used up
        return False  # they left, or the chat is not theirs to read: what they see there is the way in
    _event(conn, row["id"], "quiet_floor", None, person, {"days": days})
    done["flagged"] += 1
    return True


def _monitors_ready(conn: "sqlite3.Connection") -> bool:
    """Whether the database has `monitor_checks` (a hub from before the Monitors release does not)."""
    return bool(_h()._has_table(conn, "monitor_checks"))


def _agent_ops(conn: "sqlite3.Connection") -> str | None:
    """Agent Ops, when the company has it and it can run: it asks for a stalled bot that cannot."""
    bot = "bot:" + str(_h().FLEET_MAINTAINER)
    return bot if _usable(conn, bot, {}) else None


# ----------------------------------------------------------------------------- the rules that hold at all times
class Break(str):
    """One rule break: its sentence, and the tasks it is about (`tasks`), tied to it when it is found. A reader shown
    only the breaks of tasks they may read is shown them by these ids, never by reading the words."""

    tasks: tuple[str, ...]
    held: bool

    def __new__(cls, text: str, tasks: Iterable[object] = (), held: bool = False) -> "Break":
        made = super().__new__(cls, text)
        made.tasks = tuple(str(task) for task in tasks if task)
        made.held = held  # not a broken rule: the task is held for a cause a person must fix (no one reads it)
        return made


def rules_hold(conn: "sqlite3.Connection") -> list[str]:
    """The seven rules (docs/dev/pipelines-v3.md, "Rules that hold at all times"), checked against the database as it is.
    Returns one sentence per break; empty when they all hold. The fault rig runs it after every step."""
    H = _h()
    broken: list[str] = []
    seen: dict[str, str | None] = {}
    needs: dict[str, dict[str, list[Row]]] | None = None  # everyone's Needs you, read once and indexed by task
    someone: bool | None = None  # whether anyone can sign in: read once, when a turn names nobody
    snoozes: dict[tuple[str, str], tuple[str, str, str]] | None = None  # asks people snoozed for themselves, read once
    now: str = H.now()
    live = task_wakes.live_bots(conn, now)
    open_ids = [
        str(found[0])
        for found in conn.execute(
            "SELECT id FROM tasks WHERE pipeline_id IS NOT NULL AND status='open' ORDER BY id"
        ).fetchall()
    ]
    for task_id in open_ids:
        row = E.task(conn, task_id)
        if not row or not row.get("visit") or not row.get("stage"):
            broken.append(Break(f"4: task {task_id} is open with no open visit or no stage", [task_id]))
            continue
        waits = W.of(conn, row, seen)
        if not waits:
            broken.append(Break(f"1: task {task_id} waits on nothing", [task_id]))
        for wait in waits:
            if wait.state == W.TASKS and wait.who and _waits_for_its_room(conn, row, str(wait.who), seen):
                said = f"1: task {task_id} waits on {wait.who}, which waits for room in the stage {task_id} holds"
                broken.append(Break(said, [task_id, wait.who]))
        if row.get("snooze"):
            # Set aside: nobody's turn is chased. A bot's snooze still hides no ask from the person it names (rule 3).
            waits = W.listed(waits, row)
        visit = row["visit"]
        for wait in [] if row.get("snooze") else waits:
            if wait.state == W.BOT and not (
                task_wakes.live_run(conn, row, wait.who, now, live)
                or task_wakes.queued(conn, task_id, wait.who)
                # Told in this visit: its wake ran, or it was lost and the pass wrote it again once (`_recover`). What
                # happens to a task its bot then leaves is its Monitors' and the Quiet floor's.
                or _told(task_wakes.told_in_visit(conn, row, wait.who))
            ):
                broken.append(Break(f"2: task {task_id} is {wait.who}'s turn with no run and no wake", [task_id]))
        private = H.task_private(conn, row)
        # The Quiet floor or a Monitor's ask found a private task no person reads: no one could move it if its bot never
        # does.
        unread = (
            private
            and conn.execute(
                "SELECT 1 FROM events WHERE action IN (?, ?) AND target=? AND json_extract(detail, '$.visit')=? LIMIT 1",
                (QUIET_UNREACHABLE, MONITOR_UNREACHABLE, task_id, visit["id"]),
            ).fetchone()
            is not None
            and not W.person_for(conn, row)
        )
        if unread or any(wait.state == W.PERSON and not wait.who for wait in waits):
            if someone is None:
                someone = W.company_person(conn) is not None
            if private and someone:
                # No person who reads it can act: held for that cause, never handed to someone who cannot read it.
                said = f"3: private task {task_id} has no one who reads it to move it"
                broken.append(Break(said, [task_id], held=True))
            elif someone:
                broken.append(Break(f"3: task {task_id} is a person's turn that names nobody", [task_id]))
        people = {wait.who for wait in waits if wait.state == W.PERSON and wait.who}
        for person in sorted(people):
            if private and not _reads(conn, person, row):
                broken.append(Break(f"3: task {task_id} is {person}'s turn and they cannot read it", [task_id]))
            if needs is None:
                needs = {}
                for who, items in W.needs_by_person(conn).items():
                    for item in items:
                        needs.setdefault(who, {}).setdefault(str(item.get("task_id")), []).append(item)
            # A ❓ is listed from its mark (backend/question_marks.py), not as one of the task's asks.
            listed = [item for item in needs.get(person, {}).get(task_id, []) if item["kind"] != "question"]
            mine = [
                wait
                for wait in waits
                if wait.state == W.PERSON
                and wait.who == person
                and not str(wait.requirement_id or "").startswith("qmark:")
            ]
            if snoozes is None:
                snoozes = W.ask_snoozes(conn)
            # An ask the person snoozed for themselves is out of their list until its time (backend/ask_snoozes.py).
            mine = [wait for wait in mine if not W.snoozed_until(conn, snoozes, person, row, wait)]
            asks = [wait.requirement_id for wait in mine if wait.ask]
            # Each ask, and one entry for a task they must let someone see; the task's own work is not listed.
            want = len(asks) + (1 if any(not wait.ask and wait.share for wait in mine) else 0)
            got_asks = sorted(str(item["requirement_id"]) for item in listed if item["kind"] == "ask")
            if len(listed) != want or got_asks != sorted(str(a) for a in asks):
                said = f"3: task {task_id} shows {len(listed)} times in {person}'s Needs you, not {want}"
                broken.append(Break(said, [task_id]))
    broken += _rule_4(conn)
    broken += _rule_5(conn)
    broken += _rule_6(conn)
    broken += _rule_7(conn)
    return broken


def _waits_for_its_room(conn: "sqlite3.Connection", row: Row, filed: str, seen: dict[str, str | None]) -> bool:
    """The task waits on a task it filed, and that one waits for room in the limited stage the task is in: neither can
    move until something else leaves. The engine lets a sub-task in on its filer's slot (`task_engine.rides_with_filer`),
    so this is a safety net."""
    child = E.task(conn, filed)
    if not child or child["status"] != "open" or child.get("snooze") or not child.get("stage"):
        return False
    ahead = E.next_stage(conn, child)
    if not ahead or ahead["id"] != row["stage_id"] or E.has_room(conn, ahead, task_row=child):
        return False
    return any(wait.state == W.ROOM for wait in W.of(conn, child, seen))


def _told(told: str | None) -> bool:
    return told in ("told", "lost")


def _lines(conn: "sqlite3.Connection", sql: str, text: str, tasks: tuple[int, ...] = ()) -> list[str]:
    """One `Break` per row: `text` filled from the row, about the task ids in the columns `tasks` names."""
    return [Break(text.format(*found), [found[i] for i in tasks]) for found in conn.execute(sql).fetchall()]


def _rule_4(conn: "sqlite3.Connection") -> list[str]:
    """Stage, owner and status change only through `move()`: the trigger is there, the guard is closed, and every task
    on the engine has a status that fits its stage, a stage of its own pipeline, and exactly one open visit, in that
    stage."""
    out: list[str] = []
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='tasks_move_only'").fetchone():
        out.append("4: the tasks_move_only trigger is missing")
    if conn.execute("SELECT 1 FROM task_move_guards WHERE open <> 0").fetchone():
        out.append("4: the move guard is open")
    out += _lines(
        conn,
        "SELECT t.id, t.status, COALESCE(s.kind, 'no stage') FROM tasks t LEFT JOIN stages s ON s.id = t.stage_id "
        "WHERE t.pipeline_id IS NOT NULL AND (s.id IS NULL OR s.pipeline_id <> t.pipeline_id OR "
        "t.status <> CASE s.kind WHEN 'work' THEN 'open' ELSE s.kind END)",
        "4: task {0} is {1} in a stage that is {2}",
        (0,),
    )
    out += _lines(
        conn,
        "SELECT t.id, COUNT(v.id) FROM tasks t LEFT JOIN visits v ON v.task_id = t.id AND v.left_at IS NULL "
        "WHERE t.pipeline_id IS NOT NULL GROUP BY t.id HAVING COUNT(v.id) <> 1 OR MAX(v.stage_id) <> t.stage_id",
        "4: task {0} has {1} open visits, or its open visit is in another stage",
        (0,),
    )
    return out


def _rule_5(conn: "sqlite3.Connection") -> list[str]:
    """An on-enter action happens once per visit and is undone by moving back or closing: one handoff per visit, and
    no task a visit handed off is still open after the visit was left by Back or Close."""
    out = _lines(
        conn,
        "SELECT l.visit_id, COUNT(*), MAX(v.task_id) FROM links l JOIN visits v ON v.id = l.visit_id "
        "WHERE l.kind='handoff' GROUP BY l.visit_id HAVING COUNT(*) > 1",
        "5: visit {0} handed off {1} tasks",
        (2,),
    )
    out += _lines(
        conn,
        "SELECT l.to_task_id, v.task_id FROM links l JOIN visits v ON v.id = l.visit_id "
        "JOIN tasks c ON c.id = l.to_task_id WHERE l.kind='handoff' AND v.how IN ('back', 'closed', 'moved') "
        "AND c.status='open'",
        "5: task {0} is still open after {1} moved back or closed",
        (0, 1),
    )
    out += _lines(
        conn,
        "SELECT e.key, v.task_id FROM effects e JOIN visits v ON v.id = e.visit_id JOIN tasks t ON t.id = v.task_id "
        "WHERE e.kind='act' AND e.state IN ('owed', 'done') AND v.how IN ('back', 'closed', 'moved') AND NOT EXISTS "
        "(SELECT 1 FROM effects u WHERE u.visit_id = e.visit_id AND u.kind='undo' AND u.source = e.source "
        "AND u.action = e.action)",
        "5: effect {0} of task {1} was not undone when it moved back or closed",
        (1,),
    )
    return out


def _rule_6(conn: "sqlite3.Connection") -> list[str]:
    """A move held to room never overfills a stage. Counted: the open tasks that came into a limited stage by a forward
    move, side move or refile since the stage's settings last changed, were never snoozed there and hold a slot now
    (`waiting_on.slots`: a task
    waiting only on a person's OK or answer holds none). A task that came back, was reopened or had a snooze end may sit
    one over. So may a sub-task filed by a task while it was in the stage: it comes in on its filer's slot
    (task_engine.rides_with_filer). So may one a person answered on this visit (an OK, an answer, or a reply to a ❓),
    or whose ask was withdrawn: its turn
    went back to a bot after it gave up its slot, and it keeps its place, as after Back. So may one whose every wait is a
    person's OK or answer, though its bot is Paused (`_persons_turn`)."""
    found = conn.execute(
        "SELECT s.id, s.task_limit, t.id FROM stages s JOIN tasks t ON t.stage_id = s.id AND t.status='open' "
        "AND t.pipeline_id IS NOT NULL JOIN visits v ON v.task_id = t.id AND v.left_at IS NULL "
        "WHERE s.kind='work' AND s.side=0 AND s.task_limit > 0 AND v.entered_how IN ('met', 'pushed_past', 'moved', 'side') "
        "AND v.entered_at >= s.updated_at "
        "AND NOT EXISTS (SELECT 1 FROM snoozes z WHERE z.task_id = t.id AND z.visit_id = v.id) "
        "AND NOT EXISTS (SELECT 1 FROM links l JOIN visits f ON f.id = l.visit_id "
        "WHERE l.to_task_id = t.id AND f.stage_id = s.id) "
        "AND NOT EXISTS (SELECT 1 FROM answers a WHERE a.visit_id = v.id AND a.by_id LIKE 'human:%') "
        "AND NOT EXISTS (SELECT 1 FROM question_marks q WHERE q.task_id = t.id AND q.cleared_reason = 'replied' "
        "AND q.cleared_at >= v.entered_at) "
        "AND NOT EXISTS (SELECT 1 FROM requirements r WHERE r.visit_id = v.id AND r.withdrawn_at IS NOT NULL) "
        "ORDER BY s.id"
    ).fetchall()
    stages: dict[str, tuple[int, list[str]]] = {}
    for stage_id, limit, task_id in found:
        stages.setdefault(str(stage_id), (int(limit), []))[1].append(str(task_id))
    out: list[str] = []
    for stage_id, (limit, came) in stages.items():
        if len(came) <= limit:
            continue
        count = len([task_id for task_id in came if not _persons_turn(conn, task_id)])
        if count > limit:
            out.append(
                Break(
                    f"6: stage {stage_id} holds {count} tasks that moved forward into it, over its limit of {limit}", []
                )
            )
    return out


def _persons_turn(conn: "sqlite3.Connection", task_id: str) -> bool:
    """Every wait on the task is a person's OK or answer. Its slot went back when its turn became a person's; a Paused
    bot makes it hold one again without moving, so it may sit over the limit."""
    waits = W.waiting_on(conn, task_id)
    return bool(waits) and all(wait.state == W.PERSON and wait.ask for wait in waits)


def _rule_7(conn: "sqlite3.Connection") -> list[str]:
    """Nothing wakes a bot about a snoozed, Done or Closed task: no wake for one is still queued."""
    return _lines(
        conn,
        "SELECT m.wake_key, t.status, t.id FROM jobs j JOIN messages m ON m.id = j.message_id "
        "JOIN tasks t ON t.id = substr(m.wake_key, 1, instr(m.wake_key, ':') - 1) "
        "WHERE j.state='queued' AND m.wake_key IS NOT NULL AND (t.status <> 'open' OR EXISTS "
        "(SELECT 1 FROM snoozes z WHERE z.task_id = t.id AND z.ended_at IS NULL))",
        "7: wake {0} is queued for a task that is {1} or snoozed",
        (2,),
    )
