"""A claim's failure stays with its cause: one job, one bot or the storage. Every held run comes back on its own.

The claim checks each candidate job and prepares the one it hands out (backend/execution.py). An error in a job's own
checks or start belongs to that job: its writes are rolled back, its traceback is logged once, and the job is held
(a claim_error hold on it, bot_stops.hold_job) for a wait that doubles with each failed try, up to 50 minutes. An error in a bot's own check (its
budget or back-off) passes that bot over for the rest of the claim and holds none of its runs; Health names the check
until one of its runs starts. A claim holds at most CLAIM_HOLDS jobs. A team's default and a storage error fail it.
"""

import json
import sqlite3

import pytest

from backend import (
    batch_work,
    bot_stops,
    delivery,
    execution,
    gateway_connection,
    health,
    holds,
    maintenance_health,
    providers,
    read_cache,
    read_deps,
    run_failures,
    task_privacy as privacy,
    turn_budgets,
    wake_presets,
)
from backend import runner_online
from backend.store import H
from backend.tests.helpers.api import assign, claim, expire, get, headers, post, ready, runner, setup_attempt
from backend.tests.helpers.execution_review import stop_partway
from backend.tests.helpers.held_runs import task_held
from backend.tests.helpers.run_failures import at, complete, setup as budget_setup


@pytest.fixture(autouse=True)
def fresh_logs():
    """A row's failure is logged once an hour (batch_work.report), and job ids start again in each test's database."""
    batch_work._logged.clear()


# A job with its claim hold, as the pages read it: `held` while its wait runs (holds.CLAIM_HELD), and the open
# claim_error hold's reason, Needs-you item, count and wait.
HOLD_COLUMNS = (
    "(h.id IS NOT NULL AND h.until_at>?) AS held,h.reason AS hold_reason,h.upkeep_task_id AS hold_task_id,"
    "coalesce(h.streak,0) AS hold_streak,h.until_at AS hold_until"
)
HOLD_JOIN = (
    "LEFT JOIN holds h ON h.kind='claim_error' AND h.holdable_type='job' AND h.holdable_id=j.id "
    "AND h.released_at IS NULL"
)


def jobs_of(api, bot):
    with api.app.state.store.read() as c:
        return [
            dict(r)
            for r in c.execute(
                f"SELECT j.id,j.state,{HOLD_COLUMNS},j.attempt_id FROM jobs j {HOLD_JOIN} "
                "WHERE j.bot_id=? ORDER BY j.created_at,j.id",
                (H.now(), bot),
            )
        ]


def task_jobs(api, task_id):
    """ops's jobs for one task, oldest first, with the Needs-you item a claim hold filed."""
    with api.app.state.store.read() as c:
        return [
            dict(r)
            for r in c.execute(
                f"SELECT j.id,j.state,{HOLD_COLUMNS} FROM jobs j JOIN messages m ON m.id=j.message_id "
                f"JOIN conversations cv ON cv.id=m.conversation_id {HOLD_JOIN} "
                f"WHERE j.bot_id='ops' AND {H.MESSAGE_TASK_SQL}=? ORDER BY j.created_at,j.id",
                (H.now(), task_id),
            )
        ]


def hold_of(api, job_id):
    with api.app.state.store.read() as c:
        return dict(
            c.execute(
                f"SELECT j.state,{HOLD_COLUMNS} FROM jobs j {HOLD_JOIN} WHERE j.id=?", (H.now(), job_id)
            ).fetchone()
        )


def wait_ends(api, monkeypatch, job_id):
    """The clock moves to just after the job's wait."""
    at(monkeypatch, api, H.shift(hold_of(api, job_id)["hold_until"], seconds=1))


def raising_for_ops(monkeypatch):
    """Every job of ops raises as its checks run: an error that belongs to that work."""
    checked = execution.job_refusal

    def raising(c, row, *args, **kwargs):
        if row["bot"] == "ops":
            raise RuntimeError("the export's state cannot be read")
        return checked(c, row, *args, **kwargs)

    monkeypatch.setattr(execution, "job_refusal", raising)


def bot_check_raising(monkeypatch, module, name, bot):
    """`module.name`, a check of one bot's state (its budget or back-off), raises for `bot` alone. Returns the calls."""
    real = getattr(module, name)
    calls = []

    def raising(c, checked_bot, *args, **kwargs):
        if checked_bot == bot:
            calls.append(checked_bot)
            raise RuntimeError(f"{bot}'s {name} cannot be read")
        return real(c, checked_bot, *args, **kwargs)

    monkeypatch.setattr(module, name, raising)
    return calls


def held_refresh(api, monkeypatch):
    """ops has one task whose job raises in its checks: one claim holds it and files the bot's Needs-you item."""
    machine = runner(api, "ana")
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    with api.app.state.store.transaction() as c:
        task_id = H.task_create(c, H.TICO_ACTOR, "Refresh the export", "Refresh it.", H.bot_actor("ops"), lint=False)[
            "id"
        ]
    raising_for_ops(monkeypatch)
    assert claim(api, machine) is None
    return machine, task_id


def item_status(api, task_id):
    with api.app.state.store.read() as c:
        return dict(H.task(c, task_id))["status"]


def two_bots_with_chats(api, machine):
    """ops's chat is created first and dated earlier, so its job is the one a claim considers first."""
    assign(api, machine, "ops")
    assign(api, machine, "cpo")
    ready(api, machine, ["ops", "cpo"])
    post(api, "chat/ops", {"text": "Look at the export."})
    post(api, "chat/cpo", {"text": "Look at the pricing."})
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE jobs SET created_at=? WHERE bot_id='ops'", (H.shift(H.now(), minutes=-5),))


