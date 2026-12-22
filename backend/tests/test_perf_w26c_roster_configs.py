"""The page reads that ask for many bots' declarations (Operations' runnable list, Health's computers and payer waits, a
computer's queue) and the check of every filed task take them from the roster's shared map (roster_clock.configs). The
answers are those of the statements that build each declaration in SQL, which a connection that shares nothing still runs."""

import json
from types import SimpleNamespace

import pytest

from backend import agent_subscriptions, execution, health, models_preset, read_cache, readiness, roster_clock, views
from backend import bot_settings as BS
from backend import start_places
from backend.auth import Identity
from backend.store import H
from backend.tests.helpers.api import runner

ANA = Identity("human:ana", "owner", "ana@acme.example")
# {bot: its declaration, or None for a bot without a bot_config row}; elm is archived, cedar has no settings row.
BOTS = {
    "amber": {"runtime": "claude", "harness": "claude", "profile": "responder", "max_run_minutes": 30},
    "birch": {"runtime": "codex", "harness": "codex", "note": None, "fallback": {"runtime": "claude", "model": None}},
    "cedar": {},
    "dune": None,
    "elm": {"runtime": "claude", "harness": "claude"},
    "fir": {"harness": "grokbot"},
}


@pytest.fixture
def placed(api):
    """The app with BOTS on one computer, each with a queued message and a payer."""
    rid, now = runner(api)["runner_id"], H.now()
    with api.app.state.store.transaction() as c:
        c.execute("INSERT INTO conversations(id,kind,created_at) VALUES('room','dm',?)", (now,))
        for bot, config in BOTS.items():
            state = "archived" if bot == "elm" else "active"
            c.execute("INSERT INTO bots(id,slug,display_name,state) VALUES(?,?,?,?)", (bot, bot, bot.title(), state))
            if config is not None:
                c.execute("INSERT INTO bot_config(bot,owner_id) VALUES(?,'ana')", (bot,))
            if config:
                BS.write(c, bot, config)
            c.execute(
                "INSERT INTO assignments(bot,runner_id,generation,updated_at,updated_by) VALUES(?,?,1,?,'human:ana')",
                (bot, rid, now),
            )
            c.execute(
                "INSERT INTO messages(id,conversation_id,sender_id,recipient_id,kind,body,refs,created_at) "
                "VALUES(?,'room','human:ana',?,'chat','Hello','{}',?)",
                ("m-" + bot, "bot:" + bot, now),
            )
            c.execute(
                "INSERT INTO jobs(id,message_id,bot_id,created_at) VALUES(?,?,?,?)", ("j-" + bot, "m-" + bot, bot, now)
            )
    return SimpleNamespace(store=api.app.state.store, auth=api.app.state.auth, settings=api.app.state.store.settings)


def _runnable(c, app, monkeypatch):
    """The Operations list, with each check answering the harness asked about and the declaration `can_run` reads."""

    def choice(c, bot, runtime, *_, harness, **__):
        row = read_cache.one(c, readiness.CONFIG_SQL, (bot,))
        return {"can_run": False, "harness": harness, "config": row["config"] if row else None}

    monkeypatch.setattr(health, "runtime_choice", choice)
    monkeypatch.setattr(views.providers, "offered", lambda c: {})  # so each bot's own harness is what is asked
    found = views.runnable_choices(c, ANA, app.auth, app.settings)
    return found, {bot: choice(c, bot, "", harness="")["config"] for bot in BOTS}


def _computers(c, app, monkeypatch):
    monkeypatch.setattr(models_preset, "gateway_line", lambda *_, **__: "Using Tico AI Gateway")
    return (
        {row["bot"]: (row["runner_id"], row["config"]) for row in health.active_configs(c)},
        health._login_dependencies(c, app.settings),
        health._gateway_covered(c, app.settings, {}),
    )


def _payers(c, app, monkeypatch):
    """Health's payer waits, with each bot's one payment saying the declaration it was asked with."""

    def waiting(c, settings, computer, bot, config, loads):
        said = json.dumps(config, sort_keys=True)
        yield "claude", SimpleNamespace(update=False, exit_computer=None, wait_text=lambda auth, who: said)

    monkeypatch.setattr(execution, "waiting_payers", waiting)
    monkeypatch.setattr(agent_subscriptions, "loaded_picks", lambda *_: {"claude": None})
    monkeypatch.setattr(agent_subscriptions, "wait_fixer", lambda *_: "Ana")
    loads = SimpleNamespace(runner_of=lambda c, rid, live: {"id": rid})
    return health._payer_waits(c, ANA, app.auth, loads, app.settings)


