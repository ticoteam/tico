"""A bot's wake about a task (backend/task_wakes.py): what it carries, how wakes fold, and how runs are counted.

Synthetic rows only (backend/tests/helpers/engine.py): the fictional company's person, three bots on one computer and a
General pipeline.
"""

from datetime import datetime, timezone

import pytest

from backend import task_engine as E
from backend import task_wakes
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import headers, post
from backend.tests.helpers.tasks_board import bot_token

ANA = X.ANA
BUILDER, MANAGER, REVIEWER = "bot:builder", "bot:manager", "bot:reviewer"
START = datetime(2030, 1, 7, 9, 0, tzinfo=timezone.utc)


@pytest.fixture
def c(company, time_machine):
    time_machine.move_to(START, tick=False)
    with company.transaction() as conn:
        yield conn


@pytest.fixture
def general(c):
    for slug in ("builder", "reviewer", "manager"):
        X.bot(c, slug)
    return X.pipeline(c, manager=MANAGER)


def _queued(c, task_id):
    """Who has a wake for the task that no run has taken yet."""
    rows = c.execute(
        "SELECT j.bot_id FROM jobs j JOIN messages m ON m.id = j.message_id WHERE j.state='queued' AND m.wake_key LIKE ?",
        (task_id + ":%",),
    ).fetchall()
    return sorted(H.bot_actor(row[0]) for row in rows)


def _refs(c, message_id):
    return H._json(c.execute("SELECT refs FROM messages WHERE id=?", (message_id,)).fetchone()[0], {})


def test_dropping_stale_task_wakes_preserves_background_results(c, general):
    task = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)
    with H.session_of(BUILDER, H.TICO_ACTOR):
        notice = H.say(
            c,
            H.TICO_ACTOR,
            BUILDER,
            "The background build finished.",
            kind="notice",
            conversation_id=task["conversation_id"],
            refs={"wake": "background-done"},
        )
    c.execute("UPDATE messages SET wake_key=? WHERE id=?", (f"{task['id']}:background-done:run", notice["id"]))
    task_wakes.add(c, task, BUILDER, task["visit"], "A task update.", wake_key=f"{task['id']}:update")
    assert task_wakes.drop(c, task["id"]) == 1
    assert task_wakes.queued(c, task["id"], BUILDER)
    assert c.execute("SELECT state FROM jobs WHERE message_id=?", (notice["id"],)).fetchone()[0] == "queued"


def test_a_callers_refs_never_set_what_is_the_engines(c, general):
    row = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)
    assert _queued(c, row["id"]) == [BUILDER]  # its start
    said = {"quiet": True, "job": False, "task": "another", "visit": "v0", "level": "manager", "automation_run": "r7"}
    message = task_wakes.add(c, row, BUILDER, row["visit"], "More words.", wake_key=f"{row['id']}:x", refs=said)
    refs = _refs(c, message)
    assert (refs["task"], refs["visit"], refs["level"]) == (row["id"], row["visit"]["id"], "owner")
    assert "quiet" not in refs and refs["job"] is True  # from the engine's own state: the wake queued a run
    assert refs["automation_run"] == "r7"  # the caller's own facts ride on
    assert _queued(c, row["id"]) == [BUILDER]  # folded into one, and the run still starts


def test_a_fold_never_leaves_a_bot_that_runs_jobs_without_a_queued_run(c, general, monkeypatch):
    from backend import enqueue

    row = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)
    monkeypatch.setattr(enqueue, "enqueue", lambda conn, message: None)  # this one wake queues nothing
    message = task_wakes.add(c, row, BUILDER, row["visit"], "More words.", wake_key=f"{row['id']}:x")
    assert message and "job" not in _refs(c, message)
    assert _queued(c, row["id"]) == [BUILDER]  # the wake it would have folded is still queued


def _state(c, message_id):
    return c.execute("SELECT state FROM jobs WHERE id=?", (message_id,)).fetchone()[0]


