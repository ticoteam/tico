"""Task comment and reader routes: comment writes, tree, links, readers."""

import asyncio

from .store import H
from . import models as M
from .store import Problem, reject_probe
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from fastapi import Request
from pydantic import Field
from . import api_routing
from . import bot_to_bot
from . import counsel
from . import delivery
from . import org_rule_check
from . import rule_breaks
from . import task_privacy as privacy
from . import teammate_access
from . import visuals
from .auth import delegated_unconfirmed
from .api_contract import ASK_REFUSED, api_v2
from .api_answers.tasks import CommentResult, HeldWrite, TaskComments
from .deps import Deps, Injected
from .hubdb_task_access import COMPANY_READERS_NOTE
from .media import THREAD_MESSAGE_UPLOAD, message_rule_text, upload_contract, write_upload
from .blobs import register


# What a bot is told when it comments on its own task during its turn (decision (c): a bot talks one way).
OWN_TURN = (
    "Your reply at the end of this turn is posted on this task: say it there. To ask a person, @mention them in it."
)


@dataclass(frozen=True)
class Services:
    comment_bot: Callable[..., Any]
    comment_way_for: Callable[..., Any]
    mover: Callable[..., Any]
    rule_check: Callable[..., Any]
    rule_comment_audience: Callable[..., Any]
    send: Callable[..., Any]
    task_place: Callable[..., Any]
    visual_view: Callable[..., Any]


def wire(
    app: Any,
    *,
    comment_bot: Callable[..., Any],
    comment_way_for: Callable[..., Any],
    mover: Callable[..., Any],
    rule_check: Callable[..., Any],
    rule_comment_audience: Callable[..., Any],
    send: Callable[..., Any],
    task_place: Callable[..., Any],
    visual_view: Callable[..., Any],
) -> None:
    """The services the comment and reader routes use, kept on the app where the old register call stood, and Send
    anyway's replay of a held comment."""
    services = Services(
        comment_bot=comment_bot,
        comment_way_for=comment_way_for,
        mover=mover,
        rule_check=rule_check,
        rule_comment_audience=rule_comment_audience,
        send=send,
        task_place=task_place,
        visual_view=visual_view,
    )
    app.state.task_comments_routes_services = services
    auth = app.state.deps.auth

    def rule_comment_replay_audience(c, bot, replay):
        return _comment_audience(auth, rule_comment_audience, c, bot, replay["task"], _replay_body(replay))

    def rule_comment_replay_prepare(store, bot, replay):
        held_body = _replay_body(replay)
        return visuals.prepare(
            store,
            bot,
            app.state.files,
            app.state.blobs,
            held_body.attachments,
            resolve_task=lambda c: auth.resolve_task(c, bot, replay["task"]),
        )

    @org_rule_check.replayer("comment", prepare=rule_comment_replay_prepare, audience=rule_comment_replay_audience)
    def rule_replay_comment(c, bot, hold, replay, prepared, gate=None):
        return _comment_write(
            app,
            auth,
            services,
            c,
            bot,
            replay["task"],
            _replay_body(replay),
            org_rule_check.decided(gate),
            uploads=replay.get("uploads"),
            prepared=prepared if isinstance(prepared, visuals.PreparedVisuals) else None,
        )


class TaskSessionUpload(M.Contract):
    """A message to an agent's task session, with files and optional text."""

    to: M.ID
    text: str = Field("", max_length=200_000)

    def comment(self) -> M.TaskComment:
        return M.TaskComment.model_construct(text=self.text, to=self.to)


def _replay_body(replay):
    body = replay["body"]
    if replay.get("uploads"):
        return TaskSessionUpload.model_validate(body).comment()
    # Comments held before questions became @mentions can still carry ask and no_answer.
    return M.TaskComment.model_validate({k: v for k, v in body.items() if k not in ("ask", "no_answer")})


def _services(request: Request) -> Services:
    return request.app.state.task_comments_routes_services


router = api_routing.router()


