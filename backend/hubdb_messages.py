# pyright: strict
"""Messages: saying, the held queue, sessions, notices, delivery and read marks.

`say` and `_say` write a message through `_write_message`; `_held_queue_*`, `held_queue_recheck` and
`unless_queue_full` decide whether a held message is charged; `session_of` and `session_stamp` mark a run's session;
`notice` writes an fyi that leaves the inbox after `NOTICE_DAYS`; `mark_delivered` and `mark_read` mark a message.

Split out of hubdb.py, which re-exports every name here, so `H.say` and `from .hubdb import ...` callers are
unchanged. This module imports nothing from hubdb at load, so hubdb can import it; it reaches hubdb's names (its own
moved ones too) through `_H()` when it runs, so a test that patches `H.say` or `H.now` patches every caller.
`NOTICE_DAYS` moved here because `notice` reads it as a default, at load.
"""

import json
from contextlib import contextmanager
from typing import Any, cast

from . import sources

SRC: Any = sources  # untyped: read through Any, as strict modules read it


# What hubdb re-exports: the private ones too, which hubdb itself and its callers use.
__all__ = [
    "NOTICE_DAYS",
    "check_message_refs",
    "say",
    "_say",
    "_held_queue_drains",
    "_held_queue_settled_sql",
    "_held_queue_pending",
    "_held_queue_admit",
    "held_queue_recheck",
    "unless_queue_full",
    "session_of",
    "session_stamp",
    "_write_message",
    "feed",
    "notice",
    "_secondary_recipient",
    "mark_delivered",
    "mark_read",
]


def _H() -> Any:
    from . import hubdb

    return hubdb


NOTICE_DAYS = 14  # how long a notice stays in the inbox


def check_message_refs(refs: Any, *, make_page: Any = False):
    """Only the task Make page route mints the initiating marker."""
    if refs and ("assistant_thread" in refs or "watch_answered" in refs or "assistant_reply" in refs):
        from .store import Problem

        raise Problem("reference", "Assistant callback references are set by the server", 422)
    if refs and "make_page" in refs and not make_page:
        from .store import Problem

        raise Problem("forbidden", "Use the task’s Make page control", 403)
    if refs:
        from . import person_asks

        if person_asks.forged(refs):
            from .store import Problem

            # An open ask lets its person into the browser it shows (browser_commands.asks_person): only
            # person_asks.mention marks one.
            raise Problem(
                "forbidden", "To ask a person, @mention them in a comment: an ask is marked by the server", 403
            )
    if refs and "comment_ok" in refs:
        from .store import Problem

        # A bound OK's card under a person's comment (backend/comment_cards.py ok_note) is built by the server alone.
        raise Problem("forbidden", "An OK's card in a thread is built by the server alone", 403)
    if refs and any(card in refs or refs.get("card") == card for card in ("key_grant", "access_request")):
        from . import key_grants
        from .store import Problem

        # Only the Tools owner's proposal route builds a key grant card, and only an access request its card
        # (backend/access_requests.py).
        if not key_grants.MINTING.get():
            raise Problem("forbidden", "A key grant or access request card is built by the server alone", 403)


def say(
    conn: Any,
    actor: Any,
    to_actor: Any,
    body: Any,
    conversation_id: Any = None,
    kind: Any = "say",
    refs: Any = None,
    in_reply_to: Any = None,
    wait_s: Any = None,
    *,
    make_page: Any = False,
    turn_post: bool = False,
):
    """The one write every message goes through: rules 1, 2, 3, 4, 7 and 8 all live here."""
    H = _H()
    H.check_message_refs(refs, make_page=make_page)
    on_task = H.message_task_id({"refs": refs}, H.conversation(conn, conversation_id) if conversation_id else None)
    with H.refusal_task(on_task):
        return H._say(
            conn, actor, to_actor, body, conversation_id, kind, refs, in_reply_to, wait_s, turn_post=turn_post
        )


