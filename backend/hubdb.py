#!/usr/bin/env python3
"""hub.db: the schema, the write layer and its rules, and the read helpers.

The contract is `docs/history/hub-v2.md` §0-§5. This module is the whole database layer: the cloud
service (`backend/store.py` and everything behind it) goes through it and nowhere else. Pure
stdlib, one file. It grew up under the local Tico, which is the only host there is.

Shape of every write:

    f(conn, actor, ...) -> row dict          # `actor` first after the connection
    raises Refused(rule, detail, severity)   # also written to `refusals`, never stored

`actor` is `"bot:<slug>"`, `"human:<id>"` or `"keeper"`. Every write appends an `events` row.
Nothing is edited or deleted (rule 9): tasks and status carry their own history tables. A plain task
comment's author may change or take it back: the row stays marked, without retaining
withdrawn text in the audit trail.

    conn = connect()                         # <projects>/runtime/hub.db, or $HUB_DB
    sync_registry(conn, employees, people)   # bots and humans from the registry

## Deviations from docs/history/hub-v2.md (also listed in that file's "Deviations" section)

1. **`conn` first.** §4 writes the signature as `say(actor, ...)`. There is no ambient
   connection, so every function is `say(conn, actor, ...)`; `actor` is still the first
   argument the caller thinks about, and every other call in §1 puts `conn` first too. Read
   helpers are `tasks(conn, owner=...)` and so on.
2. **No token helpers here.** The §1 `issue_token` and `verify_bot` are not in this module. A
   bot's token hash lives on its `agents` row (`backend/agents.py`), where auth reads it.
3. **Lint (rule 7) applies to unsolicited human items.** A bot's `say`/`notice` to a human is
   linted only when rule 4 counts it as unsolicited; a reply to the human's own message,
   a reply inside a conversation the human started, and `answer`, are exempt. Every task with
   a human owner is linted. Without this carve-out a chat reply longer
   than 120 words would be refused, which
   would break S1; the handoffs rule the lint comes from is about *asking* a person for
   something, not about answering them.
4. **`status_set(..., state="active")`** is accepted although `active` is not a `bot_status`
   state: it is how §4 rule 8 says a human clears a quarantine. It sets `bots.state=active`
   and `bot_status.state=idle`.
5. **Rule names.** §4 names `reach`, `cap`, `depth`, `unsolicited`, `one-question`,
   `duplicate`, `lint`. The rest are `identity` (acting as someone else), `kind` (a bad kind or
   value), `quarantined` (a quarantined bot's writes), `not-found`, and the task engine's
   `task_*` rules.
6. **Severity is classified here, not passed in.** `classify()` reads the body or payload and
   returns `sensitive` (money, an outbound send, access, a human's inbox) or `normal`. Words
   that name a `secrets/` path or another bot's folder are written as they are and recorded
   (`path_mentioned`); they are never refused or counted. Refusals remain in the audit; repeated
   failures open an internal review. Generic refusal diagnostics do not create human decision tasks.
7. **`sync_registry` never lowers a state.** A bot the registry calls `active` that hubdb has
   `quarantined` stays quarantined; only a human clears it. Tokens, thread ids and
   `last_turn_at` are never overwritten by a sync.
8. **Extra read helpers.** `bot(conn, slug)`, `human(conn, id)`, `task(conn, id)`, `task_history(conn, id)`,
   `message(conn, id)`, `conversation(conn, id)`, `refusals_for(...)`,
   `undelivered(conn, to_actor=None)`.
"""

import hashlib
import json
import os
import sqlite3
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from collections.abc import Iterable
from typing import Any, Literal, get_args

from .batch_work import isolated as isolated
from . import idempotency_messages as idempotency_messages
from . import task_relations as TR  # noqa: F401  (moved task code reads it as H.TR)
from .task_rights import (
    represents as task_represents,  # noqa: F401
    participant as task_participant,  # noqa: F401
    mover as task_mover,  # noqa: F401
    pipeline_head as task_pipeline_head,  # noqa: F401
)
from . import task_roles as TRo  # noqa: F401
from . import run_triggers as RT  # noqa: F401
from . import status_values as SV
from . import bot_settings as BS  # noqa: F401

from .hubdb_core import (
    TICO_ACTOR,
    bot_actor as bot_actor,
    human_actor as human_actor,
    actor_kind as actor_kind,
    actor_id as actor_id,
    is_bot as is_bot,
    is_human,
    run_notice as run_notice,
)
from .hubdb_text import (
    LINT_CODES as LINT_CODES,
    LINT_JARGON as LINT_JARGON,
    LINT_MAX_WORDS,  # noqa: F401
    LINT_IDENT,  # noqa: F401
    LINT_CAPS,  # noqa: F401
    LINT_CAPS_OK,  # noqa: F401
    LINT_VERBS,  # noqa: F401
    LINT_NOT_VERBS,  # noqa: F401
    _outside_quotes,  # noqa: F401
    lint_human_item as lint_human_item,
    lint_human_title as lint_human_title,
    lint_title as lint_title,
    LINT_HEX_ID,  # noqa: F401
    LINT_CURRENCY,  # noqa: F401
    LINT_NAMED_NUMBER,  # noqa: F401
    LINT_PR_REF,  # noqa: F401
    LINT_BARE_REF,  # noqa: F401
    LINT_ASK_WORDS,  # noqa: F401
    LINT_ASK_EXAMPLE,  # noqa: F401
    LINT_S3,  # noqa: F401
    LINT_PATH,  # noqa: F401
    LINT_TOOL,  # noqa: F401
    LINT_SENTENCE_END,  # noqa: F401
    LINT_ABBREV,  # noqa: F401
    ask_sentences,  # noqa: F401
    lint_sentences,  # noqa: F401
    lint_person_ask,  # noqa: F401
    LINT_IF_YES,  # noqa: F401
    LINT_NEGATIVE_CONDITION,  # noqa: F401
    LINT_OUTCOME,  # noqa: F401
    LINT_REQUEST,  # noqa: F401
    LINT_LEAD_IN,  # noqa: F401
    person_ask_rewrite,  # noqa: F401
    LINT_ERROR,  # noqa: F401
    lint_plain,  # noqa: F401
    person_ask_of_body as person_ask_of_body,
    person_ask_refusal as person_ask_refusal,
    lint_approval,  # noqa: F401
    URL_SPECIAL,  # noqa: F401
    url_authority,  # noqa: F401
    lint_support,  # noqa: F401
    support_text_matches,  # noqa: F401
    LIBRARIAN_LITERAL,  # noqa: F401
    JARGON,  # noqa: F401
    RUNNER,  # noqa: F401
    librarian_text as librarian_text,
)

