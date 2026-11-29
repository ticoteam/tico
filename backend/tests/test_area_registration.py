"""Core reaches Finance (its reads and the Finance Owner) and Market only through backend/area_hooks.py, which
backend/modules/areas/registration.py fills from api_routing.register_modules: the scheduler, the automation steps and
the vault rotation import neither (scripts/landmines.py core-imports-app)."""

import importlib.util
from pathlib import Path

import pytest

from backend import api_routing, area_hooks

ROOT = Path(__file__).resolve().parents[2]
REWIRED = ("backend/scheduler.py", "backend/automation_actions.py")


def _landmines(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))  # landmines.py imports its sibling helpers
    spec = importlib.util.spec_from_file_location("landmines_for_areas", ROOT / "scripts" / "landmines.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_scheduler_and_automation_steps_import_no_finance_bookkeeper_or_market(monkeypatch):
    L = _landmines(monkeypatch)
    for path in REWIRED:
        text = (ROOT / path).read_text(encoding="utf-8")
        assert L.core_imports_app(path, text) == [], path


def test_the_vault_rotation_imports_nothing_of_finance(monkeypatch):
    L = _landmines(monkeypatch)
    path = "backend/vault_rotate.py"
    text = (ROOT / path).read_text(encoding="utf-8")
    lines = text.splitlines()
    finance = [n for n in L.core_imports_app(path, text) if "finance" in lines[n - 1]]
    assert finance == []


def test_each_area_hook_holds_its_registration_once_however_often_it_registers():
    from backend.modules.areas import registration as areas

    api_routing.register_modules()
    api_routing.register_modules()
    assert area_hooks.finance() is areas.FINANCE
    assert area_hooks.market() is areas.MARKET


def test_an_area_nobody_registered_is_an_error_not_a_quiet_default(monkeypatch):
    monkeypatch.setattr(area_hooks, "_finance", None)
    monkeypatch.setattr(area_hooks, "_market", None)
    with pytest.raises(LookupError, match="register_modules"):
        area_hooks.finance()
    with pytest.raises(LookupError, match="register_modules"):
        area_hooks.market()


def test_the_hooks_call_each_module_as_it_is_when_they_run(monkeypatch):
    """A patch of the area's own module (a test's, or a reload's) is what Core reaches, never a copy taken at
    registration."""
    from backend import bookkeeper, market, market_watch
    from backend.finance import reads as finance_reads
    from backend.finance.core import feeds

    api_routing.register_modules()
    monkeypatch.setattr(bookkeeper, "check", lambda c, auth, at: {"words": "check", "items": []})
    monkeypatch.setattr(bookkeeper, "watch", lambda c, auth, at: {"words": "watch", "items": []})
    monkeypatch.setattr(bookkeeper, "rules_digest", lambda c, auth, at: {"words": "digest", "items": []})
    monkeypatch.setattr(bookkeeper, "filing", lambda c, owner: ("finance", owner))
    monkeypatch.setattr(finance_reads, "is_set_up", lambda c: "set up")
    monkeypatch.setattr(finance_reads, "events_waiting", lambda c: "waiting")
    monkeypatch.setattr(feeds, "details_hash", lambda method, info: f"{method}:{info['n']}")
    monkeypatch.setattr(market, "WRITERS", ("bot:x",))
    ticked: list[object] = []
    monkeypatch.setattr(market_watch, "tick", lambda store, at=None: ticked.append((store, at)))
    finance = area_hooks.finance()
    assert finance.books_check(None, None, "t")["words"] == "check"
    assert finance.books_watch(None, None, "t")["words"] == "watch"
    assert finance.rules_digest(None, None, "t")["words"] == "digest"
    assert finance.filing(None, "bot:owner") == ("finance", "bot:owner")
    assert finance.is_set_up(None) == "set up"
    assert finance.events_waiting(None) == "waiting"
    assert finance.payee_details_hash("ach", {"n": 1}) == "ach:1"
    m = area_hooks.market()
    assert m.writers() == ("bot:x",)
    m.watch_tick("store", "at")
    assert ticked == [("store", "at")]
