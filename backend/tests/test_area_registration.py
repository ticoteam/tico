"""Core reaches Finance (its reads and the Finance Owner) and Market only through backend/area_hooks.py, which
backend/modules/areas/registration.py fills from api_routing.register_modules. That the scheduler, the automation
steps and the vault rotation import neither is scripts/tests/test_landmines.py's to check."""

import pytest

from backend import api_routing, area_hooks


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
    """Each hook reads its module through the registration's own alias when it runs, never a function copied at
    registration: stand-ins swapped in after register_modules are what Core reaches."""
    from types import SimpleNamespace

    from backend.modules.areas import registration as areas

    api_routing.register_modules()
    ticked: list[object] = []
    posted: list[tuple[object, ...]] = []
    books = SimpleNamespace(
        check=lambda c, auth, at: {"words": "check", "items": []},
        watch=lambda c, auth, at: {"words": "watch", "items": []},
        rules_digest=lambda c, auth, at: {"words": "digest", "items": []},
        ensure=lambda c, onboarding, auth: "owner",
        filing=lambda c, owner: ("finance", owner),
    )
    briefing = SimpleNamespace(
        this_week=lambda: "2026-W48",
        post=lambda c, who, week, title, body, items, source=None: (
            posted.append((who.actor, week, title, body, items, source)) or {"week": week}
        ),
    )
    monkeypatch.setattr(areas, "_bookkeeper", books)
    monkeypatch.setattr(
        areas, "_finance_reads", SimpleNamespace(is_set_up=lambda c: True, events_waiting=lambda c: True)
    )
    monkeypatch.setattr(areas, "_feeds", SimpleNamespace(details_hash=lambda method, info: f"{method}:{info['n']}"))
    monkeypatch.setattr(areas, "_market", SimpleNamespace(WRITERS=["bot:x"]))
    monkeypatch.setattr(areas, "_market_briefing", briefing)
    monkeypatch.setattr(areas, "_market_watch", SimpleNamespace(tick=lambda store, at=None: ticked.append((store, at))))
    finance = area_hooks.finance()
    assert finance.books_check(None, None, "t")["words"] == "check"
    assert finance.books_watch(None, None, "t")["words"] == "watch"
    assert finance.rules_digest(None, None, "t")["words"] == "digest"
    assert finance.ensure_owner(None, None, None) == "owner"
    assert finance.filing(None, "bot:owner") == ("finance", "bot:owner")
    assert finance.is_set_up(None) is True and finance.events_waiting(None) is True
    assert finance.payee_details_hash("ach", {"n": 1}) == "ach:1"
    market = area_hooks.market()
    assert market.writers() == ("bot:x",)
    assert market.post_briefing(None, "bot:x", "Title", "Body", {"run": "r"}) == "2026-W48"
    assert posted == [("bot:x", "2026-W48", "Title", "Body", None, {"run": "r"})]
    market.watch_tick("store", "at")
    assert ticked == [("store", "at")]
