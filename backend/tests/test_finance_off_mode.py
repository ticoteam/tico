"""A company that runs Finance off (backend/module_state.py, its stored state `off`) boots with Finance's custody only:
- none of Finance's routes is added (/api/v2/finance and its estimates, items, locations and projects), so the served
  OpenAPI document lists none of them, and every other path is as On;
- Finance's hooks answer as a company without Finance (backend/area_hooks.py `FinanceOff`), never a LookupError: a
  run's hold and the CI day's dollar budget do nothing, while the ticket's VM-minutes cap (Core) still refuses;
- the Directory's read rule denies what a reader would have seen through Finance's book (backend/entities/visible.py);
- Finance's workers do not start, its rows stay as they were, its custody (a key its source reads, its schema step at
  start, a dev copy's scrub) still runs;
- the MCP list, the CLI and the config's features hide Finance; Mail and the Demo reach Finance through its hook.
A company that runs Finance On serves the same paths and capabilities as before."""

import json
import shutil
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from backend import (
    area_hooks,
    backup,
    ci_runs,
    custody_hooks,
    devcopy,
    hook_relay,
    rules,
    task_asks,
    triggers,
    webhook_hooks,
)
from backend.app import create_app
from backend.entities import visible
from backend.modules.channels.mail import email_sending
from backend.modules.demo.demo_sections import finance as demo_finance
from backend.modules.finance import registration as finance_reg
from backend.modules.finance.finance import actions as FA
from backend.modules.finance.finance import ci as FC
from backend.modules.finance.finance.core import feeds as F
from backend.modules.finance.finance import lifespan as finance_lifespan
from backend.modules.finance.finance.custody import CUSTODY
from backend.modules.finance.finance.store import ads as SA
from backend.store import H, Store
from backend.store_hooks import OFF, StoreHooks
from backend.tests.helpers.api import api_settings, get, headers, post
from backend.tests.helpers.company import seed
from backend.tests.helpers.finance_ad_spend import setup_import, tool
from backend.tests.helpers.hook_relay import hq, service  # noqa: F401
from backend.tests.helpers.finance_fixtures import AT, MERCURY, OWNER, act, books, budget, finance_template, store  # noqa: F401
from backend.tests.helpers.tool_visibility import bank, finance_source
from backend.tests.helpers.triggers import hook, rule_row
from clients import hubcli
from clients.commands import _mcp
from clients.commands._access import listing
from clients.tico import APIError

FINANCE = "/api/v2/finance"
ENTITY = "organization/secret-holdings"
CI_BOT = "bot:coder"


def turn_off(store):
    """The company's Finance state set off, as an owner does it (on -> turning_off -> off): it runs off from the next
    start."""
    store.update_module_state("finance", "human:ana", state="turning_off")
    store.update_module_state("finance", "human:ana", state="off")


@contextmanager
def started(settings):
    app = create_app(settings)
    with TestClient(app) as client:
        yield client


def finance_rows(path):
    """Every fin_ table's row count, read from the file."""
    with closing(sqlite3.connect(path)) as c:
        names = [
            r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND substr(name,1,4)='fin_'")
        ]
        return {name: c.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0] for name in names}


def served_paths(client):
    served = client.get("/api/v2/openapi.json", headers=headers())
    assert served.status_code == 200, served.text
    return set(served.json()["paths"])


def finance_routes():
    """Every path Finance adds (backend/modules/finance/registration.py `mount`): /api/v2/finance and the estimates,
    items, locations and projects its routes serve."""
    from backend.modules.finance import bills_address, finance_ads_routes, turn_off_routes
    from backend.modules.finance import finance_routes as routes

    made = (routes.router, finance_ads_routes.router, bills_address.router, turn_off_routes.router)
    return {r.path for router in made for r in router.routes}


@pytest.fixture(scope="module")
def company_base(tmp_path_factory, api_database):
    """The fictional company with Finance set up, one Meta Ads account's spend, a contact seen only through Finance's book, and a bank key a Finance source reads, started On once; then
    its Finance turned off. What the On start saw is kept beside its settings. Built once per module: each test gets
    its own copy (`company`)."""
    settings = api_settings(tmp_path_factory.mktemp("finance-off-base"))
    with closing(sqlite3.connect(api_database.as_uri() + "?mode=ro", uri=True)) as source:
        with closing(sqlite3.connect(settings.db_path)) as target:
            source.backup(target)
    with started(settings) as on:
        store = on.app.state.store
        with store.transaction() as c:
            seed(c)
            assert FA.ensure_setup(c, store.settings.owner_email)
        tool(store, "meta-ads", "meta-ads")
        setup_import(store, "meta-ads", "meta_ads", {})
        with store.transaction() as c:
            aid = SA.upsert_account(c, "meta-ads", "meta_ads", "111", "Paid rental", "USD", AT)
            SA.replace_spend(c, aid, AT[:10], AT[:10], [SA.SpendRow(AT[:10], "brand", "Brand", 1000, "USD")], AT)
            c.execute(
                "INSERT INTO entities (id, type, name, name_key, created_by, created_at, updated_at) "
                "VALUES (?, 'organization', 'Secret Holdings', 'secret holdings', 'seed', ?, ?)",
                (ENTITY, AT, AT),
            )
            c.execute(
                "INSERT INTO entity_sources (id, entity_id, source_type, source_id, visibility, created_at) "
                "VALUES ('src-secret', ?, 'finance_book', 'book-1', 'restricted', ?)",
                (ENTITY, AT),
            )
        tid, _rw, ro = bank(on, None)
        finance_source(on, ro, "Acme checking")
        with store.read() as c:
            sees = visible.visible(c, "human:ana", ENTITY)
        was = SimpleNamespace(
            paths=served_paths(on),
            features=get(on, "config")["features"],
            sees=sees,
        )
        turn_off(store)
    return SimpleNamespace(settings=settings, on=was, tool=tid, key=ro)


