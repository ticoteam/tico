"""Task reads, writes, run models and org-rule replays."""

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from . import api_routing
from .deps import Injected, of as deps_of
from . import views
from . import read_cache
from . import person_asks
from . import teammate_access
from . import task_documents, task_followers
from . import sources as SRC
from . import delivery
from . import flight, org_rule_check, task_creation_rule
from .task_publication import exact_approval
from . import bot_stops, holds, task_caps, reach
from . import check_models, task_run_models, usage_limits
from . import task_privacy as privacy
from . import task_relations as TR
from . import task_roles as TRo
from . import turns as turn_work
from . import goals as G
from .auth import Identity
from .onboarding import AGENT_OPS
from . import rooms
from . import routing
from . import task_requirements
from . import item_sources as IS
from .item_sources import close as close_items
from .hubdb_task_access import COMPANY_READERS_NOTE
from .store import H, Problem, encode
from . import bot_settings as BS
from . import (
    task_list_routes,
    task_bulk_routes,
    task_pipelines_routes,
    task_floor_routes,
    preferences_routes,
    release_schedule_routes,
    task_comments_routes,
    task_followers_routes,
)
from .api_contract import ASK_REFUSED


class ClaimGone(Exception):
    """A find-or-create whose Task Creation Rule check was skipped because a task held its item finds the item free at
    the write: the write is rolled back and the route checks the filing before trying again."""


class CompanyRuleMoved(Exception):
    """A company Block/Escalate rule changed between preflight and commit (`org_rule_check.apply` answered `moved`);
    the route re-runs company rule preflight outside the write and retries."""


from .api_answers.tasks import TaskDeleted, TaskDetail, TaskResult, TaskRunModelResult

from . import models as M
from .api_contract import api_v2
from fastapi import Request


@dataclass(frozen=True)
class Services:
    """What this module's routes take that Deps (backend/deps.py) does not carry: services built in create_app, and
    the closures `core` builds that the routes share with the rest of create_app."""

    cap_in: Callable[..., Any]
    close_item: Callable[..., Any]
    held_item: Callable[..., Any]
    mover: Callable[..., Any]
    person_only: Callable[..., Any]
    prefetch_close: Callable[..., Any]
    routed_preview: Callable[..., Any]
    rule_create_text: Callable[..., Any]
    rule_prepare: Callable[..., Any]
    rule_public: Callable[..., Any]
    rule_target: Callable[..., Any]
    rule_update_check: Callable[..., Any]
    preflight_actor: Callable[..., Any]
    settings_admin: Any
    task_create: Callable[..., Any]
    task_update_one: Callable[..., Any]
    task_view: Callable[..., Any]
    visual_view: Callable[..., Any]


def wire(
    app: Any,
    *,
    cap_in: Callable[..., Any],
    close_item: Callable[..., Any],
    held_item: Callable[..., Any],
    mover: Callable[..., Any],
    person_only: Callable[..., Any],
    prefetch_close: Callable[..., Any],
    routed_preview: Callable[..., Any],
    rule_create_text: Callable[..., Any],
    rule_prepare: Callable[..., Any],
    rule_public: Callable[..., Any],
    rule_target: Callable[..., Any],
    rule_update_check: Callable[..., Any],
    preflight_actor: Callable[..., Any],
    settings_admin: Any,
    task_create: Callable[..., Any],
    task_update_one: Callable[..., Any],
    task_view: Callable[..., Any],
    visual_view: Callable[..., Any],
) -> None:
    app.state.task_actions_routes_services = Services(
        cap_in=cap_in,
        close_item=close_item,
        held_item=held_item,
        mover=mover,
        person_only=person_only,
        prefetch_close=prefetch_close,
        routed_preview=routed_preview,
        rule_create_text=rule_create_text,
        rule_prepare=rule_prepare,
        rule_public=rule_public,
        rule_target=rule_target,
        rule_update_check=rule_update_check,
        preflight_actor=preflight_actor,
        settings_admin=settings_admin,
        task_create=task_create,
        task_update_one=task_update_one,
        task_view=task_view,
        visual_view=visual_view,
    )


def services(request: Request) -> Services:
    return request.app.state.task_actions_routes_services


# POST /api/v2/tasks/{tid}/model, added where `core` added it: after the bulk routes, before the pipelines'.
model_router = api_routing.router()


@model_router.post(
    "/api/v2/tasks/{tid}/model",
    **api_v2(
        "Tasks",
        "setTaskModel",
        "Set the model this task's runs use, with its effort and harness (backend/task_run_models.py): an absent `model` keeps it and changes only what is named, and a null `model` clears it so the bot's task model runs the task again. Whoever may change the bot's model may change this; a bot never does. Its `readiness` says whether the bot's computer can run it now",
        TaskRunModelResult,
    ),
)
def task_run_model(request: Request, tid: str, body: M.TaskRunModel, deps: Injected):
    """The model this task's runs use, with its effort and harness (backend/task_run_models.py). An absent
    `model` keeps it and changes only what is named; a null `model` clears it, so the bot's task model runs
    the task again.
    Whoever may change the bot's model may change this, and a bot never does. `readiness` says whether the bot's
    computer can run it now; `warning` is plain words for a cheaper pick on a bot that sends, spends, publishes or
    writes. It still saves."""
    settings_admin = services(request).settings_admin

    def work(c):
        who = request.state.identity
        task_id = deps.auth.resolve_task(c, who, tid)
        deps.auth.task(c, who, task_id, tags=False)
        return settings_admin.set_task_run_model(c, who, task_id, body)

    return deps.mutate(request, body, work)


def filed_for(c, who, person, message_id):
    """`--for human:X --from-message M` (Ideas: say it once, #227): a bot files a person's own ask, and the task is the
    person's. Only when X sent M and the bot reads M; anything else is refused, and nothing is filed."""
    if who.role != "bot":
        raise Problem("for", "Only a bot files a task for a person; a person files their own", 422)
    if not H.is_human(person) or not H.human(c, person):
        raise Problem("for", f"{person} is not a person on this team", 422)
    message = H.message(c, message_id)
    from . import threads

    if not message or not threads.readable(c, who, message):  # its conversation, and the message in it
        raise Problem("from_message", "No message you can read has that id", 403)
    if message.get("sender_id") != person:
        raise Problem("from_message", f"That message was not sent by {person}", 403)
    return person


ROUTED_HELD = "Held by a company rule; file it without route or assign someone"


