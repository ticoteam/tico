"""Health's and Operations' computer checks, Health's stuck bots and GitHub history line, and a bot's room mode read
declarations from the roster's shared map (roster_clock.configs). Their answers are those of a connection that shares
nothing and builds each declaration in SQL."""

import json
from types import SimpleNamespace

import pytest

from backend import bot_settings as BS
from backend import auth, health, health_fleet, providers, read_cache, readiness, repositories, roster_clock, rooms
from backend.auth import Identity
from backend.store import H
from backend.tests.helpers.api import runner

ANA = Identity("human:ana", "owner", "ana@acme.example")
CODEX = {"harness": "codex", "model": "gpt-6-sol"}
# {bot: its declaration, or None for a bot without a bot_config row}; elm is archived, cedar has no settings row.
BOTS = {
    "amber": {"runtime": "claude", "harness": "claude", "fallback": CODEX},
    "birch": {"runtime": "codex", "harness": "codex", "thread_mode": "shared"},
    "cedar": {},
    "dune": None,
    "elm": {"runtime": "claude", "harness": "claude"},
    "fir": {"runtime": "claude", "task_model": CODEX},
    "gorse": {"shared_from": "birch"},
}


@pytest.fixture
def placed(api):
    """The app with BOTS on one computer; amber's Claude turns are paid by a plan."""
    rid, now = runner(api)["runner_id"], H.now()
    store = api.app.state.store
    with store.transaction() as c:
        for bot, config in BOTS.items():
            state = "archived" if bot == "elm" else "active"
            c.execute("INSERT INTO bots(id,slug,display_name,state) VALUES(?,?,?,?)", (bot, bot, bot.title(), state))
            if config is not None:
                c.execute(
                    "INSERT INTO bot_config(bot,owner_id,repo) VALUES(?,'ana',?)", (bot, "acme/" + bot + "-history")
                )
            if config:
                BS.write(c, bot, config)
            c.execute(
                "INSERT INTO assignments(bot,runner_id,generation,updated_at,updated_by) VALUES(?,?,1,?,'human:ana')",
                (bot, rid, now),
            )
        c.execute(
            "INSERT INTO agent_subscriptions(bot,runtime,kind,person,set_by,updated_at) "
            "VALUES('amber','claude','pool','ana','human:ana',?)",
            (now,),
        )
        repositories.save_selection(c, "selected")  # no repository is reachable, so every history is withheld
    return SimpleNamespace(store=store, settings=store.settings, rid=rid)


def _answer(app, read, *, shares=True):
    """What `read(c)` answers in a snapshot of its own, the statements it ran, and those that build a declaration."""
    seen = []
    with app.store.read_transaction() as c:
        assert roster_clock.configs(c) is not None  # warm, as after any earlier request
    with app.store.read_transaction() as c:
        if not shares:
            c.roster_rows = None
        c.set_trace_callback(seen.append)
        try:
            found = read(c)
        finally:
            c.set_trace_callback(None)
    return found, seen, [sql for sql in seen if "bot_settings" in sql or "json_remove" in sql]


def _same_either_way(app, read):
    """`read`'s answer, once the shared map gives it with no declaration built and the SQL gives the same."""
    found, _, builds = _answer(app, read)
    assert builds == []
    built, _, builds = _answer(app, read, shares=False)
    assert builds and found == built
    return found


def test_the_runtimes_a_computer_needs_and_runs_on(placed):
    _, need = _same_either_way(placed, lambda c: providers.runtimes_needed(c, placed.settings))
    assert {"claude", "codex"} <= need[placed.rid]
    run_on = _same_either_way(placed, lambda c: providers.runtimes_run_on(c, placed.settings))
    assert {"claude", "codex"} <= run_on[placed.rid]

    with placed.store.transaction() as c:
        for bot in ("birch", "gorse"):  # codex is left to amber's fallback and fir's task model
            c.execute("DELETE FROM assignments WHERE bot=?", (bot,))
    _, need = _same_either_way(placed, lambda c: providers.runtimes_needed(c, placed.settings))
    assert "codex" not in need[placed.rid]
    for bot in ("amber", "fir"):
        run_on = _same_either_way(placed, lambda c: providers.runtimes_run_on(c, placed.settings))
        assert "codex" in run_on[placed.rid]
        with placed.store.transaction() as c:
            c.execute("DELETE FROM assignments WHERE bot=?", (bot,))
    run_on = _same_either_way(placed, lambda c: providers.runtimes_run_on(c, placed.settings))
    assert "codex" not in run_on[placed.rid] and "claude" in run_on[placed.rid]  # elm: archived but placed


def test_the_companys_choice_is_loaded_once_for_every_bot(placed, monkeypatch):
    loads, load = [], providers.load
    monkeypatch.setattr(providers, "load", lambda *args: loads.append(1) or load(*args))
    _answer(placed, lambda c: providers.runtimes_needed(c, placed.settings))
    assert len(loads) == 1


def test_the_active_bots_are_read_once_for_health(placed):
    def read(c):
        providers.runtimes_needed(c, placed.settings)
        health._login_dependencies(c, placed.settings)

    assert _answer(placed, read)[1].count(health.ACTIVE_BOTS_SQL) == 1


