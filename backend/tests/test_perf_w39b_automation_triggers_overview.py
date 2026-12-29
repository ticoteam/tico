"""Wave 39B: an event nobody listens for costs one read of the automations and makes no facts; one with listeners starts
only their trigger types' runs. Ending a hold reads no tags of its task, and the overview answers from one snapshot."""

import json
import logging
import sqlite3
import sys

import pytest

from backend import automation_overview as AO
from backend import automations as AU
from backend.store import H
from backend.tests.helpers.api import get
from backend.tests.helpers.automation_api import NOTE_STEP

ANA, OPS = "human:ana", "bot:ops"
EVERY_TASK_EVENT = {"type": "event", "name": "task.*"}
OPS_RECEIVES = {"type": "task_received", "to": OPS}


@pytest.fixture
def c(company):
    with company.transaction() as conn:
        yield conn


def made(c, trigger, **extra):
    aid = "auto_" + H.new_id()
    flow = {"name": "Watch", "owner": "person:ana", "trigger": trigger, "steps": [NOTE_STEP], **extra}
    AU._save(c, ANA, aid, AU.F.check(flow), None)
    return aid


def nobody_listens(c):
    """One automation of every kind that hears no event: off, deleted, on another trigger, and a read-only mirror."""
    for trigger in (EVERY_TASK_EVENT, OPS_RECEIVES):
        made(c, trigger, enabled=False)
        c.execute("UPDATE automations SET deleted_at=? WHERE id=?", (H.now(), made(c, trigger)))
    made(c, {"type": "schedule", "cron": "0 9 * * *", "tz": "UTC"})
    made(c, {"type": "event", "name": "*"}, builtin=True, readonly=True, steps=[])


def filed(c):
    return H.task_create(c, ANA, "Renew the domain", "Before Friday, please.", OPS, lint=False, labels=["launch"])


def heard(c, type_, subject, data):
    """The statements `on_event` runs for one event."""
    seen = []
    c.set_trace_callback(seen.append)
    try:
        assert AU.on_event(c, type_, subject, data, ANA) is None
    finally:
        c.set_trace_callback(None)
    return seen


def reads(seen, table):
    return [sql for sql in seen if f"FROM {table} " in sql]


def runs(c, aid):
    """(trigger_ref, payload) of each run the automation has."""
    found = c.execute("SELECT trigger_ref, saved_state FROM automation_runs WHERE automation_id=?", (aid,)).fetchall()
    return [(r["trigger_ref"], json.loads(r["saved_state"])["payload"]) for r in found]


class Facts:
    """The lazy `data` of an event, counting how often it is asked for."""

    def __init__(self, **facts):
        self.facts, self.asked = facts, 0

    def __call__(self):
        self.asked += 1
        return self.facts


@pytest.mark.parametrize("type_", ["task.created", "task.assigned", "message.created"])
def test_an_event_nobody_listens_for_makes_no_facts_and_reads_the_automations_once(c, type_):
    nobody_listens(c)
    tid, facts = filed(c)["id"], Facts(owner_id=OPS)
    seen = heard(c, type_, tid, facts)
    assert facts.asked == 0
    assert len(seen) == len(reads(seen, "automations")) == 1
    assert c.execute("SELECT count(*) FROM automation_runs").fetchone()[0] == 0


def test_an_event_automation_alone_is_queued_without_reading_the_task_received(c, monkeypatch):
    nobody_listens(c)
    aid, tid = made(c, EVERY_TASK_EVENT), filed(c)["id"]
    c.execute("DELETE FROM automation_runs")  # filing it was heard too
    received = []
    monkeypatch.setattr(AU, "_received_task", lambda *a: received.append(a))
    facts = Facts(owner_id=OPS, title="Renew the domain")
    seen = heard(c, "task.created", tid, facts)
    event = {"name": "task.created", "subject": tid, "actor": ANA, "data": facts.facts}
    assert runs(c, aid) == [(f"task.created:{tid}", {"event": event})]
    assert facts.asked == 1 and received == []
    assert reads(seen, "tasks") == reads(seen, "task_tags") == reads(seen, "messages") == []


@pytest.mark.parametrize("type_", ["task.created", "task.assigned"])
def test_a_task_received_automation_alone_hears_the_whole_task_without_its_tags(c, type_):
    nobody_listens(c)
    aid, other = made(c, OPS_RECEIVES), made(c, {"type": "task_received", "to": "bot:cpo"})
    task = filed(c)
    c.execute("DELETE FROM automation_runs")
    facts = Facts(owner_id=OPS)
    seen = heard(c, type_, task["id"], facts)
    received = {
        "id": task["id"],
        "title": "Renew the domain",
        "status": "open",
        "requester": ANA,
        "pipeline_id": "general",
        "stage_id": "general-todo",
        "body": "Before Friday, please.",
        "owner": OPS,
    }
    assert runs(c, aid) == [(f"task:{task['id']}:{type_}", {"task": received, "event": {"name": type_}})]
    assert runs(c, other) == [] and facts.asked == 1
    assert reads(seen, "task_tags") == []
    c.execute("DELETE FROM automation_runs")
    heard(c, type_, task["id"], Facts(owner_id=None))  # nobody has it yet
    c.execute("UPDATE tasks SET private=1 WHERE id=?", (task["id"],))
    heard(c, type_, task["id"], Facts(owner_id=OPS))  # a private task reaches no task_received automation
    commented = Facts(owner_id=OPS)
    heard(c, "task.commented", task["id"], commented)  # no event automation, and a comment hands no task over
    assert runs(c, aid) == [] and commented.asked == 0