def test_a_job_whose_checks_raise_is_held_and_the_claim_hands_out_the_next_bots_job(api, monkeypatch, caplog):
    machine = runner(api, "ana")
    two_bots_with_chats(api, machine)
    raised = []
    checked = execution.job_refusal

    def refusing(c, row, *args, **kwargs):
        if row["bot_id"] == "ops":
            raised.append(row["id"])
            raise RuntimeError("the export's state cannot be read")
        return checked(c, row, *args, **kwargs)

    monkeypatch.setattr(execution, "job_refusal", refusing)

    turn = claim(api, machine)
    assert turn["bot"] == "cpo"
    [bad] = jobs_of(api, "ops")
    assert (bad["held"], bad["hold_reason"], bad["state"]) == (1, bot_stops.CLAIM_REASON, "queued")
    assert raised == [bad["id"]]
    tracebacks = [r for r in caplog.records if r.exc_info and f"claim failed for {bad['id']}" in r.getMessage()]
    assert len(tracebacks) == 1

    # Held, the job is not evaluated again by the next claim, and Health names it.
    assert claim(api, machine) is None
    assert raised == [bad["id"]]
    store = api.app.state.store
    with store.transaction() as c:
        assert "claim_failed" in {f["check_id"] for f in maintenance_health.findings(c, store.settings)}

    # The owner's release queues it again. It raises again, so it is held again, and its traceback is not logged twice.
    post(api, "bots/ops/release", {})
    assert jobs_of(api, "ops")[0]["held"] == 0
    assert claim(api, machine) is None
    assert raised == [bad["id"], bad["id"]]
    assert jobs_of(api, "ops")[0]["held"] == 1
    assert len([r for r in caplog.records if r.exc_info and f"claim failed for {bad['id']}" in r.getMessage()]) == 1


def test_the_writes_a_failing_job_made_before_its_error_are_rolled_back(api, monkeypatch):
    machine = runner(api, "ana")
    two_bots_with_chats(api, machine)
    handed_out = gateway_connection.hand_out

    def failing(c, aid, config):
        if c.execute("SELECT bot_id FROM attempts WHERE id=?", (aid,)).fetchone()[0] == "ops":
            raise RuntimeError("the runtime configuration cannot be built")
        return handed_out(c, aid, config)

    monkeypatch.setattr(gateway_connection, "hand_out", failing)

    turn = claim(api, machine)
    assert turn["bot"] == "cpo"
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM attempts WHERE bot_id='ops'").fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM attempts WHERE bot_id='ops'").fetchone()[0] == 0
    [bad] = jobs_of(api, "ops")
    assert (bad["state"], bad["attempt_id"], bad["held"]) == ("queued", None, 1)
    [good] = jobs_of(api, "cpo")
    assert (good["state"], good["attempt_id"]) == ("leased", turn["id"])


def test_a_moved_input_that_failed_on_the_old_upsert_is_held_and_other_bots_still_claim(api, monkeypatch):
    """A moved input whose upsert fails once the history sweep has indexed the earlier run: fold_behind's upsert on it
    raises. The upsert is put back here at the point fold_behind writes; the job it fails for is held, and a second
    bot's job is handed out in the same claim."""
    machine, attempt, task_id, _ = task_held(api)
    store = api.app.state.store
    with store.transaction() as c:
        # Tico's notice on the task queues behind the stopped run.
        H._wake(c, H.task(c, task_id), "bot:ops", "VERDICT: changes PR #12 head " + "a" * 40, {"wake": "update"})
        verdict = c.execute(
            "SELECT m.id FROM jobs j JOIN messages m ON m.id=j.message_id WHERE j.bot_id='ops' "
            "AND j.state='queued' AND m.body LIKE 'VERDICT:%'"
        ).fetchone()[0]
        c.execute("INSERT INTO attempt_inputs VALUES(?,?,?)", (attempt["id"], verdict, H.now()))
        cpo_task = H.task_create(c, H.TICO_ACTOR, "Price list", "Check the list.", H.bot_actor("cpo"), lint=False)["id"]
        H.task_comment(c, H.TICO_ACTOR, cpo_task, "The pricing numbers are in.")
    with store.read() as conn:
        read_deps.sweep(conn)
    post(
        api,
        f"jobs/{attempt['job_id']}/reconcile",
        {
            "run_id": attempt["id"],
            "decision": "resume",
            "note": "Nothing was pushed yet; carry on from the build.",
            "acknowledge_uncertain_effects": True,
        },
    )
    assign(api, machine, "cpo")
    ready(api, machine, ["ops", "cpo"])

    recorded = privacy.record_moved_input

    def old_upsert(c, prior_attempt, aid, queued):
        recorded(c, prior_attempt, aid, queued)
        c.execute(
            "INSERT INTO attempt_inputs VALUES(?,?,?) ON CONFLICT(message_id) DO UPDATE SET "
            "attempt_id=excluded.attempt_id,acked_at=excluded.acked_at",
            (aid, queued["id"], H.now()),
        )

    monkeypatch.setattr(privacy, "record_moved_input", old_upsert)

    # The claim passes over the held run within the same call, handing out the bot's next job, and the claim after
    # it reaches cpo, whose work the held run never blocked.
    turn = claim(api, machine)
    assert turn is not None and turn["job_id"] != attempt["job_id"]
    assert (claim(api, machine) or {}).get("bot") == "cpo"
    [held] = [j for j in jobs_of(api, "ops") if j["id"] == attempt["job_id"]]
    assert (held["held"], held["hold_reason"], held["state"]) == (1, bot_stops.CLAIM_REASON, "queued")
    assert held["attempt_id"] == attempt["id"]
    with store.read() as c:
        error = c.execute(
            "SELECT detail FROM events WHERE action='job.claim_failed' AND target=?", (attempt["job_id"],)
        ).fetchone()
        assert error and json.loads(error[0])["error"] == "IntegrityError"
        # The held job's preparation was rolled back: it made no attempt of its own.
        assert c.execute("SELECT count(*) FROM attempts WHERE job_id=?", (attempt["job_id"],)).fetchone()[0] == 1
        assert any("could not start this run" in note["body"] for note in H.task_comments(c, task_id))


