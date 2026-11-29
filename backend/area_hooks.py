# pyright: strict
"""How Core reaches Finance and Market, the Non-Core areas still at the top of backend/, without importing them
(scripts/landmines.py `core-imports-app`). Each area registers here what Core calls of it
(backend/modules/areas/registration.py, called by backend/api_routing.py register_modules), and Core reads it with
`finance()` or `market()`.

- Finance (backend/finance/ and the Finance Owner, backend/bookkeeper.py): the scheduler's Finance tick and the Finance
  Owner's checks, an automation's routine filed in the Finance pipeline, and a payee's fingerprint in the vault rotation.
  Finance's own jobs and setup still go through backend/finance/actions.py, the one bridge Core imports.
- Market (backend/market.py, market_briefing.py, market_watch.py): who may post the week's briefing from an automation,
  the post itself, and the page monitors' daily read.

Every process that serves Core registers first: create_app, `manage.py` commands and the test session. A process that
did not gets a LookupError naming the missing step, never a silent default, so an area that is not there cannot look
set up or empty."""

from typing import Any, Protocol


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

    def payee_details_hash(self, method: str, info: dict[str, Any]) -> str:
        """The unkeyed digest of where a payee's money goes (method and account, or the mailing address)."""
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


_finance: Finance | None = None
_market: Market | None = None


def register_finance(area: Finance) -> None:
    global _finance
    _finance = area


def register_market(area: Market) -> None:
    global _market
    _market = area


def finance() -> Finance:
    if _finance is None:
        raise LookupError("Finance is not registered: call backend.api_routing.register_modules() first")
    return _finance


def market() -> Market:
    if _market is None:
        raise LookupError("Market is not registered: call backend.api_routing.register_modules() first")
    return _market
