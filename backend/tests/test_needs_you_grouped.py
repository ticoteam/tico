"""Needs you lists one row per task (backend/views_needs.py group_tasks): every wait on a task the reader may read (an
OK each) is one row, each wait in its `children` with its own id and binding. Counts, pages and marks count the row
once; each reader's row holds only their own waits; a snoozed wait leaves the row for the snoozed list alone."""

import json

from backend import inbox_marks as M
from backend import task_engine as E
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import get, put
from backend.tests.helpers.org_rules import org

ANA, BEN = "human:ana", "human:ben"


def _ok(c, task_id, bot, person, line):
    row = E.task(c, task_id)
    shows = X.shown(c, bot=bot.removeprefix("bot:"))
    made = E.add_requirement(c, task_id, bot, "ok", person, line, seen_version=row["version"], shows=shows)
    return made["requirement_id"]


def two_waits(api):
    """A task of Ops's with two OKs of Ana's on it, Ops's and Finance's, and CPO's OK of Ben's: (task, Ana's first OK,
    her second, Ben's)."""
    org(api)
    with api.app.state.store.transaction() as c:
        task = H.task_create(c, ANA, "Write the launch note", "x", "bot:ops", lint=False)
        first = _ok(c, task["id"], "bot:ops", ANA, "OK the headline")
        second = _ok(c, task["id"], "bot:finance", ANA, "OK the date")
        his = _ok(c, task["id"], "bot:cpo", BEN, "OK the region")  # one open OK a bot a task
    return task, first, second, his


def test_a_task_with_two_oks_is_one_row_counted_once_with_both_waits(api):
    task, first, second, _ = two_waits(api)
    listed = get(api, "needs-you")
    [row] = listed["items"]
    assert row["task_id"] == task["id"] and listed["count"] == 1
    kids = row["children"]
    assert [(k["kind"], k["task_id"], k["requirement_id"]) for k in kids] == [
        ("ask", task["id"], first),
        ("ask", task["id"], second),
    ]
    assert kids[0]["ask"]["requirement_id"] == first and row["id"] == kids[0]["id"]
    assert all("task" not in k for k in kids) and row["task"]["id"] == task["id"]
    assert get(api, "needs-you?count=1")["count"] == 1 and get(api, "needs-you?count=1")["flow_count"] == 1
    page = get(api, "needs-you?limit=1")
    assert len(page["items"]) == 1 and page["next"] is None and page["by_kind"] == {"ask": 1}


def test_each_reader_gets_only_their_own_waits_on_the_task(api):
    task, first, second, his = two_waits(api)
    ana = get(api, "needs-you")
    ben = get(api, "needs-you", token="ben-test")
    assert len(ana["items"][0]["children"]) == 2
    [row] = ben["items"]
    assert "children" not in row and row["requirement_id"] == his and ben["count"] == 1
    # The task's own turn (Ana's first OK) is Ben's to read as a reader of the task; her other waits are not.
    said = json.dumps(ben)
    assert "OK the date" not in said and f":{second}" not in said
    # and Ana's, read after Ben's, is not his
    assert "OK the region" not in json.dumps(get(api, "needs-you"))


def _version(api, ref, section):
    return next(
        i["item_version"] for i in get(api, f"inbox?lane=tasks&section={section}")["items"] if i["item_ref"] == ref
    )


def test_a_snoozed_wait_leaves_the_row_and_its_task_stays_in_the_active_list(api):
    task, first, second, _ = two_waits(api)
    [row] = get(api, "needs-you")["items"]
    later = row["children"][1]["id"]
    ref = M.ref_of(later)
    until = H.shift(H.now(), days=1)
    put(
        api,
        "inbox/marks",
        {"item_ref": ref, "state": "snoozed", "until": until, "expected_version": _version(api, ref, "main")},
    )
    [row] = get(api, "needs-you")["items"]
    assert "children" not in row and row["kind"] == "ask" and row["requirement_id"] == first
    snoozed = get(api, "inbox?lane=tasks&section=snoozed")["items"]
    assert [i["item_ref"] for i in snoozed] == [ref]
    put(api, "inbox/marks", {"item_ref": ref, "clear_state": True})
    assert len(get(api, "needs-you")["items"][0]["children"]) == 2


def test_a_change_to_a_later_wait_moves_the_rows_mark_and_the_lists_version(api):
    from backend import views

    task, _, second, _ = two_waits(api)
    first = get(api, "needs-you")["version"]
    with api.app.state.store.transaction() as c:
        E.withdraw_requirement(c, second, "bot:finance", "Not needed")
    listed = get(api, "needs-you")
    assert listed["version"] != first and "children" not in listed["items"][0]
    rows = [
        {"id": "a", "kind": "ask", "task_id": "t", "since": "1"},
        {"id": "b", "kind": "ask", "task_id": "t", "since": "2"},
    ]
    grouped = views.group_tasks(rows)
    changed = views.group_tasks([rows[0], {**rows[1], "line": "new"}])
    assert views.needs_marks(grouped)[0]["a"] != views.needs_marks(changed)[0]["a"]
