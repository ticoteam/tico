"""What the Assistant did for you: listed with the words it acted on, undone once and only once, and only by you.
Every change here is made through the real route, cited to the person's own message the way their Assistant's turn does."""

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone

import pytest
import time_machine

from backend import hubdb as H
from backend.tests.helpers.api import get, headers, post  # noqa: F401
from backend.tests.helpers.api import setup_attempt  # noqa: F401
from backend.tests.helpers.assistant import asked, assistant_turn, room, say, turn_message
from backend.tests.helpers.automation_api import make


def task_row(api, task_id):
    with api.app.state.store.read() as c:
        return dict(H.task(c, task_id))


def changes_for(api, obj, token="ben-test"):
    return [c for c in get(api, "assistant/changes?days=30", token)["changes"] if c["object"] == obj]


def restore(api, cid, token="ben-test", expected=200):
    r = api.post(f"/api/v2/assistant/changes/{cid}/restore", json={}, headers=headers(token))
    assert r.status_code == expected, r.text
    return r.json()


def as_assistant(api, person, work):
    """Run `work(c)` in one transaction as the person's Assistant, cited to nothing: how the route stamps its writes."""
    with api.app.state.store.transaction() as c:
        via, deleg = H.VIA.set("assistant"), H.DELEGATION.set({"for": person, "cited": "", "run": ""})
        try:
            return work(c)
        finally:
            H.VIA.reset(via)
            H.DELEGATION.reset(deleg)


def needs_ids(api, token="ben-test"):
    """The open tasks on the person's list: their own work is in Tasks (Needs you holds only what is asked of them)."""
    return {t["id"] for t in get(api, "tasks?status=open", token)["tasks"]}


def close_on_turn(api, task_id, attempt, said, version=None, to="closed", why=None):
    """The turn's close (or other move) of a task, through the task's own route, cited to the person's message."""
    version = task_row(api, task_id)["version"] if version is None else version
    body = {"to": to, "version": version, **({"why": why} if why else {})}
    return asked(api, f"tasks/{task_id}/move", body, attempt["token"], said)


def set_turns_at_once(api, limit, token):
    rev = get(api, "bots/ops", token)["revision"]
    return post(api, "bots/ops/turns-at-once", {"turns_at_once": limit, "expected_revision": rev}, token=token)


def turns_at_once(api, token):
    with api.app.state.store.read() as c:
        from backend import bot_settings, start_places

        row = c.execute(bot_settings.ROW_SQL + " WHERE bc.bot=?", ("ops",)).fetchone()
        return start_places.bot_limit(json.loads(row["config"] or "{}") or {})


def test_a_close_through_the_route_is_listed_and_restored_to_its_exact_prior_state(api):
    task = post(api, "tasks", {"title": "Old release notes", "body": "x", "owner": "human:ben"}, token="ben-test")
    before = task_row(api, task["id"])
    assert task["id"] in needs_ids(api)

    r, attempt = assistant_turn(api, "ben-test", "Close the old release notes")
    said = turn_message(api, attempt)
    close_on_turn(api, task["id"], attempt, said, task["version"])
    assert task_row(api, task["id"])["status"] == "closed"
    assert task["id"] not in needs_ids(api)

    [change] = changes_for(api, f"task:{task['id']}")
    assert change["what"].startswith("Closed") and change["undoable"] is True
    assert change["words"] == "Close the old release notes"

    restored = restore(api, change["id"])
    assert restored["restored"] is True and restored["already"] is False
    after = task_row(api, task["id"])
    assert (after["status"], after["stage_id"], after["closed_by_id"]) == (before["status"], before["stage_id"], None)
    assert task["id"] in needs_ids(api)


