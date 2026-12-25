"""A task comment holds the single write lock, so it asks for what it needs once: the task without its tags, and whom its
words @mention once for the rule check and for the bot it wakes. The names an @mention can match are read without the
columns no name comes from, and a bot's finished turn throws none of them away."""

import dataclasses
import sys

import pytest

from backend import chat_goals, task_comments_routes, task_reads, threads
from backend.auth import Identity
from backend.store import H, Problem
from backend.tests.helpers.api import assign, claim, headers, post, runner
from backend.tests.helpers.org_rule_check import color_rule, ruled  # noqa: F401 - a fixture

OPS, CPO, ANA = "bot:ops", "bot:cpo", "human:ana"


def asked(monkeypatch, owner, name):
    """[(route function, keyword arguments)] for each call of `owner.name` made from task_comments_routes.py itself."""
    calls, original = [], getattr(owner, name)

    def spy(*args, **kwargs):
        caller = sys._getframe(1).f_code
        if caller.co_filename == task_comments_routes.__file__:
            calls.append((caller.co_name, kwargs))
        return original(*args, **kwargs)

    monkeypatch.setattr(owner, name, spy)
    return calls


def in_write(calls):
    """How many of these calls the write itself made, not the check before it."""
    return [name for name, _ in calls].count("_comment_write")


def task_of(api, owner):
    with api.app.state.store.transaction() as c:
        return H.task_create(c, ANA, "Plan the launch", "For the team.", owner, lint=False)["id"]


def reached(api, sent):
    with api.app.state.store.read() as c:
        found = c.execute("SELECT recipient FROM message_deliveries WHERE message_id=?", (sent["comment"]["id"],))
        return {r[0] for r in found}


def goal_task(api):
    """(a task ops owns, the computer ops runs on), whose harness keeps goals."""
    machine = runner(api)
    assign(api, machine, "ops")
    post(
        api,
        "runners/heartbeat",
        {
            "version": "test",
            "platform": "test",
            "capabilities": ["task_lanes_v2", "session_roots_v1", "task_goals_v1"],
            "readiness": {"schema_version": 1, "bots": {"ops": {"ready": True, "runtime": "codex", "goals": True}}},
        },
        machine["token"],
    )
    task = post(api, "tasks", {"owner": "ops", "title": "Plan the launch", "body": "For the team."})
    return task["id"], machine


@pytest.mark.parametrize(
    "text,to",
    [("@cpo please check the dates.", CPO), ("Please check the dates.", OPS)],
)
def test_an_unchecked_comment_reads_its_task_and_mentions_once(api, monkeypatch, text, to):
    tid = task_of(api, OPS)
    mentions = asked(monkeypatch, threads, "mentions")
    recipients = asked(monkeypatch, task_comments_routes, "_recipients")
    tasks = asked(monkeypatch, api.app.state.deps.auth, "task")
    rights = asked(monkeypatch, task_reads, "comment_rights")
    sent = post(api, f"tasks/{tid}/comments", {"text": text, "needs_action": True})
    assert [name for name, _ in mentions] == ["_comment_write"]
    assert recipients == [] and rights == []  # no rule is in force for a person's comment: no audience to work out
    assert tasks == [("_comment_write", {"tags": False})]
    # The @mention is who it is for; with none, needs_action is the owner's.
    assert reached(api, sent) == {to} and sent["woke"] is True and sent["sent_as"]["delivery"] == "steer"


@pytest.mark.parametrize(
    "text,to",
    [("@ana are the dates final?", ANA), ("The dates are final.", CPO)],
)
def test_a_checked_comment_reads_its_mentions_once_for_the_rules_and_the_wake(ruled, monkeypatch, text, to):  # noqa: F811 - the fixture
    api, _ = ruled
    color_rule(api)
    tid = task_of(api, CPO)
    services, audiences = api.app.state.task_comments_routes_services, []

    def audience(c, who, row, words, *also):
        audiences.append(also)
        return services.rule_comment_audience(c, who, row, words, *also)

    api.app.state.task_comments_routes_services = dataclasses.replace(services, rule_comment_audience=audience)
    mentions = asked(monkeypatch, threads, "mentions")
    recipients = asked(monkeypatch, task_comments_routes, "_recipients")
    tasks = asked(monkeypatch, api.app.state.deps.auth, "task")
    sent = post(api, f"tasks/{tid}/comments", {"text": text, "needs_action": True}, token="ops-test")
    assert in_write(recipients) == 1 and in_write(mentions) == 1
    assert {name for name, _ in mentions} == {"_comment_write", "_recipients"}  # the check before it reads its own
    assert all(kwargs == {"tags": False} for _, kwargs in tasks) and in_write(tasks) == 1
    # The write counts whom the check counted, and the comment goes to them.
    assert len(audiences) >= 2 and set(audiences) == {(to,)}
    assert reached(api, sent) == {to}


