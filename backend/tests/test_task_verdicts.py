"""The decision model check (`requirements.kind` 'check', backend/task_verdicts.py): judged last, once the rest of the
visit is met, against the task's snapshot; met only on a pass for the task as it is now; a failure wakes the owner once
per set of failed parts; a failed call is tried again, then is an error a person can push past. page_verdicts is never
touched.

Synthetic rows only (backend/tests/helpers/engine.py). The decision model is a fake engine (pipeline_judges.ENGINE).
"""

import json
from contextlib import contextmanager

import pytest

from backend import pipeline_judges as PJ
from backend import task_engine as E
from backend import task_requirements as R
from backend import task_snapshots as TS
from backend import task_verdicts as TV
from backend.store import H
from backend.tests.helpers import engine as X

OWNER = "bot:builder"
RUBRIC = "The request says who the change is for and how to tell it worked."
STAGES = (
    {
        "name": "Spec",
        "owner": OWNER,
        "requirements": [{"kind": "owner_done"}, {"kind": "check", "settings": {"rubric": RUBRIC}}],
    },
    {"name": "Build", "owner": OWNER, "requirements": [{"kind": "owner_done"}]},
)
SPEC, BUILD = "flow-spec", "flow-build"


def _engine(p, calls=None):
    def ask(model, state, questions, label):
        if calls is not None:
            calls.append(state)
        return {"p": p, "reason": "Says who and how", "model": model, "cost_usd": 0.01}

    return ask


@pytest.fixture
def store(company):
    with company.transaction() as c:
        X.bot(c, "builder")
        X.pipeline(c, "flow", "Flow", STAGES)
    return company


def _check(c, row):
    return next(s for s in R.standings(c, E.task(c, row["id"])) if s.requirement["kind"] == "check")


def _task(store, done=True, title="Importer for Acme invoices"):
    with store.transaction() as c:
        row = X.new_task(c, OWNER, title, pipeline_id="flow")
        if done:
            X.say_done(c, row)
        return E.task(c, row["id"])


def test_a_check_waits_for_the_rest_then_the_model_and_a_pass_moves_the_task_on(store, monkeypatch):
    row = _task(store, done=False)
    with store.transaction() as c:
        standing = _check(c, row)
        assert (standing.state, standing.on, standing.line) == (R.WAITING, R.JEV, TV.AFTER_REST)
        assert TV.scan(c) == 0, "judged last: nothing is owed while the rest is not met"
        X.say_done(c, E.task(c, row["id"]))
        assert (_check(c, row).line) == TV.CHECKING
    calls = []
    monkeypatch.setattr(PJ, "ENGINE", _engine(0.95, calls))
    assert TV.run(store, H.shift(H.now(), seconds=1)) == 1
    (state,) = calls
    assert state["requirement"]["rubric"] == RUBRIC
    with store.read() as c:
        assert E.task(c, row["id"])["stage_id"] == BUILD
        assert "decision_check" in X.events(c, row["id"])
        assert c.execute("SELECT count(*) FROM page_verdicts").fetchone()[0] == 0, "page_verdicts is untouched"
    assert TV.run(store, H.shift(H.now(), seconds=2)) == 0, "judged once"


def test_a_pass_holds_only_for_the_task_as_it_was_judged(store, monkeypatch):
    row = _task(store)
    monkeypatch.setattr(PJ, "ENGINE", _engine(0.95))
    with store.transaction() as c:
        c.execute("UPDATE stages SET by_hand=1 WHERE id=?", (SPEC,))
    TV.run(store, H.shift(H.now(), seconds=1))
    with store.transaction() as c:
        assert _check(c, row).state == R.MET
        c.execute("UPDATE tasks SET title=? WHERE id=?", ("Importer for every customer", row["id"]))
        assert _check(c, row).line == TV.CHECKING, "a changed task is judged again"


def _failed(c, row, parts, title):
    """A failure of the check on the task as it is now, after its title changed to `title` (a new digest)."""
    c.execute("UPDATE tasks SET title=? WHERE id=?", (title, row["id"]))
    task = E.task(c, row["id"])
    requirement = _check(c, row).requirement
    snapshot, digest, key = TV.check_key(c, task, requirement)
    made = TV.owe(c, "requirement", requirement["id"], row["id"], task["visit"]["id"], digest, key, snapshot)
    saved = TV.record(c, made["id"], {"verdict": "not_met", "failed_parts": parts, "reason": "Missing"})
    return TV.nudge(c, saved)