def test_a_wake_may_start_only_for_a_bot_whose_turn_it_is(c, general):
    from backend import task_engine as E

    row = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)
    start = c.execute("SELECT id FROM messages WHERE wake_key LIKE ?", (row["id"] + ":%",)).fetchone()[0]
    assert task_wakes.may_start(c, start) and _state(c, start) == "queued"
    stray = task_wakes.add(c, row, REVIEWER, row["visit"], "Look at this.", wake_key=f"{row['id']}:stray")
    assert not task_wakes.may_start(c, {"message_id": stray}) and _state(c, stray) == "canceled"  # no turn of its own
    # A stage rule's tell needs no turn only for the task's owner bot (a blocked task's turns are nobody's): the
    # manager's old Late look is gone, and is held like any other wake.
    ruled = f"{row['id']}:{row['visit']['id']}:{task_wakes.STAGE_RULE}:sr_late_general-todo:x"
    look = task_wakes.add(c, row, MANAGER, row["visit"], "Rule Late.", wake_key=ruled)
    assert not task_wakes.may_start(c, look)
    chat = _chat_run(c, row["conversation_id"], REVIEWER)
    assert task_wakes.may_start(c, chat)  # not a wake about a task: not the engine's to hold
    E.snooze(c, row["id"], ANA)
    c.execute("UPDATE jobs SET state='queued' WHERE id=?", (start,))
    assert not task_wakes.may_start(c, start) and _state(c, start) == "canceled"  # a snoozed task wakes nobody


def test_a_bots_word_to_another_bot_about_a_persons_task_starts_no_run(c, general):
    """docs/dev/pipelines-v3.md "It only wakes whoever has the turn": a task a person owns wakes no bot, so a bot's message
    to another bot about it starts no run. It stays in the task's chat for that bot's next run, and the check owes the
    other bot nothing (rule 2 holds: it has no turn)."""
    from backend import never_stuck as NS

    row = X.new_task(c, ANA, "Write the launch note")
    said = H.say(
        c,
        BUILDER,
        REVIEWER,
        "The draft is in the folder.",
        conversation_id=row["conversation_id"],
        refs={"task": row["id"]},
    )
    job = c.execute("SELECT id FROM jobs WHERE message_id=?", (said["id"],)).fetchone()
    assert not task_wakes.may_start(c, said)
    if job:
        assert _state(c, job[0]) == "canceled"
    NS.check(c, H.shift(H.now(), minutes=30))
    assert _queued(c, row["id"]) == []
    assert H.message(c, said["id"])


def test_a_quiet_message_whose_job_was_queued_is_held_like_any_other(c, general):
    """Quiet keeps a message from queueing a run; it never lets a run that was queued anyway (a deferred delivery's
    deadline, delivery._fire) past the turn."""
    row = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)
    c.execute("UPDATE jobs SET state='canceled' WHERE state='queued'")
    E.reassign(c, row["id"], ANA, ANA)  # a person's task now: the builder has no turn
    quiet = H.new_id()
    c.execute(
        "INSERT INTO messages (id, conversation_id, sender_id, recipient_id, kind, body, refs, created_at) "
        "VALUES (?,?,?,?,'notice','The build went green.',?,?)",
        (quiet, row["conversation_id"], H.TICO_ACTOR, BUILDER, H._dump({"task": row["id"], "quiet": True}), H.now()),
    )
    c.execute("INSERT INTO jobs(id,message_id,bot_id,created_at) VALUES(?,?,?,?)", (quiet, quiet, "builder", H.now()))
    assert not task_wakes.may_start(c, quiet) and _state(c, quiet) == "canceled"


