"""A pipeline's and a stage's Goal and the notes that add lines to it (backend/pipeline_notes.py): who adds, edits,
retires them (whoever may change the pipeline, a bot as well as a person, with no approval step); what a task's turn is
handed; and the migration that merged notes into Goals and retired old proposals.

The org (backend/tests/helpers/org_rules.py): Ana owns the company, Ben and Cara are plain members, Ops and Finance are
bots. Engineering is managed by the bot Finance; Product by nobody."""

import importlib

import pytest

from backend import pipeline_notes as N
from backend import run_triggers as RT
from backend.models import RunNotes
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import assign, claim, get, post, ready, runner
from backend.tests.helpers.org_rules import org
from backend.tests.helpers.run_triggers import USAGE, start
from backend.tests.helpers.sql import query

BUILD, QA = "eng-build", "eng-qa"
HEAVY = {
    "note": "Heavy checks run one at a time per machine; big test runs go to RunsOn.",
    "why": "A type check took the shared machine offline.",
    "since": "2026-11-18",
    "evidence": "#4232",
}
APPROVAL = {
    "stage": "QA",
    "note": "A pending approval is the ask: don't send the approver a separate question on the task.",
    "why": "Approvers got two cards for one decision.",
    "since": "2026-11-18",
    "evidence": "#4237",
    "guard": "approval_first",
}


def engineering(api):
    org(api)
    with api.app.state.store.transaction() as c:
        X.pipeline(
            c,
            "eng",
            "Engineering",
            stages=({"name": "Build", "owner": "assignee"}, {"name": "QA", "owner": "assignee"}),
            manager="bot:finance",
        )
        X.pipeline(c, "prod", "Product", stages=({"name": "Spec", "owner": "assignee"},))


def notes(api, pipeline="eng", state="active", token="cara-test"):
    return get(api, f"pipelines/{pipeline}/notes?state={state}", token=token)


def turn_notes(api, task_id):
    with api.app.state.store.read() as c:
        return N.for_task(c, X.E.task(c, task_id))


def goal(api, stage=None, pipeline="eng"):
    with api.app.state.store.read() as c:
        if stage:
            return c.execute("SELECT purpose FROM stages WHERE id=?", (stage,)).fetchone()[0]
        return c.execute("SELECT goal FROM pipelines WHERE id=?", (pipeline,)).fetchone()[0] or ""


def blank(api, pipeline):
    """A pipeline with no Goal, nor any on its stages: its turns are handed nothing."""
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE pipelines SET goal='' WHERE id=?", (pipeline,))
        c.execute("UPDATE stages SET purpose='' WHERE pipeline_id=?", (pipeline,))


def in_force(api, fields, stage=None, state="active", by="human:ana"):
    """A note still in force, as the merge left one whose Goal had no room for it; or, with `state` proposed, a bot's
    proposal from before proposals were removed."""
    with api.app.state.store.transaction() as c:
        data = N._fields(fields)
        return N._insert(c, by, N._pipeline(c, "eng"), N._stage(c, "eng", stage), data, state)


def test_a_person_who_may_change_the_pipeline_adds_a_line_to_its_goal_and_the_note_is_kept_merged(api):
    engineering(api)
    # A plain member may not, and neither may a bot with no rights on the pipeline: refused the same way.
    person = post(api, "pipelines/eng/notes", HEAVY, token="cara-test", expected=403)
    bot = post(api, "pipelines/eng/notes", HEAVY, token="ops-test", expected=403)
    assert bot["error"]["detail"] == person["error"]["detail"]
    post(api, "pipelines/eng/notes", {**HEAVY, "why": " "}, expected=422)
    post(api, "pipelines/eng/notes", {**APPROVAL, "stage": "Spec"}, expected=422)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE stages SET purpose='Check it works.' WHERE id=?", (QA,))
    heavy = post(api, "pipelines/eng/notes", HEAVY)
    approval = post(api, "pipelines/eng/notes", APPROVAL)
    # Each is a line of its Goal at once: the pipeline's, empty before, and QA's after its own text. The why rides
    # along only when short; the note keeps it in full, retired with the line that says where it went.
    assert goal(api) == (
        "- Heavy checks run one at a time per machine; big test runs go to RunsOn. "
        "(why: A type check took the shared machine offline)"
    )
    assert goal(api, QA) == (
        "Check it works.\n- A pending approval is the ask: don't send the approver a separate question on the task. "
        "(why: Approvers got two cards for one decision)"
    )
    assert (heavy["state"], heavy["stage_id"]) == ("retired", None)
    assert (approval["state"], approval["stage_id"]) == ("retired", QA)
    assert notes(api)["notes"] == []
    merged = notes(api, state="retired")
    assert [ch["line"] for ch in merged["notes"][0]["changes"]][-1] == N.MERGED
    # A Goal with no room for the line refuses it, and nothing is written.
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE stages SET purpose=? WHERE id=?", ("x" * (N.GOAL_MAX - 20), BUILD))
    post(api, "pipelines/eng/notes", {**APPROVAL, "stage": "Build"}, expected=409)
    assert goal(api, BUILD) == "x" * (N.GOAL_MAX - 20)


