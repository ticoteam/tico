"""Asks on one task, where the old question tasks were: an ask is an OK, and it leaves Needs you with the task it is on,
however far up the closing started; asks and answers stored before step 6c stay as history."""

import pytest

from backend import task_engine as E
from backend import waiting_on as W
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.old_asks import old_answer, old_ask

ANA, BEN = "human:ana", "human:ben"
OPS, CPO = "bot:ops", "bot:cpo"


@pytest.fixture
def c(company):
    with company.transaction() as conn:
        for slug in ("ops", "cpo"):
            X.bot(conn, slug)
        yield conn


def _new(c, by=ANA, owner=OPS, title="Plan the offsite", **more):
    return H.task_create(c, by, title, "What to do and how to tell it is done.", owner, lint=False, **more)


def _ok(c, by, task_id, line, person=ANA):
    """A person's ask of another person: an OK, which needs nothing shown."""
    return E.add_requirement(c, task_id, by, "ok", person, line, seen_version=E.task(c, task_id)["version"])


def _asks(c, person=ANA):
    return [(n["task_id"], n["requirement_id"]) for n in W.needs(c, person) if n["kind"] == "ask"]


def test_an_ask_leaves_needs_you_when_its_task_or_one_above_it_closes(c):
    top = _new(c)
    mid = _new(c, by=OPS, owner=OPS, title="Book the venue", parent_id=top["id"])
    sub = _new(c, by=OPS, owner=CPO, title="Pick the menu", parent_id=mid["id"])
    other = _new(c, by=OPS, owner=OPS, title="Pick the hotel", parent_id=mid["id"])
    on_sub = _ok(c, BEN, sub["id"], "OK the set menu")
    on_other = _ok(c, BEN, other["id"], "OK the harbour hotel")
    assert set(_asks(c)) == {(sub["id"], on_sub["requirement_id"]), (other["id"], on_other["requirement_id"])}
    H.task_close(c, ANA, sub["id"], "Catering is booked already.")  # its own task closed: the ask goes with it
    assert _asks(c) == [(other["id"], on_other["requirement_id"])]
    H.task_close(c, ANA, top["id"], "The offsite is off.")  # the top closes the open tree under it
    assert H.task(c, other["id"])["status"] == "closed"
    assert _asks(c) == []


def test_a_task_with_a_stored_answered_ask_still_lists_the_ask_and_its_answer(c):
    """Asks and answers written before step 6c stay as history: the asks migration leaves answered and stale ones as
    they are, so a task that holds them still lists both, with the ask's question and who answered."""
    row = _new(c)
    ask = old_ask(
        c,
        OPS,
        ANA,
        "@ana Which month should the offsite be?",
        conversation_id=row["conversation_id"],
        refs={"task": row["id"], "questions": ["Which month?"], "who": ANA},
    )
    answer = old_answer(c, ANA, ask, "June, if the venue is free.", refs={"task": row["id"]})
    listed = {m["id"]: m for m in H.task_comments(c, row["id"], actor=ANA)}
    assert listed[ask["id"]]["kind"] == "ask"
    assert listed[ask["id"]]["answered_by_id"] == ANA
    assert listed[ask["id"]]["ask"]["questions"] == ["Which month?"], "the ask's question is shown"
    assert listed[answer["id"]]["kind"] == "answer"
    assert listed[answer["id"]]["body"] == "June, if the venue is free."
