"""People routes: remove, edit, Slack links, bot goals, models, conversations, outline."""

from collections.abc import Callable
from dataclasses import dataclass
from itertools import batched, islice
from typing import Any

from . import access as Access
from .store import encode

from .store import H
from .harnesses import HARNESS_CATALOG
from . import models as M
from .store import P
from .store import Problem
from . import providers as Providers
from fastapi import Request
from . import gateway_page
from . import gateway_tiers
from . import people_remove
from . import task_privacy as privacy
from . import rooms
from . import routing
from . import teammate_access
from . import turns as turn_work
from . import views
from . import api_routing
from .api_contract import api_v2, error
from .api_answers.conversations import ConversationList, MessagePage
from .auth import not_in_person
from .deps import Injected


@dataclass(frozen=True)
class Services:
    delegated_identity: Callable[..., Any]
    visual_view: Callable[..., Any]


def wire(app: Any, *, delegated_identity: Callable[..., Any], visual_view: Callable[..., Any]) -> None:
    app.state.people_routes_services = Services(delegated_identity=delegated_identity, visual_view=visual_view)


def services(request: Request) -> Services:
    return request.app.state.people_routes_services


def may_edit_person(c, who, pid, auth):
    """Manage on this person: the same rule `my_access.manage` shows and the Access card's editor asks."""
    from . import teammate_access

    return teammate_access.can(c, who, "manage", "human:" + pid, auth=auth)


router = api_routing.router()


@router.get(
    "/api/v2/humans/{pid}/availability",
    **api_v2("Team chart", "getAvailability", "A person's availability for routed work: on, async or off"),
)
def person_availability(request: Request, pid: str, deps: Injected):
    who = request.state.identity
    deps.auth.domain(who)
    pid = pid.removeprefix("human:")
    with deps.store.read() as c:
        row, person = routing.person_row(c, pid), P.person(pid, views.roster(c))
        # Whom the caller may not see on the team chart is not here for them either (as their photo).
        if (
            not row
            or not person
            or person.get("hidden")
            or not teammate_access.can(c, who, "see", "human:" + pid, deps.auth)
        ):
            raise Problem("not_found", "Person not found", 404)
        return routing.view(c, row, routing.now())


@router.put(
    "/api/v2/humans/{pid}/availability",
    **api_v2(
        "Team chart",
        "setAvailability",
        "Set a person's availability (yours, or anyone's as an admin); until ends it, null clears it",
    ),
)
def person_availability_set(request: Request, pid: str, body: M.Availability, deps: Injected):
    who = request.state.identity
    deps.auth.domain(who)
    pid = pid.removeprefix("human:")
    if who.role not in ("owner", "human") or not (H.actor_id(who.actor) == pid or deps.auth.bot_admin(who)):
        raise Problem("forbidden", "You set your own availability; an admin sets anyone's", 403)

    def work(c):
        person = P.person(pid, views.roster(c))
        if not person or person.get("hidden"):
            raise Problem("not_found", "Person not found", 404)
        return routing.set_availability(c, who.actor, pid, body.availability, body.until, routing.now())

    return deps.mutate(request, body, work)


