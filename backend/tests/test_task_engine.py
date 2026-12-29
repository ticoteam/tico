"""The one writer of a task's stage, owner and status (backend/task_engine.py, docs/dev/pipelines-v3.md "How a task moves").

Synthetic rows only (backend/tests/helpers/engine.py): a General pipeline, a three-stage Build pipeline, the fictional
company's person and two bots.
"""

import json
import sqlite3

import pytest

from backend import check_models
from backend import task_delete
from backend import task_engine as E
from backend import task_requirements as R
from backend.item_sources import github as F
from backend.store import H
from backend.tests.helpers import engine as X

ANA = X.ANA
BUILD = (
    {"name": "On deck"},
    {"name": "Build", "owner": "bot:builder", "requirements": [{"kind": "owner_done"}]},
    {
        "name": "Review",
        "owner": "bot:reviewer",
        "requirements": [{"kind": "ok", "person": ANA, "line": "OK the build"}],
    },
)


@pytest.fixture
def c(company):
    with company.transaction() as conn:
        yield conn


@pytest.fixture
def general(c):
    X.bot(c, "builder")
    X.bot(c, "reviewer")
    X.bot(c, "manager")
    return X.pipeline(c, manager="bot:manager")


@pytest.fixture
def build(c, general):
    return X.pipeline(c, "eng", "Engineering", BUILD, manager="bot:manager")


def _refused(rule):
    return pytest.raises(H.Refused, match=rule)


def test_a_task_on_the_engine_changes_stage_owner_and_status_only_through_the_engine(c, general):
    row = X.new_task(c, ANA, "Write the launch note", assignee="bot:builder")
    for write in ("status='done'", "owner_id='bot:reviewer'", "stage_id='general-done'", "pipeline_id=NULL"):
        with pytest.raises(sqlite3.IntegrityError, match="only through move"):
            c.execute(f"UPDATE tasks SET {write} WHERE id=?", (row["id"],))
    c.execute("UPDATE tasks SET title='Write the launch note today' WHERE id=?", (row["id"],))
    # A row is never born in a stage or ended: it starts open, in no pipeline, and enter() places it.
    for columns, values in (("status", "'done'"), ("status, stage_id", "'open', 'general-todo'")):
        with pytest.raises(sqlite3.IntegrityError, match="a new task starts open"):
            c.execute(f"INSERT INTO tasks (id, {columns}) VALUES ('made-by-hand', {values})")
    assert X.guard_closed(c)


def test_a_new_task_starts_in_the_first_stage_with_one_open_visit_and_one_wake(c, general):
    row = X.new_task(c, ANA, "Write the launch note", assignee="bot:builder")
    assert (row["stage_id"], row["status"], row["owner_id"]) == ("general-todo", "open", "bot:builder")
    assert row["visit"]["entered_how"] == "new" and row["visit"]["left_at"] is None
    assert X.wakes(c, row["id"]) == [(f"{row['id']}:{row['visit']['id']}:owner:0", "bot:builder")]
    with _refused("task_changed"):
        E.enter(c, row["id"], "general", ANA)
    mine = X.new_task(c, ANA, "Call the bank", assignee=ANA)
    assert mine["owner_id"] == ANA and X.wakes(c, mine["id"]) == []  # a person's list is a read: nothing is sent


def test_a_task_in_a_stage_nobody_owns_wakes_the_manager_bot_to_pick_an_owner(c, general):
    X.pipeline(c, "intake", "Intake", ({"name": "Sort", "requirements": [{"kind": "owner_done"}]},), "bot:manager")
    row = X.new_task(c, ANA, "Sort the shared inbox", "intake")
    assert row["owner_id"] is None
    assert [w[1] for w in X.wakes(c, row["id"])] == ["bot:manager"]


def test_forward_is_held_to_what_is_missing_and_moves_once_it_is_met(c, general):
    row = X.new_task(c, ANA, "Write the launch note", assignee="bot:builder")
    with _refused("task_not_met"):
        E.move(c, row["id"], E.NEXT, ANA)
    assert E.advance(c, row["id"]) is None
    X.say_done(c, row)
    done = E.advance(c, row["id"])
    assert (done["status"], done["stage_id"], done["version"]) == ("done", "general-done", row["version"] + 1)
    assert done["owner_id"] == "bot:builder"  # an ended task keeps its owner
    left = H._one(c, "SELECT * FROM visits WHERE id=?", (row["visit"]["id"],))
    assert (left["how"], left["by_id"]) == ("met", E.SYSTEM) and left["left_at"]
    assert done["visit"]["stage_id"] == "general-done" and done["done_at"]
    assert E.move(c, row["id"], E.DONE, ANA)["version"] == done["version"]  # already there: nothing happens


def test_push_past_needs_a_reason_and_is_recorded(c, general):
    row = X.new_task(c, ANA, "Write the launch note", assignee="bot:builder")
    moved = E.move(c, row["id"], E.DONE, "bot:builder", "The note went out by hand", seen_version=row["version"])
    assert moved["status"] == "done"
    left = H._one(c, "SELECT * FROM visits WHERE id=?", (row["visit"]["id"],))
    assert (left["how"], left["why"]) == ("pushed_past", "The note went out by hand")
    pushed = H._one(c, "SELECT * FROM answers WHERE visit_id=?", (row["visit"]["id"],))
    assert (pushed["answer"], pushed["by_id"]) == ("pushed_past", "bot:builder")
    assert any(key.endswith(":pushed_past") and who == "bot:manager" for key, who in X.wakes(c, row["id"]))


def test_a_refused_move_says_a_person_has_it_or_which_stages_there_are(c, general):
    ok = {"kind": "ok", "person": ANA, "line": "QA report"}
    X.pipeline(c, "qa", "QA", ({"name": "Check", "owner": "bot:builder", "requirements": [ok]}, {"name": "Ship"}))
    row = X.new_task(c, ANA, "Check the importer", "qa")
    with _refused("task_not_met") as held:
        E.move(c, row["id"], E.NEXT, "bot:builder", seen_version=row["version"])
    assert held.value.detail == "Not met: QA report. It waits for a person's OK"
    with _refused("task_no_such_stage") as unknown:
        E.move(c, row["id"], "Live", "bot:builder", seen_version=row["version"])
    assert unknown.value.detail == "No such stage in this pipeline. It has: Check, Ship, Done, Closed"


