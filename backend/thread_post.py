# pyright: strict
"""The loop guard and the write door. The guard caps a bot-caused wake past LOOP_GUARD_PER_HOUR in a root (`capped`) and
lets it go later (`resume_capped`, `reopen_due`); `post` is the door REST, the CLI and MCP write through, ending in
hubdb.say or the same insert, with its duplicate check, a task thread's primary recipient and the SSE events.

Split out of threads.py, which re-exports every name here, so `threads.post` and `from .threads import ...` callers are
unchanged. This module imports nothing from threads at load, so threads can import it; it reaches threads' names (its
own moved ones too) through `_T()` when it runs, typed as the threads module itself, so a test that patches
`threads._post` patches every caller. The contract is docs/dev/threads-contract.md.
"""

from contextlib import nullcontext
from typing import Any, cast

from . import secret_drop, task_text_keys
from .thread_narrow import got, has
from .store import H, Problem

# What threads re-exports: the private ones too, which threads itself and its callers use.
__all__ = [
    "_guard_window",
    "_guard_used",
    "_over_guard",
    "_guard_primary",
    "_capped_notice",
    "capped",
    "_involved",
    "resume_capped",
    "_reopened",
    "reopen_windows",
    "reopen_due",
    "_actor_of",
    "_held_answer",
    "_post_making",
    "post",
    "ANSWER_ELSEWHERE",
    "_atomic",
    "_post",
    "_task_primary",
    "_duplicate",
    "_emit_thread_created",
    "_emit_message_created",
    "_emit_message_held",
    "_write_open",
    "_message_view",
]


def _T():  # typed by inference as the threads module itself, so moved code is checked against it
    from . import threads

    return threads


# ----------------------------------------------------------------------------- the loop guard
def _guard_window():
    T = _T()
    return H.shift(T._now(), hours=-1)  # pyright: ignore[reportPrivateUsage, reportUnknownMemberType]


def _guard_used(c: Any, root_id: Any):
    T = _T()
    return c.execute(
        "SELECT COUNT(*) FROM message_deliveries WHERE root_id=? AND created_at>=? AND cause='bot' "
        "AND recipient LIKE 'bot:%' AND mode IN ('steer','queue') AND state<>'capped'",
        (root_id, T._guard_window()),  # pyright: ignore[reportPrivateUsage]
    ).fetchone()[0]


def _over_guard(c: Any, root_id: Any):
    T = _T()
    return T._guard_used(c, root_id) >= T.LOOP_GUARD_PER_HOUR  # pyright: ignore[reportPrivateUsage]


def _guard_primary(c: Any, root: Any, message: Any, bot: Any):
    """A bot's message to a bot through `post`, past the guard: the run it would start waits (`capped`), never lost."""
    T = _T()
    if T._cause(message.get("sender_id")) != "bot" or cast("dict[str, Any]", message.get("refs") or {}).get("quiet"):  # pyright: ignore[reportPrivateUsage]
        return
    n = c.execute(
        "SELECT COUNT(*) FROM message_deliveries WHERE root_id=? AND created_at>=? AND cause='bot' "
        "AND recipient LIKE 'bot:%' AND mode IN ('steer','queue') AND state<>'capped' AND message_id<>?",
        (root["id"], T._guard_window(), message["id"]),  # pyright: ignore[reportPrivateUsage]
    ).fetchone()[0]
    if n < T.LOOP_GUARD_PER_HOUR:
        return
    c.execute(
        "UPDATE message_deliveries SET state='capped', updated_at=? WHERE message_id=? AND recipient=?",
        (T._now(), message["id"], bot),  # pyright: ignore[reportPrivateUsage]
    )
    if c.execute("SELECT 1 FROM jobs WHERE id=? AND state='queued'", (message["id"],)).fetchone():
        c.execute("UPDATE jobs SET state='canceled' WHERE id=? AND state='queued'", (message["id"],))
    T._capped_notice(c, root)  # pyright: ignore[reportPrivateUsage]


