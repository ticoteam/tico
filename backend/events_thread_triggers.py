# pyright: strict
"""The threads topic's triggers (docs/dev/threads-contract.md §9): a thread's own row, its attention and counters,
and the `bot_status` rows of its root.

events.py re-exports every name here as the same object. Nothing here imports events: it is checked as itself, and
has no import cycle.
"""

from .events_triggers import _NOT_CARRIER, _NOW, Trigger, _changed, _row

# What events re-exports: the private ones too, which events itself and its tests use.
__all__ = [
    "_ATTENTION_WHERE",
    "_ATTENTION_CHANGE_WHERE",
    "_OPEN_WAKE",
    "_MESSAGE_ROOT",
    "_RUN_ROOT",
    "_STATUS_QUIET",
    "_bot_status",
    "_bot_status_roots",
    "THREAD_TRIGGERS",
]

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


def _bot_status(root: str, where: str | None = None) -> str:
    """A `bot_status` row for the root `root` (an SQL expression), when it is a thread and `where` (on `r`) holds."""
    return (
        f"INSERT INTO changes(topic,kind,subject_id,conversation_id,created_at) SELECT 'threads','bot_status',r,r,"
        f"{_NOW} FROM (SELECT {root} AS r) WHERE r IS NOT NULL" + (f" AND {where}" if where else "") + ";"
    )


def _bot_status_roots(recipient: str) -> str:
    """A `bot_status` row for each root where `recipient` (a bot actor, as SQL) has an open wake, fifty at most."""
    return (
        f"INSERT INTO changes(topic,kind,subject_id,conversation_id,created_at) SELECT 'threads','bot_status',"
        f"root_id,root_id,{_NOW} FROM (SELECT DISTINCT root_id FROM message_deliveries WHERE {_OPEN_WAKE} "
        f"AND recipient={recipient} AND root_id IS NOT NULL LIMIT 50);"
    )


THREAD_TRIGGERS: list[Trigger] = [
    (
        "changes_threads_bot_status_deliveries_insert",
        "INSERT",
        "message_deliveries",
        "NEW.recipient LIKE 'bot:%' AND NEW.mode IN ('queue','steer','defer','digest') AND NEW.cause='human'",
        _bot_status("NEW.root_id"),
    ),
    (
        "changes_threads_bot_status_deliveries_update",
        "UPDATE",
        "message_deliveries",
        f"NEW.recipient LIKE 'bot:%' AND NEW.cause='human' AND ({_changed('state', 'mode')}) "
        "AND (NEW.mode IN ('queue','steer','defer','digest') OR OLD.mode IN ('queue','steer','defer','digest'))",
        _bot_status("NEW.root_id"),
    ),
    (
        "changes_threads_bot_status_deferrals_insert",
        "INSERT",
        "deferrals",
        "NEW.conversation_id<>''",
        _bot_status("(SELECT COALESCE(t.root_id,t.id) FROM conversations t WHERE t.id=NEW.conversation_id)"),
    ),
    (
        "changes_threads_bot_status_deferrals_update",
        "UPDATE",
        "deferrals",
        "OLD.settled_at IS NULL AND NEW.settled_at IS NOT NULL AND NEW.conversation_id<>''",
        _bot_status("(SELECT COALESCE(t.root_id,t.id) FROM conversations t WHERE t.id=NEW.conversation_id)"),
    ),
    (
        "changes_threads_bot_status_notes_update",
        "UPDATE",
        "notes",
        "NEW.message_id IS NOT NULL AND ((OLD.settled_at IS NULL AND NEW.settled_at IS NOT NULL) "
        "OR (OLD.canceled_at IS NULL AND NEW.canceled_at IS NOT NULL))",
        _bot_status(_MESSAGE_ROOT.format(mid="NEW.message_id")),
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
    # What a finished turn left running (backend/kept_sessions.py): it began, was asked to stop, or ended.
    (
        "changes_threads_bot_status_kept_insert",
        "INSERT",
        "kept_sessions",
        None,
        _bot_status(_RUN_ROOT.format(aid="NEW.attempt_id")),
    ),
    (
        "changes_threads_bot_status_kept_update",
        "UPDATE",
        "kept_sessions",
        _changed("stop_requested_at"),
        _bot_status(_RUN_ROOT.format(aid="NEW.attempt_id")),
    ),
    (
        "changes_threads_bot_status_kept_delete",
        "DELETE",
        "kept_sessions",
        None,
        _bot_status(_RUN_ROOT.format(aid="OLD.attempt_id")),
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
        + _row("threads", "audience", "NEW.id", conversation="NEW.id", where=_changed("audience", "audience_group_id"))
        + _row("threads", "closed", "NEW.id", conversation="NEW.id", where=_changed("closed_at")),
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
