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

Delivery has no per-client polling. `Store.mutate` and `Store.write` ring an in-process doorbell
after a write that logged changes commits; one shared reader per event loop also looks for
changes every couple of seconds, for writes from other processes (the Slack gateway, the
scheduler) and from code that writes outside those two. On a ring, the streams that are due are
served together (Rounds): one thread, one snapshot and one read of the newest changes, each stream
then taking the rows after its own cursor and deciding them for its own viewer.

The write's own identity is stamped on its rows in the same transaction (`claim`), so a page
can say who changed something. Writes outside a request (the scheduler, a migration) stay
unsigned.
"""

import asyncio
import contextvars
import json
import sqlite3
import threading
import time
from bisect import bisect_right
from concurrent.futures import Future, ThreadPoolExecutor

from fastapi import Request
from fastapi.responses import StreamingResponse

from . import bot_settings as BS
from . import runs
from . import read_cache
from . import visuals as V
from . import web_routes
from .store import H, Problem, encode
from .api_contract import api_v2, ref as schema_ref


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
FALLBACK_SECONDS = 1.5  # the shared look for changes another process wrote
RUNNER_FALLBACK_SECONDS = 5  # the same for computers' streams: work another process queued waits this long at most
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
SIGN_IN_RECHECK_SECONDS = 5  # a stream's sign-in is re-checked at most this often (SignIn)
GATHER_SECONDS = 1.0  # coalesce busy teams' writes before per-viewer hydration
GATHER_CHAT_SECONDS = 0.25  # a stream following a conversation: its messages and run output stay prompt
LEAD_SECONDS = 0.02  # a ring after a quiet window waits only this long, for the rest of its request's writes


def gathered(window, read_at):
    """How long a stream waits after a ring before it reads: at most one read per `window`, but a ring after
    a quiet window is read almost at once instead of a full window later (a chat reply, a job for a computer)."""
    return max(LEAD_SECONDS, window - (_monotonic() - read_at))


BATCH = 500
TAIL_SPAN = 500  # newest changes a round of streams reads once for all of them (_Snapshot)
MAX_FILTER = 20  # conversation=, bot=, task= and party= values per stream

_NOW = "strftime('%Y-%m-%dT%H:%M:%fZ','now')"
TABLE = [
    "CREATE TABLE IF NOT EXISTS changes(seq INTEGER PRIMARY KEY AUTOINCREMENT, topic TEXT NOT NULL, "
    "kind TEXT, subject_id TEXT, ref TEXT, conversation_id TEXT, bot TEXT, actor TEXT, created_at TEXT NOT NULL)",
    "CREATE INDEX IF NOT EXISTS changes_at ON changes(created_at)",
    # A task list's version and its delta read only the tasks rows (backend/task_reads.py), among
    # far more run output.
    "CREATE INDEX IF NOT EXISTS changes_topic ON changes(topic, seq)",
]


def _row(topic, kind, subject, ref="NULL", conversation="NULL", bot="NULL", where=None):
    return (
        f"INSERT INTO changes(topic,kind,subject_id,ref,conversation_id,bot,created_at) "
        f"SELECT '{topic}','{kind}',{subject},{ref},{conversation},{bot},{_NOW}"
        + (f" WHERE {where}" if where else "")
        + ";"
    )


def _needs(kind, *actors, where=None, lists=()):
    """A `needs` row for each person among `actors` and the JSON actor `lists` (a task's readers):
    their Needs-you list may have moved."""
    people = " UNION ".join(
        [f"SELECT {actor} AS who" for actor in actors]
        + [f"SELECT value AS who FROM json_each(CASE WHEN json_valid({each}) THEN {each} END)" for each in lists]
    )
    return (
        f"INSERT INTO changes(topic,kind,subject_id,created_at) SELECT 'needs','{kind}',who,{_NOW} "
        f"FROM ({people}) WHERE who LIKE 'human:%'" + (f" AND {where}" if where else "") + ";"
    )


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
    cards.py), so an open page of it reads its sidebar again; who may see the bot is checked as for its status."""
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


def _own(who):
    """The person a stream's stage orders are for: `who` signed in as themselves, or None for anyone acting for them
    (an agent, Agent Ops, their Assistant, a view), whose stream is sent none (needs_order.person_of)."""
    from . import needs_order

    return needs_order.person_of(who)


def _changed(*columns):
    return " OR ".join(f"OLD.{column} IS NOT NEW.{column}" for column in columns)


# The task a visit is of, and the person a requirement names, as SQL for a trigger's body.
_VISIT_TASK = "(SELECT task_id FROM visits WHERE id={visit})"
_ASKED = "(SELECT person_id FROM requirements WHERE id={req})"


def _task_parties(task):
    """The SQL of the people a task's change reaches in Needs you: its owner, assignee and requester."""
    return tuple(
        f"(SELECT {column} FROM tasks WHERE id={task})" for column in ("owner_id", "assignee_id", "requester_id")
    )


# A WHEN that is true when any column of its table changed. ensure() fills it in from PRAGMA table_info, so a
# column added later is covered without a change here, and the trigger is rebuilt because its SQL changed.
_ANY_COLUMN = "__any_column_changed__"


FAN_CAP = 100  # more tasks than this in one change: one `bulk` row, and lists read in full

# A message that moves its thread's row for its readers: not a carrier, which a page does not show (contract §9).
_NOT_CARRIER = (
    "NEW.conversation_id IS NOT NULL AND "
    "COALESCE(json_extract(CASE WHEN json_valid(NEW.refs) THEN NEW.refs END,'$.carries'),'')=''"
)


def _fan(kind, ids, whole=None):
    """A `tasks` row for each task id `ids` (a SELECT of one column, `id`) yields: a change to something many tasks
    show, such as a tag. Past FAN_CAP tasks, one `bulk` row instead: per-task rows would be hundreds of events to every
    open page, each task loaded per viewer, where one full read of the list costs less. `whole` (the same kind of
    SELECT) is what is counted against FAN_CAP when it is more than `ids`."""
    found = f"(SELECT id FROM ({ids}) WHERE id IS NOT NULL)"
    counted = f"(SELECT id FROM ({whole}) WHERE id IS NOT NULL)" if whole else found
    many = f"(SELECT count(*) FROM (SELECT 1 FROM {counted} LIMIT {FAN_CAP + 1}))>{FAN_CAP}"
    if whole:
        many += f" AND EXISTS(SELECT 1 FROM {found})"
    return (
        f"INSERT INTO changes(topic,kind,subject_id,created_at) SELECT 'tasks','{kind}',id,{_NOW} FROM {found} "
        f"WHERE NOT {many};"
        f"INSERT INTO changes(topic,kind,created_at) SELECT 'tasks','bulk',{_NOW} WHERE {many};"
    )


def _meeting_links(task):
    return (
        "INSERT INTO changes(topic,kind,subject_id,ref,created_at) "
        f"SELECT 'meeting_items','links',meeting_id,meeting_id,{_NOW} "
        f"FROM meeting_task_links WHERE task_id={task};"
    )


def _item_task_refs(task, column="result_ref"):
    return (
        "INSERT INTO changes(topic,kind,subject_id,ref,created_at) "
        f"SELECT DISTINCT 'meeting_items','links',meeting_id,meeting_id,{_NOW} "
        f"FROM meeting_items WHERE {column}={task};"
    )


_MEETING_ACCESS = "OLD.review_state IS NOT NEW.review_state OR OLD.owner IS NOT NEW.owner OR " + " OR ".join(
    f"json_extract(OLD.metadata,'$.{key}') IS NOT json_extract(NEW.metadata,'$.{key}')"
    for key in ('private', 'participants', 'calendar', 'audience', 'audience_emails')
)


# Who could read a task before this write: its parties and privacy, kept on the row when they
# change (and on a delete), so a delta read says `gone` only to someone who could have seen it. Its status rides
# along (and a status change keeps a snapshot too), so a reader who could see the task before and can now gets
# `was: {owner, status}` to move it between the lists they hold. A person assignee reads a private task too, so the
# assignee comes last, where a six-part snapshot logged before it was kept still parses.
_WAS_ON = ("owner_id", "requester_id", "private", "readers", "pipeline_id", "status", "assignee_id")
_WAS = f"json_array({','.join('OLD.' + column for column in _WAS_ON)})"  # task_reads._could_read
_MEDIA = ("width", "height", "thumb_blob_id", "poster_blob_id")
_MEDIA_TASKS = (
    "SELECT task_id AS id FROM task_assets WHERE blob_id=NEW.blob_id UNION SELECT f.task_id "
    "FROM bot_file_versions v JOIN bot_files f ON f.id=v.file_id WHERE v.blob_id=NEW.blob_id"
)
_RUN_CONVERSATION = (
    "(SELECT m.conversation_id FROM attempts a JOIN jobs j ON j.id=a.job_id "
    "JOIN messages m ON m.id=j.message_id WHERE a.id={aid})"
)
# A task's people whose Needs you a change of the task may move: its assignee is on its ladder (waiting_on.person_for).
_PARTIES = ("owner_id", "requester_id", "assignee_id")


def _letters_for_source(kind, *ids):
    """Bounded indexed lookup: a source with many letters invalidates the outbox once."""
    found = (
        "SELECT DISTINCT letter_id FROM letter_sources WHERE source_type='"
        + kind
        + "' AND source_id IN ("
        + ",".join(ids)
        + f") LIMIT {FAN_CAP + 1}"
    )
    many = f"(SELECT count(*) FROM ({found}))>{FAN_CAP}"
    return (
        "INSERT INTO changes(topic,kind,subject_id,created_at) "
        f"SELECT 'letters','access',letter_id,{_NOW} FROM ({found}) WHERE NOT {many};"
        f"INSERT INTO changes(topic,kind,created_at) SELECT 'letters','invalidate',{_NOW} WHERE {many};"
    )


def _letters_for_task(task):
    return _letters_for_source("task", task)


def _letters_for_thread(thread, root):
    return _letters_for_source("thread", thread, root)


# (trigger name, event, table, WHEN or None, body). One list, so a new source is one more line. A table that does not exist is
# skipped, and a trigger whose definition changed is replaced at the next start.
TRIGGERS = [
    ("changes_letters_insert", "INSERT", "letters", None, _row("letters", "insert", "NEW.id")),
    ("changes_letters_update", "UPDATE", "letters", None, _row("letters", "update", "NEW.id")),
    (
        "changes_task_letters_access",
        "UPDATE",
        "tasks",
        _changed("private", "readers", *_PARTIES),
        _letters_for_task("NEW.id"),
    ),
    ("changes_task_letters_delete", "DELETE", "tasks", None, _letters_for_task("OLD.id")),
    ("changes_roles_letters_insert", "INSERT", "task_roles", None, _letters_for_task("NEW.task_id")),
    ("changes_roles_letters_delete", "DELETE", "task_roles", None, _letters_for_task("OLD.task_id")),
    (
        "changes_thread_letters_access",
        "UPDATE",
        "conversations",
        _changed("audience", "audience_group_id", "participants", "owner_id"),
        _letters_for_thread("NEW.id", "COALESCE(NEW.root_id,NEW.id)"),
    ),
    (
        "changes_members_letters_insert",
        "INSERT",
        "thread_members",
        None,
        _letters_for_thread("NEW.thread_id", "(SELECT COALESCE(root_id,id) FROM conversations WHERE id=NEW.thread_id)"),
    ),
    (
        "changes_members_letters_delete",
        "DELETE",
        "thread_members",
        None,
        _letters_for_thread("OLD.thread_id", "(SELECT COALESCE(root_id,id) FROM conversations WHERE id=OLD.thread_id)"),
    ),
    (
        "changes_meeting_items_insert",
        "INSERT",
        "meeting_items",
        None,
        _row("meeting_items", "items", "NEW.id", ref="NEW.meeting_id"),
    ),
    (
        "changes_meeting_items_update",
        "UPDATE",
        "meeting_items",
        _ANY_COLUMN,
        _row("meeting_items", "items", "NEW.id", ref="NEW.meeting_id"),
    ),
    (
        "changes_meetings_access",
        "UPDATE",
        "meetings",
        _MEETING_ACCESS,
        _row("meeting_items", "access", "NEW.id", ref="NEW.id"),
    ),
    (
        "changes_media_access",
        "UPDATE",
        "media_control",
        _changed("deleted_at"),
        _row("meeting_items", "access", "NEW.meeting_id", ref="NEW.meeting_id"),
    ),
    (
        "changes_meetings_link_access",
        "UPDATE",
        "meetings",
        _MEETING_ACCESS,
        _fan("meetings", "SELECT task_id AS id FROM meeting_task_links WHERE meeting_id=NEW.id"),
    ),
    (
        "changes_media_link_access",
        "UPDATE",
        "media_control",
        _changed("deleted_at"),
        _fan("meetings", "SELECT task_id AS id FROM meeting_task_links WHERE meeting_id=NEW.meeting_id"),
    ),
    (
        "changes_meeting_task_links_insert",
        "INSERT",
        "meeting_task_links",
        None,
        _row("tasks", "meetings", "NEW.task_id", ref="NEW.meeting_id")
        + _row("meeting_items", "links", "NEW.id", ref="NEW.meeting_id"),
    ),
    (
        "changes_meeting_task_links_delete",
        "DELETE",
        "meeting_task_links",
        None,
        _row("tasks", "meetings", "OLD.task_id", ref="OLD.meeting_id")
        + _row("meeting_items", "links", "OLD.id", ref="OLD.meeting_id"),
    ),
    (
        "changes_task_meeting_access",
        "UPDATE",
        "tasks",
        _changed("owner_id", "requester_id", "assignee_id", "private", "readers"),
        _meeting_links("NEW.id"),
    ),
    ("changes_roles_meeting_insert", "INSERT", "task_roles", None, _meeting_links("NEW.task_id")),
    ("changes_roles_meeting_delete", "DELETE", "task_roles", None, _meeting_links("OLD.task_id")),
    (
        "changes_item_task_access",
        "UPDATE",
        "tasks",
        _changed("owner_id", "requester_id", "assignee_id", "private", "readers"),
        _item_task_refs("NEW.id"),
    ),
    ("changes_item_roles_insert", "INSERT", "task_roles", None, _item_task_refs("NEW.task_id")),
    ("changes_item_roles_delete", "DELETE", "task_roles", None, _item_task_refs("OLD.task_id")),
    (
        "changes_proposal_task_access",
        "UPDATE",
        "tasks",
        _changed("owner_id", "requester_id", "assignee_id", "private", "readers"),
        _item_task_refs("NEW.id", "proposed_task_id"),
    ),
    ("changes_proposal_roles_insert", "INSERT", "task_roles", None, _item_task_refs("NEW.task_id", "proposed_task_id")),
    ("changes_proposal_roles_delete", "DELETE", "task_roles", None, _item_task_refs("OLD.task_id", "proposed_task_id")),
    # Calendar (backend/modules/channels/calendar/calendar_api.py): a Tico event, an attendee's reply, a person's time away. The row names the
    # calendar row (or `human:<id>` for time away); a reader refetches the window it shows. A Google write adds its
    # own row (calendar_api._record_google): Google itself pushes nothing.
    *(
        (
            f"changes_calendar_events_{event.lower()}",
            event,
            "calendar_events",
            None,
            _row("calendar", "event", "NEW.id", ref="NEW.calendar_id"),
        )
        for event in ("INSERT", "UPDATE")
    ),
    *(
        (
            f"changes_calendar_attendees_{event.lower()}",
            event,
            "calendar_event_attendees",
            None,
            _row(
                "calendar",
                "event",
                f"{side}.calendar_event_id",
                ref=f"(SELECT calendar_id FROM calendar_events WHERE id={side}.calendar_event_id)",
            ),
        )
        for event, side in (("INSERT", "NEW"), ("UPDATE", "NEW"), ("DELETE", "OLD"))
    ),
    *(
        (
            f"changes_calendar_absences_{event.lower()}",
            event,
            "absences",
            None,
            _row("calendar", "away", f"{side}.id", ref=f"'human:'||{side}.human_id"),
        )
        for event, side in (("INSERT", "NEW"), ("UPDATE", "NEW"), ("DELETE", "OLD"))
    ),
    (
        "changes_presences_insert",
        "INSERT",
        "presences",
        None,
        _row("presence", "changed", "NEW.place", ref="NEW.place"),
    ),
    (
        "changes_presences_delete",
        "DELETE",
        "presences",
        None,
        _row("presence", "changed", "OLD.place", ref="OLD.place"),
    ),
    (
        "changes_tasks_insert",
        "INSERT",
        "tasks",
        None,
        _row("tasks", "insert", "NEW.id") + _needs("task", *("NEW." + p for p in _PARTIES), lists=("NEW.readers",)),
    ),
    (
        "changes_tasks_update",
        "UPDATE",
        "tasks",
        None,
        _row(
            "tasks",
            "update",
            "NEW.id",
            # A task's pipeline is part of who reads it (a private pipeline), so a change of it keeps a snapshot too.
            ref=f"CASE WHEN {_changed(*_WAS_ON)} THEN {_WAS} END",
        )
        + _needs(
            "task",
            *("OLD." + p for p in _PARTIES),
            *("NEW." + p for p in _PARTIES),
            lists=("OLD.readers", "NEW.readers"),
        ),
    ),
    (
        "changes_tasks_delete",
        "DELETE",
        "tasks",
        None,
        _row("tasks", "delete", "OLD.id", ref=_WAS)
        + _needs("task", *("OLD." + p for p in _PARTIES), lists=("OLD.readers",)),
    ),
    ("changes_task_links_insert", "INSERT", "task_links", None, _row("tasks", "link", "NEW.task_id")),
    # Only a write that changes a column: a rewrite with the same values wakes no stream (a worktree heartbeat did this
    # every few minutes per closed task).
    ("changes_task_links_update", "UPDATE", "task_links", _ANY_COLUMN, _row("tasks", "link", "NEW.task_id")),
    ("changes_task_links_delete", "DELETE", "task_links", None, _row("tasks", "link", "OLD.task_id")),
    # A relation (parent, related, duplicate, follow-up) changes how both ends show.
    (
        "changes_task_relations_insert",
        "INSERT",
        "task_relations",
        None,
        _row("tasks", "relation", "NEW.from_task") + _row("tasks", "relation", "NEW.to_task"),
    ),
    (
        "changes_task_relations_update",
        "UPDATE",
        "task_relations",
        None,
        _row("tasks", "relation", "NEW.from_task") + _row("tasks", "relation", "NEW.to_task"),
    ),
    (
        "changes_task_relations_delete",
        "DELETE",
        "task_relations",
        None,
        _row("tasks", "relation", "OLD.from_task") + _row("tasks", "relation", "OLD.to_task"),
    ),
    # Who is on a ticket (developers, reviewers, QA) changes who it waits on, so every board follows it.
    (
        "changes_task_roles_insert",
        "INSERT",
        "task_roles",
        None,
        _row("tasks", "roles", "NEW.task_id") + _needs("task", "NEW.actor"),
    ),
    (
        "changes_task_roles_delete",
        "DELETE",
        "task_roles",
        None,
        _row("tasks", "roles", "OLD.task_id") + _needs("task", "OLD.actor"),
    ),
    # The rest of what a task's row in a list shows: its tags, files and cover and routine.
    ("changes_task_tags_insert", "INSERT", "task_tags", None, _row("tasks", "tags", "NEW.task_id")),
    ("changes_task_tags_delete", "DELETE", "task_tags", None, _row("tasks", "tags", "OLD.task_id")),
    # A task's matter (backend/risk.py): the facts its full view shows.
    ("changes_matters_insert", "INSERT", "matters", None, _row("tasks", "matter", "NEW.task_id")),
    ("changes_matters_update", "UPDATE", "matters", None, _row("tasks", "matter", "NEW.task_id")),
    ("changes_matters_delete", "DELETE", "matters", None, _row("tasks", "matter", "OLD.task_id")),
    # A matter's own dates (backend/rule_due.py, rule_due_dates.task_id) and their marks: the Risk page re-reads them.
    (
        "changes_rule_due_dates_insert",
        "INSERT",
        "rule_due_dates",
        "NEW.task_id IS NOT NULL",
        _row("tasks", "obligations", "NEW.task_id"),
    ),
    (
        "changes_rule_due_dates_update",
        "UPDATE",
        "rule_due_dates",
        "OLD.task_id IS NOT NULL OR NEW.task_id IS NOT NULL",
        _row("tasks", "obligations", "OLD.task_id", where="OLD.task_id IS NOT NULL")
        + _row(
            "tasks", "obligations", "NEW.task_id", where="NEW.task_id IS NOT NULL AND NEW.task_id IS NOT OLD.task_id"
        ),
    ),
    *(
        (
            f"changes_rule_due_status_{op.lower()}",
            op,
            "rule_due_status",
            None,
            _row(
                "tasks",
                "obligations",
                f"(SELECT task_id FROM rule_due_dates WHERE id={rec}.due_date_id)",
                where=f"(SELECT task_id FROM rule_due_dates WHERE id={rec}.due_date_id) IS NOT NULL",
            ),
        )
        for op, rec in (("INSERT", "NEW"), ("UPDATE", "NEW"), ("DELETE", "OLD"))
    ),
    (
        "changes_tags_update",
        "UPDATE",
        "tags",
        None,
        _fan("tags", "SELECT task_id AS id FROM task_tags WHERE tag_id=NEW.id"),
    ),
    ("changes_task_assets_insert", "INSERT", "task_assets", None, _row("tasks", "files", "NEW.task_id")),
    ("changes_task_assets_delete", "DELETE", "task_assets", None, _row("tasks", "files", "OLD.task_id")),
    (
        "changes_page_links_insert",
        "INSERT",
        "page_links",
        "NEW.target LIKE 'task:%'",
        _row("tasks", "files", "substr(NEW.target,6)", "NEW.page_id"),
    ),
    (
        "changes_page_links_delete",
        "DELETE",
        "page_links",
        "OLD.target LIKE 'task:%'",
        _row("tasks", "files", "substr(OLD.target,6)", "OLD.page_id"),
    ),
    (
        "changes_pins_insert",
        "INSERT",
        "pins",
        None,
        _row("tasks", "files", "substr(NEW.place,6)", where="NEW.place LIKE 'task:%'"),
    ),
    (
        "changes_pins_delete",
        "DELETE",
        "pins",
        None,
        _row("tasks", "files", "substr(OLD.place,6)", where="OLD.place LIKE 'task:%'"),
    ),
    (
        "changes_bot_files_insert",
        "INSERT",
        "bot_files",
        "NEW.task_id IS NOT NULL",
        _row("tasks", "files", "NEW.task_id"),
    ),
    (
        "changes_bot_files_update",
        "UPDATE",
        "bot_files",
        f"(NEW.task_id IS NOT NULL OR OLD.task_id IS NOT NULL) AND ({_changed('task_id', 'archived', 'current_version', 'mime', 'locator')})",
        _fan("files", "SELECT NEW.task_id AS id UNION SELECT OLD.task_id"),
    ),
    # The media pass writes blob_media for every blob, most of them on no task: only a size, a
    # thumbnail or a poster (what a task's cover shows) is looked up, by index.
    (
        "changes_blob_media_insert",
        "INSERT",
        "blob_media",
        " OR ".join(f"NEW.{column} IS NOT NULL" for column in _MEDIA),
        _fan("files", _MEDIA_TASKS),
    ),
    ("changes_blob_media_update", "UPDATE", "blob_media", _changed(*_MEDIA), _fan("files", _MEDIA_TASKS)),
    (
        "changes_schedule_occurrences_insert",
        "INSERT",
        "schedule_occurrences",
        "NEW.task_id IS NOT NULL",
        _row("tasks", "routine", "NEW.task_id"),
    ),
    # The engine's tables (backend/task_engine.py): a task's row changes only on a move, a reassign or a field edit,
    # so an answer, an ask, a snooze, a sub-task or the ladder reaching a person logs the task here, and moves the
    # Needs-you list of its people and of whoever the ask names.
    (
        "changes_visits_insert",
        "INSERT",
        "visits",
        None,
        _row("tasks", "visit", "NEW.task_id") + _needs("task", *_task_parties("NEW.task_id"), "NEW.person_id"),
    ),
    (
        "changes_visits_update",
        "UPDATE",
        "visits",
        _changed("level", "person_id", "late_told_at", "late_person_at", "left_at"),
        _row("tasks", "visit", "NEW.task_id")
        + _needs("task", *_task_parties("NEW.task_id"), "OLD.person_id", "NEW.person_id"),
    ),
    (
        "changes_answers_insert",
        "INSERT",
        "answers",
        None,
        _row("tasks", "answer", _VISIT_TASK.format(visit="NEW.visit_id"))
        + _needs(
            "ask", *_task_parties(_VISIT_TASK.format(visit="NEW.visit_id")), _ASKED.format(req="NEW.requirement_id")
        ),
    ),
    (
        "changes_answers_update",
        "UPDATE",
        "answers",
        _ANY_COLUMN,
        _row("tasks", "answer", _VISIT_TASK.format(visit="NEW.visit_id"))
        + _needs(
            "ask", *_task_parties(_VISIT_TASK.format(visit="NEW.visit_id")), _ASKED.format(req="NEW.requirement_id")
        ),
    ),
    (
        "changes_requirements_insert",
        "INSERT",
        "requirements",
        "NEW.visit_id IS NOT NULL",
        _row("tasks", "ask", _VISIT_TASK.format(visit="NEW.visit_id"))
        + _needs("ask", *_task_parties(_VISIT_TASK.format(visit="NEW.visit_id")), "NEW.person_id"),
    ),
    (
        "changes_requirements_update",
        "UPDATE",
        "requirements",
        f"NEW.visit_id IS NOT NULL AND ({_ANY_COLUMN})",
        _row("tasks", "ask", _VISIT_TASK.format(visit="NEW.visit_id"))
        + _needs("ask", *_task_parties(_VISIT_TASK.format(visit="NEW.visit_id")), "OLD.person_id", "NEW.person_id"),
    ),
    (
        "changes_snoozes_insert",
        "INSERT",
        "snoozes",
        None,
        _row("tasks", "snooze", "NEW.task_id") + _needs("task", *_task_parties("NEW.task_id")),
    ),
    (
        "changes_snoozes_update",
        "UPDATE",
        "snoozes",
        _ANY_COLUMN,
        _row("tasks", "snooze", "NEW.task_id") + _needs("task", *_task_parties("NEW.task_id")),
    ),
    # A person's snooze of one ask (backend/ask_snoozes.py) moves their own Needs you, and nobody else's.
    ("changes_ask_snoozes_insert", "INSERT", "ask_snoozes", None, _needs("snooze", "NEW.person_id")),
    (
        "changes_ask_snoozes_update",
        "UPDATE",
        "ask_snoozes",
        _ANY_COLUMN,
        _needs("snooze", "OLD.person_id", "NEW.person_id"),
    ),
    ("changes_ask_snoozes_delete", "DELETE", "ask_snoozes", None, _needs("snooze", "OLD.person_id")),
    # A bot's ❓ (backend/question_marks.py) moves the Needs you of the person it is for, and of whoever it was given
    # from, and the task whose chat it is on. Its glyph moves with the message's refs (changes_messages_update).
    (
        "changes_question_marks_insert",
        "INSERT",
        "question_marks",
        None,
        _row("tasks", "question", "NEW.task_id", where="NEW.task_id <> ''") + _needs("question", "NEW.person_id"),
    ),
    (
        "changes_question_marks_update",
        "UPDATE",
        "question_marks",
        _ANY_COLUMN,
        _row("tasks", "question", "NEW.task_id", where="NEW.task_id <> ''")
        + _needs("question", "OLD.person_id", "NEW.person_id"),
    ),
    (
        "changes_links_insert",
        "INSERT",
        "links",
        None,
        _row("tasks", "filed", "NEW.from_task_id") + _row("tasks", "filed", "NEW.to_task_id"),
    ),
    (
        "changes_links_delete",
        "DELETE",
        "links",
        None,
        _row("tasks", "filed", "OLD.from_task_id") + _row("tasks", "filed", "OLD.to_task_id"),
    ),
    (
        "changes_messages_insert",
        "INSERT",
        "messages",
        None,
        _row("messages", "insert", "NEW.id", conversation="NEW.conversation_id")
        + _row(
            "threads",
            "activity",
            "NEW.conversation_id",
            ref="NEW.id",
            conversation="NEW.conversation_id",
            where=_NOT_CARRIER,
        ),
    ),
    # Delivery and read receipts move on every message a bot takes; they are not a change to show.
    (
        "changes_messages_update",
        "UPDATE",
        "messages",
        _changed(
            "body", "refs", "kind", "answered_by_id", "edited_at", "deleted_at", "conversation_id", "superseded_at"
        ),
        _row("messages", "update", "NEW.id", conversation="NEW.conversation_id")
        + _row(
            "threads",
            "activity",
            "NEW.conversation_id",
            ref="NEW.id",
            conversation="NEW.conversation_id",
            where=f"({_changed('deleted_at')}) AND {_NOT_CARRIER}",
        ),
    ),
    (
        "changes_messages_delete",
        "DELETE",
        "messages",
        None,
        _row("messages", "delete", "OLD.id", conversation="OLD.conversation_id"),
    ),
    # A person's Needs you list moves when a thread item reaches them or its delivery changes state (read, held,
    # capped), when they read a thread (their follower's read point), and when a write held for review is created or
    # decided. A `needs` row says only that the list may have moved: the list is read again from its marks.
    (
        "changes_message_deliveries_insert",
        "INSERT",
        "message_deliveries",
        "NEW.mode<>'none'",
        _needs("thread", "NEW.recipient"),
    ),
    (
        "changes_message_deliveries_update",
        "UPDATE",
        "message_deliveries",
        f"NEW.mode<>'none' AND {_changed('state')}",
        _needs("thread", "NEW.recipient"),
    ),
    # Named apart from the threads topic's own read trigger below (changes_thread_followers_update): two specs under one
    # name would replace each other on every boot.
    (
        "changes_thread_followers_needs",
        "UPDATE",
        "thread_followers",
        _changed("last_read_seq"),
        _needs("thread", "NEW.actor"),
    ),
    ("changes_org_rule_holds_insert", "INSERT", "org_rule_holds", None, _needs("hold", "NEW.reviewer", "NEW.author")),
    (
        "changes_org_rule_holds_update",
        "UPDATE",
        "org_rule_holds",
        _changed("state"),
        _needs("hold", "NEW.reviewer", "NEW.author"),
    ),
    (
        "changes_chat_goals_insert",
        "INSERT",
        "chat_goals",
        None,
        _row("messages", "goal", "NEW.id", conversation="NEW.conversation_id", bot="NEW.bot"),
    ),
    (
        "changes_chat_goals_update",
        "UPDATE",
        "chat_goals",
        None,
        _row("messages", "goal", "NEW.id", conversation="NEW.conversation_id", bot="NEW.bot"),
    ),
    (
        "changes_attempt_events_insert",
        "INSERT",
        "attempt_events",
        None,
        _row(
            "runs",
            "output",
            "NEW.attempt_id",
            ref="NEW.id",
            conversation=_RUN_CONVERSATION.format(aid="NEW.attempt_id"),
            bot="(SELECT bot_id FROM attempts WHERE id=NEW.attempt_id)",
        )
        # Status projections also change before the bot has written a stored status. They are global
        # bot changes, independent of which conversation the viewer currently follows.
        + _row(
            "bots",
            "status",
            "(SELECT bot_id FROM attempts WHERE id=NEW.attempt_id)",
            bot="(SELECT bot_id FROM attempts WHERE id=NEW.attempt_id)",
            where="NEW.kind='status' AND json_type(NEW.payload,'$.waiting') IS NOT NULL",
        ),
    ),
    (
        "changes_attempts_insert",
        "INSERT",
        "attempts",
        None,
        _row("runs", "attempt", "NEW.id", conversation=_RUN_CONVERSATION.format(aid="NEW.id"), bot="NEW.bot_id"),
    ),
    # A lease renewed is not a change; a run starting, finishing or failing is.
    (
        "changes_attempts_update",
        "UPDATE",
        "attempts",
        _changed("state"),
        _row("runs", "attempt", "NEW.id", conversation=_RUN_CONVERSATION.format(aid="NEW.id"), bot="NEW.bot_id")
        + _row(
            "bots",
            "status",
            "NEW.bot_id",
            bot="NEW.bot_id",
            where="EXISTS (SELECT 1 FROM attempt_events WHERE attempt_id=NEW.id AND kind='status' "
            "AND json_type(payload,'$.waiting') IS NOT NULL)",
        ),
    ),
    (
        "changes_jobs_insert",
        "INSERT",
        "jobs",
        None,
        _row(
            "runs",
            "job",
            "NEW.attempt_id",
            ref="NEW.message_id",
            conversation="(SELECT conversation_id FROM messages WHERE id=NEW.message_id)",
            bot="NEW.bot_id",
        ),
    ),
    (
        "changes_jobs_update",
        "UPDATE",
        "jobs",
        _changed("state", "attempt_id"),
        _row(
            "runs",
            "job",
            "NEW.attempt_id",
            ref="NEW.message_id",
            conversation="(SELECT conversation_id FROM messages WHERE id=NEW.message_id)",
            bot="NEW.bot_id",
        ),
    ),
    ("changes_bot_status_insert", "INSERT", "bot_status", None, _row("bots", "status", "NEW.bot", bot="NEW.bot")),
    (
        "changes_bot_status_update",
        "UPDATE",
        "bot_status",
        _changed("state", "focus", "task_id", "changed_at", "last_result", "next_due_at", "open_tasks", "needs_human"),
        _row("bots", "status", "NEW.bot", bot="NEW.bot"),
    ),
    ("changes_bots_update", "UPDATE", "bots", _changed("state"), _row("bots", "state", "NEW.id", bot="NEW.id")),
    ("changes_bot_control_insert", "INSERT", "bot_control", None, _row("bots", "control", "NEW.bot", bot="NEW.bot")),
    ("changes_bot_control_update", "UPDATE", "bot_control", None, _row("bots", "control", "NEW.bot", bot="NEW.bot")),
    ("changes_bot_control_delete", "DELETE", "bot_control", None, _row("bots", "control", "OLD.bot", bot="OLD.bot")),
]

# ---------------------------------------------------------------- what a computer is told
#
# A runner used to ask a dozen endpoints on timers whether anything was new for it, and almost
# every answer was no. The same log now carries `runner` rows: one per computer a write concerns,
# its id as the subject, naming which of the computer's reads to repeat. A row carries a kind and
# only IDs, never a value (`GET /api/v2/runners/me/events`,
# runner-rs/src/events.rs).
RUNNER_KINDS = (
    "work",
    "assignments",
    "credentials",
    "config",
    "repositories",
    "worktrees",
    "restart",
    "logins",
    "harness_actions",
    "credential_imports",
    "subscription_refresh",
    "screen_open",
    "voice_inputs",
    "browser_exit",
    "pushed",  # only to a computer that takes it (backend/github.py tell_pushed)
    "importers",  # only to a computer that takes relay hints (RELAY_HINTS; backend/modules/channels/calls/meeting_importers.py)
)
# A computer that advertises this capability is told when its meeting importers change (`importers`), and trusts the
# `config` rows below to cover the company config its harness relay reads (the Gateway connection too:
# backend/gateway_connection.py _write). It then reads both every few minutes only, not every minute
# (runner-rs/src/events.rs relays_pushed).
RELAY_HINTS = "relay_hints_v1"
_BOT_RUNNER = "SELECT runner_id AS rid FROM assignments WHERE bot={bot}"
# Credentials and repositories are rare company-wide changes: every computer re-reads its share.
_ALL_RUNNERS = "SELECT id AS rid FROM runners WHERE revoked_at IS NULL"
_TASK_COMPUTERS = "SELECT computer_id AS rid FROM task_links WHERE task_id={task} AND kind='worktree'"
_REFRESH_RUNNER = (
    "SELECT substr(NEW.key,22,instr(substr(NEW.key,22),':')-1) AS rid WHERE NEW.key LIKE 'subscription-refresh:%'"
)
# A Claude plan's week asked of one computer (subscription_refresh.request_plan_read, key `subscription-usage:{sid}`):
# that computer is told while the read is asked, so it polls at once and not on its backup timer, after the read lapsed.
_PLAN_READ_RUNNER = (
    "SELECT json_extract(NEW.value,'$.request.runner_id') AS rid "
    "WHERE json_extract(NEW.value,'$.request.state')='requested'"
)
_PLAN_READ = "NEW.key LIKE 'subscription-usage:%' AND json_valid(NEW.value)"
_MIGRATIONS = "NEW.key IN ('credential-file-migration-v1','credential-file-migration-v2-hub')"
_WORKTREE_LINK = "{row}.kind IN ('worktree','pr')"


def _tell(kind, runners, bot="NULL"):
    """A `runner` row of `kind` for each computer `runners` (a SELECT of one column, `rid`) yields."""
    return (
        f"INSERT INTO changes(topic,kind,subject_id,bot,created_at) SELECT DISTINCT 'runner','{kind}',rid,{bot},{_NOW} "
        f"FROM ({runners}) WHERE rid IS NOT NULL AND rid<>'';"
    )


def _bot_runner(kind, bot):
    return _tell(kind, _BOT_RUNNER.format(bot=bot), bot)


ALL_RUNNERS = _ALL_RUNNERS
# The computers among two ids (`?`, `?`) that take relay hints (RELAY_HINTS): an older one would read every endpoint
# again for a kind it does not know, and polls on its own anyway.
HINTED_RUNNERS = (
    "SELECT id AS rid FROM runners_with_state WHERE id IN (?,?) AND revoked_at IS NULL "
    f"AND '{RELAY_HINTS}' IN (SELECT value FROM json_each(capabilities))"
)


def tell_runners(c, kind, runners, params=()):
    """A `runner` row of `kind` for each computer `runners` (a SELECT of one column, `rid`, taking `params`) yields:
    the statement the change-log triggers run (`_tell`), written by the code that made the change, in its transaction.
    A request's commit rings the computers' streams; a write outside one is found within RUNNER_FALLBACK_SECONDS."""
    c.execute(_tell(kind, runners), params)


# A call's resident attempt while it still holds the bot's voice job: attached to the call, leased, and on the bot's
# current assignment. Checked when a hint is written and again when it is sent, so a computer the bot has since moved
# away from is not told about the call.
_VOICE_HOLDER = (
    "FROM calls v JOIN live_meeting_bots b ON b.meeting_id=v.live_meeting_id "
    "JOIN jobs j ON j.id=b.voice_job JOIN attempts a ON a.id=j.attempt_id "
    "JOIN assignments s ON s.bot=b.bot AND s.runner_id=a.runner_id AND s.generation=a.generation "
)
_VOICE_HELD = (
    "v.state='live' AND v.ending_at IS NULL AND a.state IN ('leased','running') "
    f"AND a.stop_requested_at IS NULL AND a.lease_until>{_NOW}"
)
# Only a computer that said it takes the hint (voice_inputs_v1) gets one; any other keeps its own 400 ms poll.
_QUEUE_VOICE_INPUTS = (
    "INSERT INTO changes(topic,kind,subject_id,ref,created_at) "
    f"SELECT 'runner','voice_inputs',a.runner_id,json_object('attempt_id',a.id,'call_id',v.id),{_NOW} "
    + _VOICE_HOLDER
    + "JOIN runners r ON r.id=a.runner_id AND r.revoked_at IS NULL JOIN runner_states p ON p.runner_id=r.id "
    + f"WHERE v.id=? AND b.bot=? AND {_VOICE_HELD} "
    + "AND 'voice_inputs_v1' IN (SELECT value FROM json_each(p.capabilities))"
)
_VOICE_STILL_HELD = (
    f"EXISTS(SELECT 1 {_VOICE_HOLDER}WHERE a.id=json_extract(ch.ref,'$.attempt_id') "
    f"AND v.id=json_extract(ch.ref,'$.call_id') AND a.runner_id=ch.subject_id AND {_VOICE_HELD})"
)


def queue_voice_inputs(c, store, call_id, bot):
    """Wake the computer running this bot's resident voice session to read its inputs (a new turn, or its turn
    ended): written in the caller's transaction."""
    inserted = c.execute(_QUEUE_VOICE_INPUTS, (call_id, bot))
    if inserted.rowcount:
        seq = inserted.lastrowid
        # Transcription and the voice ticker write outside a request's change-log wrapper.
        c.after_commit.append(lambda: runner_bell(store).observe(seq))


RUNNER_TRIGGERS = [
    # Work for a bot this computer runs: a job queued or requeued (a lapsed lease), the bot resumed or undrained.
    ("changes_runner_jobs_insert", "INSERT", "jobs", "NEW.state='queued'", _bot_runner("work", "NEW.bot_id")),
    (
        "changes_runner_jobs_update",
        "UPDATE",
        "jobs",
        "NEW.state='queued' AND OLD.state IS NOT 'queued'",
        _bot_runner("work", "NEW.bot_id"),
    ),
    # A wake preset's held job let go (backend/wake_presets.py tick).
    (
        "changes_runner_jobs_released",
        "UPDATE",
        "jobs",
        "NEW.state='queued' AND OLD.held=1 AND NEW.held=0",
        _bot_runner("work", "NEW.bot_id"),
    ),
    (
        "changes_runner_bots_update",
        "UPDATE",
        "bots",
        _changed("state"),
        _bot_runner("work", "NEW.id") + _bot_runner("assignments", "NEW.id"),
    ),
    ("changes_runner_bot_control_update", "UPDATE", "bot_control", None, _bot_runner("work", "NEW.bot")),
    # A usage limit lifted (its reset passed, or Try now): the held jobs are claimable again.
    (
        "changes_runner_bot_status_update",
        "UPDATE",
        "bot_status",
        "OLD.state='limited' AND NEW.state IS NOT 'limited'",
        _bot_runner("work", "NEW.bot"),
    ),
    ("changes_runner_bot_control_delete", "DELETE", "bot_control", None, _bot_runner("work", "OLD.bot")),
    # A chat goal set, replaced, paused, stopped or edited: the bot's running turn reads its goal again at once
    # (runner-rs/src/drive.rs compares the id and updated_at). `work` naming the bot, the notice that also tells a running
    # turn a follow-up was queued for it; a runner too old to read the bot asks for new work, not for everything.
    ("changes_runner_chat_goals_insert", "INSERT", "chat_goals", None, _bot_runner("work", "NEW.bot")),
    (
        "changes_runner_chat_goals_update",
        "UPDATE",
        "chat_goals",
        _changed("id", "updated_at", "status"),
        _bot_runner("work", "NEW.bot"),
    ),
    ("changes_runner_chat_goals_delete", "DELETE", "chat_goals", None, _bot_runner("work", "OLD.bot")),
    # Which bots it runs, and how they are configured (runners/assignments carries the config).
    (
        "changes_runner_assignments_insert",
        "INSERT",
        "assignments",
        None,
        _tell("assignments", "SELECT NEW.runner_id AS rid", "NEW.bot")
        + _tell("work", "SELECT NEW.runner_id AS rid", "NEW.bot"),
    ),
    (
        "changes_runner_assignments_update",
        "UPDATE",
        "assignments",
        _changed("runner_id", "generation"),
        _tell("assignments", "SELECT OLD.runner_id AS rid UNION SELECT NEW.runner_id", "NEW.bot")
        + _tell("work", "SELECT NEW.runner_id AS rid", "NEW.bot"),
    ),
    (
        "changes_runner_assignments_delete",
        "DELETE",
        "assignments",
        None,
        _tell("assignments", "SELECT OLD.runner_id AS rid", "OLD.bot"),
    ),
    (
        "changes_runner_bot_config_update",
        "UPDATE",
        "bot_config",
        _changed("owner_id", "team"),
        _bot_runner("assignments", "NEW.bot"),
    ),
    # Onboarding marked complete (or begun): the work it held is claimable now, so the computer claims at once rather
    # than on its next poll.
    (
        "changes_runner_bot_onboarding_update",
        "UPDATE",
        "bot_config",
        _changed("onboarding_state"),
        _bot_runner("assignments", "NEW.bot") + _bot_runner("work", "NEW.bot"),
    ),
    # Its declared settings (backend/bot_settings.py): any setting, not the row's write time.
    ("changes_runner_bot_settings_insert", "INSERT", "bot_settings", None, _bot_runner("assignments", "NEW.bot_id")),
    (
        "changes_runner_bot_settings_update",
        "UPDATE",
        "bot_settings",
        _changed(*BS.COLUMNS, "extra"),
        _bot_runner("assignments", "NEW.bot_id"),
    ),
    # A bot's selected connection changes its assignment and readiness even while its old login is signed out.
    (
        "changes_runner_subscription_insert",
        "INSERT",
        "subscription_assignments",
        "NEW.scope='bot'",
        _bot_runner("assignments", "NEW.target") + _bot_runner("work", "NEW.target"),
    ),
    (
        "changes_runner_subscription_update",
        "UPDATE",
        "subscription_assignments",
        f"NEW.scope='bot' AND {_changed('profile')}",
        _bot_runner("assignments", "NEW.target") + _bot_runner("work", "NEW.target"),
    ),
    (
        "changes_runner_subscription_delete",
        "DELETE",
        "subscription_assignments",
        "OLD.scope='bot'",
        _bot_runner("assignments", "OLD.target") + _bot_runner("work", "OLD.target"),
    ),
    # The names of the credentials its bots are granted, and the one-time move of secrets files.
    (
        "changes_runner_credential_grants_insert",
        "INSERT",
        "credential_grants",
        None,
        _tell("credentials", _ALL_RUNNERS),
    ),
    (
        "changes_runner_credential_grants_update",
        "UPDATE",
        "credential_grants",
        _changed("revoked_at", "subject"),
        _tell("credentials", _ALL_RUNNERS),
    ),
    (
        "changes_runner_credential_grants_delete",
        "DELETE",
        "credential_grants",
        None,
        _tell("credentials", _ALL_RUNNERS),
    ),
    # Not a service row (backend/credentials.py SERVICE): no computer is ever handed one, and a subscription's value
    # (one, refreshed by a turn's Codex login) would otherwise send every computer to fetch its credentials again.
    (
        "changes_runner_credentials_insert",
        "INSERT",
        "credentials",
        "NEW.kind<>'service'",
        _tell("credentials", _ALL_RUNNERS),
    ),
    (
        "changes_runner_credentials_update",
        "UPDATE",
        "credentials",
        # A new value too: a model key replaced for every computer is fetched again at once (runner-rs/src/signin.rs).
        f"NEW.kind<>'service' AND ({_changed('env')} OR OLD.ciphertext IS NOT NEW.ciphertext)",
        _tell("credentials", _ALL_RUNNERS),
    ),
    (
        "changes_runner_credentials_delete",
        "DELETE",
        "credentials",
        "OLD.kind<>'service'",
        _tell("credentials", _ALL_RUNNERS),
    ),
    # The company's AI providers (backend/providers.py): a computer installs what is enabled.
    (
        "changes_runner_providers_insert",
        "INSERT",
        "registry_metadata",
        "NEW.key='providers'",
        _tell("config", _ALL_RUNNERS),
    ),
    (
        "changes_runner_providers_update",
        "UPDATE",
        "registry_metadata",
        "NEW.key='providers'",
        _tell("config", _ALL_RUNNERS),
    ),
    ("changes_runner_migration_insert", "INSERT", "registry_metadata", _MIGRATIONS, _tell("credentials", _ALL_RUNNERS)),
    ("changes_runner_migration_update", "UPDATE", "registry_metadata", _MIGRATIONS, _tell("credentials", _ALL_RUNNERS)),
    (
        "changes_runner_refresh_insert",
        "INSERT",
        "registry_metadata",
        "NEW.key LIKE 'subscription-refresh:%'",
        _tell("subscription_refresh", _REFRESH_RUNNER),
    ),
    (
        "changes_runner_refresh_update",
        "UPDATE",
        "registry_metadata",
        "NEW.key LIKE 'subscription-refresh:%'",
        _tell("subscription_refresh", _REFRESH_RUNNER),
    ),
    (
        "changes_runner_plan_read_insert",
        "INSERT",
        "registry_metadata",
        _PLAN_READ,
        _tell("subscription_refresh", _PLAN_READ_RUNNER),
    ),
    (
        "changes_runner_plan_read_update",
        "UPDATE",
        "registry_metadata",
        _PLAN_READ,
        _tell("subscription_refresh", _PLAN_READ_RUNNER),
    ),
    (
        "changes_runner_imports_insert",
        "INSERT",
        "credential_imports",
        "NEW.state='requested'",
        _bot_runner("credential_imports", "NEW.bot"),
    ),
    (
        "changes_runner_imports_update",
        "UPDATE",
        "credential_imports",
        "NEW.state='requested' AND OLD.state IS NOT 'requested'",
        _bot_runner("credential_imports", "NEW.bot"),
    ),
    # Repositories its bots may read: a bot's own list, or the company's.
    ("changes_runner_repo_access_insert", "INSERT", "bot_repo_access", None, _bot_runner("repositories", "NEW.bot")),
    ("changes_runner_repo_access_update", "UPDATE", "bot_repo_access", None, _bot_runner("repositories", "NEW.bot")),
    ("changes_runner_repo_access_delete", "DELETE", "bot_repo_access", None, _bot_runner("repositories", "OLD.bot")),
    ("changes_runner_repositories_insert", "INSERT", "repositories", None, _tell("repositories", _ALL_RUNNERS)),
    (
        "changes_runner_repositories_update",
        "UPDATE",
        "repositories",
        _changed("enabled", "default_branch", "setup_command", "full_name"),
        _tell("repositories", _ALL_RUNNERS),
    ),
    ("changes_runner_repositories_delete", "DELETE", "repositories", None, _tell("repositories", _ALL_RUNNERS)),
    # A worktree action (remove, restore) comes due with its links or its pull requests. One due because its
    # task closed rides on the next heartbeat (at least once a minute): a trigger on tasks reading task_links
    # would break any migration that rebuilds task_links.
    (
        "changes_runner_task_links_insert",
        "INSERT",
        "task_links",
        _WORKTREE_LINK.format(row="NEW"),
        _tell("worktrees", _TASK_COMPUTERS.format(task="NEW.task_id")),
    ),
    (
        "changes_runner_task_links_update",
        "UPDATE",
        "task_links",
        f"({_WORKTREE_LINK.format(row='NEW')} OR {_WORKTREE_LINK.format(row='OLD')}) AND {_ANY_COLUMN}",
        _tell("worktrees", _TASK_COMPUTERS.format(task="NEW.task_id") + " UNION SELECT OLD.computer_id"),
    ),
    (
        "changes_runner_task_links_delete",
        "DELETE",
        "task_links",
        _WORKTREE_LINK.format(row="OLD"),
        _tell("worktrees", _TASK_COMPUTERS.format(task="OLD.task_id") + " UNION SELECT OLD.computer_id"),
    ),
    # Sign-ins, harness installs and quota reads a person asked this computer for, and Restart.
    ("changes_runner_logins_insert", "INSERT", "model_logins", None, _tell("logins", "SELECT NEW.runner_id AS rid")),
    ("changes_runner_logins_update", "UPDATE", "model_logins", None, _tell("logins", "SELECT NEW.runner_id AS rid")),
    (
        "changes_runner_harness_insert",
        "INSERT",
        "runner_harness_actions",
        None,
        _tell("harness_actions", "SELECT NEW.runner_id AS rid"),
    ),
    (
        "changes_runner_harness_update",
        "UPDATE",
        "runner_harness_actions",
        None,
        _tell("harness_actions", "SELECT NEW.runner_id AS rid"),
    ),
    # The owner turned a model CLI on or off on a computer: its runner reads the choices with its harness actions.
    (
        "changes_runner_harness_choice_insert",
        "INSERT",
        "runner_harness_choices",
        None,
        _tell("harness_actions", "SELECT NEW.runner_id AS rid"),
    ),
    (
        "changes_runner_harness_choice_update",
        "UPDATE",
        "runner_harness_choices",
        None,
        _tell("harness_actions", "SELECT NEW.runner_id AS rid"),
    ),
    (
        "changes_runner_restart",
        "UPDATE",
        "runners",
        "NEW.restart_requested_at IS NOT NULL AND OLD.restart_requested_at IS NULL",
        _tell("restart", "SELECT NEW.id AS rid"),
    ),
]
TRIGGERS += RUNNER_TRIGGERS

# Threads (docs/dev/threads-contract.md §9): `subject_id` and `conversation_id` are the thread id. A message's change
# writes `activity` (in the messages triggers above), for a sidebar that follows no conversation; `counters` is written
# only when a message is not the cause (a migration or a repair).
_ATTENTION_WHERE = (
    "NEW.thread_id IS NOT NULL AND NEW.recipient LIKE 'human:%' AND NEW.state IN ('pending','delivered','capped')"
)
# A delivery that leaves the needs-you set (pending to read, say) is a change to that set too.
_ATTENTION_CHANGE_WHERE = (
    "NEW.thread_id IS NOT NULL AND NEW.recipient LIKE 'human:%' "
    "AND (NEW.state IN ('pending','delivered','capped') OR OLD.state IN ('pending','delivered','capped'))"
)
# `bot_status` (backend/thread_bot_status.py): the status rows of a root may have moved. Written for the root of an open
# wake a person's message gave a bot, of a run, of a bot's post where it had one, and of every open wake of a bot whose
# claim refusal, state or pause moved. A run's step writes one only when the root had none in the last second.
_OPEN_WAKE = (
    "recipient LIKE 'bot:%' AND mode IN ('queue','steer') AND state IN ('pending','delivered','capped') "
    "AND cause='human'"
)  # word for word migration 0068's message_deliveries_open_bots
_MESSAGE_ROOT = (
    "(SELECT COALESCE(t.root_id,t.id) FROM messages m JOIN conversations t ON t.id=m.conversation_id WHERE m.id={mid})"
)
_RUN_ROOT = (
    "(SELECT COALESCE(t.root_id,t.id) FROM attempts a JOIN jobs j ON j.id=a.job_id JOIN messages m "
    "ON m.id=j.message_id JOIN conversations t ON t.id=m.conversation_id WHERE a.id={aid})"
)
_STATUS_QUIET = (
    "NOT EXISTS (SELECT 1 FROM changes WHERE topic='threads' AND kind='bot_status' AND subject_id=r "
    "AND created_at>strftime('%Y-%m-%dT%H:%M:%fZ','now','-1 seconds'))"
)


def _bot_status(root, where=None):
    """A `bot_status` row for the root `root` (an SQL expression), when it is a thread and `where` (on `r`) holds."""
    return (
        f"INSERT INTO changes(topic,kind,subject_id,conversation_id,created_at) SELECT 'threads','bot_status',r,r,"
        f"{_NOW} FROM (SELECT {root} AS r) WHERE r IS NOT NULL" + (f" AND {where}" if where else "") + ";"
    )


def _bot_status_roots(recipient):
    """A `bot_status` row for each root where `recipient` (a bot actor, as SQL) has an open wake, fifty at most."""
    return (
        f"INSERT INTO changes(topic,kind,subject_id,conversation_id,created_at) SELECT 'threads','bot_status',"
        f"root_id,root_id,{_NOW} FROM (SELECT DISTINCT root_id FROM message_deliveries WHERE {_OPEN_WAKE} "
        f"AND recipient={recipient} AND root_id IS NOT NULL LIMIT 50);"
    )


THREAD_TRIGGERS = [
    (
        "changes_threads_bot_status_deliveries_insert",
        "INSERT",
        "message_deliveries",
        "NEW.recipient LIKE 'bot:%' AND NEW.mode IN ('queue','steer') AND NEW.cause='human'",
        _bot_status("NEW.root_id"),
    ),
    (
        "changes_threads_bot_status_deliveries_update",
        "UPDATE",
        "message_deliveries",
        f"NEW.recipient LIKE 'bot:%' AND NEW.cause='human' AND ({_changed('state', 'mode')}) "
        "AND (NEW.mode IN ('queue','steer') OR OLD.mode IN ('queue','steer'))",
        _bot_status("NEW.root_id"),
    ),
    (
        "changes_threads_bot_status_posts",
        "INSERT",
        "messages",
        f"NEW.sender_id LIKE 'bot:%' AND {_NOT_CARRIER}",
        _bot_status(
            _MESSAGE_ROOT.format(mid="NEW.id"),
            f"EXISTS (SELECT 1 FROM message_deliveries WHERE root_id=r AND {_OPEN_WAKE} AND recipient=NEW.sender_id)",
        ),
    ),
    (
        "changes_threads_bot_status_attempts_insert",
        "INSERT",
        "attempts",
        None,
        _bot_status(_RUN_ROOT.format(aid="NEW.id")),
    ),
    (
        "changes_threads_bot_status_attempts_update",
        "UPDATE",
        "attempts",
        _changed("state"),
        _bot_status(_RUN_ROOT.format(aid="NEW.id")),
    ),
    (
        "changes_threads_bot_status_jobs",
        "UPDATE",
        "jobs",
        _changed("state"),
        _bot_status(_MESSAGE_ROOT.format(mid="NEW.message_id")),
    ),
    # A thought is a step too: it moves the chat's "Thinking" line, so it wakes the status like a tool or a message.
    (
        "changes_threads_bot_status_steps",
        "INSERT",
        "attempt_events",
        "NEW.kind IN ('tool','message') OR (NEW.kind='delta' AND json_extract(NEW.payload,'$.delta_kind')='thought')",
        _bot_status(_RUN_ROOT.format(aid="NEW.attempt_id"), _STATUS_QUIET),
    ),
    (
        "changes_threads_bot_status_refusals_insert",
        "INSERT",
        "registry_metadata",
        "NEW.key LIKE 'queue-refusal:%'",
        _bot_status_roots("'bot:'||substr(NEW.key,15)"),
    ),
    (
        "changes_threads_bot_status_refusals_update",
        "UPDATE",
        "registry_metadata",
        "NEW.key LIKE 'queue-refusal:%' AND json_extract(CASE WHEN json_valid(OLD.value) THEN OLD.value END,'$.reason') "
        "IS NOT json_extract(CASE WHEN json_valid(NEW.value) THEN NEW.value END,'$.reason')",
        _bot_status_roots("'bot:'||substr(NEW.key,15)"),
    ),
    (
        "changes_threads_bot_status_refusals_delete",
        "DELETE",
        "registry_metadata",
        "OLD.key LIKE 'queue-refusal:%'",
        _bot_status_roots("'bot:'||substr(OLD.key,15)"),
    ),
    ("changes_threads_bot_status_bots", "UPDATE", "bots", _changed("state"), _bot_status_roots("'bot:'||NEW.id")),
    (
        "changes_threads_bot_status_control",
        "UPDATE",
        "bot_control",
        _changed("draining"),
        _bot_status_roots("'bot:'||NEW.bot"),
    ),
    (
        "changes_threads_routed",
        "INSERT",
        "message_routes",
        None,
        _row("threads", "routed", "NEW.thread_id", ref="NEW.message_id", conversation="NEW.thread_id"),
    ),
    (
        "changes_threads_routed_update",
        "UPDATE",
        "message_routes",
        _changed("bot_ids"),
        _row("threads", "routed", "NEW.thread_id", ref="NEW.message_id", conversation="NEW.thread_id"),
    ),
    (
        "changes_threads_insert",
        "INSERT",
        "conversations",
        None,
        _row("threads", "created", "NEW.id", conversation="NEW.id", where="NEW.parent_id IS NULL")
        + _row("threads", "sub_thread", "NEW.id", conversation="NEW.id", where="NEW.parent_id IS NOT NULL"),
    ),
    (
        "changes_threads_update",
        "UPDATE",
        "conversations",
        _changed("subject", "archived_at", "audience", "audience_group_id", "closed_at"),
        _row("threads", "renamed", "NEW.id", conversation="NEW.id", where=_changed("subject"))
        + _row(
            "threads",
            "archived",
            "NEW.id",
            conversation="NEW.id",
            where="OLD.archived_at IS NULL AND NEW.archived_at IS NOT NULL",
        )
        + _row(
            "threads",
            "unarchived",
            "NEW.id",
            conversation="NEW.id",
            where="OLD.archived_at IS NOT NULL AND NEW.archived_at IS NULL",
        )
        + _row("threads", "audience", "NEW.id", conversation="NEW.id", where=_changed("audience", "audience_group_id")),
    ),
    (
        "changes_thread_members_insert",
        "INSERT",
        "thread_members",
        None,
        _row("threads", "members", "NEW.thread_id", ref="NEW.actor", conversation="NEW.thread_id"),
    ),
    (
        "changes_thread_members_delete",
        "DELETE",
        "thread_members",
        None,
        _row("threads", "members", "OLD.thread_id", ref="OLD.actor", conversation="OLD.thread_id"),
    ),
    (
        "changes_message_reactions_insert",
        "INSERT",
        "message_reactions",
        None,
        _row(
            "threads",
            "reactions",
            "(SELECT conversation_id FROM messages WHERE id=NEW.message_id)",
            ref="NEW.message_id",
            conversation="(SELECT conversation_id FROM messages WHERE id=NEW.message_id)",
        ),
    ),
    (
        "changes_message_reactions_delete",
        "DELETE",
        "message_reactions",
        None,
        _row(
            "threads",
            "reactions",
            "(SELECT conversation_id FROM messages WHERE id=OLD.message_id)",
            ref="OLD.message_id",
            conversation="(SELECT conversation_id FROM messages WHERE id=OLD.message_id)",
        ),
    ),
    (
        "changes_thread_followers_insert",
        "INSERT",
        "thread_followers",
        None,
        _row("threads", "read", "NEW.thread_id", ref="NEW.actor", conversation="NEW.thread_id"),
    ),
    (
        "changes_thread_followers_update",
        "UPDATE",
        "thread_followers",
        _changed("last_read_seq", "following", "notify"),
        _row("threads", "read", "NEW.thread_id", ref="NEW.actor", conversation="NEW.thread_id"),
    ),
    # `attention` (a person's needs-you set moved) and `capped` (a root's loop-guard count moved). A wake to a bot is
    # nobody's attention, so only a human recipient's delivery counts; a read or a follow moves the reader's own set.
    (
        "changes_threads_attention_deliveries_insert",
        "INSERT",
        "message_deliveries",
        None,
        _row(
            "threads",
            "attention",
            "NEW.thread_id",
            ref="NEW.recipient",
            conversation="NEW.thread_id",
            where=_ATTENTION_WHERE,
        )
        + _row(
            "threads",
            "capped",
            "NEW.root_id",
            conversation="NEW.root_id",
            where="NEW.state='capped' AND NEW.root_id IS NOT NULL",
        ),
    ),
    (
        "changes_threads_attention_deliveries_update",
        "UPDATE",
        "message_deliveries",
        _changed("state"),
        _row(
            "threads",
            "attention",
            "NEW.thread_id",
            ref="NEW.recipient",
            conversation="NEW.thread_id",
            where=_ATTENTION_CHANGE_WHERE,
        )
        + _row(
            "threads",
            "capped",
            "NEW.root_id",
            conversation="NEW.root_id",
            where="(OLD.state='capped' OR NEW.state='capped') AND NEW.root_id IS NOT NULL",
        ),
    ),
    (
        "changes_threads_attention_followers",
        "UPDATE",
        "thread_followers",
        _changed("last_read_seq", "following"),
        _row("threads", "attention", "NEW.thread_id", ref="NEW.actor", conversation="NEW.thread_id"),
    ),
    # `pinned` (backend/thread_rail.py): a reader's own pin goes only to that reader (`ref`), a pin for everyone (no
    # `ref`) to everyone who reads the thread.
    (
        "changes_thread_pins_insert",
        "INSERT",
        "thread_pins",
        None,
        _row("threads", "pinned", "NEW.thread_id", ref="NEW.actor", conversation="NEW.thread_id"),
    ),
    (
        "changes_thread_pins_update",
        "UPDATE",
        "thread_pins",
        _changed("pinned"),
        _row("threads", "pinned", "NEW.thread_id", ref="NEW.actor", conversation="NEW.thread_id"),
    ),
    (
        "changes_thread_pins_delete",
        "DELETE",
        "thread_pins",
        None,
        _row("threads", "pinned", "OLD.thread_id", ref="OLD.actor", conversation="OLD.thread_id"),
    ),
    (
        "changes_threads_pinned",
        "UPDATE",
        "conversations",
        _changed("pinned_for_everyone_at"),
        _row("threads", "pinned", "NEW.id", conversation="NEW.id"),
    ),
]
TRIGGERS += THREAD_TRIGGERS

# Setup gaps (backend/setup_gaps.py): a write that may open or close one rings `setup` with the area, and a page that
# shows setup marks reads GET /api/v2/setup/gaps again. Each fires only when the gap can move (the first or the last
# row of its kind), so building a market of hundreds of entities rings once.
_MARKET_TASK = "NEW.owner_id='bot:librarian' AND NEW.title LIKE 'Set up the market map%'"


def _setup(area):
    return _row("setup", area, f"'{area}'")


SETUP_TRIGGERS = [
    (
        "changes_setup_entities_insert",
        "INSERT",
        "entities",
        "NEW.status='active' AND NOT EXISTS (SELECT 1 FROM entities WHERE status='active' AND id<>NEW.id)",
        _setup("market"),
    ),
    (
        "changes_setup_entities_update",
        "UPDATE",
        "entities",
        "OLD.status IS NOT NEW.status AND 'active' IN (OLD.status, NEW.status)",
        _setup("market"),
    ),
    ("changes_setup_entities_delete", "DELETE", "entities", "OLD.status='active'", _setup("market")),
    ("changes_setup_market_pages_insert", "INSERT", "market_pages", "NEW.seeded=0", _setup("market")),
    ("changes_setup_market_pages_update", "UPDATE", "market_pages", "OLD.seeded IS NOT NEW.seeded", _setup("market")),
    ("changes_setup_market_pages_delete", "DELETE", "market_pages", "OLD.seeded=0", _setup("market")),
    ("changes_setup_market_docs_insert", "INSERT", "market_docs", "NEW.seeded=0", _setup("market")),
    ("changes_setup_market_docs_update", "UPDATE", "market_docs", "OLD.seeded IS NOT NEW.seeded", _setup("market")),
    ("changes_setup_market_docs_delete", "DELETE", "market_docs", "OLD.seeded=0", _setup("market")),
    (
        "changes_setup_market_docs_archive",
        "UPDATE",
        "docs",
        "OLD.archived IS NOT NEW.archived AND NEW.id IN (SELECT doc_id FROM market_docs)",
        _setup("market"),
    ),
    ("changes_setup_market_task_insert", "INSERT", "tasks", _MARKET_TASK, _setup("market")),
    (
        "changes_setup_market_task_update",
        "UPDATE",
        "tasks",
        "OLD.status IS NOT NEW.status AND " + _MARKET_TASK,
        _setup("market"),
    ),
    ("changes_setup_strategy_insert", "INSERT", "strategy_versions", None, _setup("strategy")),
    (
        "changes_setup_strategy_update",
        "UPDATE",
        "strategy_versions",
        "(OLD.summary='') IS NOT (NEW.summary='')",
        _setup("strategy"),
    ),
    ("changes_setup_brand_draft_insert", "INSERT", "brand_drafts", None, _setup("strategy")),
    ("changes_setup_brand_draft_update", "UPDATE", "brand_drafts", "OLD.body IS NOT NEW.body", _setup("strategy")),
    ("changes_setup_brand_versions_insert", "INSERT", "brand_versions", None, _setup("strategy")),
    (
        "changes_setup_goals_insert",
        "INSERT",
        "goals",
        "NOT EXISTS (SELECT 1 FROM goals WHERE id<>NEW.id)",
        _setup("goals"),
    ),
    ("changes_setup_goals_delete", "DELETE", "goals", "NOT EXISTS (SELECT 1 FROM goals)", _setup("goals")),
    ("changes_setup_bots_insert", "INSERT", "bots", None, _setup("org")),
    (
        "changes_setup_bots_update",
        "UPDATE",
        "bots",
        "(OLD.state IN ('archived','planned')) IS NOT (NEW.state IN ('archived','planned'))",
        _setup("org"),
    ),
    ("changes_setup_bots_delete", "DELETE", "bots", None, _setup("org")),
    (
        "changes_setup_tools_insert",
        "INSERT",
        "tools",
        "NOT EXISTS (SELECT 1 FROM tools WHERE id<>NEW.id)",
        _setup("tools"),
    ),
    ("changes_setup_tools_delete", "DELETE", "tools", "NOT EXISTS (SELECT 1 FROM tools)", _setup("tools")),
    ("changes_setup_budget_insert", "INSERT", "budget_nodes", "NEW.scope='company'", _setup("budget")),
    ("changes_setup_budget_delete", "DELETE", "budget_nodes", "OLD.scope='company'", _setup("budget")),
]
TRIGGERS += SETUP_TRIGGERS

# Tables (and `table.column`s) a trigger's body reads besides its own: without them it is skipped,
# so a write never fails on a table this install does not have.
NEEDS = {
    "changes_setup_market_docs_archive": ("market_docs",),
    "changes_tags_update": ("task_tags",),
    "changes_rule_due_dates_insert": ("rule_due_dates.task_id",),
    "changes_rule_due_dates_update": ("rule_due_dates.task_id",),
    "changes_rule_due_status_insert": ("rule_due_dates.task_id",),
    "changes_rule_due_status_update": ("rule_due_dates.task_id",),
    "changes_rule_due_status_delete": ("rule_due_dates.task_id",),
    "changes_blob_media_insert": ("task_assets", "bot_files", "bot_file_versions"),
    "changes_blob_media_update": ("task_assets", "bot_files", "bot_file_versions"),
    "changes_messages_update": ("messages.superseded_at",),
    "changes_runner_task_links_insert": ("task_links.computer_id",),
    "changes_runner_task_links_update": ("task_links.computer_id",),
    "changes_runner_task_links_delete": ("task_links.computer_id",),
    "changes_runner_restart": ("runners.restart_requested_at",),
    "changes_threads_insert": ("conversations.parent_id",),
    "changes_threads_pinned": ("conversations.pinned_for_everyone_at",),
    "changes_threads_update": (
        "conversations.archived_at",
        "conversations.audience",
        "conversations.audience_group_id",
    ),
    "changes_threads_bot_status_posts": ("message_deliveries", "conversations.root_id"),
    "changes_threads_bot_status_attempts_insert": ("jobs", "messages", "conversations.root_id"),
    "changes_threads_bot_status_attempts_update": ("jobs", "messages", "conversations.root_id"),
    "changes_threads_bot_status_jobs": ("messages", "conversations.root_id"),
    "changes_threads_bot_status_steps": ("attempts", "jobs", "messages", "conversations.root_id"),
    "changes_threads_bot_status_refusals_insert": ("message_deliveries",),
    "changes_threads_bot_status_refusals_update": ("message_deliveries",),
    "changes_threads_bot_status_refusals_delete": ("message_deliveries",),
    "changes_threads_bot_status_bots": ("message_deliveries",),
    "changes_threads_bot_status_control": ("message_deliveries", "bot_control.draining"),
}
# #118's first cut, replaced by `changes`.
_RETIRED = [
    "task_changes_insert",
    "task_changes_update",
    "task_changes_delete",
    "task_changes_link_insert",
    "task_changes_link_update",
    "task_changes_link_delete",
    # The ask triggers (step 6d): asks are question tasks now, and no message is written as an ask.
    "changes_task_asks_insert",
    "changes_task_asks_update",
]


def _trigger_sql(name, event, table, when, body):
    return f"CREATE TRIGGER {name} AFTER {event} ON {table}" + (f" WHEN {when}" if when else "") + f" BEGIN {body} END"


for _name in (
    "changes_meetings_link_access",
    "changes_media_link_access",
    "changes_task_meeting_access",
    "changes_roles_meeting_insert",
    "changes_roles_meeting_delete",
):
    NEEDS[_name] = (*NEEDS.get(_name, ()), "meeting_task_links")


for _name in (
    "changes_calendar_attendees_insert",
    "changes_calendar_attendees_update",
    "changes_calendar_attendees_delete",
):
    NEEDS[_name] = ("calendar_events",)


for _name in ("changes_proposal_task_access", "changes_proposal_roles_insert", "changes_proposal_roles_delete"):
    NEEDS[_name] = ("meeting_items.proposed_task_id",)
for _name in ("changes_item_task_access", "changes_item_roles_insert", "changes_item_roles_delete"):
    NEEDS[_name] = ("meeting_items",)


for _name in (
    "changes_task_letters_access",
    "changes_task_letters_delete",
    "changes_roles_letters_insert",
    "changes_roles_letters_delete",
    "changes_thread_letters_access",
    "changes_members_letters_insert",
    "changes_members_letters_delete",
):
    NEEDS[_name] = ("letter_sources", "conversations.root_id", "conversations.audience")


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
        if when and _ANY_COLUMN in when:
            when = when.replace(_ANY_COLUMN, _changed(*sorted(table_columns(table))))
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


def claim(c, since, actor):
    """Sign the changes a write made with who made it, and return the newest change number (None
    when the write logged nothing). The write holds the database's write lock from `mark` to
    here, so every row after `since` is its own."""
    if since is None:
        return None
    if actor:
        c.execute("UPDATE changes SET actor=? WHERE seq>? AND actor IS NULL", (str(actor), since))
    newest = c.execute("SELECT COALESCE(MAX(seq),0) FROM changes").fetchone()[0]
    if newest <= since:
        return None
    logged = Logged(newest)
    logged.runner = c.execute("SELECT MAX(seq) FROM changes WHERE topic='runner' AND seq>?", (since,)).fetchone()[0]
    return logged


class Logged(int):
    """The newest change number a write logged; `runner` is its newest `runner` row, if it made one."""

    runner = None


def ring(store, seq):
    """After a commit that logged changes: wake the open streams, and the computers' only when the
    write logged something for a computer, so run output never wakes a runner's stream."""
    if seq:
        bell(store).ring(seq)
        if getattr(seq, "runner", None):
            runner_bell(store).ring(seq.runner)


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


def sweep(store, now=None, batch=5000):
    """Drop changes older than the log keeps, in short transactions."""
    cutoff = H.shift(now or H.now(), hours=-KEEP_HOURS)
    deleted = 0
    while True:
        with store.transaction() as c:
            removed = c.execute(
                "DELETE FROM changes WHERE seq IN (SELECT seq FROM changes WHERE created_at<? LIMIT ?)", (cutoff, batch)
            ).rowcount
        deleted += removed
        if removed < batch:
            return deleted


_polls, _polls_lock = None, threading.Lock()


def _poll_threads():
    global _polls
    if _polls is None:
        with _polls_lock:
            if _polls is None:
                _polls = ThreadPoolExecutor(max_workers=POLL_THREADS, thread_name_prefix="events-read")
    return _polls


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
        with self.store.read() as c:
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
                if c.in_transaction:
                    c.rollback()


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
        self.generation = 0
        self.latest = 0

    def ring(self, seq=None):
        with self._lock:
            if seq is not None and seq > self.latest:
                self.latest = seq
            self.generation += 1
            waiters = list(self._waiters)
        for loop, event in waiters:
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:  # a loop that has closed
                pass

    def observe(self, seq):
        """A newer change number seen by a read; rings if it is news."""
        if seq > self.latest:
            self.ring(seq)

    async def wait(self, generation, timeout):
        """Until the next ring after `generation`, or `timeout` seconds. True when rung."""
        if self.generation != generation:
            return True
        entry = (asyncio.get_running_loop(), asyncio.Event())
        with self._lock:
            self._waiters.add(entry)
        try:
            if self.generation != generation:
                return True
            await asyncio.wait_for(entry[1].wait(), timeout)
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
                    self.observe(await asyncio.to_thread(look))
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


def runner_bell(store):
    """The doorbell for `runner` rows only: its `latest` is the newest of them, so a runner's
    stream sleeps through every other change."""
    existing = getattr(store, "runner_bell", None)
    if existing is None:
        existing = store.runner_bell = Doorbell(runner_latest, RUNNER_FALLBACK_SECONDS)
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
    its turn, and on a busy server each costs milliseconds of waiting; outside a snapshot nothing is kept."""
    from .read_cache import cache, prime, prime_rows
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
        }  # metadata reads row[0]
        prime_rows(
            c, "SELECT value FROM registry_metadata WHERE key=?", {(k,): [found[k]] if k in found else [] for k in keys}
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
        prime(c, STOP_JOB_SQL, {(jid,): jobs.get(jid) for jid in job_ids})
        newest, newest_of = {}, {}
        for row in c.execute(
            f"SELECT id,attempt_id,bot_id FROM jobs WHERE state='uncertain' AND bot_id IN ({marks}) "
            "ORDER BY created_at,rowid",
            part,
        ):
            newest[row["bot_id"]] = row  # the newest, as ORDER BY created DESC LIMIT 1 picks it
            newest_of[(row["bot_id"], row["attempt_id"])] = row
        prime(c, HELD_SQL, {(s,): newest.get(s) for s in part})
        prime(c, HELD_RUN_SQL, {(s, aid): newest_of.get((s, aid)) for s, aid in stops.items()})
        held = {row["attempt_id"] for row in (*newest.values(), *newest_of.values()) if row["attempt_id"]}
        found_runs = _rows_by_id(c, HELD_ATTEMPT_SQL.replace("SELECT state", "SELECT state,id"), held)
        prime(c, HELD_ATTEMPT_SQL, {(aid,): found_runs.get(aid) for aid in held})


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
        # A refusal-count quarantine lifts itself after the cooldown; any other needs a person.
        row["quarantine"] = H.quarantine_resumes(c, row["bot"])
        manages = auth is not None and (auth.operator(c, who, row["bot"]) or auth.bot_manager(c, who, row["bot"]))
        row["quarantine"]["why"] = H.quarantine_words(c, row["bot"], manages)
        row["quarantine"]["builder_notice"] = H.builder_notice(row["quarantine"])
        if not row["quarantine"]["auto"] and manages:
            review = dict(H.quarantine_review(c, row["bot"]) or {})
            task = H.task(c, review["task"]) if review.get("task") else None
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


def _trashed_visible(c, who, task_id):
    """A deleted task is reported gone only to someone who could have seen it."""
    try:
        row = c.execute(
            "SELECT owner, requester, private, readers FROM task_trash WHERE task_id=? AND purged_at IS NULL",
            (task_id,),
        ).fetchone()
    except sqlite3.OperationalError:
        return False
    if not row:
        return False
    return (
        not row["private"]
        or who.actor in (row["owner"], row["requester"])
        or H.task_reader(c, who.actor, {"readers": row["readers"]})
    )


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
            task = H.task(self.c, row["subject_id"])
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
        for cid in wanted:
            self._conversations[cid] = H.conversation(self.c, cid) if cid in readable else None

    def conversation(self, cid):
        if cid not in self._conversations:
            try:
                self._conversations[cid] = self.auth.conversation(self.c, self.who, cid)
            except Problem:
                self._conversations[cid] = None
        return self._conversations[cid]


def _tasks(view, rows, task_views, tasks=(), parties=()):
    from . import files, task_reads
    from .modules.channels.calls import meeting_task_links

    c, who = view.c, view.who
    rows, meeting_links = meeting_task_links.event_changes(c, who, rows)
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
    views = {item["id"]: item for item in task_views(found, c, who, visible_sql)}
    present = {r[0] for r in c.execute(f"SELECT id FROM tasks WHERE id IN ({marks})", ids)}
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
        elif task_id not in present and _trashed_visible(c, who, task_id):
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
    """The task's owner and status before this batch's first change of them, for a reader who could open it then (and
    can now: only called for a task they read). An owner the reader may not see is None. None when nothing moved."""
    from . import task_reads

    if not first:
        return None
    ref, was = first
    if len(was) < 6 or not task_reads._could_read(view.c, visible_sql, task_id, ref):
        return None
    owner = was[0]
    return {"owner": None if owner and view.hidden_actor(owner) else owner, "status": was[5]}


class Hydrated:
    """Messages as an event shows them, read once per change for every stream of a store (`hydrated`). Each viewer still
    decides what it reads on its own (`_messages`); only the stored row is shared, never a permission result.

    An entry is keyed by its change row (message id, change seq) and holds the message as some read at or after that
    change saw it: what that stream would have sent had it read then. Every write that changes what a message event
    shows logs a newer change row, so a later state is read again under its own key. Readers must not change an
    entry: `_messages` builds each event from copies."""

    SIZE = 4096  # entries kept: several polls' worth of a busy team's messages

    def __init__(self):
        self._lock = threading.Lock()
        self._entries = {}
        self._events = {}

    def event(self, key, build):
        """The event `key` names (_SameForAll), built once. Readers must not change it."""
        found = self._events.get(key)
        if found is None:
            found = build()
            with self._lock:
                self._events[key] = found
                while len(self._events) > self.SIZE:
                    self._events.pop(next(iter(self._events)))
        return found

    def get(self, keys):
        with self._lock:
            return {key: self._entries[key] for key in keys if key in self._entries}

    def put(self, found):
        with self._lock:
            self._entries.update(found)
            while len(self._entries) > self.SIZE:
                self._entries.pop(next(iter(self._entries)))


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
            if shown != whole or refs != original_refs or (isinstance(refs, dict) and refs.get("attachments")):
                out.append(
                    (
                        row,
                        {
                            "id": subject,
                            "conversation_id": cid,
                            **place,
                            "message": {**_served(shown), "refs": refs, "thread_id": cid, "root_id": place["root_id"]},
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


def _threads(view, rows, threads_scope=()):
    """The `threads` topic (contract §9): one event per thread and kind, as it stands now. A `read` row goes only to
    the reader it names; a thread the viewer cannot read sends nothing, and an `activity` row only for a message the
    viewer reads. A call's `call.*` rows go to the people who may read the call's thread. A `bot_status` row carries
    its root's `bots` only to a stream following a thread under that root: only the open thread shows them."""
    from . import threads
    from .modules.channels.calls import calls

    out, last, activity, viewed = [], {}, {}, None
    for row in rows:
        if str(row["kind"]).startswith("call."):
            # Tico Meet call changes (backend/modules/channels/calls/calls.py): the call's thread decides who hears each one, and each is sent once.
            if row["conversation_id"] and calls.readable(view.c, view.who.actor, row["conversation_id"]):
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
    H.prime_messages(view.c, [ref for refs in activity.values() for ref in refs])
    # The threads whose members lost the viewer: once they can no longer read one, its id alone, so its row leaves.
    dropped = {row["subject_id"] for row in rows if row["kind"] == "members" and row["ref"] == view.who.actor}
    for (tid, kind, ref), row in last.items():
        if not view.conversation(tid):
            if kind == "members" and tid in dropped:
                out.append((row, {"thread_id": tid, "kind": "members", "gone": True}))
            continue
        found = threads.thread_row(view.c, tid)
        if found is None:
            continue
        entry = {"thread_id": tid, "root_id": found.get("root_id") or tid, "kind": kind}
        if kind == "read":
            mark = view.c.execute(
                "SELECT last_read_seq FROM thread_followers WHERE thread_id=? AND actor=?", (tid, view.who.actor)
            ).fetchone()
            entry["read"] = {"last_read_seq": mark[0] if mark else 0}
        elif kind == "reactions":
            message = H.message(view.c, ref) if ref else None
            if not message or not threads.message_readable(view.c, view.reader, message, thread_checked=True):
                continue
            entry["message_id"] = ref
            entry["reactions"] = view.known.reactions(threads.reactions(view.c, [ref]).get(ref, []), tid)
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
            own = threads.pin_rows(view.c, view.who.actor, [tid]).get(tid)
            entry.update(
                actor=view.who.actor,
                pinned_for_everyone=bool(found.get("pinned_for_everyone_at")),
                pinned=threads.pinned(found.get("pinned_for_everyone_at"), own),
            )
        elif kind == "attention":
            pass  # the reader's needs-you set moved: the client re-reads it, nothing else is sent
        elif kind == "ranked":
            # Its Important level moved (backend/thread_rank.py): the list is read again. Not to someone who reads only
            # a migrated Home's old history, whose row nothing new may move.
            if threads.legacy_reader_only(view.c, view.reader, found):
                continue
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
        elif kind == "routed":
            message = H.message(view.c, ref) if ref else None
            if not message or not threads.message_readable(view.c, view.reader, message, thread_checked=True):
                continue
            entry["message_id"] = ref
            entry["routed"] = threads.routed(view.c, [ref]).get(ref)
        elif kind == "capped":
            entry["capped"] = view.c.execute(
                "SELECT COUNT(*) FROM message_deliveries WHERE root_id=? AND state='capped'", (tid,)
            ).fetchone()[0]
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


def _step_shown(view, bot, event, watched):
    """Run step `event` (an attempt_events row) of `bot`'s run, which this reader may read, as `_step_output` takes it:
    its payload decoded once (None when it is not a JSON object or list), or None when the reader may not be sent it."""
    # The intact stored text is decoded once: the page and task checks and the event sent read that value. The
    # meeting check reads the row as stored, as every other reader of run output does (run_view, turns).
    shared = view.snapshot.decoded if view.snapshot is not None else {}
    key = str(event["id"])
    if key not in shared:
        value = H._json(event["payload"], None)
        shared[key] = dict(event) | {"payload": value} if isinstance(value, (dict, list)) else None
    decoded = shared[key]  # the same for every reader: never changed
    if not view.privacy.content_readable(view.c, view.principal, event, decoded):
        return None
    if event["kind"] in ("delta", "message"):
        # A reply is not live for a bot org rules apply to: it shows once checked and delivered.
        if bot not in watched:
            from .org_rule_check import watched as rules_watch

            watched[bot] = rules_watch(view.c, bot)
        if watched[bot]:
            return None
    return (decoded,)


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
    output), for a call starting at the top of the turn (turns.TOOL_START); None for any other step, any other update
    of a call (ended, backgrounded, declined, interrupted) or a subagent's own."""
    from .turns import TOOL_START, tool_label

    payload = (shown[0] or {}).get("payload") if event["kind"] == "tool" else None
    if not isinstance(payload, dict) or payload.get("parent_id"):
        return None
    status = str(payload.get("status") or payload.get("state") or payload.get("phase") or "").lower()
    return tool_label(payload) if status in TOOL_START else None


