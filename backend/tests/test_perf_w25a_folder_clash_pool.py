"""A pool computer's claim asks about every queued job of a busy Base. The folder check reads each bot's declaration
from the roster's shared map and the computer's bots once a snapshot (hubdb_task_access.folder_clash), and an offer is
refused on what the job itself says before anything is read (compute_pool._offer). The answers are those of the
statements that build every declaration in SQL, which a connection that shares nothing still runs."""

import sqlite3
from types import SimpleNamespace

import pytest

from backend import bot_settings as BS
from backend import browser_commands, compute_pool, roster_clock
from backend.store import H
from backend.tests.helpers.api import assign, runner
from backend.tests.helpers.compute_pool import machine

# {bot: its declaration, or None for a bot without a bot_config row}
PLACED = {
    "amber": {},
    "birch": {"folder": "Bot-Shared"},
    "cedar": {"folder": "bot-twig", "shared_from": "amber"},
    "dune": None,
}
# {bot asked about: the bot it clashes with on the computer}
ASKED = {
    "elm": ({"folder": "bot-shared"}, "birch-renamed"),  # a Mac's disk ignores case
    "fir": ({"folder": "BOT-AMBER"}, "amber"),
    "gorse": ({"folder": "bot-twig"}, None),  # the other one is a branch
    "hazel": ({"folder": "bot-amber", "shared_from": "amber"}, None),  # it is a branch itself
    "iris": ({"folder": "bot-dune"}, "dune"),
    "juniper": ({}, None),
    "kelp": (None, None),
}
EXPECTED = {**{bot: None for bot in PLACED}, **{bot: clash for bot, (_, clash) in ASKED.items()}}


def _place(c, bot, runner_id):
    c.execute(
        "INSERT INTO assignments(bot,runner_id,generation,updated_at,updated_by) VALUES(?,?,1,?,'human:ana')",
        (bot, runner_id, H.now()),
    )


@pytest.fixture
def placed(api):
    """(store, the id of a computer with PLACED on it)"""
    store, rid = api.app.state.store, runner(api)["runner_id"]
    with store.transaction() as c:
        for bot, config in {**PLACED, **{bot: config for bot, (config, _) in ASKED.items()}}.items():
            c.execute("INSERT INTO bots(id,slug,display_name,state) VALUES(?,?,?,'active')", (bot, bot, bot))
            if config is not None:
                c.execute("INSERT INTO bot_config(bot,owner_id) VALUES(?,'ana')", (bot,))
                BS.write(c, bot, config)
            if bot in PLACED:
                _place(c, bot, rid)
        c.execute("UPDATE bots SET slug='birch-renamed' WHERE id='birch'")
    return store, rid


def _warm(store):
    with store.read_transaction() as c:
        assert roster_clock.configs(c) is not None


def _builds(seen):
    return [sql for sql in seen if "bot_settings" in sql or "json_remove" in sql]


def test_the_shared_declarations_give_the_answers_of_the_statement_that_builds_them(placed):
    store, rid = placed
    _warm(store)
    seen = []
    with store.read_transaction() as c:
        c.set_trace_callback(seen.append)
        assert {bot: H.folder_clash(c, bot, rid) for bot in EXPECTED} == EXPECTED
        c.set_trace_callback(None)
    assert _builds(seen) == []
    assert len([sql for sql in seen if "FROM assignments" in sql]) == 1  # one computer, read once for every bot

    seen.clear()
    plain = sqlite3.connect(store.settings.db_path)
    plain.row_factory = sqlite3.Row
    try:
        plain.set_trace_callback(seen.append)
        assert {bot: H.folder_clash(plain, bot, rid) for bot in EXPECTED} == EXPECTED
    finally:
        plain.close()
    assert _builds(seen)  # it shares nothing, so it did build them


