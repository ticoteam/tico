"""A ChatGPT plan whose sign-in is refused holds the plan, and its task's one turn waits for it (backend/login_holds.py).

Codex looks up the plan's workspace before each model request and tries for about two minutes before it gives up on a 401
there. A run that slow is no fast failure (run_failures.FAST), so only the login's own hold keeps it from starting again
and again: the never-stuck pass used to write the task a new "cut off" wake for each one."""

import pytest

from backend import github, login_holds, task_engine
from backend import never_stuck as NS
from backend.store import H
from backend.tests.helpers.api import claim, post
from backend.tests.helpers.check_models import finish
from backend.tests.helpers.credentials import setup
from backend.tests.helpers.login_holds import at, done
from backend.tests.helpers.model_subscriptions import add, codex_file, company, machine, on, pick

START = "2026-12-20T14:29:00.000000Z"
REFUSED = "workspace routing discovery unauthorized (401) (authentication_error)"
FAILURE = {"kind": "permission_error", "code": "api_error_401", "retryable": None, "capacity": False}
TOOK = 132  # seconds from the start to the failure


class Plan:
    """ops on a ChatGPT plan with one task, and a clock the test moves."""

    def __init__(self, api, monkeypatch, spare=False):
        self.api, self.monkeypatch = api, monkeypatch
        setup(api)
        company(api)
        on(api, "ops", "codex", "gpt-6.2-sol")
        self.go(START)
        self.sid = add(api, "codex_login", codex_file(), name="ChatGPT")["id"]
        self.m = machine(api)
        if spare:
            other = codex_file("acct-2", "s-1", "ben@acme.example")
            self.spare = add(api, "codex_login", other, name="Spare ChatGPT")["id"]
            pick(api, "ops", "codex", person="ana")
        else:
            pick(api, "ops", "codex", self.sid)
        self.task = self.new_task("Cut the release")

    def new_task(self, title):
        return post(self.api, "tasks", {"owner": "ops", "title": title, "body": "Please do it."})["id"]

    def go(self, when):
        self.now = when
        at(self.monkeypatch, when, self.api)

    def on(self, seconds):
        self.go(H.shift(self.now, seconds=seconds))

    def pass_(self):
        with self.api.app.state.store.transaction() as c:
            NS.check(c)

    def claim(self):
        return claim(self.api, self.m)

    def refuse(self, turn):
        """The plan's sign-in is refused, two minutes into the turn."""
        run = f"attempts/{turn['id']}/"
        post(self.api, run + "started", {"thread_id": "t-" + turn["id"]}, self.m["token"])
        self.on(TOOK)
        payload = {"error": REFUSED, "limit": False, "code": "api_error_401"}
        events = [{"seq": 1, "kind": "error", "payload": payload}]
        post(self.api, run + "events", {"events": events}, self.m["token"])
        body = {"outcome": "failed", "last_seq": 1, "text": "", "failure": FAILURE}
        post(self.api, run + "complete", body, self.m["token"])

    def reconnect(self):
        """The plan signed in again, as its Connect saves it."""
        secret = codex_file(refresh="r-2")
        post(self.api, f"model-subscriptions/{self.sid}", {"secret": secret, "confirm": True}, "ana-test")

    def pending(self, task=None):
        """The turns queued for the task: (job, what each was told)."""
        with self.api.app.state.store.read() as c:
            rows = c.execute(
                "SELECT j.id, m.body FROM jobs j JOIN messages m ON m.id=j.message_id "
                "WHERE j.state='queued' AND json_extract(m.refs,'$.task')=? ORDER BY j.rowid",
                (task or self.task,),
            )
            return [(r[0], r[1]) for r in rows]

    def count(self, sql):
        with self.api.app.state.store.read() as c:
            return c.execute(sql).fetchone()[0]

    def hold(self, sid=None):
        with self.api.app.state.store.read() as c:
            return login_holds.get(c, "", login_holds.subscription_login(sid or self.sid), "codex")


@pytest.fixture
def plan(api, monkeypatch):
    return Plan(api, monkeypatch)


