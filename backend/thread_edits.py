# pyright: strict
"""C5, edit and delete: a message's author or a moderator revises or deletes it (`edit_message`, `delete_message`),
its mentions are worked out again, its copies rewritten, and a replicated revision is applied once
(`apply_revision`). Its author can also take back its @s and leave its words (`withdraw_mentions`).

Split out of threads.py, which re-exports every name here, so `threads.edit_message` and `from .threads import ...`
callers are unchanged. This module imports nothing from threads at load, so threads can import it; it reaches threads'
names (its own moved ones too) through `_T()` when it runs, so a test that patches `threads.edit_message` patches every
caller. The contract is docs/dev/threads-contract.md.
"""

from typing import Any, cast

from . import secret_drop
from . import task_text_keys
from .store import H as _hubdb
from .store import Problem

H: Any = _hubdb  # hubdb is partly typed: read it as Any, as the strict hubdb splits read their untyped modules

# What threads re-exports: the private ones too, which threads itself and its callers use.
__all__ = [
    "_own_say",
    "_revise",
    "_has_jobs",
    "_remention",
    "_rewrite_copies",
    "_audited",
    "edit_message",
    "delete_message",
    "take_back",
    "withdraw_mentions",
    "apply_revision",
]


def _T() -> Any:
    from . import threads

    return threads


# ----------------------------------------------------------------------------- C5: edit and delete
def _own_say(c: Any, actor: Any, v: Any, message_id: Any, *, check_writer: Any = True):
    T = _T()
    message = H.message(c, message_id)
    if not message:
        raise Problem("not_found", "Message not found", 404)
    if v is not None and not T.message_readable(c, v, message):
        raise Problem("not_found", "Message not found", 404)
    if message.get("sender_id") != actor:
        raise Problem("forbidden", "Only its author changes a message", 403)
    if message.get("kind") not in T.EDITABLE_KINDS or cast("dict[str, Any]", message.get("refs") or {}).get("carries"):
        raise Problem("kind", "Asks, answers and notices cannot be changed", 422)
    if check_writer:
        thread = T.thread_row(c, message["conversation_id"])
        H._message_writer(c, actor, message, thread)
    return message