@router.post(
    "/api/v2/humans/{pid}",
    **api_v2(
        "Team chart",
        "updatePerson",
        "Edit a person's profile or reports_to",
        "PersonProfile",
        responses={
            "403": error("forbidden: you cannot edit this person, or move them there"),
            "404": error("not_found: no such person, or reports-to person"),
        },
    ),
)
def person_update(request: Request, pid: str, body: M.PersonUpdate, deps: Injected):
    caller = request.state.identity

    def work(c):
        deps.auth.domain(caller)
        who = services(request).delegated_identity(c, caller, body.on_behalf_of) if body.on_behalf_of else caller
        who = deps.auth.fresh_identity(c, who)  # the owner role as stored now, under the write's lock
        roster = views.roster(c)
        person = P.person(pid, roster)
        if person and person.get("hidden") and body.left:
            return P.profile(person)  # already off the chart
        if not person or person.get("hidden"):
            raise Problem("not_found", "Person not found", 404)
        if body.left is not None and who.role != "owner":
            raise Problem("forbidden", "Only the owner takes someone off the org chart", 403)
        if body.left and pid == H.actor_id(who.actor):
            raise Problem("forbidden", "You cannot take yourself off the org chart", 403)
        if body.left and str(person.get("email") or "").strip().lower() == deps.auth.owner_email:
            raise Problem(
                "forbidden", "Hand the company to someone else before taking its owner off the org chart", 403
            )
        if not may_edit_person(c, who, pid, deps.auth):
            raise Problem("forbidden", "You cannot edit this person's profile", 403)
        old_boss = str(person.get("reports_to") or "")
        changing_boss = body.reports_to is not None and body.reports_to.strip() != old_boss
        if body.reports_to is not None:
            boss = body.reports_to.strip()
            if boss == pid:
                raise Problem("hierarchy", "A person cannot report to themselves", 422)
            if boss and (not (boss_row := P.person(boss, roster)) or boss_row.get("hidden")):
                raise Problem("not_found", "Reports-to person was not found", 404)
            # Nobody moves under their own report: the chain from the new boss must not reach here.
            at, seen = boss, set()
            while at and at not in seen:
                if at == pid:
                    raise Problem("hierarchy", "A person cannot report to someone below them", 422)
                seen.add(at)
                at = str((P.person(at, roster) or {}).get("reports_to") or "")
            if changing_boss:
                # Guard S2: human `reports_to` changes grant org-chain read authority, so only Owner/Admin may make
                # them (and bots/delegated turns require a Confirm card).
                if caller.role == "bot" or not_in_person(who, tap=True):
                    raise Problem(
                        "forbidden",
                        "Changing who a person reports to requires a Confirm card from an owner or Admin",
                        403,
                    )
                if not ((who.role == "owner" or deps.auth.bot_admin(who)) and not who.support):
                    raise Problem("forbidden", "Only the owner or an Admin can change who a person reports to", 403)
                if who.role != "owner" and not boss:
                    raise Problem("forbidden", "Only the owner puts someone at the top of the chart", 403)
        login = body.github.strip().lstrip("@").lower() if body.github is not None else None
        # A review request names one login (backend/github.py), so two people never share one.
        if login and any(
            row["id"] != pid and not row.get("hidden") and str(row.get("github") or "").lower() == login
            for row in roster["people"]
        ):
            raise Problem("github_taken", "Someone else on the team already has this GitHub login", 409)
        people = list(roster["people"])
        for i, row in enumerate(people):
            if row["id"] != pid:
                continue
            if body.title is not None:
                row = {**row, "title": body.title.strip()}
            if body.about is not None:
                row = {**row, "about": body.about.strip()}
            if body.goals is not None:
                row = {**row, "goals": body.goals}
            if body.notes is not None:
                row = {**row, "notes": body.notes}
            if login is not None:
                row = {**row, "github": login}
            if body.notify_slack_bot_messages is not None:
                row = {**row, "notify_slack_bot_messages": body.notify_slack_bot_messages}
            if body.notify_browser is not None:
                row = {**row, "notify_browser": body.notify_browser}
            if body.email_digest is not None:
                row = {**row, "email_digest": body.email_digest}
            if body.slack_muted_bots is not None:
                row = {**row, "slack_muted_bots": list(dict.fromkeys(body.slack_muted_bots))}
            if body.reports_to is not None:
                row = {**row, "reports_to": body.reports_to.strip()}
            if body.left:
                row = Access.leave(c, people, row, actor=who.actor, settings=deps.settings)
            people[i] = row
            roster = {**roster, "people": people}
            from .report_order import roster_saved

            roster_saved(c, roster)  # a new manager's report goes last there
            c.execute("UPDATE registry_metadata SET value=? WHERE key='people'", (encode(roster),))
            from . import org_hooks

            org_hooks.changed(c)  # Finance's view grants follow the org chart at once (spec 7.5)
            from . import people_mirror

            people_mirror.changed()  # `left` and sign-in changes reach the Tico account
            H.event(
                c,
                who.actor,
                "person.updated",
                pid,
                {
                    "title": body.title is not None,
                    "about": body.about is not None,
                    "goals": body.goals is not None,
                    "notes": body.notes is not None,
                    "github": body.github is not None,
                    "notify_slack_bot_messages": body.notify_slack_bot_messages,
                    "notify_browser": body.notify_browser,
                    "email_digest": body.email_digest,
                    "slack_muted_bots": body.slack_muted_bots,
                    "reports_to": body.reports_to,
                    "left": bool(body.left),
                },
            )
            if changing_boss:
                new_boss = body.reports_to.strip() if body.reports_to is not None else ""
                Access.record_reports_to_change(
                    c,
                    actor=who.actor,
                    pid=pid,
                    old_boss=old_boss,
                    new_boss=new_boss,
                    roster=roster,
                    via=who.via or None,
                    assistant_bot=deps.settings.assistant_bot,
                )
            if body.on_behalf_of:  # a delegated edit (fresh_identity rebuilds even a direct caller)
                H.event(
                    c,
                    caller.actor,
                    "person.update_delegated",
                    pid,
                    {"on_behalf_of": who.actor, "message_id": body.on_behalf_of},
                )
            return P.profile(row)
        raise Problem("not_found", "Person not found", 404)

    return deps.mutate(request, body, work)