def core(
    app,
    assistant_direct,
    assistant_instruction,
    assistant_mod,
    auth,
    carried_request,
    delegated_identity,
    mover,
    mutate,
    person_only,
    rule_check,
    rule_comment_audience,
    rule_create_text,
    rule_prepare,
    rule_public,
    rule_summary_allowance,
    rule_target,
    rule_task_audience,
    rule_update_check,
    rule_update_text,
    rule_warned_fields,
    send,
    settings,
    settings_admin,
    store,
    task_place,
    task_view,
    visible_tasks,
    visual_view,
):
    """Builds the task closures create_app shares, and adds the task routes with the task route modules' in their
    order: this module's routers go in among the other modules' routes where its old routes stood."""

    def task_filters(
        c,
        owner=None,
        requester=None,
        status=None,
        lane=None,
        label=None,
        number=None,
        updated_since=None,
        member=None,
        role=None,
        snoozed=None,
        by_id=False,
        exact=False,
        assignee=None,
        sees=None,
    ):
        """The filters `GET /api/v2/tasks` takes, checked and resolved: (owner, requester, H.tasks keywords). A bulk
        change (`POST /api/v2/task-bulk`) selects with the same ones. `exact` refuses an owner or requester that names
        nobody, where a list would quietly drop the filter: a bulk change must never widen to every task. An assignee
        that names nobody, or someone `sees` says the caller may not see, is always refused alike; it is one more `match`
        fragment, so rows, counts, pages and `gone` agree."""
        found_owner = H.resolve_actor(c, owner) if owner else None
        found_requester = H.resolve_actor(c, requester) if requester else None
        # Given at all, even empty (`requester=`), a name must resolve: dropping it would widen the selection.
        if exact and (owner is not None and not found_owner or requester is not None and not found_requester):
            raise Problem(
                "owner" if owner is not None and not found_owner else "requester",
                "owner and requester are a person or a bot on the roster",
                422,
            )
        if member:
            member = H.resolve_actor(c, member)
            if not member:
                raise Problem("member", "member is a person or a bot on the roster", 422)
        match = []
        if assignee is not None:
            found_assignee = H.resolve_actor(c, assignee)
            if not found_assignee or sees is not None and not sees(found_assignee):
                raise Problem("assignee", "assignee is `me`, a person or a bot on the roster", 422)
            match.append(("tasks.assignee_id=?", (found_assignee,)))
        if role and not TRo.role_name(role):
            raise Problem("role", "role is a short name in lower-case letters, digits, - or _", 422)
        if role and not member:
            raise Problem("role", "role filters member: pass both", 422)
        if lane and lane not in H.TASK_LANES:
            raise Problem("kind", "lane is company or product", 422)
        statuses = status.split(",") if status and status != "all" else None
        if statuses and any(s not in ("open", "done", "closed") for s in statuses):
            raise Problem("status", "status is open, done or closed", 422)
        if snoozed not in (None, "hide", "only", "all"):
            raise Problem("snoozed", "snoozed is hide, only or all", 422)
        if status == "all" and snoozed is None:
            snoozed = "all"  # every task means the snoozed ones too: they are open, only set aside
        if number is not None and not 1 <= number <= 999_999_999:
            raise Problem("number", "number is a task number, from 1", 422)
        since = H.parse_ts(updated_since) if updated_since else None
        if updated_since and (not since or since.tzinfo is None):
            raise Problem("date", "updated_since must be an ISO-8601 date/time with a timezone", 422)
        return (
            found_owner,
            found_requester,
            dict(
                status=statuses,
                lane=lane,
                label=label,
                number=number,
                updated_since=views.since_time(updated_since) if since else None,
                member=member,
                role=TRo.role_name(role) if role else None,
                snoozed=None if snoozed == "all" or (snoozed is None and by_id) else snoozed or "hide",
                **({"match": match} if match else {}),
            ),
        )

    def task_idents(c, who, ids, visible_sql):
        """`ids` (1 to 100 task ids or numbers, comma-separated) as typed, each with the task it names for this reader
        or None (unknown, ambiguous or not readable)."""
        typed = list(dict.fromkeys(i.strip() for i in ids.split(",") if i.strip()))
        if not typed or len(typed) > 100:
            raise Problem("ids", "ids is 1 to 100 task ids or numbers, comma-separated", 422)
        found = {}
        for ident in typed:
            try:
                found[ident] = auth.resolve_task(c, who, ident, visible=visible_sql, suggest=False)
            except Problem:
                found[ident] = None
        return typed, found

    task_list_routes.wire(
        app,
        rule_check=rule_check,
        rule_target=rule_target,
        task_filters=task_filters,
        task_idents=task_idents,
        visible_tasks=visible_tasks,
    )
    api_routing.include(app, task_list_routes.router)

    def check_choice(c, who, body, owner, parent_id):
        """The check model a bot's subtask asks for (backend/check_models.py), or Problem. Only a bot files one, as
        its own subtask under its own task, so the verdict comes back to the session that asked."""
        if who.role != "bot" or who.via or owner != who.actor:
            raise Problem("check_model", "Only a bot runs a check model, on a subtask it owns", 422)
        parent = H.task(c, parent_id) if parent_id else None
        if not parent or parent["owner_id"] != who.actor:
            raise Problem("check_model", "A check model runs a subtask: file it under a task you own", 422)
        role = body.check_role or "check"
        try:
            return check_models.choose(
                c,
                settings,
                H.actor_id(owner),
                body.check_model,
                role,
                check_models.authors_of(c, settings, parent_id, owner if role == "review" else None),
            )
        except check_models.CheckModelError as exc:
            raise Problem(exc.code, str(exc), 409 if exc.code == "runner_not_ready" else 422) from exc

    def task_create(
        c,
        who,
        body,
        lint=True,
        ingest=None,
        same=None,
        rule=None,
        wake_refs=None,
        judged=True,
        routed_to=None,
        close_read=None,
        housekeeping=False,
    ):
        """`POST /api/v2/tasks`: the task is made and put in the first stage of its pipeline (H.task_create). A task
        for a bot wakes it; `wake_refs` go on that wake (a held wake's release policy).
        `housekeeping` is the server's own upkeep filed on `who`'s rights (an auto dream): Tico is its requester and the
        task is routine (H.task_create). No route passes it: a request body never sets either.
        `routed_to`: the person the route's org rule check judged as the recipient of a `route: true` create; a
        routed create the check judged for nobody is refused (409), never filed to someone it did not judge."""
        source = who
        actual_bot = source.task_actor or (source.actor if source.role == "bot" else "")
        if body.from_private:
            # Older clients' name for `private: false` from a private task's run.
            body = body.model_copy(update={"private": False, "from_private": False})
        request_id = body.request_id
        handoff = who.role == "bot" and who.actor != "bot:" + AGENT_OPS and not who.via
        if request_id and handoff:
            request_id = None  # a bot cites the person it is handing on; it never acts as them itself
        elif request_id and who.via == "assistant":
            pass  # the person's own words to their Assistant, checked once the owner is known
        elif request_id:
            who = delegated_identity(c, who, request_id, new_task=True)
        # Find-or-create (docs/dev/pipelines-v3.md "Intake"): a create naming its outside item's primary link returns
        # the task already holding it, after the same rule check, and files nothing; the checks that only filing needs
        # (the owner's cap, reach) are skipped for it when the caller may read it. One the caller may not read is never
        # named: the create is refused as already filed, after every check a filing makes. The item, not the title,
        # makes it one task. Read as whoever the create acts as (a person's own request: that person).
        primary = found = None
        if getattr(body, "primary_status", None) and not getattr(body, "primary_link", None):
            raise Problem("primary_status", "primary_status goes with primary_link", 422)
        if getattr(body, "primary_link", None):  # only a JSON create's (M.TaskFile): never an upload's form
            try:
                primary, held_by = IS.lookup(c, body.primary_link)
            except ValueError as error:
                raise Problem("primary_link", str(error), 422) from None
            if getattr(body, "primary_status", None) and primary[0][0] != "jira":
                raise Problem("primary_status", "primary_status is for a Jira primary link", 422)
            found = held_by if held_by and _readable_task(c, who, held_by) else None
            hidden = bool(held_by) and not found
            if not held_by and not judged:
                # The Task Creation Rule check was skipped because a task held the item; it no longer does, so this is a
                # filing after all: nothing is written, and the route checks it and tries again (`create_task`).
                raise ClaimGone()
            same = lambda _c, _task_id: False  # another item's task with this title is other work
        else:
            hidden = False
        if close_read and (not primary or close_read.item != primary[0] or not close_items.current(c, close_read)):
            close_read = None
        parent_id = auth.resolve_task(c, who, body.parent) if body.parent else None
        others = [(auth.resolve_task(c, who, r.task), r.kind) for r in body.relations]
        from .shared_bots import route

        # No owner: a first stage that picks from several picks one as the task arrives (backend/stage_pick.py). The
        # filer stands in as its requester and reach, as for a task a stage files, and it enters with no assignee.
        unassigned = not body.owner
        # Routed work (backend/routing.py): Tico picks the person now, and the task is filed as theirs (owner and
        # assignee), so every check below and its entry into the first stage are for them.
        routed = bool(getattr(body, "route", False))
        routed_entity = ""
        if routed and (found or hidden):
            # Nothing is filed (the item's task comes back, or the create is refused as filed): no one is picked.
            body, unassigned = body.model_copy(update={"owner": who.actor}), False
        elif routed:
            work = routing.prepare(
                c,
                who,
                body,
                parent_id,
                actual_bot,
                *routed_inputs(c, who, body, parent_id, primary[0] if primary else None, close_read),
            )
            person = routed_to
            if not person or not task_requirements.active_person(c, person):
                raise Problem("route", "The person routing picked can no longer take it: send it again", 409)
            if primary and primary[0][0] == close_items.SOURCE and not body.entity:
                if person != routing.choose(c, work, routing.now())[0]:
                    raise Problem("route", "The Close task's routing changed: send it again", 409)
            body, unassigned, routed_entity = body.model_copy(update={"owner": person}), False, work.entity_id
        if unassigned:
            from . import stage_pick

            refused = "" if routed else stage_pick.no_owner_refusal(c, body.pipeline)
            if refused:
                raise Problem("owner", refused, 422)
            body = body.model_copy(update={"owner": who.actor})
        original = auth.target(c, who, body.owner, need="write")
        owner = auth.target(c, who, route(c, who.actor, original), need="write")
        from .channel_hooks import MEETING_AUDIENCE_REFUSAL, calls

        meeting_participants = (
            calls().check_audience(c, auth, who, owner, live_id=body.live_meeting_id, roles=body.roles)
            if body.live_meeting_id
            else None
        )
        if meeting_participants is not None:
            if body.visibility == "public":
                raise Problem("meeting_audience", MEETING_AUDIENCE_REFUSAL, 409)
            body = body.model_copy(update={"private": True})
        if not found:
            task_caps.check(c, who.actor, owner)  # the first hub check on a send (CONTRACT §1): nothing is written
        # A bot's task for a teammate out of its reach, or its question to one (docs/reach.md), is refused next.
        if not found:
            reach.check(c, who, owner, "task", task_id=parent_id)
        asked_agent_ops = None
        if request_id and who.via == "assistant":
            # The Assistant handing a helper (Agent Ops, the Librarian; assistant.HELPERS) what the
            # person asked for in their own Assistant chat, citing that message (`--request-id turn`), only while the
            # owner lets the Assistant act without asking. Agent Ops then acts with the person's rights
            # (delegated_identity, `assistant`); the other helpers work it with their own rights, so what only the
            # owner may change still reaches the owner as a proposal or a card.
            # Any other owner is handed the task as the person files it, and the citation lends it nothing.
            if H.actor_id(owner) in assistant_mod.HELPERS and H.is_bot(owner):
                asked_agent_ops = assistant_instruction(c, who, request_id) if assistant_direct(who.actor) else None
            request_id = None
        # A subtask for a person under a private task with no person on it, filed by the bot that owns it, makes them
        # its reader. The parent is read once, untagged: nothing before the write changes it, and none of its uses below
        # reads a tag.
        parent = auth.task(c, who, parent_id, tags=False) if parent_id else None
        reach_to = privacy.reach_for(c, source, owner, parent)
        check, unchecked = None, None
        if body.check_model is not None or body.check_role not in (None, "review"):
            check = check_choice(c, who, body, owner, parent_id)
        else:
            check, unchecked = check_models.review_default(c, settings, owner, parent_id)
        # The task's own model, checked before anything is written (the same rights as the bot's model, a bot never).
        run_model = None
        if body.model is not None or body.effort or body.harness or body.compact_at:
            if not H.is_bot(owner):
                raise Problem("owner", "Only a task an agent runs has a model to choose", 422)
            if body.model is None and (body.effort or body.harness):
                raise Problem("model", "Choose a model to pick an effort or harness for it", 422)
            if body.model is None:
                # A window alone: its runs keep the bot's model (backend/task_run_models.py).
                run_model = settings_admin.task_run_window(
                    c, who, H.actor_id(owner), "set where a new task's runs compact", body.compact_at
                )
            else:
                run_model = settings_admin.task_run_choice(
                    c, who, H.actor_id(owner), "set the model a new task runs on", body.model, body.effort, body.harness
                )
                run_model["compact_at"] = body.compact_at
        for other, _ in others:
            auth.task(c, who, other, tags=False)
        # A copy of private words is private. A hand-off to Agent Ops quotes the person's cited message (below): private
        # when a task it belongs to is. The Assistant's to a helper quotes the person's own Assistant chat
        # (assistant.instruction), private by its audience.
        carried = carried_request(c, who, body.request_id) if handoff and owner == "bot:" + AGENT_OPS else None
        if asked_agent_ops or (
            carried and carried["lends"] and privacy.copies_private(c, H.message(c, carried["message_id"]))
        ):
            body = body.model_copy(update={"private": True})
        private = privacy.new_task(c, who, body, owner, parent, actual_bot)
        if body.due and (not (parsed := H.parse_ts(body.due)) or parsed.tzinfo is None):
            raise Problem("date", "due must be an ISO-8601 date/time with a timezone", 422)
        # The org rule check (backend/org_rule_check.py), judged before the write: held, nothing is filed.
        rule_gate = (
            org_rule_check.apply(
                c,
                rule,
                rule_create_text(body),
                {"body": body.model_dump(mode="json", by_alias=True)},
                audience_now=[owner, *(org_rule_check.company(c) if rule_public(body) else [])],
            )
            if rule
            else None
        )
        if rule_gate and rule_gate.get("held"):
            if routed:
                raise Problem("route", ROUTED_HELD, 422)  # no hold: Send anyway could pick someone it never judged
            return org_rule_check.answer(rule_gate)
        if rule_gate and rule_gate.get("moved"):
            raise CompanyRuleMoved()
        if hidden:
            raise Problem("primary_link", IS.ALREADY_FILED, 409)
        if found:
            held = H.task(c, found)
            return {
                "task": task_view(held, c, visible_sql=auth.task_sql(c, who), who=who),
                "found": True,
                **org_rule_check.answer(rule_gate),
            }
        public_warning = ""
        if rule_gate and rule_gate.get("warn"):
            approved = exact_approval(c, who.actor)
            body = body.model_copy(update=rule_warned_fields(rule_gate, body, approved=approved))
            # Whether the task is public is the store's to say (its type's default included): it adds the line there.
            public_warning = "" if approved else org_rule_check.warn_line(rule_gate)
        # Server-owned Task Creation Rule (backend/task_creation_rule.py): a bot's task for a person is revalidated
        # here and refused with 422 ask_refused BEFORE any task or hold card is written.
        asks_person = not routed and person_asks.gated(who, settings.assistant_bot) and H.is_human(owner)
        if asks_person:
            task_creation_rule.enforce(c, who, owner, ingest, routed=routed, assistant_bot=settings.assistant_bot)
        if body.goal_id and not G.goal(c, body.goal_id):
            raise Problem("not_found", "Unknown goal", 404)
        entity_id = (
            routed_entity if routed else entity_for_create(c, who, body, primary[0] if primary else None, close_read)
        )
        if routed and not body.pipeline:
            # Made only now, past every return that files nothing.
            body = body.model_copy(update={"pipeline": routing.support_pipeline(c)})
        requester_actor = None
        if who.role == "bot" and owner == who.actor and not unassigned and not parent_id and who.attempt_id and private:
            # Its id and sender are all that is used here: message_readable reads the stored row itself.
            origin = c.execute(
                "SELECT m.id,m.sender_id FROM attempts a JOIN jobs j ON j.id=a.job_id "
                "JOIN messages m ON m.id=j.message_id WHERE a.id=? AND a.bot_id=?",
                (who.attempt_id, H.actor_id(who.actor)),
            ).fetchone()
            if origin and privacy.message_readable(c, privacy.actor(who), origin):
                if H.is_human(origin["sender_id"]):
                    requester_actor = origin["sender_id"]
                else:
                    message = H.message(c, origin["id"])
                    assert message is not None  # the origin message of this run
                    source_task = H.task(c, H.message_task_id(message, H.conversation(c, message["conversation_id"])))
                    if (
                        source_task
                        and H.task_private(c, source_task)
                        and source_task["owner_id"] == who.actor
                        and H.is_human(source_task["requester_id"])
                    ):
                        requester_actor = source_task["requester_id"]
        if body.for_actor:
            # A bot files a person's own ask: the person asked for it, so it is theirs (Ideas: say it once, #227).
            requester_actor = filed_for(c, who, body.for_actor, body.from_message)
        if housekeeping:
            requester_actor = H.TICO_ACTOR
        # The person's own Assistant turn files their private handoff as them (privacy.as_the_person): the Assistant
        # stays out of it, so it is no participant to require.
        person = privacy.as_the_person(who) if private else None
        if private and actual_bot and not person and actual_bot not in (requester_actor or who.actor, owner):
            raise Problem("privacy", "The acting bot must be a current participant of the private task", 403)
        if reach_to and private:  # a company-visible hand-off brings nobody into the private task above it
            H.task_reach(c, who.actor, parent, owner)
        # A task for a person is theirs whoever files it, so it stays in their Inbox until it is done or reassigned. A
        # bot also asks them on its chat (backend/person_asks.py), so their reply reaches the bot.
        # Decided private (a sensitive default included): a refusal while filing it keeps none of its words.
        with H.private_write(private):
            row = H.task_create(
                c,
                who.actor,
                body.title,
                body.body,
                owner,
                body.due,
                parent_id,
                requester_actor=requester_actor,
                requester_said=bool(body.for_actor),
                housekeeping=housekeeping,
                visibility=body.visibility,
                public_title=body.public_title,
                public_summary=body.public_summary,
                public_warning=public_warning,
                private=private,
                conversation_id=rooms.task_conversation_id(c, auth, owner, who.actor),
                lane=body.lane,
                labels=body.labels,
                top=body.top,
                lint=lint,
                goal_id=body.goal_id,
                pipeline=body.pipeline,
                number=body.number,
                mover=mover(c, who) or None,
                same=same,
                follow=body.follow,
                # Who else sees it, before it enters its first stage and before a meeting's audience is checked against
                # everyone who will.
                readers=body.readers or (),
                readers_check=lambda task_id, added: privacy.require_readers(c, who, task_id, added, shared=parent_id),
                unassigned=unassigned,
                wake_refs=wake_refs,
                entity_id=entity_id,
                acceptance=encode(body.acceptance_criteria),
            )
        if row.get("reused"):
            return {"task": task_view(row, c, visible_sql=auth.task_sql(c, who), who=who)}
        if routed and not (H.task_untagged(c, row["id"]) or {}).get("owner_id"):
            # A stage rule held its person out: routed work always has a named owner, so nothing is filed.
            raise Problem("route", "The stage's rules held it; routed work needs a named owner", 422)
        if asks_person:
            person_asks.ask_on(c, who.actor, row, owner, body.title, person_asks.HANDED_WHY)
        if body.for_actor:
            H._task_event(
                c,
                row["id"],
                who.actor,
                "filed_for",
                None,
                body.for_actor,
                f"Filed for {H.actor_name(c, body.for_actor)}, from their message",
            )
        if run_model:
            task_run_models.set_choice(c, who.actor, row["id"], run_model, note="Set when the task was filed")
        # A send, counted against the sender's cap for this owner, at the moment the task was made.
        task_caps.record(c, row["id"], who.actor, owner, at=row["created_at"])
        if asks_person:
            task_creation_rule.charge(c, owner, row["id"])
        if check:
            # A check is its owner's (check_models.of): one asked for is filed by its owner (check_choice), and a
            # reviewer's default comes from its own setting.
            check_models.record(c, owner, row["id"], check, parent_id, f"{body.title}\n{body.body or ''}")
        elif body.check_model is None and body.check_role is None and unchecked:
            H._task_event(c, row["id"], who.actor, "check_model", None, None, unchecked)
        if handoff and owner == "bot:" + AGENT_OPS:
            if carried:
                H.event(c, who.actor, "botops.request_carried", row["id"], carried)
                if carried["lends"]:
                    # The person's own words on the task, so Agent Ops does what they asked, not what the bot read into it.
                    words = (H.message(c, carried["message_id"]) or {}).get("body") or ""
                    name = (H.human(c, H.actor_id(carried["person"])) or {}).get("name") or H.actor_id(
                        carried["person"]
                    )
                    H._write_message(
                        c,
                        H.TICO_ACTOR,
                        owner,
                        f"{name} asked {(H.bot(c, H.actor_id(who.actor)) or {}).get('slug') or H.actor_id(who.actor)} for this, in their words:\n\n> "
                        + "\n> ".join(words[:2000].splitlines() or [""]),
                        H.conversation(c, row["conversation_id"]),
                        "say",
                        {
                            "task": row["id"],
                            "comment": True,
                            "quiet": True,
                            "carried": True,
                            "source": SRC.ASSISTANT_FOR,
                            "for": carried["person"],
                        },
                        None,
                        None,
                    )
        elif handoff and body.request_id:
            raise Problem("request_id", "Only a task for Agent Ops carries a person's request", 422)
        if asked_agent_ops:
            request_id = asked_agent_ops["cited"]
            # Agent Ops' lending reads `botops.asked_via_assistant` (delegated_identity); the other helpers' record says
            # which helper, and lends nothing, except to the Tools Owner on a Tools change (delegated_identity).
            if owner == "bot:" + AGENT_OPS:
                H.event(c, who.actor, "botops.asked_via_assistant", row["id"], asked_agent_ops)
            else:
                H.event(c, who.actor, "assistant.asked_helper", row["id"], {**asked_agent_ops, "helper": owner})
            words = (assistant_mod.cited_message(c, request_id) or {}).get("body") or ""
            name = (H.human(c, H.actor_id(who.actor)) or {}).get("name") or H.actor_id(who.actor)
            H._write_message(
                c,
                H.TICO_ACTOR,
                owner,
                f"{name} asked the {settings.assistant_name} for this, in their words:\n\n> "
                + "\n> ".join(words[:2000].splitlines() or [""]),
                H.conversation(c, row["conversation_id"]),
                "say",
                {
                    "task": row["id"],
                    "comment": True,
                    "quiet": True,
                    "carried": True,
                    "source": SRC.ASSISTANT_FOR,
                    "for": who.actor,
                },
                None,
                None,
            )
        # A private parent's request is its own: a company-visible child does not carry that message's id.
        inherited_request = (
            parent.get("request_id")
            if parent
            and H.is_human(who.actor)
            and who.actor == parent["requester_id"]
            and (private or not H.task_private(c, parent))
            else None
        )
        if request_id in ("turn", "default"):
            # `turn` names the run's own request: store that message, which delegated_identity resolved, so the task's
            # own run (whose turn is the task notice) still finds the person's words.
            request_id = (H.DELEGATION.get() or {}).get("cited") or None
        if H.is_human(who.actor) and (request_id or inherited_request):
            c.execute("UPDATE tasks SET request_id=? WHERE id=?", (inherited_request or request_id, row["id"]))
        origin = H.DELEGATION_ORIGIN.get()
        if not origin and asked_agent_ops:
            origin = H.make_delegation_origin(
                principal=who.actor,
                delegate=who.task_actor or ("bot:" + settings.assistant_bot),
                via="assistant",
                kind="assistant",
                cited=str(asked_agent_ops.get("cited") or ""),
                attempt_id=who.attempt_id or "",
                confirmed=False,
            )
        if origin:
            c.execute("UPDATE tasks SET delegation_origin=? WHERE id=?", (json.dumps(origin), row["id"]))
        for url in body.links:
            H.task_link(c, who.actor, row["id"], url, mover=True, plain_when_unsure=True)
        if primary:
            # The item this task is filed for: its primary link (the partial unique index keeps it one task's).
            H.task_link(c, who.actor, row["id"], primary[1], item=primary[0], mover=True)
            IS.claim(c, row["id"], primary[0])
            if getattr(body, "primary_status", None):
                # The status it is filed in is its Ready: a withdrawal is a move to another To Do status.
                from . import release_closeout

                release_closeout.remember_ready(c, row["id"], body.primary_status)
        # A bot's finding on a pipeline task's own pull request is that task's review verdict, not a person's task.
        H.review_finding_route(c, who.actor, row["id"], row["owner_id"])
        # The parent it was filed under is a relation written here too, and reads back first.
        filed_under = TR.parent_of(c, row["id"])
        readback = TR.readback(c, row["id"], filed_under, "parent") if filed_under else []
        for other, kind in others:
            changed = TR.relate(c, who.actor, row["id"], other, kind, mover=mover(c, who) or None)
            readback += TR.readback(c, row["id"], other, kind, changed=changed)
        if body.live_meeting_id:
            filed_task = H.task_untagged(c, row["id"])
            assert filed_task is not None  # the task this call just filed
            calls().check_audience(
                c,
                auth,
                who,
                owner,
                live_id=body.live_meeting_id,
                roles=body.roles,
                readers=H.task_readers(filed_task),
                requester=filed_task["requester_id"],
            )
            c.execute("UPDATE tasks SET live_meeting_id=? WHERE id=?", (body.live_meeting_id, row["id"]))
            calls().grant_audience(c, row["id"], meeting_participants, who.actor)
        # The old `human` field is the `human` role: checked against `roles` first, then written once the task entered its
        # first stage, so the person is judged on the privacy it has there. Filing it is the right to name them, as it
        # was for the Human; `roles` keeps its own check.
        # Sent as null or "", `human` names nobody, which `roles.human` must then agree with; left out, it says nothing.
        named = (body.human or "") if "human" in body.model_fields_set else None
        folded = H.human_roles(c, who.actor, named, body.roles)
        if body.roles:
            try:
                TRo.set_roles(c, who.actor, row["id"], body.roles, mover=mover(c, who) or None)
            except ValueError as exc:
                raise Problem("roles", str(exc), 422) from exc
        if body.human and folded:
            TRo.set_roles(c, who.actor, row["id"], {"human": folded["human"]}, checked=True)
        if close_read:
            close_items.save(c, close_read)
        note = " ".join(
            filter(
                None,
                (usage_limits.warning(c, owner) or holds.warning(c, owner) or H.setup_hold(c, owner),),
            )
        )
        # Read back as the person when the task is private now: it may have become private on entering its stage.
        created = H.task(c, row["id"])
        reader = privacy.as_the_person(who) if H.task_private(c, created) else None
        return {
            "task": task_view(created, c, visible_sql=auth.task_sql(c, reader or who), who=reader or who),
            **({"readback": readback} if readback else {}),
            **org_rule_check.answer(rule_gate),
            **({"warning": note} if note else {}),
            **({"warnings": row["warnings"]} if row.get("warnings") else {}),
            **({"private_readers": row["private_readers"]} if row.get("private_readers") else {}),
            **({"note": COMPANY_READERS_NOTE} if body.readers and not H.task_private(c, created) else {}),
        }

    def cap_before_preflight(request, who, owner_ref):
        """`cap_in` for a send whose route has no other reads to share its snapshot. A retry whose Idempotency-Key
        already has a saved answer is not checked: `mutate` replays that answer."""
        with store.read_transaction() as c:
            if not store.saved(c, who, request.url.path, request.headers.get("idempotency-key")):
                cap_in(c, who, owner_ref)

    def cap_in(c, who, owner_ref, parent_ref=None, primary_link=None, request_id=None):
        """The task cap (CONTRACT §1) and reach (docs/reach.md) before any LLM preflight: a refused send spends no
        judgment and writes nothing."""
        if not owner_ref:
            return
        from .shared_bots import route

        if primary_link and not request_id and _held_item(c, who, primary_link) == "readable":
            return  # it returns the task holding the item: nothing is sent to the owner
        original = auth.target(c, who, owner_ref, need="write")
        owner = auth.target(c, who, route(c, who.actor, original), need="write")
        task_caps.check(c, who.actor, owner)
        reach.precheck_in(
            c,
            who,
            lambda c: reach.check(
                c, who, owner, "task", task_id=auth.resolve_task(c, who, parent_ref) if parent_ref else None
            ),
        )

    def saved_retry(request, who):
        """Whether this request's Idempotency-Key already has a saved answer: `mutate` replays it without the write, so
        the Task Creation Rule does not check it again (a retry makes no Decide call and charges no limit)."""
        key = request.headers.get("idempotency-key")
        if not key:
            return False  # nothing is saved without a key, so no connection is taken to look
        with store.read() as c:
            return store.saved(c, who, request.url.path, key)

    def close_item(c, body):
        """The Close opportunity a create names whose saved fields it could use, or None: what `prefetch_close` asks
        Close about."""
        if body.entity or not body.primary_link or body.primary_status or body.private is True or body.live_meeting_id:
            return None
        ref = body.primary_link.strip()
        if not (ref.startswith("close:") or close_items.match_link(ref)):
            return None
        try:
            return IS.primary_of(c, ref)[0]
        except ValueError:
            return None

    def prefetch_close(item):
        """Close's own answer about `item` (`close_item`), read over the network with no connection held."""
        return close_items.prefetch(store, app.state.vault, item) if item else None

    def routed_preview(c, who, body, close_read=None):
        """The person a `route: true` create goes to, picked before the org rule check so the check judges that
        recipient; the write files the task as theirs. None when nothing would be routed: no route, or a primary
        link a task already holds (that task comes back). A refusal that must be recorded is left to the write."""
        if not getattr(body, "route", False):
            return None
        if body.primary_link and _held_item(c, who, body.primary_link):
            return None
        probe = H.CLOSE_PROBE.set(True)  # nothing is written here
        lent = H.DELEGATION.get()
        try:
            actual_bot = who.task_actor or (who.actor if who.role == "bot" else "")
            # The filer the write acts as (a person's request it carries: that person), as task_create resolves
            # it, so the helper comes only from tasks they read and the write keeps this same choice.
            handoff = who.role == "bot" and who.actor != "bot:" + AGENT_OPS and not who.via
            if body.request_id and not handoff and who.via != "assistant":
                who = delegated_identity(c, who, body.request_id, new_task=True)
            parent_id = auth.resolve_task(c, who, body.parent) if body.parent else None
            try:
                item = IS.primary_of(c, body.primary_link)[0] if body.primary_link else None
            except ValueError:
                return None
            if close_read and (item != close_read.item or not close_items.current(c, close_read)):
                close_read = None
            return routing.person_for_create(
                c, who, body, parent_id, actual_bot, *routed_inputs(c, who, body, parent_id, item, close_read)
            )
        except H.Refused:
            return None
        finally:
            H.DELEGATION.set(lent)  # the write lends it again, under its own transaction
            H.CLOSE_PROBE.reset(probe)

    def routed_inputs(c, who, body, parent_id, item, close_read):
        """(entity id, readable-task SQL) routing reads for a routed create: the entity as the effective reader sees it
        (for_entity), and the tasks that reader may read (auth.task_sql). An unreadable parent is its normal 404 first,
        before any privacy refusal can say it exists."""
        if parent_id:
            auth.task(c, who, parent_id, tags=False)
        entity_id = entity_for_create(c, who, body, item, close_read)
        return entity_id, auth.task_sql(c, auth.run_viewer(c, who))

    def _held_item(c, who, primary_link):
        """`readable` when a task the caller may read already holds the primary link a create names, `hidden` when one
        it may not read does, else None (none, or a link that names no item: the create's own error)."""
        try:
            held_by = IS.lookup(c, primary_link)[1]
        except ValueError:
            return None
        if not held_by:
            return None
        return "readable" if _readable_task(c, who, held_by) else "hidden"

    def _readable_task(c, who, task_id):
        try:
            auth.task(c, who, task_id, tags=False)
        except Problem:
            return False
        return True

    def preflight_actor(c, who_in, request_id):
        """Resolve `request_id` delegation read-only before preflight so the first quality check runs for the
        effective actor instead of spending budget under the incoming identity."""
        handoff = who_in.role == "bot" and who_in.actor != "bot:" + AGENT_OPS and not who_in.via
        if not request_id or handoff or who_in.via == "assistant":
            return who_in
        probe = H.CLOSE_PROBE.set(True)
        lent = H.DELEGATION.get()
        via = H.VIA.get()
        try:
            return delegated_identity(c, who_in, request_id, new_task=True)
        except Problem:
            return who_in
        finally:
            H.DELEGATION.set(lent)
            H.VIA.set(via)
            H.CLOSE_PROBE.reset(probe)

    def rule_prepare_task(store_, bot, replay):
        body = replay.get("body") or {}
        with store.read_transaction() as c:
            eff = preflight_actor(c, bot, body.get("request_id"))
            item = close_item(c, M.TaskFile.model_validate(body))
        verdict = task_creation_rule.preflight(
            store_,
            app.state.judge,
            eff,
            body.get("owner"),
            body.get("title"),
            body.get("body"),
            routed=bool(body.get("route")),
            assistant_bot=settings.assistant_bot,
        )
        close_read = prefetch_close(item)
        return org_rule_check.ReplayPreparation(verdict, close_read) if close_read else verdict

    @org_rule_check.replayer("task_create", prepare=rule_prepare_task)
    def rule_replay_task(c, bot, hold, replay, ingest, gate=None, close_read=None):
        if (replay.get("body") or {}).get("route"):
            raise Problem("route", ROUTED_HELD, 422)  # routed creates are never held; one from before is not sent
        held = dict(replay["body"])
        if "human" in held and held["human"] is None:
            # A hold stores the whole create, so a `human` left out is stored as null: it names nothing here.
            del held["human"]
        try:
            return task_create(
                c,
                bot,
                M.TaskFile.model_validate(held),
                ingest=ingest,
                rule=org_rule_check.decided(gate),
                close_read=close_read,
            )
        except task_creation_rule.StaleVerdict:
            raise Problem("rule_changed", "Task creation rules changed while sending; try again.", 409) from None

    def for_entity(c, who, ref):
        """The Contacts entity a task names (`entity`): its id as the caller sees it, a merged one's kept entity, or ""
        for none. One the caller cannot see is refused, as any Contacts write is."""
        if not ref:
            return ""
        from . import page_links
        from .entities import store as ES

        reader = page_links.entity_reader(c, auth, who)  # the effective reader, as page reads use
        if reader is None:
            raise Problem("not_found", "Entity not found", 404)
        return ES.target(c, reader, ref)

    def entity_for_create(c, who, body, item, close_read):
        ref = getattr(body, "entity", None)
        if ref or not item or item[0] != close_items.SOURCE:
            return for_entity(c, who, ref)
        from . import page_links

        reader = page_links.entity_reader(c, auth, who)
        return (close_items.entity(c, reader, item, close_read) or "") if reader else ""

    def task_update_one(c, caller, tid, body, rule=None):
        """`POST /api/v2/tasks/{tid}`: field edits only (H.task_update). Where the task is and who has it change by
        its own routes (task_moves_routes)."""
        # A person's request to Agent Ops can change a task they own or asked for, as that person.
        who = delegated_identity(c, caller, body.on_behalf_of) if body.on_behalf_of else caller
        task_id = auth.resolve_task(c, who, tid)
        row = auth.task(c, who, task_id, tags=False)
        if body.private is False and H.task_private(c, row) and (caller.role == "bot" or caller.task_actor):
            raise Problem(
                "privacy",
                "A person must act directly to make a private task company-visible",
                422 if who.role == "bot" else 403,
            )
        if who is not caller:
            H.event(
                c,
                caller.actor,
                "task.update_delegated",
                task_id,
                {"on_behalf_of": who.actor, "message_id": body.on_behalf_of},
            )
        # Low-risk metadata edits (including server-side labels_add/labels_remove deltas) skip seen_version checks while
        # still running full label/privacy/rule-gate checks; full-list labels, title, note, and stateful edits require
        # seen_version.
        from . import task_engine

        if not H.is_scalar_metadata_update(body.model_fields_set - {"version", "on_behalf_of"}):
            task_engine.check_version(c, who.actor, row, body.version)
        if body.due and (not (parsed := H.parse_ts(body.due)) or parsed.tzinfo is None):
            raise Problem("date", "due must be an ISO-8601 date/time with a timezone", 422)
        if body.goal_id and not G.goal(c, body.goal_id):
            raise Problem("not_found", "Unknown goal", 404)
        # The org rule check (backend/org_rule_check.py): held, the task stays as it is.
        rule_gate = (
            org_rule_check.apply(
                c,
                rule,
                rule_update_text(c, body, row),
                {"task": task_id, "body": body.model_dump(mode="json", by_alias=True)},
            )
            if rule
            else None
        )
        if rule_gate and rule_gate.get("held"):
            return org_rule_check.answer(rule_gate)
        allowance = 0
        if rule_gate and rule_gate.get("warn"):
            # The warning line goes on the change itself, where the recipient reads it.
            warned = rule_warned_fields(rule_gate, body, row, approved=exact_approval(c, who.actor))
            body, allowance = body.model_copy(update=warned), rule_summary_allowance(rule_gate, warned)
        fields = body.model_dump(exclude={"version", "on_behalf_of"})
        # The old `human` field, the `human` role until the upgrade floor passes: sent as "" or null, it takes it off.
        named = fields.pop("human", None)
        fields["human_role"] = (named or "") if "human" in body.model_fields_set else None
        entity = fields.pop("entity", None)
        fields["entity_id"] = None if entity is None else for_entity(c, who, entity)
        if "size" in body.model_fields_set and body.size is None:
            fields["clear_size"] = True
        actor = who.actor
        if (
            body.private is False
            and H.task_private(c, row)
            and body.model_fields_set <= {"private", "version"}
            and who is caller
            and not who.via
        ):
            # Browser chain access applies to this publication, without lending authority to edit other fields.
            actor = privacy.actor(who)
        after = H.task_update(
            c,
            actor,
            task_id,
            **fields,
            mover=mover(c, who) or None,
            public_allowance=allowance,
            seen_version=body.version,
        )
        warnings = after.get("warnings") if after else None
        return {
            "task": task_view(after, c, visible_sql=auth.task_sql(c, who), who=who),
            **({"warnings": warnings} if warnings else {}),
            **org_rule_check.answer(rule_gate),
        }

    @org_rule_check.replayer("task_update")
    def rule_replay_update(c, bot, hold, replay, ingest, gate=None):
        held = dict(replay["body"])
        if "human" in held and held["human"] is None:
            # Held before `human` was left out when not sent: every edit stored it as null, so null names nothing.
            del held["human"]
        body = M.TaskUpdate.model_validate(held)
        row = H.task_untagged(c, replay["task"])
        if row:
            # `send` refused it if the task changed since the hold (its version is the check's object), so this is
            # the version it was checked at; the route's guard ran there too, as the bot and its run.
            body = body.model_copy(update={"version": row["version"]})
        return task_update_one(c, bot, replay["task"], body, rule=org_rule_check.decided(gate))

    def handoff_preflight(caller, row, owner, note=None):
        """The Task Creation Rule (backend/task_creation_rule.py) for a bot handing its own task `row` to `owner`,
        outside the write: checked like a task the bot files for them, so a handoff is no way around it."""
        return task_creation_rule.handoff(
            store, app.state.judge, caller, row["id"], owner, note, assistant_bot=settings.assistant_bot
        )

    wire(
        app,
        cap_in=cap_in,
        close_item=close_item,
        held_item=_held_item,
        mover=mover,
        person_only=person_only,
        prefetch_close=prefetch_close,
        routed_preview=routed_preview,
        rule_create_text=rule_create_text,
        rule_prepare=rule_prepare,
        rule_public=rule_public,
        rule_target=rule_target,
        rule_update_check=rule_update_check,
        preflight_actor=preflight_actor,
        settings_admin=settings_admin,
        task_create=task_create,
        task_update_one=task_update_one,
        task_view=task_view,
        visual_view=visual_view,
    )
    api_routing.include(app, router)  # after the task list's routes (task_list_routes), as the reads and writes were

    task_bulk_routes.wire(app, mover=mover, task_filters=task_filters, task_idents=task_idents, task_view=task_view)
    api_routing.include(app, task_bulk_routes.router)

    api_routing.include(app, model_router)
    api_routing.include(app, task_pipelines_routes.router)
    api_routing.include(app, task_floor_routes.router)
    api_routing.include(app, preferences_routes.router)
    api_routing.include(app, release_schedule_routes.router)

    task_comments_routes.wire(
        app,
        comment_bot=comment_bot,
        comment_way_for=comment_way_for,
        mover=mover,
        rule_check=rule_check,
        rule_comment_audience=rule_comment_audience,
        send=send,
        task_place=task_place,
        visual_view=visual_view,
    )
    api_routing.include(app, task_comments_routes.router)

    task_followers_routes.wire(
        app,
        mover=mover,
        rule_check=rule_check,
        rule_task_audience=rule_task_audience,
        task_place=task_place,
        visual_view=visual_view,
    )
    api_routing.include(app, task_followers_routes.router)

    api_routing.include(app, delete_router)  # after the followers' routes (task_followers_routes)

    return cap_before_preflight, create_task, handoff_preflight, saved_retry, task_create