def test_a_switch_that_is_off_and_a_people_only_ok_refuse_a_push_past(c, general):
    stages = (
        {
            "name": "Sign",
            "owner": "bot:builder",
            "requirements": [{"kind": "ok", "person": ANA, "who_oks": "people_only"}],
        },
        {"name": "Ship", "owner": "bot:builder", "requirements": [{"kind": "owner_done", "can_push_past": 0}]},
    )
    X.pipeline(c, "legal", "Legal", stages)
    row = X.new_task(c, ANA, "Sign the lease", "legal")
    with _refused("task_needs_person"):
        E.move(c, row["id"], E.NEXT, "bot:builder", "Ana said yes in chat", seen_version=row["version"])
    assert H._one(c, "SELECT COUNT(*) AS n FROM answers")["n"] == 0  # a refused move writes nothing
    row = E.move(c, row["id"], E.NEXT, ANA, "I signed it on paper")
    assert row["stage"]["name"] == "Ship"
    with _refused("task_no_push_past"):
        E.move(c, row["id"], E.NEXT, "human:cara", "Ship it anyway")
    assert X.guard_closed(c)


def test_a_bot_sends_the_version_it_saw_and_an_old_one_is_refused(c, general):
    row = X.new_task(c, ANA, "Write the launch note", assignee="bot:builder")
    with _refused("task_changed"):
        E.move(c, row["id"], E.CLOSED, "bot:builder", "Not needed")
    E.reassign(c, row["id"], "bot:reviewer", ANA)
    with _refused("task_changed"):
        E.move(c, row["id"], E.CLOSED, "bot:builder", "Not needed", seen_version=row["version"])
    assert E.task(c, row["id"])["status"] == "open"


def test_ready_tasks_advance_back_moves_need_why_and_close_never_does(c, build):
    first = X.new_task(c, ANA, "Build the importer", "eng")
    second = X.new_task(c, ANA, "Build the exporter", "eng")
    third = X.new_task(c, ANA, "Build the report", "eng")
    assert E.fill_open_slots(c) == [first["id"], second["id"], third["id"]]
    built = E.task(c, first["id"])
    assert built["owner_id"] == "bot:builder"
    X.say_done(c, built)
    assert E.advance(c, first["id"])["stage"]["name"] == "Review"
    review = E.task(c, first["id"])
    with _refused("task_why"):
        E.move(c, first["id"], "Build", "bot:reviewer", seen_version=review["version"])
    back = E.move(c, first["id"], "Build", "bot:reviewer", "The importer drops rows", seen_version=review["version"])
    assert back["stage"]["name"] == "Build" and back["visit"]["entered_how"] == "back"
    assert E.move(c, third["id"], E.CLOSED, ANA)["status"] == "closed"  # a person need not say why


def test_a_persons_ok_that_takes_a_bots_work_to_done_accepts_the_run_that_made_it(c, build):
    import json

    from backend import task_calls

    row = X.new_task(c, ANA, "Build the importer", "eng")
    E.fill_open_slots(c)
    builder_run = H.turn_start(c, "bot:builder", "builder", task_id=row["id"])["id"]
    seen = E.task(c, row["id"])["version"]
    task_calls.task_done(c, "bot:builder", row["id"], seen_version=seen)  # the bot's own done is no verdict
    review = E.task(c, row["id"])
    assert review["stage"]["name"] == "Review" and review["owner_id"] == "bot:reviewer"
    ok = c.execute("SELECT id FROM requirements WHERE stage_id=? AND kind='ok'", (review["stage_id"],)).fetchone()[0]
    assert task_calls.task_answer(c, ANA, row["id"], ok, "ok")["status"] == "done"
    # Ana's OK (the cause of the engine's move) accepted the run that produced the work: the builder's, not the
    # reviewer's, which never ran on it.
    got = [
        (r[0], r[1], json.loads(r[2])["outcome"])
        for r in c.execute("SELECT target, actor, detail FROM events WHERE action='turn.outcome'")
    ]
    assert got == [(builder_run, ANA, "accepted")]


def test_skipping_a_stage_counts_its_requirements_as_missing(c, build):
    row = X.new_task(c, ANA, "Build the importer", "eng")
    with _refused("task_not_met"):
        E.move(c, row["id"], "Review", ANA)
    moved = E.move(c, row["id"], "Review", ANA, "Built by hand last week")
    assert moved["stage"]["name"] == "Review" and moved["visit"]["entered_how"] == "pushed_past"


def test_closing_a_task_closes_the_open_tasks_it_filed_and_nesting_stops_at_five(c, general):
    top = X.new_task(c, ANA, "Plan the launch", assignee="bot:builder")
    chain = [top]
    for level in range(E.MAX_DEPTH):
        chain.append(X.new_task(c, ANA, f"Step {level + 1}", assignee="bot:builder", parent=chain[-1]["id"]))
    with _refused("task_too_deep"):
        X.new_task(c, ANA, "Step 6", assignee="bot:builder", parent=chain[-1]["id"])
    finished = chain[2]
    X.say_done(c, finished)
    E.move(c, finished["id"], E.DONE, ANA, "Done early")  # its own child is still open: pushed past
    E.move(c, top["id"], E.CLOSED, ANA, "The launch is off")
    states = [E.task(c, t["id"])["status"] for t in chain]
    assert states == ["closed", "closed", "done", "closed", "closed", "closed"]
    assert X.guard_closed(c)


def test_closing_a_task_that_depends_on_the_task_it_filed_closes_both(c, general):
    """A Health task files an ask for a person and waits on it (a customer's #95 and #188): closing the Health task closes
    the ask, and the ask's end must not move the Health task on from inside its own close."""
    from backend import task_relations as TR

    health = X.new_task(c, ANA, "Health: Version", assignee="bot:builder")
    ask = X.new_task(c, ANA, "Install the Tico update", assignee="bot:builder", parent=health["id"])
    assert TR.relate(c, ANA, health["id"], ask["id"], "depends_on")
    X.say_done(c, E.task(c, health["id"]))  # its own work is finished: only the ask holds it
    assert E.advance(c, health["id"]) is None
    E.move(c, health["id"], E.CLOSED, ANA, "Board cleanup")
    assert [E.task(c, t["id"])["status"] for t in (health, ask)] == ["closed", "closed"]
    open_visits = c.execute("SELECT COUNT(*) FROM visits WHERE task_id=? AND left_at IS NULL", (health["id"],))
    assert open_visits.fetchone()[0] == 1  # the one in Closed


