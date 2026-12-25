"""What each write asks under the write lock: an event no automation matches reads no task, a wake is judged news once,
and none of these checks reads a task's tags. Who hears, what the filer is told and which wake waits stay the same."""

import sys
from pathlib import Path

import pytest

from backend import automations, private_readers, webhooks
from backend import wake_rules as W
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers.automation_api import NOTE_STEP
from backend.tests.helpers.wake_rules import as_cause

ANA = "human:ana"
BUILDER, HELPER, MANAGER = "bot:builder", "bot:helper", "bot:manager"
OURS = ("hubdb_audit.py", "private_readers.py", "wake_rules.py")


@pytest.fixture
def c(company, monkeypatch):
    monkeypatch.setitem(webhooks._state, "auth", None)  # the task's own rule decides who reads it, not a sign-in
    with company.transaction() as conn:
        for slug in ("builder", "helper", "manager"):
            X.bot(conn, slug)
        conn.execute("UPDATE bot_config SET reports_to='manager' WHERE bot='builder'")
        yield conn


@pytest.fixture
def reads(c, monkeypatch):
    """(function, read) for each task the three changed files ask for: `task` brings its tags, `task_untagged` none.
    Asking counts even when the transaction's read cache holds the answer."""
    seen = []

    def spy(name):
        original = getattr(H, name)

        def read(conn, task_id):
            frame = sys._getframe(1)
            if Path(frame.f_code.co_filename).name in OURS:
                seen.append((frame.f_code.co_name, name))
            return original(conn, task_id)

        monkeypatch.setattr(H, name, read)

    spy("task")
    spy("task_untagged")
    return seen


def statements(c, call):
    """What `call` answers, and the statements it ran that read a task or its tags."""
    seen = []
    c.set_trace_callback(seen.append)
    try:
        answer = call()
    finally:
        c.set_trace_callback(None)
    return answer, [s for s in seen if "FROM tasks" in s or "task_tags" in s]


def filed(c, title="Write the launch note", **more):
    return H.task_create(c, ANA, title, "What to do.", BUILDER, lint=False, **{"labels": ["launch"], **more})


def automation(c, key, owner, event):
    trigger = {"type": "event", "name": event}
    automations.ensure_builtins(
        c, [{"key": key, "name": key, "owner": owner, "trigger": trigger, "steps": [NOTE_STEP]}]
    )


def heard(c, event, subject):
    """The automations a hook on `subject` queued a run of."""
    c.execute("DELETE FROM automation_runs")
    H.hook(c, event, subject, lambda: {"id": subject}, ANA)
    return {r[0].removeprefix("auto_builtin_") for r in c.execute("SELECT automation_id FROM automation_runs")}


# ---------------------------------------------------------------------------------------------- the event hook
def test_an_event_no_automation_matches_reads_no_task(c, reads):
    tid = filed(c, private=True)["id"]
    automation(c, "other", BUILDER, "task.assigned")  # on, but for another event
    reads.clear()
    _, ran = statements(c, lambda: H.hook(c, "task.commented", tid, lambda: {"id": tid}, ANA))
    assert (reads, ran) == ([], [])


def test_an_automation_hears_of_a_private_task_only_when_its_owner_reads_it(c, reads):
    private, company = filed(c, private=True)["id"], filed(c, "Price the launch")["id"]
    owners = {"reader": BUILDER, "asker": "person:ana", "stranger": HELPER, "outsider": "person:cara"}
    for key, owner in owners.items():
        automation(c, key, owner, "task.commented")
    reads.clear()
    assert heard(c, "task.commented", private) == {"reader", "asker"}
    assert reads == [("private", "task_untagged")] + [("_automation_hears", "task_untagged")] * 4
    reads.clear()
    assert heard(c, "task.commented", company) == set(owners)
    assert reads == [("private", "task_untagged")]  # once, however many automations match
    assert heard(c, "task.commented", "rec-1") == set(owners)  # a subject that is no task is nobody's secret
    reads.clear()
    for owner, private_too in ((BUILDER, True), (HELPER, False), ("group:launch", False), ("", False)):
        assert H._automation_hears(c, owner, private) is private_too, owner
        assert H._automation_hears(c, owner, company) is H._automation_hears(c, owner, "rec-1") is True, owner
    assert {name for _, name in reads} == {"task_untagged"}


def test_an_events_facts_are_the_tasks_columns_without_its_tags(c, reads):
    tid = filed(c)["id"]
    reads.clear()
    facts, ran = statements(c, lambda: H._task_facts(c, tid, ANA, comment_id="c1"))
    assert facts == {
        "id": tid,
        "title": "Write the launch note",
        "status": "open",
        "pipeline": "general",
        "stage": "general-todo",
        "owner_id": BUILDER,
        "requester_id": ANA,
        "actor": ANA,
        "comment_id": "c1",
    }
    assert reads == [("_task_facts", "task_untagged")] and not [s for s in ran if "task_tags" in s]
    assert H._task_facts(c, "gone", ANA)["title"] is None