def test_a_fail_wakes_the_owner_once_per_set_of_failed_parts(store):
    row = _task(store)
    with store.transaction() as c:
        assert _failed(c, row, ["who"], "One") == "wake"
        assert _failed(c, row, ["who"], "Two") == "note", "the same failure again is a quiet note"
        assert _failed(c, row, ["how", "who"], "Three") == "wake", "a new set of failed parts wakes again"
        kinds = c.execute("SELECT failed_key, kind FROM task_verdict_wakes ORDER BY created_at, failed_key").fetchall()
        assert {tuple(k) for k in kinds} == {("who", "wake"), ("who", "note"), ("how,who", "wake")}


def test_a_failed_call_is_tried_again_then_is_an_error_on_the_owner(store):
    row = _task(store)
    with store.transaction() as c:
        c.execute("UPDATE stages SET by_hand=1 WHERE id=?", (SPEC,))
        TV.scan(c)
        (verdict_id,) = c.execute("SELECT id FROM task_verdicts WHERE task_id=?", (row["id"],)).fetchone()
        for n in range(TV.TRIES):
            saved = TV.record(c, verdict_id, {"failed": True, "reason": "Timed out"})
            if n == TV.TRIES - 1:
                assert saved["verdict"] == "error" and saved["due_at"] is None, "never tried again"
            else:
                assert saved["verdict"] == "pending" and saved["due_at"] is not None
                assert saved["due_at"] > H.now(), "tried again later, never at once"
        standing = _check(c, row)
        assert (standing.state, standing.on, standing.line) == (R.NOT_MET, OWNER, TV.COULD_NOT)


def test_a_check_with_no_question_is_on_the_owner_and_owes_nothing(store):
    with store.transaction() as c:
        c.execute("UPDATE requirements SET settings=? WHERE kind='check'", (json.dumps({}),))
    row = _task(store)
    with store.transaction() as c:
        standing = _check(c, row)
        assert (standing.state, standing.line) == (R.NOT_MET, TV.NO_RUBRIC)
        assert TV.scan(c) == 0


def _wakes(c, task_id):
    return c.execute(
        "SELECT count(*) FROM messages WHERE json_extract(refs, '$.task')=? AND wake_key LIKE ? AND wake_key NOT LIKE ?",
        (task_id, "%:check:%", "%:quiet:%"),
    ).fetchone()[0]


def test_a_failure_told_while_snoozed_is_a_quiet_note_and_the_next_one_wakes_the_owner(store):
    row = _task(store)
    with store.transaction() as c:
        seen = E.task(c, row["id"])["version"]
        E.snooze(c, row["id"], OWNER, "waiting on the vendor", H.shift(H.now(), days=7), seen_version=seen)
        assert _failed(c, row, ["who"], "One") == "note"
        quiet = c.execute(
            "SELECT count(*) FROM messages WHERE json_extract(refs, '$.task')=? AND wake_key LIKE '%:quiet:%'",
            (row["id"],),
        ).fetchone()[0]
        assert quiet == 1 and _wakes(c, row["id"]) == 0, "told quietly, and no wake is counted for it"
        E.unsnooze(c, row["id"], OWNER, "back to it")
        assert _failed(c, row, ["who"], "Two") == "wake", "the same failure, now the owner's turn, wakes them"
        assert _failed(c, row, ["who"], "Three") == "note"
        assert _wakes(c, row["id"]) == 1


def _rubric(store, text):
    with store.transaction() as c:
        c.execute("UPDATE requirements SET settings=? WHERE kind='check'", (json.dumps({"rubric": text}),))