def test_a_write_sees_its_own_moves_and_folders_and_the_next_snapshot_sees_them_too(placed):
    store, rid = placed
    _warm(store)
    seen = []
    with store.transaction() as c:
        c.set_trace_callback(seen.append)
        assert H.folder_clash(c, "elm", rid) == "birch-renamed"
        assert H.folder_clash(c, "fir", rid) == "amber"
        c.execute("SAVEPOINT moved")
        c.execute("DELETE FROM assignments WHERE bot='amber'")
        assert H.folder_clash(c, "fir", rid) is None
        c.execute("ROLLBACK TO moved")
        c.execute("RELEASE moved")
        assert H.folder_clash(c, "fir", rid) == "amber"
        c.execute("UPDATE bots SET last_turn_at=? WHERE id='juniper'", (H.now(),))
        _place(c, "juniper", rid)
        assert H.folder_clash(c, "gorse", rid) is None
        assert _builds(seen) == []  # no declaration changed so far
        BS.update(c, "juniper", {"folder": "bot-twig"})
        assert H.folder_clash(c, "gorse", rid) == "juniper"
        BS.update(c, "birch", {"folder": "bot-own"})
        assert H.folder_clash(c, "elm", rid) is None
    with store.read_transaction() as c:
        assert H.folder_clash(c, "gorse", rid) == "juniper"
        assert H.folder_clash(c, "elm", rid) is None


def _job(rid, config="{}", release=None):
    return {"id": "job-1", "bot_id": "elm", "runner_id": rid, "config": config, "release": release}


def test_an_offer_is_refused_on_the_job_and_the_computers_before_any_read_for_the_job(api, placed):
    store, base = placed
    pool = {"id": runner(api, label="Pool")["runner_id"]}

    def offer(c, job):
        return compute_pool._offer(c, store.settings, pool, {}, job)

    seen = []
    with store.read_transaction() as c:
        c.set_trace_callback(seen.append)
        assert offer(c, _job(base, release='{"burst_fresh_session": true}')) is None
        assert offer(c, _job(base, config='{"shared_from": "amber"}')) is None
        assert seen == []
        # Neither computer is the browser host, so the job's own reads follow.
        assert offer(c, _job(base)) is None
        assert any("FROM attempts" in sql for sql in seen)
        c.set_trace_callback(None)
    with store.transaction() as c:
        c.execute("INSERT INTO registry_metadata(key,value) VALUES(?,?)", (browser_commands.KEY, pool["id"]))
    seen.clear()
    with store.read_transaction() as c:
        c.set_trace_callback(seen.append)
        assert offer(c, _job(base)) is None
        assert seen and not any("FROM attempts" in sql for sql in seen)
        seen.clear()
        assert offer(c, {**_job(base), "id": "job-2", "bot_id": "fir"}) is None
        assert seen == []  # the same two computers, already answered in this snapshot
        c.set_trace_callback(None)


def test_the_bots_a_pool_computer_may_take_are_the_same_rows_without_building_their_declarations(api):
    store = api.app.state.store
    base, burst = machine(api, "_shared"), machine(api, "_burst:1")
    for bot in ("ops", "finance"):
        assign(api, base, bot)
    with store.transaction() as c:
        for bot in ("ops", "finance"):
            c.execute("INSERT OR REPLACE INTO cloud_machines(bot,mode,placement) VALUES(?,'cloud','shared')", (bot,))
        BS.update(c, "ops", {"folder": "bot-operations"})
    _warm(store)

    def eligible(c):
        """The bots `_candidate_on` hands the shared picker, and the statements it ran for them."""
        found, seen = {}, []

        def pick(*_, eligible, **__):
            found.update({bot: dict(row) for bot, row in eligible.items()})

        computer = c.execute("SELECT * FROM runners_with_state WHERE id=?", (burst["runner_id"],)).fetchone()
        c.set_trace_callback(seen.append)
        compute_pool._candidate_on(
            c,
            SimpleNamespace(store=store, _candidate=pick),
            computer,
            {"id": base["runner_id"], "pool_id": None},
            only=None,
            job=None,
            skip=(),
            prepare=True,
            demand=False,
            company_paid=False,
            open_slot=False,
        )
        c.set_trace_callback(None)
        return found, seen

    with store.read_transaction() as c:
        shared, seen = eligible(c)
    assert _builds(seen) == []
    with store.read_transaction() as c:
        c.roster_rows = None  # a connection that shares nothing
        built, seen = eligible(c)
    assert _builds(seen)
    assert set(shared) == {"ops", "finance"} and shared == built
    assert H._json(shared["ops"]["config"])["folder"] == "bot-operations"
