"""Demo automations, Learnings nights and Tico release updates: built as the demo builds them, read back as Ana."""

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import time_machine
import yaml
from fastapi.testclient import TestClient

from backend.modules.demo import demo, demo_content as D
from backend.app import create_app
from backend.modules.demo.demo_sections.schedules import SETTLE
from backend.scheduler import next_due

NOW = datetime(2026, 9, 25, 18, 30, tzinfo=timezone.utc)
# The routines the Tools Owner starts with: each is an enabled schedule in the demo, named by its title.
TOOLS_OWNER_BOT = Path(__file__).resolve().parents[2] / "templates" / "catalog" / "tools-owner" / "bot.yaml"
TOOLS_OWNER_ROUTINES = [entry["title"] for entry in yaml.safe_load(TOOLS_OWNER_BOT.read_text())["routines"]]
# The enabled schedules on main, by source: the demo's own routines (D.ROUTINES; the Inbox's is the one the demo keeps
# off), the Tools Owner's, and the built-in ones, whose titles live in routines.py, the catalog (Librarian, Strategy
# Owner, Assistant) and demo_sections (nightly and weekly), with no registry to read them from.
DEMO_ROUTINES_ON = [title for bot, _key, title, *_ in D.ROUTINES if bot != "inbox-manager"]
BUILT_IN_ON = {
    "Sweep stuck tasks",
    "Curate the market",
    "Refresh the map of the docs",
    "KPI pass",
    "Morning message",
    "Nightly orders to bookkeeping",
    "Weekly numbers",
}
EXPECTED_ON = {*DEMO_ROUTINES_ON, *TOOLS_OWNER_ROUTINES, *BUILT_IN_ON}


@pytest.fixture(scope="module", autouse=True)
def demo_clock():
    """Builds and API reads see the same day, including clocks outside hubdb.now."""
    with time_machine.travel(NOW, tick=False):
        yield


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    directory = tmp_path_factory.mktemp("demo_automations")
    return directory, demo.build(directory, now=NOW)


def signed_in(settings):
    client = TestClient(create_app(settings), base_url="http://127.0.0.1:8765")
    client.headers["Authorization"] = "Bearer " + settings.local_owner_token_file.read_text().strip()
    return client


def automation_ids(api):
    return {row["name"]: row["id"] for row in api.get("/api/v2/automations?limit=100").json()["automations"]}


def runs_of(api, aid):
    body = api.get(f"/api/v2/automations/{aid}/runs?limit=100").json()
    return body["runs"], body["daily"]


def _each_automation_shows_its_runs_and_drops(built):
    _, settings = built
    with signed_in(settings) as api:
        ids = automation_ids(api)
        calibration, _ = runs_of(api, ids["Calibration failures to technical support"])
        assert len(calibration) == 14 and {run["status"] for run in calibration} == {"ok"}
        twice, daily = runs_of(api, ids["Calibration failed twice to Ben"])
        assert len(twice) == 2
        assert sum(day["dropped"] for day in daily) == 12
        nightly, _ = runs_of(api, ids["Nightly orders to bookkeeping"])
        assert len(nightly) == 7 and {run["status"] for run in nightly} == {"ok"}
        reviews, daily = runs_of(api, ids["1-star reviews to reputation"])
        assert len(reviews) == 2 and sum(day["dropped"] for day in daily) == 4


def _review_replies_are_done_while_bens_read_tasks_wait_for_him(built):
    _, settings = built
    with signed_in(settings) as api:
        runs, _ = runs_of(api, automation_ids(api)["1-star reviews to reputation"])
        assert len(runs) == 2
        for run in runs:
            tasks = [
                api.get(f"/api/v2/tasks/{step['outputs']['task']}").json()["task"]
                for step in run["steps"]
                if (step.get("outputs") or {}).get("task")
            ]
            assert {task["owner_id"]: task["status"] for task in tasks} == {
                "bot:reputation-manager": "done",
                "human:ben": "open",
            }


def _the_run_guard_held_a_loop_and_ben_dropped_it(built):
    _, settings = built
    with signed_in(settings) as api:
        orders = automation_ids(api)["Marketplace orders to inventory"]
        runs, daily = runs_of(api, orders)
        # The loop's runs are the ones the guard held; Ben's drop skipped them, and the orders after it ran.
        assert {run["status"] for run in runs} == {"ok", "skipped"}
        assert sum(day["runs"] for day in daily) == 128
        assert api.get(f"/api/v2/automations/{orders}").json().get("hold") is None