def _capped_notice(c: Any, root: Any):
    """One Needs-you event per root while it has capped deliveries (threads.capped lists them)."""
    T = _T()
    if c.execute(
        "SELECT 1 FROM events WHERE action='thread.capped' AND target=? AND created_at>=? LIMIT 1",
        (root["id"], T._guard_window()),  # pyright: ignore[reportPrivateUsage]
    ).fetchone():
        return
    T._event(c, H.TICO_ACTOR, "thread.capped", root["id"], {"limit": T.LOOP_GUARD_PER_HOUR})  # pyright: ignore[reportPrivateUsage]


def capped(c: Any, v: Any):
    """The roots the viewer reads that hold capped wakes: [{root_id, title, count, oldest}]."""
    T = _T()
    v = T.viewer(None, v)
    rows = c.execute(
        "SELECT root_id, COUNT(*) AS n, MIN(created_at) AS oldest FROM message_deliveries "
        "WHERE state='capped' GROUP BY root_id ORDER BY oldest LIMIT 200"
    ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        if r["root_id"] and T.thread_readable(c, v, r["root_id"]):
            t = T.thread_row(c, r["root_id"]) or {}
            out.append(
                {"root_id": r["root_id"], "title": t.get("subject") or "", "count": r["n"], "oldest": r["oldest"]}
            )
    return out


def _involved(c: Any, v: Any, root: Any):
    """The viewer owns the root, is a member or participant, or follows it: whose Needs attention its holds are."""
    T = _T()
    if root.get("owner_id") == v.actor or v.actor in (root.get("participants") or []):
        return True
    if T._is_member(c, v, root["id"]):  # pyright: ignore[reportPrivateUsage]
        return True
    return (
        c.execute(
            "SELECT 1 FROM thread_followers WHERE thread_id=? AND actor=? AND following=1", (root["id"], v.actor)
        ).fetchone()
        is not None
    )


def resume_capped(c: Any, root_id: Any, *, limit: Any = None):
    """Let capped wakes in this root go, oldest first: each starts its run through a carrier. A person posting in the
    root lets them all go; the scheduler (`reopen_windows`) lets go as many as the reopened window allows, and each of
    those counts in the window from now, or the next pass would see room again and the whole backlog would go at once."""
    T = _T()
    rows = c.execute(
        "SELECT d.*, m.conversation_id AS cid FROM message_deliveries d JOIN messages m ON m.id=d.message_id "
        "WHERE d.root_id=? AND d.state='capped' ORDER BY d.created_at, d.id"
        + (" LIMIT %d" % int(limit) if limit is not None else ""),
        (root_id,),
    ).fetchall()
    for d in rows:
        message = H.message(c, d["message_id"])
        thread = T.thread_row(c, d["cid"])
        if not message or not thread:
            c.execute("UPDATE message_deliveries SET state='moot', updated_at=? WHERE id=?", (T._now(), d["id"]))  # pyright: ignore[reportPrivateUsage]
            continue
        carrier = T._carrier(c, thread, message, d["recipient"], d["reason"], None)  # pyright: ignore[reportPrivateUsage]
        if carrier is None:
            c.execute("UPDATE message_deliveries SET state='moot', updated_at=? WHERE id=?", (T._now(), d["id"]))  # pyright: ignore[reportPrivateUsage]
            continue
        now = T._now()  # pyright: ignore[reportPrivateUsage]
        c.execute(
            "UPDATE message_deliveries SET state='pending', carrier_id=?, updated_at=?, created_at=? WHERE id=?",
            (carrier, now, now if limit is not None else d["created_at"], d["id"]),
        )
    if rows:
        T._event(c, H.TICO_ACTOR, "thread.resumed", root_id, {"deliveries": len(rows)})  # pyright: ignore[reportPrivateUsage]
    return len(rows)


def _reopened(c: Any):
    """[(root_id, room)]: the roots with capped wakes whose rolling hour has room, those waiting longest first, at most
    REOPEN_ROOTS. A root with no room has had a full hour's wakes, so it soon gives way to the older ones."""
    T = _T()
    out: list[tuple[str, int]] = []
    for r in c.execute(
        "SELECT root_id FROM message_deliveries WHERE state='capped' AND root_id IS NOT NULL "
        "GROUP BY root_id ORDER BY MIN(created_at) LIMIT ?",
        (T.REOPEN_ROOTS,),
    ).fetchall():
        room = T.LOOP_GUARD_PER_HOUR - T._guard_used(c, r[0])  # pyright: ignore[reportPrivateUsage]
        if room > 0:
            out.append((r[0], room))
    return out


def reopen_windows(c: Any):
    """Let go, in each root with capped wakes, as many as its rolling hour has room for. Returns how many."""
    T = _T()
    return sum(T.resume_capped(c, root_id, limit=room) for root_id, room in T._reopened(c))  # pyright: ignore[reportPrivateUsage]


def reopen_due(store: Any):
    """The scheduler's pass, on every tick and with no model: with nothing capped it reads one index, and it takes the
    write lock only when a window has room."""
    T = _T()
    with store.read() as c:
        if not T._reopened(c):  # pyright: ignore[reportPrivateUsage]
            return 0
    with store.transaction() as c:
        return T.reopen_windows(c)


# ----------------------------------------------------------------------------- the write door
def _actor_of(principal: Any):
    T = _T()
    v = T._as_viewer(principal)  # pyright: ignore[reportPrivateUsage]
    return (v.actor if v else str(principal or "")), v


def _held_answer(c: Any, v: Any, gate: Any) -> dict[str, Any]:
    """A held post's answer as its sender reads it: the authorized hold view (text, can_withdraw, the nonce for a
    reviewer). A caller with no viewer gets the check's own view."""
    from . import org_rule_check

    return cast(
        "dict[str, Any]",
        org_rule_check.held_answer(c, v.who, gate, auth=v.auth) if v else org_rule_check.answer(gate),  # pyright: ignore[reportUnknownMemberType]
    )


def _post_making(
    c: Any, principal: Any, thread_id: Any, body: Any, start: Any, parent_message_id: Any, checked: Any, args: Any
) -> dict[str, Any]:
    """The part of a post that makes its thread: everything is checked, then the org-rule verdict is applied, and only
    a message that goes makes the thread (or the sub-thread). Returns {"held": answer} or the thread to post in."""
    T = _T()
    actor, v = T._actor_of(principal)  # pyright: ignore[reportPrivateUsage]
    if not str(body or "").strip() and not args.get("attachments"):
        raise Problem("empty", "Write the message", 422)
    plan: dict[str, Any] | None = None
    if start is not None:
        if thread_id:
            raise Problem("start", "A post that starts a thread names no thread", 422)
        start = dict(start)
        if "dm" in start:
            members = T._dm_members_for(c, actor, start.get("dm"))  # pyright: ignore[reportPrivateUsage]
            existing = T._open_dm(c, actor, members, legacy=not start.get("private"))  # pyright: ignore[reportPrivateUsage]
            plan = (
                None
                if existing
                else T._create_plan(c, principal, audience="personal", members=members, title=start.get("title") or "")  # pyright: ignore[reportPrivateUsage]
            )
            if existing:
                thread_id = existing
        else:
            allowed = ("title", "audience", "audience_group_id", "members", "task_id", "kind", "pin_for_members")
            plan = T._create_plan(c, principal, **{k: start[k] for k in allowed if k in start})  # pyright: ignore[reportPrivateUsage]
    else:
        parent = H.message(c, parent_message_id)
        thread = T.thread_row(c, thread_id)
        if not parent or thread is None or parent["conversation_id"] != thread["id"]:
            raise Problem("not_found", "Message not found", 404)
        if v is not None and (not T.message_readable(c, v, parent) or not T.can_post(c, v, thread)):
            raise Problem("not_found", "Message not found", 404)
    text: str = str(body or "")
    gate: dict[str, Any] | None = None
    if checked is not None:
        from . import org_rule_check

        replay = {
            "thread_id": thread_id if start is None else None,
            "body": text,
            "kind": args.get("kind"),
            "refs": args.get("refs") or None,
            "parent_message_id": parent_message_id,
            "recipient_id": args.get("recipient_id"),
            "via": args.get("via"),
            "origin": args.get("origin"),
            "attachments": args.get("attachments"),
            # Every post argument Send anyway replays (THREAD_REPLAY), as an in-thread hold stores them. No caller
            # holds a start or a sub-thread's first message with these today (the routes refuse `in_reply_to` beside
            # `parent_message_id`, and `_post` refuses `ask` with either); stored so a new caller loses none.
            "in_reply_to": args.get("in_reply_to"),
            "ask": args.get("ask"),
            "start": start,
        }
        gate = cast(
            "dict[str, Any] | None",
            org_rule_check.apply(c, checked, text, replay, audience_now=org_rule_check.thread_people(c, replay)),  # pyright: ignore[reportUnknownMemberType]
        )
        if gate and gate.get("moved"):
            raise Problem(
                "moved", "The thread changed while the message was checked; send it again", 409, retryable=True
            )
        if gate and gate.get("held"):
            T._emit_message_held(c, T.thread_row(c, thread_id) if thread_id else None, actor, gate)  # pyright: ignore[reportPrivateUsage]
            return {"held": T._held_answer(c, v, gate)}  # pyright: ignore[reportPrivateUsage]
        if gate and gate.get("warn"):
            text = cast(str, org_rule_check.warned_text(gate, text))  # pyright: ignore[reportUnknownMemberType]
    if plan is not None:
        thread_id = got(T._create_from(c, principal, plan))["id"]  # pyright: ignore[reportPrivateUsage]
    elif start is None:
        thread_id = got(T.sub_thread(c, principal, parent_message_id))["id"]
    return {"thread_id": thread_id, "body": text, "gate": gate}


def post(
    c: Any,
    principal: Any,
    thread_id: Any,
    body: Any,
    *,
    kind: Any = "say",
    refs: Any = None,
    parent_message_id: Any = None,
    to_actor: Any = None,
    via: Any = None,
    origin: Any = None,
    checked: Any = None,
    attachments: Any = None,
    start: Any = None,
    in_reply_to: Any = None,
    reach: Any = False,
    unmarked: Any = None,
    ask: Any = None,
):
    """Write a message (contract §3.1). Inside the caller's write transaction; `checked` is the org-rule verdict its
    preflight returned outside it.

    A post that would make a thread (`start`: a new thread's `create` arguments, or `{"dm": [...], "title"}`, with
    `thread_id` None; or a `parent_message_id` with no sub-thread yet) is checked first: a held message makes
    nothing, and its Send anyway replays this same post.

    `reach`: the post is a bot's own write through the API, so whoever it reaches must be in the bot's reach
    (backend/reach.py check_post); a run's reply to what woke it, and a held post a person sends anyway, are not.

    `unmarked`: digests of suspect keys the person un-marked in the Tools chat (backend/secret_drop.py), the only
    suspects its backstop lets through, and only from the web.

    `ask`: the person's answer to a ❓ in this chat by name (`qmark:<id>`, its card): sent only while that ❓ is open,
    and it clears that ❓ alone (question_marks.answer_check), here and in Send anyway's replay."""
    T = _T()
    H.check_message_refs(refs)
    thread = T.thread_row(c, thread_id) if thread_id else start
    on_task = H.message_task_id({"refs": refs}, thread)
    with H.refusal_task(on_task):
        return T._atomic(  # pyright: ignore[reportPrivateUsage]
            c,
            "threads_post",
            lambda: T._post(  # pyright: ignore[reportPrivateUsage]
                c,
                principal,
                thread_id,
                body,
                kind=kind,
                refs=refs,
                parent_message_id=parent_message_id,
                to_actor=to_actor,
                via=via,
                origin=origin,
                checked=checked,
                attachments=attachments,
                start=start,
                in_reply_to=in_reply_to,
                reach=reach,
                unmarked=unmarked,
                ask=ask,
            ),
        )


ANSWER_ELSEWHERE = "A ❓ is answered by name only in your chat with the bot that asked it: reply there in words"


def _atomic(c: Any, name: Any, write: Any):
    """`write()` inside the caller's transaction, or, on a connection with none (a script, a legacy writer on a raw
    connection), inside one of its own that it commits: a read snapshot taken on the way (live_privacy.sources begins
    one when none is open) must never leave the connection in an open transaction that its later writes vanish into."""
    if c.in_transaction:
        return write()
    c.execute(f"SAVEPOINT {name}")
    try:
        out = write()
    except BaseException:
        c.execute(f"ROLLBACK TO {name}")
        c.execute(f"RELEASE {name}")
        raise
    c.execute(f"RELEASE {name}")
    return out


def _post(
    c: Any,
    principal: Any,
    thread_id: Any,
    body: Any,
    *,
    kind: Any,
    refs: Any,
    parent_message_id: Any,
    to_actor: Any,
    via: Any,
    origin: Any,
    checked: Any,
    attachments: Any,
    start: Any,
    in_reply_to: Any,
    reach: Any,
    unmarked: Any = None,
    ask: Any = None,
):
    T = _T()
    actor, v = T._actor_of(principal)  # pyright: ignore[reportPrivateUsage]
    made_gate = None
    if origin and origin.get("origin_id") and start is not None:
        raise Problem("start", "A replicated message posts into a linked thread", 422)
    if ask and (start is not None or parent_message_id):
        raise Problem("validation", "An answer to a ❓ posts in the chat it was asked in", 422)
    if thread_id:
        # A person's old chat with a bot is now part of the bot's Home (backend/bot_home_merge.py).
        from . import bot_home_merge

        thread_id = bot_home_merge.home_for(c, thread_id) or thread_id  # pyright: ignore[reportUnknownMemberType]
    if start is not None or (
        parent_message_id
        and not c.execute("SELECT 1 FROM conversations WHERE parent_message_id=?", (parent_message_id,)).fetchone()
    ):
        if to_actor and not ask and not str(to_actor).startswith("ext:"):
            # Before a hold can be made for it, the same checks as any post `to` someone: See (an unknown or unseen
            # recipient is the same 404), then Write on an agent.
            target = T._named_recipient(c, v, T.thread_row(c, thread_id) if thread_id else None, actor, to_actor)  # pyright: ignore[reportPrivateUsage]
            T._require_agent_write(c, v, actor, target, in_reply_to)  # pyright: ignore[reportPrivateUsage]
        made = T._post_making(  # pyright: ignore[reportPrivateUsage]
            c,
            principal,
            thread_id,
            body,
            start,
            parent_message_id,
            checked,
            dict(
                kind=kind,
                refs=refs,
                recipient_id=to_actor,
                via=via,
                origin=origin,
                attachments=attachments,
                in_reply_to=in_reply_to,
                ask=ask,
            ),
        )
        if made.get("held") is not None:
            return made["held"]
        thread_id, body, parent_message_id, checked = made["thread_id"], made["body"], None, None
        made_gate = made["gate"]  # the verdict was applied as the thread was made: its breaks go on this message
    thread = T.thread_row(c, thread_id)
    if thread is None:
        raise Problem("not_found", "Thread not found", 404)
    if parent_message_id:
        parent = H.message(c, parent_message_id)
        if not parent or parent["conversation_id"] != thread["id"]:
            raise Problem("not_found", "Message not found", 404)
        if v is not None and not T.message_readable(c, v, parent):
            raise Problem("not_found", "Message not found", 404)
        thread = T.sub_thread(c, principal, parent_message_id)
    if v is not None:
        if T.denial(c, v, thread) is not None:
            raise Problem("not_found", "Thread not found", 404)
        if not T.can_post(c, v, thread):
            raise Problem("forbidden", "You can read this thread but not post in it", 403)
    H._message_writer(c, actor, {"refs": refs}, thread)  # pyright: ignore[reportPrivateUsage]
    if origin and origin.get("origin_id"):
        duplicate = T._duplicate(c, origin, thread)  # pyright: ignore[reportPrivateUsage]
        if duplicate is not None:
            return duplicate
    if kind in H.OLD_MESSAGE_KINDS:
        raise Problem("kind", H.ASK_GONE, 422)
    if kind not in ("say", "notice", "steer"):
        raise Problem("kind", "A message is say, notice or steer", 422)
    from . import question_marks

    # A ❓ answered by name is checked before the rule check's verdict: a second tap is refused, never held.
    named, asker = question_marks.answer_check(c, actor, ask, thread or {"id": ""}) if ask else ("", "")
    text: str = str(body or "")
    if not text.strip() and not attachments:
        raise Problem("empty", "Write the message", 422)
    # A key in a person's message to the Tools owner is refused before it is stored, delivered or mirrored.
    secret_drop.refuse(c, thread, actor, text, via, unmarked)
    # A key in text from Slack or mail on a task is stored as a mark (backend/task_text_keys.py): typed in Tico, the
    # request guard refused it already.
    text = task_text_keys.mask_outside(c, thread, actor, text, via)
    given_refs, refs = refs, dict(refs or {})
    if via:
        refs["via"] = via
    if T.quiet_notice({"refs": refs}):
        refs["quiet"] = True  # nor does it start the addressed bot's run (enqueue reads quiet)
    if origin:
        refs["origin"] = {k: origin.get(k) for k in ("origin_id", "revision", "install", "actor") if origin.get(k)}
    if attachments:
        refs["attachments"] = list(attachments)
    # Text Tico carries in for a bot (a draft imported from setup, refs.no_mentions) names nobody: its @words reach no one.
    mentioned = [] if refs.get("no_mentions") else T.mentions(c, thread, text, author=actor)
    found = T.with_reply_mention(c, thread, actor, in_reply_to, mentioned)
    target = None
    if to_actor:
        if str(to_actor).startswith("ext:"):
            raise Problem("recipient", "An outside author cannot receive a thread post", 422)
        target = T._named_recipient(c, v, thread, actor, to_actor)  # pyright: ignore[reportPrivateUsage]
        if not str(target).startswith(T.OUTSIDE_PREFIXES) and not T.audience_has(c, thread, target):
            raise Problem("forbidden", "That teammate cannot read this thread. Add them first.", 403)
        T._require_agent_write(c, v, actor, target, in_reply_to, asker)  # pyright: ignore[reportPrivateUsage]
    elif T.audience_of(T.root_of(c, thread)) in ("personal", "participants") and not has(thread, "get").get(
        "parent_id"
    ):
        others = [a for a in T._dm_members(c, T.root_of(c, thread)) if a != actor]  # pyright: ignore[reportPrivateUsage]
        target = others[0] if len(others) == 1 else None
    if named:
        # A card answers only in the person's 1:1 chat with the bot that asked, the reply to that bot alone: a shared
        # chat's ❓ (a team's Home, a group DM) is answered with a plain reply there, as any message is.
        root = T.root_of(c, thread)
        one_to_one = T.audience_of(root) in ("personal", "participants") and not (thread or {}).get("parent_id")
        peers = [a for a in T._dm_members(c, root) if a != actor] if one_to_one else []  # pyright: ignore[reportPrivateUsage]
        if peers != [asker] or target != asker:
            raise Problem("validation", T.ANSWER_ELSEWHERE, 422)
    if reach and v is not None:
        from . import reach as R

        R.check_post(  # pyright: ignore[reportUnknownMemberType]
            c,
            v.who,  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType]
            thread,
            [a for a, _ in found],
            target if target and not str(target).startswith(T.OUTSIDE_PREFIXES) else None,
            in_reply_to=in_reply_to,
        )
    if target is None and kind in ("say", "steer"):
        # A post on a task's own thread is written to the first bot it gives a turn (its job, ride-along and
        # delegation key off it); the rest of whom it reaches get theirs from `deliver`.
        target = T._task_primary(c, thread, actor, found, in_reply_to, refs)  # pyright: ignore[reportPrivateUsage]
    gate: dict[str, Any] | None = None
    if checked is not None:
        # The org-rule verdict its preflight returned, applied inside the write: a hold writes nothing (no message, no
        # delivery) and answers with the hold; a warning goes on the recipients' copy. The payload is the body the
        # reviewer reads; `replay` is what Send anyway runs (org_rule_check's `threads` replayer: this post again as
        # the person it was held for, the check skipped). Callers preflight with operation `threads`.
        from . import org_rule_check

        replay = {
            "thread_id": thread_id,
            "body": text,
            "kind": kind,
            "refs": given_refs or None,
            "parent_message_id": parent_message_id,
            "recipient_id": to_actor,
            "via": via,
            "origin": origin,
            "attachments": attachments,
            "in_reply_to": in_reply_to,
            **({"ask": ask} if ask else {}),  # a hold from before, or of any other post, is as it was
        }
        gate = cast(
            "dict[str, Any] | None",
            org_rule_check.apply(c, checked, text, replay, audience_now=org_rule_check.thread_people(c, replay)),  # pyright: ignore[reportUnknownMemberType]
        )
        if gate and gate.get("moved"):
            raise Problem(
                "moved", "The thread changed while the message was checked; send it again", 409, retryable=True
            )
        if gate and gate.get("held"):
            T._emit_message_held(c, thread, actor, gate)  # pyright: ignore[reportPrivateUsage]
            return T._held_answer(c, v, gate)  # pyright: ignore[reportPrivateUsage]
        if gate and gate.get("warn"):
            text = cast(str, org_rule_check.warned_text(gate, text))  # pyright: ignore[reportUnknownMemberType]
    assert thread is not None  # found above, or its sub-thread
    # A person's Reply to a ❓'s own message on a task's thread answers that ❓ by name, files or not: a plain post there
    # answers none (question_marks.replied). A task comment has pinned its own already, or none (`no_answer`).
    pinned = (
        question_marks.pinned_by_reply(c, actor, in_reply_to)
        if not named
        and not question_marks.answering_now()
        and in_reply_to
        and question_marks.on_task_thread(c, thread, refs)
        else ""
    )
    token = T.POSTING.set({"origin": origin or {}, "attachments": bool(attachments), "via": via})
    try:
        with question_marks.answering(named or pinned) if named or pinned else nullcontext():
            if target and not str(target).startswith(T.OUTSIDE_PREFIXES):
                message = H.say(c, actor, target, text, thread["id"], kind, refs, in_reply_to=in_reply_to)
            else:
                message = T._write_open(c, actor, text, thread, kind, refs, target, in_reply_to)  # pyright: ignore[reportPrivateUsage]
    finally:
        T.POSTING.reset(token)
    if named and not question_marks.cleared_by(c, named, cast("dict[str, Any]", message or {}).get("id")):
        raise Problem("answered", question_marks.ANSWERED, 409)  # it did not answer that ❓: write nothing
    if message and (gate or made_gate):
        from . import rule_breaks

        rule_breaks.link(
            c,
            gate or made_gate,
            message=message["id"],
            task=H._task_ref(cast("dict[str, Any]", refs or {}).get("task")) or "",  # pyright: ignore[reportPrivateUsage]
        )
    # Here and not in the upload route, so a held message released later (the replay of this post) keeps its files.
    # A picture, video or PDF the preview worker can read gets its row here too (never in blobs.register, which every
    # stored byte goes through), so its /thumb is made for the chat to draw.
    from .file_metadata import MAX_BYTES, derives  # pyright: ignore[reportUnknownVariableType]

    for item in attachments or ():
        if item.get("file_id"):
            continue  # a page's version, named and checked per reader (thread_api.shared_files): no blob of its own
        c.execute("INSERT OR IGNORE INTO message_assets VALUES(?,?)", (message["id"], item["id"]))
        if derives(item.get("content_type"), item.get("name")) and (item.get("size") or 0) <= MAX_BYTES:
            c.execute("INSERT OR IGNORE INTO blob_media(blob_id) VALUES(?)", (item["id"],))
    T._audit(c, actor, "message:" + message["id"], None, {"thread_id": thread["id"], "kind": kind}, via)  # pyright: ignore[reportPrivateUsage]
    return message


