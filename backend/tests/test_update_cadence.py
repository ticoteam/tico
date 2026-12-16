"""How often a bot writes its update (update_settings.every_hours, 0 for off): the migration carries each cadence kept
in days over as hours and refuses a value outside 0-720; the API, the CLI and `set_settings` read and write it, an
older client's every_days is read as hours, and the retired daily and weekly switches are refused as unknown fields.
The cadence is a time to live: a bot is due once it has passed since its last post or request."""

import importlib.util
import sqlite3
from pathlib import Path

import pytest

from backend import updates
from backend.store import H, Problem
from backend.tests.helpers.api import as_member, get, post

MIGRATION = next((Path(__file__).parents[1] / "migrations").glob("*_update_every_hours.py"))


def migrate(c):
    spec = importlib.util.spec_from_file_location("update_every_hours", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.up(c)


def test_the_migration_carries_each_cadence_in_days_over_as_hours_and_refuses_values_outside_zero_to_720():
    c = sqlite3.connect(":memory:")
    c.execute(
        "CREATE TABLE update_settings(bot TEXT PRIMARY KEY, daily INTEGER NOT NULL DEFAULT 1, "
        "weekly INTEGER NOT NULL DEFAULT 1, every_days INTEGER NOT NULL DEFAULT 7)"
    )
    c.executemany("INSERT INTO update_settings(bot,every_days) VALUES(?,?)", [("week", 7), ("day", 1), ("month", 30)])
    migrate(c)
    c.execute("UPDATE update_settings SET every_hours=4 WHERE bot='day'")
    migrate(c)  # a second run adds nothing and keeps a cadence set since
    assert dict(c.execute("SELECT bot, every_hours FROM update_settings")) == {"week": 168, "day": 4, "month": 720}
    c.execute("INSERT INTO update_settings(bot) VALUES('new')")
    assert c.execute("SELECT every_hours FROM update_settings WHERE bot='new'").fetchone()[0] is None
    for bad in (-1, 721, 1.5, "often"):
        with pytest.raises(sqlite3.IntegrityError):
            c.execute("UPDATE update_settings SET every_hours=? WHERE bot='week'", (bad,))


def test_the_migration_runs_on_a_table_without_every_days():
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE update_settings(bot TEXT PRIMARY KEY, daily INTEGER NOT NULL DEFAULT 1)")
    c.execute("INSERT INTO update_settings(bot) VALUES('ops')")
    migrate(c)
    assert c.execute("SELECT every_hours FROM update_settings").fetchone()[0] is None


def test_every_hours_is_read_and_written_and_the_retired_switches_are_refused(api):
    assert get(api, "bots/ops/updates") == {"bot": "ops", "every_hours": 168}
    assert post(api, "bots/ops/updates", {"every_hours": 4}) == {"bot": "ops", "every_hours": 4}
    assert post(api, "bots/ops/updates", {"every_days": 2}) == {"bot": "ops", "every_hours": 48}, "an older client"
    assert post(api, "bots/ops/updates", {"every_hours": 0}) == {"bot": "ops", "every_hours": 0}, "0 is off"
    for retired in ({"weekly": False}, {"daily": True, "every_hours": 3}):
        post(api, "bots/ops/updates", retired, expected=422)
    for bad in (-1, 721, True, "7", 7.5):
        post(api, "bots/ops/updates", {"every_hours": bad}, expected=422)
    assert get(api, "bots/ops/updates") == {"bot": "ops", "every_hours": 0}
    with api.app.state.store.transaction() as c:
        for bad in (-1, 721, True, "7"):
            with pytest.raises(Problem) as refused:
                updates.set_settings(c, "ops", bad)
            assert refused.value.status == 422
        with pytest.raises(Problem) as refused:
            updates.set_settings(c, H.RULES_OWNER, 24)
        assert refused.value.status == 422, "the Rules Owner publishes no update at any cadence"


def test_a_cadence_kept_in_days_before_hours_is_read_as_hours(api):
    """A row the migration has not filled (written by a rollback) still reads its days as hours."""
    with api.app.state.store.transaction() as c:
        c.execute("INSERT INTO update_settings(bot,every_days,every_hours) VALUES('ops',3,NULL)")
        assert updates.settings(c, "ops") == {"every_hours": 72}
        assert updates.cadences(c, ["ops", "inbox"]) == {"ops": 72, "inbox": 168}


def test_a_bot_is_due_once_its_cadence_has_passed_since_its_last_post_or_request(api):
    with api.app.state.store.transaction() as c:
        updates.set_settings(c, "ops", 4)
        assert updates.is_due(c, "ops"), "never posted: due"
        updates.post(c, "ops", "- Shipped the export")
        assert not updates.is_due(c, "ops"), "fresh until four hours after the post"
        assert updates.is_due(c, "ops", H.shift(H.now(), hours=4, seconds=1))
        updates.set_settings(c, "ops", 0)
        assert not updates.is_due(c, "ops", H.shift(H.now(), days=60)), "off is never due"
        assert "ops" not in updates.due_bots(c, H.shift(H.now(), days=60))


def test_get_update_asks_the_bot_at_once_even_when_its_updates_are_off_or_fresh(api):
    """A person's Get update is sent now in the usual words, never skipped as not due or off and never held for a warm
    session; a second press while it is out sends nothing more; a member who may not edit the bot is refused."""
    post(api, "bots/ops/updates", {"every_hours": 0})
    with api.app.state.store.transaction() as c:
        updates.post(c, "ops", "- Shipped the export")
    got = post(api, "bots/ops/updates/request", {})
    assert got["bot"] == "ops" and got["state"] == "sent"
    with api.app.state.store.transaction() as c:
        row = c.execute("SELECT * FROM update_queue WHERE id=?", (got["request"],)).fetchone()
        assert row["state"] == "sent" and row["redo"] == 0 and row["message_id"]
        body = c.execute("SELECT body FROM messages WHERE id=?", (row["message_id"],)).fetchone()["body"]
        assert "tico_update_create" in body
        job = c.execute("SELECT held, release FROM jobs WHERE bot_id='ops' ORDER BY rowid DESC LIMIT 1").fetchone()
        assert job and not job["held"], "a person's request starts at once"
    again = post(api, "bots/ops/updates/request", {})
    assert again["request"] == got["request"]
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM update_queue WHERE bot='ops'").fetchone()[0] == 1
    with api.app.state.store.transaction() as c:
        with pytest.raises(Problem) as refused:
            updates.request_now(c, H.RULES_OWNER)
        assert refused.value.status == 422
    as_member(api, "ben@acme.example")
    post(api, "bots/ops/updates/request", {}, token="ben-test", expected=403)
