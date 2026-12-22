"""Pages, page access, file reviews, a task's own model and a sign-in card read their task without the tags none of them
shows, and a file's verdicts read all their tasks in one query. Every answer stays the same."""

import json
import re
from contextlib import contextmanager

import pytest

from backend import page_access
from backend import reconnects as R
from backend.auth import Identity
from backend.models_tasks import TaskRunModel
from backend.store import H, Problem
from backend.tests.helpers.api import assign, claim, get, post, ready, restrict, runner
from backend.tests.helpers.company import bot
from backend.tests.helpers.task_models import ops_on_sonnet
from backend.tests.helpers.task_privacy_reads import traced

ANA = Identity("human:ana", "owner", "ana@acme.example")
BEN = Identity("human:ben", "human", "ben@acme.example")
CARA = Identity("human:cara", "human", "cara@acme.example")
WHOLE_TASK = re.compile(r"SELECT \* FROM tasks\b")


def tagged_task(c, title, owner="bot:ops", requester=BEN.actor, private=False):
    """A task's id. It carries a tag, so a read of its tags finds one."""
    tid = H.task_create(c, requester, title, "Body", owner, private=private, lint=False)["id"]
    now = H.now()
    c.execute(
        "INSERT INTO tags(id,key,label,created_at,updated_at) VALUES(?,?,?,?,?)", ("tag-" + tid, tid, title, now, now)
    )
    c.execute("INSERT INTO task_tags(task_id,tag_id) VALUES(?,?)", (tid, "tag-" + tid))
    return tid


@contextmanager
def statements(c):
    seen = []
    c.set_trace_callback(seen.append)
    try:
        yield seen
    finally:
        c.set_trace_callback(None)


def tag_reads(*traces):
    """How many reads of task tags each trace holds."""
    assert all(traces), "nothing was traced"
    return [sum("task_tags" in s for s in seen) for seen in traces]


def test_a_run_duplicates_a_page_until_what_it_carries_is_narrower_and_says_why(api):
    store, ops = api.app.state.store, bot(api, "ops")
    machine = runner(api)
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    body = {"name": "team.html", "text": "<p>Team plan</p>", "scope": "bot"}
    fid = post(api, "pages", body, ops)["page"]["file_id"]
    post(api, "tasks", {"owner": "ops", "title": "Open work", "body": "Work"}, "ben-test")
    attempt = claim(api, machine, "ops")
    with store.transaction() as c:
        first, second = tagged_task(c, "First plan"), tagged_task(c, "Second plan", "bot:finance")
        for tid in (first, second):
            note = H.task_comment(c, BEN.actor, tid, "Use these numbers", wake=False)["id"]
            c.execute("INSERT INTO attempt_inputs(attempt_id,message_id) VALUES(?,?)", (attempt["id"], note))

    def duplicate(expected):
        return traced(api, lambda: post(api, f"pages/{fid}/duplicate", {}, attempt["token"], expected=expected))

    copied, open_reads = duplicate(200)
    assert copied["page"]["title"].startswith("Copy of ") and copied["page"]["file_id"] != fid
    with store.transaction() as c:  # every task is open, one on an agent few people read
        restrict(c, "finance", see={"everyone": True}, read={"people": ["ben"]}, write={"everyone": True})
    narrower, narrower_reads = duplicate(403)
    assert narrower["error"]["code"] == "privacy"
    assert "Private run files stay within their provenance" in json.dumps(narrower)
    with store.transaction() as c:
        c.execute("UPDATE tasks SET private=1 WHERE id=?", (second,))
    private, private_reads = duplicate(403)
    assert private["error"]["code"] == "privacy"
    assert "Private task files stay on their task" in json.dumps(private)
    assert tag_reads(open_reads, narrower_reads, private_reads) == [0, 0, 0]


