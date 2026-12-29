"""Moving a task to another pipeline (backend/task_engine.py `refile`, docs/pipelines-v3.md "Move to another
pipeline"): the same task, with its number and label, re-filed into a stage of another pipeline as a normal entry.

Synthetic rows only (backend/tests/helpers/engine.py): a Dev pipeline (prefix D) whose Ideas stage is left by hand, and
a Backlog pipeline with a by-hand On ice, a bot-owned Next up with a limit of one, and a person's OK.
"""

import pytest

from backend import task_effects
from backend import task_engine as E
from backend.store import H
from backend.tests.helpers import engine as X

ANA = X.ANA
DEV = (
    {"name": "Ideas", "by_hand": True},
    {"name": "Build", "owner": "bot:builder", "requirements": [{"kind": "owner_done"}]},
)
BACKLOG = (
    {"name": "On ice", "by_hand": True},
    {"name": "Next up", "owner": "bot:builder", "requirements": [{"kind": "owner_done"}]},
)


@pytest.fixture
def c(company):
    with company.transaction() as conn:
        yield conn


@pytest.fixture
def boards(c):
    X.bot(c, "builder")
    X.bot(c, "helper")
    X.pipeline(c)
    dev = X.pipeline(c, "dev", "Dev", DEV)
    backlog = X.pipeline(c, "backlog", "Backlog", BACKLOG)
    c.execute("UPDATE pipelines SET prefix='D' WHERE id='dev'")
    c.execute("UPDATE pipelines SET prefix='B' WHERE id='backlog'")
    return {"dev": dev, "backlog": backlog}


def _published(monkeypatch):
    seen = []
    real = task_effects._publish

    def spy(conn, name, row, actor, change, revision):
        seen.append((name, change))
        return real(conn, name, row, actor, change, revision)

    monkeypatch.setattr(task_effects, "_publish", spy)
    return seen


def test_the_number_a_numbered_pipeline_gives_is_ticos_not_the_filers(c, boards):
    """The task's chat read "You numbered it #561": the history line had the filer as its actor. Tico gives it."""
    row = X.new_task(c, ANA, "Old Trello idea", "dev", assignee=ANA)
    event = H._one(c, "SELECT actor_id, new FROM history_events WHERE subject_id=? AND kind='number'", (row["id"],))
    assert (event["actor_id"], int(event["new"])) == (H.TICO_ACTOR, row["number"])


def test_a_moved_task_keeps_its_number_label_and_history_and_enters_the_new_stage(c, boards, monkeypatch):
    row = X.new_task(c, ANA, "Old Trello idea", "dev", assignee=ANA)
    number, label = row["number"], H.ticket_refs(c, [row["id"]])[row["id"]]["label"]
    assert label == f"D{number}"
    E.snooze(c, row["id"], ANA, "later", None)
    seen = _published(monkeypatch)
    moved = E.refile(c, row["id"], "Backlog", "On ice", ANA, "parked")
    assert (moved["pipeline_id"], moved["stage_id"], moved["status"]) == ("backlog", "backlog-on-ice", "open")
    assert moved["number"] == number and moved["version"] == row["version"] + 1
    assert H.ticket_refs(c, [row["id"]])[row["id"]]["label"] == f"D{number}", "the label is the task's, not the board's"
    assert moved["snooze"] is None, "a snooze sets a task aside in one stage"
    left = H._one(c, "SELECT * FROM visits WHERE id=?", (row["visit"]["id"],))
    assert (left["how"], left["why"], left["by_id"]) == ("moved", "parked", ANA)
    assert moved["visit"]["entered_how"] == "moved" and moved["visit"]["stage_id"] == "backlog-on-ice"
    event = H._one(
        c, "SELECT * FROM history_events WHERE subject_id=? AND kind='move' ORDER BY rowid DESC LIMIT 1", (row["id"],)
    )
    data = H._json(event["data"], {})
    assert (event["old"], event["new"], event["note"]) == ("dev-ideas", "backlog-on-ice", "parked")
    assert (data["move"], data["from_pipeline"], data["to_pipeline"]) == ("moved", "dev", "backlog")
    names = [name for name, _ in seen]
    assert names == ["task.step_changed", "task.moved"]
    change = dict(seen)["task.moved"]
    assert (change["from_stage"], change["to_stage"], change["by"]) == ("dev-ideas", "backlog-on-ice", ANA)
    assert X.wakes(c, row["id"]) == [], "a by-hand stage wakes nobody"
    assert X.guard_closed(c)