def _say(
    conn: Any,
    actor: Any,
    to_actor: Any,
    body: Any,
    conversation_id: Any,
    kind: Any,
    refs: Any,
    in_reply_to: Any,
    wait_s: Any,
    *,
    turn_post: bool = False,
):
    H = _H()
    H._writer(conn, actor)
    if kind in H.OLD_MESSAGE_KINDS:
        H.refuse(conn, actor, "kind", H.ASK_GONE)
    if kind not in H.MESSAGE_KINDS:
        H.refuse(conn, actor, "kind", f"a message is {'|'.join(H.MESSAGE_KINDS)}, not {kind}")
    severity = H.classify(body, to_actor=H.resolve_actor(conn, to_actor), where="message", actor=actor, conn=conn)
    on_task = (refs or cast("dict[Any, Any]", {})).get("task")
    H.path_mentioned(conn, actor, "task note" if on_task else "message", body, on_task)
    # A message to a paused or quarantined bot is kept: runners claim only active bots' work
    # (execution.claim), so it runs when the bot is back. Refusing a bot's message instead made the
    # sender repeat it and quarantined the sender too, spreading one quarantine to every bot it works with.
    # A note is kept only when held_for says so.
    target = H._reach(conn, actor, to_actor, allow_held=True)
    refs = dict(refs or cast("dict[Any, Any]", {}))
    from . import threads

    if cast(Any, threads).never_wakes(refs, target):
        refs["quiet"] = True  # decided before anything below reads quiet: no hold, no note, no run

    if H.is_bot(actor) and actor == target:
        H.refuse(conn, actor, "self", "a bot cannot send work to itself")

    if conversation_id:
        # A person's old chat with a bot moved into the bot's Home: what still names it (an old task's room, a run
        # that started before the move) is written there (backend/bot_home_merge.py). Only a closed room can have moved.
        conv = H.conversation(conn, conversation_id)
        if conv and conv.get("closed_at"):
            from . import bot_home_merge

            moved = cast(Any, bot_home_merge).home_for(conn, conversation_id)
            if moved:
                conversation_id, conv = moved, H.conversation(conn, moved)
        if not conv:
            H.refuse(conn, actor, "not-found", f"no conversation {conversation_id}")
    else:
        conv = H._pair_conversation(conn, actor, target, "notice" if kind == "notice" else "chat", allow_held=True)

    H._message_writer(conn, actor, {"refs": refs}, conv)

    # rule 4: what a person has to read
    if H.is_bot(actor) and H.is_human(target) and kind in ("say", "notice"):
        if not cast(Any, threads).solicited(conn, conv["id"], actor, target, refs, in_reply_to):
            # Counted per delivery (backend/threads.py): what reached this person, addressed or not.
            n = cast(Any, threads).unsolicited_today(conn, actor, target)
            if n >= H.UNSOLICITED_PER_DAY:
                H.refuse(
                    conn,
                    actor,
                    "unsolicited",
                    f"{n} unsolicited messages to {H.actor_name(conn, target)} today; the cap is "
                    f"{H.UNSOLICITED_PER_DAY}. File a task instead.",
                    severity,
                )
            refs["unsolicited"] = True

    # Token saving (Dev 149): a plain bot-to-bot message waits for the target's next run unless flagged.
    from . import bot_to_bot

    from . import rules as wake_rule_engine

    # A plain bot-to-bot message waits under `bot_to_bot` unless a wake rule says otherwise (backend/rules.py).
    decided = cast(Any, wake_rule_engine).bot_to_bot_decision(conn, actor, target, kind, refs, body, conv, in_reply_to)
    waits = bool(decided and decided.rule == cast(Any, wake_rule_engine).BOT_TO_BOT)
    if waits:
        refs.update(quiet=True, **{cast(Any, bot_to_bot).MARK: cast(Any, bot_to_bot).RULE})
    msg = H._write_message(
        conn,
        actor,
        target,
        body,
        conv,
        kind,
        refs,
        in_reply_to,
        wait_s,
        check_cap=True,
        decided=decided,
        turn_post=turn_post,
    )
    if waits:
        cast(Any, bot_to_bot).hold(conn, msg, H.task(conn, on_task) if isinstance(on_task, str) and on_task else None)
    return msg


