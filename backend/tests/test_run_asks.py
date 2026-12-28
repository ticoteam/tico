"""A bot run asks people for at most three things (backend/run_asks.py). People and bots acting for them are exempt."""

import pytest

from backend import run_asks
from backend.store import H, Problem
from backend.tests.helpers import engine as X

ANA, BEN = X.ANA, "human:ben"
BUILDER, MANAGER = "bot:builder", "bot:manager"


@pytest.fixture
def c(company):
    with company.transaction() as conn:
        for slug in ("builder", "manager"):
            X.bot(conn, slug)
        X.pipeline(conn, manager=MANAGER)
        yield conn


@pytest.fixture
def run(c):
    """The builder's run, as its own tool calls are: H.RUN names its attempt."""
    c.execute(
        "INSERT INTO attempts(id, bot_id, state, created_at) VALUES('run-1', 'builder', 'running', ?)", (H.now(),)
    )
    reset = H.RUN.set("run-1")
    yield "run-1"
    H.RUN.reset(reset)


def _file(c, actor, title, owner=ANA):
    return H.task_create(c, actor, title, "What to do.", owner)


def test_titles_match_without_case_punctuation_or_spacing_and_keep_their_words():
    assert H.title_key("  Connect   Google Calendar! ") == H.title_key("connect google-calendar")
    assert H.title_key("Ship v1.2") != H.title_key("Ship v12")


def test_bots_can_file_recurring_work_for_the_same_person(c):
    tasks = [
        _file(c, MANAGER, "Approve weekly payroll"),
        _file(c, BUILDER, "Approve weekly payroll"),
        _file(c, BUILDER, "Approve weekly payroll"),
    ]
    assert len({task["id"] for task in tasks}) == 3
    assert all(task["owner_id"] == ANA for task in tasks)


def test_one_run_asks_people_for_three_things_and_the_fourth_is_refused_with_429(c, run):
    filed = [_file(c, BUILDER, f"Approve the {what} budget") for what in ("travel", "hiring", "tools")]
    _file(c, BUILDER, "Check the build logs", owner=MANAGER)  # work for a bot asks no person
    with pytest.raises(Problem) as refused:
        _file(c, BUILDER, "Approve the office budget", owner=BEN)
    assert refused.value.status == 429 and refused.value.code == "too_many_asks"
    assert "one task or one message" in refused.value.detail
    assert run_asks.asked(c, BUILDER, run, "") == {t["id"] for t in filed}


def test_the_cap_holds_one_run_only_and_never_a_person_or_a_bot_acting_for_one(c, run):
    for what in ("travel", "hiring", "tools"):
        _file(c, BUILDER, f"Approve the {what} budget")
    assert _file(c, BEN, "Approve the office budget")["requester_id"] == BEN  # a person in the run's context
    via = H.VIA.set("botops")
    try:
        assert _file(c, BUILDER, "Approve the desk budget")["requester_id"] == BUILDER
    finally:
        H.VIA.reset(via)
    c.execute("UPDATE attempts SET state='completed' WHERE id='run-1'")
    c.execute(
        "INSERT INTO attempts(id, bot_id, state, created_at) VALUES('run-2', 'builder', 'running', ?)", (H.now(),)
    )
    next_run = H.RUN.set("run-2")
    try:
        chair = _file(c, BUILDER, "Approve the chair budget")
        assert run_asks.asked(c, BUILDER, "run-2", "") == {chair["id"]}  # the first run's asks are its own
    finally:
        H.RUN.reset(next_run)
    other = H.RUN.set("run-1")  # a run another bot's call names is not the caller's own
    try:
        assert _file(c, MANAGER, "Approve the lamp budget")["requester_id"] == MANAGER
    finally:
        H.RUN.reset(other)
