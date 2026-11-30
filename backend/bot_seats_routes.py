"""Bot creation, onboarding and seat routes."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from . import api_routing
from . import person_asks
from . import rooms
from .store import Problem

from .store import H
from . import models as M
from fastapi import Request
from . import gateway_connection
from . import lifecycle
from . import recruiting
from . import views
from .api_contract import api_v2
from .deps import Deps, Injected

if TYPE_CHECKING:
    from .credentials import Vault
    from .onboarding import Onboarding
    from .settings_admin import SettingsAdmin


@dataclass(frozen=True)
class Services:
    delegated_identity: Callable[..., Any]
    settings_admin: SettingsAdmin


def wire(app: Any, *, delegated_identity: Callable[..., Any], settings_admin: SettingsAdmin) -> None:
    app.state.bot_seats_routes_services = Services(delegated_identity=delegated_identity, settings_admin=settings_admin)


def services(request: Request) -> Services:
    return request.app.state.bot_seats_routes_services


def _report_mutate(deps: Deps, request, body, work):
    """`mutate` for a change to a manager bot's report: a refusal over the week's limit still files its Needs you ask
    for the person above, which the refusal's rollback would take with it (settings_admin._report_cap)."""
    mutate = deps.mutate
    store = deps.store
    try:
        return mutate(request, body, work)
    except Problem as exc:
        ask = getattr(exc, "ask", None)
        if exc.code == "report_cap" and ask:
            store.write(
                request.state.identity,
                # Its question to the person above (person_asks), so the ask is in their Needs you.
                lambda c: person_asks.task_for(
                    c,
                    ask["actor"],
                    ask["title"],
                    ask["body"],
                    ask["person"],
                    question=ask["question"],
                    why="I'm at this week's limit for report changes, so the person above me decides.",
                    bot=ask["actor"],
                    asker=ask["actor"],  # the manager bot that asked, in its own words
                    lint=True,
                ),
            )
        raise


router = api_routing.router()


@router.post("/api/v2/bots")
def create_bot(request: Request, body: M.BotDefinitionCreate, deps: Injected):
    settings_admin = services(request).settings_admin
    onboarding: Onboarding = request.app.state.onboarding
    who = request.state.identity

    def work(c):
        if who.role == "bot" and who.via == "botops":
            return settings_admin.create_report(c, who, body)  # a manager bot's report, asked of Agent Ops
        created = settings_admin.create_bot(c, who, body)
        if body.template:
            # Adding from the catalog after onboarding is the same handoff to Agent Ops.
            created.update(
                onboarding.attach_template(
                    c,
                    who,
                    H.resolve_bot(c, created["slug"])["id"],
                    body.template,
                    body.instructions,
                )
            )
        return created

    return _report_mutate(deps, request, body, work)


@router.post(
    "/api/v2/bots/{bot}/onboarded",
    **api_v2(
        "Bots",
        "markBotOnboarded",
        "Mark onboarding complete, by a person above the bot on the org chart (its manager, their managers or the owner; 403 for anyone else): its `stage` goes from onboarding to active (`onboarding_state` `needs_setup` to `onboarded`) and its automations start. The bot's own call is its \"I'm ready\" with a `summary` and leaves it onboarding. Repeating it changes nothing; 409 bot_limit for a member's bot over their limit",
        "BotOnboarded",
    ),
)
def bot_onboarded(request: Request, bot: str, body: M.OnboardingComplete, deps: Injected):
    """Mark onboarding complete: a person above the bot on the org chart makes it Active (backend/lifecycle.py).
    The bot's own call (`tico bot ready`) is its "I'm ready", with `summary` saying what it learned, and leaves it
    Onboarding. Repeating either changes nothing more."""
    mutate = deps.mutate
    onboarding: Onboarding = request.app.state.onboarding
    who = request.state.identity
    return mutate(
        request,
        body,
        lambda c: onboarding.onboarded(c, who, (H.resolve_bot(c, bot) or {}).get("id", bot), summary=body.summary),
    )


@router.get(
    "/api/v2/seats",
    **api_v2(
        "Team chart",
        "listSeats",
        "The Recruiting seats: roles on the chart with a job description and reporting line, and no bot. A seat holds no work: a task for it is refused and its role's work stays with its manager",
        "SeatList",
    ),
)
def seat_list(request: Request, deps: Injected):
    """The Recruiting seats: roles on the org chart with a job description and reporting line, and no bot yet."""
    store = deps.store
    auth = deps.auth
    settings = deps.settings
    who = request.state.identity
    auth.domain(who)
    with store.read() as c:
        parents = views.seat_parents(c, settings, auth, who)
        return {"seats": [{**seat, "org_parent": parents.get(seat["id"], "")} for seat in lifecycle.seats(c)]}