# Domains split out of this file. Every name is re-exported, so `H.<name>` and `from .hubdb import <name>` callers
# are unchanged; a new helper goes in its domain module, not here (landmines no-new-hubdb-def).
from .hubdb_history import (
    HISTORY_SUBJECTS as HISTORY_SUBJECTS,
    MARKET_SUBJECTS_SQL as MARKET_SUBJECTS_SQL,
    TASK_EVENT_COLUMNS as TASK_EVENT_COLUMNS,
    history_event as history_event,
    _task_event as _task_event,
    _strategy_changed as _strategy_changed,
    task_history as task_history,
)
from .hubdb_task_rooms import (
    _room_person as _room_person,
    _room_reads as _room_reads,
    _task_started as _task_started,
    task_from_chat as task_from_chat,
    _task_room as _task_room,
    give_task_room as give_task_room,
)
from .hubdb_quiet_notes import (
    NOTE_MAX as NOTE_MAX,
    NOTE_WAITING_SQL as NOTE_WAITING_SQL,
    NOTE_CARRIER_SQL as NOTE_CARRIER_SQL,
    note_create as note_create,
    note as note,
    note_waiting as note_waiting,
    note_cancel as note_cancel,
    notes_waiting as notes_waiting,
    notes_settle as notes_settle,
    notes_settle_catch_up as notes_settle_catch_up,
    notes_waiting_counts as notes_waiting_counts,
)
from .hubdb_message_refs import (
    _task_ref as _task_ref,
    refs_task_id as refs_task_id,
    message_task_id as message_task_id,
    _task_ref_sql as _task_ref_sql,
    task_ref_sql as task_ref_sql,
    unheld_sql as unheld_sql,
    MESSAGE_TASK_SQL as MESSAGE_TASK_SQL,
    in_person_name_sql as in_person_name_sql,
    typed_by_person_sql as typed_by_person_sql,
)
from .hubdb_task_updates import (
    shows_on_task as shows_on_task,
    bump_task as bump_task,
)
from .hubdb_task_wakes import (
    tasks_only as tasks_only,
    parked_bots as parked_bots,
    setup_hold as setup_hold,
    _session_lanes as _session_lanes,
    _setup_person as _setup_person,
    _open_setup_reminder as _open_setup_reminder,
    setup_finished as setup_finished,
    HELD_REVIEW_TITLE as HELD_REVIEW_TITLE,
    HELD_OPERATOR_REVIEW_TITLE as HELD_OPERATOR_REVIEW_TITLE,
    HELD_OPERATOR_REVIEW_BOT as HELD_OPERATOR_REVIEW_BOT,
    BOT_REVIEW_ID as BOT_REVIEW_ID,
    _BOT_REVIEW_ID as _BOT_REVIEW_ID,
    bot_review_tasks as bot_review_tasks,
    task_run_now as task_run_now,
    _wake as _wake,
)
from .hubdb_status import (
    status_set as status_set,
    status_result as status_result,
    status_counts as status_counts,
    _recount as _recount,
    recount as recount,
)
from .hubdb_schedules import (
    schedule_sync as schedule_sync,
    schedule_fired as schedule_fired,
    schedules as schedules,
    rate_limit_set as rate_limit_set,
    rate_limits as rate_limits,
    TURN_SELECT as TURN_SELECT,
    LEASE as LEASE,
    turn as turn,
    turn_start as turn_start,
    USAGE_REASONS as USAGE_REASONS,
    NO_USAGE as NO_USAGE,
    turn_finish as turn_finish,
    delta_append as delta_append,
    deltas as deltas,
    prune_deltas as prune_deltas,
)
from .hubdb_audit import (
    VIA as VIA,
    DELEGATION as DELEGATION,
    BY_TOKEN as BY_TOKEN,
    PRIVATE_WRITE as PRIVATE_WRITE,
    CLOSE_PROBE as CLOSE_PROBE,
    RUN as RUN,
    SESSION as SESSION,
    REFUSAL_TASK as REFUSAL_TASK,
    BULK_CALL as BULK_CALL,
    NO_TRIGGERS as NO_TRIGGERS,
    refusal_task as refusal_task,
    private_write as private_write,
    private_task_write as private_task_write,
    event as event,
    _building as _building,
    hook as hook,
    _automation_hears as _automation_hears,
    _task_facts as _task_facts,
    writing_refusal as writing_refusal,
    refuse as refuse,
    require_person_ask as require_person_ask,
    style_problems as style_problems,
    _clip as _clip,
)
from .hubdb_severity import (
    SECRETS_PATH as SECRETS_PATH,
    OTHER_REPO as OTHER_REPO,
    known_repos as known_repos,
    own_repos as own_repos,
    names_other_repo as names_other_repo,
    other_repo_named as other_repo_named,
    SENSITIVE_WORDS as SENSITIVE_WORDS,
    classify as classify,
    path_mentioned as path_mentioned,
    escape_found as escape_found,
    ESCAPE_PREVIEW_MAX as ESCAPE_PREVIEW_MAX,
    escape_preview as escape_preview,
    QUARANTINE_SCOPES_SQL as QUARANTINE_SCOPES_SQL,
    _escalate as _escalate,
    _review_exists as _review_exists,
    _review_task as _review_task,
    QUARANTINE_COOLDOWN_S as QUARANTINE_COOLDOWN_S,
    COUNT_QUARANTINE as COUNT_QUARANTINE,
    quarantine_hold as quarantine_hold,
    quarantine_reason as quarantine_reason,
    quarantine_is_escape as quarantine_is_escape,
    released_how as released_how,
    LEGACY_ESCAPE as LEGACY_ESCAPE,
    quarantine_review as quarantine_review,
    quarantine_resumes as quarantine_resumes,
    quarantine_words as quarantine_words,
    builder_notice as builder_notice,
    COOLED_BOTS_SQL as COOLED_BOTS_SQL,
    lift_cooled_quarantines as lift_cooled_quarantines,
    quarantine as quarantine,
    QUARANTINE_LIFTED as QUARANTINE_LIFTED,
    quarantine_lifted_note as quarantine_lifted_note,
)
from .hubdb_identity import (
    _actor_exists as _actor_exists,
    _writer as _writer,
    _message_writer as _message_writer,
    resolve_actor as resolve_actor,
    _template_owner as _template_owner,
    HELD_STATES as HELD_STATES,
    INACTIVE_STATES as INACTIVE_STATES,
    back_when as back_when,
    target_inactive as target_inactive,
    held_note as held_note,
    held_for as held_for,
    _reach as _reach,
    task_taking_refusal as task_taking_refusal,
    _takes_tasks as _takes_tasks,
    recruiting as recruiting,
    _recruiting as _recruiting,
    _onboarding as _onboarding,
    _learning as _learning,
    _learner as _learner,
    HEALTH_MONITOR as HEALTH_MONITOR,
    _agent_ops_only as _agent_ops_only,
    default_human as default_human,
    sync_registry as sync_registry,
)
from .hubdb_tags import (
    tag as tag,
    tag_by_key as tag_by_key,
    TAG_KINDS as TAG_KINDS,
    _tag_view as _tag_view,
    tags as tags,
    tag_can_edit as tag_can_edit,
    tag_create as tag_create,
    tag_update as tag_update,
    _tag_bot_writers as _tag_bot_writers,
    _granted_labels as _granted_labels,
    TASK_TAGS_SQL as TASK_TAGS_SQL,
    hydrate_task_tags as hydrate_task_tags,
    _set_task_tags as _set_task_tags,
    _label_writer as _label_writer,
    _held_labels as _held_labels,
    _create_labels as _create_labels,
)
from .hubdb_conversations import (
    open_conversation as open_conversation,
    chat_home as chat_home,
    _pair_conversation as _pair_conversation,
    _opener as _opener,
)
from .hubdb_messages import (
    NOTICE_DAYS as NOTICE_DAYS,
    check_message_refs as check_message_refs,
    say as say,
    _say as _say,
    _held_queue_drains as _held_queue_drains,
    _held_queue_settled_sql as _held_queue_settled_sql,
    _held_queue_pending as _held_queue_pending,
    _held_queue_admit as _held_queue_admit,
    held_queue_recheck as held_queue_recheck,
    unless_queue_full as unless_queue_full,
    session_of as session_of,
    session_stamp as session_stamp,
    _write_message as _write_message,
    feed as feed,
    notice as notice,
    _secondary_recipient as _secondary_recipient,
    mark_delivered as mark_delivered,
    mark_read as mark_read,
)
from .hubdb_reads import (
    BOT_SQL as BOT_SQL,
    bot as bot,
    resolve_bot as resolve_bot,
    rename_bot as rename_bot,
    archived_bots as archived_bots,
    bot_roster as bot_roster,
    bots as bots,
    HUMAN_ACCOUNT_COLUMNS as HUMAN_ACCOUNT_COLUMNS,
    human as human,
    humans as humans,
    CONVERSATION_SQL as CONVERSATION_SQL,
    conversation as conversation,
    prime_conversations as prime_conversations,
    conversation_rows as conversation_rows,
    conversations_for as conversations_for,
    chats_with as chats_with,
    MESSAGE_SQL as MESSAGE_SQL,
    message as message,
    prime_messages as prime_messages,
    _prime_message_lookups as _prime_message_lookups,
    MESSAGE_PARENT_DEPTH as MESSAGE_PARENT_DEPTH,
    prime_message_rows as prime_message_rows,
    message_view as message_view,
    messages as messages,
    undelivered as undelivered,
    inbox_pages as inbox_pages,
    mark_answered as mark_answered,
    inbox as inbox,
    notices as notices,
    TASK_ROW_SQL as TASK_ROW_SQL,
    prime_task_rows as prime_task_rows,
    prime_tasks as prime_tasks,
    task as task,
    task_untagged as task_untagged,
    task_labels as task_labels,
    labels_in_use as labels_in_use,
    FINISHED_WHEN as FINISHED_WHEN,
    KEYSET_SQL as KEYSET_SQL,
    TASK_ORDERS as TASK_ORDERS,
    task_sort_key as task_sort_key,
    tasks as tasks,
    _kept_task_rows as _kept_task_rows,
    task_flow as task_flow,
    status as status,
    status_live as status_live,
    status_all as status_all,
    status_history as status_history,
    turns as turns,
    refusals_for as refusals_for,
    events as events,
    TASK_ORIGIN_SQL as TASK_ORIGIN_SQL,
    prime_task_origins as prime_task_origins,
    task_origin as task_origin,
)
from .hubdb_task_access import (
    GENERAL_MANAGER as GENERAL_MANAGER,
    general_manager_acts as general_manager_acts,
    task_private as task_private,
    task_private_readable as task_private_readable,
    assigned_tasks as assigned_tasks,
    stage_read_held as stage_read_held,
    STAGE_READ_FILED as STAGE_READ_FILED,
    stage_read_only as stage_read_only,
    refuse_stage_reader as refuse_stage_reader,
    assistant_turn_person as assistant_turn_person,
    task_readers as task_readers,
    reader_names as reader_names,
    task_reader as task_reader,
    reader_actors as reader_actors,
    _reader_target as _reader_target,
    RunPrincipal as RunPrincipal,
    read_as as read_as,
    running_as as running_as,
    run_principal as run_principal,
    assistant_actor as assistant_actor,
    refuse_shared_assistant as refuse_shared_assistant,
    task_parties as task_parties,
    new_readers as new_readers,
    may_change_readers as may_change_readers,
    set_task_readers as set_task_readers,
    MAX_TASK_READERS as MAX_TASK_READERS,
    bot_only as bot_only,
    task_reach_refusal as task_reach_refusal,
    subtask_flows_up as subtask_flows_up,
    task_reach as task_reach,
    _task_private_writer as _task_private_writer,
    private_tasks_default as private_tasks_default,
    new_task_private as new_task_private,
    PRIVATE_BY_TEMPLATE as PRIVATE_BY_TEMPLATE,
    RULES_OWNER as RULES_OWNER,
    DESIGN_OWNER as DESIGN_OWNER,
    TOOLS_OWNER as TOOLS_OWNER,
    RELATIONSHIP_WORKER as RELATIONSHIP_WORKER,
    new_bot_id as new_bot_id,
    bot_folder as bot_folder,
    bot_folders_taken as bot_folders_taken,
    free_bot_folder as free_bot_folder,
    folder_clash as folder_clash,
    bot_repository_name as bot_repository_name,
    isolate_private_task as isolate_private_task,
    task_reopen_hint as task_reopen_hint,
    _number_free as _number_free,
    _next_number as _next_number,
    number_task as number_task,
    number_pipeline as number_pipeline,
    _labels as _labels,
)
from .hubdb_tasks import (
    _lane_for as _lane_for,
    _has_table as _has_table,
    _queue_end as _queue_end,
    PR_URL as PR_URL,
    ISSUE_URL as ISSUE_URL,
    link_kind as link_kind,
    worktree_heads as worktree_heads,
    task_link as task_link,
    _arm_wake_once as _arm_wake_once,
    RESUME_COMMAND as RESUME_COMMAND,
    _session_detail as _session_detail,
    _with_thread as _with_thread,
    _task_session_link as _task_session_link,
    _demote_sessions as _demote_sessions,
    STATELESS_BY_TEMPLATE as STATELESS_BY_TEMPLATE,
    stateless as stateless,
    with_stateless as with_stateless,
    SESSION_ROOT_DEPTH as SESSION_ROOT_DEPTH,
    session_root as session_root,
    SESSION_ROOT_ROW_SQL as SESSION_ROOT_ROW_SQL,
    prime_session_roots as prime_session_roots,
    task_session_started as task_session_started,
    _task_link_allowed as _task_link_allowed,
    task_unlink as task_unlink,
    task_ancestor_party as task_ancestor_party,
    _task_parent as _task_parent,
    descendants as descendants,
    children_summaries as children_summaries,
    children_summary as children_summary,
    pr_state as pr_state,
    ticket_refs as ticket_refs,
    task_tree as task_tree,
    check_model as check_model,
    CHECK_MODEL_SQL as CHECK_MODEL_SQL,
    _made_private as _made_private,
    _private_followups as _private_followups,
    task_links as task_links,
    bot_reads_task as bot_reads_task,
    task_comment as task_comment,
    REQUEST_REF as REQUEST_REF,
    first_message as first_message,
    task_request as task_request,
    task_request_text as task_request_text,
    task_words as task_words,
    TASK_SAYS_SQL as TASK_SAYS_SQL,
    comment_way_refs as comment_way_refs,
    delegate_woken as delegate_woken,
    delegate as delegate,
    _woken_bots as _woken_bots,
    jobs_mark as jobs_mark,
    comment_delivery as comment_delivery,
    task_comments as task_comments,
    REVIEW_ANSWERS_SQL as REVIEW_ANSWERS_SQL,
    prime_review_answers as prime_review_answers,
    review_answers as review_answers,
    comment_on as comment_on,
    is_comment as is_comment,
    _withdraw_queued_comment_copies as _withdraw_queued_comment_copies,
    _refresh_comment_replies as _refresh_comment_replies,
    _own_comment as _own_comment,
    task_comment_edit as task_comment_edit,
    expire_delegations as expire_delegations,
    task_comment_delete as task_comment_delete,
    PR_IN_TEXT as PR_IN_TEXT,
    review_finding_route as review_finding_route,
    task_human as task_human,
    human_roles as human_roles,
    task_create as task_create,
    title_key as title_key,
    find_similar as find_similar,
    _same_title as _same_title,
    AUTOMATION_TURN as AUTOMATION_TURN,
    _reuse_occurrence as _reuse_occurrence,
    _turn_identity as _turn_identity,
    _retitle as _retitle,
    task_update as task_update,
    person_name as person_name,
    actor_name as actor_name,
    _task_party as _task_party,
    _DELEGATED_SQL as _DELEGATED_SQL,
    task_delegated as task_delegated,
    prime_task_delegated as prime_task_delegated,
    _work_said as _work_said,
    stop_ended_work as stop_ended_work,
    _mirror_task_note as _mirror_task_note,
)

