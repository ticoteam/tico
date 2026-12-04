"""A bot does not multiply what it asks of people: a near-duplicate task for a person is refused whoever filed the
first (hubdb_tasks.find_similar), and one run asks people for at most three things (backend/run_asks.py). People, and
a bot acting for a person, are never held to either. Synthetic rows only: the fictional company's people and bots."""

import pytest

from backend import question_marks as Q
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


def _ask(c, task_id, bot=BUILDER, person=ANA):
    said = H.task_comment(c, bot, task_id, "Should the launch note go out on Friday?", wake=False)
    return Q.mark(c, bot, said["id"], person)


def test_titles_match_without_case_punctuation_or_spacing_and_keep_their_words():
    assert H.title_key("  Connect   Google Calendar! ") == H.title_key("connect google-calendar")
    assert H.title_key("Ship v1.2") != H.title_key("Ship v12")


def test_a_bot_does_not_file_a_person_the_same_work_another_bot_already_filed(c):
    first = _file(c, MANAGER, "Connect Google Calendar")
    with pytest.raises(H.Refused) as refused:
        _file(c, BUILDER, "connect google-calendar.")
    assert refused.value.rule == "duplicate" and first["id"] in str(refused.value)
    assert _file(c, BUILDER, "Connect Google Drive")["owner_id"] == ANA  # other work still lands
    assert _file(c, BUILDER, "Connect Google Calendar", owner=BEN)["owner_id"] == BEN  # another person's own copy
    assert H.find_similar(c, ANA, "CONNECT google calendar", BUILDER)["id"] == first["id"]
    H.task_close(c, ANA, first["id"])
    assert H.find_similar(c, ANA, "Connect Google Calendar", BUILDER) is None  # only open work counts


def test_people_and_a_bot_acting_for_a_person_are_not_held_to_another_requesters_copy(c):
    _file(c, MANAGER, "Connect Google Calendar")
    assert _file(c, BEN, "Connect Google Calendar!")["requester_id"] == BEN
    via = H.VIA.set("assistant")
    try:
        assert _file(c, BUILDER, "connect google calendar")["requester_id"] == BUILDER
    finally:
        H.VIA.reset(via)


def test_a_private_copy_the_bot_cannot_read_is_not_named(c):
    private = H.task_create(c, BEN, "Review the payroll export", "What to do.", ANA, private=True)
    assert H.find_similar(c, ANA, "Review the payroll export", BUILDER) is None
    assert H.find_similar(c, ANA, "Review the payroll export", BEN)["id"] == private["id"]


def test_one_run_asks_people_for_three_things_and_the_fourth_is_refused_with_429(c, run):
    filed = [_file(c, BUILDER, f"Approve the {what} budget") for what in ("travel", "hiring", "tools")]
    _ask(c, filed[0]["id"])  # a ❓ on a task the run filed is still that one thing
    _file(c, BUILDER, "Check the build logs", owner=MANAGER)  # work for a bot asks no person
    with pytest.raises(Problem) as refused:
        _file(c, BUILDER, "Approve the office budget", owner=BEN)
    assert refused.value.status == 429 and refused.value.code == "too_many_asks"
    assert "one task or one message" in refused.value.detail
    assert run_asks.asked(c, BUILDER, run, "") == {t["id"] for t in filed}


def test_question_marks_count_toward_the_cap_and_asking_again_where_it_asked_does_not(c, run):
    tasks = [X.new_task(c, ANA, f"Write note {n}", assignee=BUILDER)["id"] for n in range(4)]
    for task_id in tasks[:3]:
        _ask(c, task_id)
    _ask(c, tasks[0])  # a new ❓ where the run already asked replaces the old one
    with pytest.raises(Problem) as refused:
        _ask(c, tasks[3])
    assert refused.value.status == 429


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


def test_a_run_an_update_request_woke_opens_no_new_question_and_is_told_to_snooze(c):
    task = _file(c, MANAGER, "Synthetic launch note")
    request = H.say(
        c,
        H.TICO_ACTOR,
        BUILDER,
        "Synthetic update request",
        kind="notice",
        refs={"update_request": "q1", "wake": "update"},
    )
    c.execute(
        "INSERT INTO attempts(id, bot_id, state, created_at, message_id) VALUES('run-u', 'builder', 'running', ?, ?)",
        (H.now(), request["id"]),
    )
    reset = H.RUN.set("run-u")
    try:
        for ask in (
            lambda: Q.ask(c, BUILDER, task["id"], ANA, "Should the launch note go out on Friday?"),
            lambda: Q.ask_in_chat(c, BUILDER, ANA, "Should the launch note go out on Friday?"),
        ):
            with pytest.raises(Problem) as refused:
                ask()
            assert refused.value.code == "update_turn" and "Snooze the task" in str(refused.value.detail)
        assert c.execute("SELECT count(*) FROM question_marks WHERE bot_id=?", (BUILDER,)).fetchone()[0] == 0
    finally:
        H.RUN.reset(reset)
    c.execute("UPDATE attempts SET state='completed' WHERE id='run-u'")
    c.execute(
        "INSERT INTO attempts(id, bot_id, state, created_at) VALUES('run-n', 'builder', 'running', ?)", (H.now(),)
    )
    reset = H.RUN.set("run-n")
    try:
        assert Q.ask(c, BUILDER, task["id"], ANA, "Should the launch note go out on Friday?")["person_id"] == ANA
    finally:
        H.RUN.reset(reset)