@pytest.mark.parametrize("via", ["", "assistant"])
def test_a_persons_own_message_on_a_snoozed_task_starts_a_run(c, general, monkeypatch, via):
    """A person wrote on a snoozed task, or the Assistant did in their name, and Tico carries it to the bot:
    their words get an answer, at the claim's first check (execution.job_refusal) as in may_start. Only the seven
    runs need a person's own hand; lifting a snooze is theirs in their name too."""
    from backend import execution
    from backend import task_engine as E
    from backend.enqueue import enqueue

    monkeypatch.setattr(execution, "job_message_readable", lambda conn, bot, message: True)
    row = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)
    E.snooze(c, row["id"], ANA)
    said, carrier = H.new_id(), H.new_id()
    c.execute(
        "INSERT INTO messages (id, conversation_id, sender_id, recipient_id, kind, body, refs, created_at) "
        "VALUES (?,?,?,?,'say','Is the note ready?',?,?)",
        (said, row["conversation_id"], ANA, BUILDER, H._dump({"via": via} if via else {}), H.now()),
    )
    refs = H._dump(
        {"carries": said, "wake": "thread", "reason": "mention", "from": ANA, **({"via": via} if via else {})}
    )
    c.execute(
        "INSERT INTO messages (id, conversation_id, sender_id, recipient_id, kind, body, refs, created_at) "
        "VALUES (?,?,?,?,'notice','Is the note ready?',?,?)",
        (carrier, row["conversation_id"], H.TICO_ACTOR, BUILDER, refs, H.now()),
    )
    enqueue(c, {"id": carrier, "sender_id": H.TICO_ACTOR, "recipient_id": BUILDER, "refs": refs, "created_at": H.now()})
    job = dict(c.execute("SELECT * FROM jobs WHERE id=?", (carrier,)).fetchone())
    assert task_wakes.may_start(c, carrier)
    assert execution.job_refusal(c, job, {}, set(), set()) is None


def _start(company, c, message_id):
    """The claim's preparation of a queued job (execution.Execution.start_claimed), as `claim` calls it in its write."""
    from backend.execution import Execution

    job = c.execute("SELECT id, message_id, bot_id FROM jobs WHERE id=?", (message_id,)).fetchone()
    row = {"id": job[0], "message_id": job[1], "bot_id": job[2], "generation": 1}
    return Execution(company, None).start_claimed(c, None, None, None, row)


def test_a_claim_starts_no_run_the_engine_holds_and_the_check_takes_the_task_on(company, c, general, monkeypatch):
    """The claim asks may_start in its own write: a refused wake is canceled and nothing is leased."""
    from backend import execution

    # Whether the bot may read the message is the claim's check before this one, and not what is tested here.
    monkeypatch.setattr(execution, "job_message_readable", lambda conn, bot, message: True)

    other = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)
    stray = task_wakes.add(c, other, REVIEWER, other["visit"], "Look at this.", wake_key=f"{other['id']}:stray")
    assert _start(company, c, stray)["attempt"] is None  # the reviewer has no turn on that task
    assert _state(c, stray) == "canceled"
    assert c.execute("SELECT COUNT(*) FROM attempts WHERE job_id=?", (stray,)).fetchone()[0] == 0


def _carrier(c, task_id, bot, by):
    """A bot's post in a chat naming the task, and Tico's carrier of it to `bot` (threads._carrier): the carrier
    names no task itself, only the message it carries, and its chat is no task's."""
    from backend.enqueue import enqueue

    chat = H._pair_conversation(c, by, bot, "chat")["id"]
    post = H.new_id()
    c.execute(
        "INSERT INTO messages (id, conversation_id, sender_id, recipient_id, kind, body, refs, created_at) "
        "VALUES (?,?,?,?,'say','The launch note needs a footer.',?,?)",
        (post, chat, by, bot, H._dump({"task": task_id}), H.now()),
    )
    carrier, refs = H.new_id(), H._dump({"carries": post, "wake": "thread", "reason": "mention", "from": by})
    c.execute(
        "INSERT INTO messages (id, conversation_id, sender_id, recipient_id, kind, body, refs, created_at) "
        "VALUES (?,?,?,?,'notice','The launch note needs a footer.',?,?)",
        (carrier, chat, H.TICO_ACTOR, bot, refs, H.now()),
    )
    enqueue(c, {"id": carrier, "sender_id": H.TICO_ACTOR, "recipient_id": bot, "refs": refs, "created_at": H.now()})
    assert _state(c, carrier) == "queued" and H.conversation(c, chat).get("task_id") is None
    return carrier


def test_a_carrier_of_a_bots_post_about_a_snoozed_task_never_starts(c, general):
    from backend import task_engine as E

    row = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)
    E.snooze(c, row["id"], ANA)
    held = _carrier(c, row["id"], BUILDER, REVIEWER)
    assert task_wakes.message_task(c, held) == row["id"]  # the task of the message it carries
    assert not task_wakes.may_start(c, held) and _state(c, held) == "canceled"