def _revise(
    c: Any,
    message: Any,
    actor: Any,
    *,
    body: Any = None,
    deleted: Any = False,
    revision: Any = None,
    purge: Any = False,
):
    """Write the new revision: the row, its history line, and what depends on it (mentions, deliveries, runs not started
    yet and every other copy of its words). `purge`: retention removing it here, so an outside destination is not told;
    its copy is that destination's. Returns (revision, reopened asks, warnings for its author)."""
    T = _T()
    new = int(revision if revision is not None else int(message.get("revision") or 0) + 1)
    now = T._now()
    origin = message.get("origin_id") or message["id"]
    warnings: list[Any] = []
    if deleted:
        c.execute("UPDATE messages SET body='', deleted_at=?, revision=? WHERE id=?", (now, new, message["id"]))
        reopened = [r[0] for r in c.execute("SELECT id FROM messages WHERE answered_by_id=?", (message["id"],))]
        c.execute("UPDATE messages SET answered_by_id=NULL WHERE answered_by_id=?", (message["id"],))
        # Nobody gets a deleted message any more, except an outside destination that already received it: it gets
        # the tombstone below, even while an edit to it was still on its way.
        c.execute(
            "UPDATE message_deliveries SET state='moot', updated_at=? WHERE message_id=? "
            "AND state IN ('pending','capped','held') AND NOT (recipient LIKE 'slack:%' AND delivered_at IS NOT NULL)",
            (now, message["id"]),
        )
        if purge:
            c.execute(
                "UPDATE message_deliveries SET state='moot', updated_at=? WHERE message_id=? AND state='pending'",
                (now, message["id"]),
            )
        if T._has_jobs(c):
            c.execute("UPDATE jobs SET state='canceled' WHERE message_id=? AND state='queued'", (message["id"],))
            c.execute(
                "UPDATE jobs SET state='canceled' WHERE state='queued' AND message_id IN (SELECT carrier_id FROM "
                "message_deliveries WHERE message_id=? AND carrier_id IS NOT NULL)",
                (message["id"],),
            )
        H.expire_delegations(c, message["id"], now)  # the task rights it lent end with it
        c.execute("DELETE FROM message_mentions WHERE message_id=?", (message["id"],))
        c.execute("DELETE FROM message_reactions WHERE message_id=?", (message["id"],))
        c.execute("DELETE FROM message_routes WHERE message_id=?", (message["id"],))
        c.execute("UPDATE conversations SET subject='' WHERE parent_message_id=?", (message["id"],))
        H._withdraw_queued_comment_copies(c, message["id"])
        T._rewrite_copies(c, message, None)
        if reopened:
            H.recount(c, [message.get("sender_id"), message.get("recipient_id")])
    else:
        # An edit is the author speaking again: a withdrawn message counts once more, and its new @s can be withdrawn.
        c.execute(
            "UPDATE messages SET body=?, edited_at=?, revision=?, withdrawn_at=NULL WHERE id=?",
            (body, now, new, message["id"]),
        )
        H._withdraw_queued_comment_copies(c, message["id"], redact=False)
        warnings = T._remention(c, {**message, "body": body, "revision": new}, now)
        T._rewrite_copies(c, message, body)
        reopened = []
    if not purge:
        # Outside destinations get the new revision (an edit, or the tombstone).
        c.execute(
            "UPDATE message_deliveries SET state='pending', revision=?, attempts=0, next_attempt_at=?, error=NULL, "
            "updated_at=? WHERE message_id=? AND recipient LIKE 'slack:%' "
            "AND state IN ('delivered','failed','pending')",
            (new, now, now, message["id"]),
        )
    c.execute(
        "INSERT OR IGNORE INTO message_revisions(id,message_id,origin_id,revision,body,deleted,actor,created_at) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (T._new_id(), message["id"], origin, new, None if deleted else body, int(bool(deleted)), actor, now),
    )
    # A retry of an earlier post or edit keeps its effect but never replays words that were changed or taken back.
    H._refresh_comment_replies(c, H.message(c, message["id"], include_deleted=True))
    return new, reopened, warnings


def _has_jobs(c: Any):
    return H._has_table(c, "jobs")


def _remention(c: Any, message: Any, now: Any):
    """An edit's mentions, against the ones it had. One taken out no longer reaches anyone who has not had it yet, and
    its run does not start; one added is delivered as a post's mention is, under the same cap, wake rule and loop guard.
    Returns the warnings for the author."""
    T = _T()
    thread = T.thread_row(c, message["conversation_id"])
    root = T.root_of(c, thread)
    had = {
        r[0]
        for r in c.execute("SELECT actor FROM message_mentions WHERE message_id=? AND in_audience=1", (message["id"],))
    }
    c.execute("DELETE FROM message_mentions WHERE message_id=?", (message["id"],))
    named, added, warnings = cast("set[Any]", set()), cast("list[Any]", []), cast("list[Any]", [])
    generated = T._refs_of(message).get("no_mentions")  # a generated notice's edit names no one, as its post did not
    asked = T.asked_of(T._refs_of(message), message.get("sender_id"))  # an ask's edit still mentions its person alone
    found: list[Any] = (
        asked
        if asked is not None
        else []
        if generated
        else T.mentions(c, thread, message["body"], author=message.get("sender_id"), refused=warnings)
    )
    for actor, kind in found:
        inside = T.audience_has(c, thread, actor)
        named.add(actor)
        c.execute(
            "INSERT OR IGNORE INTO message_mentions(id,message_id,actor,kind,in_audience,created_at) "
            "VALUES(?,?,?,?,?,?)",
            (T._new_id(), message["id"], actor, kind, int(inside), now),
        )
        if not inside:
            warnings.append({"rule": "mention_outside", "actor": actor})
        elif actor not in had:
            added.append(actor)
    for d in c.execute(
        "SELECT id, recipient, carrier_id FROM message_deliveries WHERE message_id=? AND reason='mention' "
        "AND state='pending'",
        (message["id"],),
    ).fetchall():
        if d["recipient"] not in named:
            c.execute("UPDATE message_deliveries SET state='moot', updated_at=? WHERE id=?", (now, d["id"]))
            if d["carrier_id"] and T._has_jobs(c):
                c.execute("UPDATE jobs SET state='canceled' WHERE message_id=? AND state='queued'", (d["carrier_id"],))
    if added and not T._is_backfill(message.get("refs")):
        c.execute(
            "UPDATE conversations SET last_unread_seq=MAX(last_unread_seq,?) WHERE id=?",
            (message.get("seq") or 0, thread["id"]),
        )
    for actor in added:
        # A mention taken out and put back gets a delivery again; anyone who already has one keeps it, and is not woken
        # twice for one message.
        c.execute(
            "DELETE FROM message_deliveries WHERE message_id=? AND recipient=? AND reason='mention' AND state='moot'",
            (message["id"], actor),
        )
        if c.execute(
            "SELECT 1 FROM message_deliveries WHERE message_id=? AND recipient=?", (message["id"], actor)
        ).fetchone():
            continue
        if actor.startswith("human:"):
            T._deliver_person(c, thread, root, message, actor, "mention", False, warnings)
        elif actor.startswith("bot:"):
            T._deliver_bot(c, thread, root, message, actor, "mention")
    return warnings


