# pyright: strict
"""Finance plugs into Core here: its hooks, its registries and its routes (Market registers itself). Core imports none of Finance
(scripts/landmines.py `core-imports-module`): Core names what it needs in backend/area_hooks.py and the registries below,
and `register` fills them. backend/api_routing.py `register_modules` calls it once a process; calling it again changes
nothing. backend/app.py adds Finance's routes with `mount`.

- Hooks: whether its books are set up and its events wait (Finance upkeep), the Finance Owner's checks, Watch and rules
  digest and building the Finance Owner (bookkeeper.py), where a Finance Owner's routine is filed (an automation's run
  step), and the bills address's emailed bills and their drain (inbound mail, bills_address.py); the CI budget and its
  holds (backend/ci_runs.py), the turn's Finance lines, the budget cutoffs, who edits Finance's triggers, what a reader
  sees of the book's contacts and what the books keep from an erase (the Directory), and the Finance Owner's state and
  slug; a run's hold and its settle (execution), its setup at each start (backend/app.py), the org chart's changes
  (backend/org_hooks.py) and a Finance action's OK (task_asks.ON_OK "finance"). Also its webhook presets and what a
  call to its triggers or its system relay does (backend/webhook_hooks.py), its three rule actions (backend/rules.py
  `register_event_action`), and its custody (backend/custody_hooks.py, finance/custody.py): the keys its connections
  read, its payees' fingerprints in a vault rotation, its tables in a dev copy and its start step, kept whether Finance
  runs for a company or not.
- Routes: budgets, the P&L, expenses and actions (finance_routes.py), the ad spend import settings on ad tools' pages
  (finance_ads_routes.py) and the bills address (bills_address.py).

Finance's background work (its workers and its upkeep) starts with each run of the app's lifespan through
backend/module_lifespans.py, registered here too.

Each method reads Finance's module when it runs, not when it registered, so the function that runs is always the
module's current one (a test's patch included)."""

from collections.abc import Iterable, Sequence
from typing import Any

from fastapi import FastAPI

from backend import api_routing, area_hooks, custody_hooks, hubdb, module_lifespans, module_state, org_hooks, rules
from backend import route_policy, task_asks
from backend import templating, webhook_hooks

from . import bills_address, bookkeeper
from .finance import actions as finance_actions
from .finance import ad_import as finance_ad_import
from .finance import brief as finance_brief
from .finance import ci as finance_ci
from .finance import context as finance_context
from .finance import custody as finance_custody
from .finance import delivery as finance_delivery_mod
from .finance import directory as finance_directory
from .finance import reads as finance_reads
from .finance import turn_off as finance_turn_off_mod
from .finance import visible as finance_visible
from .finance.core import errors as finance_errors
from .finance.core import rights as finance_rights
from .finance.store import ads as finance_ads

_bookkeeper: Any = bookkeeper  # untyped or loosely typed modules, used with the types they have
_finance_reads: Any = finance_reads
_finance_turn_off: Any = finance_turn_off_mod
_bills_address: Any = bills_address
_finance_ci: Any = finance_ci
_finance_brief: Any = finance_brief
_finance_context: Any = finance_context
_finance_visible: Any = finance_visible
_finance_directory: Any = finance_directory
_finance_actions: Any = finance_actions
_finance_ad_import: Any = finance_ad_import
_finance_delivery: Any = finance_delivery_mod
_finance_rights: Any = finance_rights
_finance_ads: Any = finance_ads
_finance_errors: Any = finance_errors
_templating: Any = templating
_rules: Any = rules


class FinanceReader:
    """One reader's view of the book: Finance's context and the reader's view in it, read once per Directory read."""

    def __init__(self, ctx: Any, view: Any) -> None:
        self._ctx = ctx
        self._view = view

    @property
    def everything(self) -> bool:
        return bool(self._view.everything)

    def names_shown(self, contact_ids: Sequence[str]) -> dict[str, bool]:
        return _finance_visible.named_all_time(self._ctx, self._view, contact_ids)


