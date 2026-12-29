"""Recorded runs of the real claim, steer, expiry, restore, retry and completion code, checked against
formal/ExecutionSteerAndClaim.tla by scripts/check_formal.py (`everystate conform`, exit 0 with ExecutionSteerAndClaim.cfg).

How the database reads as the model (one bot, two attempts a1 and a2 in the order they are made, two jobs j1 and j2
in the order their messages are sent):

- job[j]: the job row's state; `leased` reads as `running` (the model's Claim is the lease and the start together),
  and a job whose message is not sent yet reads as `queued`. Any other state (canceled, failed) is outside the model.
- owner[j]: the job's attempt_id while the job is not queued. A retried job keeps the attempt_id of the attempt it
  last ran on, but no attempt holds it until a claim or a steer gives it one, so a queued job has no owner.
- attempt[a]: none yet is `idle`; leased or running is `running`; `expired`; any other end is `done`.
- primary[a] is the attempt's job_id, steered[a] its attempt_inputs rows.
- completedBy[j] is the attempt whose complete() call made the job completed: the one fact the tables do not keep.

A call the model has no step for (a late result that is only filed) must leave every one of these as it was."""

import threading

from backend.store import H
from backend.tests.helpers.api import assign, claim, headers, post, ready, runner
from backend.tests.helpers.formal_trace import Trace

SPEC = "ExecutionSteerAndClaim"
ATTEMPTS, JOBS = ("a1", "a2"), ("j1", "j2")
JOB_STATES = {
    "queued": "queued",
    "leased": "running",
    "running": "running",
    "input": "input",
    "uncertain": "uncertain",
    "completed": "completed",
}
LIVE_ATTEMPT = {"leased": "running", "running": "running", "expired": "expired"}


