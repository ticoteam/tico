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
    hubdb_audit,
    hubdb_conversations,
    hubdb_history,
    hubdb_identity,
    hubdb_message_refs,
    hubdb_messages,
    hubdb_quiet_notes,
    hubdb_reads,
    hubdb_schedules,
    hubdb_severity,
    hubdb_status,
    hubdb_tags,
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
    hubdb_audit: (
        "VIA",
        "DELEGATION",
        "BY_TOKEN",
        "PRIVATE_WRITE",
        "CLOSE_PROBE",
        "RUN",
        "SESSION",
        "REFUSAL_TASK",
        "BULK_CALL",
        "NO_TRIGGERS",
        "refusal_task",
        "private_write",
        "private_task_write",
        "event",
        "_building",
        "hook",
        "_automation_hears",
        "_task_facts",
        "writing_refusal",
        "refuse",
        "require_person_ask",
        "style_problems",
        "_clip",
    ),
    hubdb_severity: (
        "SECRETS_PATH",
        "OTHER_REPO",
        "known_repos",
        "own_repos",
        "names_other_repo",
        "other_repo_named",
        "SENSITIVE_WORDS",
        "classify",
        "path_mentioned",
        "escape_found",
        "ESCAPE_PREVIEW_MAX",
        "escape_preview",
        "QUARANTINE_SCOPES_SQL",
        "_escalate",
        "_review_exists",
        "_review_task",
        "QUARANTINE_COOLDOWN_S",
        "COUNT_QUARANTINE",
        "quarantine_hold",
        "quarantine_reason",
        "quarantine_is_escape",
        "released_how",
        "LEGACY_ESCAPE",
        "quarantine_review",
        "quarantine_resumes",
        "quarantine_words",
        "builder_notice",
        "COOLED_BOTS_SQL",
        "lift_cooled_quarantines",
        "quarantine",
        "QUARANTINE_LIFTED",
        "quarantine_lifted_note",
    ),
    hubdb_identity: (
        "_actor_exists",
        "_writer",
        "_message_writer",
        "resolve_actor",
        "_template_owner",
        "HELD_STATES",
        "INACTIVE_STATES",
        "back_when",
        "target_inactive",
        "held_note",
        "held_for",
        "_reach",
        "task_taking_refusal",
        "_takes_tasks",
        "recruiting",
        "_recruiting",
        "_onboarding",
        "_learning",
        "_learner",
        "HEALTH_MONITOR",
        "_agent_ops_only",
        "default_human",
        "sync_registry",
    ),
    hubdb_tags: (
        "tag",
        "tag_by_key",
        "TAG_KINDS",
        "_tag_view",
        "tags",
        "tag_can_edit",
        "tag_create",
        "tag_update",
        "_tag_bot_writers",
        "_granted_labels",
        "TASK_TAGS_SQL",
        "hydrate_task_tags",
        "_set_task_tags",
        "_label_writer",
        "_held_labels",
        "_create_labels",
    ),
    hubdb_conversations: (
        "open_conversation",
        "chat_home",
        "_pair_conversation",
        "_opener",
    ),
    hubdb_messages: (
        "NOTICE_DAYS",
        "check_message_refs",
        "say",
        "_say",
        "_held_queue_drains",
        "_held_queue_settled_sql",
        "_held_queue_pending",
        "_held_queue_admit",
        "held_queue_recheck",
        "unless_queue_full",
        "session_of",
        "session_stamp",
        "_write_message",
        "feed",
        "notice",
        "_secondary_recipient",
        "mark_delivered",
        "mark_read",
    ),
    hubdb_reads: (
        "BOT_SQL",
        "bot",
        "resolve_bot",
        "rename_bot",
        "bots",
        "HUMAN_ACCOUNT_COLUMNS",
        "human",
        "humans",
        "CONVERSATION_SQL",
        "conversation",
        "prime_conversations",
        "conversation_rows",
        "conversations_for",
        "chats_with",
        "MESSAGE_SQL",
        "message",
        "prime_messages",
        "_prime_message_lookups",
        "MESSAGE_PARENT_DEPTH",
        "prime_message_rows",
        "message_view",
        "messages",
        "undelivered",
        "inbox_pages",
        "mark_answered",
        "inbox",
        "notices",
        "TASK_ROW_SQL",
        "prime_task_rows",
        "prime_tasks",
        "task",
        "task_untagged",
        "task_labels",
        "labels_in_use",
        "FINISHED_WHEN",
        "KEYSET_SQL",
        "TASK_ORDERS",
        "task_sort_key",
        "tasks",
        "_kept_task_rows",
        "task_flow",
        "status",
        "status_live",
        "status_all",
        "status_history",
        "turns",
        "refusals_for",
        "events",
        "TASK_ORIGIN_SQL",
        "prime_task_origins",
        "task_origin",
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


def test_a_patch_of_hubdb_event_reaches_the_moved_refusal(conn, monkeypatch):
    # The moved modules call even their own names through hubdb (`H.event`), so a patch of H.event reaches refuse.
    seen = []
    monkeypatch.setattr(H, "event", lambda conn, actor, action, target="", detail=None: seen.append((action, target)))
    with pytest.raises(H.Refused) as got:
        H.refuse(conn, H.bot_actor("cmo"), "lint", "the title is empty")
    assert got.value.rule == "lint"
    assert ("refused", "lint") in seen


def test_a_moved_hook_still_logs_under_hubdbs_logger(conn, monkeypatch, caplog):
    from backend import webhooks

    def broken(conn):
        raise RuntimeError("webhooks down")

    monkeypatch.setattr(webhooks, "listening", broken)
    with caplog.at_level("WARNING", logger=H.__name__):
        H.hook(conn, "task.updated", "t-1", lambda: {}, H.TICO_ACTOR)
    assert [(r.name, r.getMessage()) for r in caplog.records if "not queued" in r.getMessage()] == [
        (H.__name__, "webhook event task.updated was not queued")
    ]


def test_moved_tag_writers_and_reads_round_trip(conn):
    ana = H.human_actor("ana")
    made = H.tag_create(conn, ana, "renewals", owner=ana)
    assert H.tag_by_key(conn, "renewals")["id"] == made["id"]
    assert H.tag(conn, made["id"])["key"] == "renewals"
    assert "renewals" in [t["key"] for t in H.tags(conn)]
    row = H.task_create(conn, ana, "Acme renewal terms", "", ana, labels=["renewals", "pricing"])
    [read] = [dict(H.task(conn, row["id"]))]
    H.hydrate_task_tags(conn, [read])
    assert [t["key"] for t in read["tags"]] == ["renewals", "pricing"]


def test_moved_severity_reads_classify_and_mask(conn):
    assert H.escape_found("read secrets/api.txt", H.bot_actor("cmo"), conn) == "secrets/"
    assert "sk-live-0123456789abcdef0123" not in H.escape_preview("key sk-live-0123456789abcdef0123")
    assert H.quarantine_hold(conn, "cmo") is None
    assert H.quarantine_reason(conn, "cmo") == ""


def test_moved_identity_reads_resolve_and_reach(conn):
    assert H.resolve_actor(conn, "cmo") == H.bot_actor("cmo")
    assert H.default_human(conn)
    assert H._actor_exists(conn, H.bot_actor("cmo")) and not H._actor_exists(conn, H.bot_actor("nobody-here"))
    assert H.recruiting(conn, H.bot_actor("cmo")) is None


@pytest.mark.parametrize(
    "module",
    [hubdb_audit, hubdb_severity, hubdb_identity, hubdb_tags, hubdb_conversations, hubdb_messages, hubdb_reads],
    ids=lambda m: m.__name__,
)
def test_every_hubdb_name_a_moved_module_reads_is_on_hubdb(module):
    # The moved code reaches hubdb's names at call time (`H.isolated`, `H.LINT_CODES`): an import hubdb no longer
    # uses itself must stay, or the moved code fails only when it runs.
    import re

    read = set(re.findall(r"\bH\.(\w+)", Path(module.__file__).read_text()))
    assert sorted(name for name in read if not hasattr(H, name)) == []


def test_moved_conversation_opener_reads_hubdb_now_and_new_id(conn, monkeypatch):
    monkeypatch.setattr(H, "now", lambda: "2026-11-29T06:00:00.000000Z")
    monkeypatch.setattr(H, "new_id", lambda: "fixed-room")
    ana = H.human_actor("ana")
    room = H.open_conversation(conn, ana, [H.bot_actor("cmo")], subject="Renewals")
    assert (room["id"], room["created_at"], room["scope"]) == ("fixed-room", "2026-11-29T06:00:00.000000Z", "direct")
    assert H._opener(conn, "fixed-room") == ana


def test_a_moved_conversation_opener_still_refuses_through_hubdb(conn):
    with pytest.raises(H.Refused) as got:
        H.open_conversation(conn, H.human_actor("ana"), [H.bot_actor("cmo")], kind="gossip")
    assert got.value.rule == "kind"


def test_moved_say_reads_and_marks_round_trip(conn):
    ana, cmo = H.human_actor("ana"), H.bot_actor("cmo")
    said = H.say(conn, ana, cmo, "Are Acme's renewal terms ready?")
    assert H.message(conn, said["id"])["body"] == "Are Acme's renewal terms ready?"
    assert [m["id"] for m in H.messages(conn, said["conversation_id"])] == [said["id"]]
    assert said["conversation_id"] in [c["id"] for c in H.conversations_for(conn, ana)]
    assert said["id"] in [m["id"] for m in H.undelivered(conn, cmo)]
    H.mark_delivered(conn, H.TICO_ACTOR, said["id"])
    assert H.message(conn, said["id"])["delivered_at"]
    H.mark_read(conn, cmo, said["id"])
    assert H.message(conn, said["id"])["read_at"]


def test_a_moved_notice_keeps_its_default_expiry_and_reads_hubdb_say(conn, monkeypatch):
    # `notice` takes NOTICE_DAYS as its default at load, so the constant moved with it; it still writes through H.say.
    assert H.NOTICE_DAYS == hubdb_messages.NOTICE_DAYS == 14
    said = []
    real = H.say
    monkeypatch.setattr(H, "say", lambda *a, **k: said.append(k["kind"]) or real(*a, **k))
    sent = H.notice(conn, H.TICO_ACTOR, H.human_actor("ana"), "Acme renewal moved to Review.")
    assert said == ["notice"]
    assert sent["expires_at"] == H.shift(sent["created_at"], days=14)


def test_moved_session_of_sets_and_resets_hubdbs_session():
    before = H.SESSION.get()
    with H.session_of("cmo", sender=H.bot_actor("cmo")):
        assert H.SESSION.get() == ("cmo", H.bot_actor("cmo"))
    assert H.SESSION.get() == before


def test_moved_task_reads_list_and_page(conn):
    ana = H.human_actor("ana")
    first = H.task_create(conn, ana, "Acme renewal terms", "", ana)
    second = H.task_create(conn, ana, "Acme pricing page", "", ana)
    assert H.task(conn, first["id"])["title"] == "Acme renewal terms"
    listed = [t["id"] for t in H.tasks(conn, owner=ana)]
    assert sorted(listed) == sorted([first["id"], second["id"]])
    [page_one] = H.tasks(conn, owner=ana, limit=1)
    [page_two] = H.tasks(conn, owner=ana, limit=1, after=H.task_sort_key(page_one))
    assert {page_one["id"], page_two["id"]} == {first["id"], second["id"]}
    assert H.bot(conn, "cmo")["id"] == "cmo"
    assert H.human(conn, "ana")["id"] == "ana"


def test_reads_constants_that_read_hubdb_at_load_stay_on_hubdb():
    # Each reads a hubdb name at load (delivery_counts_sql, TASKS), so it stays in hubdb.py beside the moved reads.
    for name in ("WAITING_TERMS", "UNREAD_PAGE_SQL", "TASK_SQL", "_TASK_ROW_READS"):
        assert not hasattr(hubdb_reads, name), name
    assert H.delivery_counts_sql("m", "d.recipient", "d.reason") in H.UNREAD_PAGE_SQL
    assert H._TASK_ROW_READS[1] == H.TASK_SQL