# ---------------------------------------------------------------------------------------------- who reads it, told
def test_only_a_private_pipeline_task_tells_its_filer_who_else_reads_it(c, reads):
    X.pipeline(c, "launch", "Launch", ({"name": "Check", "owner": HELPER, "requirements": [{"kind": "owner_done"}]},))
    company, private = filed(c, pipeline="launch"), filed(c, "Price it", pipeline="launch", private=True)
    line = private_readers.readers(c, "launch", [ANA])["line"]
    assert "helper" in line and private["private_readers"] == line and not company.get("private_readers")
    reads.clear()
    for task, said in ((company, None), (private, line)):
        told, ran = statements(c, lambda tid=task["id"]: private_readers.told(c, tid, ANA, []))
        assert told == said and not [s for s in ran if "task_tags" in s]
    assert reads == [("told", "task_untagged")] * 2


# ---------------------------------------------------------------------------------------------- the wake gate
@pytest.fixture
def judged(monkeypatch):
    """Each time a wake is judged news or not."""
    seen, original = [], W._news
    monkeypatch.setattr(W, "_news", lambda *args: seen.append(args) or original(*args))
    return seen


def park(c, task_id):
    c.execute(
        "INSERT INTO task_links(id,task_id,kind,url,state,created_at,detail) VALUES(?,?,'pr',?,'open',?,?)",
        (H.new_id(), task_id, "https://github.com/acme/app/pull/7", H.now(), '{"wake_once": {"by": "bot:builder"}}'),
    )


def gate(c, task_id, cause=HELPER, **refs):
    refs = {"task": task_id, "trigger": "status_or_relation", **refs}
    with as_cause(cause):
        return W.gate(c, H.TICO_ACTOR, BUILDER, "notice", refs, "Step moved", None)


def test_news_is_judged_once_and_reads_the_task_only_when_it_decides(c, reads, judged):
    waiting, free = filed(c)["id"], filed(c, "Price the launch")["id"]
    park(c, waiting)
    for task_id, cause, rule, read in (
        (waiting, HELPER, "parked", [("gate", "task_untagged")]),
        (free, HELPER, None, [("gate", "task_untagged")]),
        (waiting, BUILDER, "own_write", []),
        (free, BUILDER, "own_write", []),
        (None, HELPER, None, []),
        (waiting, ANA, None, []),  # a person's act always wakes: not news
    ):
        reads.clear()
        judged.clear()
        found, ran = statements(c, lambda t=task_id, by=cause: gate(c, t, by))
        assert (found, reads, len(judged)) == (rule, read, 1), (task_id, cause)
        assert not [s for s in ran if "task_tags" in s]


def test_a_wake_that_is_not_news_reads_its_task_only_for_a_stall_check(c, reads, judged):
    tid = filed(c)["id"]
    c.execute("UPDATE tasks SET checkpoint_by_id=? WHERE id=?", (BUILDER, tid))
    c.execute("UPDATE tasks SET checkpoint_state=? WHERE id=?", (W.state_of(c, {"id": tid}), tid))
    c.execute("UPDATE jobs SET state='completed'")
    reads.clear()
    judged.clear()
    assert gate(c, tid, wake="watcher") is None and gate(c, tid, trigger="schedule", wake="stalled") is None
    assert (reads, len(judged)) == ([], 2)
    check = {"trigger": "stall_check", "wake": "stalled"}
    found, ran = statements(c, lambda: gate(c, tid, **check))
    assert found == "same_state" and not [s for s in ran if "task_tags" in s]
    assert reads == [("gate", "task_untagged"), ("state_of", "task_untagged")] and len(judged) == 3
    H.task_comment(c, ANA, tid, "It ships Monday.")
    assert gate(c, tid, **check) is None  # something moved since the checkpoint: the check runs


def test_a_wake_the_gate_cannot_read_still_wakes(c, monkeypatch):
    tid = filed(c)["id"]
    park(c, tid)
    assert gate(c, tid) == "parked"
    monkeypatch.setattr(H, "task_untagged", lambda conn, task_id: 1 / 0)
    assert gate(c, tid) is None


def test_a_managers_comment_always_wakes_without_reading_tags(c, reads):
    refs = {"task": filed(c)["id"], "comment": True}
    reads.clear()
    for actor, key in ((MANAGER, "manager"), (HELPER, None)):
        found, ran = statements(c, lambda by=actor: W.always_wakes(c, by, BUILDER, "say", refs, "See this", by))
        assert found == key and not [s for s in ran if "task_tags" in s], actor
    assert reads == [("always_wakes", "task_untagged")] * 2


def test_a_held_wake_names_its_task_in_the_note_and_a_silent_one_reads_none(c, reads):
    task = filed(c)
    park(c, task["id"])
    with as_cause(HELPER):
        msg = H._wake(c, task, BUILDER, "Step moved")
    where = f"on task Write the launch note ({task['id']})"
    for rule, why, read in (
        ("same_state", None, []),
        ("ignored", None, []),
        ("own_write", "your own write caused it", [("hold", "task_untagged")]),
        ("parked", "the task waits on its pull request's checks (wake once)", [("hold", "task_untagged")]),
    ):
        reads.clear()
        kept, ran = statements(c, lambda r=rule: W.hold(c, msg, r))
        assert reads == read and not [s for s in ran if "task_tags" in s], rule
        logged = c.execute("SELECT detail FROM events WHERE action=? ORDER BY rowid DESC", (W.SKIPPED,)).fetchone()[0]
        detail = H._json(logged, {})
        assert (detail["rule"], detail["task"]) == (rule, task["id"])
        if why:
            assert (
                detail["note"] == kept["id"] and f"From Tico {where}, held for this run because {why}" in kept["body"]
            )
        else:
            assert detail["note"] is None and kept["action"] == W.SKIPPED