# The task reads and writes `core` adds after the task list's routes: GET and POST /api/v2/tasks/{tid}, its execution,
# POST /api/v2/tasks and its dry run.
router = api_routing.router()


def _first_task_hint(c, settings, task):
    """The missing connection for a queued owner's ordinary task. This is display only. The claim
    still decides when the agent can run and what it can use."""
    from . import openrouter_key, providers, shared_bots, task_models, task_run_models

    turn = task.get("turn") or {}
    owner = task.get("owner_id")
    if (
        not H.is_bot(owner)
        or turn.get("who") != owner
        or turn.get("state") != "bot"
        or turn.get("href")
        or task.get("pipeline_id") not in (None, H.GENERAL_PIPELINE)
    ):
        return
    bot = H.actor_id(owner)
    config = shared_bots.follow(c, bot, BS.read(c, bot) or {})
    if task_models.stored(config) or task_run_models.of(c, task["id"]):
        return  # An explicit task model can run even if the agent's usual model can't.
    company = providers.load(c, settings)
    runtime, model = providers.bot_choice(c, settings, config, company)
    if not runtime and providers.never_gateway(company) and not providers.own_providers(company):
        task["turn"] = {**turn, "line": "Connect your AI", "href": "#/settings/providers"}
    elif (
        runtime == "pi"
        and not providers.gateway_model(model)
        and openrouter_key.connected(c, settings.assistant_bot)
        and not openrouter_key.connected(c, bot)
    ):
        task["turn"] = {**turn, "line": "Check OpenRouter access", "href": "#/library/tools"}