HUB_DIR = Path(__file__).resolve().parent.parent
ROOT = HUB_DIR.parent  # employees are siblings of the hub
DEFAULT_DB = ROOT / "runtime" / "hub.db"


def task_news(sender_id, refs):
    """A Tico message about a task: started, finished. It is the task's own history,
    shown on the task, and it never reaches a person (no delivery, so no unread, Inbox row, digest or push): people are
    not chatted about their own tasks. Bots still get it, as before."""
    return sender_id == TICO_ACTOR and isinstance(refs, dict) and bool(refs.get("task"))


def task_news_sql(m="m"):
    """SQL: the messages row `m` is task news (`task_news`)."""
    refs = f"CASE WHEN json_valid({m}.refs) THEN {m}.refs END"
    return f"({m}.sender_id='{TICO_ACTOR}' AND COALESCE(json_extract({refs},'$.task'),'')<>'')"


# A bot's posts in a task's own thread reach a person only for these reasons: an @mention, a reply to them, or
# following the task (`counts_for_person`). Rows written for any other reason before followers did not count, and
# still do not.
BOT_TASK_KINDS = ("say", "notice", "ask")
BOT_TASK_REASONS = ("mention", "reply", "follower")


def task_post_sql(m="m"):
    """SQL: the messages row `m` is a bot's say, notice or ask in some task's own thread (the thread is a task's
    conversation_id, which tasks_conversation indexes)."""
    return (
        f"({m}.sender_id LIKE 'bot:%' AND {m}.kind IN ('say','notice','ask') "
        f"AND EXISTS (SELECT 1 FROM tasks t WHERE t.conversation_id={m}.conversation_id))"
    )