@pytest.mark.parametrize("event_missing", [False, True], ids=["damaged-event", "missing-event"])
def test_a_move_with_no_readable_matching_event_keeps_its_row_without_words(api, event_missing):
    task = post(api, "tasks", {"title": "Release notes", "body": "x", "owner": "human:ben"}, token="ben-test")
    task_id = task["id"]
    _, attempt = assistant_turn(api, "ben-test", "Close the release notes")
    close_on_turn(api, task_id, attempt, turn_message(api, attempt))
    say(api, "Reopen the release notes", "ben-test")
    request = room(api, "ben-test")["messages"][-1]
    close_on_turn(api, task_id, attempt, request["id"], to="reopen", why="Requested in chat")

    [reopened, closed] = changes_for(api, f"task:{task_id}")
    assert reopened["words"] == "Reopen the release notes"
    assert closed["words"] == "Close the release notes"

    with api.app.state.store.transaction() as c:
        action = "WHERE action='task.close' AND actor='human:ben' AND target=?"
        if event_missing:
            c.execute("DELETE FROM events " + action, (task_id,))
        else:
            c.execute("UPDATE events SET detail='{' " + action, (task_id,))

    assert changes_for(api, f"task:{task_id}") == [reopened, {**closed, "words": ""}]


def test_restoring_a_change_twice_changes_nothing_and_says_so(api):
    task = post(api, "tasks", {"title": "Twice", "body": "x", "owner": "human:ben"}, token="ben-test")
    r, attempt = assistant_turn(api, "ben-test", "Close it")
    close_on_turn(api, task["id"], attempt, turn_message(api, attempt), task["version"])
    cid = changes_for(api, f"task:{task['id']}")[0]["id"]
    assert restore(api, cid)["already"] is False
    version = task_row(api, task["id"])["version"]
    assert restore(api, cid)["already"] is True
    assert task_row(api, task["id"])["version"] == version


def test_a_bulk_close_through_the_route_is_one_change_per_task(api):
    a = post(api, "tasks", {"title": "Bulk one", "body": "x", "owner": "human:ben"}, token="ben-test")
    b = post(api, "tasks", {"title": "Bulk two", "body": "x", "owner": "human:ben"}, token="ben-test")
    r, attempt = assistant_turn(api, "ben-test", "Close both of these")
    said = turn_message(api, attempt)
    # Many tasks at once is a person's own (task-bulk refuses a turn); the turn closes each through its own route.
    refused = asked(
        api, "task-bulk", {"filter": {"ids": [a["id"], b["id"]]}, "action": "close"}, attempt["token"], said, 403
    )
    assert "Only a person" in refused["error"]["detail"]
    for task in (a, b):
        close_on_turn(api, task["id"], attempt, said, task["version"])
    restore_one_of_two(api, a["id"], b["id"])


def restore_one_of_two(api, a, b):
    per_task = {t: changes_for(api, f"task:{t}") for t in (a, b)}
    assert all(len(rows) == 1 and rows[0]["undoable"] for rows in per_task.values())
    restore(api, per_task[a][0]["id"])
    assert task_row(api, a)["status"] != "closed"
    assert task_row(api, b)["status"] == "closed"


def test_a_setting_the_assistant_changes_through_the_route_is_listed_and_restored(api):
    r, attempt = assistant_turn(api, "ana-test", "Let ops run three turns at once")
    said = turn_message(api, attempt)
    rev = get(api, "bots/ops", "ana-test")["revision"]
    asked(api, "bots/ops/turns-at-once", {"turns_at_once": 3, "expected_revision": rev}, attempt["token"], said)
    [change] = [
        c
        for c in get(api, "assistant/changes?days=30", "ana-test")["changes"]
        if c["object"] == "setting:ops:turns_at_once"
    ]
    assert change["undoable"] is True
    restore(api, change["id"], token="ana-test")
    assert turns_at_once(api, "ana-test") is None