def _reply_target(c, who, row, body):
    """The message a Reply answers (`in_reply_to`): one on this task the writer reads, else 422."""
    if not body.in_reply_to:
        return None
    msg = H.comment_on(c, row, body.in_reply_to)
    try:
        if msg and not msg.get("deleted_at"):
            privacy.require_message(c, who, msg)
            return msg
    except Problem:
        pass
    raise Problem("validation", "That is not a message on this task", 422)


def _session_target(auth, c, who, row, body):
    """The agent a session message (`to`) is written to: an active agent the writer may see that reads the task,
    else 422 (the same answer whether or not it exists). A person who may not direct the task's agents gets 403
    first, so they learn nothing about which agents exist or read it; a writer without Write on the agent gets the
    403 any send to it gets."""
    if not body.to:
        return None
    from .chat_goals import may_direct

    if who.role != "bot" and not may_direct(c, who, row):
        raise Problem("delivery", "Only someone on this task can message its agents", 403)
    if body.public or body.delivery == "goal" or body.in_reply_to:
        raise Problem(
            "validation",
            "A message to an agent's session is plain: send it without public, goal or in_reply_to",
            422,
        )
    agent = H.resolve_actor(c, body.to)
    found = H.bot(c, H.actor_id(agent)) if agent and H.is_bot(agent) else None
    if (
        not found
        or found.get("state") not in ("active", "paused", "quarantined")  # a held agent gets it on release
        or teammate_access.Known(c, who, auth).unseen_of([agent])
        or not H.task_private_readable(c, agent, row)
    ):
        raise Problem("validation", "No agent by that name can read this task", 422)
    # A session message is a request to the agent, as a message to it anywhere is (recipients.require_recipient):
    # Write on it, else the same 403 every send gives. Being on the task (may_direct) is not Write on its agents.
    auth.require_write(c, who, H.actor_id(agent), missing="No agent by that name can read this task")
    return agent


def _needs_action_owner(c, who, row, body, session, replied, conv, *, mentions=None):
    """When `needs_action` is set without an explicit target (@mention, session, or reply), target the task's
    owner bot if it is a readable bot other than the commenter. `mentions` is whom the text @mentions, when the
    caller has read them already."""
    from . import threads

    if not body.needs_action or session or replied:
        return None
    owner = row["owner_id"]
    if not (H.is_bot(owner) and owner != who.actor and H.task_private_readable(c, owner, row)):
        return None
    if mentions is None:
        mentions = threads.mentions(c, conv, body.text, author=who.actor) if conv and body.text else []
    return None if mentions else owner


def _recipients(c, who, row, body, session, replied, *, conv=None, mentions=None):
    """Everyone a comment is written to, once its `to` (`session`) and Reply (`replied`) are checked: that agent, the
    author it answers, whom its text @mentions, and (with needs_action and no other target) the task's owner bot.
    The org rule check's audience reads this one list (`comment_audience`) in the preflight, the
    write and Send anyway's replay. `conv` and `mentions` are the task's thread and whom the text @mentions, when the
    caller has read them already."""
    from . import threads

    out = [session]
    if replied and str(replied.get("sender_id") or "").startswith(("human:", "bot:")):
        out.append(replied["sender_id"])
    if mentions is None:
        conv = conv or (H.conversation(c, row["conversation_id"]) if row.get("conversation_id") else None)
        mentions = threads.mentions(c, conv, body.text, author=who.actor) if conv and body.text else []
    out += [a for a, _ in mentions]
    if owner := _needs_action_owner(c, who, row, body, session, replied, conv, mentions=mentions):
        out.append(owner)
    return [a for a in dict.fromkeys(out) if a and a != who.actor]


def _addressed_bot(c, who, row, text, replied, *, conv=None, mentions=None):
    """The first bot a comment addresses (threads.plan): one it @mentions that reads the task, or the bot a
    person's Reply answers. A plain comment addresses nobody. On a task with no thread of its own (filed into a shared
    chat) every comment goes to its holder bot (hubdb.task_comment). `conv` and `mentions` as in `_recipients`."""
    from . import task_followers, threads

    conv = conv or (H.conversation(c, row["conversation_id"]) if row.get("conversation_id") else None)
    if not conv:
        return None
    if not task_followers.thread_id(c, row):
        owner = row["owner_id"]
        return owner if H.is_bot(owner) and owner != who.actor else None
    if mentions is None:
        mentions = threads.mentions(c, conv, text, author=who.actor)
    found = threads.with_reply_mention(c, conv, who.actor, replied, mentions)
    return next((a for a, _ in found if H.is_bot(a) and H.task_private_readable(c, a, row)), None)


