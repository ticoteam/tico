# pyright: strict
"""How Core reaches Finance, Market and the lenses, Non-Core areas, without importing them (scripts/landmines.py
`core-imports-app`, and `core-imports-module` for Finance and Market under backend/modules/). Each area registers here
what Core calls of it (backend/modules/finance/registration.py for Finance, backend/modules/market/registration.py for
Market, backend/modules/areas/registration.py for the lenses, each called by backend/api_routing.py register_modules),
and Core reads it with `finance()`, `market()` or `lenses()`. Only backend/app.py, which builds and starts the app,
still imports an area itself (the lenses; Finance's and Market's routes it imports as a registrar).

- Finance (backend/modules/finance/finance/ and the Finance Owner, backend/modules/finance/bookkeeper.py): Finance upkeep's reads and the Finance
  Owner's checks, an automation's routine filed in the Finance pipeline,
  and the bills address (backend/modules/finance/bills_address.py): a bill emailed to it and the drain that files it, for inbound mail.
  Also the CI budget and its holds (backend/ci_runs.py), the Finance lines a bot is handed at its turn start
  (execution), the budget cutoffs that hold a bot or refuse a video (usage_limits, providers_routes), who may edit a
  Finance trigger (triggers), what a reader sees of a book's contacts (the Directory's read rule,
  backend/entities/visible.py), the contacts linked to self and the ones the books keep from an erase (the Directory's
  store), and whether the Finance Owner runs and its slug (system routines, Updates, onboarding).
  Also a run's hold on its Finance budget at claim and its settle when it ends (execution), and the org chart's
  changes, which Finance's view grants follow (backend/org_hooks.py, spec 7.5).
  Also Finance's setup at each start (backend/app.py). Its jobs and upkeep run in its own lifespan
  (backend/module_lifespans.py), so no Core file imports Finance's actions any more.
- Market (backend/modules/market/: market.py, market_briefing.py, market_watch.py and the rest): who may post the week's
  briefing from an automation, the post itself, the page monitors' daily read, the company file's market part
  (company import), a watched page's read and change (listening's Page sources), and the market pages and writers a
  research request names (the Librarian); the market notes (context search, `/api/company-docs`), the Librarian's
  market history (learnings), a market claim readable in a task (Librarian setup) and when the daily curate routine has
  nothing to read (routines). Also the Librarian's market routines and the market snapshot a store's start seeds
  (backend/store.py), reached only after that start's own register_modules.
- Lenses (backend/lenses.py): a lens's name, for a strategy proposal a lens filed (goal asks, strategy cards).

Every process that serves Core registers first: create_app, `manage.py` commands and the test session. A process that
did not gets a LookupError naming the missing step, never a silent default, so an area that is not there cannot look
set up or empty.

Finance is per store (backend/store_hooks.py): the process registers its Finance once, and a store whose company runs
Finance differently (Off) registers its own with `register_finance(area, store=...)`, for its database alone. Each call
through `finance()` reaches the Finance of the store its connection is on, or the process's when that store registered
none, so two apps in one process never turn off or overwrite each other's Finance. A hook that is handed no connection
(the Finance Owner's slug) reads the process's; the bills drain reads its store's.

A store that boots Finance off (backend/module_state.py) registers `FinanceOff` (backend/api_routing.py `boot_store`):
every hook answers as a company without Finance, never a LookupError. A run's hold and the CI day's dollar budget do
nothing (the ticket's VM-minutes cap is Core's, backend/ci_runs.py, and still refuses), nobody sees a book's contacts
through Finance (the Directory's read rule), Growth's ad spend is UNAVAILABLE, and what the books keep from an erase is
still kept: Finance's tables stay as they were.

Other modules reach Finance here too, never by importing it (scripts/landmines.py `module-imports-finance`): Growth's ad
spend source (`ad_spend`, `after_ad_import`), Mail's outcome of an invoice Finance sent (`mail_outcome`) and the Demo's
books (`demo_books`)."""

from collections.abc import Iterable, Sequence
from typing import Any, Protocol

from .store_hooks import Off, StoreHooks, store_database


class Refused(Exception):
    """An area's own refusal of a call, as Core sees it (Finance's FinanceError): Core holds nothing for it."""


