"""Core reaches Finance (its reads and the Finance Owner) only through backend/area_hooks.py, which
backend/modules/finance/registration.py fills from api_routing.register_modules. That no Core file but backend/app.py
imports it is scripts/tests/test_landmines.py's to check."""

import pytest

from backend import api_routing, area_hooks


def test_each_area_hook_holds_its_registration_once_however_often_it_registers():
    from backend.modules.finance import registration as finance_reg

    api_routing.register_modules()
    api_routing.register_modules()
    assert (
        area_hooks.finance_of(None) is finance_reg.FINANCE
    )  # finance() reaches it per store: backend/tests/test_store_hooks.py


def test_an_area_nobody_registered_is_an_error_not_a_quiet_default(monkeypatch):
    monkeypatch.setattr(area_hooks, "_finance", None)
    with pytest.raises(LookupError, match="register_modules"):
        area_hooks.finance()


def test_the_hooks_call_each_module_as_it_is_when_they_run(monkeypatch):
    """Each hook reads its module through the registration's own alias when it runs, never a function copied at
    registration: stand-ins swapped in after register_modules are what Core reaches."""
    from types import SimpleNamespace

    from backend.modules.finance import registration as finance_reg

    api_routing.register_modules()
    books = SimpleNamespace(
        check=lambda c, auth, at: {"words": "check", "items": []},
        watch=lambda c, auth, at: {"words": "watch", "items": []},
        rules_digest=lambda c, auth, at: {"words": "digest", "items": []},
        ensure=lambda c, onboarding, auth: "owner",
        filing=lambda c, owner: ("finance", owner),
    )
    monkeypatch.setattr(finance_reg, "_bookkeeper", books)
    monkeypatch.setattr(
        finance_reg, "_finance_reads", SimpleNamespace(is_set_up=lambda c: True, events_waiting=lambda c: True)
    )
    finance = area_hooks.finance()
    assert finance.books_check(None, None, "t")["words"] == "check"
    assert finance.books_watch(None, None, "t")["words"] == "watch"
    assert finance.rules_digest(None, None, "t")["words"] == "digest"
    assert finance.ensure_owner(None, None, None) == "owner"
    assert finance.filing(None, "bot:owner") == ("finance", "bot:owner")
    assert finance.is_set_up(None) is True and finance.events_waiting(None) is True


def test_the_bills_hooks_core_files_reach_call_the_module_as_it_is_when_they_run(monkeypatch):
    """Inbound mail (C-5d) reaches the bills address through the hooks: stand-ins swapped in after register_modules are
    what it calls."""
    from types import SimpleNamespace

    from backend.modules.finance import registration as finance_reg

    api_routing.register_modules()
    calls: list[tuple[object, ...]] = []
    monkeypatch.setattr(
        finance_reg,
        "_bills_address",
        SimpleNamespace(
            emailed=lambda c, item: calls.append(("emailed", item)),
            drain=lambda service, store, blobs, files: calls.append(("drain", service, store, blobs, files)),
        ),
    )
    finance = area_hooks.finance()
    finance.bill_emailed(None, {"id": 1})
    finance.bills_drain("service", "store", "blobs", "files")
    assert calls == [
        ("emailed", {"id": 1}),
        ("drain", "service", "store", "blobs", "files"),
    ]


