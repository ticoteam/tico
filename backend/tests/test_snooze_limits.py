"""A pipeline's limits on a bot's snoozes (task_engine.snooze_limit, pipeline_settings SNOOZE_LIMITS): how many times
in one stage (`max_snoozes`, 3 when unset) and how far off (`max_snooze_hours`). A snooze past either is refused with
what to do instead, never shortened; a person's snooze and a customer wait are not held to them, and a snooze with no
end still tells the manager.

Synthetic rows only (backend/tests/helpers/engine.py).
"""

import pytest

from backend import pipeline_settings as PS
from backend import task_engine as E
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import post  # noqa: F401  (api is a fixture)
from backend.tests.helpers.tasks_board import bot_token

ANA = X.ANA
BOT = "bot:ops"
FAR = "2099-01-05T08:00:00.000000Z"


@pytest.fixture
def c(company):
    with company.transaction() as conn:
        X.bot(conn, "ops")
        X.bot(conn, "lead")
        conn.execute("UPDATE pipelines SET manager_id='bot:lead' WHERE id='general'")
        yield conn


def _limits(c, **limits):
    record = PS.read(c, "general")
    assert record is not None
    return PS.save(c, ANA, {**record, **limits}, record["settings_version"])


def _snooze(c, task_id, until=FAR, by=BOT, why="Vendor replies later"):
    return E.snooze(c, task_id, by, why, until, E.task(c, task_id)["version"])


def _refused_with_blocked():
    return pytest.raises(H.Refused, match="Blocked\\? tico task relate <id> depends_on #N")


def test_a_bots_fourth_snooze_in_a_stage_is_refused_by_default_and_nothing_changes(c):
    row = X.new_task(c, ANA, "Chase the vendor", assignee=BOT)
    for _ in range(E.MAX_SNOOZES):
        assert _snooze(c, row["id"])["snooze"]
        E.unsnooze(c, row["id"], ANA)
    before = E.task(c, row["id"])
    with _refused_with_blocked() as refused:
        _snooze(c, row["id"])
    assert "allows 3" in str(refused.value)
    after = E.task(c, row["id"])
    assert after["snooze"] is None
    assert (after["visit"]["level"], after["visit"]["bot_snoozes"]) == (before["visit"]["level"], E.MAX_SNOOZES)
    assert _snooze(c, row["id"], by=ANA)["snooze"]  # a person is not held to it


def test_a_pipelines_max_snoozes_and_max_snooze_hours_refuse_never_shorten(c):
    _limits(c, max_snoozes=1, max_snooze_hours=24)
    row = X.new_task(c, ANA, "Chase the vendor", assignee=BOT)
    far = H.shift(H.now(), hours=48)
    with _refused_with_blocked() as refused:
        _snooze(c, row["id"], until=far)
    assert "24 h at most" in str(refused.value)
    assert E.task(c, row["id"])["snooze"] is None  # not set to 24 h instead
    near = H.shift(H.now(), hours=12)
    assert _snooze(c, row["id"], until=near)["snooze"]["until_at"] == near
    E.unsnooze(c, row["id"], ANA)
    with _refused_with_blocked() as refused:
        _snooze(c, row["id"], until=near)
    assert "General allows 1" in str(refused.value)
    assert _snooze(c, row["id"], by=ANA, until=far)["snooze"]["until_at"] == far  # a person's is not capped


def test_a_snooze_with_no_end_is_not_held_to_the_hours_and_still_tells_the_manager(c):
    _limits(c, max_snooze_hours=24)
    row = X.new_task(c, ANA, "Chase the vendor", assignee=BOT)
    out = _snooze(c, row["id"], until=None, why="On ice until the vendor is back")
    assert out["snooze"] and out["snooze"]["until_at"] is None
    told = c.execute(
        "SELECT m.recipient_id, m.body FROM messages m WHERE m.wake_key LIKE ?", (f"{row['id']}:%:on_ice:%",)
    ).fetchall()
    assert [r[0] for r in told] == ["bot:lead"] and "On ice, with no end date" in told[0][1]


def test_only_a_person_sets_the_limits_and_a_record_that_leaves_them_out_keeps_them(c):
    saved = _limits(c, max_snoozes=2, max_snooze_hours=72)
    assert (saved["max_snoozes"], saved["max_snooze_hours"]) == (2, 72)
    record = PS.read(c, "general")
    assert record is not None
    kept = {k: v for k, v in record.items() if k not in PS.SNOOZE_LIMITS}
    again = PS.save(c, ANA, {**kept, "goal": "Everything else"}, record["settings_version"])
    assert (again["max_snoozes"], again["max_snooze_hours"]) == (2, 72)
    with pytest.raises(H.Refused, match="Only a person changes how often or how long"):
        PS.save(c, "bot:lead", {**again, "max_snoozes": 5}, again["settings_version"])
    with pytest.raises(H.Refused, match="whole number above zero"):
        PS.save(c, ANA, {**again, "max_snoozes": 0}, again["settings_version"])
    cleared = PS.save(c, ANA, {**again, "max_snoozes": None, "max_snooze_hours": None}, again["settings_version"])
    assert (cleared["max_snoozes"], cleared["max_snooze_hours"]) == (None, None)
    log = c.execute("SELECT detail FROM events WHERE action='pipeline.save' ORDER BY rowid").fetchall()
    assert any("max_snoozes" in str(r[0]) for r in log)


