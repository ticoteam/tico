"""The domains split out of hubdb.py: every moved name still reads as `H.<name>`, each domain module loads without
hubdb (so hubdb can import it at its top), and moved code still reaches hubdb's own helpers at call time, so a test
that patches `H.now` or `H.new_id` patches the moved writers too."""

import subprocess
import sys
from pathlib import Path

import pytest

from backend import hubdb as H
from backend import task_calls
from backend import (
    hubdb_history,
    hubdb_message_refs,
    hubdb_quiet_notes,
    hubdb_schedules,
    hubdb_status,
    hubdb_task_calls,
    hubdb_task_rooms,
    hubdb_task_wakes,
)
from backend.tests.helpers.hubdb import EMPLOYEES, PEOPLE

ROOT = Path(__file__).resolve().parents[2]

MOVED = {
    hubdb_history: (
        "HISTORY_SUBJECTS",
        "MARKET_SUBJECTS_SQL",
        "TASK_EVENT_COLUMNS",
        "history_event",
        "_task_event",
        "_strategy_changed",
        "task_history",
    ),
    hubdb_task_rooms: (
        "_room_person",
        "_room_reads",
        "_task_started",
        "task_from_chat",
        "_task_room",
        "give_task_room",
    ),
    hubdb_quiet_notes: (
        "NOTE_MAX",
        "NOTE_WAITING_SQL",
        "NOTE_CARRIER_SQL",
        "note_create",
        "note",
        "note_waiting",
        "note_cancel",
        "notes_waiting",
        "notes_settle",
        "notes_settle_catch_up",
        "notes_waiting_counts",
    ),
    hubdb_message_refs: (
        "_task_ref",
        "refs_task_id",
        "message_task_id",
        "_task_ref_sql",
        "task_ref_sql",
        "unheld_sql",
        "MESSAGE_TASK_SQL",
        "in_person_name_sql",
        "typed_by_person_sql",
    ),
    hubdb_task_wakes: (
        "tasks_only",
        "parked_bots",
        "setup_hold",
        "_session_lanes",
        "_setup_person",
        "_open_setup_reminder",
        "setup_finished",
        "HELD_REVIEW_TITLE",
        "HELD_OPERATOR_REVIEW_TITLE",
        "HELD_OPERATOR_REVIEW_BOT",
        "BOT_REVIEW_ID",
        "_BOT_REVIEW_ID",
        "bot_review_tasks",
        "task_run_now",
        "_wake",
    ),
    hubdb_status: (
        "status_set",
        "status_result",
        "status_counts",
        "_recount",
        "recount",
    ),
    hubdb_schedules: (
        "schedule_sync",
        "schedule_fired",
        "schedules",
        "rate_limit_set",
        "rate_limits",
        "TURN_SELECT",
        "LEASE",
        "turn",
        "turn_start",
        "USAGE_REASONS",
        "NO_USAGE",
        "turn_finish",
        "delta_append",
        "deltas",
        "prune_deltas",
    ),
}

# The task calls live in backend/task_calls.py; hubdb_task_calls is the one place hubdb takes them from, under the
# names every caller uses (H.task_move, H.TASK_DONE...): each is task_calls' own object, not a copy.
TASK_CALLS = {
    "attempt": "attempt",
    "task_answer": "task_answer",
    "task_answer_undo": "task_answer_undo",
    "task_ask": "task_ask",
    "task_close": "task_close",
    "task_done": "task_done",
    "task_give": "task_give",
    "task_let_see": "task_let_see",
    "task_move": "task_move",
    "task_move_to": "task_move_to",
    "task_page_attach": "task_page_attach",
    "task_reassign": "task_reassign",
    "task_release": "task_release",
    "task_requeue": "task_requeue",
    "task_snooze": "task_snooze",
    "task_try_again": "task_try_again",
    "task_unsnooze": "task_unsnooze",
    "task_view": "task_view",
    "task_waits": "task_waits",
    "task_withdraw_ask": "task_withdraw_ask",
    "TASK_NEXT": "NEXT",
    "TASK_DONE": "DONE",
    "TASK_CLOSED": "CLOSED",
    "TASK_REOPEN": "REOPEN",
    "task_can_work": "can_work",
    "_task_calls": None,
}


@pytest.mark.parametrize("name", sorted(TASK_CALLS))
def test_each_task_call_reads_through_hubdb_as_task_calls_own_object(name):
    own = TASK_CALLS[name]
    expected = task_calls if own is None else getattr(task_calls, own)
    assert getattr(hubdb_task_calls, name) is expected
    assert getattr(H, name) is expected


def test_the_task_calls_module_lists_what_hubdb_re_exports():
    assert sorted(hubdb_task_calls.__all__) == sorted(TASK_CALLS)


@pytest.mark.parametrize(("module", "name"), [(m, n) for m, names in MOVED.items() for n in names])
def test_each_moved_name_is_the_same_object_through_hubdb(module, name):
    assert getattr(H, name) is getattr(module, name)
    if callable(getattr(module, name)):
        assert getattr(module, name).__module__ == module.__name__