def test_the_finance_hooks_the_rest_of_core_reaches_call_each_module_as_it_is_when_they_run(monkeypatch):
    """CI build time, the turn's Finance lines, the budget cutoffs, Finance's triggers, the Directory's read rule and
    erase, and the Finance Owner's state and slug (C-5e) reach Finance through the hooks: stand-ins swapped in after
    register_modules are what Core calls."""
    from types import SimpleNamespace

    from backend import updates
    from backend.entities import visible
    from backend.modules.finance import registration as finance_reg

    api_routing.register_modules()
    calls: list[tuple[object, ...]] = []
    ci = SimpleNamespace(
        current_book=lambda c: "book",
        ci_budget=lambda c, book: ("budget", book),
        day_share=lambda c, at: ("budget", 500),
        day_spent=lambda c, book, found, at: 120,
        reserve=lambda c, found, book, remote_id, cents, at, expires_at: (True, f"hold:{remote_id}:{cents}"),
        release_unused=lambda c, hold_id, at: calls.append(("release", hold_id, at)),
        post_run=lambda c, book, at, **kw: f"entry:{kw['github_run_id']}:{kw['cost_cents']}",
    )
    monkeypatch.setattr(finance_reg, "_finance_ci", ci)
    monkeypatch.setattr(
        finance_reg, "_finance_brief", SimpleNamespace(turn_start=lambda store, reader, also=None: {"reader": reader})
    )
    monkeypatch.setattr(
        finance_reg,
        "_finance_reads",
        SimpleNamespace(
            cutoffs=lambda c, at: ("cutoffs", at),
            video_cutoff=lambda c, actor: ("video", actor),
            hook_admin=lambda c, viewer: viewer == "human:owner",
        ),
    )
    view = SimpleNamespace(everything=False)
    monkeypatch.setattr(
        finance_reg,
        "_finance_context",
        SimpleNamespace(is_set_up=lambda c: c == "books", load=lambda c: SimpleNamespace(view=lambda actor: view)),
    )
    monkeypatch.setattr(
        finance_reg,
        "_finance_visible",
        SimpleNamespace(named_all_time=lambda ctx, v, ids: {i: i == "contact-a" for i in ids} if v is view else {}),
    )
    monkeypatch.setattr(
        finance_reg,
        "_finance_directory",
        SimpleNamespace(
            link_self=lambda c: calls.append(("link_self", c)),
            kept_for_books=lambda c, ids, handled: [f"bills:{i}" for i in sorted(set(ids) - set(handled))],
        ),
    )
    monkeypatch.setattr(finance_reg, "_bookkeeper", SimpleNamespace(active=lambda c: c == "on", SLUG="books-bot"))
    finance = area_hooks.finance()
    assert finance.ci_book(None) == "book"
    assert finance.ci_budget(None, "book") == ("budget", "book")
    assert finance.ci_day_share(None, "t") == ("budget", 500)
    assert finance.ci_day_spent(None, "book", "budget", "t") == 120
    assert finance.ci_reserve(None, "budget", "book", "run-1", 40, "t", "later") == (True, "hold:run-1:40")
    finance.ci_release(None, "hold-1", "t")
    assert finance.ci_post_run(None, "book", "t", github_run_id="9", kind="pr", cost_cents=7, hold_id="") == "entry:9:7"
    assert finance.turn_brief(None, "bot:x") == {"reader": "bot:x"}
    assert finance.cutoffs(None, "t") == ("cutoffs", "t")
    assert finance.video_cutoff(None, "bot:x") == ("video", "bot:x")
    assert finance.hook_admin(None, "human:owner") is True and finance.hook_admin(None, "bot:x") is False
    assert finance.reader("no books", "human:a") is None
    reader = finance.reader("books", "human:a")
    assert reader is not None and reader.everything is False
    assert reader.names_shown(["contact-a", "contact-b"]) == {"contact-a": True, "contact-b": False}
    finance.link_self("conn")
    assert finance.kept_for_books(None, ["e1", "e2"], iter(["e2"])) == ["bills:e1"]
    assert finance.owner_active("on") is True and finance.owner_active("off") is False
    assert finance.owner_slug() == "books-bot"
    assert calls == [("release", "hold-1", "t"), ("link_self", "conn")]
    # Core's own callers read the same stand-ins: the Directory's read rule asks Finance's reader which book contacts
    # a reader may see.
    fin = visible._finance("books", "human:a")
    assert visible._finance_book(None, None, fin, ["contact-a", "contact-b"]) == ("contact-a",)
    view.everything = True
    assert visible._finance_book(None, None, fin, ["contact-a"]) is None


def test_finances_setup_at_each_start_reaches_finance_through_its_hook(monkeypatch):
    """backend/app.py's start sets Finance up (idempotent) through area_hooks, not by importing finance.actions (A-3b):
    the stand-in swapped in after register_modules is what it calls."""
    from types import SimpleNamespace

    from backend.modules.finance import registration as finance_reg

    api_routing.register_modules()
    set_up: list[tuple[object, str]] = []
    monkeypatch.setattr(
        finance_reg,
        "_finance_actions",
        SimpleNamespace(ensure_setup=lambda c, owner: set_up.append((c, owner)) or True),
    )
    assert area_hooks.finance().ensure_setup("conn", "owner@example.test") is True
    assert set_up == [("conn", "owner@example.test")]
