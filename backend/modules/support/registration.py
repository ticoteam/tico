# pyright: strict
"""Support plugs into Core here. Core imports nothing under backend/modules/ (scripts/landmines.py
`core-imports-module`): each place Core needs Support has a hook, and `register` fills them all. backend/api_routing.py
`register_modules` calls it once a process (create_app, `manage.py vault-rotate`, the test session); calling it again
changes nothing.

- sign-in (backend/auth.py): a support session's token, its live check under each write's lock, and what it may reach;
- watchers (backend/watchers.py): the Support Agent's HQ tickets and their triage before the bot sees one;
- hourly (backend/scheduler.py): a held ticket goes to a person after an hour;
- Engineering done (backend/task_effects.py, backend/github.py): the customer's Help ticket hears of it;
- team rules (backend/team_rules.py): turning Support access off ends every live session;
- OKs (backend/task_asks.py): a person's OK on a report queues it;
- the Assistant (backend/assistant.py): a support card holds only a message the ticket takes;
- the first-run page (backend/onboarding.py): the feedback question and whether support is on;
- Health (backend/health.py): OK'd reports not sent yet;
- outbound (backend/outbound_actions.py): the Help reply channel;
- vault rotation (backend/vault_rotate.py): a ticket's sealed HQ secret.

Support's routes, its service (app.state.support, which Core's cloud agents and Health Monitor call) and its live
session start are installed by backend/app.py."""

from typing import Any

from backend import assistant, auth, health, onboarding, outbound_actions, scheduler, task_asks, task_effects
from backend import team_rules, vault_rotate, watchers
from backend.watchers import HelpDesk

from . import support, support_access, support_asks, support_hq, support_triage

_support: Any = support  # untyped modules, used with the types they have
_access: Any = support_access
_asks: Any = support_asks
_triage: Any = support_triage
_assistant: Any = assistant
_auth: Any = auth
_health: Any = health
_onboarding: Any = onboarding
_scheduler: Any = scheduler
_team_rules: Any = team_rules
_watchers: Any = watchers


class SupportDesk(HelpDesk):
    """The Support Agent's HQ tickets, as a watcher's events see them (backend/watchers.py HelpDesk)."""

    def pipeline_for(self, c: Any, bot: str, key: str) -> str | None:
        return support_hq.pipeline_for(c, bot, key)

    def watched(self, c: Any, bot: str, key: str) -> bool:
        return support_hq.watched(c, bot, key)

    def can_verify(self, c: Any, settings: Any, bot: str, key: str) -> bool:
        return support_hq.can_verify(c, settings, bot, key)

    def foreign_ref(self, ref: str) -> bool:
        return ref.startswith(support_hq.ORIGIN_PREFIX)

    def help_event(self, name: str, key: str) -> bool:
        return name == _triage.WATCHER and key.startswith(_triage.KEY_PREFIX)

    def applies(self, name: str, event: Any) -> bool:
        return bool(_triage.applies(name, event))

    def engine_for(self, store: Any, c: Any, judge: Any) -> Any:
        return _triage.engine_for(store, c, judge)

    def hold(self, c: Any, bot: str, event: Any) -> bool:
        return bool(_triage.hold(c, bot, event))

    def pending(self, c: Any, bot: str, key: str) -> bool:
        return bool(_triage.pending(c, bot, key))

    def later(self, c: Any, bot: str, event: Any) -> None:
        _triage.later(c, bot, event)

    def held(self, c: Any, bot: str, key: str, task: Any) -> bool:
        return bool(_triage.held(c, bot, key, task))

    def kick(self, app: Any, store: Any, auth: Any) -> None:
        _triage.kick(app, store, auth)


# Each hook below reads Support's module when it runs, not when it registered, so the function that runs is always the
# module's current one (a test's patch of support_triage.sweep included).
def hourly_sweep(store: Any, at: Any) -> None:
    _triage.sweep(store, at)


def engineering_done(c: Any, task_id: str) -> None:
    support_hq.engineering_finished(c, task_id)


def access_off(c: Any, actor: str, reason: str) -> None:
    _access.end_all(c, actor, reason)


def report_ok(c: Any, grant: Any, ctx: Any = None) -> object:
    return _support.ok_given(c, grant, ctx)


def check_card(body: dict[str, Any]) -> None:
    """A support card's message, cleaned as the ticket will clean it: a Problem refuses the card."""
    _support.clean_message(body.get("message"))


def page_fields(c: Any, settings: Any, who: Any) -> dict[str, Any]:
    return {"feedback_question": _asks.feedback_due(c, settings, who), "support_on": _asks.support_on(settings)}


def claimed_reports(c: Any) -> tuple[int, int]:
    return len(_support.claimed(c)), int(_support.refused_lately(c))


def ticket_context(ticket_id: str) -> str:
    return str(_support._context(ticket_id))  # pyright: ignore[reportPrivateUsage]


HELP_REPLIES = outbound_actions.Adapter(
    support_hq.CHANNEL,
    support_hq.prepare,
    support_hq.dispatch,
    approval_prompt="May I post this reply to the customer's Help ticket?",
    provider_name="Tico HQ",
    policy_floor=support_hq.policy_floor,
    on_sent=support_hq.on_sent,
    keyed=support_hq.keyed,
    one_task="This Help reply belongs to another task",
)


def register() -> None:
    _auth.register_support_sessions(support_access)
    _watchers.register_help_desk(SupportDesk())
    _scheduler.register_hourly_sweep(hourly_sweep)
    task_effects.register_engineering_done(engineering_done)
    _team_rules.register_support_access_off(access_off)
    task_asks.register_on_ok("support", report_ok)
    _assistant.register_card_check("/api/v2/support/tickets", check_card)
    _onboarding.register_page_fields(page_fields)
    _health.register_claimed_reports(claimed_reports)
    outbound_actions.register(HELP_REPLIES)
    vault_rotate.register_context("support_tickets.hq_secret", ticket_context)
