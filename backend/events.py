"""Live events: one numbered change log and one stream of it for people's pages.

A page that re-reads a list to notice one change is late by its polling interval and reads
everything to find nothing. Here the database keeps a numbered row per change (`changes`),
written by triggers so no write path can forget one, and `GET /api/v2/events` streams them to a
signed-in person as they commit, filtered to what that person may read:

- `tasks`: a task as the list shows it to the viewer, or `gone` for one deleted. `task=<ids>` and `party=<actors>`
  narrow it to those tasks and to the tasks those actors own or asked for (now, or before the change moved them): a
  page that shows one bot's or one person's tasks, or a single open task, is not sent every task's change. Anything the list
  shows of a task (its tags, files, relations, routine, its stage's visit, an ask, an answer, a snooze, a task it
  filed) logs the task, so a task list can also be caught up from a change number (backend/task_reads.py). One change
  to more than FAN_CAP tasks (a tag edit) is a single `bulk: true`: read task lists in full.
- `messages`: a message as a conversation page shows it, a deleted one, or a chat goal change.
- `runs`: a bot run's output step, or its state moving (queued, started, finished). `output=compact` (the web app)
  sends each step as a compact signal (which step, its kind and size, `compact: true`) instead of its contents, except
  the reply's own text (a text delta, an assistant message), which goes whole so a chat draws the reply as it is
  written; the whole step is read on demand from `GET /api/v2/runs/{run_id}/steps/{seq}`, under the same checks.
- `bots`: a bot's status line, as `GET /api/v2/status` shows it.
- `threads`: every thread the viewer reads, whatever is on screen: `conversation=` and `thread=` narrow `messages` and
  `runs` only, so the sidebar stays live while a thread is open (docs/dev/threads-contract.md §9).
- `needs`: the viewer's own Needs-you list, whole, when anything on it may have moved. A page that asks
  `needs=changes` is sent its `count`, `version`, and the ids `changed` and `removed` since `base` instead (both
  null when more than NEEDS_CHANGES_MAX moved: read the list whole), and reads only those items
  (`GET /api/v2/needs-you?ids=`); `moved: true` says items changed places (Tico sorted the list): read it whole. The stream keeps the marks of the list it last described, from its start; a page
  whose held version is not `base` reads the list whole.
  Without `needs=changes` a page gets the whole list, as before, so an older page keeps working.
- `screen`: an action the person's Assistant asks their open app to do (backend/screen_actions.py), to that person's own
  streams only, and only while the Assistant still waits on the app's answer.

`after` (or the browser's `Last-Event-ID`) resumes from the last change number seen, so a
reconnect misses nothing; a client further behind than the log keeps (24 h), or more than BACKLOG_MAX changes behind
(a slow consumer), is sent `reset` and reads its page in full. So is one that leaves a read's frames unread for STALL_SECONDS:
what waits for it is the socket's buffer and no more, and it is sent `reset` and the newest change number instead of
the backlog once it reads again. One read sends at most READ_BYTES of events and leaves
the rest for the next read, so one poll's work and its payload stay bounded however busy the team is: it checks and
builds only the changes that budget can carry, estimated from their stored sizes first (_within_budget).

Delivery has no per-client polling. `Store.transaction`, which every write goes through, rings an in-process doorbell
after a commit that logged changes, and another process (the Slack gateway) rings the server over a socket beside the
database (backend/process_bell.py). One shared reader per event loop also looks every couple of seconds, only for a
ring that got lost. On a ring, the streams that are due are
served together (Rounds): one thread, one snapshot and one read of the newest changes, each stream
then taking the rows after its own cursor and deciding them for its own viewer. A busy stream gathers what comes
within its window into one read. A write that ends a turn, brings its first words or asks a person something cuts that
window short for the streams that follow its conversation or thread, and for no others (Doorbell.gather).

The write's own identity is stamped on its rows in the same transaction (`sign`), so a page
can say who changed something. Writes outside a request (the scheduler, a migration) stay
unsigned.
"""

import asyncio
import contextvars
import functools
import json
import logging
import sqlite3
import threading
import time
from bisect import bisect_right
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse

from . import api_routing
from . import org_chain
from . import process_bell
from . import runs
from . import read_cache
from . import visuals as V
from . import web_routes
from .store import H, Problem, delete_where, encode
from .api_answers.conversations import RunStepPage
from .api_contract import api_v2, error, ref as schema_ref
from .deps import Injected

# The change log's triggers, by domain (each module's docstring): re-exported as the same objects.
from .events_triggers import (
    Trigger as Trigger,
    _NOW as _NOW,
    _row as _row,
    _needs as _needs,
    _changed as _changed,
    _VISIT_TASK as _VISIT_TASK,
    _ASKED as _ASKED,
    _task_parties as _task_parties,
    _ANY_COLUMN as _ANY_COLUMN,
    _NEWS as _NEWS,
    FAN_CAP as FAN_CAP,
    _NOT_CARRIER as _NOT_CARRIER,
    _fan as _fan,
    _meeting_links as _meeting_links,
    _item_task_refs as _item_task_refs,
    _MEETING_ACCESS as _MEETING_ACCESS,
    _WAS_ON as _WAS_ON,
    _WAS as _WAS,
    _MEDIA as _MEDIA,
    _MEDIA_TASKS as _MEDIA_TASKS,
    _RUN_CONVERSATION as _RUN_CONVERSATION,
    _PARTIES as _PARTIES,
    _letters_for_source as _letters_for_source,
    _letters_for_task as _letters_for_task,
    _letters_for_thread as _letters_for_thread,
    TRIGGERS as TRIGGERS,
    OWN_TRIGGERS as OWN_TRIGGERS,
    _setup as _setup,
    SETUP_TRIGGERS as SETUP_TRIGGERS,
    NEEDS as NEEDS,
    _RETIRED as _RETIRED,
)
from .events_runner_triggers import (
    RUNNER_KINDS as RUNNER_KINDS,
    RELAY_HINTS as RELAY_HINTS,
    _BOT_RUNNER as _BOT_RUNNER,
    _ALL_RUNNERS as _ALL_RUNNERS,
    _TASK_COMPUTERS as _TASK_COMPUTERS,
    _REFRESH_RUNNER as _REFRESH_RUNNER,
    _PLAN_READ_RUNNER as _PLAN_READ_RUNNER,
    _PLAN_READ as _PLAN_READ,
    _MIGRATIONS as _MIGRATIONS,
    _WORKTREE_LINK as _WORKTREE_LINK,
    _tell as _tell,
    _bot_runner as _bot_runner,
    ALL_RUNNERS as ALL_RUNNERS,
    HINTED_RUNNERS as HINTED_RUNNERS,
    RENEW_HINTS as RENEW_HINTS,
    _RENEWING as _RENEWING,
    _VOICE_HOLDER as _VOICE_HOLDER,
    _VOICE_HELD as _VOICE_HELD,
    _QUEUE_VOICE_INPUTS as _QUEUE_VOICE_INPUTS,
    _VOICE_STILL_HELD as _VOICE_STILL_HELD,
    RUNNER_TRIGGERS as RUNNER_TRIGGERS,
)
from .events_thread_triggers import (
    _ATTENTION_WHERE as _ATTENTION_WHERE,
    _ATTENTION_CHANGE_WHERE as _ATTENTION_CHANGE_WHERE,
    _OPEN_WAKE as _OPEN_WAKE,
    _MESSAGE_ROOT as _MESSAGE_ROOT,
    _RUN_ROOT as _RUN_ROOT,
    _STATUS_QUIET as _STATUS_QUIET,
    _bot_status as _bot_status,
    _bot_status_roots as _bot_status_roots,
    THREAD_TRIGGERS as THREAD_TRIGGERS,
)

if TYPE_CHECKING:
    from .execution import Execution
    from .screen_actions import Screens
    from .store import Store

# One list, as before the split: events_triggers' TRIGGERS, filled in place with its own triggers and then the other
# domains' in the order ensure has always installed them (a test patches events.TRIGGERS). Built from the fixed
# OWN_TRIGGERS rather than extended, so a reload of events assembles the same list again.
TRIGGERS[:] = [*OWN_TRIGGERS, *RUNNER_TRIGGERS, *THREAD_TRIGGERS, *SETUP_TRIGGERS]


def _monotonic():
    """The deadline clock: a test replaces this and not time.monotonic for the whole process."""
    return time.monotonic()


TOPICS = (
    "tasks",
    "messages",
    "runs",
    "bots",
    "needs",
    "threads",
    "meeting_items",
    "presence",
    "letters",
    "calendar",
    "setup",
    "screen",
)
AGENT_TOPICS = ("messages", "threads")  # what an external agent's standing token may follow (outside a turn)
KEEP_HOURS = 24  # a client away longer than this reads in full
FALLBACK_SECONDS = 1.5  # the shared look for a ring that got lost (`ring`, `hear_other_processes`)
RUNNER_FALLBACK_SECONDS = 5  # the same for computers' streams
BACKLOG_MAX = 5000  # changes a stream may fall behind before it is reset rather than replayed (a slow consumer)
POLL_THREADS = 4  # threads serving rounds of people's streams: one at a time per store (Rounds)
ROUND_MAX = 512  # streams one round's snapshot serves; the rest wait for the next round
ROUND_ROWS = 128  # changes one stream reads in a round, so one catching up holds no one else's next round
# and each holds a database connection the store's pool would close and open again
GONE_SECONDS = 1.0  # a stream asks whether its client hung up at most this often
STALL_SECONDS = (
    5.0  # a read's frames the client took longer than this to take: a slow consumer, reset rather than replayed
)
READ_BYTES = 256 * 1024  # event bytes one read sends; the rest of its changes wait for the next read
ROW_BYTES = 512  # what one change's event carries besides a run output's stored payload, as a read estimates it
SIZE_CHUNK = 16  # run outputs whose stored sizes a read looks up at a time, only as far as its budget goes
LIFETIME_SECONDS = 900  # bounded; each read and keepalive re-checks the sign-in, so this only caps stale state
RUNNER_LIFETIME_SECONDS = 300
KEEPALIVE_SECONDS = 15  # under the proxies' idle timeouts; TICO_STREAM_KEEPALIVE_SECONDS replaces it
SIGN_IN_RECHECK_SECONDS = 5  # a stream's headers' sign-in is re-checked at most this often (SignIn; reads: Standing)
GATHER_SECONDS = 1.0  # coalesce busy teams' writes before per-viewer hydration
GATHER_CHAT_SECONDS = 0.25  # a stream following a conversation: its messages and run output stay prompt
LEAD_SECONDS = 0.02  # a ring after a quiet window waits only this long, for the rest of its request's writes
ENDED_KEPT = 1024  # conversations and threads a doorbell remembers a turn ending in, for streams mid-window


def gathered(window, read_at):
    """How long a stream waits after a ring before it reads: at most one read per `window`, but a ring after
    a quiet window is read almost at once instead of a full window later (a chat reply, a job for a computer)."""
    return max(LEAD_SECONDS, window - (_monotonic() - read_at))


BATCH = 500
TAIL_SPAN = 500  # newest changes a round of streams reads once for all of them (_Snapshot)
MAX_FILTER = 20  # conversation=, bot=, task= and party= values per stream

# The log's trigger helpers and the triggers themselves: backend/events_triggers.py. The table and the statements
# that install the triggers stay here, with ensure.
TABLE = [
    "CREATE TABLE IF NOT EXISTS changes(seq INTEGER PRIMARY KEY AUTOINCREMENT, topic TEXT NOT NULL, "
    "kind TEXT, subject_id TEXT, ref TEXT, conversation_id TEXT, bot TEXT, actor TEXT, created_at TEXT NOT NULL)",
    "CREATE INDEX IF NOT EXISTS changes_at ON changes(created_at)",
    # RUNNER_NEWS names this one, so it is here too. The table's other indexes are the migrations' alone.
    "CREATE INDEX IF NOT EXISTS changes_runner_seq ON changes(seq, subject_id) WHERE topic='runner'",
]


# The `setup` kinds only their person (`subject_id`) is sent: stage_order_moved, inbox_ranked.
OWN_SETUP_KINDS = ("stage_order", "inbox_ranked")


def needs_moved(c, people, kind):
    """A `needs` row for each person among `people`, from the write itself where no table's trigger sees it (an access
    request, key card or key proposal settled in a message's refs or its own table): their Needs-you list may have
    moved."""
    now = H.now()
    c.executemany(
        "INSERT INTO changes(topic,kind,subject_id,created_at) VALUES('needs',?,?,?)",
        [(kind, p, now) for p in dict.fromkeys(str(p) for p in people) if p.startswith("human:")],
    )


def sidebar_moved(c, bot):
    """A `bots` row (kind `sidebar`) for the bot: its sidebar's widgets or pins changed (backend/bot_task_tabs.py,
    pins.py), so an open page of it reads its sidebar again; who may see the bot is checked as for its status."""
    c.execute(
        "INSERT INTO changes(topic,kind,subject_id,bot,created_at) VALUES('bots','sidebar',?,?,?)", (bot, bot, H.now())
    )


def stage_order_moved(c, person, stage):
    """A `setup` row (area `stage_order`, the stage as its `ref`) for the person alone (`subject_id`, as `needs` rows
    are): Tico saved a new order of the stage for them (backend/stage_order.py), so their open lists of it read again."""
    c.execute(
        "INSERT INTO changes(topic,kind,subject_id,ref,created_at) VALUES('setup','stage_order',?,?,?)",
        (person, stage, H.now()),
    )


def inbox_ranked(c, person):
    """A `setup` row (area `inbox`) for the person alone (`subject_id`, as stage orders are): answers about their Inbox
    landed or failed (backend/inbox_cache.py), so their open Inbox reads again."""
    c.execute(
        "INSERT INTO changes(topic,kind,subject_id,created_at) VALUES('setup','inbox_ranked',?,?)", (person, H.now())
    )


def _own(who):
    """The person a stream's stage orders are for: `who` signed in as themselves, or None for anyone acting for them
    (an agent, Agent Ops, their Assistant, a view), whose stream is sent none (stage_order.person_of)."""
    from . import stage_order

    return stage_order.person_of(who)


# ---------------------------------------------------------------- what a computer is told
#
# The kinds of `runner` row and the SQL that writes them: backend/events_runner_triggers.py. These two write them from code.


def tell_runners(c, kind, runners, params=()):
    """A `runner` row of `kind` for each computer `runners` (a SELECT of one column, `rid`, taking `params`) yields:
    the statement the change-log triggers run (`_tell`), written by the code that made the change, in its transaction.
    Its commit rings their streams (Store.transaction)."""
    c.execute(_tell(kind, runners), params)


def ask_renewals(c, bot):
    """A turn of `bot` was asked to stop, or `bot` or its work was quarantined: the computers running its turns renew
    them now. The row is no order to stop, the renewal's answer is, so one lost or sent for nothing costs a renewal."""
    c.execute(_tell("renew", _RENEWING, "?1"), (bot,))


def queue_voice_inputs(c, call_id, bot):
    """Wake the computer running this bot's resident voice session to read its inputs (a new turn, or its turn
    ended): written in the caller's transaction."""
    c.execute(_QUEUE_VOICE_INPUTS, (call_id, bot))


def _trigger_sql(name, event, table, when, body):
    return f"CREATE TRIGGER {name} AFTER {event} ON {table}" + (f" WHEN {when}" if when else "") + f" BEGIN {body} END"


def ensure(c):
    """Idempotent, so it takes no migration number another branch could need. One statement at a
    time: executescript would commit the transaction it is called in."""
    for statement in TABLE:
        c.execute(statement)
    for name in _RETIRED:
        c.execute(f"DROP TRIGGER IF EXISTS {name}")
    c.execute("DROP TABLE IF EXISTS task_changes")
    tables = {row[0] for row in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    installed = {
        row[0]: row[1]
        for row in c.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='trigger' AND name LIKE 'changes\\_%' ESCAPE '\\'"
        )
    }
    columns = {}

    def table_columns(table):
        if table not in columns:
            columns[table] = {row[1] for row in c.execute(f"PRAGMA table_info({table})")}
        return columns[table]

    def has(need):
        table, _, column = need.partition(".")
        if table not in tables:
            return False
        return not column or column in table_columns(table)

    # What the triggers look tasks up by: a cover by its blob.
    for need, index in (
        ("task_assets", "task_assets_blob ON task_assets(blob_id)"),
        # The same index hubdb.migrate makes; its leading blob_id serves the cover lookup.
        ("bot_file_versions.media_state", "bot_file_versions_blob_media ON bot_file_versions(blob_id,media_state)"),
    ):
        if has(need):
            c.execute("CREATE INDEX IF NOT EXISTS " + index)
    wanted = set()
    for name, event, table, when, body in TRIGGERS:
        if table not in tables or not all(has(need) for need in NEEDS.get(name, ())):
            continue
        wanted.add(name)
        for marker, unsaid in ((_ANY_COLUMN, set()), (_NEWS, {"updated_at"})):
            if when and marker in when:
                when = when.replace(marker, _changed(*sorted(table_columns(table) - unsaid)))
        sql = _trigger_sql(name, event, table, when, body)
        if installed.get(name) == sql:
            continue
        c.execute(f"DROP TRIGGER IF EXISTS {name}")
        c.execute(sql)
    for name in set(installed) - wanted:
        c.execute(f"DROP TRIGGER IF EXISTS {name}")


def mark(c):
    """The last change number before a write; None where the log is not installed."""
    try:
        return c.execute("SELECT COALESCE(MAX(seq),0) FROM changes").fetchone()[0]
    except sqlite3.OperationalError:
        return None


def sign(c, since, actor):
    """Sign the changes a write made with who made it. The write holds the database's write lock from `mark` to here, so
    every row after `since` is its own."""
    if since is not None and actor:
        c.execute("UPDATE changes SET actor=? WHERE seq>? AND actor IS NULL", (str(actor), since))


def logged(c, since):
    """What a transaction about to commit logged since `mark`, for `ring` after it: the newest change number and whom it
    concerns, or None when it logged nothing."""
    if since is None:
        return None
    newest = c.execute("SELECT COALESCE(MAX(seq),0) FROM changes").fetchone()[0]
    if newest <= since:
        return None
    found = Logged(newest)
    found.runners = dict(c.execute(RUNNER_NEWS, (since,)).fetchall())
    found.runner = max(found.runners.values(), default=None)
    found.ended = _ended_in(c, since)
    return found


# A run event that is the reply's own words, as `_live_text` tells them.
_WORDS = (
    "({e}.kind='message' OR ({e}.kind='delta' AND "
    "CASE WHEN json_valid({e}.payload) THEN json_extract({e}.payload,'$.delta_kind') END IS NOT 'thought'))"
)
# Where a write ended a turn (a trigger logs an attempt only as its state moves, so one that is over ended here), brought
# a turn's first words, or asked a person something (person_asks.mention): the conversation and its thread's path.
# CROSS JOIN keeps the order: the rows this write logged, then one row by id for each. A turn's earlier words are looked
# for from the newest back, so later words find theirs at once.
ENDED_NEWS = (
    "SELECT ch.conversation_id, cv.path FROM changes ch CROSS JOIN attempts a ON a.id=ch.subject_id "
    "LEFT JOIN conversations cv ON cv.id=ch.conversation_id "
    "WHERE ch.seq>?1 AND ch.topic='runs' AND ch.kind='attempt' AND a.state NOT IN ('leased','running') "
    "UNION SELECT ch.conversation_id, cv.path FROM changes ch CROSS JOIN messages m ON m.id=ch.subject_id "
    "LEFT JOIN conversations cv ON cv.id=ch.conversation_id "
    "WHERE ch.seq>?1 AND ch.topic='messages' AND ch.kind='insert' AND json_valid(m.refs) "
    "AND json_extract(m.refs,'$.asks') IS NOT NULL "
    "UNION SELECT ch.conversation_id, cv.path FROM changes ch CROSS JOIN attempt_events e ON e.id=ch.ref "
    "LEFT JOIN conversations cv ON cv.id=ch.conversation_id "
    "WHERE ch.seq>?1 AND ch.topic='runs' AND ch.kind='output' AND " + _WORDS.format(e="e") + " "
    "AND (SELECT 1 FROM attempt_events p WHERE p.attempt_id=e.attempt_id AND p.seq<e.seq AND "
    + _WORDS.format(e="p")
    + " ORDER BY p.seq DESC LIMIT 1) IS NULL"
)