def delivery_counts_sql(m: str, recipient: str, reason: str) -> str:
    """SQL: a delivery of message `m` to `recipient`, whose reason is the SQL `reason`, is a reason for a person to see
    it. Not when the recipient is a person and the message is task news (`task_news_sql`), nor when it is a bot's post
    in a task's own thread (`task_post_sql`) for a reason outside `BOT_TASK_REASONS`. One rule for the write side
    (threads' primary delivery trigger, `counts_for_person`) and every read side (unread, the Inbox, the sidebar,
    digests), so deliveries already made stop counting without a migration."""
    kept = ",".join(f"'{r}'" for r in BOT_TASK_REASONS)
    return (
        f"NOT ({recipient} LIKE 'human:%' AND ({task_news_sql(m)} "
        f"OR ({task_post_sql(m)} AND COALESCE({reason},'') NOT IN ({kept}))))"
    )


def counts_for_person(conn, message, reason, conversation_id):
    """The Python side of `delivery_counts_sql`: whether a delivery of `message` to a person, for `reason`, in
    conversation `conversation_id`, is written. False for task news, and for a bot's post in a task's thread for a
    reason outside `BOT_TASK_REASONS`. Used by threads._insert_delivery."""
    sender = str(message.get("sender_id") or "")
    if task_news(sender, message.get("refs")):
        return False
    if (
        sender.startswith("bot:")
        and message.get("kind") in BOT_TASK_KINDS
        and reason not in BOT_TASK_REASONS
        and conn.execute("SELECT 1 FROM tasks WHERE conversation_id=? LIMIT 1", (conversation_id,)).fetchone()
    ):
        return False
    return True