class FinanceReader(Protocol):
    """What one reader sees of Finance's book, for the Directory's read rule."""

    @property
    def everything(self) -> bool:
        """Whether the reader sees every line of the book (Finance's owner)."""
        ...

    def names_shown(self, contact_ids: Sequence[str]) -> dict[str, bool]:
        """Whether each contact's name shows to the reader, from every line the book holds for it."""
        ...


class Unavailable:
    """Finance is off for this company: what Finance would read is not there, which is not the same as nothing."""

    def __repr__(self) -> str:
        return "UNAVAILABLE"


UNAVAILABLE = Unavailable()


class AdSpend(Protocol):
    """Finance's imported ad spend (Google Ads and Meta), as Growth's ad spend source reads it, in one transaction."""

    @property
    def currency(self) -> str:
        """The book's currency: every amount is in it."""
        ...

    def accounts(self) -> list[Any]:
        """The counting ad accounts: `.platform`, `.external_id`, `.currency`, `.name` each."""
        ...

    def campaign_months(self, start: str, end: str) -> list[Any]:
        """Each campaign's spend per month over the days [start, end]."""
        ...

    def campaign_days(self, start: str, end: str) -> list[Any]:
        """Each campaign's spend per day over the days [start, end]."""
        ...

    def sees_all(self, actor: str) -> bool:
        """Whether `actor` sees every connected ad account (a finance admin, or a reader with everything in view)."""
        ...

    def platform_label(self, platform: str) -> str:
        """A platform's name ("Google Ads", "Meta")."""
        ...

    def account_label(self, platform: str, external_id: str) -> str:
        """An ad account as people read it."""
        ...


class Finance(Protocol):
    """What Core needs of Finance and its Finance Owner."""

    def is_set_up(self, c: Any) -> bool:
        """Whether Finance's books are set up on this install."""
        ...

    def events_waiting(self, c: Any) -> bool:
        """Whether `finance.*` events wait to be drained."""
        ...

    def books_check(self, c: Any, auth: Any, at: str) -> dict[str, Any]:
        """The Finance Owner's work queue read in plain code: {words, items}; nothing new is no items."""
        ...

    def books_watch(self, c: Any, auth: Any, at: str) -> dict[str, Any]:
        """The Finance Owner's Watch (runway, unusual spend, duplicates, price increases): {words, items}."""
        ...

    def rules_digest(self, c: Any, auth: Any, at: str) -> dict[str, Any]:
        """The week's posting rules digest: {words, items}."""
        ...

    def ensure_owner(self, c: Any, onboarding: Any, auth: Any) -> Any:
        """Build the Finance Owner once Finance is set up."""
        ...

    def filing(self, c: Any, owner: str) -> tuple[str | None, str | None]:
        """Where a task for `owner` goes, as (pipeline, stage): the Finance pipeline for the Finance Owner, else
        (None, None)."""
        ...

    def bill_emailed(self, c: Any, item: dict[str, Any]) -> None:
        """Note an inbound delivery that may be a bill emailed to the bills address; the drain files it."""
        ...

    def bills_drain(self, service: Any, store: Any, blobs: Any, files: Any) -> None:
        """Fetch the waiting emailed bills' bytes from HQ and file them as draft bills."""
        ...

    def ci_book(self, c: Any) -> Any:
        """The book CI spend posts to, or None while Finance is not set up."""
        ...

    def ci_budget(self, c: Any, book: Any) -> Any:
        """The CI budget (account 6150) of `book`, or None."""
        ...

    def ci_day_share(self, c: Any, at: str) -> tuple[Any, int | None]:
        """(the CI budget, today's share of it in cents): the share is None when there is no daily gate."""
        ...

    def ci_day_spent(self, c: Any, book: Any, budget: Any, at: str) -> int:
        """What CI posted today plus the holds on its budget not posted yet, in cents."""
        ...

    def ci_reserve(
        self, c: Any, budget: Any, book: Any, remote_id: str, cents: int, at: str, expires_at: str
    ) -> tuple[bool, str]:
        """Hold `cents` on the CI budget for one remote run: (allowed, hold id)."""
        ...

    def ci_release(self, c: Any, hold_id: str, at: str) -> None:
        """Free a run's hold that is still held."""
        ...

    def ci_post_run(
        self, c: Any, book: Any, at: str, *, github_run_id: str, kind: str, cost_cents: int, hold_id: str
    ) -> str:
        """Post one priced workflow run to CI against Accrued expenses; its entry id, or "" when it cannot post."""
        ...

    def turn_brief(self, store: Any, reader: str, also: Any = None) -> Any:
        """The Finance lines handed to `reader` at its turn start, or None: worked out outside any write, after the
        claim committed. `also(c, lines)` runs in the short write that records them as handed."""
        ...

    def cutoffs(self, c: Any, at: str | None) -> Any:
        """The AI budgets' cutoffs at `at` (now when None): `.of(bot)` is a bot's."""
        ...

    def video_cutoff(self, c: Any, actor: str) -> Any:
        """The video production budget's cutoff for `actor`, or None."""
        ...

    def hook_admin(self, c: Any, viewer: str) -> bool:
        """Whether `viewer` may change Finance's triggers."""
        ...

    def reader(self, c: Any, actor: str) -> FinanceReader | None:
        """What `actor` sees of the book, or None while Finance is not set up."""
        ...

    def link_self(self, c: Any) -> None:
        """Link every contact to self (vendor_to / customer_of), once self is made or flagged."""
        ...

    def kept_for_books(self, c: Any, entity_ids: Sequence[str], handled: Iterable[str]) -> list[str]:
        """What the books keep of these entities from an erase: a label per table that names one of them."""
        ...

    def owner_active(self, c: Any) -> bool:
        """Whether the Finance Owner is built and active."""
        ...

    def owner_slug(self) -> str:
        """The Finance Owner bot's slug."""
        ...

    def revalidate_org(self, c: Any) -> None:
        """The org chart changed: Finance's view grants follow it at once (spec 7.5)."""
        ...

    def ensure_setup(self, c: Any, owner_email: str) -> bool:
        """Finance set up on this install (backend/modules/finance/finance/setup.py), at each start: idempotent, one short step."""
        ...

    def run_hold(self, c: Any, bot: str, job_id: str) -> bool:
        """Hold a claimed run's likely cost on the Finance budget that covers `bot`: True when a budget at its cutoff
        refuses the run. Raises Refused for Finance's own refusal."""
        ...

    def run_ended(self, c: Any, job_id: str, turn_id: str, at: str) -> None:
        """Settle the job's run hold at the run's priced cost, or release it. Raises Refused for Finance's own refusal."""
        ...

    def ad_spend(self, c: Any) -> AdSpend | Unavailable | None:
        """Finance's imported ad spend for Growth: None while Finance is not set up, UNAVAILABLE where it is off."""
        ...

    def after_ad_import(self, refresh: Any) -> None:
        """Call `refresh(store, at)` after each good ad spend import (once a process, however often it is asked)."""
        ...

    def mail_outcome(self, c: Any, row: dict[str, Any], status: str, detail: str) -> None:
        """What became of an email Finance sent (an invoice): Mail's delivery row, its status and detail."""
        ...

    def demo_books(self, c: Any) -> Any:
        """The Finance actions the Demo builds its books with (act, post_entry, ensure_setup, grant_defaults,
        seed_bot_payment_rule, grant_view, book_view), or None where Finance is off."""
        ...