def test_a_rubric_edited_while_owed_is_never_answered_under_the_old_one(store, monkeypatch):
    row = _task(store)
    with store.transaction() as c:
        c.execute("UPDATE stages SET by_hand=1 WHERE id=?", (SPEC,))
        TV.scan(c)
    _rubric(store, "Names the customer.")
    calls = []
    monkeypatch.setattr(PJ, "ENGINE", _engine(0.95, calls))
    TV.run(store, H.shift(H.now(), seconds=1))
    assert [state["requirement"]["rubric"] for state in calls] == ["Names the customer."]
    _rubric(store, RUBRIC)
    with store.read() as c:
        assert _check(c, row).line == TV.CHECKING, "no pass stands under the restored rubric"


def test_a_rubric_changed_during_the_call_is_not_stored_under_it(store, monkeypatch):
    row = _task(store)
    with store.transaction() as c:
        c.execute("UPDATE stages SET by_hand=1 WHERE id=?", (SPEC,))

    def ask(model, state, questions, label):
        _rubric(store, "Names the customer.")
        return {"p": 0.95, "reason": "yes", "model": model, "cost_usd": 0.01}

    monkeypatch.setattr(PJ, "ENGINE", ask)
    assert TV.run(store, H.shift(H.now(), seconds=1)) == 0
    with store.read() as c:
        assert c.execute("SELECT count(*) FROM task_verdicts WHERE verdict <> 'pending'").fetchone()[0] == 0
        assert _check(c, row).state != R.MET


def test_the_model_is_told_the_questions_the_verdict_was_owed_under_and_a_moved_set_records_nothing(store, monkeypatch):
    _task(store)
    with store.transaction() as c:
        c.execute("UPDATE stages SET by_hand=1 WHERE id=?", (SPEC,))
    pairs = []

    def moved(_store, asked):
        pairs.extend(asked)
        return [{"moved": True, "verdict": None} for _ in asked]

    monkeypatch.setattr(PJ, "judge_many", moved)
    assert TV.run(store, H.shift(H.now(), seconds=1)) == 0
    ((asked, attachment),) = pairs
    assert asked["fingerprint"] == PJ.fingerprint(RUBRIC)
    assert attachment["task_title"] == TS.fence("title", "Importer for Acme invoices"), "fenced as in the snapshot"
    with store.read() as c:
        assert [r[0] for r in c.execute("SELECT verdict FROM task_verdicts")] == ["pending"]


def test_a_verdict_owed_under_questions_that_changed_since_is_retired_unasked(store, monkeypatch):
    """The row's key is checked under the question set read once, and that same read is what the model is told."""
    _task(store)
    with store.transaction() as c:
        c.execute("UPDATE stages SET by_hand=1 WHERE id=?", (SPEC,))
        TV.scan(c)
    monkeypatch.setattr(PJ, "fingerprint", lambda rubric, shared=None: "another question set")
    calls = []
    monkeypatch.setattr(PJ, "ENGINE", _engine(0.95, calls))
    with store.transaction() as c:
        (row,) = [dict(r) for r in c.execute("SELECT * FROM task_verdicts")]
        assert TV.job_of(c, row) is None
    TV.run(store, H.shift(H.now(), seconds=1))
    with store.read() as c:
        assert c.execute("SELECT count(*) FROM task_verdicts WHERE rule_hash=?", (row["rule_hash"],)).fetchone()[0] == 0


def test_older_visits_that_owe_nothing_never_keep_a_ready_one_from_its_check(store):
    with store.transaction() as c:
        rows = [X.new_task(c, OWNER, f"Importer {n}", pipeline_id="flow") for n in range(55)]
        X.say_done(c, rows[50])
        assert TV.scan(c) == 1
        assert c.execute("SELECT task_id FROM task_verdicts").fetchone()[0] == rows[50]["id"]


def test_the_fair_walk_goes_on_from_where_it_stopped_and_wraps_round(store, monkeypatch):
    with store.transaction() as c:
        rows = [X.new_task(c, OWNER, f"Importer {n}", pipeline_id="flow") for n in range(6)]
        for row in rows:
            X.say_done(c, row)
        monkeypatch.setattr(TV, "SCAN_AT_MOST", 2)
        monkeypatch.setattr(TV, "PAGE", 2)
        seen = []

        def visit(task_id):
            seen.append(task_id)
            return 1

        ids = [r["id"] for r in rows]
        for _ in range(2):
            walked = TV.fair(c, "test", TV.CHECK_TASKS_SQL, (), visit, 4)
            assert len(walked.tasks) == 4
            TV.keep_place(c, "test", walked)
        assert seen == ids[:4] + ids[4:] + ids[:2], "on from the fifth, round to the first"
        monkeypatch.setattr(TV, "READ_AT_MOST", 1)
        seen.clear()
        walked = TV.fair(c, "test", TV.CHECK_TASKS_SQL, (), lambda task_id: seen.append(task_id) or 0, 4)
        assert walked.tasks == [] and walked.place is not None
        assert seen == ids[2:3]