REVIEW_OWNER = "assistant"  # rule 8's first review task
FLEET_MAINTAINER = "botops"  # the fleet's maintainer bot: reviews refused writes and may start any bot's task
# Its slug and template. Its id keeps the old name, so every actor string and history row still names it (#4863).
AGENT_OPS_SLUG = "agent-ops"


def agent_ops_slug(conn):
    """The slug Agent Ops is made under: agent-ops, or its id where an older registry bot's own id is agent-ops (no slug
    may name another bot's id)."""
    return FLEET_MAINTAINER if _one(conn, "SELECT 1 FROM bots WHERE id=?", (AGENT_OPS_SLUG,)) else AGENT_OPS_SLUG


BOT_STATES = SV.BOT_STATES
STATUS_STATES = SV.BOT_STATUS_STATES
MESSAGE_KINDS = ("say", "notice", "steer")
# Kinds old rows may still have, read as history only: nothing writes an ask or an answer in a message (a question
# to a person is a message marked ❓, `tico task ask` or `tico chat ask`; to a bot, a DM flagged needs-action).
OLD_MESSAGE_KINDS = ("ask", "answer")
ASK_GONE = (
    "asks are gone: ask a person on a task with tico task ask <task> --to <person> \"<question>\"; "
    "ask a bot with tico message send <bot> \"<question>\" --needs-action"
)
CONVERSATION_KINDS = ("chat", "ask", "task", "notice")
CONVERSATION_SCOPES = ("direct", "personal", "shared", "task")
# A task is open, done or closed. Where it stands in its pipeline and what it waits on are the engine's
# (task_engine, waiting_on), never a status.
TASK_STATUSES = ("open", "done", "closed")
ACTIVE_STATUSES = ("open",)  # not yet finished
TASK_ENDED = {"done": "marked done", "closed": "closed"}
# The product lane is retired. Old rows may still say 'product' (so it is
# still a lane to read and filter), but every new or moved task is company work.
TASK_LANES = ("company", "product")
# People who may move any task: change its state, rank, lane, owner, labels, parent, blockers or
# parent. Keyed on the roster team in
# registry/people.yaml, so adding a mover is a roster edit. The environment owner always may.
MOVER_TEAMS = ("leadership", "product", "engineering")
# Labels are a mover's too, except that a bot may change a classification label on a task it manages
# (_label_writer). Labels Tico acts on stay a mover's: a task goal (execution.task_goal).
WORKFLOW_LABELS = ("goal:on", "goal:off")
# A label refusal counts toward a quarantine once per task in this window (_escalate), so a bot
# retrying a refusal it already had cannot quarantine itself in seconds.
LABEL_REFUSAL_WINDOW_S = 3600
# A task link's kind; the API's TaskLinkView (backend/api_answers/tasks.py) declares the same type.
LinkKind = Literal["pr", "issue", "url", "doc", "worktree", "session"]
LINK_KINDS: tuple[str, ...] = get_args(LinkKind)
TITLE_LINT = os.environ.get("TICO_TITLE_LINT", "warn")  # warn | refuse | off
# Rule 7's writing checks on an item for a person and the shape of an update: warned about with
# the write accepted, refused only when TICO_STYLE_LINT=refuse. Bots lost whole runs rewriting
# for them. A missing title is structural and always refused.
STYLE_LINT = os.environ.get("TICO_STYLE_LINT", "warn")  # warn | refuse | off
CAP_PER_HOUR = 20  # rule 3: messages in one conversation between bots, per hour
UNSOLICITED_PER_DAY = int(os.environ.get("TICO_UNSOLICITED_PER_DAY", "10"))  # rule 4: per human, per bot, per UTC day
HELD_QUEUE_ITEMS = int(os.environ.get("TICO_HELD_QUEUE_ITEMS", "200"))
HELD_QUEUE_BYTES = int(os.environ.get("TICO_HELD_QUEUE_BYTES", "2097152"))
HELD_QUEUE_SENDER_ITEMS = int(os.environ.get("TICO_HELD_QUEUE_SENDER_ITEMS", "50"))
HELD_QUEUE_SENDER_BYTES = int(os.environ.get("TICO_HELD_QUEUE_SENDER_BYTES", "524288"))
REVIEW_AT = 3  # rule 8: refusals in a day that open a review task
QUARANTINE_AT = 10  # rule 8: repeated refusals in a day that hold the task/chat or quarantine the bot
QUARANTINE_TOTAL_AT = 3 * QUARANTINE_AT  # rule 8: any refusals in a day, repeated or not (a loop over new targets)

