"""A computer's calls keep their own threads, a slow rule check holds no completion's thread, and a claim and a turn's
end read what they need together."""

import contextlib
import json
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import anyio.to_thread
import pytest

from backend import cloud_machines, fleet_runner_routes, model_subscriptions, stream_capture
from backend.execution import work_task_id
from backend.execution_complete import settle_inputs
from backend.store import H, Problem
from backend.tests.helpers.api import assign, claim, headers, post, ready, runner, setup_attempt
from backend.tests.helpers.claim_statements import seed
from backend.tests.helpers.org_rule_check import COLOR, ruled  # noqa: F401 - pytest finds the fixture by its name
from backend.tests.helpers.org_rules import rule

REPLY = "Our favorite color is blue."


def _sample():
    return {"at": time.time(), "cpu": 12.0, "cores": 8, "load": [1.0], "mem_total": 16 * 2**30, "mem_used": 2**30}


# Each call a computer makes on its own schedule: its method, path and body.
CALLS = {
    "inputs": ("POST", "attempts/{aid}/inputs", lambda: {}),
    "input-ack": ("POST", "attempts/{aid}/inputs/{mid}/ack", lambda: {}),
    "thread": ("POST", "attempts/{aid}/thread", lambda: {"thread_id": "lane-thread"}),
    "heartbeat": ("POST", "runners/heartbeat", lambda: {"version": "test", "platform": "test", "readiness": {}}),
    "performance": ("POST", "runners/performance", lambda: {"samples": [_sample()]}),
    "watchers": (
        "POST",
        "runners/watchers",
        lambda: {
            "bot": "ops",
            "name": "tickets",
            "started": "2026-10-01T10:00:00Z",
            "finished": "2026-10-01T10:00:01Z",
            "exit": 0,
            "timed_out": False,
            "every": 300,
            "output": "",
            "events": [],
        },
    ),
    "skills": ("GET", "attempts/{aid}/skills", None),
    "worktrees": ("GET", "runners/me/worktrees", None),
    "session-tasks": ("POST", "runners/me/session-tasks", lambda: {"sessions": []}),
    "importers": ("GET", "runners/importers", None),
    "screen-sessions": ("GET", "runners/me/screen/sessions", None),
    "diagnostics": ("POST", "attempts/{aid}/diagnostics", lambda: {"tail": "warning: slow disk"}),
    "capture": ("POST", "attempts/{aid}/capture", lambda: {"provider": "fake", "frames": '{"type":"x"}\n'}),
}


def _call(api, name, token, aid="none", mid="none"):
    method, path, body = CALLS[name]
    return api.request(
        method,
        "/api/v2/" + path.format(aid=aid, mid=mid),
        json=body() if body else None,
        headers=headers(token, f"lane-{name}" if method == "POST" else None),
    )


def _folded(api):
    """A running turn that took in one more message: its computer, its attempt and that message."""
    r, _, a = setup_attempt(api)
    post(api, f"attempts/{a['id']}/started", {"thread_id": "lane-thread"}, r["token"])
    follow = post(api, "chat/ops", {"text": "Also include the weekly numbers"})
    taken = post(api, f"attempts/{a['id']}/inputs", {}, r["token"])["messages"]
    assert [m["id"] for m in taken] == [follow["id"]]
    return r, a["id"], follow["id"]


@contextlib.contextmanager
def _shared_pool_stalled(api, monkeypatch, aid):
    """The pool every ordinary route shares, down to one thread, which a page's slow read holds."""
    entered, release, answers = threading.Event(), threading.Event(), []

    def slow(*_args, **_kwargs):
        entered.set()
        release.wait(20)
        return {"frames": ""}

    async def resize(tokens):
        shared = anyio.to_thread.current_default_thread_limiter()
        before, shared.total_tokens = shared.total_tokens, tokens
        return before

    monkeypatch.setattr(stream_capture, "export", slow)
    before = api.portal.call(resize, 1)
    page = threading.Thread(
        target=lambda: answers.append(api.get(f"/api/v2/attempts/{aid}/capture", headers=headers("ana-test")))
    )
    page.start()
    try:
        assert entered.wait(10)
        yield answers
    finally:
        release.set()
        page.join(20)
        api.portal.call(resize, before)
    assert [a.status_code for a in answers] == [200]