@pytest.fixture
def company(tmp_path, company_base):
    """A copy of the module's company in this test's own directory, so a test that turns Finance back On or writes rows
    leaves the next test's company as built. Any key file beside the database (backup.KEY_FILES) goes with it, as a
    restore takes it, so a credential sealed under the file key still opens in the copy."""
    settings = api_settings(tmp_path)
    with closing(sqlite3.connect(company_base.settings.db_path)) as source:
        with closing(sqlite3.connect(settings.db_path)) as target:
            source.backup(target)
    for name in backup.KEY_FILES:
        key = Path(company_base.settings.db_path).parent / name
        if key.exists():
            shutil.copy2(key, Path(settings.db_path).parent / name)
    return SimpleNamespace(**{**vars(company_base), "settings": settings})


def test_a_company_that_runs_finance_off_serves_no_finance_route_and_keeps_its_books(company):
    on = company.on
    assert any(p.startswith(FINANCE) for p in on.paths) and "finance" not in on.features  # On, as before
    before = finance_rows(company.settings.db_path)
    with started(company.settings) as off:
        assert off.app.state.module_boot == {"finance": "off"}
        paths = served_paths(off)
        assert not [p for p in paths if p.startswith(FINANCE)]
        assert paths == on.paths - finance_routes()  # nothing but Finance's own routes (estimates, items, ...) went
        assert off.get(f"{FINANCE}/bills-address", headers=headers()).status_code == 404
        assert get(off, "config")["features"] == {**on.features, "finance": False}
        (finance,) = get(off, "modules")["modules"]
        assert (finance["state"], finance["running"], finance["restart_pending"]) == ("off", "off", False)
    assert before and finance_rows(company.settings.db_path) == before  # Finance's rows stay as they were


def test_finance_hooks_answer_as_off_and_never_raise_where_the_company_runs_it_off(company, monkeypatch):
    with started(company.settings) as off:
        store = off.app.state.store
        with store.read() as c:
            monkeypatch.setattr(area_hooks, "_finance", None)  # not even the process's Finance is reached
            fin = area_hooks.finance()
            assert fin.is_set_up(c) is False and fin.reader(c, "human:ana") is None
            assert fin.run_hold(c, "assistant", "job-1") is False  # a run's hold does nothing
            assert fin.ci_book(c) is None and fin.ci_day_share(c, AT) == (None, None)
            assert fin.cutoffs(c, None).of("assistant") is None
            assert fin.ad_spend(c) is area_hooks.UNAVAILABLE and fin.demo_books(c) is None
            assert fin.books_check(c, None, AT)["words"] == area_hooks.OFF_WORDS
            # Finance's deliveries, OK steps and rule actions are off in this store, never the process's.
            assert webhook_hooks._stores.find(c, "finance") is OFF
            assert task_asks._ON_OK_STORES.find(c, "finance") is OFF
            assert {rules._ACTION_STORES.find(c, a) for a in finance_reg.FINANCE_RULE_ACTIONS} == {OFF}


def test_a_store_started_again_after_close_still_runs_finance_off_as_it_booted(company):
    """Store.close drops the hooks a store bound; its next start binds Finance Off again from the mode it booted with,
    as the routes create_app added were, even after the stored state changed."""
    with started(company.settings) as off:
        store = off.app.state.store
    store.update_module_state("finance", "human:ana", state="on")  # takes effect at the next new store, not here
    with store.read() as c:
        assert area_hooks.finance_of(c) is not finance_reg.FINANCE_OFF  # closed: its hooks went
    store.initialize()
    try:
        assert store.module_boot == {"finance": "off"}
        with store.read() as c:
            assert area_hooks.finance_of(c) is finance_reg.FINANCE_OFF
            assert task_asks._ON_OK_STORES.find(c, "finance") is OFF
    finally:
        store.close()


