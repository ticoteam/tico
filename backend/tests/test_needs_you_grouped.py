"""Needs you lists one row per task (backend/views_needs.py group_tasks): every wait on a task the reader may read (an
OK, a bot's ❓) is one row, each wait in its `children` with its own id and binding. Counts, pages and marks count the
row once; each reader's row holds only their own waits; a snoozed wait leaves the row for the snoozed list alone."""

import json

from backend import question_marks as Q
from backend import task_engine as E
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import get, post
from backend.tests.helpers.org_rules import org

ANA, BEN = "human:ana", "human:ben"


def two_waits(api):
    """A task of Ops's with Ana's OK and Ops's ❓ for her on it, and Finance's ❓ for Ben (one open ❓ per bot per chat):
    (task, OK's requirement, Ana's ❓, Ben's)."""
    org(api)
    with api.app.state.store.transaction() as c:
        task = H.task_create(c, ANA, "Write the launch note", "x", "bot:ops", lint=False)
        made = E.add_requirement(
            c, task["id"], "bot:ops", "ok", ANA, "OK the headline", seen_version=task["version"], shows=X.shown(c)
        )
        hers = Q.ask(c, "bot:ops", task["id"], ANA, "Which date should it go out?")
        his = Q.ask(c, "bot:finance", task["id"], BEN, "Which region first?")
    return task, made["requirement_id"], hers, his


def test_a_task_with_an_ok_and_a_question_is_one_row_counted_once_with_both_waits(api):
    task, rid, hers, _ = two_waits(api)
    listed = get(api, "needs-you")
    [row] = listed["items"]
    assert row["task_id"] == task["id"] and listed["count"] == 1
    kids = row["children"]
    assert [(k["kind"], k["task_id"]) for k in kids] == [("ask", task["id"]), ("question", task["id"])]
    ask, question = kids
    assert ask["requirement_id"] == rid and ask["ask"]["requirement_id"] == rid and row["id"] == ask["id"]
    assert question["mark_id"] == hers["id"] and question["id"] == "qmark:" + hers["id"]
    assert all("task" not in k for k in kids) and row["task"]["id"] == task["id"]
    assert get(api, "needs-you?count=1")["count"] == 1 and get(api, "needs-you?count=1")["flow_count"] == 1
    page = get(api, "needs-you?limit=1")
    assert len(page["items"]) == 1 and page["next"] is None and page["by_kind"] == {"ask": 1}


def test_each_reader_gets_only_their_own_waits_on_the_task(api):
    task, rid, hers, his = two_waits(api)
    ana = get(api, "needs-you")
    ben = get(api, "needs-you", token="ben-test")
    assert len(ana["items"][0]["children"]) == 2
    [row] = ben["items"]
    assert "children" not in row and row["id"] == "qmark:" + his["id"] and ben["count"] == 1
    said = json.dumps(ben)  # the task's own turn is Ben's to read as a reader of the task; Ana's waits are not
    assert hers["id"] not in said and "Which date" not in said and f":{rid}" not in said
    # and Ana's, read after Ben's, is not his
    assert "Which region" not in json.dumps(get(api, "needs-you"))


def test_a_snoozed_wait_leaves_the_row_and_its_task_stays_in_the_active_list(api):
    task, rid, hers, _ = two_waits(api)
    until = H.shift(H.now(), days=1)
    post(api, "needs-you/snooze", {"id": "qmark:" + hers["id"], "until": until})
    [row] = get(api, "needs-you")["items"]
    assert "children" not in row and row["kind"] == "ask" and row["requirement_id"] == rid
    snoozed = get(api, "needs-you/snoozed")
    assert [(i["id"], i["task_id"]) for i in snoozed["items"]] == [("qmark:" + hers["id"], task["id"])]
    post(api, "needs-you/unsnooze", {"id": "qmark:" + hers["id"]})
    assert len(get(api, "needs-you")["items"][0]["children"]) == 2


def test_a_change_to_a_later_wait_moves_the_rows_mark_and_the_lists_version(api):
    from backend import views

    task, _, hers, _ = two_waits(api)
    first = get(api, "needs-you")["version"]
    with api.app.state.store.transaction() as c:
        Q.take_back(c, hers["id"], "bot:ops")
    listed = get(api, "needs-you")
    assert listed["version"] != first and "children" not in listed["items"][0]
    rows = [
        {"id": "a", "kind": "ask", "task_id": "t", "since": "1"},
        {"id": "b", "kind": "question", "task_id": "t", "since": "2"},
    ]
    grouped = views.group_tasks(rows)
    changed = views.group_tasks([rows[0], {**rows[1], "line": "new"}])
    assert views.needs_marks(grouped)[0]["a"] != views.needs_marks(changed)[0]["a"]
