# pyright: strict
"""Finance, Market and the lenses plug into Core here. Core imports none of them (scripts/landmines.py
`core-imports-app`): Core names what it needs of each in backend/area_hooks.py, and `register` fills it.
backend/api_routing.py `register_modules` calls it once a process; calling it again changes nothing.

- Finance: whether its books are set up and its events wait (Finance upkeep), the Finance Owner's
  checks, Watch and rules digest and building the Finance Owner (backend/bookkeeper.py), where a Finance Owner's
  routine is filed (an automation's run step), a payee's bank-details digest (the vault rotation), and the bills
  address's emailed bills and their drain (inbound mail, backend/bills_address.py); the CI budget and its holds
  (backend/ci_runs.py), the turn's Finance lines, the budget cutoffs, who edits Finance's triggers, what a reader sees
  of the book's contacts and what the books keep from an erase (the Directory), and the Finance Owner's state and slug;
  a run's hold and its settle (execution), the org chart's changes (backend/org_hooks.py) and a Finance action's OK
  (task_asks.ON_OK "finance").
- Market: who may post the week's briefing, the post, the page monitors' daily read, the company file's market part
  (backend/modules/market/market_company_file.py), a watched page's read and change (listening), and the market pages and who may
  write them (the Librarian's research requests); the market notes, the Librarian's market history, a claim readable
  in a task, and when the daily curate routine (as shipped) has nothing to read.
- Lenses: a lens's name, for a strategy proposal a lens filed.

Finance's background work (its workers and its upkeep) starts with each run of the app's lifespan through
backend/module_lifespans.py, registered here too.

Each method reads its area's module when it runs, not when it registered, so the function that runs is always the
module's current one (a test's patch included)."""

from collections.abc import Iterable, Sequence
from types import SimpleNamespace
from typing import Any

from backend import area_hooks, bills_address, bookkeeper, lenses, market, market_briefing, market_watch
from backend import module_lifespans, org_hooks, task_asks
from backend.modules.market import market_company_file
from backend.finance import actions as finance_actions
from backend.finance import brief as finance_brief
from backend.finance import ci as finance_ci
from backend.finance import context as finance_context
from backend.finance import directory as finance_directory
from backend.finance import reads as finance_reads
from backend.finance import visible as finance_visible
from backend.finance.core import feeds

_bookkeeper: Any = bookkeeper  # untyped or loosely typed modules, used with the types they have
_market: Any = market
_market_briefing: Any = market_briefing
_market_watch: Any = market_watch
_finance_reads: Any = finance_reads
_feeds: Any = feeds
_bills_address: Any = bills_address
_market_company_file: Any = market_company_file
_finance_ci: Any = finance_ci
_finance_brief: Any = finance_brief
_finance_context: Any = finance_context
_finance_visible: Any = finance_visible
_finance_directory: Any = finance_directory
_lenses: Any = lenses
_finance_actions: Any = finance_actions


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

    def payee_details_hash(self, method: str, info: dict[str, Any]) -> str:
        return _feeds.details_hash(method, info)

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

    def turn_brief(self, c: Any, reader: str) -> Any:
        return _finance_brief.for_turn(c, reader)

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


def finance_ok(conn: Any, grant: dict[str, Any], ctx: Any) -> object:
    """A Finance action's OK, given from its preview (task_asks.ON_OK "finance"): Finance acts in that transaction."""
    return _finance_actions.ok_given(conn, grant, ctx)


def org_changed(c: Any) -> None:
    """The org chart changed (backend/org_hooks.py): the Finance of `c`'s store follows it."""
    area_hooks.finance().revalidate_org(c)


