# pyright: strict
"""Growth plugs into Core here. Core imports nothing under backend/modules/ (scripts/landmines.py
`core-imports-module`): each place Core needs Growth has a hook, and `register` fills them all. backend/api_routing.py
`register_modules` calls it in each process (create_app, `manage.py` before each command that runs Core, the test
session); calling it again changes nothing.

- the Growth page's cards (backend/cards.py): its sources, months, numbers, channels, cohorts, marketing tasks and
  first open;
- KPIs (backend/kpis.py): a reading may cross a channel's line, and a KPI's tree fields follow Growth's rule;
- OKs (backend/task_asks.py): a bot's Growth proposal, who may OK it and what an OK does;
- vault rotation (backend/vault_rotate.py): a source's sealed signing secret.

Growth's routes are installed by backend/app.py."""

from typing import Any

from backend import cards, hubdb, kpis, task_asks, vault_rotate

from . import growth, growth_brief, growth_computed, growth_numbers, growth_proposals, growth_setup, growth_sync
from . import marketing_tasks

# Untyped modules, used with the types they have. Each hook reads its module when it runs, not when it registered,
# so a test that patches a Growth function reaches the one that runs.
_cards: Any = cards
_kpis: Any = kpis
_growth: Any = growth
_numbers: Any = growth_numbers
_marketing: Any = marketing_tasks
_proposals: Any = growth_proposals
_hub: Any = hubdb


class GrowthCards(cards.GrowthReads):
    """What the Growth page's cards read (backend/cards.py GrowthReads)."""

    unknown: str = _growth.UNKNOWN

    def sources(self, c: Any) -> dict[str, Any]:
        rows: list[dict[str, Any]] = _hub._rows(c.execute(f"SELECT {growth_sync.listed(c)} FROM gtm_sources"))
        return {  # never the stored files
            r["id"]: {**growth_sync.view(r), "owner_ref": r.get("owner_ref"), "retired": bool(r.get("retired_at"))}
            for r in rows
        }

    def months(self, c: Any, count: int | None = None) -> list[str]:
        return _numbers._window(c, _numbers.MONTHS_MAX if count is None else count)

    def numbers(self, c: Any, auth: Any, who: Any, months: int, hidden: Any, until: str | None) -> dict[str, Any]:
        return _numbers.numbers(c, auth, who, months, hidden, until=until)

    def channels(self, c: Any, include_retired: bool = False) -> list[dict[str, Any]]:
        return _growth.channels(c, include_retired=include_retired)

    def has_facts(self, c: Any) -> bool:
        return growth_computed.has_facts(c)

    def computed(self, c: Any, auth: Any, who: Any, month: str) -> dict[str, Any]:
        return growth_computed.computed(c, auth, who, month=month)

    def cohorts(self, c: Any, month: str) -> list[dict[str, Any]]:
        return _growth.cohorts(c, month=month, limit=_growth.COHORTS_MAX)

    def marketing_tasks(self, ctx: Any) -> list[dict[str, Any]]:
        return _marketing.open_tasks(ctx)

    def first_open(self, store: Any, auth: Any, who: Any, out: dict[str, Any]) -> dict[str, Any]:
        return growth_setup.attach(store, auth, who, out, seen=True)


def after_reading(c: Any, kpi_id: str, actor: str) -> None:
    """A channel whose KPI or guardrail this is may have crossed a line: its owner is told, and a failure never undoes
    the reading (growth_brief.safely)."""
    growth_brief.safely(growth_brief.check_kpi, c, kpi_id, actor)


def tree_rule(c: Any, actor: str, kpi_id: str, fields: dict[str, Any]) -> None:
    _growth.kpi_fields(c, actor, kpi_id, fields)


def proposal_ok(c: Any, grant: Any, ctx: Any) -> None:
    _proposals.ok_given(c, grant, ctx)


def proposal_may_ok(c: Any, person: str, grant: Any) -> str | None:
    return _proposals.may_ok(c, person, grant)


def source_context(source_id: str) -> str:
    return growth_sync.sealed_as(source_id)


def register() -> None:
    _cards.register_growth(GrowthCards())
    _kpis.register_after_reading(after_reading)
    _kpis.register_tree_rule(tree_rule)
    task_asks.register_on_ok("growth", proposal_ok)
    task_asks.register_may_ok("growth", proposal_may_ok)
    vault_rotate.register_context("growth_source_secrets.signing_secret", source_context)