GENERAL_PIPELINE = "general"  # the pipeline a task goes into when none is named


class Refused(Exception):
    """A write the rules do not allow. `rule` names the rule; `detail` says what to fix."""

    def __init__(self, rule, detail="", severity="normal", task=None):
        super().__init__(f"{rule}: {detail}" if detail else str(rule))
        self.rule = rule
        self.detail = detail
        self.severity = severity
        self.task = task  # the task a `label` refusal was about (refuse)
        # What the caller needs to act on it, sent out beside the rule and the detail: for the task engine's refusals
        # what is missing, the commands allowed next and the task's version (store.refused).
        self.extra = {}
        # The detail and extra as kept on record (the audit, a stored response), when they are not what the caller is
        # told: {"detail", "extra"}. A refusal said to someone who may read a private task it names keeps it off.
        self.stored = None
        self.private = False  # refused on a private task: kept on record as "Private task write refused"


# ----------------------------------------------------------------------------- basics
def now():
    """ISO-8601 UTC to the microsecond: sorts lexicographically, which every query relies on,
    and two writes in one loop never collide."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


def parse_ts(ts):
    """A timestamp this module wrote, back as an aware datetime. None when it cannot be read."""
    if not ts:
        return None
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None


def shift(ts, **kw):
    """`ts` moved by a timedelta, in the same format."""
    at = parse_ts(ts) or datetime.now(timezone.utc)
    return (at + timedelta(**kw)).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


def new_id():
    return str(uuid.uuid4())


def uuid7():
    """A UUIDv7 (RFC 9562): the Unix time in milliseconds, then random bits, so ids sort by creation time."""
    value = bytearray(os.urandom(16))
    value[0:6] = int(datetime.now(timezone.utc).timestamp() * 1000).to_bytes(6, "big")
    value[6] = (value[6] & 0x0F) | 0x70
    value[8] = (value[8] & 0x3F) | 0x80
    return str(uuid.UUID(bytes=bytes(value)))


# A message written in a person's name by someone else's hand says so in refs.via (_write_message): the Assistant,
# Agent Ops, an automation, a personal token ("token"). Slack is the one way a person types a message themselves.
OWN_HAND_VIA = ("slack",)


def delegated(refs) -> bool:
    """Whether a message's refs say it was written in a person's name but not by their hand (refs.via). The same notion
    as task_asks.refuses_ok_by for a request: the Assistant, Agent Ops, a token, anything acting for the person."""
    via = str((_json(refs, {}) or {}).get("via") or "")
    return bool(via) and via not in OWN_HAND_VIA


def by_own_hand(actor) -> bool:
    """Whether this request's act is a person's own, in their own session: not the Assistant, Agent Ops, an automation or
    a personal token acting as them (VIA, BY_TOKEN, set by backend/app.py for the request). The engine's twin of
    task_asks.refuses_ok_by, and the act's twin of typed_by_person: only this lifts a task Late brought to a person."""
    return is_human(actor) and not (VIA.get() or BY_TOKEN.get())


def in_person_name(message):
    """Whether a message is in a person's name: one they typed, one the Assistant, Agent Ops or a token wrote for them
    (they act with the person's rights), or Tico's carrier of one (threads._carrier: refs.carries, refs.from).
    Enough for the claim's order, a snooze or done hold, fences and labels. in_person_name_sql is the row test."""
    message = message or {}
    sender = str(message.get("sender_id") or "")
    if is_human(sender):
        return True
    refs = _json(message.get("refs"), {}) or {}
    return sender == TICO_ACTOR and bool(refs.get("carries")) and is_human(str(refs.get("from") or ""))


def typed_by_person(message):
    """Whether a message is in a person's name and typed by their own hand: not delegated (the Assistant, Agent Ops, a
    token; a carrier copies its source's refs.via). Only that lifts a safeguard against runaway automatic runs and
    spend: the 7 runs and level person, a retry backoff, a usage-limit cooldown. typed_by_person_sql is the row test."""
    return in_person_name(message) and not delegated((message or {}).get("refs"))


def _json(value, default=None) -> Any:
    """A stored JSON column as a value. A row a caller already decoded holds the value itself under the column's
    name (row['refs'] is the dict), so a dict or list passes through."""
    if isinstance(value, (dict, list)):
        return value
    if value in (None, ""):
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def _dump(value):
    return json.dumps(value, sort_keys=True, default=str) if value is not None else None


def sourced_text(text, sources=(), refs=None):
    """Pair generated text with the identities it copies, for message refs or event/history data.

    Keep the pair together when forwarding text to another store: its readers use readable_page_refs before
    projecting away metadata. Existing refs survive, and repeated copies keep only one of each source.
    """
    refs = dict(refs or {})
    kept = list(refs.get("body_sources") or [])
    for source in sources:
        if source and source not in kept:
            kept.append(source)
    if kept:
        refs["body_sources"] = kept
    return text, refs


def answer_text(question, answers, *, text=None, other=None, passed=None, refs=None, file_subject=False):
    """Pair answer prose with sources resolved from the stored question, never from the submitted picks.

    A map names structured picks; a string quotes an option or the question's fallback. Callers may supply their
    prose, but source resolution stays here for held, automatic, quoted and delivered answers alike.
    """
    asked = (question or {}).get("refs") or {}
    questions = asked.get("questions") or []
    passed = passed or {}
    labels = {
        q["id"]: {
            o["label"]: o.get("source") or {"file": o["file"]}
            for o in q.get("options") or []
            if o.get("source") or o.get("file")
        }
        for q in questions
    }
    labels = {qid: sources for qid, sources in labels.items() if sources}
    if isinstance(answers, str):
        wanted = answers.strip().casefold()
        copied = {
            q["id"]: [o["label"] for o in q.get("options") or [] if str(o["label"]).strip().casefold() == wanted]
            for q in questions
        }
    else:
        copied = answers or {}
    sources = [
        source
        for qid, options in labels.items()
        for label, source in options.items()
        if label in copied.get(qid, []) or label in passed.get(qid, [])
    ]
    default = asked.get("if_no_answer") or {}
    if isinstance(answers, str) and answers.strip().casefold() == str(default.get("do") or "").strip().casefold():
        sources.append(default.get("source"))
    if file_subject and (asked.get("target") or {}).get("file"):
        sources.append(asked["target"])
    if text is None:
        lines = [f"{qid}: {', '.join(picks)}" for qid, picks in sorted(copied.items()) if picks]
        text = "\n".join([*lines, *([other] if other else [])])
    refs = dict(refs or {})
    if isinstance(answers, dict) and labels and refs.get("answer"):
        refs["answer"] = {**refs["answer"], "label_sources": labels}
    return sourced_text(text, sources, refs)


