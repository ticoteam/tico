"""Core reaches Growth only through the hooks Growth registers (backend/modules/growth/registration.py): one call fills
each, a second changes nothing, and a hook Growth never filled is a stop (backend/api_routing.py register_modules)."""

import pytest

from backend import api_routing, cards, kpis, task_asks, vault_rotate
from backend.modules.growth import registration


def test_each_core_hook_holds_growths_once_however_often_it_registers():
    api_routing.register_modules()
    api_routing.register_modules()
    assert isinstance(cards.growth_reads(), registration.GrowthCards)
    assert kpis.AFTER_READING.count(registration.after_reading) == 1
    assert kpis._tree_rule == [registration.tree_rule]
    assert task_asks.ON_OK["growth"] is registration.proposal_ok
    assert task_asks.MAY_OK["growth"] is registration.proposal_may_ok
    assert vault_rotate.CONTEXTS["growth_source_secrets.signing_secret"] is registration.source_context


def test_without_growth_its_reads_and_its_tree_rule_stop(monkeypatch):
    with pytest.raises(RuntimeError, match="Growth is not registered"):
        cards.GrowthReads().sources(None)
    monkeypatch.setattr(kpis, "_tree_rule", [])
    kpis.save_tree(None, "p1", "k1", {})  # nothing to write needs no rule
    with pytest.raises(RuntimeError, match="tree fields"):
        kpis.save_tree(None, "p1", "k1", {"growth_role": "north_star"})