def _comment_write(app, auth, s, c, who, tid, body, rc=None, reader=None, prepared=None, *, uploads=None, judged=None):
    """One task comment, as `POST /api/v2/tasks/{tid}/comments` writes it and Send anyway replays it."""
    reader = reader or who
    mark = H.jobs_mark(c)
    task_id = auth.resolve_task(c, who, tid)
    row = auth.task(c, who, task_id, tags=False)
    from . import threads
    from .chat_goals import may_direct, own_room, set_goal
    from .task_reads import refuse_comment

    refuse_comment(c, auth, who, row)
    session = _session_target(auth, c, who, row, body)
    replied = _reply_target(c, who, row, body)
    # Whom the text @mentions is read once, for the rule check's audience and for the bot it wakes: nothing between the
    # two changes it. A goal or a session message names its bot itself, so only a rule check needs it there.
    conv, mentions = None, []
    if rc is not None or not (session or body.delivery == "goal"):
        conv = H.conversation(c, row["conversation_id"]) if row.get("conversation_id") else None
        if conv and body.text:
            mentions = threads.mentions(c, conv, body.text, author=who.actor)
    # The org rule check (backend/org_rule_check.py), applied before anything is written: held, nothing is.
    audience = None
    if rc is not None:
        also = _recipients(c, who, row, body, session, replied, conv=conv, mentions=mentions)
        audience = s.rule_comment_audience(c, who, row, body.text, *also)
    replay = {"task": task_id, "body": body.model_dump(mode="json", by_alias=True)}
    if uploads:
        replay.update(body={"text": body.text, "to": body.to}, uploads=uploads)
    rule = org_rule_check.apply(
        c,
        rc,
        body.text,
        replay,
        audience_now=audience,
        judged=judged,
    )
    if rule and rule.get("moved"):
        raise Problem("moved", "Who this goes to changed while it was checked; send it again", 409, retryable=True)
    if rule and rule.get("held"):
        return org_rule_check.held_answer(c, who, rule, auth=auth)
    text = org_rule_check.warned_text(rule, body.text)
    attached, report = visuals.attach(
        c, who, app.state.files, app.state.blobs, body.attachments, task_id=task_id, prepared=prepared
    )
    # A comment reaches its @mentions and the author it replies to (threads.plan); a plain one reaches nobody.
    # Steer and queue wake the bots among them, so they take the right to direct the task (a bot's is its
    # needs_action); anyone may defer. Defer and goal wake none: a goal's own control does (set_goal below), on
    # the bot holding the task.
    if body.delivery == "goal":
        bot = s.comment_bot(c, row)
        wake_owner = None
    else:
        wake_owner = _needs_action_owner(c, who, row, body, session, replied, conv, mentions=mentions)
        answers = replied and replied["id"]
        bot = session or _addressed_bot(c, who, row, body.text, answers, conv=conv, mentions=mentions) or wake_owner
    directs = who.role == "bot" or may_direct(c, who, row)
    if body.delivery in ("steer", "queue") and bot and not directs:
        raise Problem("delivery", "Only someone on this task can wake its bots: send it with defer", 403)
    if body.delivery == "goal" and not directs:
        raise Problem("delivery", "Only someone on this task can set its goal: send it with defer", 403)
    # A goal is set in the task's own room only. In a chat the task was filed into, the goal is the chat's
    # (chat_goals.own_room), so nothing is saved and no control is queued or canceled there.
    if body.delivery == "goal" and not own_room(c, row):
        raise Problem("delivery", "This task has no room of its own: send it with steer or queue", 409)
    defer_for = body.defer_for
    if body.delivery in ("steer", "queue", "defer"):
        way = body.delivery
    elif body.delivery == "goal":
        way, defer_for = "defer", delivery.NEVER
    elif session:
        way, defer_for = "steer", None  # a message in an agent's session wakes it (session_target checked who may)
    else:
        way, defer_for = s.comment_way_for(c, who, row)
    # A Defer never the reader did not choose (none named, or a defer with no deadline) binds the bots only:
    # people following are notified as their level says (threads.plan).
    people = way == "defer" and not directs and body.defer_for is None
    if way == "defer" and bot and not directs:
        # A deadline wakes the bot as a steer would, so it takes the same right. Someone off the task defers
        # with none: their comment waits for the bots' next turn here.
        if body.defer_for not in (None, delivery.NEVER):
            raise Problem(
                "delivery",
                "Only someone on this task can give its bots a deadline: send it with defer and no defer_for",
                403,
            )
        defer_for = delivery.NEVER
    # Ride-along: a defer someone chose while the bot works this task goes in right after that turn, if they
    # may wake it.
    if (
        way == "defer"
        and bot
        and body.delivery == "defer"
        and directs
        and delivery.running_in_session(c, H.actor_id(bot), [row["conversation_id"]], task_id)
    ):
        way = "queue"
    more: dict[str, Any] = {"attachments": attached, "files": [a["ref"] for a in attached]} if attached else {}
    if body.needs_action or (who.role == "bot" and body.delivery in ("steer", "queue")):
        more["needs_action"] = True
    msg = H.task_comment(
        c,
        who.actor,
        task_id,
        text,
        wake=way != "defer",
        public=body.public,
        approval_id=body.approval_id,
        extra_refs=more or None,
        way=way,
        defer_for=defer_for,
        people_notified=people,
        delegate=directs and way != "defer",
        reach=who if who.role == "bot" else None,
        to=wake_owner if wake_owner and directs and way != "defer" else None,
        in_reply_to=replied and replied["id"],
        session=session,
        attachments=uploads,
    )
    if body.watch:
        from . import task_effects

        task_effects.remember_assistant_reply(c, who, msg, watch=True)
    rule_breaks.link(c, rule, message=msg["id"], task=task_id)
    due = None
    # The bot the comment went to first: the follower it was for, or the bot its @mention reached.
    reached = msg.get("recipient_id") if H.is_bot(msg.get("recipient_id")) else None
    bot = bot or reached
    if way == "defer" and reached and (msg.get("refs") or {}).get("delivery") == "queue":
        way = "queue"  # Defer never with an @mention: the bot it names is reached, queued (D6)
    if way == "defer":
        found = c.execute(
            "SELECT due_at FROM deferrals WHERE item=? OR item IN (SELECT carrier_id FROM "
            "message_deliveries WHERE message_id=? AND carrier_id IS NOT NULL) LIMIT 1",
            (msg["id"], msg["id"]),
        ).fetchone()
        due = found[0] if found else None
    goal = None
    if body.delivery == "goal":
        # The task session's goal, set as a chat's is (chat_goals.set_goal): its /goal control wakes the bot.
        goal = set_goal(c, auth, who, row["conversation_id"], "set", body.text, s.send)
    for item in attached:
        c.execute("INSERT OR IGNORE INTO task_file_reviews(file_id,version) VALUES(?,?)", (item["id"], item["version"]))
        c.execute(
            "UPDATE task_file_reviews SET comment_id=coalesce(comment_id,?) WHERE file_id=? AND version=?",
            (msg["id"], item["id"], item["version"]),
        )
    # The @mentions it reached nobody by (threads.mentions: outside the thread, or an agent without Write on it).
    unmet = [w for w in msg.get("warnings") or [] if w.get("rule") in ("mention_outside", "mention_no_write")]
    comments = s.visual_view(c, who, H.task_comments(c, task_id, actor=privacy.actor(reader)))
    # A comment that names an unreadable page may be replaced by a placeholder with no id.
    msg = next(m for m in comments if m.get("id") == msg["id"])
    held = H.held_note(c, msg.get("recipient_id"), msg)
    waits = bot_to_bot.held_reason(msg)
    if waits:
        way, due = "defer", None  # a bot's plain comment to a bot waits for its next run
    if body.delivery == "goal":
        way = None
    return {
        "comment": msg,
        "comments": comments,
        **H.comment_delivery(c, msg, since=mark),
        **({"sent_as": delivery.sent_as(way, due)} if bot and way else {}),
        **({"warning": held} if held else {}),
        **({"held": waits} if waits else {}),
        **({"visuals": report} if report else {}),
        **({"goal": goal} if goal else {}),
        **({"warnings": unmet} if unmet else {}),
        **org_rule_check.answer(rule),
    }