def test_an_error_outside_the_candidate_still_fails_the_claim(api, monkeypatch):
    machine = runner(api, "ana")
    two_bots_with_chats(api, machine)

    def broken(*args, **kwargs):
        raise RuntimeError("the company's turn state cannot be read")

    monkeypatch.setattr(execution.org_turns, "observe", broken)

    with pytest.raises(RuntimeError):
        claim(api, machine)
    assert all(not job["held"] for job in jobs_of(api, "ops") + jobs_of(api, "cpo"))


def test_a_storage_error_in_a_job_check_stops_the_claim_instead_of_holding_the_job(api, monkeypatch):
    machine = runner(api, "ana")
    two_bots_with_chats(api, machine)

    def full_disk(c, row, *args, **kwargs):
        if row["bot_id"] == "ops":
            error = sqlite3.OperationalError("database or disk is full")
            error.sqlite_errorcode = sqlite3.SQLITE_FULL
            raise error
        return checked(c, row, *args, **kwargs)

    checked = execution.job_refusal
    monkeypatch.setattr(execution, "job_refusal", full_disk)

    # A full disk answers the claim with a retryable 503 (the app's storage handler), and holds nothing.
    answer = api.post("/api/v2/jobs/claim", json={"bot": None, "start_places": True}, headers=headers(machine["token"]))
    assert answer.status_code == 503, answer.text
    assert answer.json()["error"]["code"] == "storage_unavailable" and answer.json()["error"]["retryable"] is True
    assert [job["held"] for job in jobs_of(api, "ops")] == [0]


def test_a_task_gets_no_second_job_while_its_held_job_waits(api, monkeypatch):
    machine, task_id = held_refresh(api, monkeypatch)
    assert [(job["state"], job["held"]) for job in task_jobs(api, task_id)] == [("queued", 1)]
    assert claim(api, machine) is None
    assert [job["held"] for job in task_jobs(api, task_id)] == [1]


def test_release_frees_a_held_job_another_path_canceled_and_closes_its_item(api, monkeypatch):
    """Archiving a bot cancels its queued jobs, held ones too: each one's hold ends with it (the holds_job_ends trigger).
    Release still closes the Needs-you item they filed, so no item waits on a job that can no longer run."""
    machine, task_id = held_refresh(api, monkeypatch)
    held = task_jobs(api, task_id)[0]
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE jobs SET state='canceled' WHERE bot_id='ops' AND state='queued'")
        ended = c.execute("SELECT released_how FROM holds WHERE kind='claim_error' AND holdable_id=?", (held["id"],))
        assert [r[0] for r in ended] == ["moot"]
    assert post(api, "bots/ops/release", {})["released"]["claim"] == 0
    assert item_status(api, held["hold_task_id"]) not in H.ACTIVE_STATUSES
    assert [(job["state"], job["held"]) for job in task_jobs(api, task_id)] == [("canceled", 0)]


def _cancel_by_suppress_notice(c, job_id, task_id):
    execution.suppress_notice(c, dict(c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()), task_id, "x")


def _cancel_by_drop_jobs(c, job_id, task_id):
    delivery._drop_jobs(c, H, [job_id], "Its deadline passed.")


@pytest.mark.parametrize("cancel", [_cancel_by_suppress_notice, _cancel_by_drop_jobs], ids=["suppress", "drop_jobs"])
def test_a_held_run_canceled_as_no_longer_needed_closes_its_needs_you_item(api, monkeypatch, cancel):
    """Each caller cancels the job before it clears the claim: the run's end released the hold already
    (holds_job_ends), and the item still closes."""
    machine, task_id = held_refresh(api, monkeypatch)
    held = task_jobs(api, task_id)[0]
    assert item_status(api, held["hold_task_id"]) == "open"
    with api.app.state.store.transaction() as c:
        cancel(c, held["id"], task_id)
        ended = c.execute("SELECT released_how FROM holds WHERE kind='claim_error' AND holdable_id=?", (held["id"],))
        assert [r[0] for r in ended] == ["moot"]
    assert item_status(api, held["hold_task_id"]) not in H.ACTIVE_STATUSES
    assert [(job["state"], job["held"]) for job in task_jobs(api, task_id)] == [("canceled", 0)]


def test_a_canceled_run_keeps_its_bots_item_open_while_another_held_run_names_it(api, monkeypatch):
    machine, task_id = held_refresh(api, monkeypatch)
    with api.app.state.store.transaction() as c:
        other = H.task_create(c, H.TICO_ACTOR, "Refresh the log", "Refresh it.", H.bot_actor("ops"), lint=False)["id"]
    assert claim(api, machine) is None  # its job raises too: held, naming the same item
    first, second = task_jobs(api, task_id)[0], task_jobs(api, other)[0]
    assert first["hold_task_id"] == second["hold_task_id"]
    with api.app.state.store.transaction() as c:
        _cancel_by_drop_jobs(c, first["id"], task_id)
    assert item_status(api, first["hold_task_id"]) == "open"


def test_the_hourly_pass_closes_the_item_of_held_runs_that_all_ended_another_way(api, monkeypatch):
    """Archiving an agent, deleting a message and closing a task cancel a queued run without a word to its item."""
    machine, task_id = held_refresh(api, monkeypatch)
    with api.app.state.store.transaction() as c:
        other = H.task_create(c, H.TICO_ACTOR, "Refresh the log", "Refresh it.", H.bot_actor("ops"), lint=False)["id"]
    assert claim(api, machine) is None  # its job raises too: held, naming the same item
    first, second = task_jobs(api, task_id)[0], task_jobs(api, other)[0]
    item = first["hold_task_id"]
    assert item == second["hold_task_id"]
    for job, status in ((first, "open"), (second, "closed")):  # it stays while one of its runs is still held
        with api.app.state.store.transaction() as c:
            c.execute("UPDATE jobs SET state='canceled' WHERE id=?", (job["id"],))
        assert item_status(api, item) == "open"
        with api.app.state.store.transaction() as c:
            bot_stops.close_ended_items(c)
        assert item_status(api, item) == status