class Run:
    """One bot's work on a runner, driven through the API, read back as the model's state."""

    def __init__(self, api, name):
        self.api, self.store, self.execution = api, api.app.state.store, api.app.state.execution
        self.r = runner(api, "ana")
        assign(api, self.r, "ops")
        ready(api, self.r, ["ops"])
        self.job_ids, self.attempt_ids = {}, {}
        self.completed_by = dict.fromkeys(JOBS, "none")
        self.trace = Trace(SPEC, name, self.state)

    # --- the model's view of the tables

    def state(self, c=None):
        """The model's variables now, or inside the transaction `c` as it will commit."""
        if c is None:
            with self.store.read() as c:
                return self.state(c)
        names = {job_id: j for j, job_id in self.job_ids.items()}
        attempt_names = {aid: a for a, aid in self.attempt_ids.items()}
        jobs = {r["id"]: r for r in c.execute("SELECT id,state,attempt_id FROM jobs WHERE bot_id='ops'")}
        attempts = {r["id"]: r for r in c.execute("SELECT id,job_id,state FROM attempts WHERE bot_id='ops'")}
        inputs = c.execute("SELECT attempt_id,message_id FROM attempt_inputs").fetchall()
        assert set(jobs) <= set(names), "a job the run did not make"
        assert set(attempts) <= set(attempt_names), "an attempt the run did not make"
        job, owner = {}, {}
        for j in JOBS:
            row = jobs.get(self.job_ids.get(j))
            state = JOB_STATES[row["state"]] if row else "queued"  # KeyError: a state outside the model
            job[j] = state
            owner[j] = attempt_names[row["attempt_id"]] if row and state != "queued" else "none"
        attempt, primary, steered = {}, {}, {}
        for a in ATTEMPTS:
            row = attempts.get(self.attempt_ids.get(a))
            attempt[a] = "idle" if row is None else LIVE_ATTEMPT.get(row["state"], "done")
            primary[a] = names[row["job_id"]] if row else "none"
            steered[a] = sorted(
                names[i["message_id"]] for i in inputs if row is not None and i["attempt_id"] == row["id"]
            )
        return {
            "job": job,
            "owner": owner,
            "attempt": attempt,
            "primary": primary,
            "steered": steered,
            "completedBy": dict(self.completed_by),
        }

    # --- the steps, each the real code's own path

    def send(self, j, text):
        """A message to the bot: its job is queued, which the model's jobs already are."""
        message = post(self.api, "chat/ops", {"text": text})
        with self.store.read() as c:
            self.job_ids[j] = c.execute("SELECT id FROM jobs WHERE message_id=?", (message["id"],)).fetchone()["id"]
        self.trace.unchanged(f"sending {j}")

    def claim(self, a, j):
        attempt = claim(self.api, self.r, bot="ops")
        assert attempt and attempt["job_id"] == self.job_ids[j], f"{a} claimed another job than {j}"
        self.attempt_ids[a] = attempt["id"]
        post(self.api, f"attempts/{attempt['id']}/started", {"thread_id": f"th-{a}"}, token=self.r["token"])
        return self.trace.observe("Claim", a, j)

    def steer(self, a, j):
        """The running attempt asks for its inputs: the queued message is folded into it."""
        post(self.api, f"attempts/{self.attempt_ids[a]}/inputs", {}, token=self.r["token"])
        return self.trace.observe("Steer", a, j)

    def poll(self, a):
        """The runner asks for its inputs: whatever the answer, the model sees only what it changed."""
        return self.api.post(
            f"/api/v2/attempts/{self.attempt_ids[a]}/inputs", json={}, headers=headers(self.r["token"])
        )

    def observe_commits(self, monkeypatch):
        """Read the model's state inside the inputs poll's and the completion's own transactions, as each will commit.
        Writes to the database take turns, so the order these reads happen in is the order the two committed;
        `replay()` then records them in that order. Nothing is held across the transactions."""
        execution, seen, lock = self.execution, {}, threading.Lock()
        ticket = iter(range(1_000_000))

        def wrap(real, action):
            def step(c, *args, **kwargs):
                try:
                    answer = real(c, *args, **kwargs)
                except BaseException:
                    with lock:  # refused: this run commits nothing, whatever an earlier try of it read
                        seen.pop(action, None)
                    raise
                with lock:  # a transaction retried on contention is read again: its last read is the one committed
                    seen[action] = (next(ticket), self.state(c))
                return answer

            return step

        monkeypatch.setattr(execution, "inputs", wrap(execution.inputs, "Steer"))
        monkeypatch.setattr(execution, "complete", wrap(execution.complete, "Complete"))

        def replay():
            completed_by = dict(self.trace.now["completedBy"])  # the racing finish() keeps its own copy
            for action, (_, state) in sorted(seen.items(), key=lambda item: item[1][0]):
                before = self.trace.now
                if action == "Complete":
                    for j in JOBS:
                        if before["job"][j] != "completed" and state["job"][j] == "completed":
                            completed_by[j] = "a1"
                state = {**state, "completedBy": dict(completed_by)}
                if action == "Complete":
                    self.trace.record("Complete", state, "a1")
                elif state != before:  # a poll that found nothing to steer is no step
                    self.trace.record("Steer", state, "a1", "j2")
            assert completed_by == self.completed_by
            self.trace.unchanged("the racing requests after they returned")

        return replay

    def expire(self, a):
        with self.store.transaction() as c:
            c.execute(
                "UPDATE attempts SET lease_until=? WHERE id=?",
                (H.shift(H.now(), seconds=-120), self.attempt_ids[a]),
            )
            self.execution.expire(c, attempt_ids=[self.attempt_ids[a]])
        return self.trace.observe("Expire", a)

    def restore(self, a):
        """The runner renews the lapsed lease: it was back after all."""
        post(self.api, f"attempts/{self.attempt_ids[a]}/renew", {}, token=self.r["token"])
        return self.trace.observe("Restore", a)

    def requeue(self, j):
        post(self.api, f"jobs/{self.job_ids[j]}/retry", {"acknowledge_uncertain_effects": True})
        return self.trace.observe("Requeue", j)

    def finish(self, a):
        before = self.state()["job"]
        answer = post(
            self.api,
            f"attempts/{self.attempt_ids[a]}/complete",
            {"outcome": "completed", "last_seq": 0, "text": f"Answer from {a}"},
            token=self.r["token"],
        )
        after = self.state()["job"]
        for j in JOBS:
            if before[j] != "completed" and after[j] == "completed":
                self.completed_by[j] = a
        return answer

    def complete(self, a):
        self.finish(a)
        return self.trace.observe("Complete", a)

    def done(self):
        self.trace.save()
        return self.trace


def test_a_message_steered_in_before_completion_is_completed_by_the_same_attempt(api):
    run = Run(api, "steer-then-complete")
    run.send("j1", "Summarize the launch plan")
    run.claim("a1", "j1")
    run.send("j2", "Also list the open risks")
    assert run.steer("a1", "j2")["job"]["j2"] == "input"
    state = run.complete("a1")
    assert state["job"] == {"j1": "completed", "j2": "completed"}
    assert state["completedBy"] == {"j1": "a1", "j2": "a1"}
    assert run.done().actions() == ["Claim", "Steer", "Complete"]