def test_a_bot_owned_work_stage_wakes_its_bot_once_on_refile(c, boards):
    first = X.new_task(c, ANA, "Fix the export", "dev", assignee=ANA)
    second = X.new_task(c, ANA, "Fix the import", "dev", assignee=ANA)
    moved = E.refile(c, first["id"], "backlog", "Next up", ANA)
    assert moved["owner_id"] == "bot:builder", "the new stage's owner rule sets the owner"
    assert [who for _, who in X.wakes(c, first["id"])] == ["bot:builder"]
    moved_second = E.refile(c, second["id"], "backlog", "Next up", ANA)
    assert moved_second["pipeline_id"] == "backlog" and moved_second["stage_id"] == "backlog-next-up"


def test_a_bot_says_why_and_never_lands_a_task_past_a_persons_ok(c, boards):
    X.pipeline(
        c,
        "legal",
        "Legal",
        (
            {"name": "Sign", "requirements": [{"kind": "ok", "person": ANA, "who_oks": "people_only"}]},
            {"name": "File", "owner": "bot:builder", "requirements": [{"kind": "owner_done"}]},
        ),
    )
    row = X.new_task(c, ANA, "File the lease", "dev", assignee=ANA)
    with pytest.raises(H.Refused, match="task_why"):
        E.refile(c, row["id"], "backlog", None, "bot:helper", seen_version=row["version"])
    with pytest.raises(H.Refused, match="task_needs_person"):
        E.refile(c, row["id"], "legal", "File", "bot:helper", "It is a lease", seen_version=row["version"])
    moved = E.refile(c, row["id"], "backlog", None, "bot:helper", "Not this quarter", seen_version=row["version"])
    assert moved["stage_id"] == "backlog-on-ice", "no stage named: the pipeline's first"


def test_a_running_turn_holds_another_bot_but_allows_a_person_to_move(c, boards):
    row = X.new_task(c, ANA, "Fix the export", "dev")
    built = E.move(c, row["id"], "Build", ANA)
    X.ran(c, row["id"], "bot:builder", state="running", at="2999-01-01T00:00:00.000000Z")
    with pytest.raises(H.Refused, match="task_turn_running"):
        E.refile(c, row["id"], "backlog", None, "bot:helper", "Parked", seen_version=built["version"])
    moved = E.refile(c, row["id"], "backlog", None, ANA)
    assert moved["pipeline_id"] == "backlog"
    assert E.turn_running(c, row["id"]) == "builder"


def test_refiling_ended_tasks_keeps_status_unless_work_is_requested(c, boards):
    done = X.new_task(c, ANA, "Shipped the export", "dev", assignee=ANA)
    finished = E.move(c, done["id"], E.DONE, ANA, "shipped")
    closed = X.new_task(c, ANA, "Never mind", "dev", assignee=ANA)
    dropped = E.move(c, closed["id"], E.CLOSED, ANA, "dropped")
    a = E.refile(c, done["id"], "backlog", None, ANA)
    b = E.refile(c, closed["id"], "backlog", "Closed", ANA)
    assert (a["status"], a["stage_id"], a["done_at"]) == ("done", "backlog-done", finished["done_at"])
    assert (b["status"], b["stage_id"], b["closed_at"]) == ("closed", "backlog-closed", dropped["closed_at"])
    assert X.wakes(c, done["id"]) == X.wakes(c, closed["id"]) == []

    with pytest.raises(H.Refused, match="identity"):
        E.refile(c, done["id"], "dev", "Build", "bot:helper", "Resume", seen_version=a["version"])
    reopened = E.refile(c, done["id"], "dev", "Build", ANA)
    assert (reopened["status"], reopened["stage_id"], reopened["done_at"]) == ("open", "dev-build", None)
    assert len(X.wakes(c, done["id"], "bot:builder")) == 1
    restored = E.refile(c, closed["id"], "dev", "Ideas", ANA)
    assert (restored["status"], restored["stage_id"], restored["closed_at"]) == ("open", "dev-ideas", None)


