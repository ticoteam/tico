# pyright: strict
"""What writes the change log's rows from inside the database: the trigger helpers, the triggers of tasks,
messages, meetings, letters, files and bots, the setup-gap triggers, and the tables each trigger needs before it is
installed (events.py's docstring says what each topic carries).

events.py re-exports every name here as the same object, and keeps the log's table and the statements that install
the triggers (TABLE, _trigger_sql, ensure: the DDL backend/migrations/ddl_allowlist.txt counts for it) and all that
writes or reads the log at run time. Nothing here imports events: it is checked as itself, and has no import cycle.
"""

# What events re-exports: the private ones too, which events itself and its tests use.
__all__ = [
    "Trigger",
    "_NOW",
    "_row",
    "_needs",
    "_changed",
    "_VISIT_TASK",
    "_ASKED",
    "_task_parties",
    "_ANY_COLUMN",
    "FAN_CAP",
    "_NOT_CARRIER",
    "_fan",
    "_meeting_links",
    "_item_task_refs",
    "_MEETING_ACCESS",
    "_WAS_ON",
    "_WAS",
    "_MEDIA",
    "_MEDIA_TASKS",
    "_RUN_CONVERSATION",
    "_PARTIES",
    "_letters_for_source",
    "_letters_for_task",
    "_letters_for_thread",
    "TRIGGERS",
    "OWN_TRIGGERS",
    "_MARKET_TASK",
    "_setup",
    "SETUP_TRIGGERS",
    "NEEDS",
    "_RETIRED",
]

Trigger = tuple[str, str, str, str | None, str]  # (name, event, table, WHEN or None, body), as ensure reads it


_NOW = "strftime('%Y-%m-%dT%H:%M:%fZ','now')"


def _row(
    topic: str,
    kind: str,
    subject: str,
    ref: str = "NULL",
    conversation: str = "NULL",
    bot: str = "NULL",
    where: str | None = None,
) -> str:
    return (
        f"INSERT INTO changes(topic,kind,subject_id,ref,conversation_id,bot,created_at) "
        f"SELECT '{topic}','{kind}',{subject},{ref},{conversation},{bot},{_NOW}"
        + (f" WHERE {where}" if where else "")
        + ";"
    )


def _needs(kind: str, *actors: str, where: str | None = None, lists: tuple[str, ...] = ()) -> str:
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


def _changed(*columns: str) -> str:
    return " OR ".join(f"OLD.{column} IS NOT NEW.{column}" for column in columns)


# The task a visit is of, and the person a requirement names, as SQL for a trigger's body.
_VISIT_TASK = "(SELECT task_id FROM visits WHERE id={visit})"
_ASKED = "(SELECT person_id FROM requirements WHERE id={req})"


def _task_parties(task: str) -> tuple[str, ...]:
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


def _fan(kind: str, ids: str, whole: str | None = None) -> str:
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


def _meeting_links(task: str) -> str:
    return (
        "INSERT INTO changes(topic,kind,subject_id,ref,created_at) "
        f"SELECT 'meeting_items','links',meeting_id,meeting_id,{_NOW} "
        f"FROM meeting_task_links WHERE task_id={task};"
    )


def _item_task_refs(task: str, column: str = "result_ref") -> str:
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


def _letters_for_source(kind: str, *ids: str) -> str:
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


def _letters_for_task(task: str) -> str:
    return _letters_for_source("task", task)


def _letters_for_thread(thread: str, root: str) -> str:
    return _letters_for_source("thread", thread, root)


# (trigger name, event, table, WHEN or None, body). One list, so a new source is one more line. A table that does not exist is
# skipped, and a trigger whose definition changed is replaced at the next start.
TRIGGERS: list[Trigger] = [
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
    *(
        (
            f"changes_bots_queue_{event.lower()}",
            event,
            "jobs",
            when,
            _row(
                "bots",
                "queue",
                f"{row}.bot_id",
                ref=f"{row}.message_id",
                conversation=f"(SELECT conversation_id FROM messages WHERE id={row}.message_id)",
                bot=f"{row}.bot_id",
                where=f"EXISTS (SELECT 1 FROM bot_status WHERE bot={row}.bot_id AND state='running')",
            ),
        )
        for event, row, when in (
            ("INSERT", "NEW", "NEW.state='queued'"),
            ("UPDATE", "NEW", "(NEW.state='queued') IS NOT (OLD.state='queued')"),
            ("DELETE", "OLD", "OLD.state='queued'"),
        )
    ),
    (
        "changes_bots_work_task",
        "UPDATE",
        "tasks",
        _changed("title", "private", "readers", "owner_id", "requester_id", "assignee_id"),
        "INSERT INTO changes(topic,kind,subject_id,bot,ref,created_at) "
        f"SELECT 'bots','work_task',bot,bot,json_array(NEW.id,{_WAS}),{_NOW} "
        "FROM bot_status WHERE task_id=NEW.id AND state='running';",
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
# This module's own triggers, fixed: events builds TRIGGERS from them and the other domains' lists, the same way on a reload.
OWN_TRIGGERS: tuple[Trigger, ...] = tuple(TRIGGERS)


# Setup gaps (backend/setup_gaps.py): a write that may open or close one rings `setup` with the area, and a page that
# shows setup marks reads GET /api/v2/setup/gaps again. Each fires only when the gap can move (the first or the last
# row of its kind), so building a market of hundreds of entities rings once.
_MARKET_TASK = "NEW.owner_id='bot:librarian' AND NEW.title LIKE 'Set up the market map%'"


def _setup(area: str) -> str:
    return _row("setup", area, f"'{area}'")


SETUP_TRIGGERS: list[Trigger] = [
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


# Tables (and `table.column`s) a trigger's body reads besides its own: without them it is skipped,
# so a write never fails on a table this install does not have.
NEEDS: dict[str, tuple[str, ...]] = {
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