def _held_queue_drains(actor: Any, target: Any, refs_json: Any):
    """Whether a bot-to-bot message, stored or about to be stored, is held for the recipient until it resumes.

    The single test for the held queue: admission applies it before insert and the count applies it to every
    pending stored row. A bot's message to itself, a quiet message nothing carries (a wake=False comment, a
    same-state skip) and live run output are never handed over, and charging them would fill the cap for good."""
    if actor == target:
        return False  # enqueue queues no job for a bot's message to itself
    try:
        refs = cast(Any, refs_json if isinstance(refs_json, dict) else json.loads(refs_json or "{}"))
    except ValueError:
        return True
    if not isinstance(refs, dict):
        return True
    refs = cast("dict[str, Any]", refs)
    from . import bot_to_bot, wake_rules

    if refs.get("quiet"):
        held = refs.get(cast(Any, wake_rules).MARK)
        return refs.get(cast(Any, bot_to_bot).MARK) == cast(Any, bot_to_bot).RULE or bool(
            held and held not in cast(Any, wake_rules).SILENT
        )
    live = refs.get("live")
    return not (
        isinstance(live, dict) and cast("dict[str, Any]", live).get("kind") in ("transcript", "decision", "tool")
    )


def _held_queue_settled_sql(conn: Any):
    """SQL true for a stored message a later record says resume will not hand over, on whichever tables exist."""
    H = _H()
    settled: list[Any] = []
    if H._has_table(conn, "jobs"):
        # A runner-delivered bot gets a held message only through its job, so one finished or canceled (a
        # duplicate wake) is never handed over. An external harness's inbox still holds it whatever its job did.
        from .enqueue import external_bot_sql  # pyright: ignore[reportUnknownVariableType]

        settled.append(
            "(NOT " + cast(Any, external_bot_sql)("m.recipient_id") + " AND EXISTS(SELECT 1 FROM jobs j "
            "WHERE j.message_id=m.id) AND NOT EXISTS(SELECT 1 FROM jobs j "
            "WHERE j.message_id=m.id AND j.state NOT IN ('completed','canceled')))"
        )
    waiting = H.NOTE_WAITING_SQL if H._has_table(conn, "attempts") else "n.canceled_at IS NULL"
    settled.append(
        "(EXISTS(SELECT 1 FROM notes n WHERE n.message_id=m.id) AND NOT EXISTS(SELECT 1 FROM notes n "
        f"WHERE n.to_actor=m.recipient_id AND n.message_id=m.id AND {waiting}))"
    )
    return " OR ".join(settled)


def _held_queue_pending(conn: Any, target: Any, *, excluding: Any = None):
    """Per sender, the items and stored bytes of every pending message _held_queue_drains holds for target."""
    H = _H()
    size_sql = "coalesce(length(CAST(m.body AS BLOB)),0) + coalesce(length(CAST(m.refs AS BLOB)),0)"
    totals: dict[Any, Any] = {}
    for r in conn.execute(
        f"SELECT m.sender_id, m.refs, {size_sql} AS bytes FROM messages m WHERE m.recipient_id=? "
        "AND m.delivered_at IS NULL AND m.deleted_at IS NULL AND m.sender_id LIKE 'bot:%' "
        f"AND m.sender_id<>m.recipient_id AND (? IS NULL OR m.id<>?) AND NOT ({H._held_queue_settled_sql(conn)})",
        (target, excluding, excluding),
    ):
        if H._held_queue_drains(r["sender_id"], target, r["refs"]):
            t = totals.setdefault(r["sender_id"], {"items": 0, "bytes": 0})
            t["items"] += 1
            t["bytes"] += r["bytes"]
    return totals