def test_the_directory_denies_what_a_reader_saw_through_finance_where_it_is_off(company):
    assert company.on.sees is True  # On, the owner sees the contact through Finance's book
    with started(company.settings) as off:
        with off.app.state.store.read() as c:
            assert visible.reader(c, "human:ana").grants["finance_book"] == ()
            assert visible.visible(c, "human:ana", ENTITY) is False


def test_finances_workers_do_not_start_and_its_custody_still_runs_where_it_is_off(company, monkeypatch, tmp_path):
    started_modules, inits = [], []
    monkeypatch.setattr(finance_lifespan, "start", lambda run: started_modules.append(run))
    real_init = CUSTODY.on_init
    monkeypatch.setattr(CUSTODY, "on_init", lambda c: inits.append(c) or real_init(c))
    with started(company.settings) as off:
        assert started_modules == [] and inits  # no worker; the schema step still ran at start
        gone = off.delete(f"/api/v2/api-tools/{company.tool}/keys/{company.key}", headers=headers())
        assert gone.status_code == 409 and gone.json()["error"]["code"] == "key_in_use", gone.text
        assert CUSTODY in custody_hooks.registered()
        store = off.app.state.store
        for c in store.pool:
            c.close()
        store.pool.clear()
        scrubbed = []
        real_scrub = CUSTODY.scrub_dev_copy
        monkeypatch.setattr(CUSTODY, "scrub_dev_copy", lambda c, at: scrubbed.append(at) or real_scrub(c, at))
        devcopy.build(company.settings.db_path, tmp_path / "copy" / "hub.sqlite", days=30)
        assert scrubbed  # a dev copy still makes Finance's tables inert
    with started(turned_on(company)) as on:
        assert on.app.state.module_boot == {"finance": "on"} and len(started_modules) == 1


def turned_on(company):
    """The same company turned back On: Finance's workers start again at the next start."""
    store = Store(company.settings)
    try:
        store.update_module_state("finance", "human:ana", state="on")
    finally:
        store.close()
    return company.settings


def test_the_ci_day_budget_does_nothing_and_the_ticket_cap_still_refuses_where_finance_is_off(books):
    with books.transaction() as c:
        act(c, OWNER, "budget_update", {"budget_id": budget(c, "CI"), "amount": 3_100})  # $1.00 a day
        assert FC.day_share(c, AT)[1] == 100
    turn_off(books)
    books.close()
    off = Store(books.settings)
    try:
        off.initialize()
        with off.transaction() as c:

            def permit(task_id, remote_id):
                body = ci_runs.Permit(task_id=task_id, remote_id=remote_id, cpus=8, minutes=50)
                return ci_runs.permit(c, CI_BOT, body, 0.0016, 120, AT)

            def ticket(title):
                return H.task_create(c, OWNER, title, "Scenario task.", CI_BOT, deduplicate=False, lint=False)["id"]

            # On, the seventh 16-cent run no longer fits $1.00; off, no day share gates and nothing is held.
            for n in range(7):
                assert permit(ticket(f"Share run {n}"), f"66666666666{n}")["allowed"] is True
            assert c.execute("SELECT count(*) FROM fin_holds WHERE source='ci'").fetchone()[0] == 0
            capped = ticket("Capped")
            for n in range(3):
                assert permit(capped, f"88888888888{n}")["allowed"] is True  # 150 minutes counted from the third
            refused = permit(capped, "999999999999")
            assert refused["allowed"] is False and "120 VM-minutes" in refused["message"]
    finally:
        off.close()


def test_mail_and_the_demo_reach_finance_through_its_hook_and_do_nothing_where_it_is_off(company, monkeypatch):
    reached = []
    monkeypatch.setattr(
        finance_reg, "_finance_delivery", SimpleNamespace(outcome=lambda c, row, status, detail: reached.append(status))
    )
    monkeypatch.setattr(FA, "act", lambda *a, **k: pytest.fail("the Demo wrote Finance's books while it is off"))
    row = {"approval_id": None, "via": "finance", "id": "d1"}
    before = finance_rows(company.settings.db_path)
    with started(company.settings) as off:
        store = off.app.state.store
        with store.transaction() as c:
            email_sending._outcome(c, row, "sent")
        demo_finance.seed(SimpleNamespace(write=lambda fn: _write(store, fn), now=AT))
    assert reached == [] and finance_rows(company.settings.db_path) == before
    with started(turned_on(company)) as on:
        with on.app.state.store.transaction() as c:
            email_sending._outcome(c, row, "sent")
    assert reached == ["sent"]  # On, Mail still reports an invoice's email to Finance


def _write(store, fn):
    with store.transaction() as c:
        return fn(c)