class AdSpend:
    """Finance's imported ad spend in one transaction, for Growth's ad spend source (area_hooks.AdSpend)."""

    def __init__(self, c: Any, ctx: Any) -> None:
        self._c = c
        self._ctx = ctx

    @property
    def currency(self) -> str:
        return str(self._ctx.book.base_currency)

    def accounts(self) -> list[Any]:
        return list(_finance_ads.counting_accounts(self._c))

    def campaign_months(self, start: str, end: str) -> list[Any]:
        return list(_finance_ads.campaign_months(self._c, start, end))

    def campaign_days(self, start: str, end: str) -> list[Any]:
        return list(_finance_ads.campaign_days(self._c, start, end))

    def sees_all(self, actor: str) -> bool:
        ctx = self._ctx
        return bool(_finance_rights.is_admin(ctx.org, actor, ctx.rights(actor)) or ctx.view(actor).everything)

    def platform_label(self, platform: str) -> str:
        return str(_finance_ads.LABEL.get(platform, platform))

    def account_label(self, platform: str, external_id: str) -> str:
        return str(_finance_ads.account_label(platform, external_id))


class DemoBooks:
    """The Finance actions the Demo builds its books with (backend/modules/demo/demo_sections/finance.py)."""

    def act(self, c: Any, who: str, kind: str, payload: dict[str, Any], key: str, *, at: Any) -> Any:
        return _finance_actions.act(c, who, kind, payload, key, at=at)

    def post_entry(self, c: Any, *args: Any, **kwargs: Any) -> Any:
        return _finance_actions.post_entry(c, *args, **kwargs)

    def ensure_setup(self, c: Any, owner_email: str, at: Any) -> Any:
        return _finance_actions.ensure_setup(c, owner_email, at)

    def grant_defaults(self, c: Any) -> Any:
        return _bookkeeper.grant_defaults(c)

    def seed_bot_payment_rule(self, c: Any, at: Any) -> Any:
        return _bookkeeper.seed_bot_payment_rule(c, at)

    def grant_view(self, c: Any, who: str, at: Any) -> Any:
        return _bookkeeper.grant_view(c, who, at)

    def book_view(self, c: Any, at: Any) -> Any:
        return _finance_reads.book_view(c, at)