@router.delete(
    "/api/v2/humans/{pid}",
    **api_v2(
        "Team chart",
        "removePerson",
        "Remove a left person with no history for good (owner only); anyone with history stays as left",
        "PersonRemoved",
        responses={
            "403": error("forbidden: only the owner removes someone"),
            "404": error("not_found: no such person"),
            "409": error(
                "has_history: the person has history, so they stay as left. not_removable: they are not marked left yet "
                "or come from directory sync; detail says which"
            ),
        },
    ),
)
def person_remove(request: Request, pid: str, deps: Injected):
    """The owner removes a left person who has no history, such as one added by mistake, for good
    (backend/people_remove.py). Anyone with history stays as left."""
    who = request.state.identity
    deps.auth.domain(who)
    if who.role != "owner":
        raise Problem("forbidden", "Only the owner removes someone", 403)

    def person(c):
        found = P.person(pid, views.roster(c))
        if not found:
            raise Problem("not_found", "Person not found", 404)
        return found

    with deps.store.read_transaction() as c:  # every table is read once, outside the write lock
        found = P.person(pid, views.roster(c))  # gone already: a retry's replay, or the 404 below
        if found and not people_remove.check(found) and people_remove.history(c, pid):
            raise Problem("has_history", people_remove.KEEPS, 409)

    def work(c):
        if deps.auth.fresh_identity(c, who).role != "owner":
            raise Problem("forbidden", "Only the owner removes someone", 403)
        roster = views.roster(c)
        people_remove.remove(c, who.actor, roster, person(c))
        return {"person": pid, "removed": True}

    result = deps.mutate(request, M.Empty(), work)
    with deps.store.read() as c:
        deps.auth.sync_access(c)
    return result


@router.get("/api/v2/humans/{pid}/slack")
def person_slack(request: Request, pid: str, deps: Injected):
    """Slack DMs between this person and Tico bots (one Tico app; each bot has its own hub thread)."""
    who = request.state.identity
    deps.auth.domain(who)
    if who.role == "bot":
        raise Problem("forbidden", "Bots read Slack through their own conversations", 403)
    if not (who.role == "owner" or H.actor_id(who.actor) == pid):
        raise Problem("forbidden", "This Slack thread belongs to another person", 403)
    from . import threads as threads_mod

    with deps.store.read_transaction() as c:
        actor = "human:" + pid
        threads = []
        rows = c.execute(
            "SELECT t.bot,t.channel,t.thread_ts,t.conversation_id,t.last_routed_at,t.created_at,v.root_id "
            "FROM slack_threads t JOIN conversations v ON v.id=t.conversation_id AND v.closed_at IS NULL "
            "WHERE t.thread_ts='' AND v.participants LIKE ? "
            "ORDER BY COALESCE(t.last_routed_at, t.created_at) DESC",
            ('%"' + actor + '"%',),
        ).fetchall()
        if rows:
            ids = [row["conversation_id"] for row in rows]
            privacy.prime_rooms(c, ids)
            threads_mod.prime_members(c, who, ids, roots={row["root_id"] or row["conversation_id"] for row in rows})
        bots = {bot["id"]: bot for bot in H.bot_roster(c)} if rows else {}
        for row in rows:
            try:
                conv = deps.auth.conversation(c, who, row["conversation_id"])
            except Problem:
                continue
            messages = services(request).visual_view(c, who, privacy.page(c, who, conv["id"])["messages"])
            bot = bots.get(row["bot"]) or {}
            threads.append(
                {
                    "bot": row["bot"],
                    "display_name": bot.get("display_name") or row["bot"],
                    "conversation_id": conv["id"],
                    "channel": row["channel"],
                    "last_message_at": conv.get("last_message_at") or row["last_routed_at"],
                    "messages": messages,
                }
            )
        return {"person": pid, "threads": threads}