def _task_primary(c: Any, thread: Any, author: Any, found: Any, in_reply_to: Any, refs: Any) -> str | None:
    """The bot a post on a task's own thread (not a sub-thread) goes to: the first bot `plan` gives a turn (an
    @mention, or the author a person's Reply answers). None when it gives none, or the thread is not a task's. A way that defers but reaches its
    bot queued (Defer never and an @mention) loses its quiet in `refs`, so the bot's job is queued."""
    T = _T()
    root = T.root_of(c, thread)
    if thread.get("parent_id") or T.audience_of(root) != "task":
        return None
    way, defer_for = T.message_way(refs)
    system = T.system_line({"sender_id": author, "refs": refs, "kind": "say"}, posting={})
    for r in T.plan(
        c,
        thread,
        author,
        found=[(a, k) for a, k in found if T.audience_has(c, thread, a)],
        in_reply_to=in_reply_to,
        way=way,
        defer_for=defer_for,
        system=system,
        root=root,
    ):
        if r["reason"] == "reply" and T._cause(author) == "bot":  # pyright: ignore[reportPrivateUsage]
            continue  # a bot's reply to a bot waits under bot_to_bot in `deliver`, never promoted to a turn here
        if r["actor"].startswith("bot:") and r["mode"] in ("steer", "queue", "defer") and T._reachable(c, r["actor"]):  # pyright: ignore[reportPrivateUsage]
            if r["mode"] == "queue" and way == "defer":
                refs.pop("quiet", None)
                refs["delivery"] = "queue"
            return r["actor"]
    return None