def _ended_in(c, since):
    """The ids a stream may follow (`conversation=`, `thread=`) to see a turn this write ended, its first words
    or a question it asked: the conversation and every thread above it, which its path names."""
    found = set()
    for conversation, path in c.execute(ENDED_NEWS, (since,)).fetchall():
        found.update(part for part in (conversation, *(path or "").split("/")) if part)
    return found


# The newest `runner` row of each computer past a change number: what a write logged for them (logged), or what another
# process wrote since the last look (RunnerDoorbell). On changes_runner_seq, so it reads only the entries past that
# number and never the table: the planner would otherwise walk all of changes_runner for the grouping it is ordered by.
RUNNER_NEWS = (
    "SELECT subject_id, MAX(seq) FROM changes INDEXED BY changes_runner_seq WHERE topic='runner' AND seq>? "
    "GROUP BY subject_id"
)


class Logged(int):
    """The newest change number a write logged; `runner` is its newest `runner` row, if it made one, and `runners`
    the newest one for each computer it named. `ended`: where it ended a turn, brought its first words or asked a person
    (_ended_in)."""

    runner = None
    runners: dict = {}
    ended: frozenset | set = frozenset()


def ring(store, seq):
    """After a commit that logged changes: wake the open streams, and the computers' only when the
    write logged something for a computer, so run output never wakes a runner's stream. The streams are the server's,
    so any other process (the Slack gateway) rings it to look."""
    if seq:
        bell(store).ring(seq, getattr(seq, "ended", ()))
        if getattr(seq, "runner", None):
            runner_bell(store).ring_for(seq.runners)
        if not store.hears_others:
            process_bell.ring(store.settings.db_path, OTHERS)


OTHERS = "events"  # the server's socket beside the database (backend/process_bell.py)
OTHERS_RETRY_SECONDS = 30.0  # a server just replaced may still hold the socket


async def hear_other_processes(store, stop):
    """The server's side of `ring` from another process: look at once for what it wrote, until `stop`. Without the
    socket the shared readers' looks still find it, within FALLBACK_SECONDS and RUNNER_FALLBACK_SECONDS."""
    loop, stopped = asyncio.get_running_loop(), asyncio.create_task(stop.wait())

    def look():
        with store.read() as c:
            return latest(c), runner_bell(store)._look(c)

    try:
        while not stopped.done():
            with process_bell.listener(store.settings.db_path, OTHERS) as sock:
                if sock is None:
                    await asyncio.wait({stopped}, timeout=OTHERS_RETRY_SECONDS)
                    continue
                sock.setblocking(False)
                store.hears_others = True
                try:
                    while True:
                        rung = asyncio.ensure_future(loop.sock_recv(sock, 1))
                        await asyncio.wait({rung, stopped}, return_when=asyncio.FIRST_COMPLETED)
                        if stopped.done():
                            rung.cancel()
                            await asyncio.wait({rung})
                            return
                        rung.result()
                        await asyncio.sleep(LEAD_SECONDS)  # writes that come together share one look
                        process_bell.drain(sock)
                        try:
                            newest, computers = await asyncio.to_thread(look)
                        except sqlite3.Error:
                            continue
                        bell(store)._noticed(newest)
                        runner_bell(store)._noticed(computers)
                finally:
                    store.hears_others = False
    finally:
        stopped.cancel()


def runner_latest(c):
    try:
        return c.execute("SELECT COALESCE(MAX(seq),0) FROM changes WHERE topic='runner'").fetchone()[0]
    except sqlite3.OperationalError:
        return 0


def latest(c):
    """The newest change number ever given, even after the sweep emptied the table."""
    try:
        row = c.execute("SELECT seq FROM sqlite_sequence WHERE name='changes'").fetchone()
    except sqlite3.OperationalError:
        return 0
    return row[0] if row else 0


def oldest(c):
    row = c.execute("SELECT MIN(seq) FROM changes").fetchone()
    return row[0] if row and row[0] is not None else None


def sweep(store, now=None):
    """Drop changes older than the log keeps."""
    return delete_where(store, "changes", "created_at<?", (H.shift(now or H.now(), hours=-KEEP_HOURS),))


_polls, _polls_lock = None, threading.Lock()
_audit_pool, _audit_pool_lock = None, threading.Lock()
_audit_pending = 0
_AUDIT_QUEUE_MAX = 256
_log = logging.getLogger(__name__)


def _poll_threads():
    global _polls
    if _polls is None:
        with _polls_lock:
            if _polls is None:
                _polls = ThreadPoolExecutor(max_workers=POLL_THREADS, thread_name_prefix="events-read")
    return _polls


def _flush_chain_audits_async(store, batches):
    """Flush deferred SSE chain-read audits off the shared read threads so write-lock contention never stalls streams."""
    if not batches:
        return None
    global _audit_pool, _audit_pending
    with _audit_pool_lock:
        if _audit_pending >= _AUDIT_QUEUE_MAX:
            _log.warning("dropping deferred chain-read audit batch (%d queued)", _audit_pending)
            return None
        if _audit_pool is None:
            _audit_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="events-chain-audit")
        _audit_pending += 1
        pool = _audit_pool
    from . import visibility

    def run():
        global _audit_pending
        try:
            return visibility.flush_deferred_chain_reads(store, batches)
        finally:
            with _audit_pool_lock:
                _audit_pending = max(0, _audit_pending - 1)

    return pool.submit(run)


class _Poll:
    """One stream's turn in a round: its sign-in check, its read (given the connection and the _Snapshot) and cursor."""

    __slots__ = ("future", "context", "check", "step", "cursor", "scope")

    def __init__(self, check, step, cursor, scope):
        self.future, self.context = Future(), contextvars.copy_context()
        self.check, self.step, self.cursor, self.scope = check, step, cursor, scope


class Rounds:
    """Serves people's streams together: at any moment one thread reads for every stream that is due, each round from
    one snapshot and one read of the newest changes, so a ring costs one round rather than a transaction per stream.
    A stream's poll joins a round that has not opened its snapshot, so it sees everything committed before it asked.

    Only neutral stored rows pass between streams (`_between_viewers`). Each stream still decides what it reads for
    itself, with its own _Viewer: a round shares no permission result."""

    def __init__(self, store):
        self.store = store
        self._lock = threading.Lock()
        self._waiting = []
        self._serving = False

    def poll(self, check, step, cursor, scope=()):
        """Await the result of `step(c, snapshot, cursor)`, after `check()`."""
        job = _Poll(check, step, cursor, scope)
        with self._lock:
            self._waiting.append(job)
            start, self._serving = not self._serving, True
        if start:
            _poll_threads().submit(self._serve)
        return asyncio.wrap_future(job.future)

    def _serve(self):
        while True:
            with self._lock:
                jobs, self._waiting = self._waiting[:ROUND_MAX], self._waiting[ROUND_MAX:]
                if not jobs:
                    self._serving = False
                    return
            try:
                self._round(jobs)
            except BaseException as error:  # never strands a stream, nor stops the streams behind it
                for job in jobs:
                    if not job.future.done():
                        job.future.set_exception(error)
                if not isinstance(error, Exception):
                    with self._lock:
                        self._serving = False
                    raise

    def _round(self, jobs):
        due = []
        for job in jobs:
            if job.future.set_running_or_notify_cancel():  # False: its client left while it waited
                try:
                    job.context.run(job.check)
                    due.append(job)
                except Exception as error:  # noqa: BLE001 - the stream that asked gets it, the round goes on
                    job.future.set_exception(error)
        if not due:
            return
        deferred_audits = []
        with self.store.read() as c:
            c._deferred_chain_audits = deferred_audits
            snapshot = None
            try:
                for job in due:
                    if not c.in_transaction:  # the first turn, or a failed one that ended the transaction
                        c.execute("BEGIN")
                        snapshot = _Snapshot(c, due)
                    _between_viewers(c)
                    try:
                        job.future.set_result(job.context.run(job.step, c, snapshot, job.cursor))
                    except Exception as error:  # noqa: BLE001 - the stream that asked gets it, the round goes on
                        job.future.set_exception(error)
            finally:
                c._deferred_chain_audits = None
                if c.in_transaction:
                    c.rollback()
        if deferred_audits:
            _flush_chain_audits_async(self.store, deferred_audits)


def rounds(store):
    """The store's rounds of stream reads (one per Store, so per database)."""
    existing = getattr(store, "event_rounds", None)
    if existing is None:
        existing = store.event_rounds = Rounds(store)
    return existing


class Doorbell:
    """Rung after a write that logged changes commits, from any thread. A waiter passes the
    generation it last saw, so a ring between its read and its wait is never lost.

    `latest` is the newest change number known to this process: a stream with its cursor there
    has nothing to read. One reader per event loop keeps it current for writes this process did
    not make, so no client polls on its own."""

    def __init__(self, look=None, every=None):
        self._look = look or latest  # what the shared reader asks the database for
        self._every = every or FALLBACK_SECONDS
        self._lock = threading.Lock()
        self._waiters = set()
        self._readers = {}
        self._ended = {}  # conversation or thread -> the newest change of a write that ended a turn there
        self._gathering = {}  # conversation or thread -> the streams following it that wait out their window
        self.generation = 0
        self.latest = 0

    def ring(self, seq=None, ended=()):
        """`ended`: the conversations and threads where that write ended a turn or asked a person (Logged.ended)."""
        with self._lock:
            if seq is not None and seq > self.latest:
                self.latest = seq
            self.generation += 1
            waiters = list(self._waiters)
            for place in ended:
                # Put back last, so the first ones are the oldest; two writes may ring in the other order.
                self._ended[place] = max(seq or 0, self._ended.pop(place, 0))
                waiters += self._gathering.get(place, ())
            while len(self._ended) > ENDED_KEPT:  # a stream that needed a forgotten one waits its window out
                del self._ended[next(iter(self._ended))]
        for loop, event in waiters:
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:  # a loop that has closed
                pass

    async def gather(self, places, cursor, seconds):
        """Wait `seconds` for more changes to send together, but only LEAD_SECONDS once a turn ended or said
        its first words, or a person was asked, past `cursor` in one of `places` (what the stream follows): its first
        words, its last ones and its end go out at once.
        The stream reads the log in order all the same, so the end never overtakes what came before it. True when the
        wait was cut short."""
        if not places or seconds <= LEAD_SECONDS:
            await asyncio.sleep(seconds)
            return False
        entry = (asyncio.get_running_loop(), asyncio.Event())
        with self._lock:
            ended = any(self._ended.get(place, 0) > cursor for place in places)
            if not ended:
                for place in places:
                    self._gathering.setdefault(place, set()).add(entry)
        if not ended:
            try:
                await asyncio.wait_for(entry[1].wait(), seconds)
            except asyncio.TimeoutError:
                return False
            finally:
                with self._lock:
                    for place in places:
                        here = self._gathering.get(place)
                        if here is not None:
                            here.discard(entry)
                            if not here:
                                del self._gathering[place]
        await asyncio.sleep(LEAD_SECONDS)  # turns that end together share one read
        return True

    def observe(self, seq):
        """A newer change number seen by a read; rings if it is news."""
        if seq > self.latest:
            self.ring(seq)

    def _noticed(self, found):
        """What the shared reader's look found."""
        self.observe(found)

    async def wait(self, generation, seconds):
        """Until the next ring after `generation`, or `seconds`. True when rung."""
        if self.generation != generation:
            return True
        entry = (asyncio.get_running_loop(), asyncio.Event())
        with self._lock:
            self._waiters.add(entry)
        try:
            if self.generation != generation:
                return True
            await asyncio.wait_for(entry[1].wait(), seconds)
            return True
        except asyncio.TimeoutError:
            return self.generation != generation
        finally:
            with self._lock:
                self._waiters.discard(entry)

    def reader(self, store):
        """Join the loop's shared reader (started on first use); call the result to leave."""
        loop = asyncio.get_running_loop()
        with self._lock:
            state = self._readers.get(loop)
            if state is None or state["task"].done():
                state = self._readers[loop] = {"count": 0, "task": None}
                state["task"] = loop.create_task(self._read(store, loop, state))
            state["count"] += 1

        def leave():
            with self._lock:
                state["count"] -= 1

        return leave

    async def _read(self, store, loop, state):
        def look():
            with store.read() as c:
                return self._look(c)

        try:
            while True:
                await asyncio.sleep(self._every)
                with self._lock:
                    if state["count"] <= 0:
                        if self._readers.get(loop) is state:
                            del self._readers[loop]
                        return
                try:
                    self._noticed(await asyncio.to_thread(look))
                except sqlite3.Error:
                    pass
        except asyncio.CancelledError:
            with self._lock:
                if self._readers.get(loop) is state:
                    del self._readers[loop]
            raise


def bell(store):
    """The store's doorbell (one per Store, so per database)."""
    existing = getattr(store, "bell", None)
    if existing is None:
        existing = store.bell = Doorbell()
    return existing


RUNNER_SUBJECT_CAP = 2048  # max idle runner subjects kept in RunnerDoorbell._subjects