def _rewrite_copies(c: Any, message: Any, body: Any):
    """The words a carrier or a deferred note copied from this message follow it: the new text, or none once deleted.
    A note taken back is cancelled, so no later run carries it."""
    T = _T()
    carriers = [
        r[0]
        for r in c.execute(
            "SELECT carrier_id FROM message_deliveries WHERE message_id=? AND carrier_id IS NOT NULL", (message["id"],)
        )
    ]
    text = "" if body is None else f"{message.get('sender_id') or ''} in this thread: {body}"
    for carrier in carriers:
        c.execute("UPDATE messages SET body=? WHERE id=? AND sender_id=?", (text, carrier, H.TICO_ACTOR))
    if H._has_table(c, "notes"):
        if body is None:
            c.execute(
                "UPDATE notes SET body='', canceled_at=COALESCE(canceled_at,?) WHERE message_id=?",
                (T._now(), message["id"]),
            )
        else:
            c.execute("UPDATE notes SET body=? WHERE message_id=?", (str(body)[:2000], message["id"]))


def _audited(message_or_text: Any, revision: Any):
    """What an audit row keeps of a message: its revision and length, never its words (the audit log is read by the
    owner, and a DM or a deleted message's text must not reach them through it)."""
    text = cast("dict[str, Any]", message_or_text).get("body") if isinstance(message_or_text, dict) else message_or_text
    return {"revision": int(revision or 0), "length": len(str(text or ""))}


def edit_message(c: Any, principal: Any, message_id: Any, body: Any):
    T = _T()
    actor, v = T._actor_of(principal)
    message = T._own_say(c, actor, v, message_id)
    text = str(body or "")
    if not text.strip():
        raise Problem("empty", "Write the message", 422)
    if text == message.get("body"):
        return message
    thread = T.thread_row(c, message["conversation_id"])
    if thread is None:
        raise Problem("not_found", "Thread not found", 404)
    if v is not None and not T.can_post(c, v, thread):
        raise Problem("forbidden", "You can read this thread but not post in it", 403)
    secret_drop.refuse(c, thread, actor, text)  # an edit is checked as a new message is
    H.path_mentioned(c, actor, "message", text, thread.get("task_id"))
    revision, _, warnings = T._revise(c, message, actor, body=text)
    from . import rule_breaks

    rule_breaks.retire(c, message_id)  # the old words' questions go; the edit is asked about on its own
    T._event(c, actor, "message.edited", message_id, {"thread": thread["id"], "revision": revision})
    T._audit(
        c, actor, "message:" + message_id, T._audited(message, message.get("revision")), T._audited(text, revision)
    )
    edited = H.message(c, message_id)
    if message.get("in_reply_to"):
        from . import channel_hooks

        channel_hooks.mail().mandate_reply_edited(c, edited)
    return {**edited, "warnings": warnings} if warnings else edited