class Finance:
    def is_set_up(self, c: Any) -> bool:
        return _finance_reads.is_set_up(c)

    def events_waiting(self, c: Any) -> bool:
        return _finance_reads.events_waiting(c)

    def books_check(self, c: Any, auth: Any, at: str) -> dict[str, Any]:
        return _bookkeeper.check(c, auth, at)

    def books_watch(self, c: Any, auth: Any, at: str) -> dict[str, Any]:
        return _bookkeeper.watch(c, auth, at)

    def rules_digest(self, c: Any, auth: Any, at: str) -> dict[str, Any]:
        return _bookkeeper.rules_digest(c, auth, at)

    def ensure_owner(self, c: Any, onboarding: Any, auth: Any) -> Any:
        return _bookkeeper.ensure(c, onboarding, auth)

    def filing(self, c: Any, owner: str) -> tuple[str | None, str | None]:
        return _bookkeeper.filing(c, owner)

    def bill_emailed(self, c: Any, item: dict[str, Any]) -> None:
        _bills_address.emailed(c, item)

    def bills_drain(self, service: Any, store: Any, blobs: Any, files: Any) -> None:
        _bills_address.drain(service, store, blobs, files)

    def ci_book(self, c: Any) -> Any:
        return _finance_ci.current_book(c)

    def ci_budget(self, c: Any, book: Any) -> Any:
        return _finance_ci.ci_budget(c, book)

    def ci_day_share(self, c: Any, at: str) -> tuple[Any, int | None]:
        return _finance_ci.day_share(c, at)

    def ci_day_spent(self, c: Any, book: Any, budget: Any, at: str) -> int:
        return _finance_ci.day_spent(c, book, budget, at)

    def ci_reserve(
        self, c: Any, budget: Any, book: Any, remote_id: str, cents: int, at: str, expires_at: str
    ) -> tuple[bool, str]:
        return _finance_ci.reserve(c, budget, book, remote_id, cents, at, expires_at)

    def ci_release(self, c: Any, hold_id: str, at: str) -> None:
        _finance_ci.release_unused(c, hold_id, at)

    def ci_post_run(
        self, c: Any, book: Any, at: str, *, github_run_id: str, kind: str, cost_cents: int, hold_id: str
    ) -> str:
        return _finance_ci.post_run(
            c, book, at, github_run_id=github_run_id, kind=kind, cost_cents=cost_cents, hold_id=hold_id
        )

    def turn_brief(self, store: Any, reader: str, also: Any = None) -> Any:
        return _finance_brief.turn_start(store, reader, also=also)

    def cutoffs(self, c: Any, at: str | None) -> Any:
        return _finance_reads.cutoffs(c, at)

    def video_cutoff(self, c: Any, actor: str) -> Any:
        return _finance_reads.video_cutoff(c, actor)

    def hook_admin(self, c: Any, viewer: str) -> bool:
        return bool(_finance_reads.hook_admin(c, viewer))

    def reader(self, c: Any, actor: str) -> FinanceReader | None:
        if not _finance_context.is_set_up(c):
            return None
        ctx = _finance_context.load(c)
        return FinanceReader(ctx, ctx.view(actor))

    def can_read_budget(self, c: Any, actor: str, budget_id: str) -> bool:
        if not _finance_context.is_set_up(c):
            return False
        ctx = _finance_context.load(c)
        budget = ctx.budgets().get(budget_id)
        if budget is None:
            return False
        return bool(_finance_reads.reads_budget(ctx, actor, budget))

    def link_self(self, c: Any) -> None:
        _finance_directory.link_self(c)

    def kept_for_books(self, c: Any, entity_ids: Sequence[str], handled: Iterable[str]) -> list[str]:
        return _finance_directory.kept_for_books(c, entity_ids, handled)

    def owner_active(self, c: Any) -> bool:
        return bool(_bookkeeper.active(c))

    def owner_slug(self) -> str:
        return str(_bookkeeper.SLUG)

    def revalidate_org(self, c: Any) -> None:
        _finance_actions.revalidate_org(c)

    def ensure_setup(self, c: Any, owner_email: str) -> bool:
        return bool(_finance_actions.ensure_setup(c, owner_email))

    def run_hold(self, c: Any, bot: str, job_id: str) -> bool:
        try:
            return bool(_finance_actions.run_hold(c, bot, job_id).refused)
        except _finance_actions.FinanceError as exc:
            raise area_hooks.Refused(str(exc)) from exc

    def run_ended(self, c: Any, job_id: str, turn_id: str, at: str) -> None:
        try:
            _finance_actions.run_ended(c, job_id, turn_id, at)
        except _finance_actions.FinanceError as exc:
            raise area_hooks.Refused(str(exc)) from exc

    def ad_spend(self, c: Any) -> AdSpend | None:
        try:
            ctx = _finance_context.load(c)
        except _finance_errors.FinanceError:
            return None  # Finance is not set up
        return AdSpend(c, ctx)

    def after_ad_import(self, refresh: Any) -> None:
        if refresh not in _finance_ad_import.AFTER_RUN:
            _finance_ad_import.AFTER_RUN.append(refresh)

    def mail_outcome(self, c: Any, row: dict[str, Any], status: str, detail: str) -> None:
        _finance_delivery.outcome(c, row, status, detail)

    def demo_books(self, c: Any) -> DemoBooks:
        return DemoBooks()