class RunnerDoorbell(Doorbell):
    """The doorbell for `runner` rows only, rung per computer: a write that logged rows for some computers wakes only
    their streams (`ring_for`), so one computer's work never sends every other computer's stream to the database. A
    ring that names no computer (`ring`, `observe`: a write that did not say whom, a stream's first read) wakes every
    stream, as before. The shared reader asks which computers have rows past the last it looked at (RUNNER_NEWS), so
    another process's write wakes only theirs, within RUNNER_FALLBACK_SECONDS.

    `latest` is the newest `runner` row known; a stream is due when the newest rung for it or for everyone is past its
    cursor (`due`). Its generation (`mark`) counts the rings for everyone and for its computer, so a ring between its
    read and its wait is never lost."""

    def __init__(self, subject_cap=RUNNER_SUBJECT_CAP):
        super().__init__(self._news, RUNNER_FALLBACK_SECONDS)
        self._everyone = 0  # the newest row of a ring that named no computer
        self._subjects = {}  # computer -> (newest row rung for it, monotonic ring counter)
        self._by_subject = {}  # computer -> its streams' waiters
        self._looked = 0  # the newest row the shared reader has seen: it asks only past it
        self._subject_cap = subject_cap
        self._ring_seq = 0  # monotonic across evictions so mark() never repeats after evict + re-ring
        self._evict_seq = 0  # monotonic across evictions so absent -> ring -> evict still invalidates mark()

    def _news(self, c):
        found = dict(c.execute(RUNNER_NEWS, (self._looked,)).fetchall())
        if found:
            with self._lock:  # a ring meanwhile may have moved it further
                self._looked = max(self._looked, *found.values())
        return found

    def _prune_subjects(self):
        """Evict oldest idle subjects past `_subject_cap`, lifting `_everyone` to the highest evicted seq so an
        evicted runner that reconnects or polls never misses a wake."""
        if len(self._subjects) <= self._subject_cap:
            return
        idle = sorted(
            ((seq, subject) for subject, (seq, _) in self._subjects.items() if subject not in self._by_subject),
            key=lambda item: item[0],
        )
        drop = len(self._subjects) - (self._subject_cap * 3 // 4)
        evicted_max = 0
        evicted = False
        for seq, subject in idle[:drop]:
            del self._subjects[subject]
            evicted = True
            if seq > evicted_max:
                evicted_max = seq
        if evicted_max > self._everyone:
            self._everyone = evicted_max
        if evicted:
            self._evict_seq += 1

    def ring(self, seq=None, ended=()):
        with self._lock:
            if seq is not None and seq > self._everyone:
                self._everyone = seq
            # Every stream behind `seq` is due now, so the shared reader has nothing to find up to it.
            if seq is not None and seq > self._looked:
                self._looked = seq
        super().ring(seq, ended)

    def ring_for(self, newest):
        """After rows for these computers ({computer: newest row}): wake their streams. A row naming none wakes all."""
        if None in newest:
            self.ring(max(newest.values()))
            return
        with self._lock:
            news = [s for s, seq in newest.items() if seq > self._subjects.get(s, (0, 0))[0]]
            for subject in news:
                self._ring_seq += 1
                self._subjects[subject] = (newest[subject], self._ring_seq)
            if newest:
                self.latest = max(self.latest, *newest.values())
            if len(self._subjects) > self._subject_cap:
                self._prune_subjects()
            waiters = [entry for subject in news for entry in self._by_subject.get(subject, ())]
        for loop, event in waiters:
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:  # a loop that has closed
                pass

    def _noticed(self, found):
        self.ring_for(found)

    def due(self, subject, cursor):
        """Whether a ring for this computer, or for everyone, is past its stream's cursor."""
        with self._lock:
            return max(self._everyone, self._subjects.get(subject, (0, 0))[0]) > cursor

    def mark(self, subject):
        """This computer's generation, which `wait` takes."""
        with self._lock:
            return (subject, self.generation, self._evict_seq, self._subjects.get(subject, (0, 0))[1])

    async def wait(self, generation, seconds):
        """Until the next ring for everyone or for this computer after `generation` (its `mark`), or `seconds`. True
        when rung."""
        subject = generation[0]
        if self.mark(subject) != generation:
            return True
        entry = (asyncio.get_running_loop(), asyncio.Event())
        with self._lock:
            self._waiters.add(entry)
            self._by_subject.setdefault(subject, set()).add(entry)
        try:
            if self.mark(subject) != generation:
                return True
            await asyncio.wait_for(entry[1].wait(), seconds)
            return True
        except asyncio.TimeoutError:
            return self.mark(subject) != generation
        finally:
            with self._lock:
                self._waiters.discard(entry)
                mine = self._by_subject.get(subject)
                if mine is not None:
                    mine.discard(entry)
                    if not mine:
                        del self._by_subject[subject]


def runner_bell(store):
    """The doorbell for `runner` rows only (RunnerDoorbell), so a runner's stream sleeps through every other change and
    every other computer's."""
    existing = getattr(store, "runner_bell", None)
    if existing is None:
        existing = store.runner_bell = RunnerDoorbell()
    return existing


# ---------------------------------------------------------------- what a viewer is sent


def prime_bot_rows(c, slugs):
    """Each of these bots' own row in the five tables a claim check reads (status, bot, back-off, budget, exit),
    one query per table (per 500 bots), so a loop over bots reads none of them again; spend limits are one read of
    every budget node (usage_limits.nodes). Outside a snapshot nothing is kept."""
    from .read_cache import cache, prime
    from . import browser_exit, holds

    if cache(c) is None:
        return
    for part in H.chunks(sorted({H.actor_id(s) for s in slugs if s})):
        marks = ",".join("?" * len(part))
        for table, column, statement in (
            ("bot_status", "bot", "SELECT * FROM bot_status WHERE bot=?"),
            ("bots", "id", "SELECT * FROM bots WHERE id=?"),
            ("bot_browser_exits", "bot", browser_exit.BOT_EXIT_SQL),
        ):
            found = {row[column]: row for row in c.execute(f"SELECT * FROM {table} WHERE {column} IN ({marks})", part)}
            prime(c, statement, {(s,): found.get(s) for s in part})
        holds.prime(c, holds.RUNAWAY, "bot", part)
        holds.prime(c, holds.QUARANTINE, "bot", part)
        holds.prime(c, holds.FAILING, "bot", part)


def prime_status_lines(c, slugs):
    """Read what status_line reads for each of these bots one table at a time (one query per 500 bots each), so a page
    of status lines makes a few dozen statements instead of seven or more per bot. Every statement holds the GIL for
    its turn, and on a busy server each costs milliseconds of waiting; outside a snapshot nothing is kept. A batch also
    selects the key it groups by, so each row is primed as its own statement answers it."""
    from .read_cache import cache, one_col, prime, prime_rows, projected
    from .execution import HELD_ATTEMPT_SQL, HELD_RUN_SQL, HELD_SQL, LAST_STOP, STOP_ATTEMPT_SQL, STOP_JOB_SQL

    if cache(c) is None:
        return
    prime_bot_rows(c, slugs)
    for part in H.chunks(sorted({H.actor_id(s) for s in slugs if s})):
        marks = ",".join("?" * len(part))
        keys = [LAST_STOP + s for s in part]
        found = {
            row["key"]: row
            for row in c.execute(f"SELECT value,key FROM registry_metadata WHERE key IN ({marks})", keys)
        }
        prime_rows(
            c,
            "SELECT value FROM registry_metadata WHERE key=?",
            {(k,): [one_col("value", found[k]["value"])] if k in found else [] for k in keys},
        )
        # The run each mark names, its job, and a crashed bot's newest held job and run (execution.last_stop).
        stops = {}
        for slug in part:
            mark = H._json(found[LAST_STOP + slug]["value"], {}) if LAST_STOP + slug in found else {}
            if isinstance(mark, dict) and isinstance(mark.get("attempt_id"), str) and mark["attempt_id"]:
                stops[slug] = mark["attempt_id"]
        runs = _rows_by_id(c, STOP_ATTEMPT_SQL, set(stops.values()))
        prime(c, STOP_ATTEMPT_SQL, {(aid,): runs.get(aid) for aid in stops.values()})
        job_ids = {row["job_id"] for row in runs.values() if row["job_id"]}
        jobs = _rows_by_id(c, STOP_JOB_SQL.replace("SELECT state", "SELECT state,id"), job_ids)
        prime(
            c, STOP_JOB_SQL, {(jid,): one_col("state", jobs[jid]["state"]) if jid in jobs else None for jid in job_ids}
        )
        newest, newest_of = {}, {}
        for row in c.execute(
            f"SELECT id,attempt_id,bot_id FROM jobs WHERE state='uncertain' AND bot_id IN ({marks}) "
            "ORDER BY created_at,rowid",
            part,
        ):
            newest[row["bot_id"]] = row  # the newest, as ORDER BY created DESC LIMIT 1 picks it
            newest_of[(row["bot_id"], row["attempt_id"])] = row
        job = ("id", "attempt_id")
        prime(c, HELD_SQL, {(s,): projected(newest[s], job) if s in newest else None for s in part})
        prime(c, HELD_RUN_SQL, {k: projected(newest_of[k], job) if k in newest_of else None for k in stops.items()})
        held = {row["attempt_id"] for row in (*newest.values(), *newest_of.values()) if row["attempt_id"]}
        found_runs = _rows_by_id(c, HELD_ATTEMPT_SQL.replace("SELECT state", "SELECT state,id"), held)
        run = ("state", "started_at", "finished_at")
        prime(
            c,
            HELD_ATTEMPT_SQL,
            {(aid,): projected(found_runs[aid], run) if aid in found_runs else None for aid in held},
        )


def _rows_by_id(c, statement, ids):
    """{id: row} for a one-row `... WHERE id=?` statement, read for all of `ids` together."""
    ids, out = sorted(ids), {}
    for part in H.chunks(ids):
        query = statement.replace("WHERE id=?", "WHERE id IN (" + ",".join("?" * len(part)) + ")")
        out.update((row["id"], row) for row in c.execute(query, part))
    return out


def status_line(c, who, slug, default=None, inputs=None, auth=None):
    """A bot's status as `GET /api/v2/status` lists it to `who`, or None before it has one.
    With `auth`, a person who manages a quarantined bot is also sent what was refused (`review`)."""
    from . import task_privacy as privacy
    from . import usage_limits

    row = H.status(c, slug)
    if not row:
        return None
    row = privacy.status(c, who, row, **(inputs or {}))
    row["bot_state"] = (H.bot(c, row["bot"]) or {}).get("state")
    # Why its last run ended without finishing, said plainly for its page header: never a bare "Crashed".
    from .execution import last_stop

    row["last_stop"] = last_stop(c, row["bot"], row)
    if row["bot_state"] == "quarantined":
        # Report cooldown timing and limit access to the underlying safety review.
        row["quarantine"] = H.quarantine_resumes(c, row["bot"])
        manages = auth is not None and (auth.operator(c, who, row["bot"]) or auth.bot_manager(c, who, row["bot"]))
        row["quarantine"]["why"] = H.quarantine_words(c, row["bot"], manages)
        row["quarantine"]["builder_notice"] = H.builder_notice(row["quarantine"])
        if manages and H.quarantine_is_escape(c, row["bot"]):
            review = dict(H.quarantine_review(c, row["bot"]) or {})
            task = H.task_untagged(c, review["task"]) if review.get("task") else None
            # The task is named only to someone who may read it; the refused words are theirs to review.
            review["task"] = (
                {"id": task["id"], "title": task["title"]} if task and privacy.task_readable(c, who, task) else None
            )
            row["quarantine"]["review"] = review
    from . import holds

    row = holds.overlay(c, usage_limits.overlay(c, row, usage_limits.company(c) if default is None else default))
    return credit_overlay(c, row)


CREDIT_FOCUS = "Its cloud machine is stopped: add credit to start it"


def credit_overlay(c, row):
    """A cloud-mode bot whose machine is stopped for credit (cloud_machines.out_of_credit) reads stopped, out of
    credit, not idle with its turns queued. A running turn, a quarantine and Tico's own stops keep theirs."""
    if not row or row.get("state") in ("running", "quarantined") or row.get("stopped"):
        return row
    from . import cloud_machines

    if not cloud_machines.out_of_credit(c, row["bot"]):
        return row
    return {**row, "state": "paused", "focus": CREDIT_FOCUS, "stopped": "out_of_credit"}


def _trashed_visible(c, auth, who, task_id):
    """A deleted task is reported gone only to someone who could have seen it."""
    try:
        row = c.execute(
            "SELECT owner, requester, private, readers, rows FROM task_trash WHERE task_id=? AND purged_at IS NULL",
            (task_id,),
        ).fetchone()
    except sqlite3.OperationalError:
        return False
    if not row:
        return False
    snap = H._json(row["rows"], {}) or {}
    tables = snap.get("rows") if isinstance(snap, dict) and isinstance(snap.get("rows"), dict) else snap
    saved = (tables.get("tasks") or [None])[0] if isinstance(tables, dict) else None
    task = (
        dict(saved)
        if isinstance(saved, dict)
        else {
            "id": task_id,
            "owner_id": row["owner"],
            "requester_id": row["requester"],
            "assignee_id": None,
            "private": row["private"],
            "readers": row["readers"],
        }
    )
    task.setdefault("id", task_id)
    task.setdefault("owner_id", row["owner"])
    task.setdefault("requester_id", row["requester"])
    task.setdefault("private", row["private"])
    task.setdefault("readers", row["readers"])
    try:
        auth.task_row(c, who, task, fresh=False, audit=False)
    except (Problem, KeyError, TypeError):
        return False
    return True


class _Viewer:
    """Per-read caches of what `who` may read, so one batch asks each question once."""

    def __init__(self, c, auth, who, mine=None, snapshot=None):
        from . import task_privacy as privacy

        self.snapshot = snapshot  # the round's _Snapshot: its stored rows are read once for every stream

        self.c, self.auth, self.who, self.privacy = c, auth, who, privacy
        # What this same identity's other streams of the round already worked out in this snapshot (_Snapshot.mine):
        # ten open apps of one person decide each thread, and build their Needs you, once a round, not ten times.
        self.mine = mine if mine is not None else {"threads": {}, "needs": {}}
        self._decided = self.mine["threads"]
        self.principal = privacy.actor(who)
        self._bots = None
        self._conversations = {}
        from . import threads

        self.reader = threads.Viewer(auth, who)
        self._unseen = None
        self._known = None

    def bots(self):
        if self._bots is None:
            self._bots = self.auth.bot_accesses(self.c, self.who)
        return self._bots

    def bot_readable(self, slug):
        return not slug or self.bots().get(slug, self.auth.FULL)["read"]

    def hidden_actor(self, actor, row=None):
        actor = str(actor or "")
        if actor.startswith("bot:"):
            return not self.bot_readable(actor[4:])
        if actor.startswith("human:") and actor[6:] in self.unseen_people():
            return not self._known_there(row)
        return False

    @property
    def known(self):
        """What a payload may say about people this reader may not see (backend/teammate_access.py `Known`)."""
        if self._known is None:
            from . import teammate_access

            self._known = teammate_access.Known(self.c, self.who, self.auth)
        return self._known

    def unseen_people(self):
        """The people this reader may not see (backend/teammate_access.py): their name leaves the stream too."""
        if self._unseen is None:
            from . import teammate_access

            self._unseen = teammate_access.unseen(self.c, self.who, self.auth)[0]
        return self._unseen

    def _known_there(self, row):
        """Whoever is in a conversation with the reader, or a party to a task with them, is known to them there."""
        if row is None:
            return False
        keys = row.keys()
        conversation = (
            self.conversation(row["conversation_id"]) if "conversation_id" in keys and row["conversation_id"] else None
        )
        if conversation and (
            self.who.actor in (conversation.get("participants") or []) or self.known.member(row["conversation_id"])
        ):
            return True
        if "topic" in keys and row["topic"] == "tasks" and row["subject_id"]:
            task = H.task_untagged(self.c, row["subject_id"])
            return bool(task) and self.who.actor in (task.get("owner_id"), task.get("requester_id"))
        return False

    def prime(self, cids):
        """Decide many threads at once (threads.readable_ids, C1's SSE rendering), and read the rows of those the viewer
        reads in one query: Auth.conversation would decide each again, through the same C1."""
        from . import threads

        wanted = [cid for cid in dict.fromkeys(cids) if cid and cid not in self._conversations]
        if not wanted:
            return
        self.auth.domain(self.who)
        unknown = [cid for cid in wanted if cid not in self._decided]
        if unknown:
            found = threads.readable_ids(self.c, self.reader, unknown)
            self._decided.update((cid, cid in found) for cid in unknown)
        readable = {cid for cid in wanted if self._decided[cid]}
        H.prime_conversations(self.c, readable)
        chain_entries = []
        for cid in wanted:
            row = H.conversation(self.c, cid) if cid in readable else None
            self._conversations[cid] = row
            if row is not None and self.who.direct_human:
                if threads.chain_only(self.c, self.reader, row):
                    root = threads.root_of(self.c, row) or row
                    chain_entries.append(("thread:" + cid, root.get("owner_id")))
                    if threads.audience_of(root) == "task":
                        tid = row.get("task_id") or root.get("task_id")
                        if tid:
                            trow = H.task_untagged(self.c, tid)
                            if trow:
                                chain_entries.append(("task:" + tid, trow.get("owner_id") or trow.get("requester_id")))
        if chain_entries:
            from . import visibility

            visibility.record_chain_reads(
                getattr(self.auth, "store", None),
                self.c,
                visibility.viewer_for(self.c, self.auth, self.who),
                chain_entries,
            )

    def conversation(self, cid):
        if cid not in self._conversations:
            try:
                self._conversations[cid] = self.auth.conversation(self.c, self.who, cid)
            except Problem:
                self._conversations[cid] = None
        return self._conversations[cid]


# The changes that move what a brief row leaves out (task_list_routes.task_views: relations, roles, parts, attachments,
# cover, filer, routine_id): their task is sent whole, so no client reads it again for them. Every other change, nearly
# all of them, sends the brief row.
WHOLE_TASK_KINDS = frozenset({"insert", "relation", "roles", "files", "routine", "filed"})


def _tasks(view, rows, task_views, tasks=(), parties=()):
    from . import channel_hooks, files, task_reads

    c, who = view.c, view.who
    rows, meeting_links = channel_hooks.calls().meeting_task_events(c, who, rows)
    refs = {row["ref"] for row in rows if row["kind"] == "files" and row["ref"]}
    if refs:
        pages = files.page_rows(c, refs)
        files.prime_visible(c, list(pages.values()))
        cache = {}
        visible_files = {ref for ref, page in pages.items() if files.file_visible(c, view.auth, who, page, cache)}
        rows = [row for row in rows if row["kind"] != "files" or not row["ref"] or row["ref"] in visible_files]
    # A change to more tasks than one event each is worth (FAN_CAP): one `bulk` event, read lists in full.
    bulk = [row for row in rows if row["kind"] == "bulk"]
    out = [(bulk[-1], {"bulk": True})] if bulk else []
    last, kinds, before, first_was = {}, {}, {}, {}
    for row in rows:
        if row["kind"] != "bulk":
            last[row["subject_id"]] = row
            kinds.setdefault(row["subject_id"], set()).add(row["kind"])
            # The batch's first snapshot of the task is the state the reader last had; later ones are intermediate states
            # (one write may move a ticket twice), which no reader saw.
            was = H._json(row["ref"], None) if row["kind"] in ("update", "delete") else None
            if isinstance(was, list) and len(was) >= 3:
                first_was.setdefault(row["subject_id"], (row["ref"], was))
    for subject, (ref, _) in first_was.items():
        before[subject] = [ref]
    ids = list(last)
    if not ids:
        return out
    # A gone event needs to distinguish a deleted task from one this viewer cannot see. Read that
    # neutral set with its parties once for the round, before rendering checks the tasks' dependencies.
    current = view.privacy._task_rows(c, {tid for tid in ids if tid is not None}, prefetch=True)
    present = {tid for tid, row in current.items() if row is not None}
    # The viewer's own bot access, read once for the whole read (task_sql would read it again): the same answer.
    unreadable = {slug for slug, level in view.bots().items() if not level["read"]} if who.role == "human" else None
    visible_sql = view.auth.task_sql(c, who, unreadable=unreadable)
    marks = ",".join("?" * len(ids))
    found = H._rows(c.execute(f"SELECT * FROM tasks WHERE id IN ({marks}) AND ({visible_sql})", ids))
    if tasks or parties:
        # Before each task is built for the viewer: the parties it has now, or had before a change in this batch moved
        # it (`ref`, on that change's row, which a later row of the same task may follow).
        had = {}
        for row in rows:
            was = H._json(row["ref"], None) if row["kind"] != "bulk" and row["ref"] else None
            if isinstance(was, list):
                # Owner, requester and (index 6, on snapshots that carry it) assignee.
                had.setdefault(row["subject_id"], set()).update(was[:2] + was[6:7])

        def wanted(task_id, task):
            return (
                task_id in tasks
                or bool(parties)
                and any(
                    actor in parties
                    for actor in (
                        *had.get(task_id, ()),
                        *((task["owner_id"], task["requester_id"], task["assignee_id"]) if task else ()),
                    )
                )
            )

        by_id = {task["id"]: task for task in found}
        last = {task_id: row for task_id, row in last.items() if wanted(task_id, by_id.get(task_id))}
        found = [task for task in found if task["id"] in last]
    if getattr(task_views, "_supports_brief", False):
        whole = [task for task in found if not WHOLE_TASK_KINDS.isdisjoint(kinds[task["id"]])]
        slim = [task for task in found if WHOLE_TASK_KINDS.isdisjoint(kinds[task["id"]])]
        rendered = task_views(whole, c, who, visible_sql, brief=False) if whole else []
        for row in task_views(slim, c, who, visible_sql, brief=True) if slim else []:
            # A pull request's checks or merge is a `link` change: its state goes with the links it is read from, so a
            # held row never keeps the old one. A link to a page the reader may not open is a placeholder with no kind.
            row["pr_state"] = H.pr_state([link for link in row["links"] if "kind" in link])
            rendered.append(row)
    else:
        rendered = task_views(found, c, who, visible_sql)
    views = {item["id"]: item for item in rendered}
    if who.direct_human and found:
        from . import visibility

        chain_tasks = [
            ("task:" + task["id"], task.get("owner_id") or task.get("requester_id"))
            for task in found
            if visibility.task_chain_only(c, view.auth, who, task)
        ]
        if chain_tasks:
            visibility.record_chain_reads(
                getattr(view.auth, "store", None), c, visibility.viewer_for(c, view.auth, who), chain_tasks
            )
    visible = {task["id"] for task in found}
    for task_id, row in last.items():
        entry = {"id": task_id, "kind": row["kind"], "kinds": sorted(kinds[task_id])}
        if task_id in views:
            entry["task"] = views[task_id]
            was = _was(view, visible_sql, task_id, first_was.get(task_id))
            if was:
                entry["was"] = was
            if task_id in meeting_links:
                entry["meeting_links"] = list(meeting_links[task_id].values())
        elif task_id not in present and _trashed_visible(c, view.auth, who, task_id):
            entry["gone"] = True
        # A row the viewer could open before this change (public, or private with them a party or a reader) and cannot
        # now is removed: its id alone, so the row they hold leaves. One they could never open stays silent. A task the
        # viewer can read now is never gone, whatever it was before.
        elif task_id not in visible and any(
            task_reads._could_read(c, visible_sql, task_id, ref) for ref in before.get(task_id, ())
        ):
            entry["gone"] = True
        else:
            continue
        if entry.get("gone"):
            ordinary = [r for r in rows if r["subject_id"] == task_id and r["kind"] != "meetings"]
            if not ordinary:
                continue
            row = ordinary[-1]
            entry.update(kind=row["kind"], kinds=sorted({r["kind"] for r in ordinary}))
        out.append((row, entry))
    return out


def _was(view, visible_sql, task_id, first):
    """The task's owner, requester, assignee, status and pipeline before this batch's first change of them, for a
    reader who could open it then (and can now: only called for a task they read). An actor the reader may not see is
    None. None when nothing moved. The pipeline lets a client holding another pipeline's counts skip a move that never
    touched it."""
    from . import task_reads

    if not first:
        return None
    ref, was = first
    if len(was) < 6 or not task_reads._could_read(view.c, visible_sql, task_id, ref):
        return None
    owner = was[0]
    requester = was[1]
    assignee = was[6] if len(was) > 6 else None
    return {
        "owner": None if owner and view.hidden_actor(owner) else owner,
        "requester": None if requester and view.hidden_actor(requester) else requester,
        "assignee": None if assignee and view.hidden_actor(assignee) else assignee,
        "status": was[5],
        "pipeline": was[4],
    }


class Hydrated:
    """Messages as an event shows them, read once per change for every stream of a store (`hydrated`). Each viewer still
    decides what it reads on its own (`_messages`); only the stored row is shared, never a permission result.

    An entry is keyed by its change row (message id, change seq) and holds the message as some read at or after that
    change saw it: what that stream would have sent had it read then. Every write that changes what a message event
    shows logs a newer change row, so a later state is read again under its own key. Readers must not change an
    entry: `_messages` builds each event from copies."""

    SIZE = 4096  # entries kept: several polls' worth of a busy team's messages
    # Bytes kept in each of the two maps, as weighed below: a few long messages must not hold what 4096 short ones do.
    BYTES = 32 * 1024 * 1024
    ENTRY_BYTES = 256  # what one entry costs besides its text: its key, dict and tuple

    def __init__(self):
        self._lock = threading.Lock()
        self._entries, self._entry_bytes = {}, {}
        self._events, self._event_bytes = {}, {}
        self._held = {"entries": 0, "events": 0}

    def _keep(self, name, kept, weights, key, value, weight):
        """Put one under the lock, then drop the oldest while the map is past SIZE or BYTES."""
        self._held[name] += weight - weights.get(key, 0)
        kept[key], weights[key] = value, weight
        while len(kept) > self.SIZE or self._held[name] > self.BYTES:
            oldest = next(iter(kept))
            del kept[oldest]
            self._held[name] -= weights.pop(oldest)

    def event(self, key, build):
        """The event `key` names (_SameForAll), built once. Readers must not change it."""
        found = self._events.get(key)
        if found is None:
            found = build()
            # Its fields and its encoded text each hold the message's.
            weight = self.ENTRY_BYTES + 2 * len(getattr(found, "encoded", "") or "")
            with self._lock:
                self._keep("events", self._events, self._event_bytes, key, found, weight)
        return found

    def get(self, keys):
        with self._lock:
            return {key: self._entries[key] for key in keys if key in self._entries}

    def put(self, found):
        with self._lock:
            for key, value in found.items():
                self._keep("entries", self._entries, self._entry_bytes, key, value, self._weigh(value))

    def _weigh(self, value):
        """A stored row's text, and its refs once more for their parsed copy."""
        if value is None:
            return self.ENTRY_BYTES
        message = value[0]
        text = sum(len(v) for v in message.values() if isinstance(v, str))
        return self.ENTRY_BYTES + text + len(message.get("refs") or "")


def hydrated(store):
    """The store's shared message reads (one per Store, so per database)."""
    existing = getattr(store, "hydrated_messages", None)
    if existing is None:
        existing = store.hydrated_messages = Hydrated()
    return existing


def _served(message):
    """A message row as the stream sends it: without its wake key, the server's, which may name a task the reader may
    not open (task_wakes: `<task>:<visit>:unblocked:<other task>`)."""
    return {key: value for key, value in message.items() if key != "wake_key"}


def _stored_messages(c, rows, shared=None):
    """{message id: (row as a dict, refs) or None} for these `messages` change rows: from `shared` where another stream
    read the same change, the rest in one query per 500."""
    keys = {(row["subject_id"], row["seq"]) for row in rows}
    found = shared.get(keys) if shared is not None else {}
    missing = sorted({subject for subject, seq in keys if (subject, seq) not in found})
    read = {}
    for part in H.chunks(missing):
        for message in c.execute("SELECT * FROM messages WHERE id IN (%s)" % ",".join("?" * len(part)), part):
            message = dict(message)
            refs = H._json(message["refs"], {}) or {}
            read[message["id"]] = (message, refs)
    # A hydrated change may predate this snapshot. Only this snapshot's SELECT can seed the raw
    # message lookups. A later viewer in this round already has both lookups, including deletions.
    if missing:
        H._prime_message_lookups(c, missing, {mid: pair[0] for mid, pair in read.items()})
    # Ordinary live messages need no stored-row lookup after the thread and legacy history checks.
    recheck = [
        mid
        for (mid, _), pair in found.items()
        if pair is None or pair[0].get("restricted") != 0 or pair[0].get("deleted_at")
    ]
    if recheck:
        H.prime_messages(c, recheck)
    fresh = {(subject, seq): read.get(subject) for subject, seq in keys if (subject, seq) not in found}
    if shared is not None and fresh:
        shared.put(fresh)
    found.update(fresh)
    return {subject: found[(subject, seq)] for subject, seq in keys}


class _SameForAll:
    """A readable message's event, which reads the same for everyone it may be sent to: this viewer has been decided
    (`_messages`), so what is shared is the text, keyed by all that it holds. A message with a file is not one of
    these: its visuals carry each reader's own address. Nor is one naming someone this reader may not see."""

    __slots__ = ("cid", "place", "message", "refs")

    def __init__(self, cid, place, message, refs):
        self.cid, self.place, self.message, self.refs = cid, place, message, refs

    def build(self, row, actor):
        return _event(
            row,
            actor,
            {
                "id": self.message["id"],
                "conversation_id": self.cid,
                **self.place,
                "message": {
                    **_served(self.message),
                    "refs": self.refs,
                    "thread_id": self.cid,
                    "root_id": self.place["root_id"],
                },
            },
        )

    def event(self, row, actor, shared):
        if shared is None:
            return self.build(row, actor)
        return shared.event(
            (row["seq"], row["created_at"], self.message["id"], self.cid, self.place["root_id"], actor),
            lambda: self.build(row, actor),
        )


def _event(row, actor, entry):
    data = _Data({"seq": row["seq"], "actor": actor, "at": row["created_at"], **entry})
    data.encoded = encode(data)
    return data


def _answers_run_notice(c, message):
    """Whether a message replies to Tico's notice to a bot (H.run_notice), which no person's timeline holds."""
    target = H.message(c, message["in_reply_to"], include_deleted=True) if message.get("in_reply_to") else None
    return bool(target) and H.run_notice(target.get("sender_id"), target.get("recipient_id"))


def _messages(view, rows, shared=None):
    c, privacy = view.c, view.privacy
    last = {}
    for row in rows:
        last[(row["kind"] == "goal", row["subject_id"])] = row
    out = []
    view.prime(row["conversation_id"] for row in last.values())
    from . import threads

    stored = _stored_messages(
        c,
        [
            row
            for (goal, _), row in last.items()
            if not goal and row["conversation_id"] and view.conversation(row["conversation_id"])
        ],
        shared,
    )
    from . import approval_asks

    # What a reply to a Human approval counted as, live as on a read: only for messages this viewer may be sent, the
    # stored rows read once a snapshot, and `can_undo` this viewer's own.
    readable = [subject for subject, found in stored.items() if found is not None]
    approvals = (
        view.snapshot.approval_rows(readable) if view.snapshot is not None else approval_asks.judged(c, readable)
    )
    for (goal, subject), row in last.items():
        cid = row["conversation_id"]
        conversation = view.conversation(cid) if cid else None
        if not conversation:
            continue
        if goal:
            found = c.execute("SELECT * FROM chat_goals WHERE id=?", (subject,)).fetchone()
            if found and privacy.content_readable(c, view.principal, dict(found)) and view.bot_readable(found["bot"]):
                out.append((row, {"conversation_id": cid, "goal_id": subject, "goal": dict(found)}))
            continue
        found = stored.get(subject)
        if found is None:
            continue
        message, refs = found
        if message["conversation_id"] != cid:
            continue
        if isinstance(refs, dict) and refs.get("carries"):
            continue  # a carrier starts a bot's run; no thread shows it (threads._carrier)
        if message.get("seq") is None and not H.is_bot(view.who.actor):
            continue  # Tico's notice to a bot (H.run_notice) is the bot's run input: no person's chat shows it
        place = {
            "thread_id": cid,
            "root_id": conversation.get("root_id") or cid,
            "message_seq": message.get("seq"),
            "revision": message.get("revision") or 0,
        }
        if threads.message_readable(c, view.reader, message, thread_checked=True):
            shown = view.known.message(message)
            # Shared text only when this reader sees the message as all its readers do, `source` included.
            whole = view.known.whole(message) if "sender_id" in message else message
            if _answers_run_notice(c, message):
                # A reply to Tico's notice to a bot quotes nothing (threads.reply_quotes), live as on a re-read.
                shown, whole = {**shown, "reply_to": None}, {**whole, "reply_to": None}
            from .files import readable_page_refs

            original_refs = refs
            refs = readable_page_refs(c, view.auth, view.who, refs)
            approval = approval_asks.view_for(approvals[subject], view.who.actor) if subject in approvals else None
            if (
                shown != whole
                or refs != original_refs
                or (isinstance(refs, dict) and refs.get("attachments"))
                or approval
            ):
                out.append(
                    (
                        row,
                        {
                            "id": subject,
                            "conversation_id": cid,
                            **place,
                            "message": {
                                **_served(shown),
                                "refs": refs,
                                "thread_id": cid,
                                "root_id": place["root_id"],
                                **({"approval": approval} if approval else {}),
                            },
                        },
                    )
                )
            else:
                out.append((row, _SameForAll(cid, place, whole, refs)))
        elif message.get("deleted_at") and _deleted_shown(view, message):
            out.append((row, {"id": subject, "conversation_id": cid, **place, "deleted": True}))
    return out


def _viewed_roots(c, threads_scope):
    """The roots of the threads a stream follows (`thread=`): the ones whose bots' status rows it is on screen for."""
    roots = set()
    for part in H.chunks(sorted(set(threads_scope))):
        roots.update(
            root
            for (root,) in c.execute(
                "SELECT COALESCE(root_id,id) FROM conversations WHERE id IN (%s)" % ",".join("?" * len(part)), part
            )
        )
    return roots


def _capped_counts(c, root_ids):
    """{root id: count of capped deliveries} for these thread roots, batched."""
    out = {}
    for part in H.chunks(list(dict.fromkeys(str(tid) for tid in root_ids if tid))):
        found = dict.fromkeys(part, 0)
        found.update(
            (str(r[0]), int(r[1]))
            for r in c.execute(
                "SELECT root_id, COUNT(*) FROM message_deliveries WHERE root_id IN (%s) "
                "AND state='capped' GROUP BY root_id" % ",".join("?" * len(part)),
                part,
            )
        )
        out.update(found)
    return out


def _latest_job_rows(c, message_ids):
    """{message id: newest jobs row (id, message_id, state, attempt_id)} for messages that still exist, batched."""
    out = {}
    for part in H.chunks(list(dict.fromkeys(str(mid) for mid in message_ids if mid))):
        found = dict.fromkeys(part)
        for row in c.execute(
            "SELECT j.id, j.message_id, j.state, j.attempt_id FROM jobs j "
            "JOIN messages m ON m.id=j.message_id "
            "WHERE j.message_id IN (%s) ORDER BY j.created_at DESC" % ",".join("?" * len(part)),
            part,
        ):
            mid = str(row["message_id"])
            if found.get(mid) is None:
                found[mid] = row
        out.update(found)
    return out


def _attempt_rows(c, attempt_ids):
    """{attempt id: attempts row (id, state, job_id, started_at)}, batched."""
    out = {}
    for part in H.chunks(list(dict.fromkeys(str(aid) for aid in attempt_ids if aid))):
        found = dict.fromkeys(part)
        found.update(
            (str(r["id"]), r)
            for r in c.execute(
                "SELECT id, state, job_id, started_at FROM attempts WHERE id IN (%s)" % ",".join("?" * len(part)),
                part,
            )
        )
        out.update(found)
    return out


def _threads(view, rows, threads_scope=()):
    """The `threads` topic (contract §9): one event per thread and kind, as it stands now. A `read` row goes only to
    the reader it names; a thread the viewer cannot read sends nothing, and an `activity` row only for a message the
    viewer reads. A call's `call.*` rows go to the people who may read the call's thread. A `bot_status` row carries
    its root's `bots` only to a stream following a thread under that root: only the open thread shows them."""
    from . import channel_hooks, threads

    out, last, activity, viewed = [], {}, {}, None
    for row in rows:
        if str(row["kind"]).startswith("call."):
            # Tico Meet call changes (backend/modules/channels/calls/calls.py): the call's thread decides who hears each one, and each is sent once.
            if row["conversation_id"] and channel_hooks.calls().call_readable(
                view.c, view.who.actor, row["conversation_id"]
            ):
                out.append(
                    (row, {"kind": row["kind"], "call_id": row["subject_id"], "thread_id": row["conversation_id"]})
                )
            continue
        if row["kind"] in ("read", "attention") and row["ref"] != view.who.actor:
            continue
        if row["kind"] == "pinned" and row["ref"] and row["ref"] != view.who.actor:
            continue  # one reader's own pin; a pin for everyone has no `ref`
        # Reactions are per message: one event for each message whose reactions moved.
        last[(row["subject_id"], row["kind"], row["ref"] if row["kind"] in ("reactions", "routed") else None)] = row
        if row["kind"] == "activity" and row["ref"]:
            # Every message one thread's activity rows name, in order: the event stands for all of them.
            activity.setdefault(row["subject_id"], {})[row["ref"]] = None
    view.prime(subject for subject, _, _ in last)
    H.prime_messages(
        view.c,
        [
            *(ref for refs in activity.values() for ref in refs),
            *(ref for (_, kind, ref) in last if kind in ("reactions", "routed") and ref),
        ],
    )
    read_tids = [tid for (tid, kind, _) in last if kind == "read"]
    read_marks = {}
    for part in H.chunks(list(dict.fromkeys(read_tids))):
        read_marks.update(
            (r[0], r[1])
            for r in view.c.execute(
                "SELECT thread_id, last_read_seq FROM thread_followers WHERE actor=? AND thread_id IN (%s)"
                % ",".join("?" * len(part)),
                (view.who.actor, *part),
            )
        )
    pinned_tids = [tid for (tid, kind, _) in last if kind == "pinned"]
    pin_marks = threads.pin_rows(view.c, view.who.actor, pinned_tids) if pinned_tids else {}
    reaction_refs = [ref for (_, kind, ref) in last if kind == "reactions" and ref]
    reactions_by_msg = threads.reactions(view.c, reaction_refs) if reaction_refs else {}
    routed_refs = [ref for (_, kind, ref) in last if kind == "routed" and ref]
    routed_by_msg = threads.routed(view.c, routed_refs) if routed_refs else {}
    capped_tids = [tid for (tid, kind, _) in last if kind == "capped"]
    if not capped_tids:
        capped_by_root = {}
    elif view.snapshot is not None:
        capped_by_root = view.snapshot.capped_counts(capped_tids)
    else:
        capped_by_root = _capped_counts(view.c, capped_tids)
    # The threads whose members lost the viewer: once they can no longer read one, its id alone, so its row leaves.
    dropped = {row["subject_id"] for row in rows if row["kind"] == "members" and row["ref"] == view.who.actor}
    # Should-fix 2: `tainted` eviction rows name ONLY the actors who held chain/Owner/Admin authority AT TAINT TIME,
    # so anyone promoted to manager AFTER taint never receives the thread ID on SSE replay.
    tainted_revoked = {row["subject_id"] for row in rows if row["kind"] == "tainted" and row["ref"] == view.who.actor}
    for (tid, kind, ref), row in last.items():
        if not view.conversation(tid):
            if kind == "members" and tid in dropped:
                out.append((row, {"thread_id": tid, "kind": "members", "gone": True}))
            elif kind == "tainted" and tid in tainted_revoked and view.who.direct_human:
                out.append((row, {"thread_id": tid, "kind": "tainted", "gone": True}))
            continue
        found = threads.thread_row(view.c, tid)
        if found is None:
            continue
        entry = {"thread_id": tid, "root_id": found.get("root_id") or tid, "kind": kind}
        if kind == "read":
            entry["read"] = {"last_read_seq": read_marks.get(tid, 0)}
        elif kind == "reactions":
            message = H.message(view.c, ref) if ref else None
            if not message or not threads.message_readable(view.c, view.reader, message, thread_checked=True):
                continue
            entry["message_id"] = ref
            entry["reactions"] = view.known.reactions(reactions_by_msg.get(ref, []), tid)
        elif kind == "activity":
            # The newest message the viewer reads names the event; `unread_count` is how many of them are unread for
            # the viewer (one check each), so a list adds that many without a re-read.
            shown = [ref for ref in (activity.get(tid) or {row["ref"]: None}) if _activity_shown(view, found, ref)]
            if not shown:
                continue
            entry["counters"] = {
                "last_seq": found.get("last_seq") or 0,
                "last_unread_seq": found.get("last_unread_seq") or 0,
            }
            entry["message_id"] = shown[-1]
            count = _activity_unread(view, tid, shown)
            entry.update(unread=count > 0, unread_count=count)
            # Enough of the thread for a list that does not hold its row to add one: title, audience, who a DM is with.
            brief = threads.brief(view.c, view.reader, found)
            if brief:
                entry["thread"] = brief
        elif kind == "counters":
            entry["counters"] = {
                "last_seq": found.get("last_seq") or 0,
                "last_unread_seq": found.get("last_unread_seq") or 0,
            }
        elif kind == "pinned":
            own = pin_marks.get(tid)
            entry.update(
                actor=view.who.actor,
                pinned_for_everyone=bool(found.get("pinned_for_everyone_at")),
                pinned=threads.pinned(found.get("pinned_for_everyone_at"), own),
            )
        elif kind == "attention":
            pass  # the reader's needs-you set moved: the client re-reads it, nothing else is sent
        elif kind == "bot_status":
            # The root's status rows as this reader reads them (backend/thread_bot_status.py), read for this one root;
            # nothing to one who reads only a migrated Home's old history.
            from . import thread_bot_status

            root = (
                found
                if not found.get("root_id") or found["root_id"] == tid
                else threads.thread_row(view.c, found["root_id"])
            )
            if root is None or threads.legacy_reader_only(view.c, view.reader, root):
                continue
            entry["thread_id"] = entry["root_id"]
            if viewed is None:
                viewed = _viewed_roots(view.c, threads_scope) if threads_scope else set()
            if entry["root_id"] in viewed:
                entry["version"] = thread_bot_status.version(view.c, found)
                entry["bots"] = thread_bot_status.status(view.c, view.reader, found)
                entry["left_running"] = thread_bot_status.left_running(view.c, view.reader, found)
        elif kind == "routed":
            message = H.message(view.c, ref) if ref else None
            if not message or not threads.message_readable(view.c, view.reader, message, thread_checked=True):
                continue
            entry["message_id"] = ref
            entry["routed"] = routed_by_msg.get(ref)
        elif kind == "capped":
            entry["capped"] = capped_by_root.get(str(tid), 0)
        else:
            entry["thread"] = threads.view(view.c, view.reader, found)
        out.append((row, entry))
    return out


def _activity_unread(view, thread_id, message_ids):
    """How many of the messages an `activity` event stands for are unread for this viewer (threads.unread_message_sql:
    a person's message not their own, or a delivery to them that counts, past their mark), so a list bumps its row
    without a re-read. One indexed read of those messages and the viewer's follower row."""
    from . import threads

    reader = view.reader
    actor = view.who.actor
    floor = threads._backfill_floor(view.c, reader) if isinstance(reader, threads.Viewer) else 0
    count = 0
    for part in H.chunks(list(dict.fromkeys(message_ids))):
        count += view.c.execute(
            "SELECT COUNT(*) FROM messages m LEFT JOIN thread_followers f ON f.thread_id=m.conversation_id AND f.actor=? "
            f"WHERE m.id IN ({','.join('?' * len(part))}) AND m.conversation_id=? "
            f"AND m.seq>MAX(COALESCE(f.last_read_seq,0),{int(floor or 0)}) AND {threads.unread_message_sql()}",
            (actor, *part, thread_id, actor, actor),
        ).fetchone()[0]
    return count


def _activity_shown(view, thread, message_id):
    """Whether a message's change may move this viewer's row of its thread: they read the message, or read it before it
    was deleted. Someone who opens a migrated Home only for its old history sees nothing new (threads.sidebar)."""
    from . import threads

    message = H.message(view.c, message_id, include_deleted=True) if message_id else None
    if not message or threads.legacy_reader_only(view.c, view.reader, thread):
        return False
    if message.get("seq") is None and not H.is_bot(view.who.actor):
        return False  # Tico's notice to a bot is its run's input: it moves no person's row
    if message.get("deleted_at"):
        return _deleted_shown(view, message)
    return threads.message_readable(view.c, view.reader, message, thread_checked=True)


def _deleted_shown(view, message):
    """A deleted message's tombstone goes to whoever read it before it went: past a migrated Home's history gate
    (threads.legacy_hidden), by its sources and tasks."""
    from . import threads

    return not threads.legacy_hidden(view.c, view.reader, message) and _readable_before_deletion(view, dict(message))


def _readable_before_deletion(view, message):
    from .live_privacy import sources

    try:
        return sources(view.c).message_readable(view.principal, message) and view.privacy.readable(
            view.c, view.principal, view.privacy.message_tasks(view.c, message)
        )
    except Problem:
        return False


# A compact run step (`output=compact`, what the web app asks for): which step moved, never its contents. Its screens only
# note that a run moved and read their own summaries; the whole step stays stored and is read on demand
# (GET /api/v2/runs/{run_id}/steps/{seq}, `run_step`), under the same checks as the stream.
COMPACT_STEP = ("id", "attempt_id", "seq", "kind", "created_at")


def _decoded_step(event, shared):
    """Decode the intact stored payload once for priming, privacy checks and delivery."""
    key = str(event["id"])
    if key not in shared:
        value = H._json(event["payload"], None)
        shared[key] = dict(event) | {"payload": value} if isinstance(value, (dict, list)) else None
    return shared[key]


def _step_readable(view, event, decoded_steps=None):
    """Return the decoded step for delivery only when this reader may read its content."""
    if decoded_steps is None:
        decoded_steps = view.snapshot.decoded if view.snapshot is not None else {}
    decoded = _decoded_step(event, decoded_steps)
    if not view.privacy.content_readable(view.c, view.principal, event, decoded):
        return None
    return (decoded,)


def _reply_held(view, bot, event, watched):
    """Whether run step `event` is a reply's words (a delta or a message) of a bot org rules apply to: not live, it shows
    once checked and delivered. `watched` keeps each bot's answer for the read."""
    if event["kind"] not in ("delta", "message"):
        return False
    if bot not in watched:
        from .org_rule_check import watched as rules_watch

        watched[bot] = rules_watch(view.c, bot)
    return bool(watched[bot])


def _step_shown(view, bot, event, watched):
    """Run step `event` of `bot`'s run, which this reader may read, as `_step_output` takes it (`_step_readable`), or None
    when the reader may not be sent it: its content is not theirs to read, or it is a reply an org rule holds."""
    shown = _step_readable(view, event)
    if shown is None or _reply_held(view, bot, event, watched):
        return None
    return shown


def _held_signal(event):
    """A held reply step (`_reply_held`) on the `runs` stream: only that the reply is being written and checked, so a
    chat says so rather than looking stuck. Never its words or its size."""
    return {**{key: event[key] for key in COMPACT_STEP}, "compact": True, "held": True}


def _live_text(event, shown):
    """Whether a run step is the reply's own words as they are written (a text delta, an assistant message): a compact
    stream still sends it whole, so a chat on screen draws the reply as it comes (thread-view.ts). A model's thinking
    stays compact."""
    if event["kind"] == "message":
        return True
    payload = (shown[0] or {}).get("payload")
    return event["kind"] == "delta" and isinstance(payload, dict) and payload.get("delta_kind") != "thought"


def _tool_label(event, shown):
    """A tool call's label as the live reply shows it (turns.tool_label: a few plain words, never its arguments or
    output), for a call opening at the top of the turn (any status that does not end it); None for any other step, any
    other update of a call (ended or a bare update, backgrounded, declined, interrupted) or a subagent's own."""
    from .turns import TOOL_BACKGROUNDED, TOOL_ENDED, tool_label

    payload = (shown[0] or {}).get("payload") if event["kind"] == "tool" else None
    if not isinstance(payload, dict) or payload.get("parent_id"):
        return None
    status = str(payload.get("status") or payload.get("state") or payload.get("phase") or "").lower()
    # Any status that does not end the call opens it, as the thread's bot status reads it (thread_bot_status
    # _last_piece); the same call's later updates (backgrounded, declined, interrupted) say nothing new.
    if status in TOOL_ENDED or status in TOOL_FAIL_STATUS or status == TOOL_BACKGROUNDED:
        return None
    return tool_label(payload)


# Terminal non-success tool statuses carried on compact signals (never arbitrary text from untrusted payloads).
TOOL_FAIL_STATUS = frozenset({"failed", "error", "cancelled", "canceled", "declined", "interrupted"})


def _tool_status(event, shown):
    """A failed or interrupted tool step's status on a compact signal, from a fixed allowlist; None otherwise, and for a
    subagent's own call (it carries no label, so a reader would pin its failure on the turn's last step)."""
    payload = (shown[0] or {}).get("payload") if event["kind"] == "tool" else None
    if not isinstance(payload, dict) or payload.get("parent_id"):
        return None
    status = str(payload.get("status") or payload.get("state") or payload.get("phase") or "").lower()
    return status if status in TOOL_FAIL_STATUS else None


def _step_output(event, compact, shown, sizes=None):
    """A run step as a `runs` event's `output`: the whole stored step, or its compact signal (still truthy). `shown` is
    what `_step_shown` gave for it; `sizes` the round's stored sizes (_within_budget), so a compact step's byte count
    is not encoded again for every stream it goes to."""
    if compact and not _live_text(event, shown):
        return _step_signal(event, shown, (sizes or {}).get(str(event["id"])))
    (decoded,) = shown
    event = dict(event)
    stored = event.pop("payload")
    event["payload"] = decoded["payload"] if decoded is not None else H._json(stored, {})
    return event


def _step_signal(event, shown, size=None):
    """A run step's compact signal: which step, its kind and stored size, a starting tool call's label, and a failed or
    interrupted tool call's status."""
    step = {
        **{key: event[key] for key in COMPACT_STEP},
        "bytes": size if size is not None else len((event["payload"] or "").encode()),
        "compact": True,
    }
    label = _tool_label(event, shown)
    if label:
        step["label"] = label  # what the live reply says it is doing ("Filing a task"), not "Working"
    status = _tool_status(event, shown)
    if status:
        step["status"] = status
    return step


def _runs(view, rows, compact=False):
    c, privacy = view.c, view.privacy
    # Each output step is its own event; a run's state is sent once per read, as it stands now.
    picked, states = [], {}
    for row in rows:
        if row["kind"] == "output":
            picked.append(row)
        else:
            key = (row["kind"], row["subject_id"] or row["ref"])
            if key in states:
                picked.remove(states[key])
            states[key] = row
            picked.append(row)
    readable, watched = {}, {}
    out = []
    refs = [row["ref"] for row in picked if row["kind"] == "output"]
    if not refs:
        outputs = {}
    elif view.snapshot is not None:
        outputs = view.snapshot.step_rows(refs)
    else:
        outputs = {
            str(e["id"]): e
            for e in c.execute("SELECT * FROM attempt_events WHERE id IN (" + ",".join("?" * len(refs)) + ")", refs)
        }
    decoded_steps = view.snapshot.decoded if view.snapshot is not None else {}
    if outputs:
        privacy.prime_references(
            c, [_decoded_step(event, decoded_steps) for event in outputs.values() if event is not None]
        )
    job_refs = [row["ref"] for row in picked if row["kind"] == "job" and row["ref"]]
    if not job_refs:
        jobs = {}
    elif view.snapshot is not None:
        jobs = view.snapshot.latest_job_rows(job_refs)
    else:
        jobs = _latest_job_rows(c, job_refs)
    if jobs:
        H.prime_messages(c, [job["message_id"] for job in jobs.values() if job is not None])
    attempt_ids = [row["subject_id"] for row in picked if row["kind"] not in ("output", "job") and row["subject_id"]]
    if not attempt_ids:
        attempts = {}
    elif view.snapshot is not None:
        attempts = view.snapshot.attempt_rows(attempt_ids)
    else:
        attempts = _attempt_rows(c, attempt_ids)
    for row in picked:
        cid, bot, aid = row["conversation_id"], row["bot"], row["subject_id"]
        if cid and not view.conversation(cid):
            continue
        # A run's output is its bot's activity (Read), as on the bot's page.
        if not view.bot_readable(bot):
            continue
        if aid:
            if aid not in readable:
                readable[aid] = privacy.attempt_readable(c, view.principal, aid)
            if not readable[aid]:
                continue
        entry = {"run_id": aid, "conversation_id": cid, "bot_id": bot}
        if row["kind"] == "output":
            event = outputs.get(str(row["ref"]))
            shown = None if event is None else _step_readable(view, event, decoded_steps)
            if shown is None:
                continue
            # a held thought on a compact stream is its plain signal: it carries nothing of the reply
            if _reply_held(view, bot, event, watched) and (not compact or _live_text(event, shown)):
                entry["output"] = _held_signal(event)
            else:
                entry["output"] = _step_output(
                    event, compact, shown, view.snapshot.step_sizes if view.snapshot is not None else None
                )
        elif row["kind"] == "job":
            job = jobs.get(str(row["ref"])) if row["ref"] else None
            if job is None or not privacy.message_readable(c, view.principal, H.message(c, job["message_id"])):
                continue
            entry.update(job_id=job["id"], message_id=job["message_id"], state=job["state"], run_id=job["attempt_id"])
        else:
            attempt = attempts.get(str(aid)) if aid else None
            if attempt is None:
                continue
            entry.update(job_id=attempt["job_id"], state=runs.state(attempt["state"]))
            if attempt["started_at"]:
                entry["started_at"] = attempt["started_at"]  # a chat counts the run's time from its own start
        out.append((row, entry))
    return out


def _run_read(c, auth, who, run_id):
    """(the attempts row with its `conversation_id`, a _Viewer) of a run whose steps `who` may read, or None: the one
    check of both step reads. The run's own message must still stand and be theirs to read, as on a bot's Runs card
    (bot_status_routes: Auth.run_conversation, then the message's own privacy): a run started in a room that moved to
    a shared Home, or by a message since deleted, is not read through its steps. Then its room, its bot's activity and
    the run itself, as the `runs` stream checks them."""
    attempt = c.execute(
        "SELECT a.*, j.message_id AS origin_id FROM attempts a LEFT JOIN jobs j ON j.id=a.job_id WHERE a.id=?",
        (run_id,),
    ).fetchone()
    if attempt is None or not attempt["origin_id"]:
        return None
    message = H.message(c, attempt["origin_id"])  # None once deleted
    if message is None:
        return None
    view = _Viewer(c, auth, who)
    try:
        auth.run_conversation(c, who, attempt["bot_id"], message)
        view.privacy.require_message(c, who, message)
    except Problem:
        return None
    attempt = dict(attempt) | {"conversation_id": message["conversation_id"], "request_text": message["body"]}
    if attempt["conversation_id"] and not view.conversation(attempt["conversation_id"]):
        return None
    if not view.bot_readable(attempt["bot_id"]) or not view.privacy.attempt_readable(c, view.principal, run_id):
        return None
    return attempt, view


def run_step(c, auth, who, run_id, seq):
    """One stored run step, whole, as the full `runs` stream would have sent its `output`: for a reader the stream
    would send it to (the bot's activity and the run readable, the content readable, a reply of a bot org rules apply
    to only once delivered). None otherwise, the same as a step that does not exist."""
    run = _run_read(c, auth, who, run_id)
    if run is None:
        return None
    attempt, view = run
    event = c.execute("SELECT * FROM attempt_events WHERE attempt_id=? AND seq=?", (run_id, seq)).fetchone()
    shown = None if event is None else _step_shown(view, attempt["bot_id"], event, {})
    if shown is None:
        return None
    return _step_output(event, False, shown)


# A page of a run's steps (GET /api/v2/runs/{run_id}/steps): at most RUN_STEPS_MAX steps and about RUN_STEPS_BYTES of
# them, a step bigger than RUN_STEP_WHOLE_MAX sent as its compact signal even when asked whole (its drill-down reads it).
# Rows are read RUN_STEPS_BATCH at a time, and a page stops once it has loaded RUN_STEPS_LOAD_BYTES of stored steps:
# a compact page of huge tool outputs sends little but must still read each one to check it. The reply's text rides on
# the last page only, at most RUN_FINAL_TEXT_MAX of it.
RUN_STEPS_MAX = 200
RUN_STEPS_BYTES = 256 * 1024
RUN_STEP_WHOLE_MAX = 64 * 1024
RUN_STEPS_BATCH = 50
RUN_STEPS_LOAD_BYTES = 4 * 1024 * 1024
RUN_REQUEST_TEXT_MAX = 64 * 1024
RUN_FINAL_TEXT_MAX = 64 * 1024
SEQ_MAX = (1 << 63) - 1  # SQLite's largest integer


def run_steps(c, auth, who, run_id, after=0, limit=100, compact=True):
    """A page of a run's steps after `after` (seq), in order, each shown as `run_step` would show it: a step the reader
    may not be sent is left out, never a hole they can read, and the page reads past such steps to fill itself.
    Compact steps are signals (`_step_signal`) but for the reply's own words; a step larger than RUN_STEP_WHOLE_MAX is
    always a signal. The page stops at `limit` steps, at RUN_STEPS_BYTES, or once it has loaded RUN_STEPS_LOAD_BYTES (it
    always holds one step it found); `next_after`, the seq of its last step, resumes it, and is null when no step the
    reader may see follows. `final_text` is on that last page, for a run that completed: a reply of a bot org rules
    apply to that is held or not checked yet (org_rule_check.hides_run), or a run that failed or was stopped (its text
    never went through the check), leaves it out. None for a run the reader may not read."""
    from .org_rule_check import hides_run, watched as rules_watch

    run = _run_read(c, auth, who, run_id)
    if run is None:
        return None
    attempt, view = run
    bot = attempt["bot_id"]
    hidden = hides_run(c, attempt)
    watched = {bot: rules_watch(c, bot)}  # what _step_shown asks of each reply step, asked once
    # A reply's words that will not be shown (_step_shown) are not read at all.
    unsaid = " AND kind NOT IN ('delta', 'message')" if hidden or watched[bot] else ""
    batch = min(limit + 1, RUN_STEPS_BATCH)
    steps, used, loaded, more, last, cursor = [], 0, 0, False, None, after
    while not more:
        rows = c.execute(
            f"SELECT * FROM attempt_events WHERE attempt_id=? AND seq>?{unsaid} ORDER BY seq LIMIT ?",
            (run_id, cursor, batch),
        ).fetchall()
        for event in rows:
            cursor = event["seq"]
            size = len((event["payload"] or "").encode())
            loaded += size
            shown = _step_shown(view, bot, event, watched)
            if shown is None:
                continue
            if len(steps) == limit:
                more = True
                break
            whole = (not compact or _live_text(event, shown)) and size <= RUN_STEP_WHOLE_MAX
            step = _step_output(event, False, shown) if whole else _step_signal(event, shown, size)
            step.pop("attempt_id", None)
            step.pop("id", None)
            cost = len(encode(step).encode())
            if steps and used + cost > RUN_STEPS_BYTES:
                more = True
                break
            steps.append(step)
            used, last = used + cost, event["seq"]
            if loaded >= RUN_STEPS_LOAD_BYTES:
                more = True
                break
        if len(rows) < batch:
            break
    page = {
        "run_id": run_id,
        "bot": bot,
        "conversation_id": attempt["conversation_id"],
        "state": runs.state(attempt["state"]),
        "started_at": attempt["started_at"],
        "finished_at": attempt["finished_at"],
        "request_text": None,
        "final_text": None,
        "steps": steps,
        "next_after": last if more else None,
    }
    req = attempt.get("request_text") if after == 0 else None
    if req is not None:
        whole = req.encode()
        if len(whole) > RUN_REQUEST_TEXT_MAX:
            req = whole[:RUN_REQUEST_TEXT_MAX].decode(errors="ignore")
            page["request_text_clipped"] = True
        page["request_text"] = req
    final = attempt["final_text"] if not more and attempt["state"] == "completed" and not hidden else None
    if final and view.privacy.content_readable(c, view.principal, {"kind": "message", "payload": {"text": final}}):
        whole = final.encode()
        if len(whole) > RUN_FINAL_TEXT_MAX:
            final = whole[:RUN_FINAL_TEXT_MAX].decode(errors="ignore")
            page["final_text_clipped"] = True
        page["final_text"] = final
    return page


def _bots(view, rows):
    last, sidebar = {}, set()
    for row in rows:
        last[row["subject_id"]] = row
        if row["kind"] == "sidebar":
            sidebar.add(row["subject_id"])
    shown = [slug for slug in last if view.bot_readable(slug)]
    if not shown:
        return []
    from . import usage_limits

    default = usage_limits.company(view.c)
    inputs = view.snapshot.status_rows(shown)
    out = []
    for slug in shown:
        entry = {"bot": slug, "status": status_line(view.c, view.who, slug, default, inputs[slug], auth=view.auth)}
        if slug in sidebar:  # its page reads its sidebar again, by its id or its slug (bot_task_tabs.py)
            entry["sidebar"] = (H.bot(view.c, slug) or {}).get("slug", slug)
        out.append((last[slug], entry))
    return out


NEEDS_CHANGES_MAX = 100  # ids named in one `needs` event; more than this reads the list whole (views.NEEDS_IDS_MAX)


def needs_baseline(c, auth, who, task_view):
    """What a `needs=changes` stream describes its first change against: the list's marks as the stream starts."""
    from .views import needs_marks, needs_shown

    items = needs_shown(c, auth, who, task_view)
    marks, version = needs_marks(items)
    return {"marks": marks, "version": version}


class _Baseline:
    """One build of a person's Needs-you baseline for every stream of theirs that joined it before its snapshot began."""

    __slots__ = ("begun", "seq", "held")

    def __init__(self):
        self.begun = False  # set on the lane just before the build's read snapshot begins
        self.seq = 0
        self.held = {"marks": {}, "version": ""}

    def copy(self):
        """A stream's own copy: _needs_list moves it on for that stream alone."""
        return {"marks": dict(self.held["marks"]), "version": self.held["version"]}


class Baselines:
    """The Needs-you baselines `needs=changes` streams start from (needs_baseline), built once for all of one person's
    streams that open together: ten tabs waking at once, or every client reconnecting after a release, build one or two
    lists per person rather than one per stream. Each build takes its turn on Needs you's own lane
    (backend/needs_lane.py), from one read snapshot that also gives the change number its streams start at.

    A stream joins the person's newest build while that build's snapshot has not begun, so the snapshot holds
    everything committed before the stream asked, as a build of its own would. Once it has begun, the next stream
    starts the next build, which the rest join. Nothing is kept after a build: a later stream builds again. Keyed by the
    whole identity (needs_cache.viewer), so two callers who may see different things never share one, and by event
    loop. A failed build fails each stream that joined it."""

    def __init__(self, store):
        self.store = store
        self._open = {}  # (loop, identity, task view): the newest build streams may still join

    async def start(self, app, auth, who, task_view):
        """(the change number the stream starts at, its baseline)."""
        from . import needs_cache, needs_lane

        loop = asyncio.get_running_loop()
        key = (loop, needs_cache.viewer(who), task_view)
        entry = self._open.get(key)
        if entry is None or entry[0].begun:
            build = _Baseline()
            task = loop.create_task(needs_lane.run(app, self._build, build, auth, who, task_view))
            entry = self._open[key] = (build, task)
            task.add_done_callback(lambda done, entry=entry: self._finished(key, entry, done))
        build, task = entry
        # Shielded: one client leaving does not cancel the build the others wait on.
        await asyncio.shield(task)
        return build.seq, build.copy()

    def _build(self, build, auth, who, task_view):
        deferred_audits = []
        with self.store.read() as c:
            c._deferred_chain_audits = deferred_audits
            c.execute("BEGIN")  # one snapshot: the baseline and the change number it stands at agree
            try:
                build.begun = True  # before its first read, when the snapshot begins
                build.seq = latest(c)
                build.held = needs_baseline(c, auth, who, task_view)
            finally:
                c._deferred_chain_audits = None
                if c.in_transaction:
                    c.rollback()
        if deferred_audits:
            _flush_chain_audits_async(self.store, deferred_audits)

    def _finished(self, key, entry, task):
        if self._open.get(key) is entry:
            del self._open[key]
        if not task.cancelled():
            task.exception()  # retrieved here: each stream that joined raises it itself


def baselines(store):
    """The store's Needs-you baselines for streams that open (one per Store, so per database)."""
    existing = getattr(store, "event_baselines", None)
    if existing is None:
        existing = store.event_baselines = Baselines(store)
    return existing


def _needs_list(view, rows, task_view, held=None):
    from .views import needs_bots, needs_kinds, needs_marks, needs_shown, needs_stages

    built = view.mine["needs"]
    if task_view not in built:
        built[task_view] = needs_shown(view.c, view.auth, view.who, task_view)
    items = built[task_view]  # read only below: each stream's own marks and counts come from it
    if held is None:
        return [(rows[-1], {"count": len(items), "items": items})], None
    # The marks and whole-list facts of one list are the same for each of this identity's streams of the round.
    facts = view.mine.setdefault("needs_facts", {})
    if task_view not in facts:
        marks, version = needs_marks(items)
        facts[task_view] = (
            marks,
            version,
            needs_bots(items, view.who.actor),
            needs_stages(items),
            needs_kinds(items),
        )
    marks, version, bots, stages, by_kind = facts[task_view]
    before = held.get("marks") or {}
    changed = [k for k, mark in marks.items() if before.get(k) != mark]
    removed = [k for k in before if k not in marks]
    many = len(changed) + len(removed) > NEEDS_CHANGES_MAX
    entry = {
        "count": len(items),
        "version": version,
        "base": held.get("version"),
        "changed": None if many else changed,
        "removed": None if many else removed,
        "bots": dict(bots),
        "stages": dict(stages),
        "by_kind": dict(by_kind),
    }  # whole-list facts, even on a page
    # Items that stayed but changed places: no ids say that, so the page reads the list whole; `changed` still names
    # what is new, for a notice of it.
    if [k for k in before if k in marks] != [k for k in marks if k in before]:
        entry["moved"] = True
    return [(rows[-1], entry)], (marks, version)


def _change_rows(c, clauses, args, limit):
    return [
        dict(r)
        for r in c.execute(
            "SELECT * FROM changes WHERE " + " AND ".join(clauses) + " ORDER BY seq LIMIT ?", (*args, limit)
        )
    ]


class _Snapshot:
    """One open transaction's bounds and, for a round of streams (`polls`), the newest changes read once for all of
    them. A stream further behind than TAIL_SPAN reads its own, as a lone read does. Rows are shared: never change one."""

    def __init__(self, c, polls=()):
        self.c = c
        self.newest = latest(c)
        self.first = oldest(c)
        self.tail_from = self.page_access = None
        self.tail, self.seqs, self.paths = [], [], {}
        self._mine = {}
        # Run steps (attempt_events rows by id), their stored sizes and decoded payloads, read once for every stream of
        # the round that is sent them: stored rows, never anyone's answer. Shared: never change one.
        self.steps, self.step_sizes, self.decoded = {}, {}, {}
        self.jobs, self.attempts, self.capped = {}, {}, {}
        self.status_inputs = {}  # bot id: what its status line reads of its tasks (status_rows)
        self.approvals = {}  # message id: its approval line as every reader sees it (approval_asks.judged), or None
        near = [poll.cursor for poll in polls if self.newest - TAIL_SPAN <= poll.cursor <= self.newest]
        if not near:
            return
        self.tail_from = min(near)
        if self.tail_from < self.newest:
            self.tail = _change_rows(c, ["seq>?"], [self.tail_from], TAIL_SPAN + 1)
            self.seqs = [row["seq"] for row in self.tail]
        # Where page access last moved within the tail (read_in resets a stream reading across it), for every stream.
        self.page_access = max(
            (
                r["seq"]
                for r in self.tail
                if r["topic"] == "tasks" and r["kind"] == "bulk" and r["ref"] == "page_access"
            ),
            default=None,
        )
        scopes = {thread for poll in polls for thread in poll.scope}
        if scopes:
            wanted = scopes | {row["conversation_id"] for row in self.tail if row["conversation_id"]}
            for part in H.chunks(sorted(wanted)):
                self.paths.update(
                    c.execute(
                        "SELECT id, path FROM conversations WHERE id IN (%s)" % ",".join("?" * len(part)), part
                    ).fetchall()
                )

    def status_rows(self, slugs):
        """{bot id: status_line's `inputs`} for these bots, each read once in this snapshot. The other rows their status
        lines read are read with them, one statement a table, into the connection's read cache, where they stay for
        the round (`_neutral`). One bot's own reads cost no more than those, so it is left to them."""
        from . import task_privacy as privacy

        wanted = [slug for slug in dict.fromkeys(slugs) if slug not in self.status_inputs]
        if wanted:
            self.status_inputs.update(privacy.status_inputs(self.c, wanted))
        if len(wanted) > 1:
            prime_status_lines(self.c, wanted)
        return self.status_inputs

    def step_rows(self, refs):
        """{id: attempt_events row} of these run steps, each read once in this snapshot."""
        wanted = [ref for ref in dict.fromkeys(str(ref) for ref in refs) if ref not in self.steps]
        for part in H.chunks(wanted):
            found = dict.fromkeys(part)
            found.update(
                (str(e["id"]), e)
                for e in self.c.execute(
                    "SELECT * FROM attempt_events WHERE id IN (" + ",".join("?" * len(part)) + ")", part
                )
            )
            self.steps.update(found)  # only once read whole: a failed read leaves nothing half-known
        return {str(ref): self.steps.get(str(ref)) for ref in refs}

    def latest_job_rows(self, message_ids):
        """{message id: newest jobs row} for messages that still exist, each read once in this snapshot."""
        wanted = [mid for mid in dict.fromkeys(str(mid) for mid in message_ids if mid) if mid not in self.jobs]
        if wanted:
            self.jobs.update(_latest_job_rows(self.c, wanted))
        return {str(mid): self.jobs.get(str(mid)) for mid in message_ids if mid}

    def attempt_rows(self, attempt_ids):
        """{attempt id: attempts row}, each read once in this snapshot."""
        wanted = [aid for aid in dict.fromkeys(str(aid) for aid in attempt_ids if aid) if aid not in self.attempts]
        if wanted:
            self.attempts.update(_attempt_rows(self.c, wanted))
        return {str(aid): self.attempts.get(str(aid)) for aid in attempt_ids if aid}

    def capped_counts(self, root_ids):
        """{root id: count of capped deliveries}, each read once in this snapshot."""
        wanted = [tid for tid in dict.fromkeys(str(tid) for tid in root_ids if tid) if tid not in self.capped]
        if wanted:
            self.capped.update(_capped_counts(self.c, wanted))
        return {str(tid): self.capped.get(str(tid), 0) for tid in root_ids if tid}

    def approval_rows(self, ids):
        """{message id: approval_asks.judged line} of those of these messages that are judged replies, each read once in
        this snapshot. The same for every reader: each adds its own `can_undo` (approval_asks.view_for)."""
        from . import approval_asks

        wanted = [i for i in dict.fromkeys(str(i) for i in ids) if i not in self.approvals]
        if wanted:
            found = dict.fromkeys(wanted)
            found.update(approval_asks.judged(self.c, wanted))
            self.approvals.update(found)
        return {str(i): self.approvals[str(i)] for i in ids if self.approvals.get(str(i)) is not None}

    def mine(self, who):
        """What this identity's streams of one round share in this snapshot: {"threads": {thread id: readable},
        "needs": {task_view: its Needs you items}}. Keyed by the whole identity (needs_cache.viewer), so two callers who
        may read different things never share an answer."""
        return self._mine.setdefault(repr(who), {"threads": {}, "needs": {}})

    def _in_scope(self, conversation_id, threads_scope):
        path = self.paths.get(conversation_id)
        return bool(path) and any(
            self.paths.get(thread) and path.startswith(self.paths[thread]) for thread in threads_scope
        )

    def changes(
        self, who, after, limit, topics, conversations, bots, tasks, parties, threads_scope, meetings=(), places=()
    ):
        """The change rows after `after` that this stream follows, oldest first: visibility is decided later."""
        if bots:  # a stream may name a bot by slug; its rows carry the id
            bots = [(H.resolve_bot(self.c, ref) or {}).get("id", ref) for ref in bots]
        if self.tail_from is None or after < self.tail_from:
            return self._read_changes(
                who, after, limit, topics, conversations, bots, tasks, parties, threads_scope, meetings, places
            )
        # The conditions of _read_changes, one for one.
        follow_tasks = bool(tasks) and not parties
        own = _own(who)
        rows = []
        for row in self.tail[bisect_right(self.seqs, after) :]:
            topic = row["topic"]
            if (
                topic not in topics
                or (conversations or threads_scope)
                and topic in ("messages", "runs")
                and row["conversation_id"] not in conversations
                and not self._in_scope(row["conversation_id"], threads_scope)
                or bots
                and topic in ("runs", "bots")
                and row["bot"] not in bots
                or follow_tasks
                and topic == "tasks"
                and row["kind"] != "bulk"
                and row["subject_id"] not in tasks
                or meetings
                and topic == "meeting_items"
                and row["ref"] not in meetings
                or places
                and topic == "presence"
                and row["ref"] not in places
                or topic in ("needs", "screen")
                and row["subject_id"] != who.actor
                or topic == "setup"
                and row["kind"] in OWN_SETUP_KINDS
                and row["subject_id"] != own
            ):
                continue
            rows.append(row)
            if len(rows) >= limit:
                break
        return rows

    def _read_changes(
        self, who, after, limit, topics, conversations, bots, tasks, parties, threads_scope, meetings=(), places=()
    ):
        clauses, args = ["seq>?", "topic IN (%s)" % ",".join("?" * len(topics))], [after, *topics]
        followed = []  # the messages and runs on screen: these conversations' and these threads' subtrees
        if conversations:
            followed.append("conversation_id IN (%s)" % ",".join("?" * len(conversations)))
            args += list(conversations)
        if threads_scope:
            # A path ends in '/', so its subtree is the index range [path, path with that '/' made '0').
            followed.append(
                "conversation_id IN (SELECT d.id FROM conversations d "
                "JOIN conversations t ON t.id IN (%s) AND d.path>=t.path "
                "AND d.path<substr(t.path,1,length(t.path)-1)||'0' AND substr(d.path,1,length(t.path))=t.path)"
                % ",".join("?" * len(threads_scope))
            )
            args += list(threads_scope)
        if followed:
            clauses.append("(topic NOT IN ('messages','runs') OR %s)" % " OR ".join(followed))
        if bots:
            clauses.append("(topic NOT IN ('runs','bots') OR bot IN (%s))" % ",".join("?" * len(bots)))
            args += list(bots)
        if tasks and not parties:  # a party's tasks are known only from the task (_tasks)
            clauses.append("(topic!='tasks' OR kind='bulk' OR subject_id IN (%s))" % ",".join("?" * len(tasks)))
            args += list(tasks)
        for topic, values in (("meeting_items", meetings), ("presence", places)):
            if values:
                clauses.append("(topic<>? OR ref IN (%s))" % ",".join("?" * len(values)))
                args += [topic, *values]
        for own in ("needs", "screen"):
            if own in topics:
                clauses.append(f"(topic!='{own}' OR subject_id=?)")
                args.append(who.actor)
        if "setup" in topics:  # a stage's new order and an Inbox's answers are their person's alone
            clauses.append(
                "(topic!='setup' OR kind IS NULL OR kind NOT IN (%s) OR subject_id=?)"
                % ",".join(f"'{k}'" for k in OWN_SETUP_KINDS)
            )
            args.append(_own(who))
        return _change_rows(self.c, clauses, args, limit)


def _within_budget(c, rows, sizes=None):
    """The leading `rows` whose events one read can send, decided before any is checked or built, so a reader behind
    on large run outputs has only what READ_BYTES carries prepared, not the whole batch on every read. A run output
    counts its stored payload's bytes, every row ROW_BYTES more: only run outputs are sized here, so a large message
    or task still relies on read_in's final byte cut. The first row always goes, however large; a row
    this viewer may not see still counts, as its size is known before its check. A compact stream (`output=compact`)
    is sized the same way: it is sent none of a step's payload but the reply's text, and its read still loads and
    decodes each one for the content check (_step_shown)."""
    outputs = [str(row["ref"]) for row in rows if row["topic"] == "runs" and row["kind"] == "output"]
    if not outputs:
        return rows
    # `sizes`: the snapshot's, so a round sizes each step once for all its streams.
    sizes = {} if sizes is None else sizes
    at, spent = -1, 0  # `at`: this row's place among the outputs
    for n, row in enumerate(rows):
        spent += ROW_BYTES
        if row["topic"] == "runs" and row["kind"] == "output":
            at += 1
            ref = outputs[at]
            if ref not in sizes:  # it and the next unsized ones, SIZE_CHUNK at a time, as far as the budget goes
                part = [out for out in dict.fromkeys(outputs[at:]) if out not in sizes][:SIZE_CHUNK]
                found = dict.fromkeys(part)
                found.update(
                    (str(size[0]), size[1])
                    for size in c.execute(
                        "SELECT id, length(CAST(payload AS BLOB)) FROM attempt_events WHERE id IN (%s)"
                        % ",".join("?" * len(part)),
                        part,
                    )
                )
                sizes.update(found)  # only once read whole: a failed read leaves nothing half-known
            spent += sizes.get(ref) or 0
        if n and spent > READ_BYTES:
            return rows[:n]
    return rows


def _between_viewers(c):
    """Before the next stream of a round reads in this snapshot: of what the last one left in the connection's read
    cache, only what `_neutral` names stays, and no one's answers: stored rows, and what is the same for every reader."""
    values = read_cache.cache(c)
    if values:
        for key in [key for key in values if key != "changes" and not _neutral(key)]:
            del values[key]


@functools.cache
def _status_statements():
    """The one-row statements whose rows a bot's status line is made from (status_line, prime_status_lines)."""
    from . import browser_exit, execution, holds

    return frozenset(
        {
            "SELECT * FROM bot_status WHERE bot=?",
            H.BOT_SQL,
            browser_exit.BOT_EXIT_SQL,
            holds.OPEN_SQL,
            execution.STOP_ATTEMPT_SQL,
            execution.STOP_JOB_SQL,
            execution.HELD_SQL,
            execution.HELD_RUN_SQL,
            execution.HELD_ATTEMPT_SQL,
        }
    )


@functools.cache
def _task_statements():
    """The one-row statements a task's waits are worked out from (task_engine.task, waiting_on.prime): rows as stored,
    read with no condition on who may open the task. Each reader's own check of them is never kept."""
    from . import task_asks, task_depends, task_engine, waiting_on

    return frozenset(
        {
            H.TASK_SQL,
            H.TASK_ROW_SQL,
            *(one for one, _many, _column in waiting_on._TASK_READS),
            waiting_on.SLIM_TASK_SQL,
            waiting_on._OWNER_SQL,
            task_engine.STAGE_SQL,
            task_engine.PIPELINE_SQL,
            task_engine.FILED_SQL,
            task_asks.BOUND_SQL,
            task_asks.GRANT_SQL,
            task_depends._NAMED,
        }
    )


# The other values a snapshot keeps that are the same for every reader: the roster, the bots and the chart as stored,
# the shared tables' counts and what is built from them (row_clock, roster_clock), whether a usage limit holds a
# bot's next turn, and a task's stored parties, dependencies, conflicting PRs, links, dependents, last main stage, paid
# shots, live runs, cloud computer, requirements and answers with what the engine makes of them, and what a whole row
# adds as stored (task_list_routes.whole_parts: requesters, roles, files, routine, origin, filer). The markers of what a
# snapshot has primed (waiting_on._PRIMED, task_wakes._PRIMED) stay out: they also stand for values wiped here, which
# the next stream would then read one row at a time.
_NEUTRAL_VALUES = frozenset(
    {
        "threads_legacy_homes",
        "threads_legacy_slugs",
        org_chain.CHART[0],
        "roster",
        "view_entries",
        "archived_bots",
        "row_clock",
        "row_clock_val",
        "roster_clock_val",
        "holds.cooling_off",
        "email_sends_active",
        "visibility_private_task_meta",
        "visibility_meeting_task_index",
        "visibility_linked_private_meetings",
        "task_cover",
        "task_privacy_rows",
        "depends_on",  # task_depends.KIND
        "pr_conflicts",
        "stages",
        "requirements_on_stage",
        "requirements_on_visit",
        "answers_on_visit",
        "standings",
        "filed_open",
        "active_people",
        "company_person",
        "admin_person",
        "bots_can_run",
        "page_key_now",
        "judge_fingerprint",
        "paid_renders.cards",
        "task_came_from",
        "bot_live_runs",
        "blocking",
        "task_links",
        "cloud_machine_state",
        "task_whole_neutral",
    }
)


def _neutral(key):
    from .execution import LAST_STOP

    return (
        key[0] in _NEUTRAL_VALUES
        or key[0] == "one"
        and (
            key[1] in (H.CONVERSATION_SQL, H.MESSAGE_SQL, H.MESSAGE_SQL + " AND deleted_at IS NULL")
            or key[1] in _status_statements()
            or key[1] in _task_statements()
        )
        or key[0] == read_cache.METADATA
        and str(key[1][0]).startswith(LAST_STOP)
        or key == ("SELECT value FROM registry_metadata WHERE key=?", ("people",))
    )


def read(
    c,
    auth,
    who,
    after,
    *,
    topics=TOPICS,
    conversations=(),
    bots=(),
    tasks=(),
    parties=(),
    task_views=None,
    task_view=None,
    limit=BATCH,
    needs_held=None,
    visuals=None,
    threads_scope=(),
    shared=None,
    meetings=(),
    places=(),
    watch=None,
    compact_runs=False,
    screens=None,
    recheck=None,
):
    """What `who` may be sent after change `after`: (events, cursor, reset, more). Each event is
    (seq, topic, data). `cursor` moves past every row read, sent or not, so a resume starts after
    what this viewer could not see. `more` when a full batch was read and more waits. `needs_held`
    (needs_baseline) sends Needs you as changed ids against it, and moves it on. `shared` (hydrated) shares the
    stored messages between streams."""
    c.execute("BEGIN")  # one snapshot: the bounds and the rows agree
    try:
        return read_in(
            c,
            _Snapshot(c),
            auth,
            who,
            after,
            topics=topics,
            conversations=conversations,
            bots=bots,
            tasks=tasks,
            parties=parties,
            task_views=task_views,
            task_view=task_view,
            limit=limit,
            needs_held=needs_held,
            visuals=visuals,
            threads_scope=threads_scope,
            shared=shared,
            meetings=meetings,
            places=places,
            watch=watch,
            compact_runs=compact_runs,
            screens=screens,
            recheck=recheck,
        )
    finally:
        if c.in_transaction:
            c.rollback()


def read_in(
    c,
    snapshot,
    auth,
    who,
    after,
    *,
    topics=TOPICS,
    conversations=(),
    bots=(),
    tasks=(),
    parties=(),
    task_views=None,
    task_view=None,
    limit=BATCH,
    needs_held=None,
    visuals=None,
    threads_scope=(),
    shared=None,
    meetings=(),
    places=(),
    watch=None,
    compact_runs=False,
    screens=None,
    recheck=None,
):
    """`read` inside a transaction its caller holds, with that transaction's _Snapshot. `screens`
    (backend/screen_actions.py) holds what a `screen` change asks; without it none is sent. `recheck(c)` (Standing)
    re-checks the viewer in this same snapshot whenever there are changes to decide, and raises Problem to refuse."""
    # party= is checked on every read, not once at connect: a teammate hidden mid-stream stops matching at once.
    parties = seen_parties(c, auth, who, parties)
    newest, first = snapshot.newest, snapshot.first
    floor = (first - 1) if first is not None else newest
    if after > newest or after < floor or newest - after > BACKLOG_MAX:
        return [], newest, True, False
    if snapshot.tail_from is not None and after >= snapshot.tail_from:
        moved = snapshot.page_access is not None and snapshot.page_access > after  # the tail holds every change since
    else:
        moved = c.execute(
            "SELECT 1 FROM changes WHERE topic='tasks' AND kind='bulk' AND ref='page_access' AND seq>? LIMIT 1",
            (after,),
        ).fetchone()
    if moved:
        return [], newest, True, False
    rows = snapshot.changes(
        who, after, limit, topics, conversations, bots, tasks, parties, threads_scope, meetings, places
    )
    more = len(rows) >= limit
    kept = _within_budget(c, rows, snapshot.step_sizes)
    if len(kept) < len(rows):  # the rest are neither checked nor built here: the next read starts at them
        rows, more = kept, True
    cursor = rows[-1]["seq"] if more else newest
    if not rows:
        return [], cursor, False, False
    if recheck is not None:
        # In the snapshot the rows came from: no change committed after a revocation is sent under the old sign-in.
        recheck(c)
    view = _Viewer(c, auth, who, snapshot.mine(who), snapshot)
    by_topic = {}
    authorized_places = {}
    for row in rows:
        topic = row['topic']
        place = (
            'meeting:' + row['ref']
            if topic == 'meeting_items'
            else row['ref']
            if topic == 'presence'
            else 'task:' + row['subject_id']
            if topic == 'tasks' and row['subject_id'] in tasks
            else None
        )
        if place:
            if place not in authorized_places:
                from . import presence

                try:
                    if watch:
                        allowed = watch.authorized(c, place)
                    else:
                        presence.authorized(c, auth, who, place)
                        allowed = True
                except Problem:
                    allowed = False
                authorized_places[place] = allowed
            if not authorized_places[place]:
                continue
        by_topic.setdefault(row["topic"], []).append(row)
    picked = []
    if by_topic.get("tasks"):
        picked += _alike(
            view,
            "tasks",
            by_topic["tasks"],
            (task_views, tuple(tasks), tuple(parties)),
            lambda: _tasks(view, by_topic["tasks"], task_views, tasks, parties),
        )
    if by_topic.get("messages"):
        found = _messages(view, by_topic["messages"], shared)
        if visuals:  # a visual on a new message carries this reader's own address (backend/visuals.py)
            visuals(c, who, [e["message"] for _, e in found if not isinstance(e, _SameForAll) and "message" in e])
        picked += [("messages", r, e) for r, e in found]
    if by_topic.get("runs"):
        picked += _alike(
            view, "runs", by_topic["runs"], compact_runs, lambda: _runs(view, by_topic["runs"], compact_runs)
        )
    if by_topic.get("bots"):
        picked += _alike(view, "bots", by_topic["bots"], None, lambda: _bots(view, by_topic["bots"]))
    needs_next = None
    if by_topic.get("needs"):
        needs_items, needs_next = _needs_list(view, by_topic["needs"], task_view, needs_held)
        picked += [("needs", r, e) for r, e in needs_items]
    if by_topic.get("threads"):
        picked += _alike(
            view,
            "threads",
            by_topic["threads"],
            tuple(threads_scope),
            lambda: _threads(view, by_topic["threads"], threads_scope),
        )
    if by_topic.get("letters"):
        from . import channel_hooks

        letters = channel_hooks.mail()

        invalidations = [r for r in by_topic["letters"] if r["kind"] == "invalidate"]
        if invalidations and letters.letter_outbox_access(c, auth, who):
            picked.append(("letters", invalidations[-1], {"invalidate": True}))
        newest_letters = {r["subject_id"]: r for r in by_topic["letters"] if r["subject_id"] is not None}
        for ident, change in newest_letters.items():
            try:
                letter = letters.letter(c, auth, who, ident, metadata=True)
            except Problem:
                row = c.execute("SELECT acting_bot_id FROM letters WHERE id=?", (ident,)).fetchone()
                if letters.letter_outbox_access(c, auth, who, row if row is not None else {"acting_bot_id": None}):
                    picked.append(("letters", change, {"id": ident, "gone": True}))
                continue
            picked.append(("letters", change, {"id": ident, "letter": letters.letter_public(letter)}))
    for row in by_topic.get("calendar", []):
        # Which calendar moved, never what is on it: the reader refetches through /api/v2/calendar/events, which
        # decides what this viewer may see (a private event is Busy). Only to a viewer who may see it (_calendar_shown).
        if _calendar_shown(view, row):
            picked.append(("calendar", row, {"calendar": row["ref"], "id": row["subject_id"], "kind": row["kind"]}))
    for row in by_topic.get("setup", []):
        # Which area may have moved. Its lists apply the caller's access when they read again.
        entry = (
            {"area": "stage_order", "stage": row["ref"]}
            if row["kind"] == "stage_order"
            else {"area": "inbox"}
            if row["kind"] == "inbox_ranked"
            else {"area": row["subject_id"]}
        )
        if row["subject_id"] == "availability":
            # The signal goes to every reader of a claimable list, regardless of whose availability changed.
            entry["actor"] = None
        picked.append(("setup", row, entry))
    for row in by_topic.get("screen", []):
        # Only while the Assistant still waits on it: a stream that comes back later never replays an old move.
        asked = screens.event(row["ref"], who.actor) if screens is not None else None
        if asked is not None:
            picked.append(("screen", row, asked))
    for topic in ('meeting_items', 'presence'):
        for row in by_topic.get(topic, []):
            picked.append(
                (
                    topic,
                    row,
                    {'meeting_id': row['ref'], 'kind': row['kind']}
                    if topic == 'meeting_items'
                    else {'place': row['ref']},
                )
            )
    events, size = [], 0
    built = view.mine.setdefault("events", {})  # the events of entries _alike shares, built once for this identity
    for topic, row, entry in sorted(picked, key=lambda item: item[1]["seq"]):
        alike = (row["seq"], id(entry)) if id(entry) in view.mine.get("alike_ids", ()) else None
        data = built.get(alike) if alike else None
        if data is None:
            actor = None if view.hidden_actor(row["actor"], row) else row["actor"]
            data = entry.event(row, actor, shared) if isinstance(entry, _SameForAll) else _event(row, actor, entry)
            if alike:
                built[alike] = data
        # The first event always goes, however large; the rest wait for the next read once the budget is spent.
        size += len(data.encoded)
        if events and size > READ_BYTES:
            return events, events[-1][0], False, True
        events.append((row["seq"], topic, data))
        if topic == "needs" and needs_held is not None and needs_next is not None:
            needs_held.update(marks=needs_next[0], version=needs_next[1])
    return events, cursor, False, more


def _calendar_shown(view, row):
    """Whether a `calendar` change may go to this viewer: not about a person they may not see (the calendar's owner,
    the person away, the matter's owner, the person whose Google calendar it is), not a private matter's dates they
    may not read, and not a Google calendar no one has shown they may read. A teammate's Google calendar is read as
    their busy times (calendar_api._google_source); whether a connected account reaches any other Google calendar is
    only known to Google, so its change goes only to the person whose write made it (FV-16), and everyone else's
    calendar view reads it the next time it loads, under Calendar's own checks."""
    c, kind, ref = view.c, row["kind"], str(row["ref"] or "")
    person = ref[6:] if ref.startswith("human:") else None  # away, and a matter's owner (due)
    if kind == "event":
        owner = c.execute("SELECT owner_type, owner_id FROM calendars WHERE id=?", (ref,)).fetchone()
        if owner and owner["owner_type"] == "bot":
            from . import teammate_access

            bot_row = H.resolve_bot(c, owner["owner_id"])
            bot_id = bot_row["id"] if bot_row else owner["owner_id"]
            if not teammate_access.can(c, view.who, "see", "bot:" + str(bot_id), auth=view.auth):
                return False
        person = owner["owner_id"] if owner and owner["owner_type"] == "human" else None
    elif kind == "google":
        address = ref[7:].strip().lower() if ref.startswith("google:") else ""
        found = c.execute("SELECT id FROM humans WHERE lower(email)=?", (address,)).fetchone() if address else None
        if found:
            person = found["id"]
        elif row["actor"] != view.who.actor:
            return False
    if person and person in view.unseen_people():
        return False
    subject = str(row["subject_id"] or "")
    if kind == "due" and subject.startswith("matter:"):
        task = H.task_untagged(c, subject[7:])
        if not task or not view.privacy.task_readable(c, view.who, task):
            return False
    return True


def _alike(view, topic, rows, key, build):
    """`build()`'s (row, entry) pairs for `topic`, as [(topic, row, entry)]: worked out once for all of one identity's
    streams of a round (_Snapshot.mine) that read the same change rows with the same filters (`key`), as each would
    alone. Ten open apps of one person build each task's view, bot status and thread entry once a round, not ten
    times. The entries are shared, so read_in builds each one's event once too (`alike_ids`): never change one."""
    memo = view.mine.setdefault("alike", {})
    held = (topic, tuple(row["seq"] for row in rows), key)
    try:
        hash(held)
    except TypeError:  # a caller's own unhashable filter: built for this stream alone
        return [(topic, row, entry) for row, entry in build()]
    if held not in memo:
        memo[held] = [(topic, row, entry) for row, entry in build()]
        view.mine.setdefault("alike_ids", set()).update(id(entry) for _, _, entry in memo[held])
    return memo[held]


class _Data(dict):
    """An event's data, with the JSON its read measured it by (`encoded`), so the stream sends that same text."""

    encoded = None


def _frame(seq, topic, data, path=None):
    # A task's or message's own attempt_id keys read run_id here too, as in every answer (backend/runs.py). A
    # computer's stream passes its path: the runner wire keeps attempt_id (runs.RUNNER_WIRE), which a voice hint names.
    text = runs.public_json(getattr(data, "encoded", None) or encode(data), path)
    return (f"id: {seq}\n" if seq is not None else "") + f"event: {topic}\ndata: {text}\n\n"


def _list(value, name):
    items = [part.strip() for part in str(value or "").split(",") if part.strip()]
    if len(items) > MAX_FILTER:
        raise Problem("validation", f"At most {MAX_FILTER} values for {name}", 422)
    return tuple(dict.fromkeys(items))


UNSEEN_PARTY = "\0"  # stands for a party= actor the viewer may not see: no task names it


def seen_parties(c, auth, who, parties):
    """party= as the task list's assignee filter takes an actor (task_list_routes seen): one the viewer may not see
    matches nothing, like one that is not there, so the stream never says whose tasks a hidden teammate's are. It is
    replaced, not dropped, so a stream naming only hidden actors does not widen to every task."""
    if not parties:
        return parties
    from . import teammate_access

    hidden = teammate_access.Known(c, who, auth).people
    slugs = [H.actor_id(actor) for actor in parties if H.is_bot(actor) and actor != who.actor]
    bots = auth.bot_accesses(c, who, slugs) if slugs else {}

    def seen(actor):
        if actor == who.actor:
            return True
        if H.is_bot(actor):
            return bool(bots.get(H.actor_id(actor), {}).get("see"))
        return actor not in hidden

    return tuple(dict.fromkeys(actor if seen(actor) else UNSEEN_PARTY for actor in parties))


def keepalive_seconds(store):
    return getattr(store.settings, "stream_keepalive_seconds", None) or KEEPALIVE_SECONDS


class Beat:
    """A quiet stream's keepalive and the check that rides on it (a lapsed sign-in, a revoked computer,
    contact). The check runs beside the keepalive, never before it: a write waits up to store.WRITE_WAIT
    for the lock, and a keepalive held behind it outlasts the runner's read timeout,
    so the stream drops on a busy server. A check that refuses ends the stream on the loop's next pass."""

    def __init__(self, check, executor=None):
        self.check, self.pending, self._executor = check, None, executor

    def refused(self):
        """True once the last check ended in Problem; any other failure is retried at the next beat."""
        task = self.pending
        if task is None or not task.done():
            return False
        self.pending = None
        return not task.cancelled() and isinstance(task.exception(), Problem)

    def start(self):
        if self.pending is None:
            pool = self._executor() if callable(self._executor) else self._executor
            if pool is not None:
                try:
                    self.pending = asyncio.ensure_future(asyncio.get_running_loop().run_in_executor(pool, self.check))
                except RuntimeError:  # executor shut down during app teardown
                    self.pending = asyncio.ensure_future(asyncio.to_thread(self.check))
            else:
                self.pending = asyncio.ensure_future(asyncio.to_thread(self.check))
            # Retrieved here so a check still running when the stream ends never logs as unhandled.
            self.pending.add_done_callback(lambda task: task.cancelled() or task.exception())


class SignIn:
    """A stream's sign-in check, run by each poll and keepalive. Re-authenticating costs several lookups and a parse of
    the people roster, and a busy team's polls come in bursts, so a check at most SIGN_IN_RECHECK_SECONDS old answers
    for the next poll. It runs before the read's snapshot, so it is not what keeps a revoked viewer from being sent a
    change: a read with changes to send re-checks the viewer in its own snapshot first (Standing). This one still
    catches what only the request's headers carry (a lapsed proxy sign-in), and a quiet stream at its keepalive. A
    refused check raises Problem and is never remembered."""

    def __init__(self, auth, headers, who, clock=time.monotonic):
        self.auth, self.headers, self.who, self.clock = auth, headers, who, clock
        self.checked_at = None
        self.lock = threading.Lock()

    def __call__(self):
        with self.lock:
            now = self.clock()
            if self.checked_at is not None and now - self.checked_at < SIGN_IN_RECHECK_SECONDS:
                return
            fresh = self.auth.authenticate(self.headers)
            # A changed role ends the stream at once rather than at its lifetime: reads use the role it opened with.
            # (Another actor is Agent Ops acting for its requester, whose identity the headers alone do not give.)
            if fresh.actor == self.who.actor and fresh.role != self.who.role:
                raise Problem("unauthenticated", "Sign in again", 401)
            self.checked_at = now


class Standing:
    """A stream's viewer, re-checked inside each read that has changes to send, in the read's own snapshot (read_in's
    `recheck`): the credential is still live and the person still stands (auth.validate_identity: a revoked token, a
    person who left, a sign-in turned off), and a person's email, role and Admin standing are still the ones the stream
    opened with, since its reads use them. So nothing committed after a revocation, a leave, a demotion or an email
    change is sent under the old sign-in, with no window. A read with nothing to send asks nothing. A refusal raises
    Problem, which ends the stream with `expired`, as a refused sign-in does: the page signs in again."""

    def __init__(self, auth, who):
        self.auth, self.who = auth, who
        self.person = who.role in ("human", "owner") and not who.support and who.actor.startswith("human:")
        self.email = str(who.email or "").strip().lower()
        self.admin = self.email in auth.bot_admins
        self._access = None  # (the access rows last read, the owner's email, the Admins' emails)

    def __call__(self, c):
        from .auth import validate_identity

        validate_identity(c, self.who)
        if not self.person:
            return
        human = H.human(c, H.actor_id(self.who.actor)) or {}
        email = str(human.get("email") or "").strip().lower()
        owner, admins = self._owner_and_admins(c)
        role = "owner" if email and email == owner else "human"
        if email != self.email or role != self.who.role or (role == "human" and (email in admins) != self.admin):
            raise Problem("unauthenticated", "Sign in again", 401)

    def _owner_and_admins(self, c):
        """The stored owner and Admins, read again only when the access rows moved (row_clock): one indexed read."""
        from . import access, row_clock

        rows = row_clock.access_rows(c)
        if self._access is None or self._access[0] != rows:
            settings = self.auth.settings
            admins = set(access.load_access(c, settings)["admins"])
            self._access = (rows, access.load_owner(c, settings)["email"], admins)
        return self._access[1], self._access[2]


class Watch:
    """One revocation per explicit subscription, including access changes with no SQL trigger."""

    def __init__(self, store, auth, who, meetings=(), tasks=(), clock=time.monotonic):
        self.store, self.auth, self.who, self.clock = store, auth, who, clock
        self.followed = {'meeting:' + ident for ident in meetings} | {'task:' + ident for ident in tasks}
        self.gone, self.pending = set(), []
        self.checked_at = None
        self.lock = threading.RLock()

    def authorized(self, c, place):
        from . import presence

        with self.lock:
            if place in self.gone:
                return False
            try:
                who = self.auth.identity_for_actor(c, self.who.actor)
                presence.authorized(c, self.auth, who, place)
                return True
            except Problem:
                if place in self.followed:
                    self.gone.add(place)
                    kind, ident = place.split(':', 1)
                    self.pending.append(
                        ('meeting_items' if kind == 'meeting' else 'tasks', {kind + '_id': ident, 'gone': True})
                    )
                return False

    def __call__(self):
        with self.lock:
            now = self.clock()
            if self.checked_at is not None and now - self.checked_at < 60:
                return
            following = self.followed - self.gone
            if following:  # nothing to check needs no connection: most streams follow no meeting or task
                with self.store.read() as c:
                    for place in following:
                        self.authorized(c, place)
            self.checked_at = now

    def drain(self):
        with self.lock:
            pending, self.pending = self.pending, []
            return pending


EVENTS_DESCRIPTION = (
    "text/event-stream. Each change is `id: <change number>`, `event: <topic>` and JSON `data` with `seq`, `actor` "
    "(who made it, when the viewer may know) and `at`:\n"
    "- `tasks`: `id`, `kind` (the last change), `kinds` (all distinct change kinds for this task in the batch) and "
    "`task` (as `GET /api/v2/tasks` shows it to the viewer), or `gone: true` for a deleted task (TaskEvent schema). "
    "When the batch moved its owner or status, `was` (`owner`, `status`) is what they were, only to a viewer who could "
    "read the task before and can now; a viewer who never could gets no event. "
    "Refetch files and linked pages when `kinds` includes `files`, even if `kind` is `update`. "
    "Refetch the task's issue sync pair when `kinds` includes `sync`. "
    "A `bulk: true` event without `id` means read task lists in full.\n"
    "- `meeting_items`: `meeting_id`, `kind`; refetch items. `presence`: `place`; refetch presence. "
    "Explicit meeting/task subscriptions receive one `gone: true` on access loss, rechecked within 60 seconds.\n"
    "- `messages`: `id`, `conversation_id` and `message` (as a conversation page shows it), or `deleted: true`; "
    "a chat goal set, paused, met or stopped is `goal_id` and `goal`.\n"
    "- `runs`: `run_id`, `conversation_id`, `bot`, and either `output` (one step of the run: `kind`, `payload`) or "
    "`state` (`job_id`, and the job's state or the run's `state`: docs/status-and-state.md, Runs).\n"
    "- `bots`: `bot` and `status` (as `GET /api/v2/status` lists it).\n"
    "- `threads`: `thread_id`, `root_id` and `kind` (docs/dev/threads-contract.md §9); an `activity` one also carries "
    "`counters`, `message_id` (the newest message it stands for that the viewer reads), `unread` and `unread_count` "
    "(how many of the messages it stands for are unread for the viewer: add that many) and `thread` (`id`, `title`, "
    "`name`, `audience`, `root_id`, `parent_id`, `kind`, `last_message_at`, and `dm_with`/`dm_with_count` for a DM), "
    "so a list bumps its row, or adds one it does not hold, without reading it again; `pinned` carries `actor`, `pinned` and `pinned_for_everyone`; `bot_status` (to the "
    "root's readers, at most one a run step every 1 s) carries `bots` and `left_running`, the "
    "root's whole lists as `GET /api/v2/threads/{thread_id}/bot-status` gives them; `routed` carries `message_id` and `routed`.\n"
    "- `needs`: the viewer's own Needs-you `count`, `plate_count` and `items` (as `GET /api/v2/needs-you`; a mention "
    "item carries `message_id`, `conversation_id` and its thread's `root_id`), whenever anything on it may have moved. "
    "With `needs=changes`: `count`, `plate_count`, `version`, each bot's count (`bots`), each stage's count (`stages`), counts by kind (`by_kind`), "
    "task ids represented by other cards (`folded_task_ids`), and the ids `changed` and `removed` "
    "since `base` (null when more than 100 moved: read the list whole); `moved: true` when items changed places "
    "(Tico sorted the list): read the list whole. `folded_task_ids` is omitted when unchanged "
    "(keep the held set), or null when the replacement or its difference exceeds 100 ids (read the list whole); read the changed items with "
    "`GET /api/v2/needs-you?ids=`, and the whole list (or its first pages) when the version held is not "
    "`base`. `ready` then carries `needs_version`.\n"
    "- `calendar`: `calendar` (the calendar row id, `human:<id>` for time away, `google:<id>` for a Google write, "
    "the task's owner for a matter's dates), `id` and `kind` (event, away, google, due); refetch the calendar window "
    "on screen.\n"
    "- `setup`: `area` (goals, org, tools or budget) when a write may have opened or closed that "
    "setup gap; read `GET /api/v2/setup/gaps` again.\n"
    "- `letters`: `id` and `letter` (as `GET /api/v2/letters/{id}` shows it), only to readers of that record. Patch this row without rereading the list.\n"
    "- `screen`: `id`, `action`, `input` and `done`, an action from contracts/screen-actions.json the person's "
    "Assistant asks this person's open app to do (`done`: the change is made, only show it); to that person's own "
    "streams only, and only while the Assistant waits. One tab does it and reports on "
    "`POST /api/v2/screen-actions/{id}/result`.\n"
    "Also `event: ready` (`seq`: where the log stands; `build`: the web app's build served), `event: cursor` (the change number to resume from, past changes "
    "the viewer may not see), `event: reset` (the client was further behind than the log keeps, 24 hours or more than 5,000 changes: read in full), "
    "`event: expired` (sign-in no longer valid; sign in and reconnect), and a `: keepalive` comment every 15 seconds. "
    "Only what the viewer may read is sent. A stream ends after about fifteen minutes; reconnect with `after` (or the "
    "browser's own `Last-Event-ID`). People only: a bot is refused with 403."
)
EVENTS_ANSWER = {
    "description": EVENTS_DESCRIPTION,
    "x-task-event-schema": schema_ref("TaskEvent"),
    "content": {"text/event-stream": {"schema": {"type": "string"}}},
}


@dataclass(frozen=True)
class Services:
    """What the people's stream takes beyond `deps`, one per app, made where the old install stood: the store's bell,
    shared message reads, read rounds, Needs-you baselines and screens, and create_app's task readers."""

    doorbell: Doorbell
    shared: Hydrated
    served: Rounds
    starting: Baselines
    on_screen: "Screens"
    task_views: Callable[..., Any]
    task_view: Callable[..., Any]


def _services(request: Request) -> Services:
    services: Services = request.app.state.events_services
    return services


def wire(app: FastAPI, store: "Store", task_views: Callable[..., Any], task_view: Callable[..., Any]) -> None:
    """The people's stream's services on `app.state.events_services`, where the old install stood."""
    from . import screen_actions

    app.state.events_services = Services(
        doorbell=bell(store),
        shared=hydrated(store),
        served=rounds(store),
        starting=baselines(store),
        on_screen=screen_actions.screens(store),
        task_views=task_views,
        task_view=task_view,
    )


# A run step, then the people's stream.
router = api_routing.router()


@router.get(
    "/api/v2/runs/{run_id}/steps",
    **api_v2(
        "Conversations",
        "listRunSteps",
        "A run's steps in order, a page at a time, for a person who may read the run: after=<seq> resumes from a "
        "page's next_after, limit 1-200 (100). output=compact (the default) sends each step's kind, size, a "
        "starting tool call's label and a failed or interrupted tool call's status, never its contents, but the "
        "reply's own words whole; output=full sends each step whole. A step over 64 KB is always its compact signal "
        "(read it whole from GET /api/v2/runs/{run_id}/steps/{seq}), and a page stops at about 256 KB of steps. "
        "request_text (the originating prompt, at most 64 KB, request_text_clipped past that) comes on the first page "
        "(after=0); final_text (at most 64 KB, final_text_clipped past that) comes on the last page of a completed "
        "run; a reply still under an org rule's check, or a run that failed or was stopped, leaves out its words or "
        "its final_text",
        RunStepPage,
        parameters={
            "after": "A step's seq: the steps after it (a page's next_after); 0 starts at the first",
            "limit": "At most this many steps, 1 to 200",
            "output": "compact (the default) or full",
        },
        responses={
            "403": error("forbidden: a bot's token; run steps are read by people's pages"),
            "404": error("not_found: no such run, or one the caller may not read"),
        },
    ),
)
def run_output_steps(
    request: Request, run_id: str, deps: Injected, after: int = 0, limit: int = 100, output: str = "compact"
):
    """A page of a run's steps (`run_steps`), under the checks of the one-step read."""
    store, auth = deps.store, deps.auth
    who = request.state.identity
    auth.domain(who)
    if who.role not in ("human", "owner"):
        raise Problem("forbidden", "Run steps are read by people's pages", 403)
    if after < 0 or after > SEQ_MAX:
        raise Problem("after", "after is a step's seq, 0 or more", 422)
    if limit < 1 or limit > RUN_STEPS_MAX:
        raise Problem("limit", f"limit is between 1 and {RUN_STEPS_MAX}", 422)
    if output not in ("compact", "full"):
        raise Problem("output", "output is compact or full", 422)
    with store.read_transaction() as c:
        page = run_steps(c, auth, who, run_id, after, limit, compact=output == "compact")
    if page is None:
        raise Problem("not_found", "No such run", 404)
    return page


@router.get("/api/v2/runs/{run_id}/steps/{seq}")
def run_output_step(request: Request, run_id: str, seq: int, deps: Injected):
    """A run step a compact `runs` event named, whole (`run_step`)."""
    store, auth = deps.store, deps.auth
    who = request.state.identity
    auth.domain(who)
    if who.role not in ("human", "owner"):
        raise Problem("forbidden", "Run steps are read by people's pages", 403)
    with store.read() as c:
        step = run_step(c, auth, who, run_id, seq)
    if step is None:
        raise Problem("not_found", "No such run step", 404)
    return {"output": step}


@router.get(
    "/api/v2/events",
    **api_v2(
        "Live events",
        "streamEvents",
        "Server-sent events: tasks, messages, runs, bots and Needs you as they change. topics=<comma list> (default all), after=<change number> resumes, conversation=<ids> narrows messages and runs, bot=<bot ids or slugs> narrows runs and bots, meeting=<ids> filters meeting_items, place=<places> filters presence (20 each); task=<ids> and party=<actors> narrow tasks to those and to the ones those actors own or asked for, needs=changes sends Needs you as changed ids",
        answer=EVENTS_ANSWER,
    ),
)
async def events(
    request: Request,
    deps: Injected,
    topics: str | None = None,
    after: int | None = None,
    conversation: str | None = None,
    bot: str | None = None,
    needs: str | None = None,
    task: str | None = None,
    party: str | None = None,
    thread: str | None = None,
    meeting: str | None = None,
    place: str | None = None,
    output: str | None = None,
):
    """Server-sent events for people's pages: see the module docstring."""
    store, auth = deps.store, deps.auth
    services = _services(request)
    doorbell, shared, served, starting, on_screen = (
        services.doorbell,
        services.shared,
        services.served,
        services.starting,
        services.on_screen,
    )
    task_views, task_view = services.task_views, services.task_view
    who = request.state.identity
    auth.domain(who)
    # An external agent's standing token (outside a turn) follows messages and threads, filtered by C1.
    agent = who.role == "bot" and bool(who.agent) and not who.attempt_id
    if who.role not in ("human", "owner") and not agent:
        raise Problem("forbidden", "Live events are for people's pages and agents", 403)
    wanted = _list(topics, "topics") or (AGENT_TOPICS if agent else TOPICS)
    if agent and any(topic not in AGENT_TOPICS for topic in wanted):
        raise Problem("forbidden", "An agent may follow " + " and ".join(AGENT_TOPICS), 403)
    unknown = [topic for topic in wanted if topic not in TOPICS]
    if unknown:
        raise Problem("validation", "Unknown topic: " + ", ".join(unknown) + " (one of " + ", ".join(TOPICS) + ")", 422)
    conversations, bots = _list(conversation, "conversation"), _list(bot, "bot")
    tasks, parties = _list(task, "task"), _list(party, "party")
    threads_scope = _list(thread, "thread")
    meetings, places = _list(meeting, "meeting"), _list(place, "place")
    # The browser resends the last id it was given when it reconnects on its own.
    resume = request.headers.get("last-event-id", "")
    if resume.isdigit():
        after = int(resume)

    if needs not in (None, "", "list", "changes"):
        raise Problem("validation", "needs is list or changes", 422)
    held = {} if needs == "changes" and "needs" in wanted else None
    # `output=compact`: each run step as its compact signal, the reply's text whole (_step_output), what the web app
    # asks for.
    if output not in (None, "", "full", "compact"):
        raise Problem("validation", "output is full or compact", 422)

    sign_in = SignIn(auth, request.headers, who)
    standing = Standing(auth, who)
    watch = Watch(store, auth, who, meetings, tasks)

    def check():
        watch()
        try:
            sign_in()
        except Problem:
            watch.checked_at = None
            watch()
            raise

    def poll(c, snapshot, cursor):
        return read_in(
            c,
            snapshot,
            auth,
            who,
            cursor,
            topics=wanted,
            conversations=conversations,
            bots=bots,
            tasks=tasks,
            parties=parties,
            limit=ROUND_ROWS,
            task_views=task_views,
            task_view=task_view,
            needs_held=held,
            visuals=None if agent else lambda c, who, rows: V.for_reader(request.app, auth.settings, c, who, rows),
            threads_scope=threads_scope,
            shared=shared,
            meetings=meetings,
            places=places,
            watch=watch,
            compact_runs=output == "compact",
            screens=on_screen,
            recheck=standing,
        )

    def newest():
        with store.read() as c:
            return latest(c)

    # Where a stream without a Needs-you baseline starts, read before its response as always. One with a baseline
    # starts where its baseline's snapshot stands, which begins after it asked (Baselines).
    opened_at = await asyncio.to_thread(newest) if held is None else 0

    async def generate():
        # The stream opens at once: its Needs-you baseline, the one costly part of starting, comes before `ready`,
        # built once for all of this person's streams that open together (Baselines).
        yield "retry: 1000\n\n"
        if held is not None:
            try:
                now_seq, baseline = await starting.start(request.app, auth, who, task_view)
                held.update(baseline)
            except Exception:  # noqa: BLE001 - never abort the stream before ready (causes 502 / offline loop)
                _log.exception("live stream baseline build failed for %s; starting without baseline", who.actor)
                now_seq = await asyncio.to_thread(newest)
        else:
            now_seq = opened_at
        doorbell.observe(now_seq)
        cursor = after if after is not None and after >= 0 else now_seq
        leave = doorbell.reader(store)
        # The person's app is open while a stream of theirs follows `screen` (backend/screen_actions.py).
        unfollow = on_screen.follow(who.actor) if "screen" in wanted and not agent else None
        every, beat = (
            keepalive_seconds(store),
            Beat(check, executor=lambda: getattr(request.app.state, "auth_pool", None)),
        )
        try:
            yield _frame(
                None,
                "ready",
                {
                    "seq": now_seq,
                    "after": cursor,
                    "topics": list(wanted),
                    **({"needs_version": held["version"]} if held else {}),
                    **({"build": build} if (build := web_routes.build_name(store.settings)) else {}),
                },
            )
            deadline = time.monotonic() + LIFETIME_SECONDS
            quiet_since = time.monotonic()
            due = True  # the first read catches up from `after`
            read_at = gone_at = 0.0
            early = False  # the next read cuts its window short; the window runs on, so streams keep sharing rounds
            poll_failures = 0
            while True:
                # Asking costs the event loop a task group each time: once a second, not on every wake.
                if time.monotonic() - gone_at >= GONE_SECONDS:
                    if await request.is_disconnected():
                        return
                    gone_at = time.monotonic()
                generation = doorbell.generation
                if due or doorbell.latest > cursor:
                    read_at = read_at if early else time.monotonic()
                    early = False
                    try:
                        sent, next_cursor, reset, more = await served.poll(check, poll, cursor, threads_scope)
                    except Problem:
                        for topic, data in watch.drain():
                            yield _frame(None, topic, data)
                        yield "event: expired\ndata: {}\n\n"
                        return
                    except Exception:  # noqa: BLE001 - first failure resets cleanly; second closes for client backoff
                        poll_failures += 1
                        _log.exception("live stream poll failed at cursor %s (attempt %d)", cursor, poll_failures)
                        if poll_failures >= 2:
                            return
                        cursor = await asyncio.to_thread(newest)
                        yield _frame(cursor, "reset", {"seq": cursor})
                        due = False
                        doorbell.observe(cursor)
                        quiet_since = time.monotonic()
                        continue
                    poll_failures = 0
                    for topic, data in watch.drain():
                        yield _frame(None, topic, data)
                    due = more
                    if reset:
                        cursor = next_cursor
                        yield _frame(cursor, "reset", {"seq": cursor})
                        quiet_since = time.monotonic()
                    elif next_cursor != cursor:
                        # One read is one write to the socket, however many events it holds.
                        frames = "".join(_frame(seq, topic, data) for seq, topic, data in sent)
                        # The cursor moves past changes this viewer may not see, so it resumes there.
                        if not sent or sent[-1][0] != next_cursor:
                            frames += _frame(next_cursor, "cursor", {"seq": next_cursor})
                        began = time.monotonic()
                        yield frames
                        if time.monotonic() - began > STALL_SECONDS:
                            # What came meanwhile is not replayed.
                            cursor = await asyncio.to_thread(newest)
                            yield _frame(cursor, "reset", {"seq": cursor})
                            due = False
                            doorbell.observe(cursor)
                            quiet_since = time.monotonic()
                            continue
                        cursor = next_cursor
                        doorbell.observe(cursor)
                        quiet_since = time.monotonic()
                    if more:
                        continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return
                if beat.refused():
                    yield "event: expired\ndata: {}\n\n"
                    return
                # Traffic can postpone a keepalive; access checks still have their own 60-second deadline.
                watch_wait = max(0.0, 60 - (time.monotonic() - (watch.checked_at or time.monotonic())))
                wait = min(remaining, watch_wait, max(0.0, every - (time.monotonic() - quiet_since)))
                if await doorbell.wait(generation, wait):
                    # A thread page is a chat for this purpose: its messages stay prompt, inside the 1-second target,
                    # and the end of a turn in it does not wait for the window.
                    followed = (*conversations, *threads_scope)
                    window = gathered(GATHER_CHAT_SECONDS if followed else GATHER_SECONDS, read_at)
                    early = await doorbell.gather(followed, cursor, window)
                # Due whether or not the bell rang: rings for changes this viewer may not see send nothing.
                if (
                    time.monotonic() - quiet_since >= every
                    or watch_wait <= 0
                    or (watch.checked_at is not None and time.monotonic() - watch.checked_at >= 60)
                ):
                    beat.start()
                    yield ": keepalive\n\n"
                    if beat.pending:
                        await asyncio.wait({beat.pending})
                    refused = beat.refused()
                    for topic, data in watch.drain():
                        yield _frame(None, topic, data)
                    if refused:
                        yield "event: expired\ndata: {}\n\n"
                        return
                    quiet_since = time.monotonic()
        finally:
            leave()
            if unfollow:
                unfollow()

    return StreamingResponse(
        generate(), media_type="text/event-stream", headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"}
    )


# ---------------------------------------------------------------- a computer's stream

RUNNER_GATHER_SECONDS = 0.25  # one write often tells a computer two things (an assignment and its work)
RUNNER_EVENTS = "/api/v2/runners/me/events"


def runner_read(c, runner_id, actor, after, limit=BATCH):
    """What a computer is told after change `after`: (events, cursor, reset, more), each event
    (seq, data), one per kind (per attempt for voice inputs). Its own writes (a report,
    a heartbeat) only tell it about queued work, voice inputs it still needs to fetch or turns to renew. One indexed read,
    no per-row lookups."""
    c.execute("BEGIN")  # one snapshot: the bounds and the rows agree
    try:
        # A runner's token is its row: revoking the row is revoking the token, checked on every wake.
        if not c.execute("SELECT 1 FROM runners WHERE id=? AND revoked_at IS NULL", (runner_id,)).fetchone():
            raise Problem("forbidden", "This computer is no longer registered", 403)
        newest = latest(c)
        first = oldest(c)
        floor = (first - 1) if first is not None else newest
        if after > newest or after < floor:
            return [], newest, True, False
        # A voice hint goes only while this computer still holds the call's resident attempt: one written before the
        # bot moved away is skipped, and the cursor passes it like any other row.
        rows = c.execute(
            "SELECT seq,kind,bot,ref FROM changes ch WHERE topic='runner' AND seq>? AND subject_id=? "
            "AND (actor IS NOT ? OR kind IN ('work','voice_inputs','renew')) "
            f"AND (kind!='voice_inputs' OR {_VOICE_STILL_HELD}) ORDER BY seq LIMIT ?",
            (after, runner_id, actor, limit),
        ).fetchall()
        more = len(rows) >= limit
        cursor = rows[-1]["seq"] if more else newest
        kinds = {}
        for row in rows:
            if row["kind"] == "voice_inputs":
                kinds[("voice_inputs", row["ref"])] = {
                    "seq": row["seq"],
                    "kind": "voice_inputs",
                    "bots": [],
                    **json.loads(row["ref"]),
                }
                continue
            entry = kinds.setdefault(row["kind"], {"seq": row["seq"], "kind": row["kind"], "bots": []})
            entry["seq"] = row["seq"]
            if row["bot"] and row["bot"] not in entry["bots"]:
                entry["bots"].append(row["bot"])
            if row["kind"] == "screen_open" and row["ref"]:
                # The newest session asked for; the runner reads every pending one (backend/screen.py).
                entry["session_id"] = row["ref"]
        events = sorted(((entry["seq"], entry) for entry in kinds.values()), key=lambda item: item[0])
        return events, cursor, False, more
    finally:
        if c.in_transaction:
            c.rollback()


@dataclass(frozen=True)
class RunnerServices:
    """What a computer's stream takes beyond `deps`, one per app: the store's runner bell and the app's execution."""

    doorbell: RunnerDoorbell
    execution: "Execution"


def wire_runner(app: FastAPI, store: "Store", execution: "Execution") -> None:
    """A computer's stream's services on `app.state.events_runner_services`, where the old install stood."""
    app.state.events_runner_services = RunnerServices(doorbell=runner_bell(store), execution=execution)


runner_router = api_routing.router()


@runner_router.get(RUNNER_EVENTS)
async def runner_events(request: Request, deps: Injected, after: int | None = None, kind: str = ""):
    """Server-sent events for a computer: what changed for it, as hints to re-read one of its
    endpoints (`event: runner`, data with a sequence, kind and any relevant IDs). `ready` names this
    server's release; `reset` means re-read everything. Ends with `expired` once the computer is
    revoked, and on its own after RUNNER_LIFETIME_SECONDS; the runner reconnects with `after`."""
    store = deps.store
    services: RunnerServices = request.app.state.events_runner_services
    doorbell, execution = services.doorbell, services.execution
    who = request.state.identity
    if who.role != "runner":
        raise Problem("forbidden", "A registered computer is required", 403)
    resume = request.headers.get("last-event-id", "")
    if resume.isdigit():
        after = int(resume)

    def touch():
        # Contact, and the same check of the computer's row as every read: last_seen moves while the
        # stream is open, and a revoked computer's stream ends within two keepalives. The check is a read; the
        # write lock is taken only when last_seen is due (CONTACT_EVERY), not at every keepalive.
        with store.read() as c:
            due = execution.contact(c, who, check=True)
        if due:
            with store.transaction() as c:
                execution.contact(c, who)

    from . import runner_versions

    def start():
        # Only the read before the response: a due contact stamp waits for the write lock beside the stream (Beat),
        # as every keepalive's does, not ahead of it.
        with store.read() as c:
            due = execution.contact(c, who, check=True)
            # The release this runner should follow, as runners/desired names it (TRANSITIONAL_RUNNER_RELEASE).
            release = runner_versions.desired_for(c, who.runner_id, kind).get("version", "")
            return latest(c), runner_latest(c), due, release

    def poll(cursor):
        with store.read() as c:
            return runner_read(c, who.runner_id, who.actor, cursor)

    now_seq, runner_seq, contact_due, release = await asyncio.to_thread(start)
    doorbell.observe(runner_seq)
    cursor = after if after is not None and after >= 0 else now_seq

    every, beat = keepalive_seconds(store), Beat(touch)
    if contact_due:
        beat.start()  # before the response, so a client that leaves at once still leaves its contact

    async def generate():
        nonlocal cursor
        leave = doorbell.reader(store)
        try:
            yield "retry: 1000\n\n"
            yield _frame(
                None,
                "ready",
                {"seq": now_seq, "after": cursor, "release": release},
                RUNNER_EVENTS,
            )
            deadline = time.monotonic() + RUNNER_LIFETIME_SECONDS
            # Contact is due every keepalive whatever is sent, so last_seen never lapses.
            quiet_since = time.monotonic()
            due = after is not None  # a resume catches up first
            read_at = 0.0
            while True:
                if await request.is_disconnected():
                    return
                generation = doorbell.mark(who.runner_id)
                if due or doorbell.due(who.runner_id, cursor):
                    read_at = time.monotonic()
                    try:
                        sent, next_cursor, reset, more = await asyncio.to_thread(poll, cursor)
                    except Problem:
                        yield "event: expired\ndata: {}\n\n"
                        return
                    due = more
                    if reset:
                        cursor = next_cursor
                        yield _frame(cursor, "reset", {"seq": cursor}, RUNNER_EVENTS)
                    else:
                        for seq, data in sent:
                            yield _frame(seq, "runner", data, RUNNER_EVENTS)
                        cursor = max(cursor, next_cursor)
                    if more:
                        continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return
                if beat.refused():
                    yield "event: expired\ndata: {}\n\n"
                    return
                wait = min(remaining, max(0.0, every - (time.monotonic() - quiet_since)))
                if await doorbell.wait(generation, wait):
                    await asyncio.sleep(gathered(RUNNER_GATHER_SECONDS, read_at))
                # Due whether or not the bell rang: other computers' changes ring it and send this one nothing.
                if time.monotonic() - quiet_since >= every:
                    beat.start()
                    yield ": keepalive\n\n"
                    quiet_since = time.monotonic()
        finally:
            leave()

    return StreamingResponse(
        generate(), media_type="text/event-stream", headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"}
    )