def payload_hash(payload):
    """The exact-payload hash rule 6 matches duplicates on."""
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


# ----------------------------------------------------------------------------- connection
def synchronous(default):
    """The PRAGMA synchronous a connection uses: `default`, or OFF when $TICO_SQLITE_SYNC is "off".

    Only the test suite sets it (conftest.py). Each test builds its own database and throws it away, so a sync per
    commit buys nothing there, while a shared host's disk paid for it: two pytest workers on the team runner wrote
    ~30 MB/s, a quarter of the volume's throughput, and pushed the live server's pages out of the cache."""
    return "OFF" if os.environ.get("TICO_SQLITE_SYNC", "").lower() == "off" else default


class _SyncWal:
    """An after-commit callback that fsyncs the WAL: what synchronous=FULL does at commit, for a transaction that was
    opened at NORMAL before it knew it would write money. Equal to every other one, so a transaction queues one. A
    `barrier`: Store.transaction runs it first and lets its error through, so a write that did not reach the disk is
    never answered as done. A failed sync stays owed (`_OWED`): every later write transaction on that file queues it
    again, so a retry that only replays the stored result still waits for the disk."""

    barrier = True

    def __init__(self, path):
        self.path = path

    def __eq__(self, other):
        return isinstance(other, _SyncWal)

    __hash__ = None

    def __call__(self):
        try:
            fd = os.open(self.path + "-wal", os.O_RDONLY)
        except FileNotFoundError:
            _OWED.discard(self.path)
            return
        try:
            os.fsync(fd)
        except BaseException:
            _OWED.add(self.path)
            raise
        finally:
            os.close(fd)
        _OWED.discard(self.path)


_OWED: set[str] = set()  # database files whose WAL sync failed and has not succeeded since


def _main_path(c: sqlite3.Connection) -> str:
    return next((row[2] for row in c.execute("PRAGMA database_list") if row[1] == "main"), "")


def owed_sync(c: sqlite3.Connection) -> None:
    """Store.transaction calls this before every commit: a WAL sync that failed earlier is queued again, so nothing on
    that file (an idempotent replay included) is answered as done until a sync succeeds."""
    hooks = getattr(c, "after_commit", None)
    if not _OWED or hooks is None:
        return
    path = _main_path(c)
    if path in _OWED and _SyncWal(path) not in hooks:
        hooks.append(_SyncWal(path))


def durable_commit(c: sqlite3.Connection) -> None:
    """Make this transaction's commit reach the disk before the request answers, from inside the transaction: SQLite
    refuses to change synchronous once it has begun, so the WAL is fsynced once the commit is done. Nothing to do on a
    connection already at FULL (a `durable` transaction), on one with no after-commit queue (a plain connection), or
    when the test suite turned syncing off."""
    hooks = getattr(c, "after_commit", None)
    if hooks is None or synchronous("NORMAL") == "OFF" or c.execute("PRAGMA synchronous").fetchone()[0] >= 2:
        return
    path = _main_path(c)
    if path and _SyncWal(path) not in hooks:
        hooks.append(_SyncWal(path))


# After a checkpoint the WAL file is cut back to this size, so a migration's peak is not kept on disk.
WAL_SIZE_LIMIT = 64 * 1024 * 1024


def leave_wal_for_litestream(conn):
    """Keep the -wal file on disk when this connection closes, instead of folding it into the database and deleting it.

    SQLite's last close normally checkpoints and deletes the WAL. Litestream resumes from its place in that file, so
    a WAL deleted on every stop makes every start upload the whole database. Checkpoints while the server runs still
    keep the WAL small (journal_size_limit). Explicit `PRAGMA wal_checkpoint` calls are unaffected. Needs Python 3.12+."""
    conn.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
    return conn


def wal_mode(conn, wait=30.0):
    """Switch the file to WAL. Two connections switching a new file at once is the one place SQLite answers "database is
    locked" without waiting for the other (its busy handler is not asked, to avoid a deadlock), so the loser tries again
    until `wait` seconds have passed; the switch itself takes milliseconds."""
    deadline = time.monotonic() + wait
    while True:
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            return
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc) or time.monotonic() >= deadline:
                raise
            time.sleep(0.01)


def connect(path=None):
    """Open (and if need be create) hub.db. WAL, foreign keys on, migrations applied.

    Precedence: the `path` argument, then `$HUB_DB`, then `<projects>/runtime/hub.db`.
    `$HUB_DB` is what the tests and a second checkout set; it is honoured everywhere.
    """
    target = path or os.environ.get("HUB_DB") or DEFAULT_DB
    target = Path(target).expanduser()
    if str(target) != ":memory:":
        target.parent.mkdir(parents=True, exist_ok=True)
    # A file that does not exist yet (or is empty) is new: it takes auto_vacuum=INCREMENTAL before its first table, so
    # the sweeps' freed pages can go back to the disk (store.reclaim_free_pages). An existing file keeps its mode;
    # changing that needs a VACUUM.
    fresh = str(target) == ":memory:" or not target.exists() or target.stat().st_size == 0
    conn = leave_wal_for_litestream(sqlite3.connect(str(target), timeout=30, isolation_level=None))
    conn.row_factory = sqlite3.Row
    if fresh:
        conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
    try:
        wal_mode(conn)
    except Exception:
        conn.close()
        raise
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute(f"PRAGMA synchronous={synchronous('NORMAL')}")
    conn.execute(f"PRAGMA journal_size_limit={WAL_SIZE_LIMIT}")
    try:
        migrate(conn)
    except Exception:
        conn.close()
        raise
    return conn