def test_a_run_whose_task_changed_between_its_claim_and_its_start_never_starts(api):
    """The claim let the run through; then, before its computer started it, the task was snoozed, closed, handed to a
    person. The start asks the engine again (task_wakes.may_start, its own lease not counted):
    `started` is refused as a wait, the computer's next ask for a place is told to stop, and the run it then reports
    interrupted settles as skipped, its job canceled rather than queued again."""
    from backend import task_engine as E
    from backend.tests.helpers.api import assign, claim, post, ready, runner

    machine = runner(api, "ana")
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    token = machine["token"]
    changes = {
        "snoozed": lambda c, row: E.snooze(c, row["id"], ANA),
        "closed": lambda c, row: E.move(c, row["id"], E.CLOSED, ANA, "Not needed"),
        "owned by a person": lambda c, row: E.reassign(c, row["id"], ANA, ANA),
    }
    for change, made in changes.items():
        tid = post(api, "tasks", {"owner": "ops", "title": "Plan the week " + change, "body": "Draft it."})["id"]
        attempt = claim(api, machine)
        aid = attempt["id"]
        with api.app.state.store.transaction() as c:
            job = c.execute("SELECT job_id FROM attempts WHERE id=?", (aid,)).fetchone()[0]
            assert task_wakes.may_start(c, job, attempt=aid), change  # claimed with the engine's leave
            made(c, E.task(c, tid))
        refused = post(api, f"attempts/{aid}/started", {"thread_id": "t-" + aid}, token, expected=409)
        assert refused["error"]["code"] == "start_wait", change
        assert post(api, f"attempts/{aid}/start-place", {}, token).get("stop") is True, change
        post(api, f"attempts/{aid}/complete", {"outcome": "interrupted", "last_seq": 0}, token)
        with api.app.state.store.read() as c:
            ran = c.execute("SELECT state, started_at FROM attempts WHERE id=?", (aid,)).fetchone()
            assert ran[1] is None, change  # it never started
            assert c.execute("SELECT state FROM jobs WHERE id=?", (job,)).fetchone()[0] == "canceled", change
            assert not c.execute("SELECT 1 FROM jobs WHERE state='queued' AND bot_id='ops'").fetchone(), change


def test_a_refused_start_stays_refused_for_its_lease_even_once_the_task_wants_it_again(api):
    """`started` was refused (the task was snoozed after the claim). The snooze ends before the computer asks again:
    the refusal is on record, so its lease never starts. `started` is refused again, renew and start-place say stop,
    and the run it reports interrupted settles as skipped, its job canceled and not handed back. A fresh wake, on a new
    lease, is what runs."""
    from backend import task_engine as E
    from backend.tests.helpers.api import assign, claim, post, ready, runner

    machine = runner(api, "ana")
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    token = machine["token"]
    tid = post(api, "tasks", {"owner": "ops", "title": "Plan the week", "body": "Draft it."})["id"]
    aid = claim(api, machine)["id"]
    with api.app.state.store.transaction() as c:
        job = c.execute("SELECT job_id FROM attempts WHERE id=?", (aid,)).fetchone()[0]
        E.snooze(c, tid, ANA)
    refused = post(api, f"attempts/{aid}/started", {"thread_id": "t-" + aid}, token, expected=409)
    assert refused["error"]["code"] == "start_wait"
    with api.app.state.store.transaction() as c:
        E.unsnooze(c, tid, ANA)
        c.execute("UPDATE jobs SET state='canceled' WHERE state='queued' AND id<>?", (job,))
        place = c.execute("SELECT start_until FROM start_places WHERE attempt_id=?", (aid,)).fetchone()
        assert place is None or place[0] is None  # its place was let go with the refusal
    assert post(api, f"attempts/{aid}/renew", {}, token).get("stop") is True
    assert post(api, f"attempts/{aid}/start-place", {}, token).get("stop") is True
    again = post(api, f"attempts/{aid}/started", {"thread_id": "t-" + aid}, token, expected=409)
    assert again["error"]["code"] == "start_wait"
    post(api, f"attempts/{aid}/complete", {"outcome": "interrupted", "last_seq": 0}, token)
    with api.app.state.store.read() as c:
        assert c.execute("SELECT started_at FROM attempts WHERE id=?", (aid,)).fetchone()[0] is None
        assert c.execute("SELECT state FROM jobs WHERE id=?", (job,)).fetchone()[0] == "canceled"  # skipped
    with api.app.state.store.transaction() as c:
        row = E.task(c, tid)
        task_wakes.add(c, row, "bot:ops", row["visit"], "Carry on.", wake_key=f"{tid}:fresh")
    fresh = claim(api, machine)["id"]
    assert fresh != aid
    assert post(api, f"attempts/{fresh}/started", {"thread_id": "t-" + fresh}, token)["started"] is True