@router.get(
    "/api/v2/org-models",
    **api_v2(
        "Team chart",
        "listOrgModels",
        "Published Tico starter org charts used for re-org recommendations; contains no customer org data",
        "OrgModels",
    ),
)
def org_models(request: Request, deps: Injected):
    """Published Tico starter org charts, the only chart models the Strategy Owner uses for re-org recommendations."""
    auth = deps.auth
    from . import org_models as published_models

    auth.domain(request.state.identity)
    return {"models": published_models.published()}


@router.post(
    "/api/v2/seats",
    **api_v2(
        "Team chart",
        "createSeat",
        "Add a Recruiting seat: the owner anywhere, a person under themselves or someone below them",
        "Seat",
    ),
)
def seat_create(request: Request, body: M.SeatCreate, deps: Injected):
    """Add a Recruiting seat: the owner anywhere, a person under themselves or someone below them."""
    auth = deps.auth
    mutate = deps.mutate
    who = request.state.identity
    auth.domain(who)
    return mutate(
        request,
        body,
        lambda c: lifecycle.create_seat(auth, c, who, body.title, body.description, body.reports_to, body.team),
    )


@router.post(
    "/api/v2/seats/batch",
    **api_v2(
        "Team chart",
        "createSeats",
        "Add a group of Recruiting seats in one transaction; the owner anywhere, others only under themselves or below",
        "SeatBatch",
    ),
)
def seat_batch_create(request: Request, body: M.SeatBatchCreate, deps: Injected):
    """Add one confirmed group of Recruiting seats; the owner may place them anywhere, others only in their chain."""
    auth = deps.auth
    mutate = deps.mutate
    who = request.state.identity
    auth.domain(who)
    return mutate(request, body, lambda c: lifecycle.create_seats(auth, c, who, body.seats))


def _recover_seat(store, seat_id):
    """A cloud agent request a dead process left in flight on this seat is recovered in its own transaction first, so
    the action below goes ahead and a refusal of it cannot roll the recovery back (backend/cloud_agents.py)."""
    from . import cloud_agents

    cloud_agents.recover(store, seat_id)


@router.patch(
    "/api/v2/seats/{seat_id}",
    **api_v2(
        "Team chart",
        "updateSeat",
        "Change a seat's title, job description, reporting line or group (a person it reports up to, or the owner)",
        "Seat",
    ),
)
def seat_update(request: Request, seat_id: str, body: M.SeatUpdate, deps: Injected):
    store = deps.store
    auth = deps.auth
    mutate = deps.mutate
    who = request.state.identity
    auth.domain(who)
    _recover_seat(store, seat_id)
    return mutate(
        request, body, lambda c: lifecycle.update_seat(auth, c, who, seat_id, body.model_dump(exclude_unset=True))
    )


@router.post(
    "/api/v2/seats/draft",
    **api_v2(
        "Team chart",
        "draftSeat",
        "A job description for a job not posted yet, from its title: composed from the template catalog at once, or with `redraft` rewritten once by the model when the server has a key. Stores nothing",
        "SeatDrafted",
    ),
)
def seat_draft(request: Request, body: M.SeatDraft, deps: Injected):
    """A job description for a job not posted yet, from its title: composed from the template catalog at once, or
    written by the model when no catalog card is the job, or with `redraft` rewritten once by the model. The model
    is Gemini when the server has a key, else the Tico AI Gateway with the company's gateway key
    (backend/recruiting.py). Stores nothing."""
    store = deps.store
    auth = deps.auth
    settings = deps.settings
    onboarding: Onboarding = request.app.state.onboarding
    who = request.state.identity
    auth.domain(who)
    recruiting.may_draft(who)
    boss = ""
    if body.redraft and body.reports_to:
        with store.read() as c:
            boss = recruiting.boss_name(auth, c, who, body.reports_to)

    vault: Vault = request.app.state.vault

    def gateway():
        # Read only when the model is asked, inside its time bound: a catalog draft never waits on the vault.
        with store.read() as c:
            return gateway_connection.target(c, vault, settings)[:2]

    return recruiting.draft(onboarding, body.title, body.team, boss, body.redraft, gateway=gateway)