def _held_queue_admit(conn: Any, actor: Any, target: Any, body: Any, refs_json: Any, *, replacing: Any = None):
    """Charge bot-authored pending messages across every room that resume will deliver.

    Called with the final stored text/references under Store's BEGIN IMMEDIATE write transaction,
    immediately before insertion. Permission/contact checks belong to the caller and still run first.
    System notices, people, active recipients and recovery controls retain their existing behavior.
    """
    H = _H()
    if not isinstance(refs_json, str):
        refs_json = H._dump(refs_json) or "{}"  # a message view holds refs decoded; charge its stored text
    if not (H.is_bot(actor) and H.is_bot(target)) or not H._held_queue_drains(actor, target, refs_json):
        return
    state = (H.bot(conn, H.actor_id(target)) or cast("dict[Any, Any]", {})).get("state")
    if state not in H.HELD_STATES:
        return
    totals = H._held_queue_pending(conn, target, excluding=replacing)
    items = sum(t["items"] for t in totals.values())
    size = sum(t["bytes"] for t in totals.values())
    own = totals.get(actor)
    added = len(body.encode("utf-8")) + len(refs_json.encode("utf-8"))
    for label, used, charge, limit in (
        ("recipient item", items, 1, H.HELD_QUEUE_ITEMS),
        ("recipient byte", size, added, H.HELD_QUEUE_BYTES),
        ("your item", own["items"] if own else 0, 1, H.HELD_QUEUE_SENDER_ITEMS),
        ("your byte", own["bytes"] if own else 0, added, H.HELD_QUEUE_SENDER_BYTES),
    ):
        if used + charge > limit:
            H.refuse(
                conn,
                actor,
                "queue_full",
                f"{H.actor_name(conn, target)} is {state}; its held queue is full ({label} limit {limit}). "
                "Already accepted items are kept. Wait until the recipient resumes before sending again. "
                "Waiting does not count against the sender and does not release a quarantine.",
            )


def held_queue_recheck(conn: Any, message_id: Any):
    """Recheck a newly inserted message after its sending path adds stored references, in the same transaction."""
    H = _H()
    msg = H.message(conn, message_id)
    if msg and not msg.get("delivered_at") and not msg.get("deleted_at"):
        H._held_queue_admit(conn, msg["sender_id"], msg["recipient_id"], msg["body"], msg["refs"], replacing=message_id)


def unless_queue_full(conn: Any, write: Any):
    """Run `write`, a system path's one extra message to a bot, so a full held queue withholds only that message.

    Returns (result, None), or (None, the Refused) with everything `write` did undone when the recipient's held
    queue was full. The work around it (a finished run, a stored change) stands: the sender did not choose to
    send, so nothing is refused against it. Any other refusal is raised as before."""
    H = _H()
    conn.execute("SAVEPOINT held_queue_write")
    try:
        out = write()
    except H.Refused as exc:
        if exc.rule == "queue_full":
            conn.execute("ROLLBACK TO held_queue_write")
            conn.execute("RELEASE held_queue_write")
            return None, exc
        conn.execute("RELEASE held_queue_write")
        raise
    except BaseException:
        conn.execute("RELEASE held_queue_write")
        raise
    conn.execute("RELEASE held_queue_write")
    return out, None


@contextmanager
def session_of(agent: Any, sender: Any = None):
    """The writes inside, by `sender` (None: anyone) in a task's own thread, are `agent`'s session messages; None or ""
    for `agent` makes them comments, whoever writes them. A carrier is never stamped (`session_stamp`)."""
    H = _H()
    token = H.SESSION.set((agent, sender) if agent else ("", None))
    try:
        yield
    finally:
        H.SESSION.reset(token)


@contextmanager
def typed_by(auth: Any, who: Any, text: Any, attached: Any = False):
    """The message `who` posts inside is the one this request carries, typed as `text`, with files when `attached`."""
    H = _H()
    token = H.TYPED.set({"auth": auth, "who": who, "text": str(text or ""), "attached": bool(attached)})
    try:
        yield
    finally:
        H.TYPED.reset(token)