def _duplicate(c: Any, origin: Any, thread: Any):
    """A repeat of a replicated message (same origin and revision), checked once the writer may post here: the
    existing message, when it is in this thread and came from the same signer; else 409 (an origin is never
    reused across threads or installs)."""
    found = c.execute(
        "SELECT message_id FROM message_revisions WHERE origin_id=? AND revision=?",
        (origin["origin_id"], int(origin.get("revision") or 0)),
    ).fetchone()
    if not found:
        return None
    existing = H.message(c, found[0], include_deleted=True)
    stored: dict[str, Any] = (
        cast("dict[str, Any]", cast("dict[str, Any]", existing or {}).get("refs") or {}).get("origin") or {}
    )
    signer = str(stored.get("install") or str(origin["origin_id"]).rpartition("@")[2])
    if (
        existing is None
        or existing.get("conversation_id") != thread["id"]
        or signer != str(origin.get("install") or signer)
    ):
        raise Problem("origin_taken", "That origin belongs to another message", 409)
    return {**existing, "duplicate": True}


# Outgoing thread webhooks (backend/thread_webhooks.py): create, every written message (`record`) and a held post each
# call one. Inside the write transaction, so a rolled-back write queues nothing; they only enqueue and never raise.
def _emit_thread_created(c: Any, thread: Any, actor: Any = None):
    """Every way of making a thread ends here, so a webhook or a rule hears one event of one shape: a thread from a legacy
    writer stores no audience (its columns imply it, and its root decides for a sub-thread), and a shared room no owner."""
    T = _T()
    from . import thread_webhooks

    starter = actor or thread.get("owner_id") or (thread.get("participants") or [None])[0]
    facts = {**thread, "audience": T.audience_of(T.root_of(c, thread)), "owner_id": T.home_owner(thread)}
    thread_webhooks.thread_created(c, facts, starter)  # pyright: ignore[reportUnknownMemberType]