def test_closing_a_task_leaves_open_a_filed_task_whose_pr_merged(c, general):
    from backend.item_sources import github as F

    top = X.new_task(c, ANA, "Checkout flow", assignee="bot:builder")
    merged = X.new_task(c, ANA, "Build the cart", assignee="bot:builder", parent=top["id"])
    other = X.new_task(c, ANA, "Build the payment form", assignee="bot:builder", parent=top["id"])
    H.task_link(c, ANA, merged["id"], "https://github.com/acme/app/pull/1")
    F.save_pr(c, "acme/app", 1, {"state": "merged", "head_sha": "a", "merged_sha": "m"}, 1)
    E.move(c, top["id"], E.CLOSED, ANA, "The flow is off")
    # Its work is in the code (docs/dev/pipelines-v3.md scenario 24): it stays open to reach a release or be closed.
    states = [E.task(c, t["id"])["status"] for t in (top, merged, other)]
    assert states == ["closed", "open", "closed"]


def test_a_task_waits_on_the_tasks_it_filed_and_moves_when_they_are_all_done(c, general):
    stages = ({"name": "In development", "owner": "bot:manager", "requirements": [{"kind": "linked_done"}]},)
    X.pipeline(c, "product", "Product", stages)
    parent = X.new_task(c, ANA, "Checkout flow", "product")
    assert [s.state for s in R.standings(c, parent)] == [R.NOT_MET]  # zero tasks filed is not met
    one = X.new_task(c, ANA, "Build the cart", assignee="bot:builder", parent=parent["id"])
    two = X.new_task(c, ANA, "Build the payment form", assignee="bot:builder", parent=parent["id"])
    standing = R.standings(c, E.task(c, parent["id"]))[0]
    assert (standing.state, standing.on) == (R.WAITING, one["id"])
    X.say_done(c, one)
    E.advance(c, one["id"])
    assert E.task(c, parent["id"])["status"] == "open"
    X.say_done(c, two)
    E.advance(c, two["id"])
    assert E.task(c, parent["id"])["status"] == "done"  # the last one ended Done: the parent left in the same step


def test_a_filed_task_that_was_deleted_counts_as_closed_not_done(c, general):
    stages = ({"name": "In development", "owner": "bot:manager", "requirements": [{"kind": "linked_done"}]},)
    X.pipeline(c, "product", "Product", stages)
    parent = X.new_task(c, ANA, "Checkout flow", "product")
    one = X.new_task(c, ANA, "Build the cart", assignee="bot:builder", parent=parent["id"])
    two = X.new_task(c, ANA, "Build the payment form", assignee="bot:builder", parent=parent["id"])
    X.say_done(c, one)
    E.advance(c, one["id"])
    assert task_delete.delete_tasks(c, [two["id"]], apply=True, keep_work=True)["applied"]
    standing = R.standings(c, E.task(c, parent["id"]))[0]
    assert (standing.state, standing.line) == (R.NOT_MET, "A deleted task was closed: It was deleted")
    assert E.advance(c, parent["id"]) is None


def test_a_done_replacement_satisfies_linked_work_after_a_filed_task_closes(c, general):
    stages = ({"name": "In development", "owner": "bot:manager", "requirements": [{"kind": "linked_done"}]},)
    X.pipeline(c, "product", "Product", stages)
    parent = X.new_task(c, ANA, "Checkout flow", "product")
    stale = X.new_task(c, ANA, "Build the cart", assignee="bot:builder", parent=parent["id"])
    E.move(c, stale["id"], E.CLOSED, ANA, "Superseded")
    assert R.standings(c, E.task(c, parent["id"]))[0].state == R.NOT_MET

    retry = X.new_task(c, ANA, "Build the updated cart", assignee="bot:builder", parent=parent["id"])
    standing = R.standings(c, E.task(c, parent["id"]))[0]
    assert (standing.state, standing.on) == (R.WAITING, retry["id"])
    X.say_done(c, retry)
    E.advance(c, retry["id"])
    assert E.task(c, parent["id"])["status"] == "done"


REVIEW_CHECK = {"runtime": "codex", "model": "gpt-5", "harness": "codex", "effort": "", "role": "review"}


def _review_stage(c):
    # A Review stage: its page at the newest commit, and the second review it waits on.
    stages = (
        {
            "name": "Review",
            "owner": "bot:manager",
            "requirements": [{"kind": "page", "settings": {"at_head": True}}, {"kind": "linked_done"}],
        },
    )
    X.pipeline(c, "product", "Product", stages)
    return X.new_task(c, ANA, "Checkout flow", "product")


def _says(c, row, sender, commit, about=None):
    body = f"PR https://github.com/acme/app/pull/7 at {commit}."
    refs = json.dumps({"task": about}) if about else None
    c.execute(
        "INSERT INTO messages(id, conversation_id, sender_id, kind, body, refs, created_at) VALUES(?,?,?,?,?,?,?)",
        (H.new_id(), row["conversation_id"], sender, "say", body, refs, "2026-11-18T04:00:00Z"),
    )


def test_a_review_gate_counts_only_a_second_review_check_of_the_newest_commit(c, general, monkeypatch):
    # Only a subtask filed as a review check counts. A builder's or a reviewer's routing task never does, even when it
    # names the newest commit; a review filed at an older commit does not either, and an older review still open does
    # not hide a finished review of the newest commit.
    reviewer = X.bot(c, "reviewer-2")
    c.execute("UPDATE bot_settings SET template='reviewer' WHERE bot_id=?", (reviewer.split(":", 1)[1],))
    parent = _review_stage(c)
    old, new = "2" * 40, "1" * 40
    head = {"sha": old}
    monkeypatch.setattr(F, "heads", lambda conn, task_id: {"acme/app#7": head["sha"]})

    def gate():
        return R.standings(c, E.task(c, parent["id"]))[1]

    def review():
        row = X.new_task(
            c, ANA, f"Second review: acme/app#7 at {head['sha'][:7]}", assignee=reviewer, parent=parent["id"]
        )
        check_models.record(c, reviewer, row["id"], REVIEW_CHECK, parent["id"], row["title"])
        return row

    builder = X.new_task(c, ANA, "Build the cart", assignee="bot:builder", parent=parent["id"])
    assert (gate().state, gate().on, gate().line) == (R.NOT_MET, "bot:manager", "No second review filed yet")
    routing = X.new_task(c, ANA, "Route this to Product", assignee=reviewer, parent=parent["id"])
    _says(c, routing, reviewer, old)
    X.say_done(c, routing)
    E.advance(c, routing["id"])
    E.move(c, builder["id"], E.CLOSED, ANA, "Not a review")
    assert (gate().state, gate().line) == (R.NOT_MET, "No second review filed yet")

    stale = review()  # filed at the old head, and left open
    assert (gate().state, gate().on) == (R.WAITING, stale["id"])
    head["sha"] = new
    c.execute("UPDATE tasks SET updated_at=updated_at WHERE id=?", (parent["id"],))  # a new head is a write
    assert gate().state == R.NOT_MET and "did not read the newest commit" in gate().line

    current = review()
    assert (gate().state, gate().on) == (R.WAITING, current["id"])
    X.say_done(c, current)
    E.advance(c, current["id"])
    assert E.task(c, stale["id"])["status"] == "open"
    assert gate().state == R.MET