def finance_ok(conn: Any, grant: dict[str, Any], ctx: Any) -> object:
    """A Finance action's OK, given from its preview (task_asks.ON_OK "finance"): Finance acts in that transaction."""
    return _finance_actions.ok_given(conn, grant, ctx)


# Finance's webhook presets (backend/webhook_hooks.py): a trigger on one of these is Finance's (spec §3.4), its calls go
# to Finance, and only a finance admin manages it. Tico HQ checks Intuit's and Xero's calls (it holds their signing keys,
# the install never does): such a call counts only when it came over the install's own Gateway relay. HQ's envelopes for
# them arrive on the system relay `_finance` (backend/hook_relay.py).
FINANCE_WEBHOOKS = webhook_hooks.Owned(
    consumer="finance",
    label="Finance",
    presets=("mercury", "stripe_finance", "intuit", "xero"),
    hq_checked=("intuit", "xero"),
    type_from={"mercury": "/resourceType", "stripe_finance": "/type"},
    relay="_finance",
)


def _finance_result(ok: bool, detail: str) -> dict[str, Any]:
    return {"outcome": "finance", "target": "finance", "ok": ok, "detail": detail}


def finance_delivery(c: Any, preset: str, payload: dict[str, Any]) -> dict[str, Any]:
    """A call to one of Finance's triggers, kept once by its event id and never shown to rules: Stripe's balance events
    (backend/modules/finance/finance/stripe_sync.py, a doorbell only), QuickBooks' and Xero's (spec §3.4, §10, for the books worker),
    else its bank's (Mercury's, backend/modules/finance/finance/sync.py)."""
    if preset == "stripe_finance":
        status = str(_finance_actions.stripe_delivery(c, payload))
        return _finance_result(status in ("kept", "seen"), status)
    if preset in ("intuit", "xero"):
        status = str(_finance_actions.books_delivery(c, preset, payload))
        return _finance_result(status != "refused", status)
    return _finance_result(True, "kept" if _finance_actions.receive(c, payload) else "seen")


def finance_relayed(c: Any, body: bytes, **envelope: Any) -> object:
    """HQ's envelope for a QuickBooks or Xero call, to the books connection it names (backend/modules/finance/finance/books_link.py)."""
    return _finance_actions.books_relayed(c, body, **envelope)


FINANCE_WEBHOOK_HANDLERS = webhook_hooks.Handlers(deliver=finance_delivery, relayed=finance_relayed)
FINANCE_RULE_ACTIONS: tuple[str, ...] = tuple(_finance_actions.WATCH_ACTIONS)  # what Finance's rule actions are named


def finance_rule_action(action: str) -> Any:
    """`finance_freeze_cards {budget_id?}`, `finance_pause_budget {budget_id?}`, `finance_act {kind, payload,
    dry_run?}`: a Finance action as the rule's maker (backend/modules/finance/finance/actions.py `watch`), so its rights and gates
    apply. The payload's templates read the event; `budget_id` defaults to the event's budget."""

    def run(
        conn: Any,
        rule_id: str,
        by: str,
        params: dict[str, Any],
        values: dict[str, Any],
        *,
        event: str,
        subject: str,
        revision: Any,
        task: Any = None,
        ctx: Any = None,
    ) -> dict[str, Any]:
        data: Any = values.get("data") if isinstance(values.get("data"), dict) else {}
        params = {**params, "payload": _templating.render_json(params.get("payload") or {}, values)}
        done = _finance_actions.watch(
            conn,
            rule_id,
            by or hubdb.TICO_ACTOR,
            action,
            params,
            data,
            f"rule-{rule_id}-{action}-{event}-{subject}"[:200],
        )
        ok = done.status in ("committed", "needs_approval")
        detail = done.status if ok else f"{done.status}: {done.reason}"[:300]
        return {
            "outcome": action,
            "target": str(params.get("budget_id") or data.get("budget_id") or params.get("kind") or ""),
            "ok": ok,
            "detail": detail,
        }

    return run