def test_old_settings_with_missing_bots_or_unknown_fields_stay_in_the_list(api):
    db_path = api.app.state.store.settings.db_path
    # A legacy database can have settings history whose bot row is gone.
    with closing(sqlite3.connect(db_path)) as c, c:
        c.executemany(
            "INSERT INTO settings_changes(id,bot,field,before,after,actor,created_at,via) "
            "VALUES(?,?,?,?,?,'human:ana',?,'assistant')",
            [
                ("deleted-bot", "retired-bot", "model", "{}", "{}", H.now()),
                ("old-setting", "ops", "retired_field", "null", "null", H.now()),
                ("bad-setting", "ops", "turns_at_once", "{", "null", H.now()),
            ],
        )

    changes = {change["id"]: change for change in get(api, "assistant/changes")["changes"]}
    for cid, reason in (("deleted-bot", "bot"), ("old-setting", "setting"), ("bad-setting", "record")):
        change = changes[cid]
        assert change["undoable"] is False
        assert reason in change["why_not"]
        restore(api, cid, token="ana-test", expected=409)


def test_legacy_setting_snapshots_distinguish_optional_values_from_malformed_fields():
    from backend.settings_admin import SettingsAdmin

    # These settings use different shapes when present and may contain more fields in the saved snapshot.
    cases = (
        ("placement", {"runner_id": None}, {"runner_id": []}),
        ("access", {"read": {"people": ["ben"]}}, {"read": {"people": 1}}),
        ("fallback", {"harness": "codex", "model": "model", "compact_at": 200_000}, {"model": "model"}),
        ("task_model", {"compact_at": 200_000}, {"reasoning_effort": {}}),
        ("profile", {"profile": "custom", "options": {"sweeps": True}}, {"profile": "custom", "options": []}),
        ("identity", {"display_name": "Ops", "description": ""}, {"display_name": "Ops"}),
        ("lifecycle", {"state": "archived"}, {"state": []}),
    )
    for field, valid, invalid in cases:
        assert SettingsAdmin.valid_undo_snapshot(field, valid)
        assert not SettingsAdmin.valid_undo_snapshot(field, invalid)


def test_undo_refuses_a_model_change_with_an_invalid_prior_snapshot(api):
    services = api.app.state.assistant_changes_services
    with api.app.state.store.transaction() as c:
        current = services.settings_admin.snapshot(c, "ops", "model")
        c.execute(
            "INSERT INTO settings_changes(id,bot,field,before,after,actor,created_at,via) "
            "VALUES('invalid-model','ops','model','[]',?,'human:ana',?,'assistant')",
            (json.dumps(current), H.now()),
        )
    [change] = changes_for(api, "setting:ops:model", "ana-test")
    assert change["undoable"] is False and change["why_not"]
    restore(api, change["id"], token="ana-test", expected=409)


def test_undo_preserves_a_list_of_previous_bot_owners(api):
    services = api.app.state.assistant_changes_services
    with api.app.state.store.transaction() as c:
        current = services.settings_admin.snapshot(c, "ops", "owners")
        c.execute(
            "INSERT INTO settings_changes(id,bot,field,before,after,actor,created_at,via) "
            "VALUES('owner-list','ops','owners',?,?,'human:ana',?,'assistant')",
            (json.dumps(["ben"]), json.dumps(current), H.now()),
        )
    [change] = changes_for(api, "setting:ops:owners", "ana-test")
    assert change["undoable"] is True
    assert restore(api, change["id"], token="ana-test")["restored"] is True
    with api.app.state.store.read() as c:
        assert services.settings_admin.snapshot(c, "ops", "owners") == ["ben"]


