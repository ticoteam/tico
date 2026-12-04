"""Update and message routes: updates, reads, replies, conversation messages."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .store import H
from . import models as M
from .store import Problem
from fastapi import Request
from . import api_routing
from . import ask_ingest
from . import org_rule_check
from . import updates
from . import views
from .api_contract import ASK_REFUSED, api_v2
from .api_answers.conversations import MessageResult
from .deps import Injected


@dataclass(frozen=True)
class Services:
    may_edit_routines: Callable[..., Any]
    message_checks: Callable[..., Any]
    message_write: Callable[..., Any]
    owner_only: Callable[..., Any]
    rule_check: Callable[..., Any]
    rule_message_audience: Callable[..., Any]
    send: Callable[..., Any]


def wire(
    app: Any,
    *,
    may_edit_routines: Callable[..., Any],
    message_checks: Callable[..., Any],
    message_write: Callable[..., Any],
    owner_only: Callable[..., Any],
    rule_check: Callable[..., Any],
    rule_message_audience: Callable[..., Any],
    send: Callable[..., Any],
) -> None:
    """The closures the update and conversation routes write through, kept on the app where the old register call
    stood, and Send anyway's replay of a held update (org_rule_check.replayer)."""
    app.state.updates_routes_services = Services(
        may_edit_routines=may_edit_routines,
        message_checks=message_checks,
        message_write=message_write,
        owner_only=owner_only,
        rule_check=rule_check,
        rule_message_audience=rule_message_audience,
        send=send,
    )

    @org_rule_check.replayer("update", audience=lambda c, bot, replay: org_rule_check.company(c))
    def rule_replay_update_post(c, bot, hold, replay, ingest, gate=None):
        return _update_write(
            c, bot, M.UpdatePost.model_validate(replay["body"]), org_rule_check.decided(gate), replayed=True
        )


def _services(request: Request) -> Services:
    return request.app.state.updates_routes_services


# The update routes, then (at the caller) batch_routes' routes, then `late_router`'s: the order they always had.
router = api_routing.router()


# ------------------------------------------------------------------ updates (backend/updates.py)
def _update_visible(c, auth, who, mine=False, scope=None):
    """The authors whose updates `who` may read (backend/updates.py visible_authors)."""
    return updates.visible_authors(c, auth, who, mine, scope)


def _update_scope(scope):
    if scope not in (None, "", "all", "direct"):
        raise Problem("scope", "scope is all or direct", 422)
    return scope or None


def _readable_update_ids(c, auth, who, ids):
    """Validate the whole personal batch before a read/archive write can mutate any row."""
    ids = list(dict.fromkeys(ids))
    if not ids:
        return ids
    readable, meetings = _update_visible(c, auth, who), updates.meeting_reader(who)
    rows = c.execute(
        "SELECT id, bot, meetings FROM updates WHERE id IN (" + ",".join("?" * len(ids)) + ")", ids
    ).fetchall()
    if len(rows) != len(ids) or any(row["bot"] not in readable or (row["meetings"] and not meetings) for row in rows):
        raise Problem("not_found", "Update not found", 404)
    return ids


def _require_update(c, auth, who, row):
    """A bot's update takes the bot's own gate (404 unseen, 403 seen without Read); a person's
    is for everyone on the chart, so anyone else gets 404. One flagged `meetings` is not found for
    anyone but a meeting reader (`updates.meeting_reader`)."""
    if updates.withheld(c, who, row["id"]):
        raise Problem("not_found", "Update not found", 404)
    if not updates.is_person(row["bot"]):
        auth.require_read(c, who, row["bot"], "Update not found")
    elif row["bot"] not in _update_visible(c, auth, who):
        raise Problem("not_found", "Update not found", 404)


@router.get("/api/v2/updates", **api_v2("Updates", "listUpdates", "Updates, newest first", "UpdateList"))
def updates_list(
    request: Request,
    deps: Injected,
    kind: str | None = None,
    bot: str | None = None,
    unread: bool = False,
    before: str | None = None,
    limit: int = 40,
    mine: bool = False,
    archive: bool = False,
    include_archive: bool = False,
    scope: str | None = None,
    cadence: bool = False,
):
    store = deps.store
    auth = deps.auth
    who = request.state.identity
    auth.domain(who)
    # `kind` is accepted and not read: every update is one kind now, and older clients still send their tab's.
    with store.read() as c:
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
        readable = _update_visible(c, auth, who, mine, _update_scope(scope))
        out = updates.listing(
            c,
            who.actor,
            readable,
            bot=bot,
            unread=unread,
            before=before,
            limit=max(1, min(limit, 100)),
            archive=archive,
            include_archive=include_archive,
            may_read=_update_visible(c, auth, who),
            meetings=updates.meeting_reader(who),
        )
        if cadence:
            out["cadence"] = _cadence(c, request, auth, who, readable)
        return out