def test_a_stalled_page_holds_up_no_call_of_a_computer(api, monkeypatch):
    r, aid, mid = _folded(api)
    # The screen relay is a service of its own; what it answers is not what is measured here.
    monkeypatch.setattr(api.app.state.screen_services.sessions, "pending", lambda _runner: [])
    with _shared_pool_stalled(api, monkeypatch, aid) as page:
        for name in CALLS:
            answer = _call(api, name, r["token"], aid, mid)
            # This bot keeps no provider stream, which its capture route answers from the store as well.
            assert answer.status_code == (409 if name == "capture" else 200), (name, answer.text)
            assert page == [], f"{name} waited for the page"


def test_a_stalled_screen_relay_holds_up_only_the_lists_of_screens(api, monkeypatch):
    r, aid, mid = _folded(api)
    lanes, release = api.app.state, threading.Event()

    def stalled(_runner):
        release.wait(20)
        return []

    monkeypatch.setattr(lanes.screen_services.sessions, "pending", stalled)
    polls = int(lanes.runner_threads.total_tokens) + 1  # more than the computers' lane could hold
    relay = lanes.screen_threads
    with ThreadPoolExecutor(polls) as pool:
        asked = [pool.submit(_call, api, "screen-sessions", r["token"]) for _ in range(polls)]
        try:
            _until(lambda: relay.borrowed_tokens + relay.statistics().tasks_waiting == polls)
            assert lanes.runner_threads.borrowed_tokens == 0
            for name in ("heartbeat", "inputs", "input-ack"):
                assert _call(api, name, r["token"], aid, mid).status_code == 200, name
            assert not any(poll.done() for poll in asked)
        finally:
            release.set()
        assert [poll.result(20).json() for poll in asked] == [{"sessions": []}] * polls


def test_a_call_refused_on_the_computers_lane_answers_as_any_refusal(api):
    _, aid, mid = _folded(api)
    for name in CALLS:
        refused = _call(api, name, "ana-test", aid, mid)
        assert refused.status_code in (403, 404), (name, refused.text)
        assert refused.json()["error"]["code"] in ("forbidden", "identity", "not_found"), name
    lanes = api.app.state
    assert lanes.runner_threads.borrowed_tokens == lanes.output_threads.borrowed_tokens == 0


# ---- completions


def _running(api, count):
    """`count` turns running at once on one computer, each bot's reply under a block rule."""
    machine = seed(api, "lane", count)
    slugs = [f"lane-{n:02d}" for n in range(count)]
    rule(api, {"kind": "internal", "text": COLOR, "who": {"bots": slugs}, "if_broken": "block"})
    attempts = [claim(api, machine, slug)["id"] for slug in slugs]
    for aid in attempts:
        post(api, f"attempts/{aid}/started", {"thread_id": "t-" + aid}, machine["token"])
    return machine, attempts


def _complete(api, machine, aid, outcome="completed", text="Done.", key=None):
    return api.post(
        f"/api/v2/attempts/{aid}/complete",
        json={"outcome": outcome, "text": text, "last_seq": 0},
        headers=headers(machine["token"], key or "done-" + aid),
    )


def _states(api, attempts):
    with api.app.state.store.read() as c:
        return [c.execute("SELECT state FROM attempts WHERE id=?", (aid,)).fetchone()[0] for aid in attempts]


def test_slow_rule_checks_hold_up_no_other_completion(ruled):  # noqa: F811 - pytest passes the fixture by its name
    api, judge = ruled
    machine, attempts = _running(api, 4)
    finish = int(api.app.state.finish_threads.total_tokens)
    assert finish == 2
    judge.hold, judge.hold_for = threading.Event(), 20
    with ThreadPoolExecutor(finish) as pool:
        checking = [pool.submit(_complete, api, machine, aid) for aid in attempts[:finish]]
        try:
            _until(lambda: len(judge.calls) == finish)
            # As many checks wait as there are threads that write completions, and neither has one.
            assert api.app.state.finish_threads.borrowed_tokens == 0
            for aid, outcome, text in ((attempts[2], "failed", "It broke."), (attempts[3], "completed", "")):
                assert _complete(api, machine, aid, outcome, text).status_code == 200
            assert not any(done.done() for done in checking)
            assert set(_states(api, attempts[:finish])) == {"running"}  # nothing of a reply lands before its check
        finally:
            judge.hold.set()
        assert [done.result(20).status_code for done in checking] == [200, 200]
    assert judge.released == [True, True]
    assert _states(api, attempts) == ["completed", "completed", "failed", "completed"]


def _until(met, seconds=10):
    deadline = time.monotonic() + seconds
    pause = threading.Event()
    while not met():
        assert time.monotonic() < deadline
        pause.wait(0.005)