def test_a_beat_looks_for_what_is_owed_before_its_write_and_takes_none_when_nothing_is(store, monkeypatch):
    row = _task(store, done=False)
    monkeypatch.setattr(PJ, "ENGINE", _engine(0.95))
    writes, walks, real, fair = [], [], store.transaction, TV.fair

    @contextmanager
    def transaction(*args, **kwargs):
        with real(*args, **kwargs) as c:
            writes.append(c)
            yield c

    monkeypatch.setattr(store, "transaction", transaction)
    monkeypatch.setattr(TV, "fair", lambda c, *args: walks.append(c.write_transaction) or fair(c, *args))
    TV.run(store, H.shift(H.now(), seconds=1))
    assert writes == [] and walks == [False], "nothing is ready: the walk held no write"
    with real() as c:
        X.say_done(c, E.task(c, row["id"]))
    assert TV.run(store, H.shift(H.now(), seconds=1)) == 1
    assert writes and not any(walks)


def test_a_task_that_moved_on_after_the_walk_owes_nothing(store):
    row = _task(store)
    with store.transaction() as c:
        c.execute("UPDATE stages SET by_hand=1 WHERE id=?", (SPEC,))
        found = TV.waiting(c)
        assert found[0].tasks == [row["id"]]
        assert c.execute("SELECT count(*) FROM task_verdicts").fetchone()[0] == 0, "looking writes nothing"
        E.move(c, row["id"], E.CLOSED, X.ANA)
        assert TV.scan(c, found) == 0


def _owed(store, row):
    with store.transaction() as c:
        c.execute("UPDATE stages SET by_hand=1 WHERE id=?", (SPEC,))
        TV.scan(c)
        (verdict_id,) = c.execute("SELECT id FROM task_verdicts WHERE task_id=?", (row["id"],)).fetchone()
        return verdict_id


def _pending(store):
    with store.read() as c:
        return c.execute("SELECT count(*) FROM task_verdicts WHERE verdict='pending'").fetchone()[0]


def test_a_failed_call_stays_owed_and_a_check_withdrawn_meanwhile_is_never_answered(store, monkeypatch):
    row = _task(store)
    verdict_id = _owed(store, row)

    def broken(model, state, questions, label):
        raise PJ.JudgeError("The model is down")

    monkeypatch.setattr(PJ, "ENGINE", broken)
    assert TV.run(store, H.shift(H.now(), seconds=1)) == 0 and _pending(store) == 1, "tried again later"
    with store.transaction() as c:
        with pytest.raises(KeyError):
            TV.record(c, "nope", {"verdict": "met"})
        task = E.task(c, row["id"])
        snapshot, digest, key = TV.check_key(c, task, _check(c, row).requirement)
        again = TV.owe(
            c, "requirement", _check(c, row).requirement["id"], row["id"], task["visit"]["id"], digest, key, snapshot
        )
        assert again["id"] == verdict_id, "owed once"
        c.execute("UPDATE requirements SET withdrawn_at=? WHERE kind='check'", (H.now(),))
    calls = []
    monkeypatch.setattr(PJ, "ENGINE", _engine(0.95, calls))
    TV.run(store, H.shift(H.now(), seconds=max(TV.RETRY_S) * 2))
    assert calls == [] and _pending(store) == 0