@pytest.mark.parametrize(
    "request_text",
    [
        "PR https://github.com/acme/app/pull/7 at {a}",
        "Please review acme/app#7 at {a}, the cart change.",
        "Review #7 @ commit {short}",
        "Review the cart change at {short}.",
    ],
)
def test_a_review_gate_counts_the_commit_the_request_named_not_a_newer_head(c, general, monkeypatch, request_text):
    # The filer picks head A and asks for a review of A, in any of the ways a request names it; the PR moves on to B
    # before the review is filed. The review read A: finishing it never meets the gate for B, and B is never inferred.
    reviewer = X.bot(c, "reviewer-2")
    parent = _review_stage(c)
    a, b = "a1" * 20, "b2" * 20
    monkeypatch.setattr(F, "heads", lambda conn, task_id: {"acme/app#7": b})
    row = X.new_task(c, ANA, "Second review", assignee=reviewer, parent=parent["id"])
    check_models.record(c, reviewer, row["id"], REVIEW_CHECK, parent["id"], request_text.format(a=a, short=a[:7]))
    X.say_done(c, row)
    E.advance(c, row["id"])
    gate = R.standings(c, E.task(c, parent["id"]))[1]
    assert gate.state == R.NOT_MET and "did not read the newest commit" in gate.line


def test_a_review_that_names_no_commit_never_meets_the_gate(c, general, monkeypatch):
    # A request with no commit binds none. While open the review can still say which commit it reads; once Done with
    # none named, the gate is not met and says why, whatever the PR's head is.
    reviewer = X.bot(c, "reviewer-2")
    parent = _review_stage(c)
    head = "c3" * 20
    monkeypatch.setattr(F, "heads", lambda conn, task_id: {"acme/app#7": head})
    row = X.new_task(c, ANA, "Second review", assignee=reviewer, parent=parent["id"])
    check_models.record(
        c, reviewer, row["id"], REVIEW_CHECK, parent["id"], "Second review\nPlease review the cart change."
    )
    assert (R.standings(c, E.task(c, parent["id"]))[1].state, R.standings(c, E.task(c, parent["id"]))[1].on) == (
        R.WAITING,
        row["id"],
    )
    X.say_done(c, row)
    E.advance(c, row["id"])
    gate = R.standings(c, E.task(c, parent["id"]))[1]
    assert gate.state == R.NOT_MET and "names no commit" in gate.line


def test_a_review_gate_reads_the_commit_from_the_filers_request(c, general, monkeypatch):
    # A review filed for another bot, before the PR head was read: its request, written by the filer, names the
    # commit, and the review's owner never repeats it.
    reviewer = X.bot(c, "reviewer-2")
    parent = _review_stage(c)
    head = "1" * 40
    monkeypatch.setattr(F, "heads", lambda conn, task_id: {"acme/app#7": head})
    row = X.new_task(c, ANA, "Second review", assignee=reviewer, parent=parent["id"])
    check_models.record(c, reviewer, row["id"], REVIEW_CHECK)
    X.say_done(c, row)
    E.advance(c, row["id"])
    # A message about another task, in the same conversation, names the head: it is not this review's commit.
    _says(c, row, ANA, head, about=parent["id"])
    assert R.standings(c, E.task(c, parent["id"]))[1].state == R.NOT_MET
    _says(c, row, ANA, head)
    assert R.standings(c, E.task(c, parent["id"]))[1].state == R.MET


def test_a_filed_task_that_closes_keeps_the_parent_and_wakes_its_owner_once(c, general):
    stages = ({"name": "In development", "owner": "bot:manager", "requirements": [{"kind": "linked_done"}]},)
    X.pipeline(c, "product", "Product", stages)
    parent = X.new_task(c, ANA, "Checkout flow", "product")
    child = X.new_task(c, ANA, "Build the cart", assignee="bot:builder", parent=parent["id"])
    X.settled(c)
    E.move(c, child["id"], E.CLOSED, "bot:builder", "The cart is a duplicate", seen_version=child["version"])
    after = E.task(c, parent["id"])
    assert after["status"] == "open"
    standing = R.standings(c, after)[0]
    assert standing.state == R.NOT_MET and "The cart is a duplicate" in standing.line
    told = [key for key, who in X.wakes(c, parent["id"], "bot:manager") if ":filed:" in key]
    assert told == [f"{parent['id']}:{parent['visit']['id']}:filed:{child['id']}"]


def test_a_bot_cannot_close_a_persons_request_it_does_not_own_and_is_told_to_ask_them(c, general):
    asked = X.new_task(c, ANA, "Book the flights", assignee="bot:builder")
    with _refused("task_needs_person") as refused:
        E.move(c, asked["id"], E.CLOSED, "bot:manager", "Not possible", seen_version=asked["version"])
    assert "Ask Ana, in one sentence, why it can't be done" in str(refused.value)
    assert E.task(c, asked["id"])["status"] == "open"
    # Its owner closes its own task (the person can reopen it), and a person closes anything.
    closed = E.move(c, asked["id"], E.CLOSED, "bot:builder", "Not possible", seen_version=asked["version"])
    assert closed["status"] == "closed"
    other = X.new_task(c, ANA, "Book the hotel", assignee="bot:builder")
    assert E.move(c, other["id"], E.CLOSED, ANA)["status"] == "closed"
    # A bot closes what a bot asked for, and what a task filed (and the engine closes filed tasks with their parent).
    theirs = X.new_task(c, "bot:manager", "Tidy the labels", assignee="bot:builder")
    closed = E.move(c, theirs["id"], E.CLOSED, "bot:builder", "Done by hand", seen_version=theirs["version"])
    assert closed["status"] == "closed"
    parent = X.new_task(c, ANA, "Plan the trip", assignee="bot:builder")
    filed = X.new_task(c, ANA, "Find a hotel", assignee="bot:builder", parent=parent["id"])
    closed = E.move(c, filed["id"], E.CLOSED, "bot:builder", "Not needed", seen_version=filed["version"])
    assert closed["status"] == "closed"