def _typed(actor: Any) -> "dict[str, Any] | None":
    """What `typed_by` says of the message `actor` writes now, taken once."""
    H = _H()
    typed = H.TYPED.get()
    if not typed or typed["who"].actor != actor:
        return None
    H.TYPED.set(None)
    return typed


def session_stamp(conn: Any, actor: Any, conv: Any, refs: Any):
    """The agent whose session a message `actor` writes in `conv` belongs to, or None for a comment. Only in a task's
    own thread: what a writer named (`session_of`), else, for a run's own tool call (RUN), its agent when it writes
    on the task that run works. A carrier (refs.carries), Tico's word that starts a run, is stamped where it is written
    (threads._carrier): it is the session message of the agent it wakes."""
    H = _H()
    if not conv or conv.get("kind") != "task" or not conv.get("task_id") or conv.get("parent_id"):
        return None
    if isinstance(refs, dict) and cast("dict[str, Any]", refs).get("carries"):
        return None
    named = H.SESSION.get()
    if named is not None:
        agent, sender = named
        return agent if agent and H.is_bot(agent) and sender in (None, actor) else None
    run = H.RUN.get()
    if not run or not H.is_bot(actor):
        return None
    found = conn.execute("SELECT bot_id, task_id, thread_id FROM attempts WHERE id=?", (run,)).fetchone()
    if not found or "bot:" + str(found[0]) != actor:
        return None
    return actor if conv["task_id"] == found[1] or conv["id"] == found[2] else None


