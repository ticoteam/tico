# pyright: strict
"""Finance and Market plug into Core here. Core imports neither (scripts/landmines.py `core-imports-app`): Core names
what it needs of each in backend/area_hooks.py, and `register` fills it. backend/api_routing.py `register_modules`
calls it once a process; calling it again changes nothing.

- Finance: whether its books are set up and its events wait (the scheduler's Finance tick), the Finance Owner's
  checks, Watch and rules digest and building the Finance Owner (backend/bookkeeper.py), where a Finance Owner's
  routine is filed (an automation's run step), a payee's bank-details digest (the vault rotation), and the bills
  address's emailed bills and their drain (inbound mail, backend/bills_address.py).
- Market: who may post the week's briefing, the post, the page monitors' daily read, the company file's market part
  (backend/modules/market/market_company_file.py), a watched page's read and change (listening), and the market pages and who may
  write them (the Librarian's research requests).

Each method reads its area's module when it runs, not when it registered, so the function that runs is always the
module's current one (a test's patch included)."""

from types import SimpleNamespace
from typing import Any

from backend import area_hooks, bills_address, bookkeeper, market, market_briefing, market_watch
from backend.modules.market import market_company_file
from backend.finance import reads as finance_reads
from backend.finance.core import feeds

_bookkeeper: Any = bookkeeper  # untyped or loosely typed modules, used with the types they have
_market: Any = market
_market_briefing: Any = market_briefing
_market_watch: Any = market_watch
_finance_reads: Any = finance_reads
_feeds: Any = feeds
_bills_address: Any = bills_address
_market_company_file: Any = market_company_file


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


FINANCE = Finance()
MARKET = Market()


def register() -> None:
    area_hooks.register_finance(FINANCE)
    area_hooks.register_market(MARKET)
