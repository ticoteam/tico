"""Core reaches Finance (its reads and the Finance Owner), Market and the lenses only through backend/area_hooks.py,
which backend/modules/finance/registration.py (Finance), backend/modules/market/registration.py (Market) and
backend/modules/areas/registration.py (the lenses) fill from api_routing.register_modules. That no Core file but
backend/app.py imports any of them is scripts/tests/test_landmines.py's to check."""

from pathlib import Path

import pytest

from backend import api_routing, area_hooks


def test_each_area_hook_holds_its_registration_once_however_often_it_registers():
    from backend.modules.areas import registration as areas
    from backend.modules.finance import registration as finance_reg
    from backend.modules.market import registration as market_reg

    api_routing.register_modules()
    api_routing.register_modules()
    assert (
        area_hooks.finance_of(None) is finance_reg.FINANCE
    )  # finance() reaches it per store: backend/tests/test_store_hooks.py
    assert area_hooks.market() is market_reg.MARKET
    assert area_hooks.lenses() is areas.LENSES


def test_market_registers_itself_and_the_areas_registration_keeps_only_the_lenses(monkeypatch):
    """M-2: Market's hook class lives in Market's own package (backend/modules/market/registration.py), as Finance's
    does (A-4), and is always registered (no module_state); backend/modules/areas/registration.py keeps the lenses."""
    from backend.modules.areas import registration as areas
    from backend.modules.market import registration as market_reg

    assert not hasattr(areas, "Market") and not hasattr(areas, "MARKET") and not hasattr(areas, "_market")
    assert market_reg.Market.__module__ == "backend.modules.market.registration"
    monkeypatch.setattr(area_hooks, "_market", None)  # a process before register_modules
    api_routing.register_modules()
    assert area_hooks.market() is market_reg.MARKET


def test_an_area_nobody_registered_is_an_error_not_a_quiet_default(monkeypatch):
    monkeypatch.setattr(area_hooks, "_finance", None)
    monkeypatch.setattr(area_hooks, "_market", None)
    monkeypatch.setattr(area_hooks, "_lenses", None)
    with pytest.raises(LookupError, match="register_modules"):
        area_hooks.finance()
    with pytest.raises(LookupError, match="register_modules"):
        area_hooks.market()
    with pytest.raises(LookupError, match="register_modules"):
        area_hooks.lenses()