def test_a_page_links_only_to_a_task_its_writer_reads(api):
    ops = bot(api, "ops")
    with api.app.state.store.transaction() as c:
        shown, hidden = tagged_task(c, "Open plan"), tagged_task(c, "Hidden plan", private=True)
    body = {"name": "roadmap.html", "text": "<p>Roadmap</p>", "task": shown, "as": "Spec"}
    page = post(api, "pages", body, ops)["page"]["file_id"]

    def link(token, expected):
        body = {"target": "task:" + hidden, "role": "related"}
        return traced(api, lambda: post(api, f"pages/{page}/links", body, token, expected=expected))

    refused, refused_reads = link("cara-test", 404)
    assert refused["error"]["code"] == "not_found"
    linked, linked_reads = link("ben-test", 200)
    assert {x["target"] for x in linked["page"]["links"]} >= {"task:" + shown, "task:" + hidden}
    assert tag_reads(refused_reads, linked_reads) == [0, 0]


def test_a_tasks_audience_and_participants_are_its_readers(api):
    store, auth, ops = api.app.state.store, api.app.state.auth, bot(api, "ops")
    with store.transaction() as c:
        shown, hidden = tagged_task(c, "Open plan"), tagged_task(c, "Hidden plan", private=True)
        c.execute("UPDATE tasks SET readers=? WHERE id=?", (json.dumps([CARA.actor]), hidden))
        secret = tagged_task(c, "Secret plan", private=True)
    body = {"name": "roadmap.html", "text": "<p>Roadmap</p>", "task": shown}
    page = post(api, "pages", body, ops)["page"]["file_id"]
    for tid in (hidden, secret):
        post(api, f"pages/{page}/links", {"target": "task:" + tid, "role": "related"}, "ben-test")

    readers = {"people": ["ben", "cara"], "teams": [], "bots": ["ops"]}
    with store.read_transaction() as c, statements(c) as audiences:
        assert page_access._task_audience(c, shown) == page_access.EVERYONE_AUDIENCE
        assert page_access._task_audience(c, hidden) == {"everyone": False, **readers}
        assert page_access._task_audience(c, "no-such-task") == page_access.EMPTY_LISTED_AUDIENCE
    with store.read_transaction() as c, statements(c) as participants:
        found = page_access.target_participants(c, auth, CARA, "task:" + hidden)
        assert found == ("task:" + hidden, readers)
        with pytest.raises(Problem) as refused:
            page_access.target_participants(c, auth, CARA, "task:" + secret)
        assert refused.value.status == 404
    with store.read_transaction() as c, statements(c) as references:

        def named(who, tid, fid=page):
            return page_access.target_references_page(c, auth, who, "task:" + tid, fid)

        assert [named(CARA, shown), named(CARA, hidden)] == ["task:" + shown, "task:" + hidden]
        assert named(BEN, secret) == "task:" + secret
        assert named(CARA, secret) is None  # linked, but on a task she cannot read
        assert named(CARA, shown, "no-such-page") is None
    assert tag_reads(audiences, participants, references) == [0, 0, 0]