@pytest.mark.parametrize("module", sorted([m.__name__ for m in MOVED] + [hubdb_task_calls.__name__]))
def test_a_domain_module_loads_without_hubdb(module):
    probe = f"import sys, {module}; print('backend.hubdb' in sys.modules)"
    done = subprocess.run([sys.executable, "-c", probe], cwd=ROOT, capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "False", done.stderr


@pytest.fixture
def conn(tmp_path):
    from backend.store import Store
    from backend.tests.helpers.api import api_settings

    Store(api_settings(tmp_path)).initialize()
    c = H.connect(tmp_path / "hub.db")
    H.sync_registry(c, EMPLOYEES, PEOPLE)
    yield c
    c.close()


def test_moved_writers_read_hubdb_now_and_new_id_when_they_run(conn, monkeypatch):
    monkeypatch.setattr(H, "now", lambda: "2026-11-27T06:00:00.000000Z")
    monkeypatch.setattr(H, "new_id", lambda: "fixed-id")
    note = H.note_create(conn, H.human_actor("ana"), "cmo", "Cancellations are flat.")
    assert (note["id"], note["created_at"]) == ("fixed-id", "2026-11-27T06:00:00.000000Z")
    monkeypatch.setattr(H, "new_id", lambda: "fixed-event")
    H.history_event(conn, "goal", "g1", H.human_actor("ana"), "title", "old", "new")
    row = conn.execute("SELECT id, created_at FROM history_events WHERE subject_id='g1'").fetchone()
    assert tuple(row) == ("fixed-event", "2026-11-27T06:00:00.000000Z")


def test_a_moved_writer_still_refuses_through_hubdb(conn):
    with pytest.raises(H.Refused) as got:
        H.note_create(conn, H.human_actor("ana"), "cmo", "")
    assert (got.value.rule, got.value.detail) == ("note", "the note is empty")


def test_each_domain_lists_what_hubdb_re_exports():
    for module, names in MOVED.items():
        assert sorted(getattr(module, "__all__")) == sorted(names), module.__name__


def test_moved_schedule_and_turn_writers_read_hubdb_now_and_new_id(conn, monkeypatch):
    monkeypatch.setattr(H, "now", lambda: "2026-11-28T06:00:00.000000Z")
    ids = iter(f"fixed-{n}" for n in range(10))
    monkeypatch.setattr(H, "new_id", lambda: next(ids))
    [row] = H.schedule_sync(conn, H.TICO_ACTOR, [{"bot": "cmo", "cron": "0 6 * * *", "title": "Daily"}])
    started = H.turn_start(conn, H.TICO_ACTOR, "cmo", trigger="schedule")
    done = H.turn_finish(conn, H.TICO_ACTOR, started["id"])
    assert (row["id"], started["id"]) == ("fixed-0", "fixed-2")
    assert (started["started_at"], done["finished_at"]) == ("2026-11-28T06:00:00.000000Z",) * 2


def test_moved_schedule_reads_and_fired_round_trip(conn, monkeypatch):
    monkeypatch.setattr(H, "now", lambda: "2026-11-28T06:00:00.000000Z")
    entries = [
        {"bot": "cmo", "cron": "0 6 * * *", "title": "Daily"},
        {"bot": "seo", "cron": "0 7 * * 1", "title": "Weekly"},
    ]
    cmo, seo = H.schedule_sync(conn, H.TICO_ACTOR, entries)
    fired = H.schedule_fired(conn, H.TICO_ACTOR, cmo["id"], next_due="2026-11-29T06:00:00.000000Z")
    assert (fired["last_fired_at"], fired["next_due_at"]) == (
        "2026-11-28T06:00:00.000000Z",
        "2026-11-29T06:00:00.000000Z",
    )
    assert [r["id"] for r in H.schedules(conn, "cmo")] == [cmo["id"]]
    assert [r["id"] for r in H.schedules(conn)] == [cmo["id"], seo["id"]]
    unfired = H.schedule_fired(conn, H.TICO_ACTOR, seo["id"])
    assert (unfired["last_fired_at"], unfired["next_due_at"]) == ("2026-11-28T06:00:00.000000Z", None)


def test_moved_status_writer_still_refuses_through_hubdb(conn):
    with pytest.raises(H.Refused) as got:
        H.status_set(conn, H.TICO_ACTOR, "nobody-here", state="idle")
    assert (got.value.rule, got.value.detail) == ("not-found", "no bot nobody-here")


def test_moved_sql_helpers_build_the_same_sql():
    assert H.unheld_sql("q") == "coalesce(q.held,0)=0"
    assert H.refs_task_id({"task": ["", "t-1"]}) == "t-1"
    assert "json_each(m.refs,'$.task')" in H.task_ref_sql("m.refs")
    assert all(f"'{via}'" in H.typed_by_person_sql() for via in H.OWN_HAND_VIA)


def test_run_now_keeps_its_private_task_guard(conn):
    ana = H.human_actor("ana")
    row = H.task_create(conn, ana, "Acme renewal terms", "", ana, private=True)
    with pytest.raises(H.Refused) as got:
        H.task_run_now(conn, ana, row["id"])
    assert (got.value.rule, got.value.private) == ("run-now", True)
