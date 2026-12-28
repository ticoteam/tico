"""Task follower routes, comment edit, delete and resolve."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .store import H
from . import models as M
from .store import Problem
from fastapi import Request
from . import api_routing
from . import org_rule_check
from . import task_calls
from . import task_followers
from . import task_privacy as privacy
from .api_contract import api_v2
from .auth import delegated_unconfirmed
from .api_answers.tasks import CommentResult, TaskFollowers
from .deps import Injected


@dataclass(frozen=True)
class Services:
    mover: Callable[..., Any]
    rule_check: Callable[..., Any]
    rule_task_audience: Callable[..., Any]
    task_place: Callable[..., Any]
    visual_view: Callable[..., Any]


def wire(
    app: Any,
    *,
    mover: Callable[..., Any],
    rule_check: Callable[..., Any],
    rule_task_audience: Callable[..., Any],
    task_place: Callable[..., Any],
    visual_view: Callable[..., Any],
) -> None:
    """The services the follower and comment-edit routes use, kept on the app where the old register call stood, and
    Send anyway's replay of a held comment edit."""
    services = Services(
        mover=mover,
        rule_check=rule_check,
        rule_task_audience=rule_task_audience,
        task_place=task_place,
        visual_view=visual_view,
    )
    app.state.task_followers_routes_services = services
    auth = app.state.deps.auth

    @org_rule_check.replayer("comment_edit")
    def rule_replay_comment_edit(c, bot, hold, replay, ingest, gate=None):
        body = M.TaskComment.model_validate(replay["body"])
        return _comment_edit_write(
            auth, visual_view, c, bot, replay["task"], replay["message"], body, org_rule_check.decided(gate)
        )


def _services(request: Request) -> Services:
    return request.app.state.task_followers_routes_services


def _followers_answer(c, row, who_actor):
    task_id = row["id"]
    actors = [a for a in task_followers.notify_done_actors(c, task_id) if H.task_private_readable(c, a, row)]
    following = who_actor in actors
    return {
        "task_id": task_id,
        "following": following,
        "notify": "done" if following else None,
        "followers": [{"actor": a, "notify": "done"} for a in actors],
    }


router = api_routing.router()


@router.get(
    "/api/v2/tasks/{tid}/followers",
    **api_v2(
        "Tasks",
        "getTaskFollowers",
        "Who opted into being notified when this task ends",
        TaskFollowers,
    ),
)
def get_task_followers(request: Request, tid: str, deps: Injected):
    """Who opted into 'Notify me when done' on this task (`task_notify_done`)."""
    store = deps.store
    auth = deps.auth
    with store.read() as c:
        who = request.state.identity
        task_id = auth.resolve_task(c, who, tid)
        row = auth.task(c, who, task_id, tags=False)
        return _followers_answer(c, row, who.actor)


@router.put(
    "/api/v2/tasks/{tid}/followers",
    **api_v2(
        "Tasks",
        "setTaskFollowers",
        "Turn 'Notify me when done' on or off for a task",
        TaskFollowers,
    ),
)
def put_task_followers(request: Request, tid: str, body: M.TaskFollower, deps: Injected):
    """Turn 'Notify me when done' on or off for yourself, or for another human when you may work the task."""
    auth = deps.auth
    mutate = deps.mutate

    def work(c):
        who = request.state.identity
        task_id = auth.resolve_task(c, who, tid)
        row = auth.task(c, who, task_id, tags=False)
        target = H.resolve_actor(c, body.actor) if body.actor else who.actor
        if body.actor and not target:
            raise Problem("not_found", f"Unknown actor: {body.actor}", 404)
        enabled = bool(body.following) and body.notify != "muted"
        if target != who.actor:
            mover = _services(request).mover(c, who) or None
            if not task_calls.can_work(c, who.actor, row, mover):
                raise Problem("forbidden", "You cannot change notifications for someone else on this task", 403)
        if enabled and target and H.is_human(target) and not H.task_private_readable(c, target, row):
            raise Problem("forbidden", "That person cannot read this task", 403)
        if target and H.is_human(target):
            task_followers.set_notify_done(c, task_id, target, enabled)
        return _followers_answer(c, row, who.actor)

    return mutate(request, body, work)


@router.delete("/api/v2/tasks/{tid}/links/{link_id}")
def delete_task_link(request: Request, tid: str, link_id: M.ID, deps: Injected):
    auth = deps.auth
    mutate = deps.mutate
    mover = _services(request).mover

    def work(c):
        who = request.state.identity
        task_id = auth.resolve_task(c, who, tid)
        row = auth.task(c, who, task_id, tags=False)
        if delegated_unconfirmed(who):
            # Agent Ops acting for a person unlinks only on that person's own tap (a Confirm card).
            return request.app.state.agent_ops_propose(
                c,
                who,
                "DELETE",
                f"/api/v2/tasks/{tid}/links/{link_id}",
                {},
                "Remove a link from “" + row["title"] + "”",
            )
        H.task_unlink(c, who.actor, task_id, link_id, mover=mover(c, who))
        return {"links": H.task_links(c, task_id)}

    return mutate(request, M.Empty(), work)