def test_a_final_inputs_poll_that_lands_after_completion_folds_nothing_into_the_finished_attempt(api):
    """The runner's last inputs poll and its completion are both out; the completion commits first. The poll then finds
    the attempt finished: the message it would have steered stays queued for the next attempt, never input under a
    done one."""
    run = Run(api, "final-poll-after-completion")
    run.send("j1", "Summarize the launch plan")
    run.claim("a1", "j1")
    run.send("j2", "Also list the open risks")
    state = run.complete("a1")
    assert state["job"] == {"j1": "completed", "j2": "queued"} and state["owner"]["j2"] == "none"
    run.poll("a1")
    run.trace.unchanged("the inputs poll after a1 completed")
    run.claim("a2", "j2")
    state = run.complete("a2")
    assert state["completedBy"] == {"j1": "a1", "j2": "a2"}
    assert run.done().actions() == ["Claim", "Complete", "Claim", "Complete"]


def test_an_inputs_poll_racing_completion_settles_in_one_order_or_the_other(api, monkeypatch):
    """The poll and the completion are sent at once from two threads. Each is observed right after its own transaction
    commits, so the trace has the order the database took: the poll first (j2 is steered in and a1 completes both),
    or the completion first (the poll folds nothing and j2 waits for a2)."""
    run = Run(api, "input-poll-races-completion")
    run.send("j1", "Summarize the launch plan")
    run.claim("a1", "j1")
    run.send("j2", "Also list the open risks")
    replay = run.observe_commits(monkeypatch)
    gate = threading.Barrier(2)
    errors, answers = [], []

    def at_once(step):
        try:
            gate.wait(10)
            step()
        except Exception as exc:  # noqa: BLE001 - reported by the assertion below
            errors.append(exc)

    workers = [
        threading.Thread(target=at_once, args=(lambda: answers.append(run.poll("a1")),)),
        threading.Thread(target=at_once, args=(lambda: run.finish("a1"),)),
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(30)
    assert not errors and not any(worker.is_alive() for worker in workers), errors
    replay()
    (poll,) = answers
    # A poll that meets a completion already under way is refused (stale_lease): the runner stops asking.
    assert poll.status_code == 200 or poll.json()["error"]["code"] == "stale_lease", poll.text
    state = run.trace.now
    if run.trace.actions()[-2:] == ["Steer", "Complete"]:
        assert state["completedBy"] == {"j1": "a1", "j2": "a1"}
    else:
        assert run.trace.actions()[-1] == "Complete" and state["job"]["j2"] == "queued"
        run.claim("a2", "j2")
        assert run.complete("a2")["completedBy"] == {"j1": "a1", "j2": "a2"}
    run.done()


def test_a_restored_attempt_gets_its_steered_input_back(api):
    run = Run(api, "expire-restore")
    run.send("j1", "Summarize the launch plan")
    run.claim("a1", "j1")
    run.send("j2", "Also list the open risks")
    run.steer("a1", "j2")
    assert run.expire("a1")["job"] == {"j1": "uncertain", "j2": "uncertain"}
    assert run.restore("a1")["job"] == {"j1": "running", "j2": "input"}
    assert run.complete("a1")["completedBy"] == {"j1": "a1", "j2": "a1"}
    assert run.done().actions() == ["Claim", "Steer", "Expire", "Restore", "Complete"]


def test_a_stale_completion_never_settles_a_job_a_newer_attempt_runs(api):
    """a1 lapses with j1 and its steered j2; j2 is retried and a2 runs it; then a1's runner reports its answer. The
    late answer is only filed: it neither completes a2's job nor ends a1, and a2 then completes j2 itself."""
    run = Run(api, "stale-completion-vs-newer-claim")
    run.send("j1", "Summarize the launch plan")
    run.claim("a1", "j1")
    run.send("j2", "Also list the open risks")
    run.steer("a1", "j2")
    run.expire("a1")
    run.requeue("j2")
    state = run.claim("a2", "j2")
    assert state["owner"] == {"j1": "a1", "j2": "a2"}
    assert run.finish("a1").get("filed") is True
    run.trace.unchanged("a1's late completion")
    state = run.complete("a2")
    assert state["job"] == {"j1": "uncertain", "j2": "completed"}
    assert state["completedBy"] == {"j1": "none", "j2": "a2"}
    assert run.done().actions() == ["Claim", "Steer", "Expire", "Requeue", "Claim", "Complete"]


def test_a_late_completion_with_no_newer_attempt_settles_what_its_attempt_held(api):
    run = Run(api, "late-completion-after-expiry")
    run.send("j1", "Summarize the launch plan")
    run.claim("a1", "j1")
    run.send("j2", "Also list the open risks")
    run.steer("a1", "j2")
    run.expire("a1")
    state = run.complete("a1")
    assert state["attempt"]["a1"] == "done"
    assert state["completedBy"] == {"j1": "a1", "j2": "a1"}
    assert run.done().actions() == ["Claim", "Steer", "Expire", "Complete"]
