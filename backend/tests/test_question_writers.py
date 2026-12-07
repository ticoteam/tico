"""Every writer asks a question in a comment that @mentions the person: the engine refuses a question ask, a bot's OK
shows what it approves, and a question still open from before, kept in `old_questions` since questions became
comments, is taken back and its bot woken to ask again by the migration that drops that table
(20261206043301_drop_old_questions), so a file upgraded from before keeps none of them unasked.
Synthetic rows only: the fictional company's people and bots (backend/tests/helpers/engine.py)."""

import importlib
import json

import pytest

from backend import task_engine as E
from backend import waiting_on as W
from backend.store import H
from backend.tests.helpers import engine as X

# `old_questions` as the release that made questions comments left it (backend/migrations/baseline.sql has it no more).
OLD_QUESTIONS = (
    "CREATE TABLE IF NOT EXISTS old_questions (id TEXT PRIMARY KEY, visit_id TEXT NOT NULL, task_id TEXT NOT NULL, "
    "added_by_id TEXT, line TEXT NOT NULL DEFAULT '', choices TEXT, created_at TEXT NOT NULL)"
)
DROP = importlib.import_module("backend.migrations.20261206043301_drop_old_questions")
ANA = X.ANA
BEN = "human:ben"
BUILDER = "bot:builder"


@pytest.fixture
def c(company):
    with company.transaction() as conn:
        yield conn


@pytest.fixture
def general(c):
    for slug in ("builder", "reviewer", "manager"):
        X.bot(c, slug)
    return X.pipeline(c, manager="bot:manager")


def _seen(c, task_id):
    return E.task(c, task_id)["version"]


def test_a_question_is_refused_as_an_ask_and_an_ok_is_the_only_kind(c, general):
    task_id = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)["id"]
    with pytest.raises(H.Refused, match="tico task comment"):
        E.add_requirement(c, task_id, BUILDER, "answer", ANA, "Which tone?", seen_version=_seen(c, task_id))
    with pytest.raises(H.Refused, match="Only an OK"):
        E.add_requirement(c, task_id, ANA, "page", BEN, "Look at this", seen_version=_seen(c, task_id))
    assert c.execute("SELECT count(*) FROM requirements WHERE visit_id IS NOT NULL").fetchone()[0] == 0


def test_a_bots_ok_shows_what_it_approves_and_a_persons_need_not(c, general):
    task_id = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)["id"]
    with pytest.raises(H.Refused, match="--show"):
        E.add_requirement(c, task_id, BUILDER, "ok", ANA, "OK the note?", seen_version=_seen(c, task_id))
    # A link, a page that is not there, a version that is not there, or a page on a private task the bot cannot read
    # approves nothing Tico holds: it is a question.
    page = X.shown(c, bot="builder")[0]
    private = H.task_create(c, "human:cara", "Private plan", "Secret", "human:cara", private=True, lint=False)
    hidden = X.shown(c, bot="reviewer", task_id=private["id"])[0]
    for shows in (
        ["https://example.com/launch-note"],
        ["page:file-not-there"],
        [page + "@7"],
        ["file:" + page[5:]],
        [hidden],
    ):
        with pytest.raises(H.Refused, match="--show"):
            E.add_requirement(
                c, task_id, BUILDER, "ok", ANA, "OK the note?", shows=shows, seen_version=_seen(c, task_id)
            )
    shows = ["https://example.com/launch-note", "file:" + page[5:] + "@1"]
    ok = E.add_requirement(c, task_id, BUILDER, "ok", ANA, "OK the note?", shows=shows, seen_version=_seen(c, task_id))
    assert (
        json.loads(c.execute("SELECT shows FROM requirements WHERE id=?", (ok["requirement_id"],)).fetchone()[0])
        == shows
    )
    rid = E.add_requirement(c, task_id, ANA, "ok", BEN, "OK the note", seen_version=_seen(c, task_id))["requirement_id"]
    row = c.execute("SELECT kind, person_id FROM requirements WHERE id=?", (rid,)).fetchone()
    assert (row[0], row[1]) == ("ok", BEN)