def _write_message(
    conn: Any,
    actor: Any,
    target: Any,
    body: Any,
    conv: Any,
    kind: Any,
    refs: Any,
    in_reply_to: Any,
    wait_s: Any,
    expires_at: Any = None,
    delivered_at: Any = None,
    read_at: Any = None,
    *,
    check_cap: Any = False,
    decided: Any = None,
    outside: Any = None,
    outside_direction: Any = "inbound",
    turn_post: bool = False,
) -> Any:
    H = _H()
    typed = _typed(actor)
    if actor == "bot:librarian":
        body = H.librarian_text(body)
    if conv and ("closed_at" not in conv or conv.get("closed_at")):
        # A person's old chat with a bot is the bot's Home now: whatever writes to the room (a task's notice, a reconnect
        # notice, a run's reply) writes to the Home (backend/bot_home_merge.py). Only a closed room can have moved, so an
        # open one, the common case, costs no lookup.
        from . import bot_home_merge

        moved = cast(Any, bot_home_merge).home_for(conn, conv["id"])
        if moved and moved != conv["id"]:
            conv = H.conversation(conn, moved)
    if (H.VIA.get() or H.BY_TOKEN.get()) and H.is_human(actor):
        # The Assistant, Agent Ops or a personal token wrote this for the person: not by their hand (delegated).
        refs = {**(refs or cast("dict[Any, Any]", {})), "via": H.VIA.get() or "token"}
    from . import channel_hooks, wake_rules

    # A reply to a mailbox mandate Tico asked a person to sign: the word yes alone is for Tico, so it starts no run.
    answers = None
    if in_reply_to and not outside and (H.is_human(actor) or H.is_bot(actor)):
        answers = channel_hooks.mail().mandate_reply(conn, in_reply_to, typed["text"] if typed else body)
        if answers and answers["yes"]:
            refs = {**(refs or cast("dict[Any, Any]", {})), "quiet": True}
    if actor == H.TICO_ACTOR and str(target).startswith("bot:") and H.is_human(cast(Any, wake_rules).CAUSE.get()):
        # Tico's notice of a person's own act keeps who acted: the request's cause ends with it, and the reply
        # rule at the turn's end (execution.quiet_recheck) must still see that a person is owed the answer.
        refs = {
            **(refs or cast("dict[Any, Any]", {})),
            cast(Any, wake_rules).CAUSED_BY: cast(Any, wake_rules).CAUSE.get(),
        }
    # Token saving 2/9: a wake its bot's own write caused, or news about a parked task, waits for the next run. The
    # rules engine (backend/rules.py) decides, names the rule on the message (refs.rule) and fails open.
    from . import threads as thread_rules

    if cast(Any, thread_rules).never_wakes(refs, target) and not (refs or cast("dict[Any, Any]", {})).get("quiet"):
        refs = {**refs, "quiet": True}  # a writer that came here without `say` (a remote author's post)
    from . import rules as wake_rule_engine

    if isinstance(refs, dict) and cast(Any, wake_rule_engine).PARKED_NOTICE in refs:
        refs = {k: v for k, v in cast("dict[str, Any]", refs).items() if k != cast(Any, wake_rule_engine).PARKED_NOTICE}
    if isinstance(refs, dict) and ("by_run" in refs or "turn_post" in refs):
        # Run stamps belong to the server. Strip caller-supplied stamps before they reach the rules.
        refs = {k: v for k, v in cast("dict[str, Any]", refs).items() if k not in ("by_run", "turn_post")}
    decision = (
        None
        if outside
        else cast(Any, wake_rule_engine).judge(conn, actor, target, kind, refs, body, conv, in_reply_to, decided)
    )
    if decision and decision.outcome in ("ask", "action"):
        decision = cast(Any, wake_rule_engine).carry_out(conn, decision, actor, target, kind, refs, body, conv)
    held = None
    if decision:
        refs = cast(Any, wake_rule_engine).stamp(refs, decision)
        held = decision.reason
        if held:
            refs = {**refs, "quiet": True, cast(Any, wake_rules).MARK: held}
    run = H.RUN.get()
    if run and H.is_bot(actor):
        found = conn.execute("SELECT bot_id FROM attempts WHERE id=?", (run,)).fetchone()
        if found and "bot:" + str(found[0]) == actor:
            # A run's own post (a tool call): the chat's status reads it as the run's answer (thread_bot_status), this
            # run's whatever `turn_id` the caller wrote.
            refs = {**(refs or cast("dict[Any, Any]", {})), "by_run": run}
            if turn_post:
                refs["turn_post"] = True
    row: dict[str, Any] = {
        "id": H.new_id(),
        "conversation_id": conv["id"],
        "sender_id": actor,
        "recipient_id": target,
        "kind": kind,
        "body": str(body or ""),
        "refs": H._dump(SRC.stamp(refs or cast("dict[Any, Any]", {}), actor)),
        "in_reply_to": in_reply_to,
        "created_at": H.now(),
        "delivered_at": delivered_at,
        "read_at": read_at,
        "expires_at": expires_at,
        "wait_s": wait_s,
        "channel": outside[0] if outside else None,
        "direction": outside_direction if outside else None,
        "connection_id": outside[1] if outside else "",
        "source_message_id": outside[2] if outside else None,
        "session_agent_id": None if outside else H.session_stamp(conn, actor, conv, refs),
    }
    if delivered_at is None and not outside:
        H._held_queue_admit(conn, actor, target, row["body"], row["refs"])
    # Native threads (backend/threads.py): the origin, revision and restricted flag; the insert trigger adds the seq.
    from . import threads

    cast(Any, threads).stamp(conn, row, conv, refs)
    # Capacity waiting is not loop misconduct, even when this conversation also hit its cap.
    # rule 3: the loop caps.
    if H.is_bot(actor) and H.is_bot(target) and kind != "notice":
        # The cap stops two bots talking in circles, so it counts bot-to-bot messages only: the
        # Tico's notices (a routine's "new task", "finished") and a person's messages are not a
        # loop. A bot's private room with its owner, with a sweep every 30 minutes, could hit
        # the cap on messages of which many were notices or the owner's. One limit (backend/limits.py
        # `bot.message`, refused when full), charged by the message's id. Every such message counts; a message
        # written through threads.post is held by the thread loop guard instead, which makes the run it would start
        # wait (`capped`) rather than refusing the message, so it is counted and never refused here.
        from . import limits

        wants = {f"conv:{conv['id']}": "bot.message"}
        if check_cap and cast(Any, threads).POSTING.get() is None:
            cap_ov = (
                {"bot.message": {"hr": H.CAP_PER_HOUR}}
                if H.CAP_PER_HOUR != limits.CEILINGS["bot.message"]["hr"]
                else None
            )
            taken = limits.take(conn, row["id"], wants, overrides=cap_ov)
            if isinstance(taken, limits.Limited):
                n = taken.first.count
                lim = taken.first.limit
                H.refuse(
                    conn,
                    actor,
                    "cap",
                    f"{n} messages in this conversation in the last hour; the cap is {lim}",
                )
        else:
            limits.record(conn, row["id"], wants)
    conn.execute(
        "INSERT INTO messages (id, conversation_id, sender_id, recipient_id, kind, body, refs, "
        "in_reply_to, created_at, delivered_at, read_at, expires_at, wait_s, origin_id, revision, restricted, "
        "legacy_audience, channel, direction, connection_id, source_message_id, session_agent_id) "
        "VALUES (:id, :conversation_id, :sender_id, :recipient_id, :kind, :body, :refs, "
        ":in_reply_to, :created_at, :delivered_at, :read_at, :expires_at, :wait_s, :origin_id, :revision, "
        ":restricted, :legacy_audience, :channel, :direction, :connection_id, :source_message_id, :session_agent_id)",
        row,
    )
    if decision is not None and getattr(decision, "monitor", None):
        cast(Any, wake_rule_engine).keep_monitored(conn, decision, row)
    H.bump_task(conn, actor, conv, row, refs)  # a message that shows on an open task is an update to it
    if outside:
        conn.execute("UPDATE conversations SET last_message_at=? WHERE id=?", (row["created_at"], conv["id"]))
        written = H.message(conn, row["id"])
        cast(Any, threads).record(conn, written, conv)
        return written
    if H.is_human(actor):
        from . import person_asks, rooms

        room = conv or cast("dict[Any, Any]", {})
        if (
            room.get("archived_at")
            and room.get("scope") == rooms.PERSONAL
            and room.get("room_key") == rooms.ASSISTANT_ROOM
            and room.get("owner_id") == actor
        ):
            # Writing in an archived Assistant thread of their own brings it back to their open threads.
            conn.execute("UPDATE conversations SET archived_at=NULL, updated_at=? WHERE id=?", (H.now(), room["id"]))
        person_asks.replied(conn, row, room, actor)  # their reply to a question put to them resumes its task
        from . import approval_asks

        approval_asks.heard(conn, row, room, actor)  # a reply to a Human approval: the decision model reads it
        if room.get("task_id"):
            from . import setup_drafts

            setup_drafts.answered(conn, room["task_id"], actor, row)  # a setup draft's Approve, Edit or Drop
    if H.is_human(actor) and H.is_bot(target) and row["body"].lstrip().startswith("/"):
        from . import skill_runtime

        cast(Any, skill_runtime).record_thread_usage(conn, row, conv, refs)  # a person's `/name` for a company skill
    from .enqueue import enqueue  # pyright: ignore[reportUnknownVariableType]

    cast(Any, enqueue)(conn, row)  # the job it starts, in this transaction (backend/enqueue.py)
    if not H.run_notice(actor, target):  # Tico's word to a bot is its run's, not news in the room
        conn.execute(
            "UPDATE conversations SET last_message_at=? WHERE id=?", (row["created_at"], row["conversation_id"])
        )
    # A mention outside the audience grants nothing and warns the author (contract §2): carried on the result.
    mention_warnings = (
        cast(Any, threads).record(conn, H.message(conn, row["id"]), conv) or cast("dict[Any, Any]", {})
    ).get("warnings") or cast("list[Any]", [])
    H.event(conn, actor, f"message.{kind}", row["id"], {"to": target, "conversation": conv["id"]})
    if held:
        cast(Any, wake_rules).hold(conn, H.message(conn, row["id"]), held, rule_id=cast(Any, decision).rule)
    written = H.message(conn, row["id"])
    if kind in ("say", "steer") and (H.is_human(actor) or H.is_bot(actor)) and row["body"].strip():
        from . import task_effects

        task_effects.relay_assistant_reply(conn, written, conv)
    if answers or typed:
        channel_hooks.mail().person_wrote(conn, typed, written, answers)
    return {**written, "warnings": mention_warnings} if mention_warnings else written