def test_undo_refuses_an_automation_change_with_an_incomplete_prior_flow(api):
    step = {"id": "t", "type": "action", "do": "create_task", "args": {"title": "Check"}}
    aid = make(api, "ben-test", owner="person:ben", steps=[step])["id"]
    with api.app.state.store.transaction() as c:
        current = c.execute("SELECT flow FROM automations WHERE id=?", (aid,)).fetchone()["flow"]
        for before in ({"owner": "person:ben"}, dict(json.loads(current), trigger={"type": "schedule"})):
            c.execute(
                "INSERT INTO audit_log(id,created_at,actor,object,before,after,via) "
                "VALUES(?,?,'human:ben',?,?,?,'assistant')",
                (H.new_id(), H.now(), f"automation:{aid}", json.dumps(before), current),
            )
    changes = changes_for(api, f"automation:{aid}")
    assert len(changes) == 2
    for change in changes:
        assert change["undoable"] is False and change["why_not"]
        restore(api, change["id"], expected=409)
    with api.app.state.store.read() as c:
        assert c.execute("SELECT flow FROM automations WHERE id=?", (aid,)).fetchone()["flow"] == current


def test_damaged_audit_and_move_payloads_leave_other_changes_available(api):
    with api.app.state.store.transaction() as c:
        for index, (before, after) in enumerate((("{}", "{"), (None, None), ("[]", "{}"))):
            c.execute(
                "INSERT INTO audit_log(id,created_at,actor,object,before,after,via) "
                "VALUES(?,?,'human:ben','automation:old',?,?,'assistant')",
                (f"old-audit-{index}", H.now(), before, after),
            )
        for index, data in enumerate(("{", None, '{"move":[]}')):
            c.execute(
                "INSERT INTO history_events(id,subject_type,subject_id,actor_id,kind,old,new,via,data,created_at) "
                "VALUES(?,'task','retired-task','human:ben','move','from','to','assistant',?,?)",
                (f"old-move-{index}", data, H.now()),
            )

    task = post(api, "tasks", {"title": "Current task", "body": "x", "owner": "human:ben"}, token="ben-test")
    as_assistant(api, "human:ben", lambda c: H.task_close(c, "human:ben", task["id"], note=""))

    # Malformed rows still count toward the page size and retain their cursor position.
    page = get(api, "assistant/changes?limit=1", "ben-test")
    [latest] = page["changes"]
    assert latest["object"] == f"task:{task['id']}" and latest["undoable"] is True
    older = get(api, f"assistant/changes?before={page['next']}", "ben-test")
    assert len(older["changes"]) == 6 and older["next"] is None
    for change in older["changes"]:
        assert change["undoable"] is False
        assert "record" in change["why_not"]
        restore(api, change["id"], expected=409)


def test_damaged_events_without_assistant_provenance_do_not_break_the_list(api):
    task = post(api, "tasks", {"title": "Current task", "body": "x", "owner": "human:ben"}, token="ben-test")
    as_assistant(api, "human:ben", lambda c: H.task_close(c, "human:ben", task["id"], note=""))
    with api.app.state.store.transaction() as c:
        for cid, action, detail in (
            ("broken-create", "task.create", '{"via":"assistant"'),
            ("null-create", "task.create", None),
            ("broken-close", "task.close", "{"),
        ):
            c.execute(
                "INSERT INTO events(id,created_at,actor,action,target,detail) VALUES(?,?,'human:ben',?,?,?)",
                (cid, H.now(), action, task["id"], detail),
            )

    [change] = changes_for(api, f"task:{task['id']}")
    assert change["undoable"] is True
    restore(api, "broken-create", expected=404)
    restore(api, change["id"])
    assert task_row(api, task["id"])["status"] == "open"


def test_someone_elses_change_is_not_found(api):
    task = post(api, "tasks", {"title": "Ana's", "body": "x", "owner": "human:ben"}, token="ben-test")
    r, attempt = assistant_turn(api, "ben-test", "Close it")
    close_on_turn(api, task["id"], attempt, turn_message(api, attempt), task["version"])
    cid = changes_for(api, f"task:{task['id']}")[0]["id"]
    restore(api, cid, token="cara-test", expected=404)