@router.get(
    "/api/v2/seats/{seat_id}",
    **api_v2(
        "Team chart",
        "getSeat",
        "One seat, with whose words its job description is and whether the caller may edit it",
        "SeatDetail",
    ),
)
def seat_show(request: Request, seat_id: str, deps: Injected):
    """One Recruiting seat, with whether the caller may edit it (backend/recruiting.py)."""
    store = deps.store
    auth = deps.auth
    who = request.state.identity
    auth.domain(who)
    with store.read() as c:
        return recruiting.show(auth, c, who, seat_id)


@router.post(
    "/api/v2/seats/{seat_id}/recruit",
    **api_v2(
        "Team chart",
        "recruitSeat",
        "Up to eight Tico templates for the seat at once, best fit first, each with one line, what it needs, how well it matches and a suggested model, and the models one may choose instead. Local: nothing leaves the server",
        "SeatCandidates",
    ),
)
def seat_recruit(request: Request, seat_id: str, body: M.Empty, deps: Injected):
    """Recruit: up to eight Tico templates for the seat at once, best fit first, each with one line, what it needs,
    how well it matches and a suggested model. Local: nothing leaves this server."""
    store = deps.store
    auth = deps.auth
    onboarding: Onboarding = request.app.state.onboarding
    who = request.state.identity
    auth.domain(who)
    with store.read() as c:
        return recruiting.candidates(auth, onboarding, c, who, seat_id)


@router.post(
    "/api/v2/seats/{seat_id}/hire",
    **api_v2(
        "Team chart",
        "hireSeat",
        "Pick a candidate: the bot is created in Onboarding in the seat's place, then its repository",
        "SeatHired",
    ),
)
def seat_hire(request: Request, seat_id: str, body: M.SeatHire, deps: Injected):
    """Pick a candidate: the bot is created in Onboarding in the seat's place with its reporting line, and only
    then its repository (by its computer for a starter, else Agent Ops)."""
    store = deps.store
    auth = deps.auth
    mutate = deps.mutate
    onboarding: Onboarding = request.app.state.onboarding
    who = request.state.identity
    auth.domain(who)
    _recover_seat(store, seat_id)
    return mutate(request, body, lambda c: recruiting.hire(auth, onboarding, c, who, seat_id, body))


@router.post(
    "/api/v2/seats/{seat_id}/close",
    **api_v2("Team chart", "closeSeat", "Take a seat off the chart; its row is kept", "SeatClosed"),
)
def seat_close(request: Request, seat_id: str, body: M.Empty, deps: Injected):
    """Take a seat off the chart; its row stays for the record."""
    store = deps.store
    auth = deps.auth
    mutate = deps.mutate
    who = request.state.identity
    auth.domain(who)
    _recover_seat(store, seat_id)
    return mutate(request, body, lambda c: lifecycle.close_seat(auth, c, who, seat_id))


@router.post("/api/v2/bots/{bot}/archive")
def archive_bot(request: Request, bot: str, body: M.BotArchive, deps: Injected):
    delegated_identity = services(request).delegated_identity
    settings_admin = services(request).settings_admin
    who = request.state.identity

    def work(c):
        nonlocal bot
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
        # A manager bot's ask is already Agent Ops acting as that bot (act_for_requester), not a person's request to find.
        acting = (
            who
            if who.role == "bot" and who.via == "botops"
            else (delegated_identity(c, who, body.on_behalf_of) if body.on_behalf_of else who)
        )
        result = settings_admin.archive(c, acting, bot, body)
        rooms.archive_shared_room(c, acting.actor, bot)
        if acting is not who:
            H.event(
                c,
                who.actor,
                "bot.archive_delegated",
                bot,
                {"on_behalf_of": acting.actor, "message_id": body.on_behalf_of, "successor": body.successor},
            )
        return result

    return _report_mutate(deps, request, body, work)


@router.post("/api/v2/bots/{bot}/restore")
def restore_bot(request: Request, bot: str, body: M.Empty, deps: Injected):
    """Bring an archived bot back: the owner, an admin or the bot's owner, to the status it had, else planned."""
    auth = deps.auth
    settings_admin = services(request).settings_admin
    who = request.state.identity

    def work(c):
        nonlocal bot
        bot = (H.resolve_bot(c, bot) or {}).get("id", bot)
        result = settings_admin.restore(c, who, bot)
        if rooms.thread_mode(c, bot) == rooms.SHARED:
            rooms.sync_shared_room(c, auth, bot, actor=who.actor, create=True)
        return result

    return _report_mutate(deps, request, body, work)