def _emit_message_created(c: Any, thread: Any, message: Any):
    from . import thread_webhooks

    thread_webhooks.message_created(c, message, thread, message.get("sender_id"))  # pyright: ignore[reportUnknownMemberType]


def _emit_message_held(c: Any, thread: Any, actor: Any, verdict: Any):
    """A held post writes no message, so the event names the hold. A held first message (no thread yet) has no
    readers to tell, so it sends nothing; the hold reaches its reviewer through Needs you."""
    if thread is None or not cast("dict[str, Any]", verdict or {}).get("hold_id"):
        return
    from . import thread_webhooks

    hold_id = verdict["hold_id"]
    held = {"id": hold_id, "conversation_id": thread["id"], "sender_id": actor, "kind": "say"}
    thread_webhooks.message_held(  # pyright: ignore[reportUnknownMemberType]
        c, held, thread, hold_id, cast("dict[str, Any]", verdict.get("rule") or {}).get("id"), actor
    )


def _write_open(c: Any, actor: Any, text: Any, thread: Any, kind: Any, refs: Any, target: Any, in_reply_to: Any = None):
    """A message addressed to nobody (or to an outside destination): the guards hubdb.say runs that do not need a
    recipient, then the same insert."""
    on_task = H.message_task_id({"refs": refs}, thread)
    H._writer(c, actor, task_id=on_task)  # pyright: ignore[reportPrivateUsage]
    H.path_mentioned(c, actor, "task note" if on_task else "message", text, on_task)
    return H._write_message(c, actor, target, text, thread, kind, refs, in_reply_to, None)  # pyright: ignore[reportPrivateUsage]


def _message_view(c: Any, message: Any, warnings: Any = None):
    out = dict(message)
    if warnings:
        out["warnings"] = list(out.get("warnings") or []) + warnings
    return out