def test_a_waiting_run_no_longer_wanted_is_told_to_stop_by_a_renewal_that_only_reads(api):
    """A fresh lease is renewed from a read snapshot. Another write lands after the snapshot began: the renewal still
    answers stop, where a write of its own there was refused as "database is locked" and the computer got a 503."""
    from backend import task_engine as E
    from backend.auth import Identity
    from backend.tests.helpers.api import assign, claim, post, ready, runner

    machine = runner(api, "ana")
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    tid = post(api, "tasks", {"owner": "ops", "title": "Plan the week", "body": "Draft it."})["id"]
    aid = claim(api, machine)["id"]
    post(api, f"attempts/{aid}/start-place", {"waiting": "pre-start requirements"}, machine["token"])
    store, execution = api.app.state.store, api.app.state.execution
    with store.transaction() as c:
        E.snooze(c, tid, ANA)
    who = Identity("runner:" + machine["runner_id"], "runner", runner_id=machine["runner_id"])
    with store.read_transaction() as c:
        c.execute("SELECT count(*) FROM jobs").fetchone()  # the snapshot begins
        with store.transaction() as other:
            other.execute("UPDATE jobs SET created_at=created_at")
        assert execution.renew(c, who, aid, if_fresh=True)["stop"] is True


def test_a_live_run_on_one_task_never_hides_a_lost_wake_on_another_in_the_same_conversation(c, general):
    """Two open tasks share a conversation. The builder's live run on the footer task is not a run on the launch note:
    the note's wake that never ran is lost, and the never-stuck check wakes the builder for it again."""
    from backend import never_stuck as NS
    from backend import task_engine as E

    first = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)
    second = X.new_task(c, ANA, "Fix the footer", assignee=BUILDER)
    c.execute("UPDATE tasks SET conversation_id=? WHERE id=?", (first["conversation_id"], second["id"]))
    c.execute(
        "UPDATE messages SET conversation_id=? WHERE wake_key LIKE ?", (first["conversation_id"], second["id"] + ":%")
    )
    X.ran(c, second["id"], BUILDER, state="running")  # under way on the footer, its lease renewed
    c.execute(
        "UPDATE attempts SET finished_at=NULL, lease_until=? WHERE task_id=?",
        (H.shift(H.now(), minutes=5), second["id"]),
    )
    c.execute(
        "UPDATE jobs SET state='running' WHERE attempt_id IN (SELECT id FROM attempts WHERE task_id=?)", (second["id"],)
    )
    c.execute("UPDATE jobs SET state='canceled' WHERE state='queued'")  # the launch note's start never ran: lost
    first, second = E.task(c, first["id"]), E.task(c, second["id"])
    assert task_wakes.live_run(c, second, BUILDER) and not task_wakes.live_run(c, first, BUILDER)
    NS.check(c, H.shift(H.now(), seconds=10))
    assert _queued(c, first["id"]) == [BUILDER]  # woken again for the note