def test_the_mcp_list_hides_finance_tools_and_refuses_a_call_to_one_where_finance_is_off():
    class Api:
        def __init__(self, features):
            self.features = features

        def get(self, path):
            assert path == "config"
            return {"features": self.features}

    def tools(protocol):
        return {
            t["name"] for t in protocol.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
        }

    on = tools(_mcp.Protocol(Api({"tico_meet": False}), kind="owner"))
    off = tools(_mcp.Protocol(Api({"finance": False}), kind="owner"))
    finance = {name for name in on if name.startswith("tico_finance_")}
    assert finance and off == on - finance
    assert on == {t["name"] for t in listing(kind="owner")}  # On lists what it always listed
    # one stdio session left open while the company restarts with Finance off, then on again, lists what it runs now
    hub = Api({})
    session = _mcp.Protocol(hub, kind="owner")
    assert tools(session) == on
    hub.features = {"finance": False}
    assert tools(session) == off
    hub.features = {}
    assert tools(session) == on
    called = _mcp.Protocol(Api({}), kind="owner", off=frozenset({"finance"})).handle(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": sorted(finance)[0], "arguments": {}}}
    )
    assert "module_off" in str(called["result"]) and called["result"].get("isError") is True

    # A client session calls a Finance tool as it always did; only the hub's not found makes it ask what is off.
    name = "tico_finance_brief"  # needs no argument
    reads = []

    class Hub(Api):  # Finance's routes are not mounted: every request but config is not found
        def get(self, path, **kw):
            reads.append(path)
            if path == "config":
                return super().get(path)
            raise APIError("not_found", "Not Found", 404)

        def call(self, *a, **kw):
            raise APIError("not_found", "Not Found", 404)

        post = call

    def call(hub):
        result = _mcp.Protocol(hub, kind="owner").handle(
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": name, "arguments": {}}}
        )["result"]["structuredContent"]
        return result["error"], reads.count("config")

    assert call(Hub({"finance": False})) == ("module_off", 1)
    assert call(Hub({})) == ("not_found", 2)  # a hub running Finance: its own refusal stands


def test_the_server_tells_clients_finance_is_off_only_where_it_is(company):
    with started(company.settings) as off:
        assert get(off, "config")["features"]["finance"] is False
    assert "finance" not in company.on.features


def test_the_cli_offers_no_finance_command_where_finance_is_off(monkeypatch, capsys):
    def commands(p):
        return set(next(a for a in p._actions if a.__class__.__name__ == "_SubParsersAction").choices)

    assert "finance" in commands(hubcli.parser()) and "finance" not in commands(hubcli.parser(frozenset({"finance"})))
    asked = []
    monkeypatch.setenv("HUB_API_URL", "http://localhost:9")
    monkeypatch.setattr("clients.tico.Client.features", lambda self: asked.append(1) or {"finance": False})
    assert hubcli.modules_off(["--help"]) == hubcli.modules_off(["finance", "-h"]) == frozenset({"finance"})
    assert hubcli.modules_off(["--version"]) == frozenset() and asked == [1, 1]  # a version is printed here
    assert hubcli.modules_off(["finance"]) == frozenset({"finance"})  # the bare group lists Finance's commands
    asked.pop()
    # a command line asks nothing before its call: a company running Finance sees no extra request
    assert hubcli.modules_off(["finance", "budgets"]) == hubcli.modules_off(["tasks", "list"]) == frozenset()
    assert hubcli.modules_off(["tasks", "list"], refused=True) == frozenset() and asked == [1, 1]
    sent = []
    monkeypatch.setattr(hubcli, "_run", lambda argv, *a: hubcli.cli_plumbing.EXIT_REFUSED)  # refused for its own reason
    assert hubcli.run(["finance", "budgets"], None) == hubcli.cli_plumbing.EXIT_REFUSED and asked == [1, 1]
    not_found = hubcli.cli_plumbing.EXIT_NOT_FOUND  # no such route: Finance's are not mounted where it is off
    monkeypatch.setattr(hubcli, "_run", lambda argv, *a: sent.append(argv) or not_found)
    assert hubcli.run(["finance", "budgets"], None) == hubcli.cli_plumbing.EXIT_USAGE
    assert "Finance is off for this company" in capsys.readouterr().err and sent == [["finance", "budgets"]]
    monkeypatch.setattr(hubcli, "_run", lambda argv, *a: 0)  # answered: nothing more is asked
    assert hubcli.run(["finance", "budgets"], None) == 0 and asked == [1, 1, 1]
    assert hubcli.run(["finance", "--help"], None) == hubcli.cli_plumbing.EXIT_USAGE and asked == [1, 1, 1, 1]
    assert "Finance is off for this company" in capsys.readouterr().err
    monkeypatch.delenv("HUB_API_URL")
    assert hubcli.modules_off(["finance", "budgets"], refused=True) == frozenset()