def test_a_goal_asks_once_who_may_direct_the_task(api, monkeypatch):
    tid, _ = goal_task(api)
    directs = asked(monkeypatch, chat_goals, "may_direct")
    mentions = asked(monkeypatch, threads, "mentions")
    body = {"text": "Finish the billing work.", "delivery": "goal"}
    refused = api.post(f"/api/v2/tasks/{tid}/comments", json=body, headers=headers("cara-test"))
    assert refused.status_code == 403 and "set its goal" in refused.text, refused.text
    assert in_write(directs) == 1
    done = post(api, f"tasks/{tid}/comments", body)
    assert done["goal"]["objective"] == body["text"] and "sent_as" not in done
    assert in_write(directs) == 2 and mentions == []


def test_a_bots_turn_reads_only_the_task_it_is_on(api, monkeypatch):
    tid, machine = goal_task(api)
    attempt = claim(api, machine)
    other = task_of(api, OPS)
    auth = api.app.state.deps.auth
    reads = [asked(monkeypatch, H, name) for name in ("task", "task_untagged")]

    def refusal(task, attempt_id):
        with api.app.state.store.read() as c:
            try:
                task_comments_routes._own_turn(auth, c, Identity(OPS, "bot", attempt_id=attempt_id), task)
            except Problem as problem:
                return problem.code, problem.status
        return None

    assert refusal(other, attempt["id"]) is None and refusal(tid, "no-such-attempt") is None
    assert reads == [[], []]
    assert refusal(tid, attempt["id"]) == ("own_turn", 409)
    assert reads == [[], [("_own_turn", {})]]
    # A task that is not there is refused as one, whatever the turn is on.
    assert refusal("no-such-task", "no-such-attempt")[1] == 404
    post(api, f"tasks/{tid}/comments", {"text": "Halfway."}, token=attempt["token"], expected=409)


def named(api, read):
    """`read(c)` in a fresh read snapshot, and the reads of bots and of people it ran."""
    ran = []
    with api.app.state.store.read() as c:
        c.execute("BEGIN")
        c.set_trace_callback(ran.append)  # before the first read: setting it empties the snapshot's cache
        try:
            found = read(c)
        finally:
            c.set_trace_callback(None)
            c.commit()
    return found, [s for s in ran if "FROM bots" in s], [s for s in ran if "FROM humans" in s]


@pytest.fixture
def roster(api):
    """An archived bot, one with no display name, two people who share a first name and one with no name."""
    with api.app.state.store.transaction() as c:
        c.executemany(
            "INSERT INTO bots(id,slug,display_name,state) VALUES(?,?,?,?)",
            [
                ("b-fern", "fern", "Fern Bot", "active"),
                ("b-moss", "moss", None, "paused"),
                ("b-old", "old", "Old", "archived"),
            ],
        )
        c.executemany(
            "INSERT INTO humans(id,name,email) VALUES(?,?,?)",
            [
                ("sam1", "Sam Reed", "sam.reed@acme.example"),
                ("sam2", "sam Hale", "hale@acme.example"),
                ("kim", "Kim Vale", "kv@acme.example"),
                ("nameless", None, None),
            ],
        )
    return api


def test_the_names_read_here_are_the_names_of_every_bot_and_person(roster):
    with roster.app.state.store.read_transaction() as c:
        found = threads.mention_names(c)
        assert found == threads.mention_names(c, bots=H.bots(c), people=H.humans(c))
    names = dict(found)
    assert names["bot:b-fern"] == ["fern", "Fern Bot"] and names["bot:b-moss"] == ["moss"]
    assert "bot:b-old" not in names
    assert names["human:kim"] == ["kim", "kv", "Kim Vale", "Kim"]
    assert names["human:sam1"] == ["sam1", "sam.reed", "Sam Reed"]  # two people are Sam
    assert names["human:nameless"] == ["nameless"]


def test_a_finished_turn_keeps_the_names_and_a_rename_does_not(roster):
    store = roster.app.state.store
    before = named(roster, threads.mention_names)[0]
    clock = "SELECT value FROM row_clock WHERE name='bots'"
    with store.transaction() as c:
        rows = c.execute(clock).fetchone()[0]
        c.execute("UPDATE bots SET last_turn_at=? WHERE id='b-fern'", (H.now(),))
        assert c.execute(clock).fetchone()[0] > rows  # the turn does move the rows that carry its time

    def twice(c):
        first = threads.mention_names(c)
        assert threads.mention_names(c) == first
        return first

    found, bots, people = named(roster, twice)
    assert found == before and bots == []
    assert len(people) == 1 and "teams" not in people[0] and "*" not in people[0]
    with store.transaction() as c:
        c.execute("UPDATE bots SET display_name='Ivy Bot' WHERE id='b-fern'")
        assert dict(threads.mention_names(c))["bot:b-fern"] == ["fern", "Ivy Bot"]  # the write reads its own change
    assert dict(named(roster, threads.mention_names)[0])["bot:b-fern"] == ["fern", "Ivy Bot"]