@router.post("/api/v2/bots/{bot}/goals")
def bot_goals(request: Request, bot: str, body: M.BotGoals, deps: Injected):
    who = request.state.identity

    def work(c):
        nonlocal bot
        deps.auth.domain(who)
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
        if not H.bot(c, bot):
            raise Problem("not_found", "Unknown bot", 404)
        if not (deps.auth.bot_manager(c, who, bot) or deps.auth.operator(c, who, bot)):
            raise Problem("forbidden", "Only a person who manages this bot sets its goals", 403)
        c.execute("UPDATE bot_config SET goals=? WHERE bot=?", (body.goals, bot))
        if not c.execute("SELECT 1 FROM bot_config WHERE bot=?", (bot,)).fetchone():
            raise Problem("not_found", "Unknown bot", 404)
        who_name = (H.human(c, H.actor_id(who.actor)) or {}).get("name") or who.actor
        text = (
            f"{who_name} updated your goals.\n\n{body.goals}\n\n"
            "Treat these as your current goals until they change again."
        )
        if not body.goals.strip():
            text = f"{who_name} cleared your goals. Work from your standing instructions until new goals are set."
        # The stored goals are the change: a bot manager's notice to a paused bot whose held queue is full is
        # only withheld, and the goals stand on the bot's settings.
        message, _ = H.unless_queue_full(c, lambda: H.say(c, who.actor, "bot:" + bot, text, kind="notice"))
        H.event(
            c,
            who.actor,
            "bot.goals",
            bot,
            {"chars": len(body.goals), **({} if message else {"notice": "queue_full"})},
        )
        return {"bot": bot, "goals": body.goals, "message_id": message["id"] if message else None}

    return deps.mutate(request, body, work)


@router.get("/api/v2/models", **api_v2("Bots", "listModels", "Models a bot can be set to", "ModelChoices"))
def models(request: Request, deps: Injected):
    deps.auth.domain(request.state.identity)
    with deps.store.read() as c:
        choice = Providers.load(c, deps.settings)
        cat = gateway_page.catalog(c, deps.settings)
        # Codex and Antigravity rows as the company's harnesses list them (backend/harness_models.py), once one has.
        catalog = Providers.offered(c).values()
        tico_models = gateway_page.in_use(c, deps.settings, choice)
    return {
        # Each with where a bot on it compacts when none is saved (the Compact list marks it "(default)").
        "models": [
            {
                **row,
                "compact_default": Providers.compact_default(row["id"]),
                "served": (not row.get("provider") or Providers.runtime_enabled(row["runtime"], choice["enabled"], row))
                and (tico_models or not Providers.gateway_model(row["id"])),
            }
            for row in catalog
            if not row.get("held")
        ],
        "harnesses": list(HARNESS_CATALOG),
        "gateway": gateway_tiers.view(cat),
        "enabled_providers": choice["enabled"],
        "default": {"runtime": choice["runtime"], "model": choice["model"]},
    }


@router.get(
    "/api/v2/conversations",
    **api_v2(
        "Conversations",
        "listConversations",
        "The caller's conversations; chat_with=<bot> for that bot's chat",
        ConversationList,
    ),
)
def conversations(request: Request, deps: Injected, bot: str | None = None, chat_with: str | None = None):
    """`chat_with=<bot>`: my open chat with that bot or its Home after the chats move there.
    Otherwise my conversations, or the owner's view of a bot's."""
    who = request.state.identity
    deps.auth.domain(who)
    # One snapshot from the start: each row's read check below reads its room, root, task and membership from
    # read_cache, which prime_rooms and prime_members fill for the whole list first.
    with deps.store.read_transaction() as c:
        if bot and who.role != "owner":
            raise Problem("forbidden", "Only the owner may inspect a bot's conversations", 403)
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
        if chat_with:
            chat_with = (H.resolve_bot(c, chat_with) or {}).get("id", chat_with)
            assert chat_with is not None  # named above, so never empty here
            from .shared_bots import route

            chat_with = H.actor_id(route(c, who.actor, "bot:" + chat_with))
        rows = (
            H.chats_with(c, who.actor, "bot:" + chat_with)
            if chat_with
            else H.conversations_for(c, "bot:" + bot if bot else who.actor)
        )
        from . import threads

        if len(rows) > 1:  # one row is checked as cheaply alone
            ids = [row["id"] for row in rows]
            privacy.prime_rooms(c, ids)
            threads.prime_members(c, who, ids, roots={row.get("root_id") or row["id"] for row in rows})
        visible = []
        for row in rows:
            try:
                deps.auth.conversation(c, who, row["id"])
                visible.append(row)
            except Problem:
                pass
        rows = visible
        for row in rows:
            # Room summaries may contain a task notice from a previous assignee.
            for key in ("last_message", "last_body", "preview"):
                row.pop(key, None)
        return {"actor": who.actor, "conversations": rows}