def test_the_cli_asks_the_company_its_profile_names_whether_finance_is_off(monkeypatch, tmp_path):
    """`--profile` (or TICO_PROFILE) picks the company before Finance is looked up: the environment's company runs
    Finance off, the profile's runs it On, and the command runs as the profile's."""
    config = tmp_path / "profiles.json"
    config.write_text(
        json.dumps({"default": None, "profiles": {"on": {"url": "http://localhost:8", "token": "on-test"}}})
    )
    config.chmod(0o600)
    monkeypatch.setenv("TICO_CONFIG", str(config))
    monkeypatch.delenv("TICO_PROFILE", raising=False)
    monkeypatch.setenv("HUB_API_URL", "http://localhost:9")  # Finance off there
    monkeypatch.setattr("clients.tico.Client.features", lambda self: {"finance": not self.url.endswith(":9")})
    assert hubcli.modules_off(["finance", "budgets"], refused=True) == frozenset({"finance"})
    assert hubcli.modules_off(["finance", "budgets"], "on", refused=True) == frozenset()
    monkeypatch.setenv("TICO_PROFILE", "on")
    assert hubcli.modules_off(["finance", "budgets"], refused=True) == frozenset()
    assert (
        hubcli.modules_off(["finance", "budgets"], "missing", refused=True) == frozenset()
    )  # sign-in is the command's to report


def test_the_whole_command_list_reuses_what_was_read_of_the_company_for_a_while(monkeypatch, tmp_path):
    """`tico --help` waits on the hub's /config once in MODULES_SEEN_SECONDS for each company, not on every list; a
    module's own list and a refusal always ask, and what they read is what the next list shows."""
    monkeypatch.delenv("TICO_PROFILE", raising=False)
    monkeypatch.setenv("TICO_CLI_CACHE", str(tmp_path))
    monkeypatch.setenv("TICO_CONFIG", str(tmp_path / "no-profiles.json"))
    monkeypatch.setenv("HUB_API_URL", "http://localhost:9")
    asked, finance = [], {"on": False}
    monkeypatch.setattr(
        "clients.tico.Client.features", lambda self: asked.append(self.url) or {"finance": finance["on"]}
    )
    off = frozenset({"finance"})
    assert hubcli.modules_off(["--help"]) == hubcli.modules_off([]) == off and len(asked) == 1
    finance["on"] = True  # turned on at the hub: Finance's own list asks, and the whole list shows what it read
    assert hubcli.modules_off(["finance", "-h"]) == frozenset() and len(asked) == 2
    assert hubcli.modules_off(["--help"]) == frozenset() and len(asked) == 2
    finance["on"] = False  # turned off again: a refused command asks
    assert hubcli.modules_off(["finance", "budgets"], refused=True) == off and len(asked) == 3
    assert hubcli.modules_off(["--help"]) == off and len(asked) == 3
    monkeypatch.setenv("HUB_API_URL", "http://localhost:8")  # another company asks for its own
    assert hubcli.modules_off(["--help"]) == off and asked[-1] == "http://localhost:8" and len(asked) == 4
    later = time.time() + hubcli.MODULES_SEEN_SECONDS + 1
    monkeypatch.setattr(hubcli, "_now", lambda: later)
    assert hubcli.modules_off(["--help"]) == off and len(asked) == 5  # an old read is asked again
    (tmp_path / "modules-off.json").write_text("{not json")  # a broken file is read as nothing seen
    assert hubcli.modules_off(["--help"]) == off and len(asked) == 6
    (tmp_path / "modules-off.json").write_text(f'{{"http://localhost:8": {{"off": ["finance"], "at": {10**309}}}}}')
    assert hubcli.modules_off(["--help"]) == off and len(asked) == 7  # an overflowing timestamp is a miss too
    monkeypatch.setenv("TICO_CLI_CACHE", "off")
    assert hubcli.modules_off(["--help"]) == hubcli.modules_off(["--help"]) == off and len(asked) == 9


def test_the_module_list_cache_is_private_and_never_follows_a_link(monkeypatch, tmp_path):
    """The cache names the companies this computer works for: its folder and file are the user's alone, a link put in
    its place is neither read nor written through, and with no home there is no cache."""
    cache = tmp_path / "cache"
    monkeypatch.delenv("TICO_PROFILE", raising=False)
    monkeypatch.setenv("TICO_CLI_CACHE", str(cache))
    monkeypatch.setenv("TICO_CONFIG", str(tmp_path / "no-profiles.json"))
    monkeypatch.setenv("HUB_API_URL", "http://localhost:9")
    asked = []
    monkeypatch.setattr("clients.tico.Client.features", lambda self: asked.append(1) or {"finance": False})
    hubcli.modules_off(["--help"])
    file = cache / "modules-off.json"
    assert (cache.stat().st_mode & 0o777, file.stat().st_mode & 0o777) == (0o700, 0o600)
    assert [p.name for p in cache.iterdir()] == ["modules-off.json"]  # no temporary file left beside it
    elsewhere = tmp_path / "elsewhere.json"
    elsewhere.write_text(file.read_text())
    before = elsewhere.read_text()
    file.unlink()
    file.symlink_to(elsewhere)
    assert hubcli.modules_off(["--help"]) == frozenset({"finance"}) and asked == [1, 1]  # the link was not read
    assert not file.is_symlink() and elsewhere.read_text() == before  # replaced by a file; the link's target untouched
    monkeypatch.delenv("TICO_CLI_CACHE")

    def no_home(cls):
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(hubcli.Path, "home", classmethod(no_home))
    assert hubcli._modules_file() is None
    assert hubcli.modules_off(["--help"]) == frozenset({"finance"}) and asked == [1, 1, 1]


