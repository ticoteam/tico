"""A person's own comment on a task lends that person's own rights, on that task only, to the bot it woke, for the task's
own state: close, done, reopen, a move, a snooze or a new owner (spec "A person's comment can close or move their task").

The bot cites its turn (`on_behalf_of: turn`, the X-Tico-On-Behalf-Of header). The lend holds only when all of this is
true, checked by the server at the moment of the call:
- the caller is a bot in a run, and the message that started the run is a person's own comment on this same task, sent
  to this bot (not the task's request text, not written by a bot or the Assistant in their name, not relayed from
  Slack, mail or a routed channel, not deleted, at most a week old);
- the person is still on the roster (`auth.fresh_identity`): the route then checks the change with that person's rights,
  the same check as their own Close button, so a person who could not do it is refused.
Anything else lends nothing, and no other task is reachable with it."""

from dataclasses import replace
import re
from typing import Any

from .message_via import is_delegated
from .store import H, Problem

# The `via` the bot's writes for the person carry: every event and history row says the bot made it for them.
VIA = "comment"
API = "/api/v2/tasks/"
# This task's own state, one task at a time. Sends, spend, OKs and deletes are never here.
ROUTES = re.compile(API + r"([^/]+)/(move|done|snooze|unsnooze|owner)")
# Words that came through a channel others write in, or that a bot wrote, are no one's own comment.
RELAYED = ("assistant", "slack", "routing", "carried", "mail", "email", "request")
DAYS = 7


def task_ref(method: str, path: str) -> str | None:
    """The task a lendable call names (as written in the path), or None for any other call."""
    found = ROUTES.fullmatch(path.rstrip("/")) if method == "POST" else None
    return found.group(1) if found else None


def started_by(c: Any, who: Any) -> dict[str, Any] | None:
    """The message that started this bot's run, or None."""
    if who.role != "bot" or not who.attempt_id:
        return None
    turn = c.execute(
        "SELECT j.message_id FROM attempts a JOIN jobs j ON j.id=a.job_id WHERE a.id=? AND a.bot_id=?",
        (who.attempt_id, H.actor_id(who.actor)),
    ).fetchone()
    return H.message(c, turn["message_id"]) if turn and turn["message_id"] else None


def why_not(c: Any, who: Any, task_id: str, ref: str) -> str:
    """Why this call borrows no one's rights, or "" when the comment that started the run lends them."""
    msg = started_by(c, who)
    if not msg:
        return "Only a run a person's comment on this task started acts for them"
    if ref not in ("turn", "default", msg["id"]):
        return "Cite the comment that started this run (turn)"
    refs = msg.get("refs") or {}
    if (
        not H.is_human(msg["sender_id"])
        or msg.get("deleted_at")
        or msg["kind"] not in ("say", "answer")
        or not refs.get("comment")
        or is_delegated(refs)
        or any(refs.get(key) for key in RELAYED)
    ):
        return "Only a person's own comment on the task lends their rights; other messages lend nothing"
    if msg.get("edited_at"):
        # The words it asked with are gone, and may have taken the request back: the person asks again.
        return "That comment was edited after it asked; ask the person again"
    if msg["recipient_id"] != who.actor:
        return "That comment was not sent to you"
    if H.message_task_id(msg) != task_id:
        return "A comment lends its writer's rights on its own task only"
    if msg["created_at"] < H.shift(H.now(), days=-DAYS):
        return f"That comment is more than {DAYS} days old; ask the person again"
    return ""


def open_under(c: Any, task_id: str) -> int:
    """How many open tasks sit directly under `task_id`: a close would close them too (task_engine._close_under)."""
    return int(
        c.execute(
            "SELECT count(*) FROM links l JOIN tasks t ON t.id=l.to_task_id WHERE l.from_task_id=? AND t.status='open'",
            (task_id,),
        ).fetchone()[0]
    )


def recheck(c: Any, who: Any, task_id: str, closes: bool = False, refiles: bool = False) -> None:
    """Inside the write: the comment still lends `who` (the person, lent through a bot) its rights on `task_id`. A comment
    deleted, edited away or another task's since the request was lent refuses the write; so does a close that would carry
    the comment past its own task to the tasks under it, and a move to another pipeline, whose readers would then see
    it (sharing is the person's own tap). Nothing to check for anyone not lent by a comment."""
    if getattr(who, "via", None) != VIA:
        return
    bot = replace(who, actor=who.task_actor, role="bot", via=None)
    msg = started_by(c, bot)
    why = why_not(c, bot, task_id, "turn")
    if not why and (not msg or msg["sender_id"] != who.actor):
        why = "Only a run a person's comment on this task started acts for them"
    if why:
        raise Problem("on_behalf_of", why, 403)
    if refiles:
        raise Problem(
            "on_behalf_of",
            "Another pipeline brings its own readers, and a comment never shares a task: ask the person to move it there",
            403,
        )
    if closes and (n := open_under(c, task_id)):
        raise Problem(
            "on_behalf_of",
            f"This task has {n} open sub-task{'s' if n > 1 else ''} that closing it would close too, and a comment "
            "lends rights on its own task only: ask the person to close it themselves",
            403,
        )


def lend(c: Any, auth: Any, who: Any, task_id: str, ref: str) -> Any:
    """The person whose comment started this run, acting through `who` on `task_id`, with their live rights; the write
    records who made it for whom and the comment it came from. Refused (403 on_behalf_of) when the comment lends nothing."""
    why = why_not(c, who, task_id, ref)
    if why:
        raise Problem("on_behalf_of", why, 403)
    msg = started_by(c, who)
    assert msg is not None  # why_not found it
    person = auth.fresh_identity(c, auth.identity_for_actor(c, msg["sender_id"]))
    lent: Any = {"for": person.actor, "cited": msg["id"], "run": VIA, "by": who.actor}
    H.DELEGATION.set(lent)
    H.DELEGATION_ORIGIN.set(
        H.make_delegation_origin(
            principal=person.actor,
            delegate=who.actor,
            via=VIA,
            kind=VIA,
            cited=msg["id"],
            attempt_id=str(who.attempt_id or ""),
            confirmed=False,
        )
    )
    return replace(
        person,
        via=VIA,
        confirmed=False,
        task_actor=who.actor,
        runner_id=who.runner_id,
        attempt_id=who.attempt_id,
        agent=who.agent,
    )