class Market(Protocol):
    """What Core needs of Market."""

    def writers(self) -> tuple[str, ...]:
        """The actors who may write to Market besides the top of the org."""
        ...

    def post_briefing(self, c: Any, author: str, title: str, body: str, source: dict[str, Any]) -> str:
        """Post this week's briefing as `author`; the week it was posted for."""
        ...

    def watch_tick(self, store: Any, at: Any) -> None:
        """The page monitors' pass: once a day the watched pages are read on their own thread."""
        ...

    def company_file_segments(
        self, c: Any, actor: str, market: dict[str, Any], company: str, skipped: list[dict[str, Any]]
    ) -> dict[str, str]:
        """A company file's market definition and segments, on a market not defined yet: {file segment key: id}."""
        ...

    def company_file_players(
        self,
        c: Any,
        actor: str,
        players: list[dict[str, Any]],
        segments: dict[str, str],
        company: str,
        skipped: list[dict[str, Any]],
    ) -> list[str]:
        """A company file's players as market companies competing with this one, their sites watched: [entity id]."""
        ...

    def company_file_posts(
        self, c: Any, actor: str, posts: list[dict[str, Any]], skipped: list[dict[str, Any]]
    ) -> list[str]:
        """A company file's posts filed as market insights: [insight id]."""
        ...

    def read_page(self, url: str) -> dict[str, Any]:
        """Read one web page as the market watch does: {status, text, error}."""
        ...

    def page_text(self, text: str) -> str:
        """A page's text as the market watch keeps it to compare with the next read."""
        ...

    def page_change(self, old: str, new: str) -> tuple[str, str] | None:
        """What changed between two kept page texts, when the market watch counts it as a change, as (the first
        changed line, an excerpt of what was removed and added); else None."""
        ...

    def pages(self) -> tuple[tuple[str, ...], ...]:
        """The market pages: (name, title, ...) each."""
        ...

    def require_writer(self, who: Any) -> None:
        """Refuse (403) anyone but the owner and the market's writers."""
        ...

    def page_doc_ids(self, c: Any) -> frozenset[str]:
        """The Core doc ids that are market pages."""
        ...

    def notes(self, c: Any) -> list[dict[str, Any]]:
        """Every market note (the market pages) as the Market page lists it, its content included."""
        ...

    def note(self, c: Any, doc_id: str) -> dict[str, Any] | None:
        """One market note by its doc id, or None."""
        ...

    def find(self, c: Any, text: str, limit: int) -> dict[str, list[dict[str, Any]]]:
        """The market entities and evidence matching `text`: {entities, evidence}."""
        ...

    def event_columns(self) -> str:
        """The SELECT columns that read a market history event from history_events."""
        ...

    def entity(self, c: Any, entity_id: str) -> dict[str, Any] | None:
        """One market entity, or None."""
        ...

    def edge(self, c: Any, edge_id: str) -> dict[str, Any] | None:
        """One market edge (src, dst, ...), or None."""
        ...

    def for_task(self, text: str) -> str:
        """A claim or a look-for, readable in a task, without the spellings that refuse the write."""
        ...

    def routine_skip(self, c: Any, settings: Any, schedule: Any, local: Any) -> str | None:
        """Why a run of this routine has nothing to read when it is Market's daily curate as shipped, else None."""
        ...

    def ensure_curator(self, c: Any) -> Any:
        """At a start that read a goals file or seeds the market, and at a roster import that read a goals file: the
        Librarian's market routines, once each, and the old Market Analyst retired. Idempotent; the Librarian's bot
        row, or None while there is none."""
        ...

    def seed_snapshot(self, c: Any, registry_dir: Any) -> list[str]:
        """At a start that seeds the market: the registry's market snapshot (`market.yaml`), each row once by id;
        the ids it added."""
        ...