def test_a_message_citing_the_assistant_is_listed_however_its_refs_are_spaced(api):
    with api.app.state.store.transaction() as c:
        msg = H.say(c, "human:ben", "bot:assistant", "Ask Ops about the reset", kind="say")
        c.execute("UPDATE messages SET refs=? WHERE id=?", ('{"via":"assistant"}', msg["id"]))
    listed = [c for c in get(api, "assistant/changes?days=30", "ben-test")["changes"] if c["id"] == msg["id"]]
    assert listed and listed[0]["undoable"] is False
    restore(api, msg["id"], expected=409)


def test_undoing_an_assistant_reopen_leaves_the_task_closed_again(api):
    task = post(api, "tasks", {"title": "Reopen then undo", "body": "x", "owner": "human:ben"}, token="ben-test")
    post(api, f"tasks/{task['id']}/move", {"to": "closed", "version": task["version"]}, token="ben-test")
    r, attempt = assistant_turn(api, "ben-test", "Reopen the task")
    close_on_turn(api, task["id"], attempt, turn_message(api, attempt), to="reopen", why="Ben asked")
    assert task_row(api, task["id"])["status"] == "open"
    [change] = changes_for(api, f"task:{task['id']}")
    assert change["undoable"] is True
    restore(api, change["id"])
    row = task_row(api, task["id"])
    assert row["status"] == "closed" and row["closed_by_id"] == "human:ben"


def test_a_manager_who_is_not_the_owner_undoes_their_own_assistant_setting(api):
    """A co-owner of the bot made the setting through their Assistant; the list says so and restore does it."""
    post(api, "bots/ops/co-owners", {"add": ["cara"]})
    set_turns_at_once(api, 2, "cara-test")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE settings_changes SET via='assistant' WHERE bot='ops' AND field='turns_at_once'")
    [change] = [
        c
        for c in get(api, "assistant/changes?days=30", "cara-test")["changes"]
        if c["object"] == "setting:ops:turns_at_once"
    ]
    assert change["undoable"] is True
    restore(api, change["id"], token="cara-test")
    assert turns_at_once(api, "cara-test") is None


def test_a_change_to_a_task_the_person_can_no_longer_see_names_no_title(api):
    task = post(api, "tasks", {"title": "Ben's soon-private task", "body": "x", "owner": "human:ben"}, token="ben-test")
    post(api, f"tasks/{task['id']}/owner", {"owner": "human:ana", "version": task["version"]}, token="ben-test")
    as_assistant(api, "human:ben", lambda c: H.task_close(c, "human:ben", task["id"], note=""))
    with api.app.state.store.transaction() as c:  # the owner moved through /owner; who asked for it is a field
        c.execute("UPDATE tasks SET private=1, requester_id='human:ana' WHERE id=?", (task["id"],))
    assert api.get(f"/api/v2/tasks/{task['id']}", headers=headers("ben-test")).status_code == 404
    [change] = changes_for(api, f"task:{task['id']}")
    assert change["what"] == "Closed a task you can no longer see"
    assert change["undoable"] is False and change["why_not"] == "a task you can no longer see"
    assert "soon-private" not in json.dumps(change)
    restore(api, change["id"], expected=409)


def test_an_automation_change_is_not_restored_by_someone_who_no_longer_manages_it(api):
    aid = make(api)["id"]
    with api.app.state.store.transaction() as c:
        now = json.loads(c.execute("SELECT flow FROM automations WHERE id=?", (aid,)).fetchone()["flow"])
        before = dict(now, name="Earlier name")
        after = dict(now, owner="human:ana")
        c.execute(
            "INSERT INTO audit_log (id, created_at, actor, object, before, after, via) VALUES (?,?,?,?,?,?,?)",
            (H.new_id(), H.now(), "human:ben", f"automation:{aid}", json.dumps(before), json.dumps(after), "assistant"),
        )
        c.execute("UPDATE automations SET flow=? WHERE id=?", (json.dumps(after), aid))
    [change] = [
        c for c in get(api, "assistant/changes?days=30", "ben-test")["changes"] if c["object"] == f"automation:{aid}"
    ]
    assert change["undoable"] is False and change["why_not"] == "you no longer manage this automation"
    restore(api, change["id"], token="ben-test", expected=409)