def _cadence(c, request, auth, who, readable):
    """Every readable bot's `every_days` in one read, and whether the caller may change it (`may_edit_routines`):
    the Alignment page draws one cadence tag per bot without a settings read each. A shared Assistant's run reads as
    the person it acts for too (`auth.run_viewer`), so it names no bot that person may not read, and none at all for
    a run whose person is gone."""
    may_edit_routines = _services(request).may_edit_routines
    bots = {a for a in readable if not updates.is_person(a)}
    viewer = auth.run_viewer(c, who)
    if viewer is not who:
        if viewer.role not in ("owner", "human", "bot"):
            return {}
        bots &= _update_visible(c, auth, viewer)
    out = {}
    for bot, every_days in updates.cadences(c, bots).items():
        try:
            may_edit_routines(c, who, bot)
            may_edit = True
        except Problem:
            may_edit = False
        out[bot] = {"every_days": every_days, "may_edit": may_edit}
    return out


@router.get(
    "/api/v2/updates/unread", **api_v2("Updates", "countUnreadUpdates", "How many updates are unread", "Unread")
)
def updates_unread(request: Request, deps: Injected, mine: bool = False, scope: str | None = None):
    store = deps.store
    auth = deps.auth
    who = request.state.identity
    auth.domain(who)
    with store.read() as c:
        from .channel_hooks import calls

        return {
            "unread": updates.count_unread(
                c,
                who.actor,
                _update_visible(c, auth, who, mine, _update_scope(scope)),
                meetings=updates.meeting_reader(who),
            ),
            "meetings_pending": calls().pending_count(c, who),
        }


@router.get(
    "/api/v2/updates/{uid}", **api_v2("Updates", "getUpdate", "One update and the replies to it", "UpdateDetail")
)
def update_show(request: Request, uid: str, deps: Injected):
    store = deps.store
    auth = deps.auth
    who = request.state.identity
    auth.domain(who)
    with store.read() as c:
        row = updates.one(c, uid)
        if not row:
            raise Problem("not_found", "Update not found", 404)
        _require_update(c, auth, who, row)
        read = c.execute("SELECT 1 FROM update_reads WHERE update_id=? AND actor=?", (uid, who.actor)).fetchone()
        # A reply lands in the replier's own room with the bot; show only rooms this caller may read.
        rooms_ok = {}

        def readable(message):
            cid = message["conversation_id"]
            if cid not in rooms_ok:
                try:
                    auth.conversation(c, who, cid)
                    rooms_ok[cid] = True
                except Problem:
                    rooms_ok[cid] = False
            return rooms_ok[cid]

        thread = [m for m in updates.thread(c, uid) if readable(m)]
        row = updates.with_inputs(c, row, _update_visible(c, auth, who), updates.meeting_reader(who))
        return {
            "update": {**row, "read": bool(read), "archived": updates.archived(c, who.actor, uid)},
            "thread": thread,
        }


def _update_text(body):
    """What an update says, as the rule check reads it: its bullets, as the post stores them."""
    return body.body.strip()


def _unified(body):
    """A post in the one shape: a legacy week in review held with only `slides` (an empty body) becomes their bullets,
    so its rule check and Send anyway read and post words instead of failing as empty."""
    if body.body.strip() or not body.slides:
        return body
    return body.model_copy(update={"body": updates.legacy_slides_body(body.slides)})


def _update_write(c, who, body, rc=None, replayed=False, named_day=True):
    """One update, as `POST /api/v2/updates` posts it and Send anyway replays it (`replayed`): a bot's is checked
    against the org rules for the whole company, which reads it. Held, nothing is posted; warned, the line leads
    the update (its headline). `body` names its day (update_fixed), so a replay posts the update that was held, or
    nothing: a day that can no longer be posted is a 409, the hold kept. A live post that named no day (`named_day`
    False) is for the day it is written, since the rule check may have run past midnight."""
    # A bot posts its own; a person posts their own, for today, as `human:<id>`. A person's
    # draft is written by the server (updates.write_draft), never posted through here.
    if who.role == "bot":
        author = H.actor_id(who.actor)
    elif who.role in ("owner", "human") and not who.via:
        author = who.actor
    else:
        raise Problem("identity", "A bot or a person posts their own update", 403)
    body = _unified(body)
    if not replayed and not named_day:
        body = body.model_copy(update={"day": updates.today()})
    try:
        updates.check_day(c, author, body.day)
    except Problem:
        if not replayed:
            raise
        raise Problem(
            "changed",
            f"The held update for {body.day} can no longer be posted; "
            "it stays held. Post it again for today to check it.",
            409,
        ) from None
    rule = org_rule_check.apply(c, rc, _update_text(body), {"body": body.model_dump(mode="json")})
    if rule and rule.get("held"):
        return org_rule_check.answer(rule)
    # The warn line goes on after the update's own words pass the writing checks (updates.post's `warning`).
    return {
        "update": updates.post(
            c,
            author,
            body.body,
            day=body.day,
            replace_draft=body.replace_draft,
            reader=updates.meeting_reader(who),
            warning=org_rule_check.warn_line(rule),
            learnings_saved=body.learnings_saved,
            suggestions_seen=body.suggestions_seen,
            delivery_batch_id=body.delivery_batch_id,
        ),
        **org_rule_check.answer(rule),
    }