def test_an_event_and_a_task_received_automation_both_hear_one_task(c):
    event, received = made(c, EVERY_TASK_EVENT), made(c, OPS_RECEIVES)
    tid, facts = filed(c)["id"], Facts(owner_id=OPS)
    c.execute("DELETE FROM automation_runs")
    heard(c, "task.created", tid, facts)
    assert [ref for ref, _ in runs(c, event)] == [f"task.created:{tid}"]
    assert [ref for ref, _ in runs(c, received)] == [f"task:{tid}:task.created"]
    assert facts.asked == 1


def test_automations_that_cannot_be_read_never_raise_into_the_write(caplog):
    bare, facts = sqlite3.connect(":memory:"), Facts()
    with caplog.at_level(logging.WARNING):
        assert AU.on_event(bare, "task.created", "task_1", facts, ANA) is None
    bare.close()
    assert "automations listening for task.created were not read" in caplog.text and facts.asked == 0


@pytest.mark.parametrize("how, status, action", [("release", "queued", "released"), ("drop", "skipped", "dropped")])
@pytest.mark.parametrize("still_open", [True, False])
def test_a_hold_ends_without_reading_the_tags_of_its_task(c, monkeypatch, how, status, action, still_open):
    aid, tid = made(c, {"type": "event", "name": "custom.nightly"}), filed(c)["id"]
    row = dict(c.execute("SELECT * FROM automations WHERE id=?", (aid,)).fetchone())
    rid = AU.queue(c, row, {}, "test")
    AU._hold(c, row, "flood")
    c.execute(f"UPDATE holds SET upkeep_task_id=? WHERE {AU.OPEN_HOLD}", (tid, aid))
    if not still_open:
        H.task_close(c, ANA, tid, "Done by hand.")
    askers, original = [], H.hydrate_task_tags

    def hydrate(conn, rows):
        frame = sys._getframe(1)
        while frame.f_code.co_name == "task":  # H.task itself: who called it is what the test names
            frame = frame.f_back
        askers.append(frame.f_code.co_name)
        return original(conn, rows)

    monkeypatch.setattr(H, "hydrate_task_tags", hydrate)
    assert AU._unhold(c, aid, ANA, how) == 1
    assert "_unhold" not in askers
    assert bool(askers) == still_open  # only closing the open task reads its tags
    assert AU._hold_row(c, aid) is None and H.task(c, tid)["status"] != "open"
    assert c.execute("SELECT status FROM automation_runs WHERE id=?", (rid,)).fetchone()[0] == status
    said = c.execute("SELECT count(*) FROM events WHERE action=? AND target=?", ("automation.hold_" + action, aid))
    assert said.fetchone()[0] == 1
    assert AU._unhold(c, aid, ANA, how) is None


def test_the_overview_answers_from_the_snapshot_it_chose_its_automations_in(api, monkeypatch):
    """A run written after the page's automations were read is in the next answer, never half in this one."""
    store = api.app.state.store

    def ran(c, aid, status, cost):
        rid = "run_" + H.new_id()
        c.execute(
            "INSERT INTO automation_runs(id,automation_id,version,trigger_ref,started_at,finished_at,status,cost,"
            "saved_state) VALUES(?,?,1,'',?,?,?,?,'{}')",
            (rid, aid, H.now(), H.now(), status, cost),
        )
        return rid

    with store.transaction() as c:
        aid = made(c, {"type": "schedule", "cron": "0 9 * * *", "tz": "UTC"})
        first = ran(c, aid, "ok", 0.5)
    visible, late = AO.visible, []

    def visible_then_written(*args, **kwargs):
        rows = visible(*args, **kwargs)
        with store.transaction() as c:
            late.append(ran(c, aid, "failed", 0.25))
        return rows

    with monkeypatch.context() as during:
        during.setattr(AO, "visible", visible_then_written)
        listed = get(api, f"automations/runs?range=1h&ids={aid}")
        counted = get(api, "automations/stats?range=1h")
    assert [(r["id"], r["status"], r["automation_name"]) for r in listed["runs"]] == [(first, "ok", "Watch")]
    # The list's late run is there before the count begins; the count's own is not.
    mine = {s["id"]: s for s in counted["automations"]}[aid]
    assert (mine["runs"], mine["failed"], mine["cost"]) == (2, 1, 0.75)
    after = get(api, f"automations/runs?range=1h&ids={aid}")
    assert {r["id"] for r in after["runs"]} == {first, *late} and len(late) == 2
    mine = {s["id"]: s for s in get(api, "automations/stats?range=1h")["automations"]}[aid]
    assert (mine["runs"], mine["failed"], mine["cost"]) == (3, 2, 1.0)