@router.get(
    "/api/v2/tasks/{tid}",
    **api_v2(
        "Tasks",
        "getTask",
        "A task with its history, comments and messages: where it is (pipeline, stage), whose turn it is, what it takes to leave its stage (to_leave, each requirement with what the reader may do), the next stage and the tasks it filed",
        TaskDetail,
    ),
)
def task(request: Request, tid: str, deps: Injected, view: Literal["detail"] | None = None):
    """`view=detail`: the task page's read. It leaves out what that page reads elsewhere (its comments and messages
    come from the thread's timeline, its run from /execution) or never shows (its runs, who a comment reaches, what it
    waits for, the words of each past note), so a click on a task reads the task alone; the answer's shape is the
    same, those fields empty."""
    from .github import refresh_task_prs

    auth, settings, store = deps.auth, deps.settings, deps.store
    s = services(request)

    # One snapshot finds the task, checks the reader and reads it. The PR refresh runs apart and this answer serves
    # the stored PR state either way, so it is scheduled once the reader is known to read the task.
    with store.read_transaction() as c:
        tid = auth.resolve_task(c, request.state.identity, tid)
        row = auth.task(c, request.state.identity, tid)
        refresh_task_prs(request.app.state.github_app, tid)
        # A bot task now lives in the bot's chat room. Only this task's messages
        # come back here; the rest of that room stays on Chat.
        who = request.state.identity
        # Each related task is read under the reader's own rule: reading this one grants no other.
        related_sql = auth.task_sql(c, who)
        has_children = TR.has_children(c, tid)
        child_rows = (
            H._rows(
                c.execute(
                    # A check sub-task's role (backend/check_models.py): the task page shows a second review's state.
                    "SELECT id,title,status,owner_id,"
                    "(SELECT role FROM task_check_models m WHERE m.task_id=tasks.id) AS role FROM tasks WHERE id IN ("
                    + TR.CHILD_IDS
                    + ") AND ("
                    + related_sql
                    + ") ORDER BY (rank IS NULL), rank, created_at",
                    (tid,),
                )
            )
            if has_children
            else []
        )
        child_refs = H.ticket_refs(c, [t["id"] for t in child_rows])
        children = [
            {
                "id": t["id"],
                "title": t["title"],
                "status": t["status"],
                "owner_id": t["owner_id"],
                **child_refs[t["id"]],
                **({"role": t["role"]} if t["role"] else {}),
            }
            for t in child_rows
        ]
        from .chat_goals import may_direct
        from .task_reads import refuse_comment
        from .task_calls import can_work
        from .views import task_wait

        try:
            refuse_comment(c, auth, who, row)  # comment_rights, on the row auth.task already gave this reader
            can_comment = True
        except Problem:
            can_comment = False
        from . import task_reads

        history = task_reads.readable_history(c, auth, who, H.task_history(c, tid, provenance=True), related_sql)
        history = task_reads.move_facts(c, history)
        lines = SRC.lookup(c, SRC.actors_of(history))
        slim = view == "detail"
        for event in history:
            event["source"] = SRC.source_of(lines, event)  # reads `data`, which the answer leaves out
            event.pop("data", None)
            if slim and event.get("field") == "note":
                event["old"] = event["new"] = None
        # An ask's words come from the pages it showed (body_sources): a reader who may not open one reads none.
        from .files import readable_page_refs

        history = readable_page_refs(c, auth, auth.run_viewer(c, who), history)
        for event in history:
            if isinstance(event, dict):
                event.pop("body_sources", None)
        cid = row["conversation_id"]
        # Whether the task's chat is its own thread (a task filed in its owner's main chat is not): the page opens
        # its timeline on this without reading the thread first.
        own_thread = bool(cid) and ((H.conversation(c, cid) or {}).get("task_id") == tid)
        # Its comments and its timeline are both read from that thread's messages, so they are read once for the two.
        room = None
        if own_thread and view != "detail":
            privacy.snapshot(c)
            stored = c.execute("SELECT rowid,* FROM messages WHERE conversation_id=? ORDER BY rowid DESC", (cid,))
            room = [dict(message) for message in stored]
        parts = {"total": len(child_rows), "done": sum(t["status"] in ("done", "closed") for t in child_rows)}
        shown_task = s.task_view(row, c, visible_sql=related_sql, who=who, parts=parts, has_children=has_children)
        if slim and shown_task.get("status_line") == "up_next" and who.is_person_self() and auth.bot_admin(who):
            _first_task_hint(c, settings, shown_task)
        # The parent ticket, when there is one the reader's rule lists. Its title is given only when the reader may read
        # it: auth.task, which also audits a read up the org chart, refuses the rest, and then the parent is null.
        parent = None
        if parent_id := shown_task["parent_id"]:
            try:
                parent_row = auth.task(c, who, parent_id, tags=False)
            except Problem:
                parent_row = None
            if parent_row:
                parent = {"id": parent_id, "title": parent_row["title"], **H.ticket_refs(c, [parent_id])[parent_id]}
        can_move = s.mover(c, who)
        return {
            "task": {
                **shown_task,
                # Task comments have no followers; kept empty for older clients. `notify_done` holds the caller's opt-in.
                "followers": [],
                "notify_done": H.task_private_readable(c, who.actor, row)
                and task_followers.is_notify_done(c, tid, who.actor),
                # Its documents, newest change first, with approval marks from this snapshot.
                "documents": task_documents.listing(c, request.app.state.files, who, tid),
                # Its label, as hubdb.ticket_refs says it ("O561"), from the row already read.
                "label": f"{row['prefix']}{row['number']}"
                if row.get("prefix") and row.get("number") is not None
                else None,
            },
            "events": history,
            "can_comment": can_comment,
            # Whether this reader may message an agent's session on it (`to` on POST .../comments; may_direct).
            "can_direct": can_comment and (who.role == "bot" or may_direct(c, who, row)),
            "children": children,
            "parent": parent,
            # The task page reads as its session's chat: each bot reply carries the run behind it (`run`,
            # the steps one click away) and `execution` is the run it follows while it works: the owner's,
            # or the one for a person's message, whichever bot that went to. `comment_to` is who the reader's
            # next comment reaches, so the composer says before sending when no bot will hear it.
            "comments": []
            if slim
            else s.visual_view(
                c,
                who,
                turn_work.annotate(
                    c, auth, who, H.task_comments(c, tid, actor=privacy.actor(who), room=room), filtered=True
                ),
            ),
            "execution": None if slim else task_execution(c, auth, settings, who, row),
            # Each agent on the task with its own session view (one row per agent, `session=` on the timeline).
            "sessions": task_sessions(c, auth, who, row),
            "comment_to": comment_to(c, who, row) if can_comment and not slim else None,
            "comment_delivery": delivery_choices(c, auth, who, row) if can_comment and not slim else None,
            "own_thread": own_thread,
            "mover": can_move,
            # Whether this reader may close it now: the check a close itself makes (task_calls.can_work), so the
            # approval card offers Close to whoever the server would let close it, a pipeline's manager included.
            "can_close": row["status"] == "open" and can_work(c, who.actor, row, can_move or None),
            "waiting_for": None if slim else task_wait(c, tid, settings),
            "runs": [] if slim else task_runs(c, who, tid),
            # The model a bot's check subtask runs on (backend/check_models.py), or null.
            "check_model": H.check_model(c, tid),
            # The task's own model (backend/task_run_models.py), or null when its runs use the bot's task model.
            "run_model": task_run_models.of(c, tid),
            # Whether this reader may set that model: the answer POST /v2/tasks/{id}/model gives, so the task
            # page offers its form to whoever the server would accept. A person's task has no model to set.
            "can_set_run_model": H.is_bot(row["owner_id"])
            and task_run_models.may_set(c, auth, who, H.actor_id(row["owner_id"])),
            # The agent Tico stopped that this task is the Needs-you item for, when the reader may release it
            # (backend/bot_stops.py): the page puts its Release in place. Null on every other task.
            "stopped_agent": bot_stops.stopped_on(c, auth, s.settings_admin, who, tid),
            **(
                {"messages": [], "has_more": False, "next_before": None}
                if slim
                else privacy.page(c, who, cid, task_id=tid, auth=auth, room=room)
            ),
        }