def org_changed(c: Any) -> None:
    """The org chart changed (backend/org_hooks.py): the Finance of `c`'s store follows it."""
    area_hooks.finance().revalidate_org(c)


FINANCE = Finance()


def _finance_lifespan(run: module_lifespans.Run) -> None:
    """Finance's workers and upkeep for one run of the lifespan (backend/modules/finance/finance/lifespan.py), read at
    each run."""
    from .finance import lifespan

    lifespan.start(run)


def _readiness(c: Any, settings: Any) -> Any:
    return _finance_turn_off.readiness(c, settings)


def _wind_down(c: Any, at: str) -> None:
    _finance_turn_off.wind_down(c, at)


def _reopened(c: Any, blockers: Any, at: str) -> None:
    _finance_turn_off.reopened(c, blockers, at)


def _resumed(c: Any, at: str) -> None:
    _finance_turn_off.resumed(c, at)


# Turning Finance off (finance/turn_off.py): its nine blockers, its final check's two outcomes at a start, and what a
# cancelled turn-off lets go ahead.
TURN_OFF = module_state.Hooks(readiness=_readiness, wind_down=_wind_down, reopened=_reopened, resumed=_resumed)


def register() -> None:
    custody_hooks.register("finance", finance_custody.CUSTODY)  # always, whether Finance runs for a company or not
    area_hooks.register_finance(FINANCE)
    webhook_hooks.register(FINANCE_WEBHOOKS, FINANCE_WEBHOOK_HANDLERS)
    for action in FINANCE_RULE_ACTIONS:
        _rules.register_event_action(action, finance_rule_action(action), label="Finance")
    task_asks.register_on_ok("finance", finance_ok)
    org_hooks.subscribe(org_changed)
    module_lifespans.register("finance", _finance_lifespan)
    module_state.register("finance", TURN_OFF)
    route_policy.register_body_reader("finance_actions", _finance_action_body)


def _finance_action_body(fields: dict[str, Any]) -> Any:
    """`POST finance/actions`'s body as its route reads it, for the Assistant's verdict on it (route_policy)."""
    from .finance_routes import FinanceActionRequest

    return FinanceActionRequest.model_validate(fields)


# Finance where a company runs it Off: its hooks answer as Off, keeping what the books keep from an erase.
def _kept_for_books(c: Any, ids: Any, handled: Any) -> Any:
    return _finance_directory.kept_for_books(c, ids, handled)


FINANCE_OFF = area_hooks.FinanceOff(kept=_kept_for_books)


def off(store: Any) -> None:
    """`store`'s company runs Finance Off (backend/api_routing.py `boot_store`): only Finance's custody, registered for
    the process in `register`, still acts on its database. Its hooks answer as Off, its triggers' calls and HQ's relay
    are acked and kept by nobody, a Finance action's OK is refused and its rule actions fail as "Finance is off"; its
    org-chart subscriber reaches the Off hooks and does nothing. Nothing here changes another store or the process."""
    area_hooks.register_finance(FINANCE_OFF, store=store)
    webhook_hooks.bind(store, "finance", None)
    for action in FINANCE_RULE_ACTIONS:
        _rules.register_event_action(action, None, label="Finance", store=store)
    task_asks.register_on_ok("finance", None, store=store)


def mount(app: FastAPI) -> None:
    """Add Finance's routes to `app`, in the order create_app added them before A-4: finance_routes.py's, then
    finance_ads_routes.py's, then the bills address's. create_app calls it where it installed finance_routes, so the
    ad spend and bills address routes now come before Contacts' and Products'; their paths are all under
    /api/v2/finance/, so neither answers a request the other did. The turn-off sheet's resolve actions come last
    (turn_off_routes.py, A-6)."""
    from . import finance_ads_routes, finance_routes, turn_off_routes

    for made in (finance_routes.router, finance_ads_routes.router, bills_address.router, turn_off_routes.router):
        api_routing.include(app, made)