@pytest.mark.parametrize(
    "stage",
    [{"name": "Sign off", "owner": ANA}, {"name": "Human QA", "owner": ANA, "by_hand": True}],
    ids=["a person's stage", "a person's by-hand stage"],
)
def test_no_bot_closes_a_task_waiting_on_a_person_its_owner_included(c, general, stage):
    X.pipeline(c, "manual", "Manual", (stage,))
    waiting = X.new_task(c, "bot:manager", "Renew the Acme lease", "manual", assignee="bot:builder")
    for bot in ("bot:builder", "bot:manager"):
        with _refused("task_needs_person") as refused:
            E.move(c, waiting["id"], E.CLOSED, bot, "Not needed", seen_version=waiting["version"])
        assert f"waits on a person in {stage['name']}" in str(refused.value)
    assert E.move(c, waiting["id"], E.CLOSED, ANA, "Not needed")["status"] == "closed", "a person closes it"


def test_bot_still_closes_its_own_by_hand_resting_stage(c, general):
    X.pipeline(c, "watch", "Watch", ({"name": "Watching", "owner": "bot:builder", "by_hand": True},))
    kept = X.new_task(c, "bot:builder", "Watch the referral banner", "watch", assignee="bot:builder")
    assert E.move(c, kept["id"], E.CLOSED, "bot:builder", "Retired", seen_version=kept["version"])["status"] == "closed"


@pytest.mark.parametrize(
    "stage",
    [{"name": "Sign off", "owner": ANA}, {"name": "Human QA", "owner": ANA, "by_hand": True}],
    ids=["a person's stage", "a person's by-hand stage"],
)
def test_a_bots_close_leaves_open_what_it_filed_that_waits_on_a_person(c, general, stage):
    X.pipeline(c, "manual", "Manual", (stage,))
    parent = X.new_task(c, "bot:manager", "Move the office", assignee="bot:builder")
    kept = X.new_task(c, "bot:builder", "Sign the new lease", "manual", assignee="bot:builder", parent=parent["id"])
    held = X.new_task(c, "bot:builder", "Pick the movers", assignee=ANA, parent=parent["id"])
    closes = X.new_task(c, "bot:builder", "List the boxes", assignee="bot:builder", parent=parent["id"])
    E.move(c, parent["id"], E.CLOSED, "bot:builder", "The move is off", seen_version=parent["version"])
    states = [E.task(c, t["id"])["status"] for t in (parent, kept, held, closes)]
    assert states == ["closed", "open", "open", "closed"], "a person's work stays theirs to close"
    assert E.move(c, kept["id"], E.CLOSED, ANA, "The move is off")["status"] == "closed"


def test_stage_reentry_reuses_retained_person_handoff_without_duplicating(c, general):
    X.pipeline(c, "qa-desk", "QA Desk", ({"name": "Human QA", "owner": ANA},))
    X.pipeline(
        c,
        "ship",
        "Ship",
        (
            {"name": "Draft", "owner": "bot:builder"},
            {"name": "Review", "owner": "bot:builder", "on_enter": {"file_into": "qa-desk"}},
        ),
    )
    parent = X.new_task(c, "bot:builder", "Ship Acme release", "ship", assignee="bot:builder")
    parent = E.move(c, parent["id"], "Review", "bot:builder", seen_version=parent["version"])
    filed = c.execute(
        "SELECT t.id FROM links l JOIN tasks t ON t.id = l.to_task_id WHERE l.from_task_id=? AND l.kind='handoff'",
        (parent["id"],),
    ).fetchall()
    assert len(filed) == 1
    parent = E.move(c, parent["id"], "Draft", "bot:builder", "Fix typo first", seen_version=parent["version"])
    assert E.task(c, filed[0][0])["status"] == "open", "bot move-back leaves person-owned handoff open"
    E.move(c, parent["id"], "Review", "bot:builder", seen_version=parent["version"])
    after = c.execute(
        "SELECT t.id FROM links l JOIN tasks t ON t.id = l.to_task_id "
        "WHERE l.from_task_id=? AND l.kind='handoff' AND t.status='open'",
        (parent["id"],),
    ).fetchall()
    assert [r[0] for r in after] == [filed[0][0]], "re-entry must not file a duplicate open handoff"


def test_another_bot_cannot_close_a_task_held_by_a_person_while_the_filer_can_withdraw_it(c, general):
    theirs = X.new_task(c, "bot:manager", "Call the landlord", assignee=ANA)
    assert theirs["stage"]["owner"] == "assignee" and theirs["owner_id"] == ANA
    with _refused("task_needs_person"):
        E.move(c, theirs["id"], E.CLOSED, "bot:builder", "Not needed", seen_version=theirs["version"])
    assert E.task(c, theirs["id"])["status"] == "open"
    assert (
        E.move(c, theirs["id"], E.CLOSED, "bot:manager", "Withdrawn", seen_version=theirs["version"])["status"]
        == "closed"
    )


def test_next_on_an_ended_task_resumes_the_stage_it_left(c, build):
    row = X.new_task(c, ANA, "Build the importer", "eng")
    E.fill_open_slots(c)
    closed = E.move(c, row["id"], E.CLOSED, ANA)
    with _refused("task_why"):
        E.move(c, row["id"], E.REOPEN, ANA)
    again = E.move(c, row["id"], E.NEXT, ANA)
    assert (again["stage"]["name"], again["status"], again["owner_id"]) == ("Build", "open", "bot:builder")
    assert again["visit"]["entered_how"] == "reopened" and again["closed_at"] is None
    assert again["version"] == closed["version"] + 1


def test_reassign_is_a_move_and_drops_the_old_owners_wakes(c, general):
    row = X.new_task(c, ANA, "Write the launch note", assignee="bot:builder")
    moved = E.reassign(c, row["id"], "bot:reviewer", ANA, "Reviewer knows the product")
    assert (moved["owner_id"], moved["assignee_id"], moved["version"]) == (
        "bot:reviewer",
        "bot:reviewer",
        row["version"] + 1,
    )
    change = c.execute(
        "SELECT old, new FROM history_events WHERE subject_type='task' AND subject_id=? AND kind='assignee_id'",
        (row["id"],),
    ).fetchone()
    assert tuple(change) == ("bot:builder", "bot:reviewer")
    assert moved["visit"]["id"] == row["visit"]["id"]
    states = dict(
        c.execute(
            "SELECT m.recipient_id, j.state FROM jobs j JOIN messages m ON m.id = j.message_id WHERE m.wake_key LIKE ?",
            (row["id"] + ":%",),
        ).fetchall()
    )
    assert states == {"bot:builder": "canceled", "bot:reviewer": "queued"}