@router.get("/api/v2/tasks/{tid}/execution")
def task_execution_read(request: Request, tid: str, deps: Injected, agent: str | None = None):
    """The run the task's page follows (`execution` of GET /api/v2/tasks/{tid}, the same value), alone: the page
    reads it as the run's steps come in, without reading the whole task each time. `agent`: that agent's run on
    the task instead, which its session view follows."""
    auth = deps.auth
    who = request.state.identity
    with deps.store.read_transaction() as c:
        row = auth.task(c, who, auth.resolve_task(c, who, tid), tags=False)
        if not agent:
            return {"execution": task_execution(c, auth, deps.settings, who, row)}
        bot = H.resolve_actor(c, agent)
        if not H.is_bot(bot) or teammate_access.Known(c, who, auth).unseen_of([bot]):
            return {"execution": None}
        return {"execution": task_execution(c, auth, deps.settings, who, row, bot)}


# One row per agent on a task: the holder when an agent, every agent with a stamped message on its thread, every
# agent woken there by an @mention or a reply (its deliveries, on messages not deleted), every agent with a run on
# the task or a job waiting on its thread. `last_seq` is the newest message its session view shows
# (threads.session_sql: stamped for it, or an @mention of it), NULL when it shows none yet. Each part reads by index
# (messages_session_agent covers the first; message_deliveries_thread and attempts_task). The waiting jobs come
# from the queue while it is short (jobs_queued), and else from the thread's messages, each one's job by its message
# (views.queue_is_long); CROSS JOIN, INDEXED BY and `+` hold each order.
_SESSIONS_SQL = (
    "SELECT agent, MAX(seq), MIN(n) FROM ("
    "SELECT session_agent_id AS agent, MAX(seq) AS seq, 1 AS n FROM messages WHERE conversation_id=? "
    "AND session_agent_id IS NOT NULL AND deleted_at IS NULL GROUP BY session_agent_id "
    "UNION ALL SELECT d.recipient, MAX(CASE WHEN d.reason='mention' THEN m.seq END), 1 FROM message_deliveries d "
    "JOIN messages m ON m.id=d.message_id WHERE d.thread_id=? AND d.recipient LIKE 'bot:%' "
    "AND d.reason IN ('mention','reply') AND m.deleted_at IS NULL GROUP BY d.recipient "
    "UNION ALL SELECT DISTINCT 'bot:'||bot_id, NULL, 1 FROM attempts WHERE task_id=? "
    "UNION ALL SELECT DISTINCT 'bot:'||j.bot_id, NULL, 1 FROM {waiting} AND m.conversation_id=? "
    "UNION ALL SELECT ?, NULL, 0 WHERE ? LIKE 'bot:%'"
    ") GROUP BY agent ORDER BY MIN(n), MAX(seq) DESC, agent"
)
SESSIONS_SQL = _SESSIONS_SQL.format(
    waiting="jobs j INDEXED BY jobs_queued CROSS JOIN messages m ON m.id=j.message_id WHERE j.state='queued'"
)
SESSIONS_LONG_QUEUE_SQL = _SESSIONS_SQL.format(
    waiting="messages m CROSS JOIN jobs j ON j.message_id=m.id WHERE +j.state='queued'"
)