def _own_comment(auth, c, who, tid, mid, allow_deleted=False):
    """The task that comment `mid` is on, when the caller wrote the comment; a refusal otherwise."""
    task_id = auth.resolve_task(c, who, tid)
    row = auth.task(c, who, task_id, tags=False)
    msg = H.comment_on(c, row, mid)
    if not msg or msg.get("deleted_at") and not allow_deleted:
        raise Problem("not_found", "No such comment on this task", 404)
    if not msg.get("deleted_at"):
        privacy.require_message(c, who, msg)
    # The Assistant and Agent Ops act with a person's rights, but the words are the person's own.
    if who.via:
        raise Problem("forbidden", "Only a comment's author edits or deletes it, signed in as themselves", 403)
    if not H.is_comment(msg):
        raise Problem(
            "forbidden",
            "Only a comment can be edited or deleted, not a question, an answer, a notice or a chat message",
            403,
        )
    if msg["sender_id"] != who.actor:
        raise Problem("forbidden", "Only the person or bot who wrote a comment can edit or delete it", 403)
    return row


@router.post(
    "/api/v2/tasks/{tid}/comments/{mid}",
    **api_v2(
        "Tasks",
        "editTaskComment",
        "Change the text of a comment you wrote; it wakes nobody and is marked edited_at",
        CommentResult,
    ),
)
def task_comment_edit(request: Request, tid: str, mid: str, body: M.TaskComment, deps: Injected):
    """The author changes a comment's text. It wakes nobody and is not sent again; the new text
    is new words to the bot on the task, so it needs what a new comment needs."""
    auth = deps.auth
    mutate = deps.mutate
    s = _services(request)
    rule_check, rule_task_audience, task_place = s.rule_check, s.rule_task_audience, s.task_place
    who = request.state.identity
    if body.attachments:
        raise Problem("validation", "An edit changes only a plain comment's text", 422)
    rc = rule_check(
        who,
        "comment_edit",
        body.text,
        lambda c: rule_task_audience(
            c, auth.task(c, who, auth.resolve_task(c, who, tid), tags=False), who.actor, body.text
        ),
        obj=mid,
        place=task_place(who, tid),
    )
    return mutate(
        request,
        body,
        lambda c: _comment_edit_write(auth, s.visual_view, c, who, tid, mid, body, rc),
        check=lambda c: _own_comment(auth, c, who, tid, mid, allow_deleted=True),
    )


def _comment_edit_write(auth, visual_view, c, who, tid, mid, body, rc=None):
    row = _own_comment(auth, c, who, tid, mid)
    from .task_reads import comment_rights

    comment_rights(c, auth, who, row["id"])
    # Held, the comment keeps its old text.
    rule = org_rule_check.apply(
        c, rc, body.text, {"task": row["id"], "message": mid, "body": body.model_dump(mode="json", by_alias=True)}
    )
    if rule and rule.get("held"):
        return org_rule_check.held_answer(c, who, rule, auth=auth)
    msg = H.task_comment_edit(
        c, who.actor, row["id"], mid, org_rule_check.warned_text(rule, body.text), approval_id=body.approval_id
    )
    return {
        "comment": visual_view(c, who, [msg])[0],
        "comments": visual_view(c, who, H.task_comments(c, row["id"], actor=privacy.actor(who))),
        "woke": False,
        **org_rule_check.answer(rule),
    }


@router.post(
    "/api/v2/tasks/{tid}/comments/{mid}/delete",
    **api_v2(
        "Tasks",
        "deleteTaskComment",
        "Delete a comment you wrote from future comment reads and bot context; existing delivered copies remain",
        CommentResult,
    ),
)
def task_comment_delete(request: Request, tid: str, mid: str, body: M.Empty, deps: Injected):
    """The author takes a comment back: never listed again, never handed to a bot."""
    auth = deps.auth
    mutate = deps.mutate
    visual_view = _services(request).visual_view
    who = request.state.identity

    def work(c):
        row = _own_comment(auth, c, who, tid, mid)
        msg = H.task_comment_delete(c, who.actor, row["id"], mid)
        return {
            "comment": visual_view(c, request.state.identity, [msg])[0],
            "comments": visual_view(
                c,
                request.state.identity,
                H.task_comments(c, row["id"], actor=privacy.actor(request.state.identity)),
            ),
            "woke": False,
        }

    return mutate(request, body, work, check=lambda c: _own_comment(auth, c, who, tid, mid, allow_deleted=True))


@router.post(
    "/api/v2/tasks/{tid}/comments/{mid}/withdraw",
    **api_v2(
        "Tasks",
        "withdrawTaskComment",
        "Take back the @s of a message you wrote on a task, once answered elsewhere: it stays, waits on no one, and "
        "leaves every Inbox it was in",
        CommentResult,
    ),
)
def task_comment_withdraw(request: Request, tid: str, mid: str, body: M.Empty, deps: Injected):
    """The author takes back what a message of theirs on the task asked of people (threads.withdraw_mentions). Any
    message they wrote there that names someone, a comment or a run's reply alike: its words stay as they are."""
    from . import threads

    auth = deps.auth
    visual_view = _services(request).visual_view
    who = request.state.identity

    def own(c):
        row = auth.task(c, who, auth.resolve_task(c, who, tid), tags=False)
        msg = H.comment_on(c, row, mid)
        if not msg or msg.get("deleted_at"):
            raise Problem("not_found", "No such comment on this task", 404)
        privacy.require_message(c, who, msg)
        if who.via:
            raise Problem("forbidden", "Only a message's author withdraws it, signed in as themselves", 403)
        if msg["sender_id"] != who.actor:
            raise Problem("forbidden", "Only the person or bot who wrote a message can withdraw it", 403)
        return row

    def work(c):
        row = own(c)
        msg = threads.withdraw_mentions(c, threads.viewer(auth, who), mid)
        return {
            "comment": visual_view(c, who, [msg])[0],
            "comments": visual_view(c, who, H.task_comments(c, row["id"], actor=privacy.actor(who))),
            "woke": False,
        }

    return deps.mutate(request, body, work, check=own)
