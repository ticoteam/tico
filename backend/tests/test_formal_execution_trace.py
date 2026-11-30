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

from backend.store import H
from backend.tests.helpers.api import assign, claim, post, ready, runner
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

    def state(self):
        names = {job_id: j for j, job_id in self.job_ids.items()}
        attempt_names = {aid: a for a, aid in self.attempt_ids.items()}
        with self.store.read() as c:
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


def test_a_message_that_arrives_after_the_last_inputs_read_waits_for_the_next_attempt(api):
    """The race the steer has with completion: a message sent after the runner last asked for its inputs is not the
    finishing attempt's to settle. It stays queued and the next claim takes it."""
    run = Run(api, "input-races-completion")
    run.send("j1", "Summarize the launch plan")
    run.claim("a1", "j1")
    run.send("j2", "Also list the open risks")
    state = run.complete("a1")
    assert state["job"] == {"j1": "completed", "j2": "queued"} and state["owner"]["j2"] == "none"
    run.claim("a2", "j2")
    state = run.complete("a2")
    assert state["completedBy"] == {"j1": "a1", "j2": "a2"}
    assert run.done().actions() == ["Claim", "Complete", "Claim", "Complete"]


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