def _learnings_shows_a_week_of_nights(built):
    _, settings = built
    with signed_in(settings) as api:
        nights = api.get("/api/v2/learnings").json()["nights"]
        assert len(nights) == 7
        assert sorted(night["status"] for night in nights) == ["done"] * 6 + ["quiet"]
        correction = next(night for night in nights if night["night"] == "2026-09-21")
        packet = api.get(f"/api/v2/learnings/{correction['id']}/packets/success-manager")
        assert packet.status_code == 200
        assert any("refund" in item["text"].lower() for item in packet.json()["items"])


def task_of(run):
    return next(step["outputs"]["task"] for step in run["steps"] if (step.get("outputs") or {}).get("task"))


def _last_night_shows_the_routed_correction_with_its_source(built):
    _, settings = built
    with signed_in(settings) as api:
        nights = api.get("/api/v2/learnings").json()["nights"]
        last = nights[0]
        assert last["night"] == "2026-09-25" and last["updates"] == 1
        detail = api.get(f"/api/v2/learnings/{last['id']}").json()
        bot = next(row for row in detail["sections"]["bots"] if row["id"] == "technical-support-engineer")
        assert bot["id"] == "technical-support-engineer" and "1 task" in bot["saw"]
        [entry] = bot["entries"]
        assert "flat surface" in entry["title"]
        [source] = [s for s in entry["sources"] if "Correction" in s["quote"]]
        assert source["label"].startswith("task Ben in Call back owners whose calibration failed twice")
        assert "Before calibrating" in entry["change"]["diff"]


def _the_night_before_saves_a_smaller_change(built):
    _, settings = built
    with signed_in(settings) as api:
        night = next(n for n in api.get("/api/v2/learnings").json()["nights"] if n["night"] == "2026-09-23")
        assert night["updates"] == 1
        bot = next(
            row
            for row in api.get(f"/api/v2/learnings/{night['id']}").json()["sections"]["bots"]
            if row["id"] == "technical-support-engineer"
        )
        [entry] = bot["entries"]
        assert "hold the phone still" in entry["title"].lower()
        [source] = [s for s in entry["sources"] if "hold the phone still" in s["quote"].lower()]
        assert source["label"].startswith("task Ben in Call back owners whose calibration failed twice")


LAST_HOUR = "2026-09-25T17:30:00.000000Z"  # the build's now is 18:30 UTC


def _runs_spread_over_the_week_and_some_fall_in_the_last_hour(built):
    _, settings = built
    with signed_in(settings) as api:
        ids = automation_ids(api)
        calibration, _ = runs_of(api, ids["Calibration failures to technical support"])
        assert len({run["started_at"][:10] for run in calibration}) == 7
        recent = []
        for name in (
            "Calibration failures to technical support",
            "Calibration failed twice to Ben",
            "Firmware rings to Agent Ops",
        ):
            runs, _ = runs_of(api, ids[name])
            recent += [run for run in runs if run["started_at"] >= LAST_HOUR]
        assert len(recent) >= 4