def test_a_held_run_that_starts_and_finishes_leaves_no_hold_and_its_item_closed(api, monkeypatch):
    machine, task_id = held_refresh(api, monkeypatch)
    [job] = task_jobs(api, task_id)
    monkeypatch.undo()  # the job's checks work again
    wait_ends(api, monkeypatch, job["id"])
    attempt = claim(api, machine)
    assert attempt["job_id"] == job["id"]
    complete(api, machine, attempt)
    with api.app.state.store.read() as c:
        assert c.execute("SELECT state FROM jobs WHERE id=?", (job["id"],)).fetchone()[0] == "completed"
        ended = c.execute("SELECT released_how FROM holds WHERE kind='claim_error' AND holdable_id=?", (job["id"],))
        assert [r[0] for r in ended] == ["probe_passed"]
    assert item_status(api, job["hold_task_id"]) not in H.ACTIVE_STATUSES


def test_a_start_retry_never_hands_out_an_obsolete_notice(api, monkeypatch):
    machine = runner(api, "ana")
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    store = api.app.state.store
    post(api, "chat/ops", {"text": "Look at the export."})
    with store.read() as c:
        person_job = c.execute(
            "SELECT j.id FROM jobs j JOIN messages m ON m.id=j.message_id "
            "WHERE j.bot_id='ops' AND m.sender_id LIKE 'human:%'"
        ).fetchone()[0]
    with store.transaction() as c:
        done = H.task_create(c, H.TICO_ACTOR, "Finished export", "Done.", H.bot_actor("ops"), lint=False)["id"]
        H.task_done(c, H.TICO_ACTOR, done, "Exported.")
        c.execute("UPDATE jobs SET state='canceled' WHERE bot_id='ops' AND state='queued' AND id<>?", (person_job,))
        conversation = H.task(c, done)["conversation_id"]
        # A claim's obsolete pass cancels a page of CLAIM_MAINTENANCE notices, so one is left queued for the retry.
        for n in range(execution.CLAIM_MAINTENANCE + 1):
            H.say(
                c,
                H.TICO_ACTOR,
                "bot:ops",
                f"PR #{n} checks passed",
                kind="notice",
                conversation_id=conversation,
                refs={"task": done, "trigger": "other", "wake": "update"},
            )
    with store.read() as c:
        assert c.execute("SELECT count(*) FROM jobs WHERE bot_id='ops' AND state='queued' AND held=0").fetchone()[
            0
        ] == (execution.CLAIM_MAINTENANCE + 2)
    handed_out = gateway_connection.hand_out

    def failing(c, aid, config):
        if c.execute("SELECT job_id FROM attempts WHERE id=?", (aid,)).fetchone()[0] == person_job:
            raise RuntimeError("the runtime configuration cannot be built")
        return handed_out(c, aid, config)

    monkeypatch.setattr(gateway_connection, "hand_out", failing)

    # The person's job fails to start and is held. The retry then finds the notice; the claim passes it over, so no
    # attempt starts for the bot.
    assert claim(api, machine) is None
    with store.read() as c:
        assert c.execute("SELECT count(*) FROM attempts WHERE bot_id='ops'").fetchone()[0] == 0
        assert c.execute("SELECT 1 FROM jobs WHERE id=? AND held=0", (person_job,)).fetchone()
    held = hold_of(api, person_job)
    assert (held["held"], held["hold_reason"]) == (1, bot_stops.CLAIM_REASON)


def test_a_bot_budget_refusal_holds_no_job_over_several_claims(api, monkeypatch):
    machine = budget_setup(api, monkeypatch, tasks=6)
    budget = get(api, "bots/ops/budget")
    post(api, "bots/ops/budget", {"turns_per_hour": 2, "expected_revision": budget["revision"]})
    for _ in range(2):
        complete(api, machine, claim(api, machine))
    for _ in range(3):
        assert claim(api, machine) is None
    assert get(api, "bots/ops/budget")["held"]
    assert [job for job in jobs_of(api, "ops") if job["held"]] == []


@pytest.mark.parametrize("check", ["budget", "back-off"])
def test_a_bot_check_that_raises_passes_its_bot_over_and_the_claim_hands_out_the_others(api, monkeypatch, check):
    """A bot's own budget or back-off check that cannot be read fails no claim: the claim passes that bot over and hands
    out another bot's run, and none of the bot's runs is held for it."""
    machine = runner(api, "ana")
    two_bots_with_chats(api, machine)
    if check == "budget":
        calls = bot_check_raising(monkeypatch, turn_budgets, "refusal", "ops")
    else:
        calls = bot_check_raising(monkeypatch, run_failures, "get", "ops")
    turn = claim(api, machine)
    assert turn["bot"] == "cpo"
    assert claim(api, machine) is None
    assert calls
    assert [(job["state"], job["held"]) for job in jobs_of(api, "ops")] == [("queued", 0)]


def test_a_bot_check_that_raises_is_logged_once_per_claim_and_named_in_health_until_its_run_starts(
    api, monkeypatch, caplog
):
    machine = runner(api, "ana")
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    for n in range(3):
        post(api, "chat/ops", {"text": f"Look at item {n}."})
    calls = bot_check_raising(monkeypatch, turn_budgets, "refusal", "ops")
    assert claim(api, machine) is None
    # The first of the bot's jobs raised; the claim passed the bot over for the rest of its scan.
    assert len(calls) == 1
    assert [job["held"] for job in jobs_of(api, "ops")] == [0, 0, 0]
    logged = [r for r in caplog.records if r.exc_info and "claim check failed for bot ops" in r.getMessage()]
    assert len(logged) == 1
    store = api.app.state.store
    with store.transaction() as c:
        [finding] = [f for f in maintenance_health.findings(c, store.settings) if f["check_id"] == "claim_check"]
    assert "RuntimeError" in finding["title"]

    # Once the back-off has passed, the check reads again: its next run starts, and the finding clears.
    monkeypatch.undo()
    at(monkeypatch, api, H.shift(H.now(), seconds=holds.CLAIM_CHECK.first + 1))
    assert claim(api, machine)["bot"] == "ops"
    with store.transaction() as c:
        assert "claim_check" not in {f["check_id"] for f in maintenance_health.findings(c, store.settings)}