def task_sessions(c, auth, who, row):
    """[{agent, last_seq}] the agents on the task with a session view (`SESSIONS_SQL`), the holder first, only those
    the reader may be told of (teammate_access). Empty for a task with no thread of its own."""
    cid = task_followers.thread_id(c, row)
    if not cid:
        return []
    owner = row["owner_id"] or ""
    sql = SESSIONS_LONG_QUEUE_SQL if views.queue_is_long(c) else SESSIONS_SQL
    found = [(r[0], r[1]) for r in c.execute(sql, (cid, cid, row["id"], cid, owner, owner))]
    unseen = teammate_access.Known(c, who, auth).unseen_of([a for a, _ in found])
    return [{"agent": a, "last_seq": seq} for a, seq in found if a not in unseen]


def task_execution(c, auth, settings, who, row, agent=None):
    """The run the task's page follows in its own room, as a conversation snapshot shows it, or None: the owning
    bot's newest run, or a newer one for a message a person sent there, whichever bot it was routed to (the bot
    that asked a person's task, say). Another bot's run for a bot's comment is not it. A task still in a chat
    room (filed into a chat before task rooms) shows none: that room's runs are the chat's, and reading the task
    does not let one read the chat."""
    cid, owner = row["conversation_id"], str(row["owner_id"] or "")
    room = H.conversation(c, cid) if cid else None
    if not room or room.get("task_id") != row["id"]:
        return None
    from .views import conversation_execution

    bot = agent or (owner if H.is_bot(owner) else None)
    # One agent's session follows that agent's runs only; the task's own view also follows a person's message.
    return conversation_execution(
        c, cid, who, settings, bot=bot.removeprefix("bot:") if bot else None, auth=auth, people=not agent
    )


