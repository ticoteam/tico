"""Archiving a bot hands over all its work (spec "Archived bot hands over all its work", task #6831): the heir becomes
the task's owner and "who the task is for", so later stages held by the assignee follow it; and a task that still
enters such a stage for an archived bot goes to the pipeline's next builder, with a note.

Synthetic rows only (backend/tests/helpers/engine.py): an Engineering-like pipeline whose Build picks from two active
Builders and becomes the task's owner, with Review (a pick that holds only the review), Fixes and QA held by the task's
assignee. Builder 3 is off the pick list, as on Tico Team after 26 Nov.
"""

import pytest

from backend import settings_admin as SA
from backend import task_engine as E
from backend.store import H
from backend.tests.helpers import engine as X

ANA = X.ANA
BUILDERS = ["bot:builder", "bot:builder2"]
DONE = [{"kind": "owner_done"}]
STAGES = (
    {
        "name": "Build",
        "owner": "pick",
        "pick": {"bots": BUILDERS, "how": "turns", "prefer": "anyone", "owns_task": True},
        "requirements": DONE,
    },
    {
        "name": "Review",
        "owner": "pick",
        "pick": {"bots": ["bot:reviewer"], "how": "turns", "prefer": "anyone", "owns_task": False},
        "requirements": DONE,
    },
    {"name": "Fixes", "owner": "assignee", "requirements": DONE},
    {"name": "QA", "owner": "assignee", "requirements": DONE},
)


@pytest.fixture
def c(company):
    with company.transaction() as conn:
        yield conn


@pytest.fixture
def eng(c):
    for slug in ("builder", "builder2", "builder3", "reviewer", "manager"):
        X.bot(c, slug)
    X.pipeline(c, manager="bot:manager")
    return X.pipeline(c, "eng", "Engineering", STAGES, manager="bot:manager")


def _builder3_task(c, title="Route-level turn settlement tests"):
    made = H.task_create(c, ANA, title, "What to do.", "bot:builder3", pipeline="eng", lint=False)
    row = E.task(c, made["id"])
    assert (row["owner_id"], row["assignee_id"]) == ("bot:builder3", "bot:builder3")
    return row


def _notes(c, task_id):
    rows = c.execute(
        "SELECT note FROM history_events WHERE subject_type='task' AND subject_id=? AND note LIKE '%archived%'",
        (task_id,),
    ).fetchall()
    return [r[0] for r in rows]


def _last(c, eng, bot):
    c.execute(
        "INSERT OR REPLACE INTO stage_pick_turns (stage_id, bot_id, at) VALUES (?,?,?)",
        (eng["stages"]["Build"], bot, H.now()),
    )


def test_ac1_to_ac3_the_26_nov_sequence_fixes_and_qa_follow_the_heir_the_person_picked(c, eng):
    row = _builder3_task(c)
    in_review = E.move(c, row["id"], "Review", ANA, "Ready for review")
    assert in_review["owner_id"] == "bot:reviewer"

    SA.archive_bot(c, ANA, "builder3", successor="builder2", revoke_agent=False)

    after = E.task(c, row["id"])
    assert (after["owner_id"], after["assignee_id"]) == ("bot:reviewer", "bot:builder2")  # Review stays the reviewer's
    assert _notes(c, row["id"]) == ["builder3 was archived. This task is now for builder2 (Ana picked builder2)."]

    fixes = E.move(c, row["id"], "Fixes", ANA, "Two findings")
    assert fixes["owner_id"] == "bot:builder2"
    assert X.wakes(c, row["id"], "bot:builder2")
    qa = E.move(c, row["id"], "QA", ANA, "Fixed")
    assert qa["owner_id"] == "bot:builder2"


def test_ac1_an_owned_task_in_fixes_moves_owner_and_assignee_as_one_reassign(c, eng):
    row = _builder3_task(c)
    E.move(c, row["id"], "Fixes", ANA, "Straight to fixes")

    SA.archive_bot(c, ANA, "builder3", successor="builder2", revoke_agent=False)

    after = E.task(c, row["id"])
    assert (after["owner_id"], after["assignee_id"]) == ("bot:builder2", "bot:builder2")
    reassigns = c.execute(
        "SELECT note FROM history_events WHERE subject_type='task' AND subject_id=? AND kind='reassign'", (row["id"],)
    ).fetchall()
    assert [r[0] for r in reassigns] == ["builder3 was archived. This task is now for builder2 (Ana picked builder2)."]


def test_ac4_with_the_default_heir_a_build_task_goes_to_on_decks_next_builder_not_the_person(c, eng):
    row = _builder3_task(c)
    _last(c, eng, "bot:builder")

    SA.archive_bot(c, ANA, "builder3", revoke_agent=False)

    after = E.task(c, row["id"])
    assert (after["owner_id"], after["assignee_id"]) == ("bot:builder2", "bot:builder2")
    assert _notes(c, row["id"]) == ["builder3 was archived. This task is now for builder2 (next in Build)."]


def test_ac5_a_pipeline_with_no_owning_pick_gives_the_task_to_the_person_who_runs_the_bot(c, eng):
    X.bot(c, "writer")
    owned = H.task_create(c, ANA, "Write the launch note", "Draft it.", "bot:writer", lint=False)["id"]

    SA.archive_bot(c, ANA, "writer", revoke_agent=False)

    assert H.task(c, owned)["owner_id"] == "human:ana"


def test_ac6_a_task_reopened_into_fixes_for_an_archived_bot_goes_to_the_next_builder_with_a_note(c, eng):
    row = _builder3_task(c)
    E.move(c, row["id"], "Done", ANA, "Shipped")
    SA.archive_bot(c, ANA, "builder3", revoke_agent=False)  # a done task is left as it is
    assert E.task(c, row["id"])["assignee_id"] == "bot:builder3"
    _last(c, eng, "bot:builder2")

    fixes = E.move(c, row["id"], "Fixes", ANA, "Reopened: the fix regressed")

    assert (fixes["owner_id"], fixes["assignee_id"]) == ("bot:builder", "bot:builder")
    assert X.wakes(c, row["id"], "bot:builder")
    assert _notes(c, row["id"]) == ["builder3 was archived. This task is now for builder (next in Build)."]


def test_ac7_with_every_builder_paused_a_task_for_an_archived_bot_goes_to_the_manager(c, eng):
    row = _builder3_task(c)
    E.move(c, row["id"], "Done", ANA, "Shipped")
    SA.archive_bot(c, ANA, "builder3", revoke_agent=False)
    for slug in ("builder", "builder2"):
        c.execute("DELETE FROM assignments WHERE bot=?", (slug,))  # no computer: paused

    fixes = E.move(c, row["id"], "Fixes", ANA, "Reopened")

    assert fixes["owner_id"] == "bot:manager"
    assert X.wakes(c, row["id"], "bot:manager")


def test_a_paused_assignee_keeps_its_task_its_work_waits_for_it(c, eng):
    row = _builder3_task(c)
    E.move(c, row["id"], "Review", ANA, "Ready for review")
    c.execute("DELETE FROM assignments WHERE bot='builder3'")  # paused, not archived

    fixes = E.move(c, row["id"], "Fixes", ANA, "Two findings")

    assert fixes["owner_id"] == "bot:builder3"
    assert _notes(c, row["id"]) == []