def test_open_asks_end_with_the_old_visit_and_sub_tasks_stay_open(c, boards):
    row = X.new_task(c, ANA, "Plan the launch", "dev", assignee=ANA)
    sub = X.new_task(c, ANA, "Book the venue", "general", assignee=ANA, parent=row["id"])
    asked = E.add_requirement(c, row["id"], ANA, "ok", "human:ben", "OK the plan")
    E.refile(c, row["id"], "backlog", None, ANA)
    gone = H._one(c, "SELECT withdrawn_at FROM requirements WHERE id=?", (asked["requirement_id"],))
    assert gone["withdrawn_at"], "the old stage's asks are withdrawn"
    assert E.task(c, sub["id"])["status"] == "open", "sub-tasks stay in their own pipelines"
    assert c.execute("SELECT 1 FROM links WHERE to_task_id=?", (sub["id"],)).fetchone(), "the link stays"


def test_the_hand_off_the_old_stage_filed_closes_as_after_back_and_a_sub_task_stays(c, boards):
    X.pipeline(c, "sales", "Sales", ({"name": "Contract", "on_enter": {"file_into": "general"}},))
    deal = X.new_task(c, ANA, "Acme deal", "sales", assignee=ANA)
    handoff = c.execute(
        "SELECT to_task_id FROM links WHERE from_task_id=? AND kind='handoff'", (deal["id"],)
    ).fetchone()
    sub = X.new_task(c, ANA, "Call Acme", "general", assignee=ANA, parent=deal["id"])
    E.refile(c, deal["id"], "backlog", None, ANA, "Not this quarter")
    assert handoff and E.task(c, handoff[0])["status"] == "closed", "what the stage did on entering is undone"
    assert E.task(c, sub["id"])["status"] == "open"


def test_a_refiled_task_that_depends_on_its_hand_off_ends_with_one_open_visit(c, boards):
    """FV-14 bug 3 (as a customer's #95 was for `move`): the old visit ends before what its stage filed closes. Closing the
    hand-off releases a task that depends on it (task_depends.release); with its visit still open that moved it on
    from inside the refile, and the refile then opened a second visit beside it."""
    from backend import task_relations as TR

    stages = (
        {
            "name": "Contract",
            "owner": "bot:builder",
            "on_enter": {"file_into": "general"},
            "requirements": [{"kind": "owner_done"}],
        },
        {"name": "Signed", "owner": "bot:builder", "requirements": [{"kind": "owner_done"}]},
    )
    X.pipeline(c, "sales", "Sales", stages)
    deal = X.new_task(c, ANA, "Acme deal", "sales", assignee=ANA)
    [handoff] = c.execute(
        "SELECT to_task_id FROM links WHERE from_task_id=? AND kind='handoff'", (deal["id"],)
    ).fetchone()
    assert TR.relate(c, ANA, deal["id"], handoff, "depends_on")
    X.say_done(c, E.task(c, deal["id"]))  # its own work is finished: only the hand-off holds it
    assert E.task(c, deal["id"])["stage"]["name"] == "Contract"
    E.refile(c, deal["id"], "backlog", None, ANA, "Not this quarter")
    assert E.task(c, handoff)["status"] == "closed"
    opened = c.execute("SELECT stage_id FROM visits WHERE task_id=? AND left_at IS NULL", (deal["id"],)).fetchall()
    assert [r[0] for r in opened] == [E.task(c, deal["id"])["stage_id"]]
    assert E.task(c, deal["id"])["pipeline_id"] == "backlog"


def test_a_task_made_without_a_prefix_keeps_no_label_after_it_moves(c, boards):
    c.execute("UPDATE pipelines SET prefix=NULL WHERE id='general'")  # a pipeline with no prefix, as General had
    row = X.new_task(c, ANA, "Untitled", "general", assignee=ANA)
    c.execute("UPDATE tasks SET prefix=NULL WHERE id=?", (row["id"],))  # made before prefixes were kept
    E.refile(c, row["id"], "backlog", None, ANA)
    assert H.ticket_refs(c, [row["id"]])[row["id"]]["label"] is None, "General has no prefix: not B<number> now"