def test_a_bot_that_manages_the_pipeline_changes_its_goal_directly_and_its_history_names_it(api):
    engineering(api)
    # Finance manages Engineering: it adds a line, appended at once with no approval step.
    added = post(api, "pipelines/eng/notes", APPROVAL, token="finance-test")
    assert goal(api, QA).endswith("- " + APPROVAL["note"] + " (why: Approvers got two cards for one decision)")
    assert added["state"] == "retired" and added["created_by"] == "bot:finance"
    with api.app.state.store.read() as c:
        assert [(ch["by_id"], ch["kind"]) for ch in N.changes(c, added["id"])] == [
            ("bot:finance", "added"),
            ("bot:finance", "retired"),
        ]
    # And edits and retires a note in force, each change kept with who made it and why.
    heavy = in_force(api, HEAVY)
    path = f"pipeline-notes/{heavy['id']}"
    tighter = {"note": "Heavy checks run one at a time per machine.", "line": "Tightened: RunsOn is optional."}
    post(api, path, tighter, token="ops-test", expected=403)
    post(api, path, tighter, token="finance-test")
    post(api, f"{path}/retire", {"reason": "The guard covers it now."}, token="ops-test", expected=403)
    post(api, f"{path}/retire", {"reason": "The guard covers it now."}, token="finance-test")
    with api.app.state.store.read() as c:
        kept = [(ch["by_id"], ch["kind"], ch["line"]) for ch in N.changes(c, heavy["id"])]
    assert kept == [
        ("bot:finance", "edited", "Tightened: RunsOn is optional."),
        ("bot:finance", "retired", "The guard covers it now."),
    ]


def test_a_note_still_in_force_is_edited_and_retired_and_every_change_says_why(api):
    engineering(api)
    heavy = in_force(api, HEAVY)
    path = f"pipeline-notes/{heavy['id']}"
    loosened = {"note": "Heavy checks run one at a time per machine; runs over 100 tests go to RunsOn."}
    post(api, path, loosened, expected=422)
    # An edit keeps the note's scope: a stage sent with it is refused, never silently dropped.
    post(api, path, {**loosened, "line": "Moved to QA.", "stage": "QA"}, expected=422)
    post(api, path, {**loosened, "line": "Loosened: small runs stay local."}, token="cara-test", expected=403)
    post(api, path, {**loosened, "line": "Loosened: small runs stay local.", "revision": 2}, expected=409)
    edited = post(api, path, {**loosened, "line": "Loosened: small runs stay local.", "revision": 1})
    assert edited["revision"] == 2 and edited["why"] == HEAVY["why"]
    listed = notes(api)
    assert [n["id"] for n in listed["notes"]] == [heavy["id"]]
    assert [ch["line"] for ch in listed["notes"][0]["changes"]] == ["Loosened: small runs stay local."]

    # Retired: it stays readable with its line and reaches no turn.
    post(api, f"{path}/retire", {"reason": ""}, expected=422)
    post(api, f"{path}/retire", {"reason": "RunsOn now takes every run."})
    assert notes(api)["notes"] == []
    assert [n["state"] for n in notes(api, state="retired")["notes"]] == ["retired"]
    post(api, path, {**loosened, "line": "again"}, expected=409)