def _step_output(event, compact, shown):
    """A run step as a `runs` event's `output`: the whole stored step, or its compact signal (still truthy). `shown` is
    what `_step_shown` gave for it."""
    if compact and not _live_text(event, shown):
        step = {
            **{key: event[key] for key in COMPACT_STEP},
            "bytes": len((event["payload"] or "").encode()),
            "compact": True,
        }
        label = _tool_label(event, shown)
        if label:
            step["label"] = label  # what the live reply says it is doing ("Filing a task"), not "Working"
        return step
    (decoded,) = shown
    event = dict(event)
    stored = event.pop("payload")
    event["payload"] = decoded["payload"] if decoded is not None else H._json(stored, {})
    return event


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
            shown = None if event is None else _step_shown(view, bot, event, watched)
            if shown is None:
                continue
            entry["output"] = _step_output(event, compact, shown)
        elif row["kind"] == "job":
            job = c.execute(
                "SELECT j.*, m.conversation_id FROM jobs j JOIN messages m ON m.id=j.message_id "
                "WHERE j.message_id=? ORDER BY j.created_at DESC LIMIT 1",
                (row["ref"],),
            ).fetchone()
            if job is None or not privacy.message_readable(c, view.principal, H.message(c, job["message_id"])):
                continue
            entry.update(job_id=job["id"], message_id=job["message_id"], state=job["state"], run_id=job["attempt_id"])
        else:
            attempt = c.execute("SELECT state, job_id FROM attempts WHERE id=?", (aid,)).fetchone()
            if attempt is None:
                continue
            entry.update(job_id=attempt["job_id"], state=runs.state(attempt["state"]))
        out.append((row, entry))
    return out