def delete_message(c: Any, principal: Any, message_id: Any):
    T = _T()
    actor, v = T._actor_of(principal)
    message = T._own_say(c, actor, v, message_id)
    revision, reopened, _ = T._revise(c, message, actor, deleted=True)
    T._event(
        c,
        actor,
        "message.deleted",
        message_id,
        {"thread": message["conversation_id"], "revision": revision, "reopened": reopened},
    )
    T._audit(
        c,
        actor,
        "message:" + message_id,
        T._audited(message, message.get("revision")),
        {"deleted": True, "revision": revision},
    )
    return {"id": message_id, "deleted": True, "revision": revision}


def take_back(c: Any, message_id: Any):
    """Tico takes back a notice of its own that a newer one replaces: gone as a deleted message is, from its chat, its
    reader's Inbox and any run not started. Only a module that posted it calls this; no request names the message."""
    T = _T()
    message = H.message(c, message_id)
    if not message or message.get("sender_id") != H.TICO_ACTOR or message.get("kind") != "notice":
        raise Problem("forbidden", "Tico takes back only its own notices", 403)
    if message.get("deleted_at"):
        return
    revision, _, _ = T._revise(c, message, H.TICO_ACTOR, deleted=True)
    changed = {"thread": message["conversation_id"], "revision": revision}
    T._event(c, H.TICO_ACTOR, "message.deleted", message_id, changed)
    T._audit(
        c,
        H.TICO_ACTOR,
        "message:" + message_id,
        T._audited(message, message.get("revision")),
        {"deleted": True, "revision": revision},
    )


# The deliveries that make a message wait on a person until they post (thread_rail._flags, inbox_threads): an @, a reply
# to one of theirs, an ask, an assignment, or a message written to them. A follower's copy only marks the thread unread,
# which a withdrawn message no longer does (thread_reads.unread_message_sql).
_WAITS_ON = ("mention", "reply", "ask", "assign", "addressed")
# What a bot's run is woken by; one already run is left as it is, as an edit leaves it (`_remention`).
_WAKES = ("mention", "reply")