def test_a_check_that_fails_writes_nothing_and_the_same_completion_is_taken_again(ruled, monkeypatch):  # noqa: F811 - pytest passes the fixture by its name
    api, judge = ruled
    machine, (aid,) = _running(api, 1)
    real = fleet_runner_routes.completion_rule_check

    def broken(*_args):
        raise Problem("busy", "The rule check could not run", 503)

    monkeypatch.setattr(fleet_runner_routes, "completion_rule_check", broken)
    assert _complete(api, machine, aid).status_code == 503
    assert _states(api, [aid]) == ["running"]
    monkeypatch.setattr(fleet_runner_routes, "completion_rule_check", real)
    done = _complete(api, machine, aid)
    assert done.status_code == 200 and judge.locked == [False]  # asked once, with no write open
    again = _complete(api, machine, aid)  # the runner never got the answer: it is the saved one, not checked again
    assert again.json() == done.json() and len(judge.calls) == 1


def test_a_completion_the_write_refuses_asks_the_rule_check_nothing(ruled, monkeypatch):  # noqa: F811 - pytest passes the fixture by its name
    api, judge = ruled
    machine, (aid, ended) = _running(api, 2)
    other = runner(api, label="Another Mac")
    assert _complete(api, machine, ended, "failed", "It broke.").status_code == 200
    on_lane, real = [], fleet_runner_routes._checked

    def checked(request, attempt, *args):
        on_lane.append(attempt)
        return real(request, attempt, *args)

    monkeypatch.setattr(fleet_runner_routes, "_checked", checked)
    person = _complete(api, {"token": "ana-test"}, aid)
    assert (person.status_code, person.json()["error"]["code"]) == (403, "identity")
    path, body = f"/api/v2/attempts/{aid}/complete", {"outcome": "completed", "text": "Done.", "last_seq": 0}
    bearer = {"Authorization": headers(machine["token"])["Authorization"]}
    for keyed in ({}, {"Idempotency-Key": "k" * 201}):
        unkeyed = api.post(path, json=body, headers={**bearer, **keyed})
        assert (unkeyed.status_code, unkeyed.json()["error"]["code"]) == (422, "idempotency_key")
    assert on_lane == []  # none of these takes one of the check's threads
    stranger = _complete(api, other, aid)
    assert (stranger.status_code, stranger.json()["error"]["code"]) == (403, "forbidden")
    again = _complete(api, machine, ended, key="again-" + ended)
    assert (again.status_code, again.json()["error"]["code"]) == (409, "stale_lease")
    assert judge.calls == [] and _states(api, [aid, ended]) == ["running", "failed"]
    # The turn's own computer still has its reply checked.
    assert _complete(api, machine, aid).status_code == 200 and len(judge.calls) == 1


def test_a_computer_revoked_before_its_check_is_refused_without_one(ruled, monkeypatch):  # noqa: F811 - pytest passes the fixture by its name
    api, judge = ruled
    machine, (aid,) = _running(api, 1)
    real = fleet_runner_routes._checked

    def revoked(*args):
        with api.app.state.store.transaction() as c:
            c.execute("UPDATE runners SET revoked_at=? WHERE id=?", (H.now(), machine["runner_id"]))
        return real(*args)

    monkeypatch.setattr(fleet_runner_routes, "_checked", revoked)
    assert _complete(api, machine, aid).status_code == 401
    assert judge.calls == [] and _states(api, [aid]) == ["running"]


def test_a_late_reply_is_still_checked_before_it_is_kept(ruled):  # noqa: F811 - pytest passes the fixture by its name
    api, judge = ruled
    machine, (aid,) = _running(api, 1)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE attempts SET state='expired' WHERE id=?", (aid,))
        c.execute(
            "UPDATE jobs SET attempt_id='another-attempt' WHERE id=(SELECT job_id FROM attempts WHERE id=?)", (aid,)
        )
    assert _complete(api, machine, aid, text=REPLY).json()["filed"] is True
    with api.app.state.store.read() as c:
        kept = c.execute("SELECT final_text,result,summary FROM attempts WHERE id=?", (aid,)).fetchone()
    assert len(judge.calls) == 1 and "blue" not in json.dumps(tuple(kept))


