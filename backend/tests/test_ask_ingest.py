"""Ask ingest (`backend/ask_ingest.py`): surviving unit, settings, handoff, plate, and readout tests.

Note: The `POST /api/v2/tasks` bot->person create gate moved to the server-owned Task Creation Rule +
`task.for_person` limit (see `backend/task_creation_rule.py` and `backend/tests/test_task_creation_rule.py`).
The remaining `ask_ingest.py` surfaces (existing-task handoffs, settings, readout, and plate/decision helpers)
stay tested here until Alignment retires `ask_ingest.py` completely.
"""

import pytest

from backend import ask_ingest as A
from backend import hubdb as H
from backend import question_marks
from backend.tests.helpers.api import setup_attempt  # noqa: F401
from backend.tests.helpers.ask_ingest import FakeModel, calls, gate, items, plate  # noqa: F401
from backend.tests.helpers.tasks_board import api, get, headers, post  # noqa: F401


def write_state(api):
    """The domain rows a refused ask must leave intact, including delivery and refusal/quarantine state."""
    with api.app.state.store.read() as c:
        return {
            table: [tuple(row) for row in c.execute(f"SELECT * FROM {table} ORDER BY rowid")]
            for table in (
                "tasks",
                "messages",
                "jobs",
                "visits",
                "requirements",
                "snoozes",
                "history_events",
                "idempotency",
                "refusals",
                "holds",
                "org_rule_holds",
            )
        }


def assert_refused(api, response, before=None):
    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["code"] == "ask_refused" and not error["retryable"], response.text
    if before is not None:
        assert write_state(api) == before, "refusal rolls back every domain row and counts toward no hold"
    [item] = items(api)[-1:]
    assert item["outcome"] in (A.SENT_BACK, A.FYI) and item["ref"] == "" and item["message_id"] is None
    return error["detail"]


def own_task(api, token, title="Plan the November launch"):
    r = api.post(
        "/api/v2/tasks", json={"owner": "ops", "title": title, "body": "Dates and venue."}, headers=headers(token)
    )
    assert r.status_code == 200 and "ingest" not in r.json(), r.text
    return r.json()["task"]


# ---- the decision table, plain code ----------------------------------------------------------------------------


def answers(clear=True, kind="chore", meets="none", urgency=1, recommends=False, covered="new"):
    return {
        "clear": clear,
        "kind": kind,
        "meets": meets,
        "urgency": urgency,
        "recommends": recommends,
        "covered": covered,
    }


@pytest.mark.parametrize(
    "load,given,expected",
    [
        (4, answers(), (A.THROUGH, "under_budget")),  # criterion 1
        (15, answers(), (A.SENT_BACK, "criteria")),  # criterion 2
        (15, answers(meets="line-4"), (A.THROUGH, "criteria")),  # criterion 3
        (40, answers(meets="line-4", recommends=True, urgency=1), (A.THROUGH, "recommends")),
        (40, answers(meets="line-4", recommends=True, urgency=2), (A.THROUGH, "recommends")),
        (40, answers(meets="line-4", recommends=False, urgency=3), (A.THROUGH, "urgent")),
        (40, answers(meets="line-4", recommends=False, urgency=1), (A.SENT_BACK, "recommends")),
        (40, answers(meets="none", recommends=True, urgency=2), (A.SENT_BACK, "recommends")),
        (120, answers(meets="line-4", recommends=True, urgency=2), (A.SENT_BACK, "urgent_only")),
        (120, answers(urgency=3), (A.THROUGH, "urgent")),
        (0, answers(kind="status"), (A.FYI, "status")),
        (50, answers(kind="chore"), (A.SENT_BACK, "recommends")),
        (0, answers(kind="own_work"), (A.SENT_BACK, "own_work")),
        (0, answers(kind="decision"), (A.SENT_BACK, "decision")),
        (0, answers(kind="decision", urgency=3), (A.SENT_BACK, "decision")),
        (4, answers(kind="setup"), (A.THROUGH, "under_budget")),
        (0, answers(clear=False), (A.SENT_BACK, "unclear")),
        (0, answers(clear=False, urgency=3), (A.THROUGH, "urgent")),
        (0, answers(clear=None), (A.FAILED_OPEN, "below_threshold")),
        (15, answers(meets=None), (A.FAILED_OPEN, "below_threshold")),
        (40, answers(meets="line-1", recommends=None), (A.FAILED_OPEN, "below_threshold")),
        (40, answers(meets="line-1", recommends=True, urgency=None), (A.THROUGH, "recommends")),
    ],
)
def test_the_budget_tightens_as_the_plate_fills(load, given, expected):
    assert A.decide(given, 10, load) == expected