def _own_turn(auth, c, who, tid):
    """Refuse a bot's comment on an open task from its turn on that task, whoever holds it: what it says goes in
    its reply, posted once at the end of the turn."""
    task_id = auth.resolve_task(c, who, tid)
    found = c.execute("SELECT task_id FROM attempts WHERE id=?", (who.attempt_id,)).fetchone()
    if not found or found[0] != task_id:
        return
    row = H.task_untagged(c, task_id)
    if row and row["status"] == "open":
        raise Problem("own_turn", OWN_TURN, 409)


def _comment_audience(auth, rule_comment_audience, c, who, tid, body):
    """A comment's audience as the org rules read it, in the preflight and in Send anyway's replay; `comment_write`
    counts the same at the write. Its `to` and Reply are checked first, so a refused one is refused before any rule
    reads who it names."""
    row = auth.task(c, who, auth.resolve_task(c, who, tid), tags=False)
    session = _session_target(auth, c, who, row, body)
    replied = _reply_target(c, who, row, body)
    found = _recipients(c, who, row, body, session, replied)
    return rule_comment_audience(c, who, row, body.text, *found)


def _asks_person(auth, c, who, tid, body):
    """Whether a comment @mentions a person (`org_rule_check.addresses_person`): a bot's such comment is its question
    to them, which a `kind:ask` org rule checks."""
    row = auth.task(c, who, auth.resolve_task(c, who, tid), tags=False)
    return org_rule_check.addresses_person(c, who.actor, row.get("conversation_id"), body.text)