def at_time(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def occurrences_between(trigger, start, end):
    """The schedule's own times after `start` and before `end`, worked out as the scheduler works them out."""
    due, found = next_due(trigger["cron"], start, trigger["tz"]), []
    while due < end:
        found.append(due)
        due = next_due(trigger["cron"], due, trigger["tz"])
    return found


def sweep_automation_id(settings):
    """The Assistant's daily sweep (routine key daily-sweep, templates/catalog/assistant/bot.yaml) as its automation:
    a routine moves to an automation (redesign_migration.adopt), and redesign_migrated keeps the pair."""
    with sqlite3.connect(settings.db_path) as db:
        [(aid,)] = db.execute(
            "SELECT m.automation FROM redesign_migrated m JOIN schedules s ON s.id = m.id "
            "WHERE m.kind='routine' AND s.routine_key='daily-sweep'"
        ).fetchall()
    return aid


def _every_enabled_schedule_ran_at_its_times_this_week_and_is_next_in_the_future(built):
    _, settings = built
    with signed_in(settings) as api:
        rows = api.get("/api/v2/automations?limit=100").json()["automations"]
        enabled = {row["name"]: row["enabled"] for row in rows}
        assert enabled["Weekday inbox sweep"] is False
        schedules = [row for row in rows if row["enabled"] and row["trigger"]["type"] == "schedule"]
        # The Tools Owner's routines are made by the start's complete_company (onboarding.ensure_tools_owner).
        assert {row["name"] for row in schedules} == EXPECTED_ON
        assert len(schedules) == len(EXPECTED_ON), "a schedule name is used twice"
        sweep = sweep_automation_id(settings)
        week_start = NOW - timedelta(days=7)
        for row in schedules:
            trigger = row["trigger"]
            if row["id"] == sweep:
                # Made when the sample company is completed (onboarding.complete_company), on the build's clock and
                # not by a demo section, so it has no seeded run. It is next at its first time after both its creation
                # and the build's now: never in the past.
                made = at_time(row["created_at"])
                after = max(made, NOW)
                assert at_time(row["next_run"]) > after, row["name"]
                assert at_time(row["next_run"]) == next_due(trigger["cron"], after, trigger["tz"]), row["name"]
                continue
            # Next is the schedule's first time after the build's now.
            assert at_time(row["next_run"]) > NOW, row["name"]
            assert at_time(row["next_run"]) == next_due(trigger["cron"], NOW, trigger["tz"]), row["name"]
            due = occurrences_between(trigger, week_start, NOW - SETTLE)
            assert due, row["name"]
            runs, _ = runs_of(api, row["id"])
            started = sorted(at_time(run["started_at"]) for run in runs if at_time(run["started_at"]) > week_start)
            # One finished run at each of its own times this week (weekdays only for a weekday schedule).
            assert [started_at.replace(microsecond=0) for started_at in started] == due, row["name"]
            assert {run["status"] for run in runs if at_time(run["started_at"]) > week_start} == {"ok"}, row["name"]
            assert row["last_run"] and at_time(row["last_run"]["started_at"]).replace(microsecond=0) == due[-1]


def _the_ledger_and_declined_card_tasks_are_done_and_read_by_ana(built):
    _, settings = built
    with signed_in(settings) as api:
        ids = automation_ids(api)
        for name in ("Nightly orders to bookkeeping", "Declined cards to accounts receivable"):
            runs, _ = runs_of(api, ids[name])
            assert runs
            for run in runs:
                task = api.get(f"/api/v2/tasks/{task_of(run)}").json()["task"]
                assert task["status"] == "done"
                thread = api.get(f"/api/v2/threads/{task['conversation_id']}").json()
                assert thread["me"]["unread"] == 0


def _each_deploy_closes_its_own_release_notes_task(built):
    _, settings = built
    with signed_in(settings) as api:
        runs, _ = runs_of(api, automation_ids(api)["Finished deploys to release notes"])
        statuses = {}
        for run in runs:
            task = api.get(f"/api/v2/tasks/{task_of(run)}").json()["task"]
            statuses[task["title"]] = task["status"]
        assert statuses == {
            "Write the release notes for app 3.1.0": "done",
            "Write the release notes for cloud 1.8.1": "done",
            "Write the release notes for cloud 1.8.2": "open",
        }


def _the_packet_runs_leave_technical_support_its_focus(built):
    _, settings = built
    with signed_in(settings) as api:
        status = {row["bot"]: row for row in api.get("/api/v2/status").json()["bots"]}
        assert status["technical-support-engineer"]["focus"] == "Calibration callbacks"


def _learning_deliveries_leave_later_assignments_unstarted(built):
    _, settings = built
    expected = {
        title: status
        for key, title, _body, _owner, _requester, status, *_rest in D.TASKS
        if key in ("support-week-review", "esc-repeat")
    }
    with sqlite3.connect(settings.db_path) as db:
        rows = db.execute("SELECT title,status,updated_at FROM tasks WHERE title IN (?,?)", tuple(expected)).fetchall()
    assert {title: status for title, status, _updated in rows} == expected
    assert all(at_time(updated) > NOW - timedelta(days=1) for _title, _status, updated in rows)


def _two_bots_hear_each_tico_release_after_the_first(built):
    directory, settings = built
    with sqlite3.connect(settings.db_path) as db:
        notes = sorted(to for (to,) in db.execute("SELECT to_actor FROM notes WHERE body LIKE 'Subscribed update%'"))
    assert notes == ["bot:botops", "bot:botops", "bot:product-manager", "bot:product-manager"]


def test_the_demo_automations_and_learnings_tell_their_story(built, subtests):
    """Every check reads the one demo build, in file order, each as its own subtest."""
    for check in (
        _each_automation_shows_its_runs_and_drops,
        _review_replies_are_done_while_bens_read_tasks_wait_for_him,
        _the_run_guard_held_a_loop_and_ben_dropped_it,
        _learnings_shows_a_week_of_nights,
        _last_night_shows_the_routed_correction_with_its_source,
        _the_night_before_saves_a_smaller_change,
        _runs_spread_over_the_week_and_some_fall_in_the_last_hour,
        _every_enabled_schedule_ran_at_its_times_this_week_and_is_next_in_the_future,
        _the_ledger_and_declined_card_tasks_are_done_and_read_by_ana,
        _each_deploy_closes_its_own_release_notes_task,
        _the_packet_runs_leave_technical_support_its_focus,
        _learning_deliveries_leave_later_assignments_unstarted,
        _two_bots_hear_each_tico_release_after_the_first,
    ):
        with subtests.test(check.__name__):
            check(built)