def test_the_snooze_route_refuses_a_bot_past_the_limit_with_what_to_do_next(api):
    with api.app.state.store.transaction() as c:
        _limits(c, max_snoozes=1)
    token = bot_token(api, "ops")
    task = post(api, "tasks", {"owner": "ops", "title": "Tidy the roadmap", "body": "Close stale items."})

    def version():
        got = api.get(f"/api/v2/tasks/{task['id']}", headers={"Authorization": f"Bearer {token}"})
        return got.json()["task"]["version"]

    post(api, f"tasks/{task['id']}/snooze", {"version": version(), "why": "Look again", "until": "2099-01-05"}, token)
    post(api, f"tasks/{task['id']}/unsnooze", {"why": "Back"})
    refused = post(
        api,
        f"tasks/{task['id']}/snooze",
        {"version": version(), "why": "Look again", "until": "2099-01-06"},
        token,
        expected=409,
    )
    assert "Blocked? tico task relate <id> depends_on #N." in str(refused)
    assert refused["next"][0] == f"tico task relate {task['id']} depends_on <task>"
    assert any("tico task ask" in step for step in refused["next"])


def test_the_migration_retires_the_while_here_rules_keeps_supports_and_adds_the_limits():
    """An install from before: its Late rules, Quiet bot tasks, Snooze only for a real wait and a suggested change to one
    retire, with their waiting tells dropped; Support's reply-time timers and a company's own rule stay. Run again, it
    changes nothing."""
    import importlib
    import sqlite3

    migration = importlib.import_module("backend.migrations.20261203210802_retire_while_here")
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE pipelines (id TEXT PRIMARY KEY, name TEXT)")
    conn.execute(
        "CREATE TABLE stage_rules (id TEXT PRIMARY KEY, builtin TEXT NOT NULL DEFAULT '', status TEXT NOT NULL "
        "DEFAULT 'active', suggests TEXT NOT NULL DEFAULT '', updated_at TEXT, retired_at TEXT)"
    )
    conn.execute(
        "CREATE TABLE stage_rule_marks (rule_id TEXT, task_id TEXT, mark TEXT, outcome TEXT, manager_id TEXT, "
        "matched_at TEXT, told_at TEXT)"
    )
    rows = [
        ("sr_late_general-todo", "late", "active", ""),
        ("sr_late_support-open", "late", "active", ""),
        ("sr_real_wait", "sr_real_wait", "active", ""),
        ("sr_quiet_bot_tasks", "sr_quiet_bot_tasks", "active", ""),
        ("sr_change", "", "suggested", "sr_real_wait"),
        ("sr_support_waits", "sr_support_waits", "active", ""),
        ("sr_urgent_support", "sr_urgent_support", "active", ""),
        ("sr_ours", "", "active", ""),
        ("sr_lateish", "", "active", ""),  # a company's own id that only starts like one
    ]
    conn.executemany("INSERT INTO stage_rules (id, builtin, status, suggests) VALUES (?,?,?,?)", rows)
    conn.executemany(
        "INSERT INTO stage_rule_marks (rule_id, task_id, mark, outcome) VALUES (?, 't1', 'm', ?)",
        [("sr_quiet_bot_tasks", "pending"), ("sr_late_general-todo", "told"), ("sr_support_waits", "pending")],
    )
    migration.up(conn)
    retired = {r[0] for r in conn.execute("SELECT id FROM stage_rules WHERE retired_at IS NOT NULL")}
    assert retired == {
        "sr_late_general-todo",
        "sr_late_support-open",
        "sr_real_wait",
        "sr_quiet_bot_tasks",
        "sr_change",
    }
    marks = dict(conn.execute("SELECT rule_id, outcome FROM stage_rule_marks").fetchall())
    assert marks == {"sr_quiet_bot_tasks": "dropped", "sr_late_general-todo": "told", "sr_support_waits": "pending"}
    assert {"max_snoozes", "max_snooze_hours"} <= {r[1] for r in conn.execute("PRAGMA table_info(pipelines)")}
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO pipelines (id, name, max_snoozes) VALUES ('p', 'P', 0)")
    stamps = conn.execute("SELECT id, retired_at FROM stage_rules ORDER BY id").fetchall()
    migration.up(conn)
    assert conn.execute("SELECT id, retired_at FROM stage_rules ORDER BY id").fetchall() == stamps
