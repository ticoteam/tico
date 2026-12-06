"""Who a task waits on is derived, not stored: a bot's OK names a person, the task's turn is theirs while it is
open, and being asked gives that person the answer and nothing more. The rest of `waiting_on` is tested in
test_waiting_on.py and test_task_calls.py."""

import pytest

from backend.store import H
from backend.tests.helpers import engine as X

ANA, CARA, BUILDER = "human:ana", "human:cara", "bot:builder"


@pytest.fixture
def c(company):
    with company.transaction() as conn:
        X.bot(conn, "builder")
        yield conn


def test_the_person_a_bots_task_waits_on_answers_it_but_cannot_close_or_finish_the_bots_task(c):
    # Wave 3a: MOVER_TEAMS retired; Owner/Admin (Ben) can close/finish any task, while plain Member (Cara) cannot.
    row = H.task_create(c, ANA, "Renew the domain", "Renew it for a year.", BUILDER, lint=False)
    shows = X.shown(c, bot="builder")
    asked = H.task_ask(
        c,
        BUILDER,
        row["id"],
        CARA,
        "OK renewing it for a year?",
        kind="ok",
        shows=shows,
        seen_version=H.task(c, row["id"])["version"],
    )
    assert "waiting_on" not in H.task(c, row["id"])  # nothing stored on the task
    view = H.task_view(c, row["id"], CARA)
    assert (view["turn"]["state"], view["turn"]["who"]) == ("person", CARA)
    with pytest.raises(H.Refused, match="identity"):
        H.task_close(c, CARA, row["id"], "Not now")
    with pytest.raises(H.Refused, match="identity"):
        H.task_done(c, CARA, row["id"], "Done.")
    assert H.task(c, row["id"])["status"] == "open"
    H.task_answer(c, CARA, row["id"], str(asked["requirement_id"]), "ok")  # her answer ends her turn
    assert H.task(c, row["id"])["status"] == "open"
    assert H.task_view(c, row["id"], ANA)["turn"]["who"] == BUILDER