def test_a_reply_that_breaks_a_block_rule_is_still_held(ruled):  # noqa: F811 - pytest passes the fixture by its name
    api, _ = ruled
    machine, (aid,) = _running(api, 1)
    assert _complete(api, machine, aid, text=REPLY).status_code == 200
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM org_rule_holds").fetchone()[0] == 1
        assert c.execute("SELECT count(*) FROM messages WHERE body LIKE ?", (f"%{REPLY}%",)).fetchone()[0] == 0


# ---- what a claim reads


@contextlib.contextmanager
def _checkouts(store):
    """The statements each connection lent for a read ran while it was out, one list per loan."""
    lent, original = [], store.read

    @contextlib.contextmanager
    def borrowed():
        with original() as c:
            ran = []
            lent.append(SimpleNamespace(connection=id(c), ran=ran, thread=threading.get_ident()))
            c.set_trace_callback(ran.append)
            try:
                yield c
            finally:
                c.set_trace_callback(None)

    store.read = borrowed
    try:
        yield lent
    finally:
        del store.read


def test_a_claim_borrows_no_connection_it_reads_nothing_on(api):
    machine = seed(api, "lane", 1)
    with _checkouts(api.app.state.store) as lent:
        assert claim(api, machine)
    claiming = Counter(loan.thread for loan in lent if any("jobs" in sql for sql in loan.ran)).most_common(1)[0][0]
    assert all(loan.ran for loan in lent if loan.thread == claiming)


@pytest.mark.parametrize("signed_in", [False, True])
def test_a_burst_claim_reads_its_sign_in_and_lease_together_after_the_prompt(api, monkeypatch, signed_in):
    machine = seed(api, "lane", 1)
    execution, order = api.app.state.execution, []
    real = execution.finalize_claim_prompt
    lease = {"confirmed_at_ms": 1, "run_seconds": 480, "draining": False}

    def finalize(c, who, answer, ctx):
        answer, refused = real(c, who, answer, ctx)
        order.append("prompt")
        extra = {"burst_repository": "acme/ops", "attempt_credential_required": signed_in}
        return {**answer, "attempt": {**answer["attempt"], **extra}}, refused

    def credential(c, *_args):
        order.append(("sign-in", id(c), c.in_transaction))
        return {"kind": "test"}

    def burst(c, runner_id):
        order.append(("lease", id(c), c.in_transaction))
        return lease if runner_id == machine["runner_id"] else None

    monkeypatch.setattr(execution, "finalize_claim_prompt", finalize)
    monkeypatch.setattr(model_subscriptions, "claim_credential", credential)
    monkeypatch.setattr(cloud_machines, "burst_lease", burst)
    answer = post(api, "jobs/claim", {"bot": None, "start_places": True}, token=machine["token"])
    assert answer["burst_lease"] == lease
    assert ("attempt_credential" in answer["attempt"]) is signed_in
    if signed_in:
        prompt, sign_in, leased = order
        assert (prompt, sign_in[0], leased[0]) == ("prompt", "sign-in", "lease")
        assert sign_in[1:] == leased[1:] and leased[2]  # one snapshot of one connection
    else:
        assert [order[0], order[1][0]] == ["prompt", "lease"] and len(order) == 2


# ---- what a turn's end reads


def _one_by_one(c, aid, turn_task, actor, since, ending):
    """What settling a run's inputs means, one message at a time."""
    for (mid,) in c.execute("SELECT message_id FROM attempt_inputs WHERE attempt_id=?", (aid,)).fetchall():
        message = H.message(c, mid, include_deleted=True)
        state, deferred = ending, False
        if message["deleted_at"]:
            state = "completed" if ending == "completed" else "canceled"
        else:
            task_id = work_task_id(message, H.conversation(c, message["conversation_id"]))
            if task_id and task_id != turn_task:
                task = H.task(c, task_id)
                outcome = c.execute(
                    "SELECT 1 FROM history_events WHERE subject_type='task' AND subject_id=? AND actor_id=? "
                    "AND created_at>=? AND (kind='note' OR (kind='move' AND new IN "
                    "(SELECT id FROM stages WHERE kind IN ('done','closed')))) LIMIT 1",
                    (task_id, actor, since),
                ).fetchone()
                deferred = bool(task and task["status"] in H.ACTIVE_STATUSES and not outcome)
        c.execute(
            "UPDATE jobs SET state=?,attempt_id=CASE WHEN ? THEN NULL ELSE attempt_id END "
            "WHERE message_id=? AND attempt_id=?",
            ("queued" if deferred else state, deferred, mid, aid),
        )


