# pyright: strict
"""Growth plugs into Core here. Core imports nothing under backend/modules/ (scripts/landmines.py
`core-imports-module`): each place Core needs Growth has a hook, and `register` fills them all. backend/api_routing.py
`register_modules` calls it in each process (create_app, `manage.py` before each command that runs Core, the test
session); calling it again changes nothing.

- KPIs (backend/kpis.py): a reading may cross a channel's line, and a KPI's tree fields follow Growth's rule;
- OKs (backend/task_asks.py): a bot's Growth proposal, who may OK it and what an OK does;
- vault rotation (backend/vault_rotate.py): a source's sealed signing secret.

Growth's routes are installed by backend/app.py."""

from typing import Any

from backend import kpis, task_asks, vault_rotate

from . import growth, growth_brief, growth_proposals, growth_sync

# Untyped modules, used with the types they have. Each hook reads its module when it runs, not when it registered,
# so a test that patches a Growth function reaches the one that runs.
_kpis: Any = kpis
_growth: Any = growth
_proposals: Any = growth_proposals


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
    _kpis.register_after_reading(after_reading)
    _kpis.register_tree_rule(tree_rule)
    task_asks.register_on_ok("growth", proposal_ok)
    task_asks.register_may_ok("growth", proposal_may_ok)
    vault_rotate.register_context("growth_source_secrets.signing_secret", source_context)