# Before POST: the API document lists a path's methods in the order they are registered.
@router.get(
    "/api/v2/tasks/{tid}/comments",
    **api_v2("Tasks", "listTaskComments", "Comments on a task", TaskComments),
)
def task_comments(request: Request, tid: str, deps: Injected, session: str | None = None, comments: bool = False):
    """Everything on the task's thread; `session=<agent>` only that agent's session, `comments=true` only the
    comments (threads.session_sql)."""
    store = deps.store
    auth = deps.auth
    visual_view = _services(request).visual_view
    # One snapshot: the task, the reader's checks, the comments and their visuals share read_cache's rows.
    with store.read_transaction() as c:
        who = request.state.identity
        task_id = auth.resolve_task(c, who, tid)
        auth.task(c, who, task_id, tags=False)
        agent = H.resolve_actor(c, session) if session else None
        if session and (not H.is_bot(agent) or teammate_access.Known(c, who, auth).unseen_of([agent])):
            raise Problem("validation", "No agent by that name", 422)  # the same answer whether or not it exists
        return {
            "comments": visual_view(
                c, who, H.task_comments(c, task_id, actor=privacy.actor(who), session=agent, comments=comments)
            )
        }


@router.post(
    "/api/v2/tasks/{tid}/comments",
    **api_v2(
        "Tasks",
        "commentOnTask",
        "Comment on a task; a comment a company rule holds is not posted, and answers `held`",
        CommentResult | HeldWrite,
        responses={"422": ASK_REFUSED},
    ),
)
def task_comment(request: Request, tid: str, body: M.TaskComment, deps: Injected):
    """A comment on a task. `delivery` says how it reaches the task's bot (backend/delivery.py): steer into its
    running turn, queue right after it, defer to its next turn on the task (at the latest `defer_for`, 24h), or
    goal: the task session's goal becomes the text (chat_goals.set_goal). Omitted, it steers (D13), or defers with no
    deadline for a reader who may not direct the task's bots. It reaches only whom it addresses (threads.plan): a
    plain comment reaches nobody: a question to a person @mentions them. A bot does not comment on its own open task
    during its turn there: its reply at the end of the turn is posted on the task (`OWN_TURN`);
    a comment that carries files still goes."""
    store = deps.store
    auth = deps.auth
    mutate = deps.mutate
    s = _services(request)
    who = request.state.identity
    reject_probe(who, body.text)
    request.state.write_preview = body.dry_run
    if body.dry_run and body.attachments:
        raise Problem("dry_run_attachments", "Check the comment without attachments in a dry run", 422)
    if who.role == "bot" and who.attempt_id and not body.attachments:
        with store.read() as c:
            _own_turn(auth, c, who, tid)
    counsel.no_attachments(who, body.attachments)  # before the rule check holds anything (visuals.attach too)
    if body.delivery and body.needs_action and body.delivery != "steer":
        raise Problem("delivery", "needs_action is steer: send it without a delivery, or with steer", 422)
    if wrong := delivery.check(body.delivery, body.defer_for):
        raise Problem("delivery", wrong, 422)
    if body.delivery == "goal" and (body.attachments or body.public):
        raise Problem("delivery", "A goal is the comment's text: send it without files or as a public comment", 422)
    rc = _check_comment(auth, s, who, tid, body)
    with visuals.preparing(
        store,
        who,
        request.app.state.files,
        request.app.state.blobs,
        body.attachments,
        resolve_task=lambda c: auth.resolve_task(c, who, tid),
        request=request,
        skip=bool(rc and org_rule_check.holds(rc)),
    ) as prepared:
        result = mutate(
            request,
            body,
            lambda c: _comment_write(
                request.app, auth, s, c, who, tid, body, rc, request.state.identity, prepared=prepared
            ),
        )
    if body.attachments:
        request.app.state.file_metadata.wake.set()  # a chat file shared here is a new task copy: preview it now
    return result


