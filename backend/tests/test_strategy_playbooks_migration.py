"""Migration 20261204070512_strategy_playbooks_current (S7): the Strategy Owner's KPI pass and Monday review seeded with
the stock text of the ladder and Lenses get today's text, on the routine and on the automation it became; an edited
text, the timing and the switch stay, and a second run changes nothing."""

import importlib
import json
import sqlite3
from pathlib import Path

MIGRATION = importlib.import_module("backend.migrations.20261204070512_strategy_playbooks_current")
FIXTURES = Path(__file__).parent / "fixtures"
PLAYBOOKS = Path(__file__).parents[2] / "templates" / "catalog" / "strategy-owner" / "playbooks"
OLD_KPI = (FIXTURES / "legacy_strategy_kpi_pass.md").read_text()
OLD_REVIEW = (FIXTURES / "legacy_strategy_weekly_review.md").read_text()


def db():
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE schedules (id TEXT PRIMARY KEY, bot TEXT, cron TEXT, playbook TEXT)")
    c.execute(
        "CREATE TABLE automations (id TEXT PRIMARY KEY, flow TEXT NOT NULL, version INTEGER NOT NULL, enabled INTEGER)"
    )
    c.execute(
        "CREATE TABLE automation_versions (automation_id TEXT NOT NULL, n INTEGER NOT NULL, flow TEXT NOT NULL, "
        "status TEXT NOT NULL DEFAULT 'active', PRIMARY KEY(automation_id, n))"
    )
    return c


def turn(prompt, cron="0 9 * * 1"):
    return json.dumps(
        {
            "name": "Monday review",
            "enabled": False,
            "trigger": {"type": "schedule", "cron": cron, "tz": "UTC"},
            "steps": [{"id": "turn", "type": "bot_turn", "bot": "bot:strategy-owner", "prompt": prompt}],
        }
    )


def test_stock_legacy_texts_move_to_todays_and_edited_ones_stay():
    assert "level" in OLD_KPI and "tico lens" in OLD_REVIEW  # the fixtures are the ladder's stock texts
    assert MIGRATION.KPI_PASS == (PLAYBOOKS / "kpi-pass.md").read_text()
    assert MIGRATION.WEEKLY_REVIEW == (PLAYBOOKS / "weekly-goals-review.md").read_text()
    c = db()
    edited = OLD_REVIEW + "\nAlso mention hiring."
    c.executemany(
        "INSERT INTO schedules VALUES (?,?,?,?)",
        [
            ("strategy-owner:kpi-pass", "strategy-owner", "0 6 * * *", OLD_KPI),
            ("strategy-owner:goals-review", "strategy-owner", "0 7 * * 2", OLD_REVIEW.strip()),
            ("strategy-owner:mine", "strategy-owner", "0 9 * * 1", edited),
        ],
    )
    c.executemany(
        "INSERT INTO automations VALUES (?,?,?,?)",
        [("auto_stock", turn(OLD_REVIEW, "0 8 * * 1"), 2, 0), ("auto_edited", turn(edited), 1, 1)],
    )
    c.executemany(
        "INSERT INTO automation_versions VALUES (?,?,?,?)",
        [
            ("auto_stock", 1, turn(OLD_REVIEW, "0 9 * * 1"), "active"),
            ("auto_stock", 2, turn(OLD_REVIEW, "0 8 * * 1"), "active"),
            ("auto_edited", 1, turn(edited), "active"),
        ],
    )
    MIGRATION.up(c)
    texts = dict(c.execute("SELECT id, playbook FROM schedules"))
    assert texts["strategy-owner:kpi-pass"] == MIGRATION.KPI_PASS
    assert texts["strategy-owner:goals-review"] == MIGRATION.WEEKLY_REVIEW
    assert texts["strategy-owner:mine"] == edited
    assert dict(c.execute("SELECT id, cron FROM schedules"))["strategy-owner:goals-review"] == "0 7 * * 2"
    stock = json.loads(c.execute("SELECT flow FROM automations WHERE id='auto_stock'").fetchone()[0])
    assert stock["steps"][0]["prompt"] == MIGRATION.WEEKLY_REVIEW
    assert (stock["trigger"]["cron"], stock["enabled"]) == ("0 8 * * 1", False)
    assert c.execute("SELECT version, enabled FROM automations WHERE id='auto_stock'").fetchone() == (2, 0)
    versions = dict(c.execute("SELECT n, flow FROM automation_versions WHERE automation_id='auto_stock'"))
    assert json.loads(versions[2])["steps"][0]["prompt"] == MIGRATION.WEEKLY_REVIEW  # the current one
    assert json.loads(versions[1])["steps"][0]["prompt"] == OLD_REVIEW  # history stays
    kept = json.loads(c.execute("SELECT flow FROM automations WHERE id='auto_edited'").fetchone()[0])
    assert kept["steps"][0]["prompt"] == edited
    before = list(c.iterdump())
    MIGRATION.up(c)
    assert list(c.iterdump()) == before
