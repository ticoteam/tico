# pyright: strict
"""Market and the lenses plug into Core here. Core imports neither (scripts/landmines.py `core-imports-app`): Core names
what it needs of each in backend/area_hooks.py, and `register` fills it. backend/api_routing.py `register_modules`
calls it once a process; calling it again changes nothing. Finance registers itself
(backend/modules/finance/registration.py, A-4).

- Market: who may post the week's briefing, the post, the page monitors' daily read, the company file's market part
  (backend/modules/market/market_company_file.py), a watched page's read and change (listening), and the market pages and who may
  write them (the Librarian's research requests); the market notes, the Librarian's market history, a claim readable
  in a task, when the daily curate routine (as shipped) has nothing to read, and at a store's start the Librarian's
  market routines and the market snapshot.
- Lenses: a lens's name, for a strategy proposal a lens filed.

Each method reads its area's module when it runs, not when it registered, so the function that runs is always the
module's current one (a test's patch included)."""

from types import SimpleNamespace
from typing import Any

from backend import area_hooks, lenses, market, market_briefing, market_watch
from backend.modules.market import market_company_file

_market: Any = market  # untyped or loosely typed modules, used with the types they have
_market_briefing: Any = market_briefing
_market_watch: Any = market_watch
_market_company_file: Any = market_company_file
_lenses: Any = lenses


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

    def ensure_curator(self, c: Any) -> Any:
        return _market.ensure_curator(c)

    def seed_snapshot(self, c: Any, registry_dir: Any) -> list[str]:
        return _market.seed(c, document=_market.load_snapshot(registry_dir))


class Lenses:
    def name(self, lens_id: Any) -> str | None:
        found = _lenses.lens(lens_id)
        return found["name"] if found else None


MARKET = Market()
LENSES = Lenses()


def register() -> None:
    area_hooks.register_market(MARKET)
    area_hooks.register_lenses(LENSES)