def _check_comment(auth, s, who, tid, body, judged=None):
    return s.rule_check(
        who,
        "comment",
        judged or body.text,
        lambda c: _comment_audience(auth, s.rule_comment_audience, c, who, tid, body),
        place=org_rule_check.bot_asks(who, s.task_place(who, tid), lambda c: _asks_person(auth, c, who, tid, body)),
    )


def _session_upload_contract():
    contract = upload_contract(TaskSessionUpload)
    content = contract["requestBody"]["content"]
    del content["application/json"]
    schema = content["multipart/form-data"]["schema"]
    schema["required"].append("files")
    schema["properties"]["files"]["minItems"] = 1
    return contract


@router.post(
    "/api/v2/uploads/tasks/{tid}/comments",
    **api_v2(
        "Tasks",
        "uploadTaskSessionComment",
        "Send files and optional text to an agent's session on a task",
        CommentResult | HeldWrite,
        openapi_extra=_session_upload_contract(),
        responses={"422": ASK_REFUSED},
    ),
)
@api_routing.guarded(body_limit=THREAD_MESSAGE_UPLOAD)
async def upload_task_session_comment(request: Request, tid: str, deps: Injected):
    from .task_reads import comment_rights

    app, who, s = request.app, request.state.identity, _services(request)
    if who.role not in ("owner", "human", "bot"):
        raise Problem("identity", "A person or a bot posts files on a task", 403)
    if delegated_unconfirmed(who):
        raise Problem("forbidden", "Attach files to a session message using your own access", 403)
    store, auth = deps.store, deps.auth
    checked = {}

    def admit(body, files):
        if not files:
            raise Problem("empty", "Attach a file, or send a text comment", 422)
        if body.text:
            reject_probe(who, body.text)
        counsel.no_attachments(who, files)
        with store.read_transaction() as c:
            row = comment_rights(c, auth, who, auth.resolve_task(c, who, tid))
            _session_target(auth, c, who, row, body.comment())
        judged = checked["judged"] = message_rule_text(body.text, files)
        checked["rule"] = _check_comment(auth, s, who, tid, body.comment(), judged)

    body, uploads = await app.state.uploads.form(request, TaskSessionUpload, admit)

    def work(c):
        return _comment_write(
            app,
            auth,
            s,
            c,
            who,
            tid,
            body.comment(),
            checked["rule"],
            uploads=[register(c, who, **upload) for upload in uploads],
            judged=checked["judged"],
        )

    result = await asyncio.to_thread(write_upload, store, request, body, uploads, work)
    app.state.file_metadata.wake.set()
    return result


