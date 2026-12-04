"""How often a bot writes its update (update_settings.every_days): the migration keeps a bot with both switches off at
the slowest cadence and refuses a value outside 1-30, and the API, the CLI and `set_settings` read and write it; the API
refuses a write to the retired daily and weekly switches."""

import sqlite3
from pathlib import Path

import pytest

from backend import updates
from backend.store import H, Problem
from backend.tests.helpers.api import get, post

MIGRATION = next((Path(__file__).parents[1] / "migrations").glob("*_update_every_days.sql"))


def test_the_migration_keeps_a_silent_bot_at_thirty_days_and_refuses_values_outside_one_to_thirty():
    c = sqlite3.connect(":memory:")
    c.execute(
        "CREATE TABLE update_settings(bot TEXT PRIMARY KEY, daily INTEGER NOT NULL DEFAULT 1, weekly INTEGER NOT NULL DEFAULT 1)"
    )
    c.executemany(
        "INSERT INTO update_settings(bot,daily,weekly) VALUES(?,?,?)", [("on", 1, 1), ("weekly", 0, 1), ("off", 0, 0)]
    )
    c.executescript(MIGRATION.read_text())
    assert dict(c.execute("SELECT bot, every_days FROM update_settings")) == {"on": 7, "weekly": 7, "off": 30}
    c.execute("INSERT INTO update_settings(bot) VALUES('new')")
    assert c.execute("SELECT every_days FROM update_settings WHERE bot='new'").fetchone()[0] == 7
    for bad in (0, 31, 1.5, "often"):
        with pytest.raises(sqlite3.IntegrityError):
            c.execute("UPDATE update_settings SET every_days=? WHERE bot='on'", (bad,))


def test_every_days_is_read_and_written_and_the_retired_switches_are_refused(api):
    assert get(api, "bots/ops/updates") == {"bot": "ops", "daily": True, "weekly": True, "every_days": 7}
    saved = post(api, "bots/ops/updates", {"every_days": 14})
    assert saved == {"bot": "ops", "daily": True, "weekly": True, "every_days": 14}
    for retired in ({"weekly": False}, {"daily": False, "weekly": False}, {"daily": True, "every_days": 3}):
        refused = post(api, "bots/ops/updates", retired, expected=422)
        assert refused["error"]["code"] == "retired_field" and "every_days" in refused["error"]["detail"]
    assert get(api, "bots/ops/updates") == saved, "a retired switch changes nothing, and nothing is echoed as off"
    for bad in (0, 31, True, "7", 7.5):
        post(api, "bots/ops/updates", {"every_days": bad}, expected=422)
    with api.app.state.store.transaction() as c:
        for bad in (0, 31, True, "7"):
            with pytest.raises(Problem) as refused:
                updates.set_settings(c, "ops", every_days=bad)
            assert refused.value.status == 422
        assert updates.settings(c, "ops")["every_days"] == 14
        with pytest.raises(Problem) as refused:
            updates.set_settings(c, H.RULES_OWNER, every_days=14)
        assert refused.value.status == 422, "the Rules Owner publishes no update at any cadence"
