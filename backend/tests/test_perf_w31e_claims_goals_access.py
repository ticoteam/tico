"""A turn that waits to start is judged by the message its attempt row already names, its goal is read from that
message's conversation alone, and the checks on who reads or reaches a task, the live stream, routing under a parent and
a person's recent bots read the task without its tags. What each answers stays as it is."""

from contextlib import contextmanager

import pytest

from backend import auth as A
from backend import events, execution, routing, views
from backend import models as M
from backend.auth import Identity
from backend.store import H, Problem
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import claim, get, post, unrelated_task_managers
from backend.tests.helpers.chat_goals import action, setup
from backend.tests.helpers.task_lanes import new_task, task_bot
from backend.tests.helpers.task_privacy_reads import traced
from backend.tests.helpers.task_readers import task as private_task

JOB_MESSAGE = "SELECT message_id FROM jobs WHERE id="
ANA = Identity("human:ana", "owner", "ana@acme.example")
BEN = Identity("human:ben", "human", "ben@acme.example")
CARA = Identity("human:cara", "human", "cara@acme.example")
OPS, CPO = "bot:ops", "bot:cpo"
BUILDER, REVIEWER, MANAGER, RULES = "bot:builder", "bot:reviewer", "bot:manager", "bot:rules"


@contextmanager
def statements(c):
    """What `c` runs. Setting a trace starts the read cache again, so nothing read before it answers inside it."""
    seen = []
    c.set_trace_callback(seen.append)
    try:
        yield seen
    finally:
        c.set_trace_callback(None)


def ran(seen, start):
    return [s for s in seen if s.strip().startswith(start)]


@contextmanager
def tagless(c):
    """The block reads something, and no task's tags."""
    with statements(c) as seen:
        yield
    assert seen and not [s for s in seen if "task_tags" in s], seen


@pytest.fixture
def store(api):
    return api.app.state.store


@pytest.fixture
def tasks(store):
    """An open task of Ben's, and one of Cara's that only Cara reads."""
    with store.transaction() as c:
        return {
            "open": H.task_create(c, BEN.actor, "Launch copy", "Body", BEN.actor, lint=False),
            "private": H.task_create(c, CARA.actor, "Salary bands", "Body", CARA.actor, private=True, lint=False),
        }


@pytest.fixture
def staged(company):
    """A connection, and the id of a private task Builder reads only by holding its stage; Ben is its one reader."""
    with company.transaction() as c:
        for actor in (BUILDER, REVIEWER, MANAGER, RULES):
            X.bot(c, H.actor_id(actor))
        done = [{"kind": "owner_done"}]
        X.pipeline(
            c, "eng", "Engineering", ({"name": "Build", "owner": BUILDER, "requirements": done},), manager=MANAGER
        )
        row = H.task_create(
            c, RULES, "Contract", "Body", RULES, lint=False, pipeline="eng", private=True, readers=[BEN.actor]
        )
        yield c, row["id"]


def test_a_waiting_turn_is_judged_by_the_message_its_row_names(api, store):
    machine = task_bot(api, lanes=True)
    task, attempt = new_task(api, "Check the export"), claim(api, machine)
    who = Identity("runner:" + machine["runner_id"], "runner", runner_id=machine["runner_id"])

    def judged():
        """(finished, held), the same from the attempt's row as `Execution.attempt` gives it and as it is stored."""
        answers = []
        for joined in (True, False):
            with store.read_transaction() as c:
                row = api.app.state.execution.attempt(c, who, attempt["id"], reading=True)
                assert row["state"] == "leased" and row["job_message_id"] == attempt["message"]["id"]
                if not joined:
                    row = c.execute("SELECT * FROM attempts WHERE id=?", (attempt["id"],)).fetchone()
                with statements(c) as seen:
                    answers.append((execution.finished_before_start(c, row), execution.held_before_start(c, row)))
                assert len(ran(seen, JOB_MESSAGE)) == (0 if joined else 1), seen
        assert answers[0] == answers[1]
        return answers[0]

    assert judged() == (False, False)
    post(api, f"tasks/{task['id']}/snooze", {"until": "2099-01-01", "why": "Later"})
    assert judged() == (False, True)
    post(api, f"tasks/{task['id']}/move", {"to": "closed", "why": "Not needed"})
    assert judged() == (True, True)
    with store.transaction() as c:  # a person's own words are answered, whatever became of the task
        c.execute("UPDATE messages SET sender_id=? WHERE id=?", (ANA.actor, attempt["message"]["id"]))
    assert judged() == (False, False)
    with store.read_transaction() as c:
        gone = {"id": "gone", "job_id": "gone", "state": "leased"}
        assert (execution.finished_before_start(c, gone), execution.held_before_start(c, gone)) == (False, False)