def _update_fixed(body):
    """The update a post means, its day named, before anything is checked: a hold keeps it, so Send anyway posts that
    day's update, never today's."""
    from datetime import date

    day = body.day or updates.today()
    try:
        date.fromisoformat(day)
    except ValueError:
        raise Problem("day", "An update is for today, or for the day Tico asked you to redo", 422) from None
    return _unified(body).model_copy(update={"day": day})


@router.post("/api/v2/updates")
def update_post(request: Request, body: M.UpdatePost, deps: Injected):
    mutate = deps.mutate
    rule_check = _services(request).rule_check
    who = request.state.identity
    if body.skip:
        raise Problem("skip", "An update is never skipped: with nothing new, post one honest line saying so", 422)
    fixed = _update_fixed(body)
    rc = rule_check(who, "update", _update_text(fixed), lambda c: org_rule_check.company(c))
    return mutate(request, body, lambda c: _update_write(c, who, fixed, rc, named_day=body.day is not None))


@router.post(
    "/api/v2/updates/redo",
    **api_v2("Updates", "redoUpdates", "Ask the bots again for a past day's update in the current shape: the owner"),
)
def update_redo(request: Request, body: M.UpdateRedo, deps: Injected):
    """Ask the bots again for a past day's update in the current shape."""
    mutate = deps.mutate
    owner_only = _services(request).owner_only
    who = request.state.identity
    owner_only(who, "asks the bots to redo an update")

    def work(c):
        chosen = None if body.bots is None else [(H.resolve_bot(c, b) or {}).get("id", b) for b in body.bots]
        return {"day": body.day, "bots": updates.redo(c, body.day, chosen, body.managers)}

    return mutate(request, body, work)


@router.post(
    "/api/v2/updates/read", **api_v2("Updates", "markUpdatesRead", "Mark updates read or unread", "UpdatesMarked")
)
def updates_read(request: Request, body: M.UpdateRead, deps: Injected):
    auth = deps.auth
    mutate = deps.mutate
    who = request.state.identity

    def work(c):
        views.human_only(who)
        if body.all:
            visible = _update_visible(c, auth, who)
            ids = updates.inbox_ids(
                c,
                who.actor,
                visible,
                created_after=H.shift(H.now(), days=-30),
                meetings=updates.meeting_reader(who),
            )
        else:
            ids = _readable_update_ids(c, auth, who, body.ids)
        return {"marked": updates.mark(c, who.actor, ids, read=body.read), "read": body.read}

    return mutate(request, body, work)


@router.post(
    "/api/v2/updates/archive",
    **api_v2("Updates", "archiveUpdates", "Archive or restore updates for the signed-in person", "UpdateArchiveResult"),
)
def updates_archive(request: Request, body: M.UpdateArchive, deps: Injected):
    auth = deps.auth
    mutate = deps.mutate
    who = request.state.identity
    auth.domain(who)

    def work(c):
        views.human_only(who)
        ids = _readable_update_ids(c, auth, who, body.ids)
        updates.set_archived(c, who.actor, ids, archived=body.archived)
        for uid in ids:
            H.event(c, who.actor, "update.archive" if body.archived else "update.restore", uid, {})
        return {
            "updated": len(ids),
            "archived": body.archived,
            "unread": updates.count_unread(
                c, who.actor, _update_visible(c, auth, who), meetings=updates.meeting_reader(who)
            ),
        }

    return mutate(request, body, work)