def _queue(c, app, monkeypatch):
    """The computer's queue, and the declaration each bot's claim was asked with."""
    asked = {}

    def refusal(c, settings, computer, bot, config, *_, **__):
        asked[bot] = config
        return None, {}

    monkeypatch.setattr(execution, "claim_refusal", refusal)
    rid = c.execute("SELECT runner_id FROM assignments WHERE bot='amber'").fetchone()[0]
    return start_places._summaries(c, (rid,), app.settings), asked


def _refusals(c, app, monkeypatch):
    return {bot: H.task_taking_refusal(c, "human:ana", "bot:" + bot) for bot in (*BOTS, "nobody")}


def _answer(app, monkeypatch, read, *, shares=True):
    """What `read` answers in a snapshot of its own, and the statements it ran that build a declaration."""
    seen = []
    with app.store.read_transaction() as c:
        assert roster_clock.configs(c) is not None  # warm, as after any earlier request
    with app.store.read_transaction() as c, monkeypatch.context() as patched:
        if not shares:
            c.roster_rows = None
        c.set_trace_callback(seen.append)
        try:
            found = read(c, app, patched)
        finally:
            c.set_trace_callback(None)
    return found, [sql for sql in seen if "bot_settings" in sql or "json_remove" in sql]


@pytest.mark.parametrize("read", [_runnable, _computers, _payers, _queue, _refusals])
def test_the_shared_declarations_give_the_answers_of_the_statement_that_builds_them(placed, monkeypatch, read):
    if read is _payers:  # a bot with a payer has its queue asked job by job, which `_queue` does not follow
        with placed.store.transaction() as c:
            c.executemany(
                "INSERT INTO agent_subscriptions(bot,runtime,kind,person,set_by,updated_at) "
                "VALUES(?,'claude','pool','ana','human:ana',?)",
                [(bot, H.now()) for bot in BOTS],
            )
    before, builds = _answer(placed, monkeypatch, read)
    assert builds == []
    built, builds = _answer(placed, monkeypatch, read, shares=False)
    assert builds and before == built

    with placed.store.transaction() as c:
        BS.update(c, "amber", {"profile": None, "runtime": "codex", "harness": "codex"})
    after, builds = _answer(placed, monkeypatch, read)
    assert builds == [] and after != before
    assert after == _answer(placed, monkeypatch, read, shares=False)[0]


def test_each_read_keeps_the_bots_it_had(placed, monkeypatch):
    """A bot without a bot_config row stays on Operations and Health's computers with no declaration, and out of the
    queue; an archived bot is on neither page."""
    with placed.store.read() as c:
        declared = dict(roster_clock.configs(c))
    assert "dune" not in declared and json.loads(declared["amber"]).items() >= BOTS["amber"].items()

    (choices, configs), _ = _answer(placed, monkeypatch, _runnable)
    assert configs["dune"] is None and configs["cedar"] == "{}" and "elm" not in choices
    assert choices["amber"]["claude"] == {"can_run": False, "harness": "claude", "config": declared["amber"]}

    (active, _, _), _ = _answer(placed, monkeypatch, _computers)
    assert {bot: config for bot, (_, config) in active.items() if bot in BOTS} == {
        bot: declared.get(bot, "{}") for bot in BOTS if bot != "elm"
    }

    (_, asked), _ = _answer(placed, monkeypatch, _queue)
    assert asked == {bot: declared[bot] for bot in ("amber", "birch", "cedar", "fir")}

    refusals, _ = _answer(placed, monkeypatch, _refusals)
    assert {bot for bot, found in refusals.items() if found} == {"amber", "fir"}
    assert refusals["amber"][1].startswith("Amber answers") and refusals["fir"][1].startswith("Fir works on another")


def test_a_write_that_changes_a_bot_checks_its_task_against_the_change(placed):
    with placed.store.read_transaction() as c:
        assert roster_clock.configs(c) is not None
    seen = []
    with placed.store.transaction() as c:
        c.set_trace_callback(seen.append)
        assert H.task_taking_refusal(c, "human:ana", "bot:amber")
        assert not [sql for sql in seen if "json_remove" in sql]
        c.set_trace_callback(None)
        BS.update(c, "amber", {"profile": None})
        assert H.task_taking_refusal(c, "human:ana", "bot:amber") is None
        BS.update(c, "cedar", {"profile": "responder"})
        assert H.task_taking_refusal(c, "human:ana", "bot:cedar")