def test_snooze_a_bot_says_why_and_one_past_the_tasks_snooze_limit_is_refused(c, general):
    from backend import limits

    row = X.new_task(c, ANA, "Chase the vendor", assignee="bot:builder")
    seen = row["version"]  # a snooze is not a move: the version stays
    with _refused("task_why"):
        E.snooze(c, row["id"], "bot:builder", until="2026-11-14T00:00:00.000000Z", seen_version=seen)
    for n in range(limits.CEILINGS[E.SNOOZE_LIMIT]["day"]):
        out = E.snooze(c, row["id"], "bot:builder", f"Vendor replies later ({n})", "2026-11-14T00:00:00.000000Z", seen)
        assert out["snooze"]["why"].startswith("Vendor replies later")
        E.unsnooze(c, row["id"], ANA)
    full = limits.over(c, f"task:{row['id']}", E.SNOOZE_LIMIT, at=limits.clock_ms())
    with _refused("task_snooze_limit") as refusal:
        E.refuse_snooze_over(c, row["id"], "bot:builder", "2026-11-20T00:00:00.000000Z")
    said = limits.Limited("", max(window.readmit_at for window in full), tuple(full)).words()
    assert "room again from" in said and said in refusal.value.detail
    with _refused("task_snooze_limit"):
        E.snooze(c, row["id"], "bot:builder", "Still waiting", "2026-11-20T00:00:00.000000Z", seen)
    out = E.task(c, row["id"])
    assert out["snooze"] is None  # refused, never shortened
    assert E.snooze(c, row["id"], ANA)["snooze"]["until_at"] is None  # a person needs no reason and no date


def test_ending_a_snoozed_task_ends_the_snooze(c, build):
    first = X.new_task(c, ANA, "Build the importer", "eng")
    E.fill_open_slots(c)
    E.snooze(c, first["id"], ANA)
    assert E.task(c, first["id"])["snooze"] is not None
    E.unsnooze(c, first["id"], ANA)
    assert E.task(c, first["id"])["snooze"] is None
    E.snooze(c, first["id"], ANA)
    closed = E.move(c, first["id"], E.CLOSED, ANA)
    assert closed["snooze"] is None
    assert H._one(c, "SELECT COUNT(*) AS n FROM snoozes WHERE ended_at IS NULL")["n"] == 0


def test_a_snooze_ends_when_the_task_leaves_the_stage_it_was_set_aside_in(c, build):
    row = X.new_task(c, ANA, "Build the importer", "eng")
    E.move(c, row["id"], E.NEXT, ANA)
    E.fill_open_slots(c)
    E.snooze(c, row["id"], ANA)
    moved = E.move(c, row["id"], "Review", ANA, "Reviewed by hand")
    assert moved["snooze"] is None  # it would have kept Review's wake and slot away from the task
    back = E.move(c, row["id"], "Build", ANA)
    assert back["snooze"] is None and X.wakes(c, row["id"], "bot:builder")[-1][0].startswith(row["id"])


def test_a_snooze_cancels_every_wake_queued_for_the_task_whoever_it_was_for(c, general):
    X.pipeline(c, "intake", "Intake", ({"name": "Sort", "requirements": [{"kind": "owner_done"}]},), "bot:manager")
    row = X.new_task(c, ANA, "Write the launch note", "intake")  # no owner: the manager bot is woken to pick one
    E.reassign(c, row["id"], "bot:builder", ANA)
    mine = "message_id IN (SELECT id FROM messages WHERE wake_key LIKE ?)"
    c.execute(f"UPDATE jobs SET state='queued' WHERE {mine}", (row["id"] + ":%",))
    E.snooze(c, row["id"], ANA)
    states = c.execute(f"SELECT bot_id, state FROM jobs WHERE {mine} ORDER BY bot_id", (row["id"] + ":%",)).fetchall()
    assert [tuple(s) for s in states] == [("builder", "canceled"), ("manager", "canceled")]


def test_the_guard_is_open_for_one_task_only(c, general):
    first = X.new_task(c, ANA, "Write the launch note", assignee="bot:builder")
    second = X.new_task(c, ANA, "Write the changelog", assignee="bot:builder")
    c.execute(
        "CREATE TEMP TRIGGER rides_along AFTER UPDATE OF updated_at ON tasks WHEN NEW.id = '%s' "
        "BEGIN UPDATE tasks SET status='done' WHERE id = '%s'; END" % (first["id"], second["id"])
    )
    try:
        with pytest.raises(sqlite3.DatabaseError, match="only through move"):
            E.reassign(c, first["id"], "bot:reviewer", ANA)
    finally:
        c.execute("DROP TRIGGER rides_along")
    assert E.task(c, second["id"])["status"] == "open" and X.guard_closed(c)


def test_a_requirement_added_to_one_task_holds_it_until_answered_withdrawn_or_the_visit_ends(c, build):
    row = X.new_task(c, ANA, "Build the importer", "eng")
    E.fill_open_slots(c)
    row = E.task(c, row["id"])
    seen = row["version"]
    plan = X.shown(c)  # what the bot's OK shows
    with _refused("task_requirement"):
        E.add_requirement(c, row["id"], "bot:builder", "owner_done", ANA, "Is it done?", seen_version=seen)
    first = E.add_requirement(c, row["id"], "bot:builder", "ok", ANA, "OK 3 retries", shows=plan, seen_version=seen)
    second = E.add_requirement(c, row["id"], "bot:builder", "ok", ANA, "OK 5 retries", shows=plan, seen_version=seen)
    open_ones = R.on_visit(c, row["visit"]["id"])
    assert [r["id"] for r in open_ones] == [second["requirement_id"]]  # a bot's second replaces its first
    assert first["version"] == row["version"]  # asking is not a move
    mine = E.add_requirement(c, row["id"], ANA, "ok", "human:ben", "OK the retry plan")
    assert len(R.on_visit(c, row["visit"]["id"])) == 2  # a person has no such limit
    X.say_done(c, row)
    assert E.advance(c, row["id"]) is None  # the stage's own requirement is met: the task still waits
    X.answer(c, row, second["requirement_id"], "ok", ANA)
    assert E.advance(c, row["id"]) is None
    moved = E.withdraw_requirement(c, mine["requirement_id"], ANA)
    assert moved["stage"]["name"] == "Review"
    asked = E.add_requirement(c, row["id"], ANA, "ok", "human:ben", "OK the importer's limits")
    E.move(c, row["id"], "Build", ANA)
    assert R.get(c, asked["requirement_id"])["withdrawn_at"]  # moving back ends it: nothing is left behind