# Where a company runs Finance Off (its store bound Finance's runtime hooks off), Core still answers for what Finance
# registered (backend/webhook_hooks.py, backend/rules.py `register_event_action`), and Finance's custody
# (backend/custody_hooks.py) still keeps its records: - a call to a Finance trigger is acked and recorded as "Finance
# is off" (outcome `module_off`, which the trigger's received counts leave out), and neither its body nor its id is
# kept; a replay of a call kept before does nothing; - HQ's envelope on the `_finance` relay is acked, recorded and
# not handed to the books; - a Finance rule action, on a webhook or on a message, fails with "Finance is off" and does
# nothing; - a key a Finance source reads is still refused deletion. A process that registered no Finance never acks a
# Finance call in silence: not a direct call, not HQ's envelope (the relay keeps it and tries again, never skipping it
# as poison), and not a rule's Finance action (nothing is marked seen).
SECRET = "whsec_acme_0123456789abcdef"


FIN = "hr_00000000000000f1"  # HQ's system relay for `_finance`, as HQ lists it


FINANCE_IS_OFF = "Finance is off"


@pytest.fixture
def finance_off(api, monkeypatch):
    """Finance's webhooks and rule actions bound off for the app's store alone (fresh registries: nothing leaks)."""
    monkeypatch.setattr(webhook_hooks, "_stores", StoreHooks())
    monkeypatch.setattr(rules, "_ACTION_STORES", StoreHooks())

    def off():
        store = api.app.state.store
        webhook_hooks.bind(store, "finance", None)
        for action in FA.WATCH_ACTIONS:
            rules.register_event_action(action, None, label="Finance", store=store)

    return off


def _mercury_trigger(api):
    FA.banking_stop()
    with api.app.state.store.transaction() as c:
        FA.setup(c, OWNER, AT)
    made = post(api, "triggers", {"name": "Mercury"})["trigger"]
    post(api, "triggers/mercury/signing", {"preset": "mercury", "secret": SECRET})
    return made["url"]


def _count(api, sql, *args):
    with api.app.state.store.read() as c:
        return c.execute(sql, args).fetchone()[0]


def test_a_call_to_a_finance_trigger_where_finance_is_off_is_acked_and_nothing_of_it_is_kept(
    api, finance_off, monkeypatch
):
    url = _mercury_trigger(api)
    finance_off()
    monkeypatch.setattr(FA, "receive", lambda *a, **k: pytest.fail("Finance read a call while it is off"))
    body = json.dumps(MERCURY["event_txn_updated"]).encode()
    signed = hook(api, url, body, {"Mercury-Signature": F.sign(body, SECRET, int(time.time()))})
    unsigned = hook(api, url, b'{"id": "evt-forged"}', {"Mercury-Signature": "t=1,v1=00"})
    assert (signed.status_code, unsigned.status_code) == (202, 202), (signed.text, unsigned.text)
    with api.app.state.store.read() as c:
        logged = c.execute(
            "SELECT outcome, reason, rule_results FROM trigger_deliveries WHERE trigger_id='mercury' ORDER BY delivery"
        ).fetchall()
    assert [(r["outcome"], r["reason"]) for r in logged] == [
        ("module_off", FINANCE_IS_OFF),
        ("module_off", FINANCE_IS_OFF),
    ]
    assert [json.loads(r["rule_results"])[0]["detail"] for r in logged] == [FINANCE_IS_OFF, FINANCE_IS_OFF]
    # Unchecked calls are not "received": the trigger's counts leave them out.
    shown = get(api, "triggers/mercury")["trigger"]
    assert (shown["received_24h"], shown["last_received"]) == (0, None)
    # Neither body, headers nor the id in the dedupe ledger stays, and Finance kept nothing.
    assert _count(api, "SELECT count(*) FROM trigger_bodies WHERE trigger_id='mercury'") == 0
    assert _count(api, "SELECT count(*) FROM trigger_seen WHERE trigger_id='mercury'") == 0
    assert _count(api, "SELECT count(*) FROM fin_inbox") == 0