@router.post(
    "/api/v2/updates/{uid}/reply", **api_v2("Updates", "replyToUpdate", "Reply to an update (goes to the bot)")
)
def update_reply(request: Request, uid: str, body: M.UpdateReply, deps: Injected):
    auth = deps.auth
    mutate = deps.mutate
    send = _services(request).send
    who = request.state.identity

    def work(c):
        views.human_only(who)
        row = updates.one(c, uid)
        if not row:
            raise Problem("not_found", "Update not found", 404)
        _require_update(c, auth, who, row)
        if updates.is_person(row["bot"]):
            raise Problem("reply", "A person's update takes no replies here; message them instead", 422)
        # A reply is both a comment on the update and a message in the bot's
        # chat, so the bot's session gets it and it shows in both places.
        text = f"Re your update \"{row['headline']}\": {body.text}"
        message = send(c, who, M.MessageCreate(to="bot:" + row["bot"], text=text, refs={"update": uid}))
        updates.mark(c, who.actor, [uid], read=True)
        return {"message": message, "thread": updates.thread(c, uid)}

    return mutate(request, body, work)


@router.get(
    "/api/v2/bots/{bot}/updates",
    **api_v2(
        "Updates", "getBotUpdateSettings", "A bot's update settings: daily, weekly and every_days", "BotUpdateSettings"
    ),
)
def update_settings_show(request: Request, bot: str, deps: Injected):
    store = deps.store
    auth = deps.auth
    auth.domain(request.state.identity)
    with store.read() as c:
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
        auth.require_read(c, request.state.identity, bot)
        return {"bot": bot, **updates.settings(c, bot)}


@router.post(
    "/api/v2/bots/{bot}/updates",
    **api_v2(
        "Updates",
        "setBotUpdateSettings",
        "Set how often a bot writes its update: every_days, 1 to 30 (daily and weekly are retired and refused)",
        "BotUpdateSettings",
    ),
)
def update_settings(request: Request, bot: str, body: M.UpdateSettings, deps: Injected):
    mutate = deps.mutate
    may_edit_routines = _services(request).may_edit_routines
    who = request.state.identity

    def work(c):
        nonlocal bot
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
        may_edit_routines(c, who, bot)
        if body.daily is not None or body.weekly is not None:
            # Retired: an author's cadence is every_days alone. Echoing daily=false back would look like a bot was
            # turned off when it is still asked; the stored columns stay for a rollback.
            raise Problem(
                "retired_field",
                "daily and weekly no longer change anything: set every_days (1 to 30) for how often it writes",
                422,
            )
        return {"bot": bot, **updates.set_settings(c, bot, every_days=body.every_days)}

    return mutate(request, body, work)


late_router = api_routing.router()


def _conversation_target(c, auth, who, cid):
    conv = auth.conversation(c, who, cid, write=True)
    from . import threads

    people = threads.legacy_participants(c, conv)
    target = next((p for p in people if p != who.actor and p.startswith("bot:")), None)
    target = target or next((p for p in people if p != who.actor), None)
    if not target:
        raise Problem("recipient", "This conversation has no other recipient", 422)
    return target


@late_router.post(
    "/api/v2/conversations/{cid}/messages",
    **api_v2(
        "Conversations",
        "replyInConversation",
        "Send a message in a conversation",
        MessageResult,
        responses={"422": ASK_REFUSED},
    ),
)
def reply(request: Request, cid: str, body: M.ChatCreate, deps: Injected):
    store = deps.store
    auth = deps.auth
    mutate = deps.mutate
    settings = deps.settings
    services = _services(request)
    message_checks = services.message_checks
    message_write = services.message_write
    rule_message_audience = services.rule_message_audience
    who = request.state.identity
    with store.read() as c:
        try:
            target = _conversation_target(c, auth, who, cid)
        except Problem:
            target = None  # the write refuses it, with its own reason
    message = M.MessageCreate(
        to=target or "-",
        text=body.text,
        conversation_id=cid,
        refs=body.refs,
        command=body.command,
        attachments=body.attachments,
        delivery=body.delivery,
        defer_for=body.defer_for,
    )
    # The same checks as `/messages`: a bot's message to this conversation is one message, however it is posted.
    rc, ingest = message_checks(who, message) if target else (None, None)

    def work(c):
        sent = message.model_copy(update={"to": _conversation_target(c, auth, who, cid)})
        check = rc
        if sent.to != target:
            # The recipient changed after the check: delivered unchecked (no engine call in the write), recorded.
            author = org_rule_check.author_of(who, settings.assistant_bot)
            recipients = rule_message_audience(c, who, sent)
            place = org_rule_check.place_for(c, author, recipients, sent.conversation_id or "") if author else None
            check = org_rule_check.changed(c, rc, author, "message", recipients, place=place)
        if ingest and sent.to != target:
            ask_ingest.skipped(c, ingest, "target")  # judged for the first recipient, delivered to another
        out = message_write(c, who, sent, check, ingest if sent.to == target else None)
        if out.get("held"):
            return out
        extra = {k: out.pop(k) for k in ("rule_warning",) if k in out}
        return {"message": out, **extra}

    return ask_ingest.judged(store, ingest, lambda: mutate(request, body, work))