def feed(conn: Any, target: Any, body: Any, conv: Any, refs: Any = None):
    """Context the system hands a bot to read: a Slack channel digest (backend/modules/channels/slack/slack_gateway.py).

    Written by Tico, not by a bot or a person: nobody said it. It is a turn for the bot
    (enqueue queues its job, as for any message to a bot), but it is quoted Slack text, so the
    escape and lint rules a bot's own words go through do not apply; what it quotes was said
    in a channel the bot is in. Rule 2 still holds: the bot must be active.
    """
    H = _H()
    resolved = H._reach(conn, H.TICO_ACTOR, target)
    return H._write_message(
        conn,
        H.TICO_ACTOR,
        resolved,
        body,
        conv,
        "say",
        {"wake": "feed", **(refs or cast("dict[Any, Any]", {}))},
        None,
        None,
    )


def notice(conn: Any, actor: Any, to_actor: Any, body: Any, refs: Any = None, expires_days: Any = NOTICE_DAYS):
    """An fyi. It is never a task; it leaves the inbox after `expires_days`."""
    H = _H()
    msg = H.say(conn, actor, to_actor, body, kind="notice", refs=refs)
    stop = H.shift(msg["created_at"], days=int(expires_days or H.NOTICE_DAYS))
    conn.execute("UPDATE messages SET expires_at=? WHERE id=?", (stop, msg["id"]))
    return H.message(conn, msg["id"])