def test_a_relayed_books_call_where_finance_is_off_is_acked_and_recorded_not_handed_to_the_books(
    api, hq, finance_off, monkeypatch
):
    finance_off()
    monkeypatch.setattr(FA, "books_relayed", lambda *a, **k: pytest.fail("the books read a call while Finance is off"))
    hq.relays[FIN] = {"id": FIN, "trigger_id": "_finance", "key": "hq", "system": True}
    hq.deliver(FIN, "d-fin-1", body=b'{"type": "tico.finance.webhook", "provider": "quickbooks"}')
    service(api).tick()
    assert hq.acks == [1]
    with api.app.state.store.read() as c:
        noted = [
            json.loads(r[0])
            for r in c.execute("SELECT detail FROM events WHERE action='trigger.module_off' AND target='_finance'")
        ]
    assert noted == [{"module": "finance", "delivery": "d-fin-1", "detail": FINANCE_IS_OFF}]


def test_a_finance_rule_action_where_finance_is_off_fails_visibly_and_does_nothing(api, finance_off, monkeypatch):
    finance_off()
    monkeypatch.setattr(FA, "watch", lambda *a, **k: pytest.fail("Finance acted while it is off"))
    made = post(api, "triggers", {"name": "Orders"})["trigger"]
    rule_row(api, {"action": "finance_freeze_cards", "budget_id": "b1"}, event="webhook.received")
    assert hook(api, made["url"]).status_code == 202
    with api.app.state.store.read() as c:
        results = json.loads(
            c.execute("SELECT rule_results FROM trigger_deliveries WHERE trigger_id=?", (made["id"],)).fetchone()[0]
        )
    assert [(r["outcome"], r["ok"], r["detail"]) for r in results] == [("finance_freeze_cards", False, FINANCE_IS_OFF)]


def test_finance_custody_still_refuses_deleting_a_key_its_source_reads_where_finance_is_off(api, finance_off):
    tid, _rw, ro = bank(api, None)
    finance_source(api, ro, "Acme checking")
    finance_off()
    gone = api.delete(f"/api/v2/api-tools/{tid}/keys/{ro}", headers=headers())
    assert gone.status_code == 409 and gone.json()["error"]["code"] == "key_in_use", gone.text


def test_a_process_with_no_finance_registered_never_acks_a_finance_call_in_silence(api, monkeypatch):
    _mercury_trigger(api)
    monkeypatch.setattr(webhook_hooks, "_handlers", {})
    with api.app.state.store.transaction() as c, pytest.raises(LookupError, match="register_modules"):
        triggers.receive(c, "mercury", b"{}", {}, secret=None, via="gateway", vault=None)


def test_a_replay_of_a_kept_finance_call_where_finance_is_off_does_nothing(api, finance_off, monkeypatch):
    url = _mercury_trigger(api)
    body = json.dumps(MERCURY["event_txn_updated"]).encode()
    took = hook(api, url, body, {"Mercury-Signature": F.sign(body, SECRET, int(time.time()))})
    assert took.status_code == 202, took.text
    kept = took.json()["delivery"]
    finance_off()
    monkeypatch.setattr(FA, "receive", lambda *a, **k: pytest.fail("Finance read a call while it is off"))
    again = post(api, f"triggers/mercury/deliveries/{kept}/replay", {})["replay"]
    with api.app.state.store.read() as c:
        logged = c.execute(
            "SELECT outcome, rule_results FROM trigger_deliveries WHERE trigger_id='mercury' AND delivery=?",
            (again["delivery"],),
        ).fetchone()
    assert logged["outcome"] == "replayed"
    assert [(r["ok"], r["detail"]) for r in json.loads(logged["rule_results"])] == [(False, FINANCE_IS_OFF)]


def test_a_finance_rule_action_on_a_message_where_finance_is_off_fails_visibly_and_does_nothing(
    api, finance_off, monkeypatch
):
    finance_off()
    monkeypatch.setattr(FA, "watch", lambda *a, **k: pytest.fail("Finance acted while it is off"))
    with api.app.state.store.transaction() as c:
        row = H.task_create(c, "human:ana", "Plan the launch", "Plan it", "bot:cpo", lint=False, deduplicate=False)
        decision = rules.Decision(rules.ACTION, "rule_x", None, {"action": "finance_freeze_cards"}, "human:ana")
        rules.carry_out(c, decision, H.TICO_ACTOR, "bot:cpo", "notice", {"task": row["id"]}, "Step news", None)
        acted = [
            json.loads(r[0])
            for r in c.execute("SELECT detail FROM events WHERE action='rule.action' AND target=?", (row["id"],))
        ]
    assert [(a["action"], a["ok"], a["detail"]) for a in acted] == [("finance_freeze_cards", False, FINANCE_IS_OFF)]


def _no_finance_rule_actions(monkeypatch):
    """The process registered no module's rule actions (register_modules never ran for Finance)."""
    monkeypatch.setattr(rules, "_ACTION_STORES", StoreHooks())
    monkeypatch.setattr(rules, "_MODULE_ACTIONS", {})
    monkeypatch.setattr(
        rules, "EVENT_RUNNERS", {k: v for k, v in rules.EVENT_RUNNERS.items() if k not in FA.WATCH_ACTIONS}
    )