def withdraw_mentions(c: Any, principal: Any, message_id: Any):
    """Take back the @s of a message its author wrote, for when the question was answered somewhere else. The message
    stays in its thread, marked `withdrawn_at`; what it raised stops waiting: the people it reached no longer have it
    open (their deliveries go moot, so it leaves every Inbox), and a bot's run it would still start does not. Its
    mentions stay on record, so whoever could read it still can. Only its author withdraws it, and only a `say`. A new @
    or message raises the thread again as any post does. Doing it twice changes nothing."""
    T = _T()
    actor, v = T._actor_of(principal)
    message = T._own_say(c, actor, v, message_id, check_writer=False)
    if message.get("withdrawn_at"):
        return message
    mid = message["id"]
    named = c.execute("SELECT 1 FROM message_mentions WHERE message_id=? LIMIT 1", (mid,)).fetchone()
    waits = ",".join("?" * len(_WAITS_ON))
    raised = c.execute(
        f"SELECT 1 FROM message_deliveries WHERE message_id=? AND reason IN ({waits}) LIMIT 1", (mid, *_WAITS_ON)
    ).fetchone()
    if not (named or raised or message.get("in_reply_to")):
        raise Problem("no_mentions", "This message has no @ to withdraw", 422)
    now = T._now()
    # People: every copy that waits on them, whatever came of it, but never an outside destination's.
    c.execute(
        f"UPDATE message_deliveries SET state='moot', updated_at=? WHERE message_id=? AND reason IN ({waits}) "
        "AND recipient LIKE 'human:%' AND state IN ('pending','delivered','read','capped','held')",
        (now, mid, *_WAITS_ON),
    )
    # Bots: a wake not run yet, and its queued job.
    wakes = ",".join("?" * len(_WAKES))
    for d in c.execute(
        f"SELECT id, carrier_id FROM message_deliveries WHERE message_id=? AND reason IN ({wakes}) "
        "AND recipient LIKE 'bot:%' AND state IN ('pending','capped','held')",
        (mid, *_WAKES),
    ).fetchall():
        c.execute("UPDATE message_deliveries SET state='moot', updated_at=? WHERE id=?", (now, d["id"]))
        if d["carrier_id"] and T._has_jobs(c):
            c.execute("UPDATE jobs SET state='canceled' WHERE message_id=? AND state='queued'", (d["carrier_id"],))
    c.execute("UPDATE messages SET withdrawn_at=? WHERE id=?", (now, mid))
    # Every open chat redraws the line, and every follower's lists count it again (no longer unread). The change feed's
    # own trigger reads none of this column, so the rows are written here.
    c.execute(
        "INSERT INTO changes(topic,kind,subject_id,conversation_id,created_at) "
        "SELECT 'messages','update',id,conversation_id,? FROM messages WHERE id=?",
        (now, mid),
    )
    c.execute(
        "INSERT INTO changes(topic,kind,subject_id,created_at) SELECT DISTINCT 'needs','thread',recipient,? "
        "FROM message_deliveries WHERE message_id=? AND recipient LIKE 'human:%'",
        (now, mid),
    )
    T._event(c, actor, "message.withdrawn", mid, {"thread": message["conversation_id"]})
    T._audit(c, actor, "message:" + mid, {"withdrawn": False}, {"withdrawn": True})
    return H.message(c, mid)


def apply_revision(c: Any, origin: Any, *, body: Any = None, deleted: Any = False):
    """A replicated edit or delete (Slack). Highest revision wins; an older or repeated one, or anything
    after a delete, is ignored. Returns the message, or None when nothing was applied."""
    T = _T()
    oid, revision = str(origin.get("origin_id") or ""), int(origin.get("revision") or 0)
    if not oid:
        return None
    row = c.execute("SELECT * FROM messages WHERE origin_id=?", (oid,)).fetchone()
    if row is None:
        return None
    row = dict(row)
    if not deleted:  # a replicated edit is checked as a new message is, before its text is kept anywhere
        thread, author = T.thread_row(c, row["conversation_id"]), str(origin.get("actor") or row["sender_id"])
        secret_drop.refuse(c, thread, author, str(body or ""), "slack")
        # A key in it on a task is kept as a mark in the message and its revision alike (backend/task_text_keys.py).
        body = task_text_keys.mask_outside(c, thread, author, str(body or ""), "slack")
    row["refs"] = T._refs_of(row)  # the table's JSON text, as H.message_view decodes it
    if c.execute("SELECT 1 FROM message_revisions WHERE origin_id=? AND revision=?", (oid, revision)).fetchone():
        return None
    if row.get("deleted_at") or revision <= int(row.get("revision") or 0):
        c.execute(
            "INSERT OR IGNORE INTO message_revisions(id,message_id,origin_id,revision,body,deleted,actor,"
            "created_at) VALUES(?,?,?,?,?,?,?,?)",
            (
                T._new_id(),
                row["id"],
                oid,
                revision,
                None if deleted or row.get("deleted_at") else body,
                int(bool(deleted)),
                str(origin.get("actor") or row["sender_id"]),
                T._now(),
            ),
        )
        return None
    actor = str(origin.get("actor") or row["sender_id"])
    T._revise(c, row, actor, body=None if deleted else str(body or ""), deleted=deleted, revision=revision)
    T._event(
        c,
        actor,
        "message.deleted" if deleted else "message.edited",
        row["id"],
        {"thread": row["conversation_id"], "revision": revision, "replicated": True},
    )
    return H.message(c, row["id"], include_deleted=True)