def _secondary_recipient(conn: Any, message_id: Any, recipient: Any):
    """True when `recipient` is one of the message's further deliveries (a mention, a DM member), not its addressee:
    their receipt is theirs alone (message_deliveries), the message row's is the addressee's."""
    H = _H()
    if recipient is None:
        return False
    row = H._one(conn, "SELECT recipient_id FROM messages WHERE id=?", (message_id,))
    return bool(row) and row["recipient_id"] != recipient


def mark_delivered(conn: Any, actor: Any, message_id: Any, recipient: Any = None):
    """Tico sets this only once the runtime accepted the input (at-least-once delivery). The addressee's
    delivery row follows the message row (a trigger, backend/threads.py); another recipient's is set here."""
    H = _H()
    if H._secondary_recipient(conn, message_id, recipient):
        conn.execute(
            "UPDATE message_deliveries SET delivered_at=COALESCE(delivered_at,?), state=CASE WHEN "
            "state='pending' THEN 'delivered' ELSE state END, updated_at=? WHERE message_id=? AND recipient=?",
            (H.now(), H.now(), message_id, recipient),
        )
    else:
        conn.execute("UPDATE messages SET delivered_at=? WHERE id=? AND delivered_at IS NULL", (H.now(), message_id))
    H.event(conn, actor, "message.delivered", message_id)
    return H.message(conn, message_id)


def mark_read(conn: Any, actor: Any, message_id: Any, recipient: Any = None):
    H = _H()
    if H._secondary_recipient(conn, message_id, recipient):
        conn.execute(
            "UPDATE message_deliveries SET read_at=COALESCE(read_at,?), state=CASE WHEN state IN "
            "('pending','delivered') THEN 'read' ELSE state END, updated_at=? WHERE message_id=? AND recipient=?",
            (H.now(), H.now(), message_id, recipient),
        )
    else:
        conn.execute("UPDATE messages SET read_at=? WHERE id=? AND read_at IS NULL", (H.now(), message_id))
    H.event(conn, actor, "message.read", message_id)
    return H.message(conn, message_id)