def test_a_verdict_for_a_task_that_left_its_visit_is_never_asked_or_told(store, monkeypatch):
    row = _task(store)
    verdict_id = _owed(store, row)
    with store.transaction() as c:
        E.move(c, row["id"], BUILD, X.ANA, "Moved on by hand")
        saved = TV.record(c, verdict_id, {"verdict": "not_met", "reason": "Missing"})
        assert TV.nudge(c, saved) == "", "the task moved on: nobody is told"
        assert TV.record(c, verdict_id, {"verdict": "met"})["verdict"] == "fail", "a verdict given stands"
    row = _task(store, title="Importer for Acme orders")
    _owed(store, row)
    with store.transaction() as c:
        E.move(c, row["id"], BUILD, X.ANA, "Moved on by hand")
    calls = []
    monkeypatch.setattr(PJ, "ENGINE", _engine(0.95, calls))
    TV.run(store, H.shift(H.now(), seconds=1))
    assert calls == [] and _pending(store) == 0


def test_a_failed_check_on_a_task_a_person_owns_never_wakes_a_bot(store):
    row = _task(store)
    with store.transaction() as c:
        E.reassign(c, row["id"], X.ANA, X.ANA, "Taking it")
        assert _failed(c, row, ["who"], "One") == "note" and _wakes(c, row["id"]) == 0


def test_a_verdict_owed_on_the_task_as_it_was_is_never_asked_once_it_changed(store, monkeypatch):
    row = _task(store)
    _owed(store, row)
    with store.transaction() as c:
        c.execute("UPDATE tasks SET title=? WHERE id=?", ("Importer for every customer", row["id"]))
        (owed,) = [dict(r) for r in c.execute("SELECT * FROM task_verdicts")]
        assert TV.job_of(c, owed) is None
    calls = []
    monkeypatch.setattr(PJ, "ENGINE", _engine(0.95, calls))
    TV.run(store, H.shift(H.now(), seconds=1))
    assert ["Importer for every customer" in state["attachment"]["text"] for state in calls] == [True]


def _scan_work(c):
    """SQLite virtual-machine steps for one page of the check walk."""
    steps = [0]

    def count():
        steps[0] += 1
        return 0

    c.set_progress_handler(count, 1)
    try:
        c.execute(TV.CHECK_TASKS_SQL, ("", "", TV.PAGE)).fetchall()
    finally:
        c.set_progress_handler(None, 0)
    return steps[0]


def test_checks_left_on_ended_visits_add_no_work_to_the_writers_walk(store):
    # The walk runs under the scheduler's write lock: its work must follow open visits, not the hub's history.
    with store.transaction() as c:
        X.new_task(c, OWNER, "Importer", pipeline_id="flow")
        before = _scan_work(c)
        for n in range(300):
            row = X.new_task(c, OWNER, f"Old importer {n}", pipeline_id="flow")
            (visit_id,) = c.execute(
                "SELECT id FROM visits WHERE task_id=? AND left_at IS NULL", (row["id"],)
            ).fetchone()
            c.execute(
                "INSERT INTO requirements (id, visit_id, kind, settings, created_at) VALUES (?, ?, 'check', '{}', ?)",
                (H.new_id(), visit_id, H.now()),
            )
            c.execute("UPDATE visits SET left_at=?, how='met' WHERE id=?", (H.now(), visit_id))
        after = _scan_work(c)
    assert after < before * 2, (before, after)


def test_a_long_queue_of_tasks_waiting_on_checks_adds_no_work_to_one_page(store):
    # Each page is its own statement: its work must follow the page, not every open visit a check could apply to.
    with store.transaction() as c:
        for n in range(TV.PAGE + 10):
            X.new_task(c, OWNER, f"Importer {n}", pipeline_id="flow")
        before = _scan_work(c)
        for n in range(300):
            X.new_task(c, OWNER, f"Later importer {n}", pipeline_id="flow")
        after = _scan_work(c)
    assert after < before * 2, (before, after)


def test_requirements_on_other_stages_add_no_work_to_one_page(store):
    # Pipelines can carry many requirements; a page tests only the stages of the visits it reads.
    with store.transaction() as c:
        for n in range(TV.PAGE + 10):
            X.new_task(c, OWNER, f"Importer {n}", pipeline_id="flow")
        before = _scan_work(c)
        for n in range(1000):
            X.requirement(c, BUILD, "owner_done", position=n + 1)
        after = _scan_work(c)
    assert after < before * 2, (before, after)