def comment_bot(c, row):
    """The bot holding the task, which a goal (`delivery="goal"`) is set for and whose harness the composer's
    choices describe. A plain comment wakes nobody (threads.plan), so this is never who a comment reaches. None
    when a person or nobody holds it, or its bot may not read it."""
    owner = row["owner_id"]
    return owner if H.is_bot(owner) and H.task_private_readable(c, owner, row) else None


def comment_way_for(c, who, row):
    """The way a reader's comment with none named goes: Steer (D13) for whoever may direct the task's bots
    (chat_goals.may_direct), else Defer never, so a reader never spends a bot's turns on a task that isn't
    theirs."""
    from .chat_goals import may_direct

    return ("steer", None) if who.role == "bot" or may_direct(c, who, row) else ("defer", delivery.NEVER)


def comment_to(c, who, row):
    """Who a plain comment from this reader wakes: nobody, as a task's comments are a log (threads.plan); an
    @mention or a Reply reaches whom it names. Kept in its old shape for older clients. None for a bot reader."""
    if who.role == "bot":
        return None
    return {"bot": None, "wakes": False, "mention": []}


def delivery_choices(c, auth, who, row):
    """How this reader's comment can reach the task's bots (docs/tasks.md, backend/delivery.py): `default`, the way
    a comment with none named goes (steer or defer; null when no bot follows the task) and `default_for`, a default
    defer's deadline (never); `steer` and `queue`, whether the reader may wake them (chat_goals.may_direct;
    anyone may defer); `steers`, whether the first bot's harness writes a steer into its running turn; `goal`,
    whether the reader may set the task session's goal (chat_goals.own_room and chat_goals.may_set). None for a
    bot reader."""
    if who.role == "bot":
        return None
    bot = comment_bot(c, row)
    if not bot:
        return {
            "default": None,
            "default_for": None,
            "steer": False,
            "queue": False,
            "steers": False,
            "goal": False,
        }
    way, defer_for = comment_way_for(c, who, row)
    config = read_cache.one(c, BS.ONE_SQL, (H.actor_id(bot),))
    config = json.loads(config[0] or "{}") if config else {}
    from .harnesses import steers
    from .chat_goals import may_direct, may_set, own_room

    directs = may_direct(c, who, row)
    return {
        "default": way,
        "default_for": defer_for if way == "defer" else None,
        "steer": directs,
        "queue": directs,
        "steers": steers(config, config.get("runtime")),
        "goal": own_room(c, row) and may_set(c, auth, who, row["conversation_id"]),
    }


def task_runs(c, who, tid, limit=200):
    """The runs that worked this task, each with the model that actually ran it (`ran_on`). A review that
    weighs who built what reads this, never the bot's configured model: a fallback turn ran elsewhere."""
    from .usage_records import ran_on

    actor = privacy.actor(who)
    rows = H._rows(
        c.execute(
            "SELECT id,bot_id AS bot,created_at AS started_at,settled_at AS finished_at,exit "
            "FROM attempts WHERE task_id=? AND (job_id IS NULL OR trigger IS NOT NULL) "
            "ORDER BY created_at DESC LIMIT ?",
            (tid, limit),
        )
    )
    privacy.prime_attempts(c, [r["id"] for r in rows])
    rows = [r for r in rows if privacy.attempt_readable(c, actor, r["id"])]
    made = ran_on(c, [r["id"] for r in rows])
    return [
        {
            "run": r["id"],
            "bot": r["bot"],
            "started_at": r["started_at"],
            "finished_at": r["finished_at"],
            "outcome": r["exit"],
            "ran_on": made[r["id"]],
        }
        for r in rows
    ]