def test_a_reassign_names_only_someone_who_can_act(c, general):
    row = X.new_task(c, ANA, "Write the launch note", assignee="bot:builder")
    X.left(c, "human:ben")
    X.no_sign_in(c, "human:cara")
    for who, words in (
        ("human:ben", "has left or is not here"),
        ("human:cara", "has left or is not here"),
        ("human:nobody", "has left or is not here"),
        ("bot:nobody", "no such bot"),
        ("everyone", "Name a person or a bot"),
    ):
        with pytest.raises(H.Refused, match=f"task_requirement.*{words}|{words}.*task_requirement"):
            E.reassign(c, row["id"], who, ANA)
    assert E.task(c, row["id"])["owner_id"] == "bot:builder"
    assert E.reassign(c, row["id"], "bot:reviewer", ANA)["owner_id"] == "bot:reviewer"
    assert E.reassign(c, row["id"], ANA, ANA)["owner_id"] == ANA


def test_moves_record_automatic_met_push_past_and_requests_move_on_reasons(c, general):
    """Forward moves record why they moved: met requirements (without redundant Name: Name), pushed-past names,
    and by-hand requests_move_on."""
    X.pipeline(
        c,
        "reasons",
        "Reasons",
        (
            {"name": "Ideas", "by_hand": True, "requests_move_on": True},
            {"name": "Build", "owner": "bot:builder", "requirements": [{"kind": "owner_done"}]},
            {
                "name": "Review",
                "owner": "bot:reviewer",
                "requirements": [{"kind": "ok", "person": ANA, "line": "OK the build"}],
            },
        ),
        manager="bot:manager",
    )
    row = X.new_task(c, ANA, "Ship search", "reasons")
    E.move(c, row["id"], E.NEXT, E.SYSTEM, engine=True)
    moves = [
        json.loads(r[0] or "{}")
        for r in c.execute(
            "SELECT data FROM history_events WHERE subject_type='task' AND subject_id=? AND kind='move' ORDER BY rowid",
            (row["id"],),
        ).fetchall()
    ]
    assert moves[-1]["reasons"] == ["Ideas moves a person's request on"]

    # Met requirement on automatic advance
    row = E.task(c, row["id"])
    X.say_done(c, row)
    E.advance(c, row["id"])
    last = json.loads(
        c.execute(
            "SELECT data FROM history_events WHERE subject_type='task' AND subject_id=? AND kind='move' "
            "ORDER BY rowid DESC LIMIT 1",
            (row["id"],),
        ).fetchone()[0]
    )
    assert last["reasons"] == ["Owner says done"]

    # Push-past records the requirement name alongside the manual note
    E.move(c, row["id"], E.DONE, ANA, "Hotfix approved out of band")
    last_row = c.execute(
        "SELECT note, data FROM history_events WHERE subject_type='task' AND subject_id=? AND kind='move' "
        "ORDER BY rowid DESC LIMIT 1",
        (row["id"],),
    ).fetchone()
    assert last_row[0] == "Hotfix approved out of band"
    assert "Pushed past OK the build" in json.loads(last_row[1])["reasons"]

    # _met_reason avoids redundant Name: Name (e.g. GitHub "Checks pass: Checks pass")
    req = {"id": "r1", "kind": "item", "line": "Checks pass"}
    assert E._met_reason(R.Standing(req, R.MET, line="Checks pass")) == "Checks pass"

    # Bound OK wording is confidential to its parties and never copied into move reasons
    from backend import task_asks as K

    email = {"to": ["pat@acme.example"], "subject": "Payroll", "body_sha256": "a" * 64}
    asked = K.ask_ok(
        c,
        "bot:builder",
        ANA,
        "Approve confidential Acme Payroll wire",
        shows=["email:e1"],
        subject="hq_reply:TK-9",
        content=email,
    )
    bound_task_id, bound_rid = asked["task_id"], asked["requirement_id"]
    X.say_done(c, E.task(c, bound_task_id))
    shown = K.show(c, ANA, bound_rid, email, own_click=True)
    K.give_ok(c, ANA, bound_rid, shown, own_click=True)
    E.advance(c, bound_task_id)
    bound_move = json.loads(
        c.execute(
            "SELECT data FROM history_events WHERE subject_type='task' AND subject_id=? AND kind='move' "
            "ORDER BY rowid DESC LIMIT 1",
            (bound_task_id,),
        ).fetchone()[0]
    )
    assert all("Acme Payroll" not in reason for reason in bound_move.get("reasons", []))


def test_a_delegated_teammate_cannot_edit_or_move_and_unrelated_bot_cannot_move_a_company_task(c, general):
    row = H.task_create(c, ANA, "Book the offsite", "Pick a place.", "bot:builder", private=False, lint=False)
    via = H.VIA.set("assistant")
    try:
        # A delegated human teammate still cannot edit or move a company task.
        with _refused("identity"):
            H.task_update(c, "human:cara", row["id"], title="Book the spring offsite", seen_version=row["version"])
        with _refused("identity"):
            H.task_update(c, "human:cara", row["id"], labels=["planning"], seen_version=row["version"])
        with _refused("identity"):
            H.task_move(c, "human:cara", row["id"], E.NEXT, "The venue is booked.", row["version"])
        # An active workspace bot can edit normal fields and plain labels on a non-private company task,
        # but still cannot move it or change structural fields.
        edited = H.task_update(
            c, "bot:reviewer", row["id"], title="Book the spring offsite", seen_version=row["version"]
        )
        labeled = H.task_update(c, "bot:reviewer", row["id"], labels=["planning"], seen_version=edited["version"])
        assert labeled["title"] == "Book the spring offsite" and "planning" in H.task_labels(labeled)
        with _refused("identity"):
            H.task_move(c, "bot:reviewer", row["id"], E.NEXT, "The venue is booked.", labeled["version"])
    finally:
        H.VIA.reset(via)