@router.post("/api/v2/conversations", **api_v2("Conversations", "createConversation", "Open a conversation"))
def create_conversation(request: Request, body: M.ConversationCreate, deps: Injected):
    who = request.state.identity

    def work(c):
        participants = [deps.auth.target(c, who, p, need="write") for p in body.participants]
        if who.role == "bot" and any(p.startswith("human:") for p in participants):
            raise Problem("forbidden", "Use the current conversation to contact its human; use tasks for handoffs", 403)
        bots = [H.actor_id(p) for p in participants if p.startswith("bot:")]
        if who.role in ("owner", "human") and body.kind == "chat" and len(bots) == 1:
            if any(p not in ("bot:" + bots[0], who.actor) for p in participants):
                raise Problem("participants", "Use the bot's canonical personal or shared room", 422)
            return rooms.chat_room(c, deps.auth, who, bots[0], subject=body.subject)
        conv = H.open_conversation(c, who.actor, participants, kind=body.kind, subject=body.subject)
        if who.role == "bot" and who.attempt_id:
            c.execute("INSERT OR IGNORE INTO attempt_conversations VALUES(?,?)", (who.attempt_id, conv["id"]))
        return conv

    return deps.mutate(request, body, work)


@router.get(
    "/api/v2/conversations/{cid}/messages",
    **api_v2(
        "Conversations",
        "listMessages",
        "The newest messages (up to 200, or limit=); before=<next_before> pages back, since=<timestamp> only newer, max_bytes= ends the page at that many bytes of messages",
        MessagePage,
    ),
)
def messages(
    request: Request,
    cid: str,
    deps: Injected,
    since: str | None = None,
    before: str | None = None,
    limit: int | None = None,
    max_bytes: int | None = None,
):
    with deps.store.read_transaction() as c:
        room = deps.auth.conversation(c, request.state.identity, cid)
        page = privacy.page(
            c,
            request.state.identity,
            cid,
            since=views.since_time(since),
            before=before,
            chat=(deps.auth, room),
            **views.page_options(limit, max_bytes),
        )
        turn_work.annotate(c, deps.auth, request.state.identity, page["messages"], filtered=True)
        services(request).visual_view(c, request.state.identity, page["messages"])
        known = teammate_access.Known(c, request.state.identity, deps.auth)  # people the reader may not see
        return {
            "conversation": known.conversation(room),
            **page,
            "messages": known.messages(page["messages"]),
        }


@router.get("/api/v2/conversations/{cid}/outline")
def outline(request: Request, cid: str, deps: Injected):
    """The humans' prompts in a chat, oldest first, for the Outline list: id, time, a short excerpt and the task
    it names. It reaches past the loaded pages, so each row passes the same message and task checks a page does."""
    who = request.state.identity
    reader = privacy.actor(who)

    def prompts_of(rows):
        for row in rows:
            refs = H._json(row["refs"], {}) or {}
            if not (refs.get("goal_action") or refs.get("maintenance")):
                yield row, refs

    with deps.store.read_transaction() as c:
        deps.auth.conversation(c, who, cid)
        kept = []
        for batch in batched(
            prompts_of(
                c.execute(
                    "SELECT * FROM messages WHERE conversation_id=? AND sender_id LIKE 'human:%' "
                    "AND deleted_at IS NULL ORDER BY rowid DESC",
                    (cid,),
                )
            ),
            500,
        ):
            privacy.prime_messages(c, [row for row, _ in batch])
            readable = (item for item in batch if privacy.message_readable(c, reader, item[0], current=True))
            kept += islice(readable, 500 - len(kept))
            if len(kept) >= 500:
                break
        H.prime_tasks(c, {H.refs_task_id(refs) for _, refs in kept}, with_tags=False)
        prompts = []
        for row, refs in kept:
            task, tid = None, H.refs_task_id(refs)
            if tid and (t := H.task_untagged(c, tid)) and privacy.task_readable(c, who, t):
                task = {"id": tid, "title": t["title"]}
            text = " ".join(str(row["body"] or "").split())
            prompts.append(
                {
                    "id": row["id"],
                    "created_at": row["created_at"],
                    "task": task,
                    "text": text if len(text) <= 140 else text[:139].rstrip() + "…",
                }
            )
        return {"prompts": prompts[::-1]}


# Org rule checks (backend/org_rule_check.py): a bot's output is checked before its write, outside the write's