class Lenses(Protocol):
    """What Core needs of the lenses."""

    def name(self, lens_id: Any) -> str | None:
        """A lens's name, or None for no such lens."""
        ...


_finance: Finance | None = None
_finance_stores: StoreHooks[Finance] = StoreHooks()
_market: Market | None = None
_lenses: Lenses | None = None
FINANCE = "finance"
NOT_REGISTERED = "Finance is not registered: call backend.api_routing.register_modules() first"


def register_finance(area: Finance, *, store: Any = None) -> None:
    """The process's Finance, or with `store` that store's own (its company's Finance Off): never another store's."""
    global _finance
    if store is None:
        _finance = area
    else:
        _finance_stores.bind(store, FINANCE, area)


def _found(own: Finance | Off | None) -> Finance:
    if own is not None and not isinstance(own, Off):
        return own
    if _finance is None:
        raise LookupError(NOT_REGISTERED)
    return _finance


def finance_of(c: Any) -> Finance:
    """The Finance of the store `c` is on: its own when it registered one, else the process's."""
    return _found(_finance_stores.find(c, FINANCE))


def _finance_of_store(store: Any) -> Finance:
    return _found(_finance_stores.find_for(store_database(store), FINANCE) if _finance_stores.any() else None)


class _StoreFinance:
    """Finance as Core reaches it: each call goes to the Finance of the store its connection is on (finance_of)."""

    def is_set_up(self, c: Any) -> bool:
        return finance_of(c).is_set_up(c)

    def events_waiting(self, c: Any) -> bool:
        return finance_of(c).events_waiting(c)

    def books_check(self, c: Any, auth: Any, at: str) -> dict[str, Any]:
        return finance_of(c).books_check(c, auth, at)

    def books_watch(self, c: Any, auth: Any, at: str) -> dict[str, Any]:
        return finance_of(c).books_watch(c, auth, at)

    def rules_digest(self, c: Any, auth: Any, at: str) -> dict[str, Any]:
        return finance_of(c).rules_digest(c, auth, at)

    def ensure_owner(self, c: Any, onboarding: Any, auth: Any) -> Any:
        return finance_of(c).ensure_owner(c, onboarding, auth)

    def filing(self, c: Any, owner: str) -> tuple[str | None, str | None]:
        return finance_of(c).filing(c, owner)

    def bill_emailed(self, c: Any, item: dict[str, Any]) -> None:
        finance_of(c).bill_emailed(c, item)

    def bills_drain(self, service: Any, store: Any, blobs: Any, files: Any) -> None:
        _finance_of_store(store).bills_drain(service, store, blobs, files)

    def ci_book(self, c: Any) -> Any:
        return finance_of(c).ci_book(c)

    def ci_budget(self, c: Any, book: Any) -> Any:
        return finance_of(c).ci_budget(c, book)

    def ci_day_share(self, c: Any, at: str) -> tuple[Any, int | None]:
        return finance_of(c).ci_day_share(c, at)

    def ci_day_spent(self, c: Any, book: Any, budget: Any, at: str) -> int:
        return finance_of(c).ci_day_spent(c, book, budget, at)

    def ci_reserve(
        self, c: Any, budget: Any, book: Any, remote_id: str, cents: int, at: str, expires_at: str
    ) -> tuple[bool, str]:
        return finance_of(c).ci_reserve(c, budget, book, remote_id, cents, at, expires_at)

    def ci_release(self, c: Any, hold_id: str, at: str) -> None:
        finance_of(c).ci_release(c, hold_id, at)

    def ci_post_run(
        self, c: Any, book: Any, at: str, *, github_run_id: str, kind: str, cost_cents: int, hold_id: str
    ) -> str:
        return finance_of(c).ci_post_run(
            c, book, at, github_run_id=github_run_id, kind=kind, cost_cents=cost_cents, hold_id=hold_id
        )

    def turn_brief(self, store: Any, reader: str, also: Any = None) -> Any:
        return _finance_of_store(store).turn_brief(store, reader, also)

    def cutoffs(self, c: Any, at: str | None) -> Any:
        return finance_of(c).cutoffs(c, at)

    def video_cutoff(self, c: Any, actor: str) -> Any:
        return finance_of(c).video_cutoff(c, actor)

    def hook_admin(self, c: Any, viewer: str) -> bool:
        return finance_of(c).hook_admin(c, viewer)

    def reader(self, c: Any, actor: str) -> FinanceReader | None:
        return finance_of(c).reader(c, actor)

    def link_self(self, c: Any) -> None:
        finance_of(c).link_self(c)

    def kept_for_books(self, c: Any, entity_ids: Sequence[str], handled: Iterable[str]) -> list[str]:
        return finance_of(c).kept_for_books(c, entity_ids, handled)

    def owner_active(self, c: Any) -> bool:
        return finance_of(c).owner_active(c)

    def owner_slug(self) -> str:
        return _found(None).owner_slug()

    def revalidate_org(self, c: Any) -> None:
        finance_of(c).revalidate_org(c)

    def ensure_setup(self, c: Any, owner_email: str) -> bool:
        return finance_of(c).ensure_setup(c, owner_email)

    def run_hold(self, c: Any, bot: str, job_id: str) -> bool:
        return finance_of(c).run_hold(c, bot, job_id)

    def run_ended(self, c: Any, job_id: str, turn_id: str, at: str) -> None:
        finance_of(c).run_ended(c, job_id, turn_id, at)

    def ad_spend(self, c: Any) -> AdSpend | Unavailable | None:
        return finance_of(c).ad_spend(c)

    def after_ad_import(self, refresh: Any) -> None:
        _found(None).after_ad_import(refresh)

    def mail_outcome(self, c: Any, row: dict[str, Any], status: str, detail: str) -> None:
        finance_of(c).mail_outcome(c, row, status, detail)

    def demo_books(self, c: Any) -> Any:
        return finance_of(c).demo_books(c)