def run_step(c, auth, who, run_id, seq):
    """One stored run step, whole, as the full `runs` stream would have sent its `output`: for a reader the stream
    would send it to (the bot's activity and the run readable, the content readable, a reply of a bot org rules apply
    to only once delivered). None otherwise, the same as a step that does not exist."""
    attempt = c.execute(
        "SELECT bot_id, " + _RUN_CONVERSATION.format(aid="?") + " AS conversation_id FROM attempts WHERE id=?",
        (run_id, run_id),
    ).fetchone()
    if attempt is None:
        return None
    view = _Viewer(c, auth, who)
    if attempt["conversation_id"] and not view.conversation(attempt["conversation_id"]):
        return None
    if not view.bot_readable(attempt["bot_id"]) or not view.privacy.attempt_readable(c, view.principal, run_id):
        return None
    event = c.execute("SELECT * FROM attempt_events WHERE attempt_id=? AND seq=?", (run_id, seq)).fetchone()
    shown = None if event is None else _step_shown(view, attempt["bot_id"], event, {})
    if shown is None:
        return None
    return _step_output(event, False, shown)


def _bots(view, rows):
    last, sidebar = {}, set()
    for row in rows:
        last[row["subject_id"]] = row
        if row["kind"] == "sidebar":
            sidebar.add(row["subject_id"])
    out = []
    default = None
    for slug, row in last.items():
        if not view.bot_readable(slug):
            continue
        if default is None:
            from . import usage_limits

            default = usage_limits.company(view.c)
        entry = {"bot": slug, "status": status_line(view.c, view.who, slug, default, auth=view.auth)}
        if slug in sidebar:  # its page reads its sidebar again, by its id or its slug (bot_task_tabs.py)
            entry["sidebar"] = (view.c.execute("SELECT slug FROM bots WHERE id=?", (slug,)).fetchone() or [slug])[0]
        out.append((row, entry))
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
        with self.store.read() as c:
            c.execute("BEGIN")  # one snapshot: the baseline and the change number it stands at agree
            try:
                build.begun = True  # before its first read, when the snapshot begins
                build.seq = latest(c)
                build.held = needs_baseline(c, auth, who, task_view)
            finally:
                if c.in_transaction:
                    c.rollback()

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
        return [(rows[-1], {"count": len(items), "items": items})]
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
    # Items that stayed but changed places (Tico sorted the list, backend/needs_order.py): no ids say that, so the
    # page reads the list whole; `changed` still names what is new, for a notice of it.
    if [k for k in before if k in marks] != [k for k in marks if k in before]:
        entry["moved"] = True
    held.update(marks=marks, version=version)  # shared, never changed: the next build replaces it whole
    return [(rows[-1], entry)]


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
                and row["kind"] == "stage_order"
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
        if "setup" in topics:  # a stage's new order is its person's alone (stage_order_moved)
            clauses.append("(topic!='setup' OR kind IS NOT 'stage_order' OR subject_id=?)")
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
    cache, only stored rows named here stay, and no one's answers: threads' rows and the roster, read for everyone."""
    values = read_cache.cache(c)
    if values:
        for key in [key for key in values if key != "changes" and not _neutral(key)]:
            del values[key]


def _neutral(key):
    return (
        key[0] == "one"
        and key[1] == H.CONVERSATION_SQL
        or key[0] in ("threads_legacy_homes", "threads_legacy_slugs")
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
):
    """`read` inside a transaction its caller holds, with that transaction's _Snapshot. `screens`
    (backend/screen_actions.py) holds what a `screen` change asks; without it none is sent."""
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
    if by_topic.get("needs"):
        picked += [("needs", r, e) for r, e in _needs_list(view, by_topic["needs"], task_view, needs_held)]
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
        # decides what this viewer may see (a private event is Busy).
        picked.append(("calendar", row, {"calendar": row["ref"], "id": row["subject_id"], "kind": row["kind"]}))
    for row in by_topic.get("setup", []):
        # Which area may have moved. Its lists apply the caller's access when they read again.
        entry = (
            {"area": "stage_order", "stage": row["ref"]}
            if row["kind"] == "stage_order"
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
    return events, cursor, False, more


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

    def __init__(self, check):
        self.check, self.pending = check, None

    def refused(self):
        """True once the last check ended in Problem; any other failure is retried at the next beat."""
        task = self.pending
        if task is None or not task.done():
            return False
        self.pending = None
        return not task.cancelled() and isinstance(task.exception(), Problem)

    def start(self):
        if self.pending is None:
            self.pending = asyncio.ensure_future(asyncio.to_thread(self.check))
            # Retrieved here so a check still running when the stream ends never logs as unhandled.
            self.pending.add_done_callback(lambda task: task.cancelled() or task.exception())


class SignIn:
    """A stream's sign-in check, run by each poll and keepalive. Re-authenticating costs several lookups and a parse of
    the people roster, and a busy team's polls come in bursts, so a check at most SIGN_IN_RECHECK_SECONDS old answers
    for the next poll. A revoked sign-in or a changed role therefore ends the stream within that many seconds of its
    next poll, and at the next keepalive at the latest (a quiet stream's check is never skipped that long). A refused
    check raises Problem and is never remembered."""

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
    "root's readers, at most one a run step every 1 s) carries `bots`, the root's whole list as "
    "`GET /api/v2/threads/{thread_id}/bot-status` gives it; `routed` carries `message_id` and `routed`.\n"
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
    "- `setup`: `area` (market, strategy, goals, org, tools or budget) when a write may have opened or closed that "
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


def install(app, store, auth, task_views, task_view):
    from . import screen_actions

    doorbell = bell(store)
    shared = hydrated(store)
    served = rounds(store)
    starting = baselines(store)
    on_screen = screen_actions.screens(store)

    @app.get("/api/v2/runs/{run_id}/steps/{seq}")
    def run_output_step(request: Request, run_id: str, seq: int):
        """A run step a compact `runs` event named, whole (`run_step`)."""
        who = request.state.identity
        auth.domain(who)
        if who.role not in ("human", "owner"):
            raise Problem("forbidden", "Run steps are read by people's pages", 403)
        with store.read() as c:
            step = run_step(c, auth, who, run_id, seq)
        if step is None:
            raise Problem("not_found", "No such run step", 404)
        return {"output": step}

    @app.get(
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
            raise Problem(
                "validation", "Unknown topic: " + ", ".join(unknown) + " (one of " + ", ".join(TOPICS) + ")", 422
            )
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
                visuals=None if agent else lambda c, who, rows: V.for_reader(app, auth.settings, c, who, rows),
                threads_scope=threads_scope,
                shared=shared,
                meetings=meetings,
                places=places,
                watch=watch,
                compact_runs=output == "compact",
                screens=on_screen,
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
                now_seq, baseline = await starting.start(request.app, auth, who, task_view)
                held.update(baseline)
            else:
                now_seq = opened_at
            doorbell.observe(now_seq)
            cursor = after if after is not None and after >= 0 else now_seq
            leave = doorbell.reader(store)
            # The person's app is open while a stream of theirs follows `screen` (backend/screen_actions.py).
            unfollow = on_screen.follow(who.actor) if "screen" in wanted and not agent else None
            every, beat = keepalive_seconds(store), Beat(check)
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
                while True:
                    # Asking costs the event loop a task group each time: once a second, not on every wake.
                    if time.monotonic() - gone_at >= GONE_SECONDS:
                        if await request.is_disconnected():
                            return
                        gone_at = time.monotonic()
                    generation = doorbell.generation
                    if due or doorbell.latest > cursor:
                        read_at = time.monotonic()
                        try:
                            sent, next_cursor, reset, more = await served.poll(check, poll, cursor, threads_scope)
                        except Problem:
                            for topic, data in watch.drain():
                                yield _frame(None, topic, data)
                            yield "event: expired\ndata: {}\n\n"
                            return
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
                        # A thread page is a chat for this purpose: its messages stay prompt, inside the 1-second target.
                        await asyncio.sleep(
                            gathered(GATHER_CHAT_SECONDS if conversations or threads_scope else GATHER_SECONDS, read_at)
                        )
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
    a heartbeat) only tell it about queued work or voice inputs it still needs to fetch. One indexed read,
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
            "AND (actor IS NOT ? OR kind IN ('work','voice_inputs')) "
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


def install_runner(app, store, execution):
    doorbell = runner_bell(store)

    @app.get(RUNNER_EVENTS)
    async def runner_events(request: Request, after: int | None = None, kind: str = ""):
        """Server-sent events for a computer: what changed for it, as hints to re-read one of its
        endpoints (`event: runner`, data with a sequence, kind and any relevant IDs). `ready` names this
        server's release; `reset` means re-read everything. Ends with `expired` once the computer is
        revoked, and on its own after RUNNER_LIFETIME_SECONDS; the runner reconnects with `after`."""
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
                    generation = doorbell.generation
                    if due or doorbell.latest > cursor:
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