def test_an_owner_change_the_assistant_made_is_restored_to_the_earlier_owner(api):
    task = post(api, "tasks", {"title": "Handover", "body": "x", "owner": "human:ben"}, token="ben-test")
    as_assistant(api, "human:ben", lambda c: H.task_update(c, "human:ben", task["id"], owner="human:cara"))
    [change] = changes_for(api, f"task:{task['id']}")
    assert change["undoable"] is True, change
    restore(api, change["id"])
    assert task_row(api, task["id"])["owner_id"] == "human:ben"


def test_a_note_only_update_right_after_a_close_does_not_reopen_it(api):
    task = post(api, "tasks", {"title": "Close then note", "body": "x", "owner": "human:ben"}, token="ben-test")
    as_assistant(api, "human:ben", lambda c: H.task_close(c, "human:ben", task["id"], note=""))
    as_assistant(api, "human:ben", lambda c: H.task_update(c, "human:ben", task["id"], note="Only a note"))
    # A field edit is not a move: it is not listed, and the close before it stays the one to take back.
    [close] = changes_for(api, f"task:{task['id']}")
    assert close["what"].startswith("Closed") and close["undoable"] is True
    assert task_row(api, task["id"])["status"] == "closed"
    restore(api, close["id"])
    assert task_row(api, task["id"])["status"] != "closed"


def test_five_changes_page_two_at_a_time_with_no_gaps_and_no_early_end(api):
    tasks = [
        post(api, "tasks", {"title": f"Page {n}", "body": "x", "owner": "human:ben"}, token="ben-test")
        for n in range(5)
    ]
    as_assistant(api, "human:ben", lambda c: [H.task_close(c, "human:ben", t["id"], note="") for t in tasks])
    mine = {f"task:{t['id']}" for t in tasks}
    pages, before = [], ""
    for _ in range(5):
        page = get(api, "assistant/changes?days=30&limit=2" + (f"&before={before}" if before else ""), "ben-test")
        pages.append(page)
        before = page["next"]
        if not before:
            break
    assert [len([c for c in p["changes"] if c["object"] in mine]) for p in pages] == [2, 2, 1]
    assert all(p["next"] for p in pages[:-1]) and pages[-1]["next"] is None
    ids = [c["id"] for p in pages for c in p["changes"] if c["object"] in mine]
    assert len(ids) == len(set(ids)) == 5


def test_undoing_an_automation_change_that_would_leave_it_ended_is_refused(api):
    with time_machine.travel(datetime(2026, 11, 2, 8, 0, tzinfo=timezone.utc), tick=False):
        task = {"id": "t", "type": "action", "do": "create_task", "args": {"title": "Check"}}
        aid = make(api, "ben-test", owner="person:ben", steps=[task], ends_at="2026-11-03T00:00:00Z")["id"]
        with api.app.state.store.transaction() as c:
            now = json.loads(c.execute("SELECT flow FROM automations WHERE id=?", (aid,)).fetchone()["flow"])
            c.execute(
                "INSERT INTO audit_log (id, created_at, actor, object, before, after, via) VALUES (?,?,?,?,?,?,?)",
                (
                    H.new_id(),
                    H.now(),
                    "human:ben",
                    f"automation:{aid}",
                    json.dumps(dict(now, name="Earlier")),
                    json.dumps(now),
                    "assistant",
                ),
            )
    with time_machine.travel(datetime(2026, 11, 4, 8, 0, tzinfo=timezone.utc), tick=False):
        [change] = changes_for(api, f"automation:{aid}")
        assert "set a later one" in json.dumps(restore(api, change["id"], expected=422))
        assert get(api, f"automations/{aid}", "ben-test")["name"] == "Morning check"
