"""Needs you holds only what someone asks of the person: an OK they must give (a question to them is a comment that
@mentions them, in their Inbox's Threads). A task they own with nothing asked of them lives in Tasks, and a stalled bot's task stays with its bot until one of its Monitors or
the Quiet floor asks someone (docs/pipelines-v3.md, "Needs you").

Synthetic rows only (backend/tests/helpers/engine.py).
"""

import pytest

from backend import hubdb as H
from backend import never_stuck as NS
from backend import person_asks
from backend import stage_rule_timers as T
from backend import task_engine as E
from backend import waiting_on as W
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import get, post

ANA, BEN = X.ANA, "human:ben"


@pytest.fixture
def c(company):
    with company.transaction() as conn:
        X.bot(conn, "builder")
        X.bot(conn, "manager")
        yield conn
        # Each person's own read is the list every person's pass gives them, and the rules hold.
        every = W.needs_by_person(conn)
        for person in sorted({ANA, BEN, *every}):
            assert W.needs(conn, person) == every.get(person, []), person
        broken = [b for b in NS.rules_hold(conn) if b.startswith("3:") and not b.held]
        assert not broken, broken


def test_a_task_a_person_owns_with_nothing_asked_is_not_in_their_needs_you(c):
    X.pipeline(c)
    X.new_task(c, ANA, "Renew the lease", assignee=ANA)
    X.new_task(c, BEN, "Call the bank for Ana", assignee=ANA)
    assert W.needs(c, ANA) == []
    assert ANA not in W.needs_by_person(c)


def test_an_ok_asked_of_a_person_is_in_their_needs_you_and_a_question_is_not(c):
    X.pipeline(c, manager="bot:manager")
    asked = X.new_task(c, ANA, "Write the launch note", assignee="bot:builder")
    person_asks.mention(c, "bot:builder", asked["id"], ANA, "Which date?")  # a comment, in her Inbox's Threads
    ok = X.new_task(c, ANA, "Write the press note", assignee="bot:builder")
    E.add_requirement(
        c,
        ok["id"],
        "bot:builder",
        "ok",
        ANA,
        "OK the headline",
        seen_version=ok["version"],
        shows=X.shown(c),
    )
    listed = W.needs(c, ANA)
    assert [(n["kind"], n["task_id"], n["line"]) for n in listed] == [("ask", ok["id"], "OK the headline")]


def test_the_count_is_the_lists_length_and_holds_no_owned_task(api):
    with api.app.state.store.transaction() as c:
        H.task_create(c, "bot:finance", "Give finance the payroll connector", "x", "human:ana")
        asked = H.task_create(c, "human:ana", "Run the ads", "x", "bot:finance", lint=False)
        version = H.task(c, asked["id"])["version"]
        shows = X.shown(c, bot="finance")
        H.task_ask(c, "bot:finance", asked["id"], ANA, "OK the budget?", kind="ok", shows=shows, seen_version=version)
    post(api, "tasks", {"title": "Renew the domain", "body": "x", "owner": "human:ana"})
    listed = get(api, "needs-you")
    assert [(i["kind"], i["task_id"]) for i in listed["items"]] == [("ask", asked["id"])]
    assert get(api, "needs-you?count=1")["count"] == listed["count"] == len(listed["items"]) == 1
    assert get(api, "needs-you/summary")["by_kind"] == {"ask": 1}