def test_a_team_budget_default_that_raises_fails_the_claim_and_holds_no_job(api, monkeypatch):
    machine = budget_setup(api, monkeypatch, tasks=6)

    def unreadable(*args, **kwargs):
        raise RuntimeError("the team defaults cannot be read")

    monkeypatch.setattr(turn_budgets, "team", unreadable)
    for _ in range(3):
        with pytest.raises(RuntimeError):
            claim(api, machine)
    assert [job for job in jobs_of(api, "ops") if job["held"]] == []


def test_a_claim_holds_at_most_claim_holds_jobs_that_fail_to_start(api, monkeypatch):
    machine = runner(api, "ana")
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    total = execution.CLAIM_HOLDS + 2
    for n in range(total):
        post(api, "chat/ops", {"text": f"Look at item {n}."})
    starts = []

    def failing(c, aid, config):
        starts.append(aid)
        raise RuntimeError("the runtime configuration cannot be built")

    monkeypatch.setattr(gateway_connection, "hand_out", failing)

    assert claim(api, machine) is None
    assert len(starts) == execution.CLAIM_HOLDS
    assert sum(job["held"] for job in jobs_of(api, "ops")) == execution.CLAIM_HOLDS
    assert claim(api, machine) is None
    assert sum(job["held"] for job in jobs_of(api, "ops")) == total


def test_a_claim_holds_at_most_claim_holds_jobs_whose_checks_raise(api, monkeypatch, caplog):
    """A bot whose every job raises holds CLAIM_HOLDS of them in one claim, not the whole backlog; the next claim holds
    the next ones."""
    machine = runner(api, "ana")
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    total = 2 * execution.CLAIM_HOLDS + 1
    for n in range(total):
        post(api, "chat/ops", {"text": f"Look at item {n}."})
    raising_for_ops(monkeypatch)

    assert claim(api, machine) is None
    assert sum(job["held"] for job in jobs_of(api, "ops")) == execution.CLAIM_HOLDS
    logged = [r for r in caplog.records if r.exc_info and "claim failed for" in r.getMessage()]
    assert len(logged) == execution.CLAIM_HOLDS
    assert claim(api, machine) is None
    assert sum(job["held"] for job in jobs_of(api, "ops")) == 2 * execution.CLAIM_HOLDS


def test_a_provider_wide_start_error_holds_each_run_and_they_come_back_after_their_wait(api, monkeypatch):
    """Every run fails to start while the provider's runtime settings cannot be built: each is held. Once the settings
    work and the waits have ended, both bots' runs are handed out."""
    machine = runner(api, "ana")
    two_bots_with_chats(api, machine)
    broken = {"on": True}
    handed_out = gateway_connection.hand_out

    def hand_out(c, aid, config):
        if broken["on"]:
            raise RuntimeError("the provider's runtime settings cannot be built")
        return handed_out(c, aid, config)

    monkeypatch.setattr(gateway_connection, "hand_out", hand_out)
    assert claim(api, machine) is None
    held = {bot: [job for job in jobs_of(api, bot) if job["held"]] for bot in ("ops", "cpo")}
    assert len(held["ops"]) == len(held["cpo"]) == 1

    broken["on"] = False
    later = max(hold_of(api, job["id"])["hold_until"] for bot in held for job in held[bot])
    at(monkeypatch, api, H.shift(later, seconds=1))
    turns = [claim(api, machine), claim(api, machine)]
    assert {turn["bot"] for turn in turns} == {"ops", "cpo"}
    assert all(not job["held"] for bot in ("ops", "cpo") for job in jobs_of(api, bot))


def test_a_held_run_is_retried_after_each_wait_and_a_failure_doubles_the_next_one_up_to_50_minutes(api, monkeypatch):
    """A held run is retried when its wait ends. Each failed try renews its hold with a wait twice as long as the last,
    from a minute to 50 minutes (inside the hour the bot's session stays cached), under the one Needs-you item its first hold filed."""
    machine, task_id = held_refresh(api, monkeypatch)
    [job] = task_jobs(api, task_id)
    item = job["hold_task_id"]
    assert hold_of(api, job["id"])["hold_streak"] == 1
    for streak, wait in zip(range(2, 9), (120, 240, 480, 960, 1920, 3000, 3000)):
        wait_ends(api, monkeypatch, job["id"])
        when = H.now()
        assert claim(api, machine) is None
        held = hold_of(api, job["id"])
        assert (held["held"], held["hold_streak"]) == (1, streak)
        assert held["hold_until"] == H.shift(when, seconds=wait)
        assert held["hold_task_id"] == item
    assert item_status(api, item) in H.ACTIVE_STATUSES
    with api.app.state.store.read() as c:
        assert len([note for note in H.task_comments(c, task_id) if "could not start this run" in note["body"]]) == 1


@pytest.mark.parametrize("asker", ["bot:cpo", H.TICO_ACTOR])
def test_a_task_whose_words_link_something_its_agent_cannot_open_still_starts(api, asker):
    """An agent's own task was opened with a link to another agent's private task, by that agent or by a routine (whose
    words its first wake carries). The run is handed out without those words, and says so; refused whole, the task would
    never start."""
    machine = runner(api, "ana")
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    with api.app.state.store.transaction() as c:
        hidden = H.task_create(c, "bot:cpo", "Send an email", "To the landlord.", "bot:cpo", private=True, lint=False)
        words = f"Share the export, as in [Send an email](#/task/{hidden['id']})."
        task_id = H.task_create(c, asker, "Share the export", words, "bot:ops", private=True, lint=False)["id"]
    run = claim(api, machine)
    assert (run["task"]["id"], run["task"]["title"]) == (task_id, "Share the export")
    assert execution.ASK_LEFT_OUT in json.dumps([run["task"], run["message"]])
    assert hidden["id"] not in json.dumps(run)