def test_a_live_run_that_names_the_task_from_another_conversation_is_on_the_task(c, general):
    """A schedule's notice about the task sits in the bot's own chat, not the task's: its live run names the task,
    is the bot being on it, read from the pass's one read of live runs."""
    row = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)
    c.execute("UPDATE jobs SET state='canceled' WHERE state='queued'")
    chat = H._pair_conversation(c, H.TICO_ACTOR, BUILDER, "chat")["id"]
    assert chat != row["conversation_id"]
    notice, run = H.new_id(), H.new_id()
    c.execute(
        "INSERT INTO messages (id, conversation_id, sender_id, recipient_id, kind, body, refs, created_at) "
        "VALUES (?,?,?,?,'notice','Scheduled occurrence absorbed.',?,?)",
        (notice, chat, H.TICO_ACTOR, BUILDER, H._dump({"task": row["id"], "wake": "occurrence"}), H.now()),
    )
    c.execute(
        "INSERT INTO jobs(id,message_id,bot_id,created_at,state) VALUES(?,?,?,?,'running')",
        (notice, notice, "builder", H.now()),
    )
    c.execute(
        "INSERT INTO attempts (id, job_id, bot_id, runner_id, generation, token_hash, state, lease_until, created_at, "
        "started_at, message_id, task_id) VALUES (?,?,?,'r1',1,?,'running',?,?,?,?,?)",
        (run, notice, "builder", run, H.shift(H.now(), minutes=5), H.now(), H.now(), notice, row["id"]),
    )
    task_wakes.started(c, run)
    c.execute("UPDATE jobs SET attempt_id=? WHERE id=?", (run, notice))
    from backend import task_engine as E

    row = E.task(c, row["id"])
    live = task_wakes.live_bots(c)
    assert task_wakes.live_run(c, row, BUILDER, live=live)  # and the bot is on it
    assert task_wakes.live_run(c, row, BUILDER)


def _chat_run(c, conversation_id, bot):
    """A run of `bot` on a message in a conversation that names no task: a person wrote to it there."""
    message, run = H.new_id(), H.new_id()
    c.execute(
        "INSERT INTO messages (id, conversation_id, sender_id, recipient_id, kind, body, refs, created_at) "
        "VALUES (?,?,?,?,'say','Any news?','{}',?)",
        (message, conversation_id, ANA, bot, H.now()),
    )
    c.execute(
        "INSERT INTO attempts (id, bot_id, created_at, started_at, finished_at, state, message_id) "
        "VALUES (?,?,?,?,?,'completed',?)",
        (run, H.actor_id(bot), H.now(), H.now(), H.now(), message),
    )
    return message


def test_agent_ops_may_start_another_bots_task_and_other_bots_may_not(api, monkeypatch):
    """Agent Ops starts another bot's stalled task now (run-now); another bot may not."""
    task = post(api, "tasks", {"owner": "cpo", "title": "Write the pricing brief", "body": "x"})
    monkeypatch.setattr(H, "FLEET_MAINTAINER", "ops")
    token = bot_token(api, "ops")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE jobs SET state='completed' WHERE bot_id='cpo'")
    r = api.post(f"/api/v2/tasks/{task['id']}/run-now", json={}, headers=headers(token))
    assert r.status_code == 200 and r.json()["queued"] is True, r.text
    monkeypatch.setattr(H, "FLEET_MAINTAINER", "botops")
    assert api.post(f"/api/v2/tasks/{task['id']}/run-now", json={}, headers=headers(token)).status_code == 403


def test_run_now_on_a_snoozed_task_ends_the_snooze_in_the_pressers_name_and_runs_it(api):
    """Tico Team, Nov 11: Run now on a snoozed task answered queued false and left it snoozed, so nothing ran."""
    task = post(api, "tasks", {"owner": "cpo", "title": "Write the pricing brief", "body": "x"})
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE jobs SET state='completed' WHERE bot_id='cpo'")
    post(api, f"tasks/{task['id']}/snooze", {"until": "2099-01-05", "why": "After the release"})
    out = post(api, f"tasks/{task['id']}/run-now", {})
    assert out["queued"] is True and out["task"]["snooze"] is None
    with api.app.state.store.transaction() as c:
        assert c.execute("SELECT ended_by_id FROM snoozes WHERE task_id=?", (task["id"],)).fetchone()[0] == "human:ana"
        (message,) = c.execute("SELECT message_id FROM jobs WHERE bot_id='cpo' AND state='queued'").fetchall()
        assert task_wakes.may_start(c, message[0])  # the engine lets the run start