@router.get("/api/v2/tasks/{tid}/tree")
def task_tree(request: Request, tid: str, deps: Injected):
    store = deps.store
    auth = deps.auth
    with store.read_transaction() as c:
        who = request.state.identity
        task_id = auth.resolve_task(c, who, tid)
        auth.task(c, who, task_id, tags=False)
        ids = [r["id"] for r in H.descendants(c, task_id)]
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        visible_ids = {
            r[0]
            for r in c.execute(f"SELECT id FROM tasks WHERE id IN ({marks}) AND (" + auth.task_sql(c, who) + ")", ids)
        }
        return H.task_tree(c, task_id, visible_ids)


@router.get("/api/v2/tasks/{tid}/links")
def get_task_links(request: Request, tid: str, deps: Injected):
    store = deps.store
    auth = deps.auth
    with store.read_transaction() as c:
        task_id = auth.resolve_task(c, request.state.identity, tid)
        auth.task(c, request.state.identity, task_id, tags=False)
        return {"links": H.task_links(c, task_id)}


def _readers_answer(auth, c, who, task_id, row=None):
    """Who can see the task. `row`: the task as it is now, when the caller has read it since any change."""
    row = H.task_untagged(c, task_id) if row is None else row
    private = H.task_private(c, row)
    view = teammate_access.Known(c, who, auth).task({**row, "readers": H.task_readers(row) if private else []})
    assignee = view.get("assignee_id")
    return {
        "private": private,
        "requester_id": view["requester_id"],
        "owner_id": view["owner_id"],
        # A person assignee reads a private task as its requester does (hubdb.task_private_readable).
        "assignee_id": assignee if private and H.is_human(assignee) else None,
        "readers": view["readers"],
        "shared_with": view["readers"],
    }


@router.get("/api/v2/tasks/{tid}/readers")
def get_task_readers(request: Request, tid: str, deps: Injected):
    """Who can see the task: on a private one its requester, owner, person assignee and readers (docs/tasks.md)."""
    store = deps.store
    auth = deps.auth
    with store.read_transaction() as c:
        who = request.state.identity
        task_id = auth.resolve_task(c, who, tid)
        return _readers_answer(auth, c, who, task_id, auth.task(c, who, task_id, tags=False))


def _change_readers(deps: Deps, request, tid, body, what, **change):
    auth = deps.auth
    mutate = deps.mutate
    mover = _services(request).mover

    def work(c):
        who = request.state.identity
        task_id = auth.resolve_task(c, who, tid)
        row = auth.task(c, who, task_id, tags=False)
        if not H.task_private(c, row):
            return {**_readers_answer(auth, c, who, task_id, row), "note": COMPANY_READERS_NOTE}
        if delegated_unconfirmed(who):
            # Agent Ops acting for a person changes who sees a task only on that person's own tap (a Confirm card).
            return request.app.state.agent_ops_propose(
                c,
                who,
                request.method,
                f"/api/v2/tasks/{tid}/readers",
                body.model_dump(exclude_none=True),
                what + " “" + row["title"] + "”",
            )
        H.set_task_readers(
            c,
            who.actor,
            task_id,
            mover=mover(c, who) or None,
            check=lambda added: privacy.require_readers(c, who, task_id, added, task_id),
            **change,
        )
        return _readers_answer(auth, c, who, task_id)

    return mutate(request, body, work)


@router.post("/api/v2/tasks/{tid}/readers")
def task_readers(request: Request, tid: str, body: M.TaskReaders, deps: Injected):
    """Add and remove who else sees a private task; each change is in its history."""
    return _change_readers(deps, request, tid, body, "Change who sees", add=body.add, remove=body.remove)


@router.put("/api/v2/tasks/{tid}/readers")
def put_task_readers(request: Request, tid: str, body: M.TaskReaderList, deps: Injected):
    """Replace the reader list of a private task."""
    return _change_readers(deps, request, tid, body, "Change who sees", replace=body.readers)