def test_a_replayed_claim_leaves_out_the_words_its_agent_cannot_open_too(api):
    """The request is read after the claim's write, so its saved answer never holds the words: the computer's retry
    builds them again and checks them again."""
    machine = runner(api, "ana")
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    with api.app.state.store.transaction() as c:
        hidden = H.task_create(c, "bot:cpo", "Send an email", "To the landlord.", "bot:cpo", private=True, lint=False)
        words = f"Share the export, as in [Send an email](#/task/{hidden['id']})."
        H.task_create(c, "bot:cpo", "Share the export", words, "bot:ops", private=True, lint=False)
    first = claim(api, machine, key="claim-words")
    assert first["task"]["request"] == {"from": "bot:cpo", "text": execution.ASK_LEFT_OUT}
    with api.app.state.store.read() as c:
        [saved] = c.execute("SELECT response FROM idempotency WHERE key='claim-words'").fetchone()
    assert hidden["id"] not in saved
    again = claim(api, machine, key="claim-words")
    assert again["id"] == first["id"] and again["task"]["request"] == first["task"]["request"]
    assert hidden["id"] not in json.dumps(again)


def test_a_stopped_run_whose_instructions_link_something_unreadable_keeps_what_its_resume_says(api):
    """The run stops partway, and a person resumes it with a note. The instructions go again, the note stays: without
    it the agent might do the work twice. A later run, handed the instructions with its task, goes without them too."""
    machine = runner(api, "ana")
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    with api.app.state.store.transaction() as c:
        hidden = H.task_create(c, "bot:cpo", "Send an email", "To the landlord.", "bot:cpo", private=True, lint=False)
        words = f"Share the export, as in [Send an email](#/task/{hidden['id']}).\n\nThen say so."
        task_id = H.task_create(c, H.TICO_ACTOR, "Share the export", words, "bot:ops", lint=False)["id"]
    first = claim(api, machine)
    stop_partway(api, machine, first, "held")
    note = "The export is already pushed; do not push it again."
    decision = {"run_id": first["id"], "decision": "resume", "note": note, "acknowledge_uncertain_effects": True}
    post(api, f"jobs/{first['job_id']}/reconcile", decision)
    resumed = claim(api, machine)
    assert resumed["job_id"] == first["job_id"]
    body = resumed["message"]["body"]
    assert note in body and execution.ASK_LEFT_OUT in body
    assert hidden["id"] not in json.dumps(resumed) and "Then say so." not in body
    complete(api, machine, resumed)
    with api.app.state.store.transaction() as c:
        H.task_comment(c, H.TICO_ACTOR, task_id, "VERDICT: the export is good", extra_refs={"subtask": "check-1"})
    later = claim(api, machine)
    assert (later["task"]["id"], later["task"]["instructions"]) == (task_id, execution.ASK_LEFT_OUT)
    assert hidden["id"] not in json.dumps(later)


def _reported_interrupted(api, machine, run, task_id):
    with api.app.state.store.transaction() as c:
        H.task_close(c, H.TICO_ACTOR, task_id, "No longer needed.")
    body = {"outcome": "interrupted", "last_seq": 0, "text": ""}
    post(api, f"attempts/{run['id']}/complete", body, machine["token"])


def _lease_lapsed(api, machine, run, task_id):
    with api.app.state.store.transaction() as c:
        H.task_close(c, H.TICO_ACTOR, task_id, "No longer needed.")
    expire(api, run["id"])
    assert claim(api, machine) is None


@pytest.mark.parametrize("ends", [_reported_interrupted, _lease_lapsed], ids=["reported", "lapsed"])
def test_a_held_run_handed_out_that_ends_before_it_starts_closes_its_needs_you_item(api, monkeypatch, ends):
    """Only a start clears a claim's hold. A run handed out whose task is finished meanwhile never starts: nothing is
    left to get running, so the item a person was asked with closes too."""
    machine, task_id = held_refresh(api, monkeypatch)
    [job] = task_jobs(api, task_id)
    monkeypatch.undo()  # the job's checks work again
    wait_ends(api, monkeypatch, job["id"])
    run = claim(api, machine)
    assert run["job_id"] == job["id"] and item_status(api, job["hold_task_id"]) == "open"
    ends(api, machine, run, task_id)
    assert hold_of(api, job["id"])["state"] == "canceled" and not hold_of(api, job["id"])["held"]
    assert item_status(api, job["hold_task_id"]) not in H.ACTIVE_STATUSES


def test_a_held_run_that_starts_clears_its_hold_its_needs_you_item_and_its_health_finding(api, monkeypatch):
    machine, task_id = held_refresh(api, monkeypatch)
    [job] = task_jobs(api, task_id)
    monkeypatch.undo()  # the job's checks work again
    wait_ends(api, monkeypatch, job["id"])
    run = claim(api, machine)
    assert run["job_id"] == job["id"]
    # Handed out is not started: until it is, the hold keeps its count (its claim may still be refused).
    assert hold_of(api, job["id"])["hold_streak"] == 1
    post(api, f"attempts/{run['id']}/started", {"thread_id": "thread"}, machine["token"])
    held = hold_of(api, job["id"])
    assert (held["held"], held["hold_reason"], held["hold_task_id"], held["hold_streak"]) == (0, None, None, 0)
    assert item_status(api, job["hold_task_id"]) not in H.ACTIVE_STATUSES
    store = api.app.state.store
    with store.transaction() as c:
        assert "claim_failed" not in {f["check_id"] for f in maintenance_health.findings(c, store.settings)}


def test_a_wake_preset_release_and_replan_leave_a_claim_hold_to_its_own_wait(api, monkeypatch):
    """The scheduler's batch release and a preset change plan and release only the wake presets' holds: a run a claim
    holds keeps its wait, its reason and its count until its claim lets it go."""
    machine, task_id = held_refresh(api, monkeypatch)
    [job] = task_jobs(api, task_id)
    before = hold_of(api, job["id"])
    store = api.app.state.store
    with store.transaction() as c:
        wake_presets.tick(c, at=H.shift(before["hold_until"], hours=1))
        wake_presets.replan(c, "ops")
    assert hold_of(api, job["id"]) == before