def test_a_files_verdicts_read_their_tasks_together_and_hide_a_private_ones(api):
    store, ops, cpo = api.app.state.store, bot(api, "ops"), bot(api, "cpo")
    with store.transaction() as c:
        shown = tagged_task(c, "Open review", "bot:cpo")
        hidden = [tagged_task(c, f"Hidden review {n}", "bot:cpo", private=True) for n in range(3)]
    # On the open task: a bot opens another's file only on a task it reads.
    fid = post(api, "files/uploads", {"name": "cut.md", "text": "# Cut", "task": shown}, ops)["file"]["id"]

    def review(tid, verdict):
        return post(api, "file-reviews", {"task": tid, "file": fid, "verdict": verdict}, cpo)

    def verdict(token, by):
        return traced(api, lambda: get(api, f"file-approvals?file={fid}&by={by}", token))

    unreviewed, _ = verdict("ben-test", "any")
    assert (unreviewed["approved"], unreviewed["file"], unreviewed["verdict"]) == (False, fid, None)
    assert review(shown, "changes")["verdict"] == "changes"
    for tid in hidden[:-1]:
        assert review(tid, "approve")["task"] == tid
    given, given_reads = traced(api, lambda: review(hidden[-1], "approve"))
    assert (given["approved"], given["by"], given["task"]) == (True, "bot:cpo", hidden[-1])
    ben, ben_reads = verdict("ben-test", "any")  # he asked for them all: the newest decides
    assert (ben["approved"], ben["verdict"], ben["task"]) == (True, "approve", hidden[-1])
    cara, cara_reads = verdict("cara-test", "any")  # past three private ones, to the one she may read
    assert (cara["approved"], cara["verdict"], cara["task"], cara["by"]) == (False, "changes", shown, "bot:cpo")
    person, person_reads = verdict("ben-test", "human")  # no person has given one
    assert (person["approved"], person["verdict"], person["task"]) == (False, None, None)
    # The file's own check reads the open task; the private ones are read together, however many there are.
    reads = [
        sum(bool(WHOLE_TASK.search(s)) and any(tid in s for tid in hidden) for s in seen)
        for seen in (ben_reads, cara_reads, person_reads)
    ]
    assert (reads, tag_reads(given_reads, ben_reads, cara_reads, person_reads)) == ([1, 1, 1], [0, 0, 0, 0])


def test_a_tasks_own_model_is_set_and_cleared(api):
    ops_on_sonnet(api)
    settings = api.app.state.task_actions_routes_services.settings_admin
    haiku = TaskRunModel(model="claude-haiku-5-5", effort="low", harness="claude")
    with api.app.state.store.transaction() as c:
        tid, own = tagged_task(c, "Tidy the changelog"), tagged_task(c, "Call the vendor", BEN.actor)
        with statements(c) as seen:
            made = settings.set_task_run_model(c, ANA, tid, haiku)
            for task_id, code in ((own, "owner"), ("no-such-task", "not_found")):
                with pytest.raises(Problem) as refused:
                    settings.set_task_run_model(c, ANA, task_id, haiku)
                assert refused.value.code == code
            cleared = settings.set_task_run_model(c, ANA, tid, TaskRunModel(model=None))
    kept = made["run_model"]
    assert (made["task"], kept["model"], kept["reasoning_effort"]) == (tid, "claude-haiku-5-5", "low")
    assert (cleared["task"], cleared["run_model"]) == (tid, None)
    assert tag_reads(seen) == [0]


def test_a_refused_sign_in_cards_its_task_for_whoever_fixes_it(api):
    store = api.app.state.store
    with store.transaction() as c:
        c.execute(
            "INSERT INTO runners(id,label,token_hash,owner_id,created_at) VALUES('r1','Acme Mac','x-r1','ana',?)",
            (H.now(),),
        )
        shown = tagged_task(c, "Send the quote")
        hidden = tagged_task(c, "Price the deal", requester=ANA.actor, private=True)
        with statements(c) as seen:
            cards = [
                R.login_refused(c, store.settings, "ops", "r1", "codex", tid) for tid in (shown, hidden, "no-such-task")
            ]
        standing = c.execute("SELECT task_id,person FROM task_reconnects WHERE fixed_at IS NULL").fetchall()
    assert cards.pop() is None
    fix = {"kind": "login", "runner": "r1", "runtime": "codex", "machine": "Acme Mac", "profile": ""}
    for card, tid in zip(cards, (shown, hidden), strict=True):
        assert (card["task_id"], card["person"], card["owner"]) == (tid, ANA.actor, "bot:ops")
        assert (card["key"], card["service"]) == (R.login_key("r1", "codex"), "login")
        assert card["label"] == "Codex on Acme Mac" and json.loads(card["fix"]) == fix
    assert {tuple(row) for row in standing} == {(shown, ANA.actor), (hidden, ANA.actor)}
    assert tag_reads(seen) == [0]
