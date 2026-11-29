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


def test_the_market_and_bills_hooks_core_files_reach_call_each_module_as_it_is_when_they_run(monkeypatch):
    """Company import, listening, the Librarian and inbound mail (C-5d) reach Market and the bills address through the
    hooks: stand-ins swapped in after register_modules are what they call."""
    from types import SimpleNamespace

    from backend.modules.areas import registration as areas

    api_routing.register_modules()
    calls: list[tuple[object, ...]] = []
    company_file = SimpleNamespace(
        import_segments=lambda c, actor, market, company, skipped: (
            calls.append(("segments", market)) or {"k": "segment/k"}
        ),
        import_players=lambda c, actor, players, segments, company, skipped: (
            calls.append(("players", segments)) or ["p"]
        ),
        import_posts=lambda c, actor, posts, skipped: calls.append(("posts", posts)) or ["i"],
    )
    watch = SimpleNamespace(
        read=lambda url: {"status": "ok", "text": url},
        normalize=lambda text: text.strip(),
        TEXT_MAX=3,
        changes=lambda old, new: ([old], [new]),
        size_of=lambda removed, added: len(removed) + len(added),
        MIN_CHANGE=2,
        excerpt=lambda removed, added: f"-{removed[0]} +{added[0]}",
    )
    monkeypatch.setattr(areas, "_market_company_file", company_file)
    monkeypatch.setattr(areas, "_market_watch", watch)
    monkeypatch.setattr(
        areas, "_market", SimpleNamespace(PAGES=(("market/x", "X"),), require_writer=lambda who: calls.append(who))
    )
    monkeypatch.setattr(
        areas,
        "_bills_address",
        SimpleNamespace(
            emailed=lambda c, item: calls.append(("emailed", item)),
            drain=lambda service, store, blobs, files: calls.append(("drain", service, store, blobs, files)),
        ),
    )
    market = area_hooks.market()
    assert market.company_file_segments(None, "a", {"m": 1}, "Co", []) == {"k": "segment/k"}
    assert market.company_file_players(None, "a", [], {"k": "segment/k"}, "Co", []) == ["p"]
    assert market.company_file_posts(None, "a", [{"url": "u"}], []) == ["i"]
    assert market.read_page("https://x") == {"status": "ok", "text": "https://x"}
    assert market.page_text("  abcdef ") == "abc"
    assert market.page_change("old", "new") == ("new", "-old +new")
    monkeypatch.setattr(watch, "MIN_CHANGE", 3)
    assert market.page_change("old", "new") is None
    assert market.pages() == (("market/x", "X"),)
    market.require_writer("who")
    finance = area_hooks.finance()
    finance.bill_emailed(None, {"id": 1})
    finance.bills_drain("service", "store", "blobs", "files")
    assert calls == [
        ("segments", {"m": 1}),
        ("players", {"k": "segment/k"}),
        ("posts", [{"url": "u"}]),
        "who",
        ("emailed", {"id": 1}),
        ("drain", "service", "store", "blobs", "files"),
    ]