def test_an_attempts_goal_is_read_from_its_messages_conversation_alone(api, store, monkeypatch):
    machine, _ = setup(api)
    post(api, "chat/ops", {"text": "Please summarize the current work."})
    attempt = claim(api, machine)
    whole = api.app.state.execution.attempt

    def marked(c, *args, **kwargs):
        row = whole(c, *args, **kwargs)
        c.execute("SELECT 'the attempt is read'").fetchone()
        return row

    monkeypatch.setattr(api.app.state.execution, "attempt", marked)

    def goal():
        answer, seen = traced(api, lambda: get(api, f"attempts/{attempt['id']}/goal", machine["token"]))
        after = seen[seen.index("SELECT 'the attempt is read'") + 1 :]
        assert len(ran(after, "SELECT conversation_id FROM messages WHERE id=")) == 1, after
        assert not ran(seen, JOB_MESSAGE) and not ran(after, "SELECT * FROM messages"), seen
        return answer["goal"]

    assert goal() is None
    with store.read() as c:
        room = c.execute("SELECT conversation_id FROM messages WHERE id=?", (attempt["message"]["id"],)).fetchone()[0]
    pinned = action(api, room, objective="Check the attempt's goal")["goal"]
    assert goal() == pinned and pinned["status"] == "active"


def test_who_reads_a_task_is_decided_without_its_tags(store, tasks):
    secret, open_ = tasks["private"]["id"], tasks["open"]["id"]
    with store.read_transaction() as c, tagless(c):
        partial = {"id": secret, "private": 1}  # no parties on it: the whole row is read
        assert H.task_private_readable(c, CARA.actor, partial) is True
        assert H.task_private_readable(c, BEN.actor, partial) is False
        assert H.task_private_readable(c, CARA.actor, {**partial, "id": "gone"}) is False
    with store.read() as c, tagless(c):
        # No transaction is open, so the row given is read again under the check's own savepoint.
        assert A.actor_reads_task(c, CARA.actor, {"id": secret}) is True
        assert A.actor_reads_task(c, BEN.actor, {"id": secret}) is False
        assert A.actor_reads_task(c, BEN.actor, {"id": open_}) is True
        assert A.actor_reads_task(c, BEN.actor, {"id": "gone"}) is False
        assert not c.in_transaction


def test_a_stages_hold_and_a_reader_list_are_read_without_tags(staged):
    c, tid = staged
    with tagless(c):
        assert H.stage_read_held(c, BUILDER, {"id": tid}) == "Build"
        assert H.stage_read_held(c, REVIEWER, {"id": tid}) is None
        assert H.stage_read_held(c, BUILDER, {"id": "gone"}) is None
    with tagless(c):
        assert H.set_task_readers(c, RULES, tid, add=[REVIEWER]) == [BEN.actor, REVIEWER]
        assert H.set_task_readers(c, RULES, tid, remove=[REVIEWER]) == [BEN.actor]
    with pytest.raises(H.Refused, match="no task gone"):
        H.set_task_readers(c, RULES, "gone", add=[REVIEWER])


def test_routed_work_reads_the_parent_it_is_filed_under_without_tags(staged):
    c, tid = staged
    body = M.TaskCreate(title="Acme cannot sign in")
    with tagless(c):
        work = routing.prepare(c, BEN, body, tid, "", "acme", "1")
        assert (work.requester, work.entity_id, work.urgent) == (BEN.actor, "acme", False)
        # Builder reads the parent by its stage alone, so what it files there is private: routing refuses it.
        with pytest.raises(Problem) as refused:
            routing.prepare(c, Identity(BUILDER, "bot"), body, tid, BUILDER, "acme", "1")
        assert refused.value.detail == routing.PRIVATE_REFUSAL
        assert routing.prepare(c, Identity(BUILDER, "bot"), body, None, BUILDER, "acme", "1").requester == BUILDER


