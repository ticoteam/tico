"""Task creation allows repeated titles. Renaming retains the title comparison in hubdb.title_key."""

import pytest

from backend.store import H

ANA, OPS = "human:ana", "bot:ops"


def twins(word):
    return (f"{word} login", f"{word.capitalize()}  login", f" {word.capitalize()} login ", f"{word.upper()}\tlogin")


@pytest.fixture
def conn(api):
    with api.app.state.store.transaction() as c:
        yield c


from backend.tests.helpers.tasks_board import api  # noqa: E402,F401


def test_tasks_between_the_same_requester_and_owner_can_share_a_title(conn):
    tasks = [H.task_create(conn, ANA, title, "x", OPS) for title in twins("fix")]
    assert len({task["id"] for task in tasks}) == len(tasks)


def test_renaming_to_another_open_tasks_title_is_refused(conn):
    H.task_create(conn, ANA, "Mend login", "x", OPS)
    other = H.task_create(conn, ANA, "Mend signup", "x", OPS)
    for title in twins("mend"):
        with pytest.raises(H.Refused) as refused:
            H.task_update(conn, ANA, other["id"], title=title)
        assert refused.value.rule == "duplicate"
    H.task_update(conn, ANA, other["id"], title="mend  SIGNUP")
    assert H.task(conn, other["id"])["title"] == "mend  SIGNUP"