class Market:
    def writers(self) -> tuple[str, ...]:
        return tuple(_market.WRITERS)

    def post_briefing(self, c: Any, author: str, title: str, body: str, source: dict[str, Any]) -> str:
        MB = _market_briefing
        return MB.post(c, SimpleNamespace(actor=author), MB.this_week(), title, body, None, source=source)["week"]

    def watch_tick(self, store: Any, at: Any) -> None:
        _market_watch.tick(store, at)

    def company_file_segments(
        self, c: Any, actor: str, market: dict[str, Any], company: str, skipped: list[dict[str, Any]]
    ) -> dict[str, str]:
        return _market_company_file.import_segments(c, actor, market, company, skipped)

    def company_file_players(
        self,
        c: Any,
        actor: str,
        players: list[dict[str, Any]],
        segments: dict[str, str],
        company: str,
        skipped: list[dict[str, Any]],
    ) -> list[str]:
        return _market_company_file.import_players(c, actor, players, segments, company, skipped)

    def company_file_posts(
        self, c: Any, actor: str, posts: list[dict[str, Any]], skipped: list[dict[str, Any]]
    ) -> list[str]:
        return _market_company_file.import_posts(c, actor, posts, skipped)

    def read_page(self, url: str) -> dict[str, Any]:
        return _market_watch.read(url)

    def page_text(self, text: str) -> str:
        MW = _market_watch
        return MW.normalize(text)[: MW.TEXT_MAX]

    def page_change(self, old: str, new: str) -> tuple[str, str] | None:
        MW = _market_watch
        removed, added = MW.changes(old, new)
        if MW.size_of(removed, added) < MW.MIN_CHANGE:
            return None
        return (added or removed)[0], MW.excerpt(removed, added)

    def pages(self) -> tuple[tuple[str, ...], ...]:
        return tuple(_market.PAGES)

    def require_writer(self, who: Any) -> None:
        _market.require_writer(who)

    def page_doc_ids(self, c: Any) -> frozenset[str]:
        return frozenset(_market.page_doc_ids(c))

    def notes(self, c: Any) -> list[dict[str, Any]]:
        return _market.list_pages(c)

    def note(self, c: Any, doc_id: str) -> dict[str, Any] | None:
        return _market.read_page(c, doc_id)

    def find(self, c: Any, text: str, limit: int) -> dict[str, list[dict[str, Any]]]:
        return _market.find(c, text, limit=limit)

    def event_columns(self) -> str:
        return str(_market.EVENT_COLUMNS)

    def entity(self, c: Any, entity_id: str) -> dict[str, Any] | None:
        return _market.entity(c, entity_id)

    def edge(self, c: Any, edge_id: str) -> dict[str, Any] | None:
        return _market.edge(c, edge_id)

    def for_task(self, text: str) -> str:
        return _market._for_task(text)  # pyright: ignore[reportPrivateUsage]  Market's own wording rule

    def routine_skip(self, c: Any, settings: Any, schedule: Any, local: Any) -> str | None:
        # Only the routine as shipped: a team that changed its text may have given it other work.
        if (
            schedule["bot"] == _market.CURATOR.split(":", 1)[1]
            and schedule["routine_key"] == "curate-the-market"
            and (schedule["playbook"] or "").strip() == _market.CURATE_TEXT.strip()
        ):
            return _market.nothing_to_curate(c, settings, local)
        return None


class Lenses:
    def name(self, lens_id: Any) -> str | None:
        found = _lenses.lens(lens_id)
        return found["name"] if found else None


FINANCE = Finance()
MARKET = Market()
LENSES = Lenses()


def _finance_lifespan(run: module_lifespans.Run) -> None:
    """Finance's workers and upkeep for one run of the lifespan (backend/finance/lifespan.py), read at each run."""
    from backend.finance import lifespan

    lifespan.start(run)


def register() -> None:
    area_hooks.register_finance(FINANCE)
    task_asks.register_on_ok("finance", finance_ok)
    org_hooks.subscribe(org_changed)
    module_lifespans.register("finance", _finance_lifespan)
    area_hooks.register_market(MARKET)
    area_hooks.register_lenses(LENSES)
