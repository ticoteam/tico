"""Wave 42E: fix AGENT_SQL & STATE_RUNNER_SQL primed row shapes in bot_tools.py and reuse read_cache.configs in Auth.bot_manager."""

import json

from backend import bot_tools, read_cache
from backend.auth import Identity
from backend.store import H

AT = "2026-12-01T10:00:00Z"


def _trace(c, fn):
    seen = []
    c.set_trace_callback(seen.append)
    try:
        return fn(), seen
    finally:
        c.set_trace_callback(None)


def _assert_row_matches_live(live, primed):
    assert (live is None) == (primed is None)
    if live is None:
        return
    assert list(primed.keys()) == list(live.keys())
    assert dict(primed) == dict(live)
    assert len(primed) == len(live)
    for i, col in enumerate(live.keys()):
        assert primed[i] == live[i]
        assert primed[col] == live[col]


def test_prime_state_matches_live_sqlite_row_shape_for_agent_and_state_runner(api):
    store = api.app.state.store
    with store.transaction() as c:
        for bot in ("hosted", "external", "plain"):
            c.execute("INSERT OR IGNORE INTO bots(id,slug,state,created_at) VALUES(?,?,'active',?)", (bot, bot, AT))
            c.execute("INSERT OR REPLACE INTO bot_config(bot,owner_id,repo) VALUES(?,'ana',?)", (bot, f"acme/{bot}"))
        c.execute(
            "INSERT INTO runners(id,label,owner_id,token_hash,created_at) VALUES('rn-1','Runner 1','ana','th-rn1',?)",
            (AT,),
        )
        c.execute(
            "UPDATE runner_states SET last_seen_at=?,readiness=?,capabilities=? WHERE runner_id='rn-1'",
            (AT, json.dumps({"ok": True}), json.dumps({"claude": True})),
        )
        c.execute(
            "INSERT INTO assignments(bot,runner_id,generation,updated_at,updated_by) VALUES('hosted','rn-1',1,?,'human:ana')",
            (AT,),
        )
        c.execute(
            "INSERT INTO agents(bot,token_hash,harness,profile,last_seen_at,created_by,created_at) "
            "VALUES('external','th-ext','claude','pro',?,'human:ana',?)",
            (AT, AT),
        )

    # Compare primed rows against live SQLite rows by index, name, dict(), and keys().
    live_rows = {}
    with store.read() as c:
        for sql in (bot_tools.STATE_CONFIG_SQL, bot_tools.AGENT_SQL, bot_tools.STATE_RUNNER_SQL):
            for bot in ("hosted", "external", "plain", "absent"):
                live_rows[(sql, bot)] = c.execute(sql, (bot,)).fetchone()

    with store.read_transaction() as c:
        seen = []
        c.set_trace_callback(seen.append)
        try:
            bot_tools.prime_state(c, ["hosted", "external", "plain", "absent"])
            seen.clear()
            for sql in (bot_tools.STATE_CONFIG_SQL, bot_tools.AGENT_SQL, bot_tools.STATE_RUNNER_SQL):
                for bot in ("hosted", "external", "plain", "absent"):
                    assert ("one", sql, (bot,)) in (read_cache.cache(c) or {})
                    primed = read_cache.one(c, sql, (bot,))
                    _assert_row_matches_live(live_rows[(sql, bot)], primed)
            assert seen == [], seen
        finally:
            c.set_trace_callback(None)


def test_bot_manager_reuses_roster_configs_with_zero_per_bot_sql(api):
    store, auth = api.app.state.store, api.app.state.auth
    with store.transaction() as c:
        for pid in ("ben", "cara"):
            c.execute(
                "INSERT OR IGNORE INTO humans(id,email,name) VALUES(?,?,?)",
                (pid, f"{pid}@acme.example", pid.title()),
            )
        for i in range(6):
            bot = f"b{i}"
            c.execute("INSERT OR IGNORE INTO bots(id,slug,state,created_at) VALUES(?,?,'active',?)", (bot, bot, AT))
            owner = "ben" if i % 2 == 0 else "cara"
            owners = json.dumps(["cara"]) if i == 0 else json.dumps([])
            c.execute(
                "INSERT OR REPLACE INTO bot_config(bot,owner_id,bot_owners) VALUES(?,?,?)",
                (bot, owner, owners),
            )

    ben = Identity("human:ben", "human", "ben@acme.example")
    cara = Identity("human:cara", "human", "cara@acme.example")
    # Warm roster_clock first.
    with store.read_transaction() as c:
        read_cache.configs(c)

    with store.read_transaction() as c:

        def check_all():
            return (
                [auth.bot_manager(c, ben, f"b{i}") for i in range(6)],
                [auth.bot_manager(c, cara, f"b{i}") for i in range(6)],
                auth.bot_manager(c, ben, "missing-bot"),
                auth.bot_manager(c, ben, "b1", config={"owner_id": "ben", "bot_owners": "[]"}),
            )

        (ben_res, cara_res, missing_res, explicit_res), seen = _trace(c, check_all)
        assert ben_res == [True, False, True, False, True, False]
        assert cara_res == [True, True, False, True, False, True]
        assert missing_res is False
        assert explicit_res is True
        assert not [s for s in seen if "FROM bot_config WHERE bot=" in s], seen
        assert not [s for s in seen if "FROM bot_config" in s], seen

    # Uncommitted write in a write transaction still sees the new owner immediately (roster_clock bypasses cache).
    with store.transaction() as c:
        c.execute("UPDATE bot_config SET owner_id='ben' WHERE bot='b1'")
        assert auth.bot_manager(c, ben, "b1") is True
        assert H.is_human(ben.actor)
