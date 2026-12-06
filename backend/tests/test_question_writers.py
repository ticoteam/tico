"""Every writer asks a question as a message marked ❓ (backend/question_marks.py): the engine refuses a question ask,
and a bot's OK shows what it approves.
Synthetic rows only: the fictional company's people and bots (backend/tests/helpers/engine.py)."""

import json

import pytest

from backend import question_marks as Q
from backend import task_engine as E
from backend.store import H
from backend.tests.helpers import engine as X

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
    with pytest.raises(H.Refused, match="tico task ask"):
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