def test_answers_under_threshold_read_as_unsure():
    raw = {
        "clear": {"noul": 0.5},
        "kind": {"choice": "decision", "confidence": 0.4},
        "urgency": {"score": 2.6, "confidence": 0.9},
        "recommends": {"noul": 0.1},
        "meets": {"choice": "line-1", "confidence": 0.95},
    }
    got = A.read(raw, {"clear": 0.7, "kind": 0.7, "urgency": 0.6, "recommends": 0.7, "meets": 0.7}, {"line-1": "x"}, {})
    assert got == {"clear": None, "kind": None, "recommends": False, "urgency": 3, "meets": "line-1", "covered": "new"}


# ---- settings & slots ------------------------------------------------------------------------------------------


def test_ask_ingest_and_rule_checks_have_their_own_slots(gate, monkeypatch):
    from backend import org_rule_check as K

    api, model, token = gate
    monkeypatch.setattr(A, "CONCURRENCY", 1)
    store = api.app.state.store
    assert A.calls_for(store).slots.acquire(blocking=False)
    assert K.calls_for(store).slots.acquire(blocking=False)
    K.calls_for(store).slots.release()


def test_a_persons_own_task_for_someone_is_not_gated_but_counts(gate):
    api, model, token = gate
    out = post(api, "tasks", {"owner": "ben", "title": "Read the contract", "body": "By Friday."})
    assert out["owner_id"] == "human:ben" and not model.calls
    with api.app.state.store.read() as c:
        assert A.load(c, "human:ben") == 1


def test_settings_are_a_persons_own_and_the_team_default_is_an_admins(gate):
    api, model, token = gate
    own = get(api, "ask-ingest/settings", token="priya-test")
    assert own["settings"]["mode"] == "on" and own["settings"]["budget"] == 10, "ships as On"
    assert own["modes"] == ["off", "on"]
    assert own["settings"]["criteria"] == A.DEFAULTS["criteria"] and own["may_edit_team"] is False
    body = {"mode": "on", "budget": 8, "chores_budget": 3, "criteria": ["Pricing"], "team": True}
    r = api.put("/api/v2/ask-ingest/settings", headers=headers("priya-test"), json=body)
    assert r.status_code == 403
    r = api.put("/api/v2/ask-ingest/settings", headers=headers("ana-test"), json=body)
    assert r.status_code == 200, r.text
    assert get(api, "ask-ingest/settings", token="priya-test")["settings"]["budget"] == 8
    assert get(api, "ask-ingest/settings", token="ben-test")["settings"]["budget"] == 10, "Ben's own stays"
    r = api.get("/api/v2/ask-ingest/settings", headers=headers(token))
    assert r.status_code == 403
    r = api.put(
        "/api/v2/ask-ingest/settings",
        headers=headers("ben-test"),
        json={"mode": "loud", "budget": 8, "chores_budget": 3, "criteria": []},
    )
    assert r.status_code == 422 and "off or on" in r.text


def test_a_put_of_the_retired_rehearsal_is_saved_as_on(gate):
    api, model, token = gate
    r = api.put(
        "/api/v2/ask-ingest/settings",
        headers=headers("ben-test"),
        json={"mode": "rehearsal", "budget": 12, "chores_budget": 4, "criteria": []},
    )
    assert r.status_code == 200, r.text
    assert r.json()["settings"]["mode"] == "on" and r.json()["settings"]["budget"] == 12
    assert get(api, "ask-ingest/settings", token="ben-test")["settings"]["mode"] == "on"