@pytest.mark.parametrize("obsolete_ahead", [execution.CLAIM_PICKS - 2, execution.CLAIM_PICKS - 1])
def test_a_claim_passes_over_at_most_claim_picks_obsolete_notices(api, monkeypatch, obsolete_ahead):
    """A claim cancels a page of obsolete notices, then drops the candidates it still reaches under its lock: at most
    CLAIM_PICKS in all, the snapshot's stale first pick among them. Past that it answers none, and the next claim
    cancels the rest and hands the open job out."""
    machine = runner(api, "ana")
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    store = api.app.state.store
    with store.transaction() as c:
        done = H.task_create(c, H.TICO_ACTOR, "Finished export", "Done.", H.bot_actor("ops"), lint=False)["id"]
        H.task_done(c, H.TICO_ACTOR, done, "Exported.")
        c.execute("UPDATE jobs SET state='canceled' WHERE bot_id='ops' AND state='queued'")
        conversation = H.task(c, done)["conversation_id"]
        for n in range(execution.CLAIM_MAINTENANCE + obsolete_ahead):
            H.say(
                c,
                H.TICO_ACTOR,
                "bot:ops",
                f"PR #{n} checks passed",
                kind="notice",
                conversation_id=conversation,
                refs={"task": done, "trigger": "other", "wake": "update"},
            )
    with store.read() as c:
        assert c.execute("SELECT count(*) FROM jobs WHERE bot_id='ops' AND state='queued' AND held=0").fetchone()[
            0
        ] == (execution.CLAIM_MAINTENANCE + obsolete_ahead)
    with store.transaction() as c:
        open_task = H.task_create(c, H.TICO_ACTOR, "Open export", "Do it.", H.bot_actor("ops"), lint=False)["id"]
    [open_job] = task_jobs(api, open_task)

    if obsolete_ahead < execution.CLAIM_PICKS - 1:
        assert claim(api, machine)["job_id"] == open_job["id"]
    else:
        assert claim(api, machine) is None
        with store.read() as c:
            assert c.execute("SELECT state FROM jobs WHERE id=?", (open_job["id"],)).fetchone()[0] == "queued"
        assert claim(api, machine)["job_id"] == open_job["id"]


def test_a_login_check_that_raises_for_one_job_holds_that_job_and_the_bots_other_job_starts(api, monkeypatch):
    """The login check of one job (its continuation's login) is that job's error: the job is held, and the bot's other
    queued job is handed out in the same claim, rather than the whole bot being passed over."""
    machine = runner(api, "ana")
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    post(api, "chat/ops", {"text": "first"})
    post(api, "chat/ops", {"text": "second"})
    bad, other = [job["id"] for job in jobs_of(api, "ops")]
    real = execution.login_refusal

    def raising(c, settings, runner_id, bot, config, job_id=None, ctx=None, loads=None):
        if job_id == bad:
            raise RuntimeError("the job's continuation cannot be read")
        return real(c, settings, runner_id, bot, config, job_id, ctx, loads=loads)

    monkeypatch.setattr(execution, "login_refusal", raising)

    turn = claim(api, machine)
    assert turn is not None and turn["job_id"] == other
    held, started = jobs_of(api, "ops")
    assert (held["held"], held["hold_reason"]) == (1, bot_stops.CLAIM_REASON)
    assert (started["state"], started["held"]) == ("leased", 0)


def test_a_team_wide_provider_error_fails_the_claim_and_passes_no_bot_over(api, monkeypatch):
    """The company's provider choice is every bot's: when it cannot be read the claim fails. Passing each bot over with
    its own claim_check finding would hide a team-wide fault behind one finding per bot."""
    machine = runner(api, "ana")
    two_bots_with_chats(api, machine)

    # The read beneath providers.load: its team-wide error fails the claim whichever bot's claim reads it.
    real = read_cache.metadata

    def unreadable(c, key):
        if key == providers.KEY:
            raise RuntimeError("the provider choice cannot be read")
        return real(c, key)

    monkeypatch.setattr(read_cache, "metadata", unreadable)

    with pytest.raises(RuntimeError):
        claim(api, machine)
    with api.app.state.store.read() as c:
        assert not c.execute("SELECT 1 FROM holds WHERE kind='claim_error' AND holdable_type='bot'").fetchone()
    assert all(not job["held"] for job in jobs_of(api, "ops") + jobs_of(api, "cpo"))


def test_a_claim_hold_on_a_running_bots_run_is_not_delivered_as_input_until_its_wait_ends(api, monkeypatch):
    """A run the claim holds is not folded into a running turn of its bot while its wait runs: its state stays queued
    and its hold stays. Once the wait has ended it is delivered, and its hold and Needs-you item clear."""
    r, _, first = setup_attempt(api)
    post(api, f"attempts/{first['id']}/started", {"thread_id": "thread"}, r["token"])
    follow = post(api, "chat/ops", {"text": "Also include the weekly numbers"})
    store = api.app.state.store
    with store.transaction() as c:
        job = c.execute("SELECT id FROM jobs WHERE message_id=?", (follow["id"],)).fetchone()[0]
        bot_stops.hold_job(c, store.settings, job, "RuntimeError")
    item = hold_of(api, job)["hold_task_id"]

    def delivered():
        return [m["id"] for m in post(api, f"attempts/{first['id']}/inputs", {}, r["token"])["messages"]]

    assert delivered() == []
    assert (hold_of(api, job)["state"], hold_of(api, job)["held"]) == ("queued", 1)

    wait_ends(api, monkeypatch, job)
    assert delivered() == [follow["id"]]
    after = hold_of(api, job)
    assert (after["state"], after["held"], after["hold_reason"]) == ("input", 0, None)
    assert item_status(api, item) not in H.ACTIVE_STATUSES