def _old_question(c, task_id, by=BUILDER, person=ANA, line="Which tone?", choices=("A", "B")):
    """A question the older engine added, as it was kept while it was open: an `old_questions` row on the task's visit,
    with the ladder resting on the person."""
    c.execute(OLD_QUESTIONS)
    visit = E.task(c, task_id)["visit"]["id"]
    rid = H.new_id()
    c.execute(
        "INSERT INTO old_questions (id, visit_id, task_id, added_by_id, line, choices, created_at) VALUES (?,?,?,?,?,?,?)",
        (rid, visit, task_id, by, line, json.dumps(list(choices)), H.now()),
    )
    c.execute("UPDATE visits SET level='person', tries=3, person_id=? WHERE id=?", (person, visit))
    return rid


def _queued(c, task_id):
    return [
        tuple(row)
        for row in c.execute(
            "SELECT j.bot_id FROM jobs j JOIN messages m ON m.id=j.message_id WHERE j.state='queued' "
            "AND json_extract(m.refs, '$.task')=?",
            (task_id,),
        )
    ]


def _wakes(c, task_id):
    """The bodies of the take-back's wakes on a task, oldest first."""
    return [
        row[0]
        for row in c.execute(
            "SELECT body FROM messages WHERE json_extract(refs, '$.task')=? AND body LIKE 'Your question on this task%' "
            "ORDER BY created_at, rowid",
            (task_id,),
        )
    ]


def _notes(c, task_id):
    return [
        tuple(row)
        for row in c.execute(
            "SELECT actor_id, old, note FROM history_events WHERE subject_id=? AND kind='requirement_withdrawn'",
            (task_id,),
        )
    ]


def test_dropping_old_questions_takes_each_open_one_back_and_wakes_its_bot_first(c, general):
    """A file that still keeps open questions from before questions were comments: the drop takes each one back as a
    start did."""
    asked = X.new_task(c, ANA, "Write the launch note", assignee=BUILDER)["id"]
    open_rid = _old_question(c, asked, choices=["y" * 500] * 20)
    closed = X.new_task(c, ANA, "Order the paper", assignee=BUILDER)["id"]
    _old_question(c, closed)
    H.task_close(c, ANA, closed, "Not needed.", _seen(c, closed))
    by_person = X.new_task(c, ANA, "Plan the launch", assignee=BUILDER)["id"]
    person_rid = _old_question(c, by_person, by=BEN)
    held = X.new_task(c, ANA, "Hold until Monday", assignee=BUILDER)["id"]
    _old_question(c, held)
    E.snooze(c, held, ANA, "Monday", H.shift(H.now(), days=3), seen_version=_seen(c, held))
    X.settled(c)

    DROP.up(c)

    assert not c.execute("SELECT 1 FROM sqlite_master WHERE name='old_questions'").fetchone()
    assert _notes(c, asked) == [(H.TICO_ACTOR, open_rid, DROP.NOTE)]
    [wake] = _wakes(c, asked)
    assert f"tico task ask {asked}" in wake and wake.splitlines()[1] == "Which tone?"
    picks = [row for row in wake.splitlines() if row.startswith("- ")]
    assert len(picks) == DROP.CHOICES_MAX + 1 and picks[-1] == f"- (and {20 - DROP.CHOICES_MAX} more)"
    assert _queued(c, asked) == [("builder",)]
    assert [n for n in W.needs(c, ANA) if n.get("task_id") == asked] == [], "nothing is converted: the bot asks again"
    assert _notes(c, closed) == [] and _wakes(c, closed) == [], "a closed task's question goes with nothing said"
    assert _notes(c, by_person) == [(H.TICO_ACTOR, person_rid, DROP.NOTE)] and _wakes(c, by_person) == []
    assert len(_wakes(c, held)) == 1 and E.task(c, held).get("snooze"), "a snooze a person set stays"
    DROP.up(c)  # again: nothing to do
