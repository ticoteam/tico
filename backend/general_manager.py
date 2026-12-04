"""The General Manager (docs/general-manager.md): a built-in helper bot that tidies tasks, never the work.

It is the manager of the General pipeline, so the never-stuck check hands it a General task whose owner bot tried three
times, that is Late, or that has no assignee (backend/never_stuck.py). Its rights on a task are narrow
(`H.general_manager_acts`): notes, a move and a reassignment within the owner's department (`same_department`). A
department is one of the org chart's fixed departments (templates/groups.yaml), a group inside one counting as it; an
owner in none is in "Company"."""

from dataclasses import dataclass
from typing import TYPE_CHECKING

from fastapi import FastAPI, Request

from . import api_routing
from . import hubdb as H
from . import models as M
from .store import Problem
from .api_contract import api_v2
from .deps import Injected

if TYPE_CHECKING:
    from .onboarding import Onboarding
    from .settings_admin import SettingsAdmin

SLUG = "general-manager"
NAME = "General Manager"
ACTOR = "bot:" + SLUG
COMPANY = "company"  # the department of an owner in no department


def active(c):
    row = H.bot(c, SLUG)
    return bool(row) and row["state"] == "active"


class Chart:
    """Which department an actor is in, read from the roster and the bot configs once."""

    def __init__(self, c):
        from . import groups, people, recruit_rank

        self.people = people
        self.roster = groups._roster(c)
        self.configs = groups._configs(c)
        self.allowed = set(recruit_rank.DEPARTMENT_IDS)
        self.cache = {}

    def of(self, actor):
        """The fixed department an actor is in, or COMPANY. A subgroup counts as the department it sits under."""
        if actor in self.cache:
            return self.cache[actor]
        gid = None
        if H.is_human(actor):
            person = self.people.person(H.actor_id(actor), self.roster) or {}
            gid = person.get("team") if not person.get("hidden") else None
        elif H.is_bot(actor):
            gid = self.people.team_of(H.actor_id(actor), self.configs, self.roster)
        found = next((g for g in self.people.group_chain(gid, self.roster) if g in self.allowed), None) if gid else None
        self.cache[actor] = found or COMPANY
        return self.cache[actor]


def same_department(c, a, b):
    """Whether two owners are in the same department: the one fence on the General Manager's reassigning
    (task_calls.task_reassign). Owners in no department count as one group."""
    chart = Chart(c)
    return chart.of(a) == chart.of(b)


@dataclass(frozen=True)
class Services:
    onboarding: "Onboarding"
    settings_admin: "SettingsAdmin"


def wire(app: FastAPI, *, onboarding: "Onboarding", settings_admin: "SettingsAdmin") -> None:
    """What turning the General Manager on and off takes besides Deps, kept on the app where the old install call
    stood."""
    app.state.general_manager_services = Services(onboarding=onboarding, settings_admin=settings_admin)


def _services(request: Request) -> Services:
    return request.app.state.general_manager_services


def _person(request, auth):
    who = request.state.identity
    auth.domain(who)
    if who.role not in ("owner", "human", "bot"):
        raise Problem("forbidden", "People and bots read this", 403)
    return who


router = api_routing.router()


@router.get(
    "/api/v2/general-manager",
    **api_v2("Health", "getGeneralManager", "People and bots: whether the General Manager is on"),
)
def general_manager(request: Request, deps: Injected):
    """Whether the General Manager is on, and its state (`absent` when the install has none)."""
    _person(request, deps.auth)
    with deps.store.read() as c:
        bot = H.bot(c, SLUG)
        return {"bot": SLUG, "name": NAME, "state": bot["state"] if bot else "absent", "on": active(c)}


@router.post(
    "/api/v2/general-manager/turn-on",
    **api_v2(
        "Health",
        "turnOnGeneralManager",
        "Owner only: add the General Manager from the catalog (or wake a paused one) and activate it",
    ),
)
def turn_on(request: Request, body: M.Empty, deps: Injected):
    mutate = deps.mutate
    onboarding = _services(request).onboarding
    who = request.state.identity
    if who.role != "owner":
        raise Problem("forbidden", "Only the owner turns the " + NAME + " back on", 403)
    return mutate(request, body, lambda c: onboarding.turn_on_general_manager(c, who))


@router.post(
    "/api/v2/general-manager/turn-off",
    **api_v2("Health", "turnOffGeneralManager", "Owner only: pause the General Manager"),
)
def turn_off(request: Request, body: M.Empty, deps: Injected):
    mutate = deps.mutate
    settings_admin = _services(request).settings_admin
    who = request.state.identity
    if who.role != "owner":
        raise Problem("forbidden", "Only the owner pauses the " + NAME, 403)

    def work(c):
        row = H.bot(c, SLUG)
        if not row or row["state"] != "active":
            return {"bot": SLUG, "state": row["state"] if row else "absent"}
        settings_admin.update_bot(
            c,
            who,
            SLUG,
            M.BotDefinitionUpdate(status="paused", expected_revision=settings_admin._config(c, SLUG)["revision"]),
        )
        H.event(c, who.actor, "task_manager.turned_off", SLUG, {})
        return {"bot": SLUG, "state": H.bot(c, SLUG)["state"]}

    return mutate(request, body, work)