def test_a_process_with_no_finance_registered_never_records_a_finance_rule_as_done_or_seen(api, monkeypatch):
    made = post(api, "triggers", {"name": "Orders"})["trigger"]
    rule_row(api, {"action": "finance_freeze_cards", "budget_id": "b1"}, event="webhook.received")
    _no_finance_rule_actions(monkeypatch)
    with api.app.state.store.transaction() as c, pytest.raises(LookupError, match="register_modules"):
        triggers.receive(c, made["id"], b'{"order": 42}', {}, secret=None, via="gateway", vault=None)
    assert _count(api, "SELECT count(*) FROM rule_events_seen") == 0
    assert _count(api, "SELECT count(*) FROM trigger_deliveries WHERE trigger_id=?", made["id"]) == 0


def test_a_rule_with_an_action_nobody_registered_still_says_so_where_modules_are_registered(api):
    made = post(api, "triggers", {"name": "Orders"})["trigger"]
    rule_row(api, {"action": "no_such_action"}, event="webhook.received")
    assert hook(api, made["url"]).status_code == 202
    with api.app.state.store.read() as c:
        results = json.loads(
            c.execute("SELECT rule_results FROM trigger_deliveries WHERE trigger_id=?", (made["id"],)).fetchone()[0]
        )
    assert [(r["ok"], r["detail"]) for r in results] == [(False, "this rule needs a task")]


def test_a_relayed_books_call_in_a_process_with_no_finance_registered_is_kept_and_never_skipped(api, hq, monkeypatch):
    monkeypatch.setattr(webhook_hooks, "_handlers", {})
    hq.relays[FIN] = {"id": FIN, "trigger_id": "_finance", "key": "hq", "system": True}
    hq.deliver(FIN, "d-fin-1", body=b'{"type": "tico.finance.webhook", "provider": "quickbooks"}')
    svc = service(api)
    for _ in range(hook_relay.POISON + 1):
        svc.next_try = 0
        svc.tick()
    assert hq.acks == []
    relay = get(api, "relay")["relay"]
    assert (relay["cursor"], relay["last_error"]) == (0, "not_registered")
    assert _count(api, "SELECT count(*) FROM events WHERE action='trigger.relay_skipped'") == 0


def test_a_resent_call_where_finance_is_off_keeps_the_accepted_call_of_that_id(api, finance_off, monkeypatch):
    url = _mercury_trigger(api)
    body = json.dumps(MERCURY["event_txn_updated"]).encode()
    took = hook(api, url, body, {"Mercury-Signature": F.sign(body, SECRET, int(time.time()))})
    assert took.status_code == 202, took.text
    kept = took.json()["delivery"]
    with api.app.state.store.transaction() as c:  # a sender's own id that is the off key of `kept`
        c.execute(
            "INSERT INTO trigger_deliveries(trigger_id,delivery,received_at,outcome) VALUES('mercury',?,?,'accepted')",
            (kept + triggers.OFF_SUFFIX, H.now()),
        )
    before = get(api, "triggers/mercury")["trigger"]
    finance_off()
    monkeypatch.setattr(FA, "receive", lambda *a, **k: pytest.fail("Finance read a call while it is off"))
    again = hook(api, url, body, {"Mercury-Signature": F.sign(body, SECRET, int(time.time()))})
    assert again.status_code == 202, again.text
    with api.app.state.store.read() as c:
        logged = {
            r["delivery"]: r["outcome"]
            for r in c.execute("SELECT delivery, outcome FROM trigger_deliveries WHERE trigger_id='mercury'")
        }
    assert (logged[kept], logged[kept + triggers.OFF_SUFFIX]) == ("accepted", "accepted")
    assert sorted(logged.values()) == ["accepted", "accepted", "module_off"]
    shown = get(api, "triggers/mercury")["trigger"]
    assert (shown["received_24h"], shown["last_received"]) == (2, before["last_received"])


@pytest.mark.parametrize("seen_before", [False, True])
def test_a_finance_rule_that_would_not_run_never_holds_a_call_in_a_process_with_no_finance(
    api, monkeypatch, seen_before
):
    """Only a rule that would act needs its runner: one scoped to another webhook, or an event already judged, passes."""
    made = post(api, "triggers", {"name": "Orders"})["trigger"]
    other = post(api, "triggers", {"name": "Refunds"})["trigger"]
    when = None if seen_before else {"trigger": other["id"]}
    rule_row(api, {"action": "finance_freeze_cards", "budget_id": "b1"}, event="webhook.received", when=when)
    _no_finance_rule_actions(monkeypatch)
    ctx = {"trigger": made["id"], "delivery": "d-1"}
    with api.app.state.store.transaction() as c:
        if seen_before:
            c.execute(
                "INSERT INTO rule_events_seen(event,trigger,delivery,seen_at) VALUES(?,?,?,?)",
                ("webhook.received", made["id"], "d-1", H.now()),
            )
        assert rules.judge_event(c, "webhook.received", ctx) == []