def test_a_refused_plan_sign_in_keeps_one_pending_turn_and_starts_once_a_hold(plan):
    first = plan.claim()
    job = first["job_id"]
    plan.refuse(first)
    assert plan.hold()["until"] == H.shift(plan.now, seconds=login_holds.MAX_HOLD_SECONDS)
    began, starts = plan.now, 1
    for _ in range(40):  # 200 minutes: ten of the 20-minute cycles the task used to start again in
        plan.on(300)
        plan.pass_()
        turn = plan.claim()
        if turn:
            assert turn["job_id"] == job
            starts += 1
            plan.refuse(turn)
        assert [each[0] for each in plan.pending()] == [job]
    waited = (H.parse_ts(plan.now) - H.parse_ts(began)).total_seconds()
    assert 2 <= starts <= 1 + waited // login_holds.MAX_HOLD_SECONDS
    assert plan.count("SELECT count(*) FROM messages WHERE body LIKE '%was cut off%'") == 0
    assert plan.count("SELECT count(*) FROM holds WHERE kind='failing' AND released_at IS NULL") == 0


def test_a_reconnected_plan_runs_the_same_pending_turn_once(plan):
    first = plan.claim()
    plan.refuse(first)
    plan.on(300)
    assert plan.claim() is None
    plan.reconnect()
    turn = plan.claim()
    assert turn["job_id"] == first["job_id"]
    done(plan.api, plan.m, turn)
    assert not plan.hold()
    plan.pass_()
    assert plan.pending() == [] and plan.claim() is None


def test_a_spare_plan_takes_the_turn_at_once(api, monkeypatch):
    plan = Plan(api, monkeypatch, spare=True)
    first = plan.claim()
    refused = first["attempt_credential"]["id"]
    plan.refuse(first)
    turn = plan.claim()
    assert turn["job_id"] == first["job_id"]
    assert {refused, turn["attempt_credential"]["id"]} == {plan.sid, plan.spare}
    assert plan.hold(refused) and not plan.hold(turn["attempt_credential"]["id"])


def test_checks_and_a_new_task_that_arrive_during_the_hold_are_acted_on_after_it(plan):
    plan.refuse(plan.claim())
    plan.on(60)
    checks = "Checks on PR 12 failed (unit)."
    with plan.api.app.state.store.transaction() as c:  # as github.flush_wakes sends a head's result
        assert github.wakes_due(c) is False
        task_engine.tell_owner(c, plan.task, checks, "github:head-a", trigger="pr_checks")
    review = plan.new_task("Review the export")
    plan.pass_()
    assert plan.claim() is None
    [(_, said)] = plan.pending()
    assert checks in said and len(plan.pending(review)) == 1

    plan.reconnect()
    ran = []
    while turn := plan.claim():
        ran.append(turn["job_id"])
        done(plan.api, plan.m, turn)
    assert len(ran) == len(set(ran)) == 2
    assert plan.pending() == plan.pending(review) == []


def review_turn(plan):
    """ops files a review of its own work on a Codex check model; the review's turn, handed out on the plan."""
    first = plan.claim()
    body = {"owner": "ops", "title": "Review the export", "parent": plan.task, "check_model": "codex:gpt-6.2-sol"}
    post(plan.api, f"attempts/{first['id']}/started", {"thread_id": "ok-" + first["id"]}, plan.m["token"])
    review = post(plan.api, "tasks", {**body, "body": "Read the diff."}, first["token"])["id"]
    finish(plan.api, plan.m, first)
    turn = plan.claim()
    assert turn["task"]["id"] == review and turn["task"]["check"]["runtime"] == "codex"
    return turn


def test_a_review_on_a_check_model_starts_again_once_the_plan_is_reconnected(plan):
    turn = review_turn(plan)
    plan.refuse(turn)
    plan.on(300)
    assert plan.hold() and plan.claim() is None
    plan.reconnect()
    again = plan.claim()
    assert again["job_id"] == turn["job_id"]


def test_a_review_on_a_check_model_goes_to_a_spare_plan_at_once(api, monkeypatch):
    plan = Plan(api, monkeypatch, spare=True)
    turn = review_turn(plan)
    plan.refuse(turn)
    again = plan.claim()
    assert again["job_id"] == turn["job_id"]
    assert again["attempt_credential"]["id"] != turn["attempt_credential"]["id"]