def test_the_hooks_call_each_module_as_it_is_when_they_run(monkeypatch):
    """Each hook reads its module through the registration's own alias when it runs, never a function copied at
    registration: stand-ins swapped in after register_modules are what Core reaches."""
    from types import SimpleNamespace

    from backend.modules.finance import registration as finance_reg
    from backend.modules.market import registration as market_reg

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
    monkeypatch.setattr(finance_reg, "_bookkeeper", books)
    monkeypatch.setattr(
        finance_reg, "_finance_reads", SimpleNamespace(is_set_up=lambda c: True, events_waiting=lambda c: True)
    )
    monkeypatch.setattr(market_reg, "_market", SimpleNamespace(WRITERS=["bot:x"]))
    monkeypatch.setattr(market_reg, "_market_briefing", briefing)
    monkeypatch.setattr(
        market_reg, "_market_watch", SimpleNamespace(tick=lambda store, at=None: ticked.append((store, at)))
    )
    finance = area_hooks.finance()
    assert finance.books_check(None, None, "t")["words"] == "check"
    assert finance.books_watch(None, None, "t")["words"] == "watch"
    assert finance.rules_digest(None, None, "t")["words"] == "digest"
    assert finance.ensure_owner(None, None, None) == "owner"
    assert finance.filing(None, "bot:owner") == ("finance", "bot:owner")
    assert finance.is_set_up(None) is True and finance.events_waiting(None) is True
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

    from backend.modules.finance import registration as finance_reg
    from backend.modules.market import registration as market_reg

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
    monkeypatch.setattr(market_reg, "_market_company_file", company_file)
    monkeypatch.setattr(market_reg, "_market_watch", watch)
    monkeypatch.setattr(
        market_reg, "_market", SimpleNamespace(PAGES=(("market/x", "X"),), require_writer=lambda who: calls.append(who))
    )
    monkeypatch.setattr(
        finance_reg,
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
    # Core's own callers read the same stand-ins: the Updates tree leaves the Finance Owner out by its slug, and the
    # Directory's read rule asks Finance's reader which book contacts a reader may see.
    assert "books-bot" in updates.off_tree()
    fin = visible._finance("books", "human:a")
    assert visible._finance_book(None, None, fin, ["contact-a", "contact-b"]) == ("contact-a",)
    view.everything = True
    assert visible._finance_book(None, None, fin, ["contact-a"]) is None


def test_the_market_and_lens_hooks_the_rest_of_core_reaches_call_each_module_as_it_is_when_they_run(monkeypatch):
    """Context search, the market notes, the Librarian's market history and setup text, the daily curate routine's
    skip and a lens's name (C-5e) reach Market and the lenses through the hooks: stand-ins swapped in after
    register_modules are what Core calls."""
    from types import SimpleNamespace

    from backend import goal_asks, routines, strategy, strategy_bot
    from backend.modules.areas import registration as areas
    from backend.modules.market import registration as market_reg

    api_routing.register_modules()
    note = {"id": "doc-1", "title": "Coverage"}
    monkeypatch.setattr(
        market_reg,
        "_market",
        SimpleNamespace(
            page_doc_ids=lambda c: ["doc-1"],
            list_pages=lambda c: [note],
            read_page=lambda c, doc_id: note if doc_id == "doc-1" else None,
            find=lambda c, text, limit=20: {"entities": [{"q": text, "limit": limit}], "evidence": []},
            EVENT_COLUMNS="id, note",
            entity=lambda c, entity_id: {"id": entity_id},
            edge=lambda c, edge_id: {"src": "e-" + edge_id},
            _for_task=lambda text: text.replace("!", "."),
            CURATOR="bot:librarian",
            CURATE_TEXT="Curate the market.",
            nothing_to_curate=lambda c, settings, local: "Nothing new to curate",
        ),
    )
    monkeypatch.setattr(
        areas, "_lenses", SimpleNamespace(lens=lambda lens_id: {"name": "Pre-mortem"} if lens_id == "pm" else None)
    )
    market = area_hooks.market()
    assert market.page_doc_ids(None) == frozenset({"doc-1"})
    assert market.notes(None) == [note]
    assert market.note(None, "doc-1") is note and market.note(None, "doc-2") is None
    assert market.find(None, "acme", 5) == {"entities": [{"q": "acme", "limit": 5}], "evidence": []}
    assert market.event_columns() == "id, note"
    assert market.entity(None, "e1") == {"id": "e1"}
    assert market.edge(None, "1") == {"src": "e-1"}
    assert market.for_task("Look for Acme!") == "Look for Acme."
    curate = {"bot": "librarian", "routine_key": "curate-the-market", "playbook": " Curate the market.\n"}
    assert market.routine_skip(None, None, curate, None) == "Nothing new to curate"
    assert market.routine_skip(None, None, {**curate, "playbook": "Curate it my way."}, None) is None
    assert market.routine_skip(None, None, {**curate, "bot": "general-manager"}, None) is None
    assert area_hooks.lenses().name("pm") == "Pre-mortem" and area_hooks.lenses().name("nope") is None
    # Core's own callers read the same stand-ins.
    monkeypatch.setattr(strategy_bot, "held_routine", lambda c, schedule: None)
    assert routines.no_input(None, None, curate, None) == "Nothing new to curate"
    lens_card = {"kind": "strategy_draft", "payload": {"source": strategy.LENS, "lens": "pm"}}
    assert goal_asks._lens_name(lens_card) == "Pre-mortem"
    assert strategy.card_view(None, lens_card)["lens_name"] == "Pre-mortem"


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


class _RecordedMarket:
    """backend/modules/market/market.py as the registration reaches it, noting the boot's calls: the real module answers each one."""

    def __init__(self, calls: list[object]):
        from backend.modules.market import market

        self._real = market
        self._calls = calls

    def __getattr__(self, name: str) -> object:
        return getattr(self._real, name)

    def ensure_curator(self, c: object) -> object:
        self._calls.append("ensure_curator")
        return self._real.ensure_curator(c)

    def seed(self, c: object, document: object = None) -> object:
        self._calls.append("seed")
        return self._real.seed(c, document=document)


def _a_new_process_reaching(monkeypatch: pytest.MonkeyPatch, calls: list[object]) -> None:
    """A process that has not registered Market yet (no create_app, no manage.py, no test session), whose Market the
    boot's own register_modules call fills with the recorded stand-in."""
    from backend.modules.market import registration as market_reg

    monkeypatch.setattr(area_hooks, "_market", None)
    monkeypatch.setattr(market_reg, "_market", _RecordedMarket(calls))


def _registry(tmp_path):
    import shutil

    import yaml

    registry = tmp_path / "registry"
    registry.mkdir()
    (registry / "hub-access.yaml").write_text(yaml.safe_dump({"owner": "ana@acme.example"}))
    (registry / "goals.yaml").write_text("")  # an install that ships goals: the goals step runs at each start
    shutil.copy(Path(__file__).parent / "fixtures" / "registry" / "market.yaml", registry / "market.yaml")
    return registry


def _librarian_routines(store) -> set[str]:
    """The market routines the Librarian was given: the start's move to Automations (backend/redesign_migration.py)
    retires each row it carries over, so a given routine is a row, retired or not."""
    with store.read() as c:
        return {r[0] for r in c.execute("SELECT routine_key FROM schedules WHERE bot='librarian'")}


@pytest.mark.parametrize("seed_market", [True, False])
def test_a_start_reaches_market_through_its_hook_only_after_it_registers(tmp_path, monkeypatch, seed_market):
    """Store.initialize gives the Librarian its market routines and seeds the market snapshot through
    area_hooks.market(), after its own register_modules: a process that starts a store before anything registered
    Market never meets "Market is not registered". The routines come whether or not the start seeds the market."""
    from backend import bot_settings as BS
    from backend.config import Settings
    from backend.store import H, Store

    settings = Settings(db_path=tmp_path / "hub.db", registry_dir=_registry(tmp_path))
    Store(settings).initialize(seed_market=False)  # the database an earlier start made
    with Store(settings).transaction() as c:
        c.execute(
            "INSERT INTO bots(id,slug,display_name,effort,state,created_at) "
            "VALUES('librarian','librarian','Librarian','','active',?)",
            (H.now(),),
        )
        c.execute("INSERT INTO bot_config(bot,team,owner_id) VALUES('librarian',NULL,'ana')")
        BS.write(c, "librarian", {"runtime": "fake", "host": "keeper"})
    calls: list[object] = []
    _a_new_process_reaching(monkeypatch, calls)

    store = Store(settings)
    store.initialize(seed_market=seed_market)

    # After the goals step, then again (idempotent) with the snapshot, as before M-1.
    assert calls == (["ensure_curator", "ensure_curator", "seed"] if seed_market else ["ensure_curator"])
    assert _librarian_routines(store) == {"curate-the-market", "urgent-market-insight"}
    with store.read() as c:
        seeded = c.execute("SELECT 1 FROM entities WHERE id='company/northwind'").fetchone() is not None
    assert seeded is seed_market


def test_a_registry_import_gives_a_seeded_librarian_its_market_routines_through_the_hook(tmp_path, monkeypatch):
    """Store.seed, the first import of the roster, gives a Librarian it brings its market routines at once, through
    area_hooks.market(), as the start that registered Market already did before it."""
    import yaml

    from backend.config import Settings
    from backend.store import Store

    registry = _registry(tmp_path)
    (registry / "people.yaml").write_text(
        yaml.safe_dump(
            {
                "default_user": "ana",
                "teams": {},
                "people": [{"id": "ana", "name": "Ana", "email": "ana@acme.example", "primary_for": ["*"]}],
            }
        )
    )
    (registry / "employees.yaml").write_text(
        yaml.safe_dump({"employees": [{"name": "librarian", "display_name": "Librarian", "status": "active"}]})
    )
    calls: list[object] = []
    _a_new_process_reaching(monkeypatch, calls)
    store = Store(Settings(db_path=tmp_path / "hub.db", registry_dir=registry))
    store.initialize(seed_market=False)
    calls.clear()

    store.seed()

    assert calls == ["ensure_curator"]
    assert _librarian_routines(store) == {"curate-the-market", "urgent-market-insight"}


def test_a_restore_start_with_no_goals_file_leaves_the_market_analyst_and_its_work_alone(tmp_path, monkeypatch):
    """A start that seeds no market and reads no goals file (backend/backup.py restores with seed_market=False) never
    reaches Market's curator step, as before M-1: a configured Market Analyst in the restored database stays active and
    keeps its open task, and the Librarian is given no routine."""
    from backend import bot_settings as BS
    from backend.config import Settings
    from backend.store import H, Store

    registry = _registry(tmp_path)
    (registry / "goals.yaml").unlink()
    settings = Settings(db_path=tmp_path / "hub.db", registry_dir=registry)
    Store(settings).initialize(seed_market=False)
    with Store(settings).transaction() as c:
        for slug, name in (("librarian", "Librarian"), ("market-analyst", "Market Analyst")):
            c.execute(
                "INSERT INTO bots(id,slug,display_name,effort,state,created_at) VALUES(?,?,?,'','active',?)",
                (slug, slug, name, H.now()),
            )
            c.execute("INSERT INTO bot_config(bot,team,owner_id) VALUES(?,NULL,'ana')", (slug,))
            BS.write(c, slug, {"runtime": "fake", "host": "keeper"})
        task = H.task_create(c, H.TICO_ACTOR, "Check Northwind pricing", "", "bot:market-analyst", lint=False)
    calls: list[object] = []
    _a_new_process_reaching(monkeypatch, calls)

    store = Store(settings)
    store.initialize(seed_market=False)

    assert calls == []
    assert _librarian_routines(store) == set()
    with store.read() as c:
        assert H.bot(c, "market-analyst")["state"] == "active"
        assert c.execute("SELECT owner_id FROM tasks WHERE id=?", (task["id"],)).fetchone()[0] == "bot:market-analyst"


def test_a_goals_start_retires_the_market_analyst_before_the_temporary_assignments(tmp_path, monkeypatch):
    """At a start that reads a goals file, Market's curator step runs right after the goals step, as before M-1, so the
    old Market Analyst is archived before temporary assignments retire (backend/shared_bots.py): an assignment that
    came from it keeps its open task (Paused), never handed to the analyst and then on to the Librarian."""
    from backend import bot_settings as BS
    from backend.config import Settings
    from backend.store import H, Store

    settings = Settings(db_path=tmp_path / "hub.db", registry_dir=_registry(tmp_path))
    Store(settings).initialize(seed_market=False)
    with Store(settings).transaction() as c:
        for slug, name in (("librarian", "Librarian"), ("market-analyst", "Market Analyst"), ("ma-temp", "Temp")):
            c.execute(
                "INSERT INTO bots(id,slug,display_name,effort,state,created_at) VALUES(?,?,?,'','active',?)",
                (slug, slug, name, H.now()),
            )
            c.execute("INSERT INTO bot_config(bot,team,owner_id) VALUES(?,NULL,'ana')", (slug,))
            BS.write(c, slug, {"runtime": "fake", "host": "keeper"})
        BS.write(
            c,
            "ma-temp",
            {"runtime": "fake", "host": "keeper", "assignment_branch": "tico/x", "shared_from": "market-analyst"},
        )
        task = H.task_create(c, H.TICO_ACTOR, "Check Northwind pricing", "", "bot:ma-temp", lint=False)
    _a_new_process_reaching(monkeypatch, [])

    store = Store(settings)
    store.initialize(seed_market=False)

    with store.read() as c:
        assert H.bot(c, "market-analyst")["state"] == "archived"
        assert H.bot(c, "ma-temp")["state"] == "archived"
        assert c.execute("SELECT owner_id FROM tasks WHERE id=?", (task["id"],)).fetchone()[0] == "bot:ma-temp"