@pytest.mark.parametrize("by", [ANA, "human:ben"])
def test_direct_owner_and_admin_can_push_past_a_fixed_gate_and_leave_an_audit_trace(c, general, by):
    stages = (
        {
            "name": "Merge",
            "owner": "bot:builder",
            "requirements": [{"kind": "item", "source": "github", "condition": "pr_merged"}],
        },
    )
    pipeline = X.pipeline(c, "ship", "Ship", stages, manager="bot:manager")
    row = X.new_task(c, ANA, "Ship the importer", "ship")
    task_id, version = row["id"], row["version"]
    requirement_id = pipeline["requirements"]["Merge"][0]
    assert R.never_pushed_past(R.get(c, requirement_id))

    reason = "The change shipped in a different pull request."
    for actor in ("bot:builder", "human:cara"):
        with _refused("task_no_push_past"):
            E.move(c, task_id, E.NEXT, actor, reason, version)
    via = H.VIA.set("assistant")
    try:
        with _refused("task_no_push_past"):
            E.move(c, task_id, E.NEXT, by, reason, version)
    finally:
        H.VIA.reset(via)
    with _refused("task_not_met"):
        E.move(c, task_id, E.NEXT, by, seen_version=version)
    assert c.execute("SELECT COUNT(*) FROM answers WHERE visit_id=?", (row["visit"]["id"],)).fetchone()[0] == 0

    assert E.move(c, task_id, E.NEXT, by, reason, version)["status"] == "done"
    pushed = H._one(c, "SELECT * FROM answers WHERE visit_id=?", (row["visit"]["id"],))
    assert (pushed["by_id"], pushed["requirement_id"], pushed["answer"], pushed["notes"]) == (
        by,
        requirement_id,
        "pushed_past",
        reason,
    )
    move = H.task_history(c, task_id, provenance=True)[-1]
    assert move["field"] == "move"
    assert move["actor"] == by and move["note"] == reason
    assert json.loads(move["data"])["pushed_past"] == [{"id": requirement_id, "name": "PR merged"}]


def test_owner_moving_own_task_forward_satisfies_current_owner_done(c, general):
    row = X.new_task(c, ANA, "Finish quarterly checklist", assignee="bot:builder")
    # Non-owner still cannot move forward without a reason
    with _refused("task_not_met"):
        E.move(c, row["id"], E.NEXT, ANA)
    # Owner moving their own task forward counts as saying done (met, not pushed_past)
    done = E.move(c, row["id"], E.NEXT, "bot:builder", seen_version=row["version"])
    assert done["status"] == "done"
    left = H._one(c, "SELECT how, by_id FROM visits WHERE id=?", (row["visit"]["id"],))
    assert (left["how"], left["by_id"]) == ("met", "bot:builder")
    ans = H._one(c, "SELECT by_id, answer FROM answers WHERE visit_id=?", (row["visit"]["id"],))
    assert (ans["by_id"], ans["answer"]) == ("bot:builder", "done")
    move = H.task_history(c, row["id"], provenance=True)[-1]
    assert json.loads(move["data"])["reasons"] == ["Owner says done"]

    # Immediate Undo of that Done restores the visit and takes the auto-recorded owner_done back
    undone = E.move(c, row["id"], E.REOPEN, "bot:builder", seen_version=done["version"], undo_close=True)
    assert undone["status"] == "open" and undone["visit"]["id"] == row["visit"]["id"]
    assert H._one(c, "SELECT undone_at FROM answers WHERE visit_id=?", (row["visit"]["id"],))["undone_at"] is not None

    # Another unmet gate still holds the owner's move without writing an owner_done answer,
    # and points the owner at `tico task done` first.
    gated = X.new_task(c, ANA, "Publish pricing", assignee="bot:builder")
    E.add_requirement(c, gated["id"], ANA, "ok", ANA, "OK pricing")
    with _refused("task_not_met") as multi_ref:
        E.move(c, gated["id"], E.NEXT, "bot:builder", seen_version=gated["version"])
    assert "Say done first" in multi_ref.value.detail and "OK pricing" in multi_ref.value.detail
    assert any("tico task done" in cmd for cmd in (multi_ref.value.extra.get("next") or ()))
    assert c.execute("SELECT COUNT(*) FROM answers WHERE visit_id=?", (gated["visit"]["id"],)).fetchone()[0] == 0

    # A bound OK on a company task with unmet owner_done never leaks its confidential line in refusal detail or record
    from backend import task_asks as K

    secret_task = X.new_task(c, ANA, "Process vendor batch", assignee="bot:builder")
    email = {"to": ["vendor@acme.example"], "subject": "Wire", "body_sha256": "d" * 64}
    K.ask_ok(
        c,
        "bot:manager",
        ANA,
        "Pay secret wire INV-9911-ACME 5000 USD",
        shows=["email:e9"],
        subject="hq_reply:TK-99",
        content=email,
        task_id=secret_task["id"],
    )
    with _refused("task_not_met") as bound_ref:
        E.move(c, secret_task["id"], E.NEXT, "bot:builder", seen_version=E.task(c, secret_task["id"])["version"])
    assert "INV-9911-ACME" not in bound_ref.value.detail
    recorded = c.execute(
        "SELECT detail FROM refusals WHERE rule='task_not_met' ORDER BY rowid DESC LIMIT 1"
    ).fetchone()[0]
    assert "INV-9911-ACME" not in recorded

    # Stale or omitted seen_version on snooze/ask still refuses if the task ended (never reopens a closed task blindly)
    closed = X.new_task(c, ANA, "Old task", assignee="bot:builder")
    v_open = closed["version"]
    E.move(c, closed["id"], E.CLOSED, ANA, "No longer needed")
    for sv in (v_open, None):
        with _refused("task_changed"):
            E.snooze(c, closed["id"], "bot:builder", "Wait", "2026-12-20T00:00:00Z", seen_version=sv)
        with _refused("task_changed"):
            E.add_requirement(c, closed["id"], "bot:builder", "ok", ANA, "OK?", seen_version=sv)
    assert E.task(c, closed["id"])["status"] == "closed"


def test_pipeline_and_stage_lookup_accept_slug_separators_when_unique(c, general):
    X.pipeline(
        c,
        "dev_rev",
        "Development Review",
        (
            {"name": "In Progress", "owner": "bot:builder", "requirements": [{"kind": "owner_done"}]},
            {"name": "Code Review", "owner": "bot:reviewer", "requirements": [{"kind": "owner_done"}]},
        ),
        manager="bot:manager",
    )
    found = E.pipeline_named(c, ANA, "development-review")
    assert found["id"] == "dev_rev"
    row = X.new_task(c, ANA, "Audit slug lookup", "dev_rev")
    moved = E.move(c, row["id"], "code-review", "bot:builder", seen_version=row["version"])
    assert moved["stage"]["name"] == "Code Review"
    refiled = E.refile(c, row["id"], "development-review", "in_progress", ANA, "Back to progress")
    assert refiled["stage"]["name"] == "In Progress"

    # Ambiguous separator-normalized names and separator-only strings still refuse instead of guessing
    X.pipeline(c, "p1", "QA-Review", ({"name": "Work"},), manager="bot:manager")
    X.pipeline(c, "p2", "QA Review", ({"name": "Work"},), manager="bot:manager")
    with _refused("task_no_such_stage"):
        E.pipeline_named(c, ANA, "qa_review")
    with _refused("task_no_such_stage"):
        E.pipeline_named(c, ANA, "---")