def test_a_failing_bot_check_is_not_run_again_by_polls_inside_its_back_off(api, monkeypatch, caplog):
    """After a bot's check raises, its polls pass the bot over without running the check again and without the writer
    lock until the back-off passes. The traceback is logged once per back-off, and the next back-off is longer."""
    machine = runner(api, "ana")
    two_bots_with_chats(api, machine)
    calls = bot_check_raising(monkeypatch, turn_budgets, "refusal", "ops")
    writes = []
    claimed = execution.Execution.claim

    def counted(self, *args, **kwargs):
        writes.append(1)
        return claimed(self, *args, **kwargs)

    monkeypatch.setattr(execution.Execution, "claim", counted)

    def logged():
        return len([r for r in caplog.records if r.exc_info and "claim check failed for bot ops" in r.getMessage()])

    assert claim(api, machine)["bot"] == "cpo"
    assert (len(calls), logged()) == (1, 1)
    writes_before = len(writes)
    for _ in range(10):
        assert claim(api, machine) is None
    assert (len(calls), len(writes), logged()) == (1, writes_before, 1)

    # The back-off passes: the check runs once more, fails again, and the next wait is twice as long.
    at(monkeypatch, api, H.shift(H.now(), seconds=holds.CLAIM_CHECK.first + 1))
    assert claim(api, machine) is None
    assert (len(calls), logged()) == (2, 2)
    for _ in range(10):
        assert claim(api, machine) is None
    assert len(calls) == 2
    at(monkeypatch, api, H.shift(H.now(), seconds=2 * holds.CLAIM_CHECK.first - 1))
    # The other bot's run may be handed out again once its lease lapses: only the check's count is asserted.
    claim(api, machine)
    assert len(calls) == 2
    at(monkeypatch, api, H.shift(H.now(), seconds=2))
    assert claim(api, machine) is None
    assert (len(calls), logged()) == (3, 3)
    # Health reads the check too, after the claim's count: its finding names the bot all the while.
    store = api.app.state.store
    with store.transaction() as c:
        assert "claim_check" in {f["check_id"] for f in maintenance_health.findings(c, store.settings)}


def wake_notice(api, task_id, body):
    """A notice on one task for ops, batched by its wake preset (the completion kind)."""
    with api.app.state.store.transaction() as c:
        H._wake(c, H.task(c, task_id), "bot:ops", body, {"wake_batch": "completion"})
    with api.app.state.store.read() as c:
        return c.execute(
            "SELECT j.id FROM jobs j JOIN messages m ON m.id=j.message_id WHERE j.bot_id='ops' AND m.body=?", (body,)
        ).fetchone()[0]


def batch_task(api, title):
    with api.app.state.store.transaction() as c:
        return H.task_create(c, H.TICO_ACTOR, title, "Done.", H.bot_actor("ops"), lint=False)["id"]


def batch_hold(api, job_id):
    with api.app.state.store.read() as c:
        return dict(c.execute("SELECT hold_until,held FROM jobs WHERE id=?", (job_id,)).fetchone())


def test_a_batch_planned_while_a_claim_hold_still_waits_keeps_its_own_window(api, monkeypatch):
    """A batch's release is set by its own wait, not by a run the claim holds and is still waiting for in the same
    room: the held run has a wait of its own (wake_presets._batch_slot's waiting query)."""
    t0 = "2026-10-24T12:00:00.000000Z"
    store = api.app.state.store
    at(monkeypatch, api, t0)
    task = batch_task(api, "first")
    first = wake_notice(api, task, "Finished: first")
    wake_tick(api, t0)
    wake_tick(api, H.shift(t0, minutes=6))
    at(monkeypatch, api, H.shift(t0, minutes=6))
    with store.transaction() as c:
        bot_stops.hold_job(c, store.settings, first, "RuntimeError")  # held until t0 + 7 min
    at(monkeypatch, api, H.shift(t0, minutes=6, seconds=10))
    second = wake_notice(api, task, "Finished: second")
    wake_tick(api, H.shift(t0, minutes=6, seconds=20))
    assert batch_hold(api, second)["hold_until"] == H.shift(t0, minutes=11, seconds=10)
    assert batch_hold(api, second)["held"] == 1


def test_a_batch_planned_after_a_claim_hold_was_let_go_waits_only_its_own_notice_wait(api, monkeypatch):
    """A held run let go at its wait's end does not move the next batch's release: that batch waits the notice wait
    from its own arrival (wake_presets._batch_slot)."""
    t0 = "2026-10-24T12:00:00.000000Z"
    store = api.app.state.store
    at(monkeypatch, api, t0)
    first = wake_notice(api, batch_task(api, "first"), "Finished: first")
    wake_tick(api, t0)
    wake_tick(api, H.shift(t0, minutes=6))
    at(monkeypatch, api, H.shift(t0, minutes=40))
    second = wake_notice(api, batch_task(api, "second"), "Finished: second")
    at(monkeypatch, api, H.shift(t0, minutes=44))
    with store.transaction() as c:
        bot_stops.hold_job(c, store.settings, first, "RuntimeError")  # held until t0 + 45 min
    at(monkeypatch, api, H.shift(t0, minutes=46))
    wake_tick(api, H.shift(t0, minutes=46))
    assert batch_hold(api, first)["held"] == 0
    assert batch_hold(api, second)["hold_until"] == H.shift(t0, minutes=45)


def wake_tick(api, when):
    with api.app.state.store.transaction() as c:
        wake_presets.tick(c, when)


@pytest.mark.parametrize("check", ["bot", "job"])
def test_health_lists_waiting_bots_while_a_claim_check_raises(api, monkeypatch, check):
    """Health's waiting list asks the claim's own checks; one that raises leaves that bot out of the list (Health names
    the failing check or the held run instead) and the page still renders."""
    machine = runner(api, "ana")
    two_bots_with_chats(api, machine)
    if check == "bot":
        bot_check_raising(monkeypatch, run_failures, "get", "ops")
    else:
        monkeypatch.setattr(execution, "job_refusal", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("unreadable")))
    store = api.app.state.store
    with store.transaction() as c:
        c.execute("UPDATE jobs SET created_at=? WHERE state='queued'", (H.shift(H.now(), minutes=-30),))
        online = {r["id"] for r in runner_online.online_rows(c)}
        waiting, slow, stuck = health._waiting(c, online, store.settings)
    assert "ops" not in {r["bot"] for r in stuck}