def test_a_task_is_handed_its_pipeline_and_stage_goals_and_nothing_when_they_are_empty(api):
    engineering(api)
    with api.app.state.store.transaction() as c:
        task = X.new_task(c, "human:ana", "Fix the smoke test", "eng", assignee="bot:ops")
        other = X.new_task(c, "human:ana", "Write the spec", "prod", assignee="bot:ops")
        loose = X.new_task(c, "human:ana", "Tidy up", assignee="bot:ops")
    assert turn_notes(api, task["id"]) == {}
    # General's Goal is its preset's, read like any other; with none, its turn is handed nothing.
    assert turn_notes(api, loose["id"])["pipeline"].startswith("Goal for General")
    blank(api, loose["pipeline_id"])
    assert turn_notes(api, loose["id"]) == {}
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE pipelines SET goal='Ship reviewed work.' WHERE id='eng'")
        c.execute("UPDATE stages SET purpose='Check the change against its spec.' WHERE id=?", (QA,))
    post(api, "pipelines/eng/notes", HEAVY)
    got = turn_notes(api, task["id"])
    # In Build: the pipeline's Goal with its merged line; QA's Goal is not Build's.
    assert set(got) == {"pipeline"}
    assert got["pipeline"].startswith(
        "Goal for Engineering (what it is for and what to know; follow it):\nShip reviewed work.\n- Heavy checks"
    )
    assert "propose" not in got["pipeline"]
    with api.app.state.store.transaction() as c:
        X.E.move(c, task["id"], QA, "human:ana", "Ready for QA")
    got = turn_notes(api, task["id"])
    qa_goal = "Goal for QA (what it is for and what to know; follow it):\nCheck the change against its spec."
    assert got["stage"] == qa_goal
    # A note the merge left in force is read after the Goal, with its why, since and evidence.
    in_force(api, APPROVAL, stage=QA)
    kept = "Why: Approvers got two cards for one decision. Since 2026-11-18 (#4237)."
    assert kept in turn_notes(api, task["id"])["stage"]
    post(api, "pipelines/eng/notes", {**APPROVAL, "guard": "no_such_guard"}, expected=422)
    # Another pipeline's task gets none of them.
    assert turn_notes(api, other["id"]) == {}
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE pipelines SET goal='' WHERE id='eng'")
    assert set(turn_notes(api, task["id"])) == {"stage"}


def test_the_claim_carries_the_notes_beside_the_task_and_none_when_there_are_none(api):
    engineering(api)
    r = runner(api)
    for bot in ("ops", "cpo"):
        assign(api, r, bot)
    ready(api, r, ["ops", "cpo"])

    def task_for(bot, title):
        with api.app.state.store.transaction() as c:
            return H.task_create(c, H.TICO_ACTOR, title, "Do it.", f"bot:{bot}", lint=False)

    plain = task_for("ops", "Tidy the export")
    blank(api, plain["pipeline_id"])
    first = claim(api, r)
    assert first["task"]["id"] == plain["id"] and "pipeline_notes" not in first
    post(api, f"pipelines/{plain['pipeline_id']}/notes", HEAVY)
    noted = task_for("cpo", "Fix the smoke test")
    second = claim(api, r)
    assert second["task"]["id"] == noted["id"]
    assert second["pipeline_notes"] == {"pipeline": turn_notes(api, noted["id"])["pipeline"]}
    assert second["pipeline_notes"]["pipeline"].startswith("Goal for ")
    # The notes ride beside the task, never in it, so the task's digest and its printed form stay as they were.
    assert "notes" not in second["task"] and "pipeline_notes" not in second["task"]


def test_a_run_records_the_lists_its_claim_offered_and_what_the_runner_says_its_prompt_did_with_them(api):
    # The run's stored input is only its message, so this is how anyone checks the notes reached the bot.
    engineering(api)
    r = runner(api)
    for bot in ("ops", "cpo"):
        assign(api, r, bot)
    ready(api, r, ["ops", "cpo"])

    def task_for(bot, title):
        with api.app.state.store.transaction() as c:
            return H.task_create(c, H.TICO_ACTOR, title, "Do it.", f"bot:{bot}", lint=False)

    def run(attempt, sent=None):
        start(api, r, attempt)
        body = {"outcome": "completed", "last_seq": 0, "text": "", "usage": USAGE}
        post(api, f"attempts/{attempt['id']}/complete", {**body, **({"notes": sent} if sent else {})}, r["token"])
        with api.app.state.store.read() as c:
            row = H.turn(c, attempt["id"])
        return row["notes_offered"], row["notes_sent"]

    plain = task_for("ops", "Tidy the export")
    blank(api, plain["pipeline_id"])
    first = claim(api, r)
    assert first["task"]["id"] == plain["id"]
    assert run(first) == (None, None)
    post(api, f"pipelines/{plain['pipeline_id']}/notes", HEAVY)
    task_for("cpo", "Fix the smoke test")
    second = claim(api, r)
    assert run(second, {"pipeline": "given"}) == ("pipeline", '{"pipeline": "given"}')
    # An older runner sends no report: the query docs/dev/hub-sql.md gives finds that run, through tico sql.
    task_for("cpo", "Fix the flaky upload")
    older = claim(api, r)
    assert run(older) == ("pipeline", None)
    unreported = query(
        api,
        "SELECT a.id, a.bot_id, n.offered FROM attempt_notes n JOIN attempts a ON a.id = n.attempt_id "
        "WHERE n.offered IS NOT NULL AND n.sent IS NULL AND a.settled_at IS NOT NULL",
    )
    assert unreported["rows"] == [[older["id"], "cpo", "pipeline"]]