# The task rows every task read reads, as a table: `SELECT * FROM {TASKS} tasks`. It is the table itself.
TASKS = "tasks"
# A registered computer's row: the identity check and the route's own lookup read it with this one text, so a snapshot
# reads it once (backend/read_cache.py `one`).
RUNNER_SQL = "SELECT * FROM runners_with_state WHERE id=? AND revoked_at IS NULL"
# The open snooze of the task aliased `t` (the engine's `snoozes`), for a filter: `NOT {SNOOZED % 't'}` keeps the tasks
# not snoozed.
SNOOZED = "EXISTS (SELECT 1 FROM snoozes sz WHERE sz.task_id=%s.id AND sz.ended_at IS NULL)"


def migrate(conn):
    """Bring the file to this code's schema: the baseline on a new file, then each migration file it has not run
    (backend/migrations). A database below the compatibility floor is refused before anything is written."""
    from . import migrations

    migrations.apply(conn)
    # The pipelines every company has (General), made when missing on every start, and given their manager once that
    # bot exists (backend/pipeline_settings.py). Here, so a hub opened without the cloud store has them too.
    from . import pipeline_settings

    if conn.in_transaction:
        pipeline_settings.ensure_presets(conn)
    else:
        conn.execute("BEGIN IMMEDIATE")
        try:
            pipeline_settings.ensure_presets(conn)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise


def _row(row):
    return dict(row) if row is not None else None


def _rows(cur):
    return [dict(r) for r in cur.fetchall()]


def _one(conn, sql, args=()):
    from .read_cache import one_dict

    return one_dict(conn, sql, args)


# ----------------------------------------------------------------------------- messages


# One rule decides both whether a new message is charged and which stored messages count: _held_queue_drains,
# read from the stored references. It needs no job or note, so it holds for an external harness's inbox (hermes,
# openclaw and the rest get no job without a delivery computer, and a waking bot-to-bot message gets no carry-note)
# and on a hub database without Store's job queue. A record that settles a message later only ever removes it:
# a job finished or canceled (a duplicate wake), or carry-notes that are no longer waiting.


# ----------------------------------------------------------------------------- tasks
def can_move(conn, actor):
    """Whether this person may move any task: on a mover team in the roster (MOVER_TEAMS).
    The environment owner is decided by the caller."""
    row = human(conn, actor) if is_human(actor) else None
    return bool(row and set(row.get("teams") or []) & set(MOVER_TEAMS))


# Bots the product names in code and refers to by slug (the built-in helpers and the assistant). Their id is their
# slug, so that the actor string the code builds from the constant, `bot:<slug>`, is still the bot's actor. A bot a
# person creates gets a UUIDv7 id (new_bot_id).
PRODUCT_BOT_SLUGS = frozenset(
    {
        FLEET_MAINTAINER,
        RULES_OWNER,
        DESIGN_OWNER,
        "librarian",
        "strategy-owner",
        "general-manager",
        "health-monitor",
        "finance-owner",
        "doc-updater",
        "support-owner",
        "assistant",
        "market-analyst",
        "social-media-manager",
        "cpo",
        "updates-owner",
        "automations-owner",
        TOOLS_OWNER,
    }
)


# ----------------------------------------------------------------------------- chunks


def chunks[T](values: Iterable[T], size: int = 500) -> list[list[T]]:
    """`values` in slices small enough for one statement's `IN (?,...)`. Annotated: inferred, its type differed between
    basedpyright runs on the same code (task_privacy.py:1593 on Nov 7)."""
    values = list(values)
    return [values[start : start + size] for start in range(0, len(values), size)]


# ----------------------------------------------------------------------------- reads


# The inbox reads deliveries (backend/threads.py): a message addressed to the reader, or reaching them another way (a
# mention, a DM), still waiting. The addressee's row follows the message's delivered_at/read_at. The terms repeat the
# partial index message_deliveries_waiting word for word, or SQLite does not use it.
WAITING_TERMS = "d.state IN ('pending','delivered','capped','held')"
# Paged on the delivery's own (created_at, rowid), which the waiting index holds in order: no sort.
UNREAD_PAGE_SQL = (
    "SELECT d.rowid AS _seq, d.created_at AS _at, m.* FROM message_deliveries d "
    "JOIN messages m ON m.id=d.message_id WHERE d.recipient=? AND " + WAITING_TERMS + " "
    "AND " + delivery_counts_sql("m", "d.recipient", "d.reason") + " AND m.deleted_at IS NULL "
    "AND (m.expires_at IS NULL OR m.expires_at > ?) AND d.created_at<=? "
    "AND (d.created_at<? OR d.rowid<?) ORDER BY d.created_at DESC, d.rowid DESC LIMIT ?"
)


TASK_SQL = f"SELECT * FROM {TASKS} tasks WHERE id=?"


# The one-task reads a list page's rows answer: the engine's and privacy's (task_engine.task, waiting_on.prime) and
# H.task's. The same columns of the same table.
_TASK_ROW_READS = ("SELECT * FROM tasks WHERE id=?", TASK_SQL)


# ----------------------------------------------------------------------------- the task calls
# Done, move, close, reassign, asks, answers and snooze (backend/task_calls.py, through backend/hubdb_task_calls.py),
# under the names every caller uses: H.task_move(...). Imported last, where they always were.
from .hubdb_task_calls import (
    _task_calls as _task_calls,
    attempt as attempt,
    task_answer as task_answer,
    task_answer_undo as task_answer_undo,
    task_ask as task_ask,
    task_close as task_close,
    task_done as task_done,
    task_give as task_give,
    task_let_see as task_let_see,
    task_move as task_move,
    task_move_to as task_move_to,
    task_page_attach as task_page_attach,
    task_reassign as task_reassign,
    task_release as task_release,
    task_requeue as task_requeue,
    task_snooze as task_snooze,
    task_try_again as task_try_again,
    task_unsnooze as task_unsnooze,
    task_view as task_view,
    task_waits as task_waits,
    task_withdraw_ask as task_withdraw_ask,
    TASK_NEXT as TASK_NEXT,
    TASK_DONE as TASK_DONE,
    TASK_CLOSED as TASK_CLOSED,
    TASK_REOPEN as TASK_REOPEN,
    task_can_work as task_can_work,
)
