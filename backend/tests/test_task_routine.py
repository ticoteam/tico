"""`tasks.routine` and Tico as requester (backend/hubdb_tasks.py `task_create`): only the server's own producers set them.
An automation's own bot turn is routine with Tico as requester, still filed by the automation's owner; a task an
automation files for a person is not routine; a routine task a person comes to own stops being routine; no request
body or caller can set either, and Tico as requester needs the server's housekeeping path.
Synthetic fixtures: the api fixture's bots and people (backend/tests/helpers/api_app.py; Ana owns the company)."""

import pytest

from backend import automation_actions as AA
from backend import automations as A
from backend import hubdb as H
from backend import task_engine
from backend.tests.helpers.api import get, headers, post

STEP = {"id": "file", "type": "action", "do": "create_task", "args": {"title": "Renew the lease", "owner": "ben"}}


def automation(api):
    """Ana's automation, saved through the API: its row and its flow."""
    trigger = {"type": "webhook", "id": "lease"}
    body = {"name": "Lease watch", "owner": "person:ana", "trigger": trigger, "steps": [STEP]}
    aid = post(api, "automations", body)["id"]
    with api.app.state.store.read() as c:
        return {"id": aid, "flow": A.flow_of(A._row(c, aid))}


def task(api, task_id):
    with api.app.state.store.read() as c:
        return H.task(c, task_id)


def filed_by(api, task_id):
    with api.app.state.store.read() as c:
        return c.execute("SELECT actor FROM events WHERE action='task.create' AND target=?", (task_id,)).fetchone()[0]


def test_an_automations_task_for_a_person_is_not_routine_and_its_bot_turn_is(api):
    auto = automation(api)
    with api.app.state.store.transaction() as c:
        filed = AA._create_task(c, auto, "run_1", {"title": "Renew the lease", "owner": "person:ben"}, {})
        turn = AA.start_turn(c, auto, "run_1", "turn", "bot:ops", "Check the lease dates.", "assistant")
    asked = task(api, filed["task"])
    assert (asked["owner_id"], asked["requester_id"], asked["routine"]) == ("human:ben", "human:ana", 0)
    assert "routine" not in get(api, f"tasks/{asked['id']}", token="ben-test")["task"]
    housekeeping = task(api, turn["ref"])
    assert (housekeeping["owner_id"], housekeeping["requester_id"], housekeeping["routine"]) == (
        "bot:ops",
        H.TICO_ACTOR,
        1,
    )
    assert filed_by(api, housekeeping["id"]) == "human:ana", "the automation's owner still files and runs it"
    assert get(api, f"tasks/{housekeeping['id']}")["task"]["routine"] is True


def test_a_persons_own_assistant_turn_is_theirs_and_not_routine(api):
    auto = automation(api)
    with api.app.state.store.transaction() as c:
        turn = AA.start_turn(c, auto, "run_1", "turn", "assistant:ana", "Sort my inbox.", "assistant")
    row = task(api, turn["ref"])
    assert (row["owner_id"], row["requester_id"], row["routine"]) == ("bot:assistant", "human:ana", 0)


def test_a_routine_task_a_person_comes_to_own_is_no_longer_routine(api):
    auto = automation(api)
    with api.app.state.store.transaction() as c:
        turn = AA.start_turn(c, auto, "run_1", "turn", "bot:ops", "Check the lease dates.", "assistant")
        task_engine.reassign(c, turn["ref"], "human:ben", "human:ana")
    row = task(api, turn["ref"])
    assert (row["owner_id"], row["routine"]) == ("human:ben", 0)
    assert "routine" not in get(api, f"tasks/{row['id']}", token="ben-test")["task"]


@pytest.mark.parametrize("field", [{"routine": True}, {"requester_id": "keeper"}, {"housekeeping": True}])
def test_a_request_body_cannot_set_routine_or_tico_as_requester(api, field):
    r = api.post("/api/v2/tasks", json={"title": "Tidy the notes", "owner": "ops", **field}, headers=headers())
    assert r.status_code == 422, r.text
    made = post(api, "tasks", {"title": "Tidy the notes", "owner": "ops"})
    assert "routine" not in made
    row = task(api, made["id"])
    assert (row["requester_id"], row["routine"]) == ("human:ana", 0)


def test_tico_as_requester_needs_the_housekeeping_path_and_a_bot_owner(api):
    with api.app.state.store.transaction() as c:
        with pytest.raises(H.Refused):
            H.task_create(c, "human:ana", "Tidy the notes", "", "bot:ops", requester_actor=H.TICO_ACTOR)
        with pytest.raises(H.Refused):
            H.task_create(
                c, "human:ana", "Tidy the notes", "", "human:ben", requester_actor=H.TICO_ACTOR, housekeeping=True
            )
        made = H.task_create(
            c, "human:ana", "Tidy the notes", "", "bot:ops", requester_actor=H.TICO_ACTOR, housekeeping=True
        )
    row = task(api, made["id"])
    assert (row["requester_id"], row["routine"]) == (H.TICO_ACTOR, 1)


def test_task_settings_routines_preserve_actual_state_and_do_not_run_jobs(api):
    """The system-routines listing projects what runs without granting writes or running a job."""
    with api.app.state.store.read() as c:
        before = [tuple(r) for r in c.execute("SELECT * FROM system_runs")]
    owner = get(api, "system-routines")
    reader = get(api, "system-routines", token="cara-test")
    by_key = lambda data: {r["key"]: r for r in data["jobs"]}
    mine, theirs = by_key(owner), by_key(reader)
    assert mine["heartbeat"]["task_trigger"] == "open" and mine["heartbeat"]["task_effect"] == "Wakes"
    assert "due_reminders" not in mine
    assert "health_scan" not in mine and "health_scan" not in theirs
    assert not any(job.get("can_change") for job in theirs.values())
    with api.app.state.store.read() as c:
        assert [tuple(r) for r in c.execute("SELECT * FROM system_runs")] == before