@router.post(
    "/api/v2/tasks", **api_v2("Tasks", "createTask", "Create a task", TaskResult, responses={"422": ASK_REFUSED})
)
def create_task(request: Request, body: M.TaskFile):
    deps = deps_of(request)  # also called as itself, create_task(request, body), by the routes that file a task
    s = services(request)
    store = deps.store
    who = request.state.identity
    if who.via == "botops" and who.role == "bot" and H.is_bot(who.task_actor) and who.task_actor != who.actor:
        # Agent Ops filing for a bot that asked it: a bot's request lends nothing, so Agent Ops files the task as itself,
        # with its own rights, and is its requester (who filed it).
        who = Identity(who.task_actor, "bot", runner_id=who.runner_id, attempt_id=who.attempt_id, agent=who.agent)
        request.state.identity = who
    # A create carrying a person's request reads the item as that person, at the write: its cap is checked as ever.
    # A routed create's person is picked first (a saved retry's answer comes back without one), so the cap, reach
    # and the org rule check below are for them.
    # Everything read before a model or Close is asked is one snapshot, given back before the asking: a judge can take
    # seconds, and a connection held meanwhile is one no other request has.
    key = request.headers.get("idempotency-key")
    text = s.rule_create_text(body)
    assistant_bot = deps.settings.assistant_bot
    saved = False
    eff_who, routed_to = who, None

    def rule_ready(c, person):
        """The cap, reach and the org rule check's reads for a create that goes to `person`, else to its owner."""
        owner = person or body.owner
        if saved:
            return lambda: None
        s.cap_in(c, who, owner, body.parent, body.primary_link, body.request_id)

        def target_audience(c):
            from .shared_bots import route

            resolved = s.rule_target(c, eff_who, owner)
            routed_target = route(c, eff_who.actor, resolved) if resolved else resolved
            return [
                routed_target,
                *(org_rule_check.company(c) if s.rule_public(body) else []),
            ]

        return s.rule_prepare(
            c,
            who,
            "task_create",
            text,
            target_audience,
            track_route=bool(org_rule_check.author_of(who, assistant_bot) and text),
        )

    def ruled(ask):
        with flight.part("rule_check"):
            result = ask()
        if body.route and org_rule_check.holds(result):
            raise Problem("route", ROUTED_HELD, 422)
        return result

    def item_of(c):
        # A routed preview also checks whether the task can be routed at all, including its privacy.
        return s.close_item(c, body) if not body.route or routed_to else None

    def lookup_close(item):
        nonlocal routed_to
        read = s.prefetch_close(item)
        if body.route and read and read.fields:
            with store.read_transaction() as c:
                person = s.routed_preview(c, who, body, read)
            if person and person != routed_to:
                routed_to = person
        return read

    def judged_filing(actor, owner):
        with flight.part("task_creation_rule"):
            return task_creation_rule.preflight(
                store,
                request.app.state.judge,
                actor,
                owner,
                body.title,
                body.body,
                routed=bool(body.route),
                assistant_bot=assistant_bot,
            )

    # A write the rule check holds, a saved retry, or a create whose item a task already holds (nothing is filed)
    # skips the Task Creation Rule's call.
    held, item, ask_rules, ask_filing = False, None, None, None
    with store.read_transaction() as c:
        saved = store.saved(c, who, request.url.path, key)
        if not saved:
            eff_who = s.preflight_actor(c, who, body.request_id)
            routed_to = s.routed_preview(c, who, body)
        if not body.route:
            ask_rules = rule_ready(c, None)
        if body.primary_link:
            held = s.held_item(c, who, body.primary_link) is not None
        if not saved and not held:
            item = item_of(c)
            if not body.route:
                ask_filing = task_creation_rule.prepare(
                    c,
                    store,
                    request.app.state.judge,
                    eff_who,
                    body.owner,
                    body.title,
                    body.body,
                    assistant_bot=assistant_bot,
                )
        if body.route and not item:
            ask_rules = rule_ready(c, routed_to)  # else once Close has said who it goes to
    rc = None if body.route else ruled(ask_rules)
    close_read = None if org_rule_check.holds(rc) else lookup_close(item)
    if body.route:
        if ask_rules is None:
            with store.read_transaction() as c:
                ask_rules = rule_ready(c, routed_to)
        rc = ruled(ask_rules)
    verdict = None
    if ask_filing and not org_rule_check.holds(rc):
        with flight.part("task_creation_rule"):
            verdict = ask_filing()
    # The hash leaves both out when absent (M.TaskFile.model_dump), as before they existed; a create saved while
    # only `primary_link` existed hashed it as null.
    plain = body.primary_link is None and body.primary_status is None
    legacy = {**body.model_dump(), "primary_link": None} if plain else None

    def attempt(current_verdict, judged):
        return deps.mutate(
            request,
            body,
            lambda c: s.task_create(
                c,
                request.state.identity,
                body,
                ingest=current_verdict,
                rule=rc,
                judged=judged,
                routed_to=routed_to,
                close_read=close_read,
            ),
            receipt=handoff_receipt(request.state.identity),
            retry_body=lambda _c, _result: legacy,
        )

    judged_flag = not held or org_rule_check.holds(rc)
    stale_retries = 0
    moved_retries = 0
    while True:
        try:
            return attempt(verdict, judged_flag)  # a held create is never judged
        except ClaimGone:  # the task holding the item went before the write: judge the filing, then file it
            with store.read_transaction() as c:
                eff_who = s.preflight_actor(c, request.state.identity, body.request_id)
                if body.route:
                    routed_to = s.routed_preview(c, who, body)
                item = item_of(c)
            close_read = lookup_close(item)
            if body.route:
                with store.read_transaction() as c:
                    ask_rules = rule_ready(c, routed_to)
                rc = ruled(ask_rules)
            verdict = judged_filing(eff_who, body.owner)
            judged_flag = True
        except CompanyRuleMoved:
            if moved_retries >= 1:
                raise Problem("rule_changed", "Company rules changed while filing; try again.", 409) from None
            moved_retries += 1
            with store.read_transaction() as c:
                eff_who = s.preflight_actor(c, request.state.identity, body.request_id)
                ask_rules = rule_ready(c, routed_to if body.route else None)
            rc = ruled(ask_rules)
            if org_rule_check.holds(rc):
                verdict = None
        except task_creation_rule.StaleVerdict as stale:
            if stale_retries >= 1:
                raise Problem("rule_changed", "Task creation rules changed while filing; try again.", 409) from None
            stale_retries += 1
            verdict = judged_filing(stale.who, stale.owner)


def handoff_receipt(who):
    """Who reads back a task the person's own Assistant turn filed (privacy.as_the_person): the person, when it is
    private, first time and on a retry; the turn's own identity is still the one validated under the write lock."""
    person = privacy.as_the_person(who)
    return (lambda made: person if (made.get("task") or {}).get("private") else None) if person else None


@router.post("/api/v2/tasks/dry-run", **api_v2("Tasks", "checkTask", "The checks a create would fail; writes nothing"))
def task_dry_run(request: Request, body: M.TaskFile, deps: Injected):
    """The checks a create would fail, nothing written and no refusal counted."""
    from .mcp import task_dry_run as check

    who = request.state.identity
    deps.auth.domain(who)
    with deps.store.read() as c:
        return check(c, deps.auth, who, body)


@router.post(
    "/api/v2/tasks/{tid}",
    **api_v2(
        "Tasks",
        "updateTask",
        "Edit a task's fields (title, due, labels, privacy, goal, note); a task has no description. A bot sends the version it was shown (409 task_changed otherwise); a person may leave it out. Where it is and who has it change by done, move and owner",
        TaskResult,
        responses={"422": ASK_REFUSED},
    ),
)
def update_task(request: Request, tid: str, body: M.TaskUpdate, deps: Injected):
    s = services(request)
    caller = request.state.identity
    rc = s.rule_update_check(caller, tid, body)
    return deps.mutate(request, body, lambda c: s.task_update_one(c, caller, tid, body, rule=rc))


# POST /api/v2/tasks/{tid}/delete, the last route `core` adds.
delete_router = api_routing.router()


@delete_router.post(
    "/api/v2/tasks/{tid}/delete",
    **api_v2(
        "Tasks",
        "deleteTask",
        "Delete a task made by mistake, with its conversation, to the trash: its human requester or a mover, signed in as themselves, whatever bots did on it: that work stays in place, hidden until a restore",
        TaskDeleted,
    ),
)
def task_delete(request: Request, tid: str, body: M.Empty, deps: Injected):
    """A person deletes a task: its human requester, or anyone who may move any task. Bots and
    delegated sessions close instead. Closing reads as finished work, so a person can always delete,
    whatever bots did on the task: that work stays in place, unreadable while the task is gone
    (task_delete.delete_tasks keep_work). The task goes to the trash, from which it can be restored."""
    who = request.state.identity
    s = services(request)
    s.person_only(who, "deletes a task; close it instead")

    def work(c):
        from .task_delete import delete_tasks

        task_id = deps.auth.resolve_task(c, who, tid)
        row = deps.auth.task(c, who, task_id, tags=False)
        if row["requester_id"] != who.actor and not s.mover(c, who):
            raise Problem("forbidden", "Only the task's requester, or someone who may move any task, deletes it", 403)
        report = delete_tasks(c, [task_id], apply=True, actor=who.actor, keep_work=True)
        if not report["applied"]:
            reasons = ", ".join(sorted(report["refused"])) or "unknown task"
            raise Problem("has_work", "This task carries work (" + reasons + "); close it instead", 409)
        return {"deleted": task_id}

    return deps.mutate(request, body, work)