def test_a_person_goes_back_to_the_team_default(gate):
    api, model, token = gate
    assert get(api, "ask-ingest/settings", token="ben-test")["settings"]["own"] is True
    r = api.delete("/api/v2/ask-ingest/settings", headers=headers("ben-test"))
    assert r.status_code == 200, r.text
    assert r.json()["settings"] == {**get(api, "ask-ingest/settings", token="ben-test")["team"], "own": False}
    assert api.delete("/api/v2/ask-ingest/settings", headers=headers(token)).status_code == 403


# ---- A bot's handoff to a person is gated ----------------------------------------------------------------------


def test_a_bot_handing_its_task_to_a_person_is_refused_atomically(gate):
    api, model, token = gate
    plate(api, 15)
    task = own_task(api, token, "Pick the launch date")
    before = write_state(api)
    r = api.post(
        f"/api/v2/tasks/{task['id']}/owner",
        json={"version": task["version"], "owner": "ben", "why": "Ben picks the date"},
        headers=headers(token),
    )
    assert_refused(api, r, before)
    with api.app.state.store.read() as c:
        assert H.task(c, task["id"])["version"] == task["version"]


def test_refusals_preserve_all_domain_rows_on_handoff(gate):
    api, model, token = gate
    model.kind = "own_work"
    task = own_task(api, token)
    before = write_state(api)
    r = api.post(
        f"/api/v2/tasks/{task['id']}/owner",
        json={"version": task["version"], "owner": "ben", "why": "Ben decides"},
        headers=headers(token),
    )
    assert_refused(api, r, before)
    [item], [call] = items(api), calls(api)
    assert item["call_id"] == call["id"] and item["outcome"] == A.SENT_BACK


@pytest.mark.parametrize(
    "actor,role,via,expected",
    [
        ("bot:ops", "bot", "botops", True),
        ("bot:ops", "bot", "assistant", False),
        ("human:ben", "human", "", False),
        ("human:ben", "human", "botops", False),
        ("human:ben", "human", "assistant", False),
        ("bot:assistant", "bot", "", False),
        ("bot:assistant", "bot", "botops", False),
    ],
)
def test_gate_preserves_person_and_assistant_exclusions(actor, role, via, expected):
    from backend.auth import Identity

    assert A.gated(Identity(actor, role, via=via), "assistant") is expected


def test_a_call_with_neither_a_row_nor_a_reason_is_shown_as_unexplained(gate):
    api, model, token = gate
    with api.app.state.store.transaction() as c:
        H.event(c, H.TICO_ACTOR, "judge.call", "person-ask-ingest@2", {"label": "person-ask-ingest@2", "mode": "on"})
    row = next(r for r in get(api, "decisions/readout")["sets"] if r["set"] == A.QUESTION_SET)
    assert row["reconcile"]["unexplained"] == 1 and row["reconcile"]["calls"] == 1


def test_the_plate_is_the_persons_needs_you_as_the_engine_reads_it(company):
    """load, on_plate and open_items read waiting_on.needs: a task the person owns and a ❓ that names them each
    count, a snoozed task does not, and a bot is offered only what it may read."""
    with company.transaction() as c:
        mine = H.task_create(c, "bot:ops", "Pick the launch venue", "Two options.", "human:ben", lint=False)["id"]
        asked = H.task_create(c, "human:ana", "Draft the launch note", "For Monday.", "bot:ops", lint=False)["id"]
        question_marks.ask(c, "bot:ops", asked, "human:ben", "Monday or Friday?", checked=False)
        later = H.task_create(c, "bot:ops", "Plan the offsite", "Next quarter.", "human:ben", lint=False)["id"]
        H.task_snooze(c, "human:ben", later, "Next quarter", None)
        assert A.load(c, "human:ben") == 2
        assert A.on_plate(c, "human:ben", mine) and A.on_plate(c, "human:ben", asked)
        assert not A.on_plate(c, "human:ben", later)
        offered = {task_id for task_id, _title in A.open_items(c, "human:ben", "bot:ops").values()}
        assert offered == {mine, asked}