@pytest.mark.parametrize("refs", ['{"command": "compact"}', '{"goal_action": "set", "goal_objective": "Ship it."}'])
def test_a_command_turn_is_offered_no_notes_and_a_late_result_still_records_its_report(api, refs):
    engineering(api)
    r = runner(api)
    assign(api, r, "ops")
    ready(api, r, ["ops"])
    with api.app.state.store.transaction() as c:
        task = H.task_create(c, H.TICO_ACTOR, "Fix the smoke test", "Do it.", "bot:ops", lint=False)
    post(api, f"pipelines/{task['pipeline_id']}/notes", HEAVY)
    assert turn_notes(api, task["id"])  # the task has notes a plain turn would be offered
    with api.app.state.store.transaction() as c:
        # The person typed a command (/compact) to the bot on its task, its prompt only that; or a goal control, which
        # sends the harness its objective and not the prompt.
        c.execute("UPDATE messages SET refs=? WHERE conversation_id=?", (refs, task["conversation_id"]))
    typed = claim(api, r)
    assert typed["task"]["id"] == task["id"] and "pipeline_notes" not in typed
    start(api, r, typed)
    with api.app.state.store.transaction() as c:
        assert H.turn(c, typed["id"])["notes_offered"] is None
        # A result filed after its lease expired settled the run: its report is still kept.
        c.execute("UPDATE attempts SET settled_at=? WHERE id=?", (H.now(), typed["id"]))
        assert RT.notes(c, typed["id"], RunNotes(pipeline="held")) == 1
        assert H.turn(c, typed["id"])["notes_sent"] == '{"pipeline": "held"}'


def test_the_upgrade_merges_notes_in_force_into_their_goal_keeps_one_that_has_no_room_and_retires_proposals(api):
    migration = importlib.import_module("backend.migrations.20261206070528_goal_takes_notes")
    engineering(api)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE stages SET purpose='Check it works.' WHERE id=?", (QA,))
        c.execute("UPDATE stages SET purpose=? WHERE id=?", ("x" * (N.GOAL_MAX - 10), BUILD))
        version = c.execute("SELECT settings_version FROM pipelines WHERE id='eng'").fetchone()[0]
    heavy = in_force(api, HEAVY)
    first = in_force(api, APPROVAL, stage=QA)
    second = in_force(api, {**APPROVAL, "note": "Say which tests ran.", "why": "x" * (N.GOAL_WHY_MAX + 1)}, stage=QA)
    full = in_force(api, {**APPROVAL, "note": "Build it small."}, stage=BUILD)
    proposed = in_force(api, HEAVY | {"note": "Merge at night."}, state="proposed", by="bot:ops")

    with api.app.state.store.transaction() as c:
        migration.up(c)
    # In their order, after the Goal's own text; a long why stays on the note only.
    assert goal(api, QA) == f"Check it works.\n{N.goal_line(first)}\n- Say which tests ran."
    assert goal(api) == N.goal_line(heavy)
    # Build's Goal had no room: it is as it was, and its note is still in force and still read.
    assert goal(api, BUILD) == "x" * (N.GOAL_MAX - 10)
    with api.app.state.store.read() as c:
        got = {n["id"]: N.get(c, n["id"])["state"] for n in (heavy, first, second, full, proposed)}
        merged = [ch["line"] for ch in N.changes(c, first["id"])]
        dropped = [ch["line"] for ch in N.changes(c, proposed["id"])]
        after = c.execute("SELECT settings_version FROM pipelines WHERE id='eng'").fetchone()[0]
    assert got == {
        heavy["id"]: "retired",
        first["id"]: "retired",
        second["id"]: "retired",
        full["id"]: "active",
        proposed["id"]: "retired",
    }
    assert merged == [N.MERGED] and after > version
    # An old proposal is kept, retired with its reason, and never reaches a Goal.
    assert dropped == [migration.PROPOSALS_REMOVED] and "Merge at night." not in goal(api)
    # Again, nothing changes.
    with api.app.state.store.transaction() as c:
        migration.up(c)
    assert goal(api, QA).count("Say which tests ran.") == 1 and goal(api) == N.goal_line(heavy)