def test_a_bots_private_task_reaches_one_person_without_reading_tags(api, store):
    with store.transaction() as c:
        unrelated_task_managers(c)
    parent = private_task(api, CPO, OPS, "Zip triage")["id"]
    child = private_task(api, OPS, OPS, "Check the zips", parent=parent)["id"]
    with store.transaction() as c, tagless(c):

        def row(tid):
            return H.task_untagged(c, tid)

        def people(tid):
            return [r for r in H.task_readers(row(tid)) if H.is_human(r)]

        assert H.task_reach_refusal(c, OPS, row(child), BEN.actor) is None
        assert H.subtask_flows_up(c, {"id": child}, row(parent)) is True
        H.task_reach(c, OPS, row(parent), CARA.actor)
        assert people(parent) == [CARA.actor]
        above = H.task_reach_refusal(c, OPS, row(child), BEN.actor)
        assert above and above.startswith("A private task above this one has a person on it")
        H.task_reach(c, OPS, row(child), BEN.actor)
        assert people(child) == [BEN.actor]
        assert H.subtask_flows_up(c, {"id": child}, row(parent)) is False  # Ben does not read the parent
        assert H.subtask_flows_up(c, {"id": child}, row(child)) is False  # not its parent


def test_the_live_stream_checks_a_task_without_its_tags(api, store, tasks):
    auth = api.app.state.auth

    def due(tid):
        return {"kind": "due", "ref": "human:ben", "subject_id": "matter:" + tid, "actor": BEN.actor}

    def party(tid):
        return {"conversation_id": None, "topic": "tasks", "subject_id": tid}

    with store.read_transaction() as c, tagless(c):
        ben, cara = (events._Viewer(c, auth, who) for who in (BEN, CARA))
        assert ben._known_there(party(tasks["open"]["id"])) is True
        assert cara._known_there(party(tasks["open"]["id"])) is False
        assert ben._known_there(party("gone")) is False
        shown = {
            (name, title)
            for name, view in (("ben", ben), ("cara", cara))
            for title in tasks
            if events._calendar_shown(view, due(tasks[title]["id"]))
        }
        assert shown == {("ben", "open"), ("cara", "open"), ("cara", "private")}
        assert events._calendar_shown(ben, due("gone")) is False


def test_a_quarantines_review_names_its_task_without_tags(api, store, tasks):
    with store.read() as c:
        api.app.state.auth.sync_access(c)  # as each request does: Ben is an Admin, so he manages the bot

    def named(title):
        context = {"what": "task note", "found": "a GitHub token", "preview": "ghp_[masked]"}
        with store.transaction() as c:
            H.quarantine(c, "ops", "escape: a synthetic refusal", context={**context, "task": tasks[title]["id"]})
        with store.read_transaction() as c, tagless(c):
            review = events.status_line(c, BEN, "ops", auth=api.app.state.auth)["quarantine"]["review"]
        assert review["preview"] == "ghp_[masked]"
        return review["task"]

    assert named("open") == {"id": tasks["open"]["id"], "title": "Launch copy"}
    assert named("private") is None  # he does not read Cara's task


def test_a_recent_bot_says_what_it_works_on_without_the_tasks_tags(api, store, tasks):
    post(api, "chat/ops", {"text": "How is the launch copy?"})

    def working_on(tid):
        with store.transaction() as c:
            c.execute(
                "INSERT OR REPLACE INTO bot_status(bot,state,focus,task_id,changed_at) VALUES('ops','running','',?,?)",
                (tid, H.now()),
            )
        with store.read_transaction() as c, tagless(c):
            bots = views.recent_bots(c, api.app.state.auth, ANA, since="2000-01-01T00:00:00Z", limit=5, needs=[])
        return next(b for b in bots if b["bot"] == "ops")["status"]["working_on"]

    assert working_on(tasks["open"]["id"]) == "Launch copy"
    assert working_on(None) is None