def test_login_dependencies_are_worked_out_once_a_snapshot(placed, monkeypatch):
    built, build = [], health_fleet._read_login_dependencies
    monkeypatch.setattr(health_fleet, "_read_login_dependencies", lambda *args: built.append(1) or build(*args))

    def thrice(c):
        return [health._login_dependencies(c, placed.settings) for _ in range(3)]

    first, second, third = _answer(placed, thrice)[0]
    assert len(built) == 1 and first == second == third
    (run_on, paid), *_ = _same_either_way(placed, thrice)
    assert "amber" in run_on[placed.rid]["codex"] and "amber" not in run_on[placed.rid]["claude"]
    assert paid == frozenset()  # fir's Claude still needs the computer's login

    with placed.store.transaction() as c:
        c.execute("DELETE FROM assignments WHERE bot='fir'")
    assert _same_either_way(placed, thrice)[0][1] == {"claude"}  # a later snapshot works it out again


def test_stuck_bots_are_primed_from_the_shared_declarations(placed):
    rows = [
        {"bot": bot, "slug": bot, "name": bot.title(), "queued": 1, "oldest": H.now(), "computer": "Test Mac"}
        | {"reason": "no_computer", "runtime": ""}
        for bot in ("amber", "cedar", "dune")
    ]

    def read(c):
        stuck = health._stuck(c, rows, [], ANA, False)
        configs = {row["bot"]: readiness._config(c, row["bot"]) for row in rows}
        owners = {row["bot"]: read_cache.one(c, auth.OPERATOR_SQL, (row["bot"],)) for row in rows}
        return stuck, configs, {bot: row and row["owner_id"] for bot, row in owners.items()}

    stuck, configs, owners = _same_either_way(placed, read)
    # Primed, the bot without a bot_config row too: no operator is read on its own.
    assert not [sql for sql in _answer(placed, read)[1] if sql.startswith(auth.OPERATOR_SQL.rstrip("?"))]
    assert [row["bot"] for row in stuck] == ["amber", "cedar", "dune"]
    assert configs["amber"].items() >= BOTS["amber"].items() and configs["cedar"] == configs["dune"] == {}
    assert owners == {"amber": "ana", "cedar": "ana", "dune": None}


def test_the_withheld_histories_leave_out_archived_bots(placed):
    withheld = _same_either_way(placed, lambda c: health._withheld(c, placed.settings))
    assert {"amber", "birch", "cedar", "fir", "gorse"} <= set(withheld) and "elm" not in withheld
    assert list(withheld) == sorted(withheld)
    with placed.store.transaction() as c:  # gorse is birch's branch: its history is birch's repository
        c.execute(
            "INSERT INTO repositories(id,full_name,reachable) VALUES('r-birch','acme/birch-history',1)",
        )
    withheld = _same_either_way(placed, lambda c: health._withheld(c, placed.settings))
    assert "amber" in withheld and not {"birch", "gorse"} & set(withheld)


@pytest.mark.parametrize("mode", ["shared", "personal"])
def test_a_stored_room_mode_needs_no_declaration(placed, monkeypatch, mode):
    with placed.store.transaction() as c:
        c.execute("UPDATE bot_config SET thread_mode=? WHERE bot='birch'", (mode,))

    def parsed(_text):
        raise AssertionError("the declaration was parsed")

    monkeypatch.setattr(rooms, "json", SimpleNamespace(loads=parsed))
    for shares in (True, False):
        found, _, builds = _answer(placed, lambda c: rooms.thread_mode(c, "birch"), shares=shares)
        assert found == mode and builds == []
    assert rooms.thread_mode(None, "birch", {"thread_mode": mode, "config": "{}"}) == mode


def test_a_bot_without_a_stored_room_mode_reads_its_declaration(placed):
    assert _same_either_way(placed, lambda c: rooms.thread_mode(c, "birch")) == "shared"
    assert _same_either_way(placed, lambda c: rooms.thread_mode(c, "amber")) == "personal"

    def others(c):
        return {
            "assistant": rooms.thread_mode(c, "assistant"),
            "cpo": rooms.thread_mode(c, "cpo"),
            "no bot_config": rooms.thread_mode(c, "dune"),
            "given config": rooms.thread_mode(c, "amber", config={"thread_mode": " Shared "}),
            "given config, no bot_config": rooms.thread_mode(c, "dune", config={"thread_mode": "shared"}),
            "given row": rooms.thread_mode(
                c, "amber", {"thread_mode": "", "config": json.dumps({"thread_mode": "shared"})}
            ),
            "given row and config": rooms.thread_mode(
                c, "amber", {"thread_mode": None, "config": "{}"}, {"thread_mode": "shared"}
            ),
            # The column wins over the declaration even when it names no mode.
            "unknown mode": rooms.thread_mode(
                c, "birch", {"thread_mode": "other", "config": '{"thread_mode":"shared"}'}
            ),
        }

    found, _, builds = _answer(placed, others)
    assert builds == [] and found == {
        "assistant": "personal",
        "cpo": "shared",
        "no bot_config": "personal",
        "given config": "shared",
        "given config, no bot_config": "shared",
        "given row": "shared",
        "given row and config": "shared",
        "unknown mode": "personal",
    }


def test_a_write_reads_the_room_mode_it_just_changed(placed):
    with placed.store.read_transaction() as c:
        assert roster_clock.configs(c) is not None
    with placed.store.transaction() as c:
        assert rooms.thread_mode(c, "birch") == "shared"
        BS.update(c, "birch", {"thread_mode": "personal"})
        assert rooms.thread_mode(c, "birch") == "personal"
        c.execute("UPDATE bot_config SET thread_mode='shared' WHERE bot='birch'")
        assert rooms.thread_mode(c, "birch") == "shared"
