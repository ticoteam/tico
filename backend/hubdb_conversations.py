# pyright: strict
"""Conversations: opening a thread, the pair's live conversation, a person and bot's Home, and who started one.

`open_conversation` opens a thread between any set of bots and people (reach, rule 2, is checked per participant);
`_pair_conversation` finds or opens the one live conversation of a kind between two actors; `chat_home` is the Home a
person and bot's chat has moved into; `_opener` is who started a conversation.

Split out of hubdb.py, which re-exports every name here, so `H.open_conversation` and `from .hubdb import ...` callers
are unchanged. This module imports nothing from hubdb at load, so hubdb can import it; it reaches hubdb's names (its
own moved ones too) through `_H()` when it runs, so a test that patches `H.event` or `H.conversation` patches every
caller.
"""

from typing import Any, cast


# What hubdb re-exports: the private ones too, which hubdb itself and its callers use.
__all__ = [
    "open_conversation",
    "chat_home",
    "_pair_conversation",
    "_opener",
]


def _H() -> Any:
    from . import hubdb

    return hubdb


def open_conversation(
    conn: Any,
    actor: Any,
    participants: Any,
    kind: Any = "chat",
    subject: Any = "",
    task_id: Any = None,
    scope: Any = None,
    owner_actor: Any = None,
    room_key: Any = None,
    allow_planned: Any = False,
    allow_held: Any = False,
    announce: Any = True,
):
    """A thread between any set of bots and humans. Reach (rule 2) is checked per participant. `announce=False`: the
    caller has not finished it (who reads a task's room depends on the task), and announces it when it has."""
    H = _H()
    H._writer(conn, actor)
    if kind not in H.CONVERSATION_KINDS:
        H.refuse(conn, actor, "kind", f"a conversation is {'|'.join(H.CONVERSATION_KINDS)}, not {kind}")
    people: list[Any] = []
    for p in participants or cast("list[Any]", []):
        resolved = p if H.resolve_actor(conn, p) == actor else H._reach(conn, actor, p, allow_planned, allow_held)
        if resolved not in people:
            people.append(resolved)
    if actor not in people:
        people.insert(0, actor)
    # A person's new DM (any set of people, or bots beyond a canonical one-bot room) is `personal`, however it was
    # asked for: `participants` is for migrated rows alone, and no owner inspection reaches a new DM.
    new_dm = (
        scope is None
        and not task_id
        and H.is_human(actor)
        and len(people) >= 2
        and all(H.is_human(p) or H.is_bot(p) for p in people)
        and (len(people) > 2 or all(H.is_human(p) for p in people))
    )
    if scope is None:
        scope = "task" if task_id else "direct"
        humans = [p for p in people if H.is_human(p)]
        if kind == "chat" and len(humans) == 1 and "bot:assistant" in people:
            scope, owner_actor, room_key = "personal", humans[0], "assistant"
    if scope not in H.CONVERSATION_SCOPES:
        H.refuse(conn, actor, "scope", f"a conversation scope is {'|'.join(H.CONVERSATION_SCOPES)}, not {scope}")
    if scope == "personal":
        humans = [p for p in people if H.is_human(p)]
        owner_actor = owner_actor or (humans[0] if len(humans) == 1 else None)
        if not owner_actor or owner_actor not in people or not H.is_human(owner_actor) or not room_key:
            H.refuse(conn, actor, "scope", "a personal conversation needs one participant owner and a room key")
    if scope == "shared" and not room_key:
        H.refuse(conn, actor, "scope", "a shared conversation needs a room key")
    if str(room_key or "").startswith("live-meeting:"):
        audience = "meeting"
    elif kind == "task" and (task_id or scope == "task"):
        audience = "task"
    elif scope == "personal":
        audience = "personal"
    elif scope == "shared":
        audience = "shared"
        if not owner_actor and room_key:
            owner_actor = "bot:" + str(room_key).split(":", 1)[0]
    else:
        audience = "participants"
    row = {
        "id": H.new_id(),
        "kind": kind,
        "subject": str(subject or ""),
        "task_id": task_id,
        "participants": H._dump(people),
        "scope": scope,
        "owner_id": owner_actor,
        "room_key": room_key,
        "audience": audience,
        "created_at": H.now(),
        "last_message_at": None,
        "closed_at": None,
    }
    conn.execute(
        "INSERT INTO conversations (id, kind, subject, task_id, participants, "
        "scope, owner_id, room_key, audience, created_at, last_message_at, closed_at) "
        "VALUES (:id, :kind, :subject, :task_id, :participants, :scope, :owner_id, "
        ":room_key, :audience, :created_at, :last_message_at, :closed_at)",
        row,
    )
    H.event(conn, actor, "conversation.open", row["id"], {"kind": kind, "scope": scope, "participants": people})
    if new_dm and scope == "direct":
        from . import threads

        cast(Any, threads).personal_dm(conn, row["id"], actor, people)
    made = H.conversation(conn, row["id"])
    if announce:
        from . import threads

        cast(Any, threads)._emit_thread_created(conn, made, actor)
    return made


def chat_home(conn: Any, actor: Any, other: Any, kind: Any = "chat", *, create: Any = True):
    """The Home a message with no room named goes to, when the pair is a person and a bot whose chats have moved into the
    bot's Home (backend/bot_home_merge.py home_for_chat), else None. `kind` is the pair's kind as `_pair_conversation`
    takes it: an ask or a notice is never a chat."""
    H = _H()
    if kind != "chat" or H.is_human(actor) == H.is_human(other):
        return None
    from . import bot_home_merge

    person, bot = (actor, other) if H.is_human(actor) else (other, actor)
    return cast(Any, bot_home_merge).home_for_chat(conn, person, H.actor_id(bot), create=create)


def _pair_conversation(conn: Any, actor: Any, other: Any, kind: Any, subject: Any = "", allow_held: Any = False):
    """The live conversation of this kind between these two, opened if there is none."""
    H = _H()
    want = {actor, other}
    if H.is_human(actor) and H.is_human(other):
        # Two people have one DM, a native row included: its participant list names only its starter.
        from . import threads

        dm = cast(Any, threads)._open_dm(conn, actor, [other])
        if dm:
            return H.conversation(conn, dm)
    home = H.chat_home(conn, actor, other, kind)
    if home:
        return H.conversation(conn, home)
    for row in H._rows(
        conn.execute(
            "SELECT * FROM conversations WHERE kind=? AND closed_at IS NULL AND task_id IS NULL "
            "ORDER BY COALESCE(last_message_at, created_at) DESC LIMIT 200",
            (kind,),
        )
    ):
        if set(H._json(row["participants"], []) or cast("list[Any]", [])) == want:
            return H.conversation(conn, row["id"])
    return H.open_conversation(conn, actor, [actor, other], kind=kind, subject=subject, allow_held=allow_held)


def _opener(conn: Any, conversation_id: Any):
    """Who started this conversation: the first message's sender, else whoever opened it, which may be
    the person even when only notices are in the room.

    Tico's notices do not count: a "New task" notice can land first in a person's chat with a
    bot, and the person's own message after it is what the bot answers."""
    H = _H()
    first = H._one(
        conn,
        "SELECT sender_id FROM messages WHERE conversation_id=? AND sender_id<>? ORDER BY created_at LIMIT 1",
        (conversation_id, H.TICO_ACTOR),
    )
    if first:
        return first["sender_id"]
    row = H._one(
        conn,
        "SELECT actor FROM events WHERE action='conversation.open' AND target=? ORDER BY created_at LIMIT 1",
        (conversation_id,),
    )
    return row["actor"] if row else None