def _take_in(api, c, aid, rounds):
    """Gives the run every kind of message a turn can take in, `rounds` of each, and answers its own task."""
    since = H.now()
    job = c.execute("SELECT job_id,bot_id FROM attempts WHERE id=?", (aid,)).fetchone()
    bot = "bot:" + job["bot_id"]
    done = c.execute("SELECT id FROM stages WHERE kind='done' LIMIT 1").fetchone()[0]
    own = H.task_create(c, "human:ana", "Own task", "The turn's.", bot, lint=False)["id"]
    for n in range(rounds):
        for kind in ("own", "open", "noted", "noted-by-another", "noted-before", "moved", "closed", "deleted"):
            tid = own
            if kind != "own":
                tid = H.task_create(c, "human:ana", f"{kind} {n}", "Please.", bot, lint=False)["id"]
            conv = c.execute("SELECT conversation_id FROM tasks WHERE id=?", (tid,)).fetchone()[0]
            mid = f"m-{kind}-{n}"
            c.execute(
                "INSERT INTO messages(id,conversation_id,sender_id,recipient_id,kind,body,created_at) "
                "VALUES(?,?,'human:ana',?,'say','A word on it',?)",
                (mid, conv, bot, since),
            )
            if kind.startswith("noted") or kind == "moved":
                c.execute(
                    "INSERT INTO history_events(id,subject_type,subject_id,actor_id,kind,new,created_at) "
                    "VALUES(?,'task',?,?,?,?,?)",
                    (
                        f"he-{kind}-{n}",
                        tid,
                        "human:ben" if kind == "noted-by-another" else bot,
                        "move" if kind == "moved" else "note",
                        done if kind == "moved" else "Seen",
                        H.shift(since, seconds=-60) if kind == "noted-before" else H.shift(since, seconds=60),
                    ),
                )
            if kind == "closed":
                H.task_close(c, "human:ana", tid, "Not needed.")
            if kind == "deleted":
                c.execute("UPDATE messages SET deleted_at=? WHERE id=?", (since, mid))
            c.execute("DELETE FROM jobs WHERE message_id=?", (mid,))
            c.execute(
                "INSERT INTO jobs(id,message_id,bot_id,state,attempt_id,created_at) VALUES(?,?,?,'running',?,?)",
                (f"job-{kind}-{n}", mid, job["bot_id"], aid, since),
            )
            c.execute("INSERT INTO attempt_inputs(attempt_id,message_id) VALUES(?,?)", (aid, mid))
    return own, bot, since


def _settled(c, settle, *args):
    """The jobs `settle` leaves, and the reads it ran; the connection is left as it was."""
    ran = []
    c.execute("SAVEPOINT settling")
    c.set_trace_callback(ran.append)
    try:
        settle(c, *args)
    finally:
        c.set_trace_callback(None)
    jobs = {r[0]: tuple(r)[1:] for r in c.execute("SELECT id,state,attempt_id FROM jobs ORDER BY id")}
    c.execute("ROLLBACK TO settling")
    c.execute("RELEASE settling")
    return jobs, sum(sql.lstrip().upper().startswith(("SELECT", "WITH")) for sql in ran)


@pytest.mark.parametrize("ending", ["completed", "uncertain", "queued", "canceled"])
def test_inputs_end_as_they_did_one_by_one_and_read_no_more_for_more_of_them(api, ending):
    _, _, first = setup_attempt(api)
    r2 = runner(api, label="Second Mac")
    assign(api, r2, "finance")
    ready(api, r2, ["finance"])
    post(api, "chat/finance", {"text": "Please summarize."})
    aids = {2: first["id"], 6: claim(api, r2)["id"]}
    reads = {}
    with api.app.state.store.transaction() as c:
        for rounds, aid in aids.items():
            c.execute("SAVEPOINT taken")
            own, bot, since = _take_in(api, c, aid, rounds)
            args = (aid, own, bot, since, ending)
            jobs, reads[rounds] = _settled(c, settle_inputs, *args)
            expected, before = _settled(c, _one_by_one, *args)
            assert jobs == expected
            assert reads[rounds] < before
            ended = {name: jobs[f"job-{name}-1"] for name in ("own", "open", "noted", "noted-by-another", "deleted")}
            assert ended == {
                "own": (ending, aid),
                "open": ("queued", None),
                "noted": (ending, aid),
                "noted-by-another": ("queued", None),
                "deleted": ("completed" if ending == "completed" else "canceled", aid),
            }
            c.execute("ROLLBACK TO taken")
            c.execute("RELEASE taken")
    assert reads[6] == reads[2], json.dumps(reads)