_STORE_FINANCE = _StoreFinance()


class _NoCutoffs:
    """No budget at its cutoff: Finance holds no bot."""

    def of(self, bot: str) -> None:
        del bot
        return None


class FinanceOff:
    """Finance where a company runs it Off (backend/module_state.py): each hook answers as a company without Finance,
    explicitly, and never reaches Finance's code or falls back to the process's Finance. What the books keep from an
    erase is still kept (`kept`, Finance's own reader, handed in by its registration): Finance's records stay whole
    while it is off, so a contact on a retained bill or invoice is never erased under them."""

    def __init__(self, kept: Any) -> None:
        self._kept = kept

    def is_set_up(self, c: Any) -> bool:
        return False

    def events_waiting(self, c: Any) -> bool:
        return False

    def books_check(self, c: Any, auth: Any, at: str) -> dict[str, Any]:
        return {"words": OFF_WORDS, "items": []}

    def books_watch(self, c: Any, auth: Any, at: str) -> dict[str, Any]:
        return {"words": OFF_WORDS, "items": []}

    def rules_digest(self, c: Any, auth: Any, at: str) -> dict[str, Any]:
        return {"words": OFF_WORDS, "items": []}

    def ensure_owner(self, c: Any, onboarding: Any, auth: Any) -> Any:
        return None

    def filing(self, c: Any, owner: str) -> tuple[str | None, str | None]:
        return None, None

    def bill_emailed(self, c: Any, item: dict[str, Any]) -> None:
        return None

    def bills_drain(self, service: Any, store: Any, blobs: Any, files: Any) -> None:
        return None

    def ci_book(self, c: Any) -> Any:
        return None  # no book: the CI day's dollar budget neither refuses nor holds (backend/ci_runs.py)

    def ci_budget(self, c: Any, book: Any) -> Any:
        return None

    def ci_day_share(self, c: Any, at: str) -> tuple[Any, int | None]:
        return None, None

    def ci_day_spent(self, c: Any, book: Any, budget: Any, at: str) -> int:
        return 0

    def ci_reserve(
        self, c: Any, budget: Any, book: Any, remote_id: str, cents: int, at: str, expires_at: str
    ) -> tuple[bool, str]:
        return True, ""

    def ci_release(self, c: Any, hold_id: str, at: str) -> None:
        return None

    def ci_post_run(
        self, c: Any, book: Any, at: str, *, github_run_id: str, kind: str, cost_cents: int, hold_id: str
    ) -> str:
        return ""

    def turn_brief(self, store: Any, reader: str, also: Any = None) -> Any:
        return None

    def cutoffs(self, c: Any, at: str | None) -> Any:
        return _NoCutoffs()

    def video_cutoff(self, c: Any, actor: str) -> Any:
        return None

    def hook_admin(self, c: Any, viewer: str) -> bool:
        return False

    def reader(self, c: Any, actor: str) -> FinanceReader | None:
        return None  # the Directory then grants nothing through a book's contacts (backend/entities/visible.py)

    def link_self(self, c: Any) -> None:
        return None

    def kept_for_books(self, c: Any, entity_ids: Sequence[str], handled: Iterable[str]) -> list[str]:
        return list(self._kept(c, entity_ids, handled))

    def owner_active(self, c: Any) -> bool:
        return False

    def owner_slug(self) -> str:
        return _found(None).owner_slug() if _finance is not None else ""

    def revalidate_org(self, c: Any) -> None:
        return None

    def ensure_setup(self, c: Any, owner_email: str) -> bool:
        return False

    def run_hold(self, c: Any, bot: str, job_id: str) -> bool:
        return False  # no hold, no refusal: the run is not held on a Finance budget

    def run_ended(self, c: Any, job_id: str, turn_id: str, at: str) -> None:
        return None

    def ad_spend(self, c: Any) -> AdSpend | Unavailable | None:
        return UNAVAILABLE

    def after_ad_import(self, refresh: Any) -> None:
        return None

    def mail_outcome(self, c: Any, row: dict[str, Any], status: str, detail: str) -> None:
        return None

    def demo_books(self, c: Any) -> Any:
        return None


OFF_WORDS = "Finance is off for this company"


def register_market(area: Market) -> None:
    global _market
    _market = area


def register_lenses(area: Lenses) -> None:
    global _lenses
    _lenses = area


def finance() -> Finance:
    """Finance as Core reaches it, per store (finance_of). A LookupError only while no Finance is registered at all:
    a store that registered its own (Finance Off) reaches it even when the process registered none."""
    if _finance is None and not _finance_stores.any():
        raise LookupError(NOT_REGISTERED)
    return _STORE_FINANCE


def market() -> Market:
    if _market is None:
        raise LookupError("Market is not registered: call backend.api_routing.register_modules() first")
    return _market


def lenses() -> Lenses:
    if _lenses is None:
        raise LookupError("Lenses is not registered: call backend.api_routing.register_modules() first")
    return _lenses
