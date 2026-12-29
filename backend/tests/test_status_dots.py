"""Status dots (GET /api/v2/tasks/latest) keep to what each reader sees on the task page: comments the reader may not
see are read past, a line naming a page they cannot open or a hidden teammate is masked, and the read is bounded (at
most a hundred ids, n from one to three). Fictional people: ana (the owner), ben (a teammate), cara (who keeps a private
task)."""

import pytest

from backend.store import H
from backend.tests.helpers.api import assign, claim, get, headers, post, put, ready, runner  # noqa: F401

OLD = "2000-01-01T00:00:00+00:00"


@pytest.fixture(autouse=True)
def private_tasks_have_an_unrelated_manager(api):
    from backend.tests.helpers.api import unrelated_task_managers

    with api.app.state.store.transaction() as c:
        unrelated_task_managers(c)


def ticket(api, owner="ops"):
    row = post(api, "tasks", {"owner": owner, "title": "Close the month", "body": "Reconcile and close May."})
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE jobs SET state='completed' WHERE state='queued'")
    return row


def comment(api, tid, text, token="ana-test", **more):
    r = api.post(f"/api/v2/tasks/{tid}/comments", json={"text": text, **more}, headers=headers(token))
    assert r.status_code == 200, r.text
    return r.json()["comment"]


def latest(api, ids, n=1, token="ana-test", expected=200):
    r = api.get("/api/v2/tasks/latest", params={"ids": ",".join(ids), "n": n}, headers=headers(token))
    assert r.status_code == expected, r.text
    return r.json().get("latest")


def page(api, tid, token="ana-test"):
    """The task page's comments view, newest first."""
    r = api.get(f"/api/v2/tasks/{tid}/comments", params={"comments": "true"}, headers=headers(token))
    assert r.status_code == 200, r.text
    return r.json()["comments"][::-1]


def age(api, tid):
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE tasks SET updated_at=? WHERE id=?", (OLD, tid))


def private_task(api, title):
    with api.app.state.store.transaction() as c:
        return H.task_create(c, "human:cara", title, "Secret", "human:cara", private=True, lint=False)


def test_latest_reads_past_a_chunk_of_comments_the_reader_may_not_see(api):
    """task_comments with a limit reads newest first in chunks of 16 for n=1: the readable line is in the second."""
    tid = ticket(api)["id"]
    hidden = private_task(api, "Private plan")
    first = comment(api, tid, "Close May first.")
    with api.app.state.store.transaction() as c:
        for i in range(17):
            H.task_comment(c, "human:ana", tid, f"Plan {i}", wake=False, extra_refs={"see": "task:" + hidden["id"]})
    assert latest(api, [tid], token="ben-test")[tid] == [
        {"line": "Close May first.", "by": "human:ana", "at": first["created_at"]}
    ]
    assert [x["line"] for x in latest(api, [tid], n=3, token="cara-test")[tid]] == ["Plan 16", "Plan 15", "Plan 14"]


def test_latest_masks_a_line_naming_a_page_the_reader_cant_open_and_a_hidden_teammates_name(api):
    """The line is built from the comment as the comments view masks it, never its stored body."""
    from backend.tests.helpers.files import turn
    from backend.tests.helpers.page_audience import edit
    from backend.tests.helpers.pages import page as make_page
    from backend.tests.helpers.teammate_access import set_access

    tid = ticket(api)["id"]
    _, attempt = turn(api, who="ana-test")
    secret, gone = (make_page(api, attempt, name=name).json()["page"]["file_id"] for name in ("a.html", "b.html"))
    comment(api, tid, f"/files/{secret}")  # a link to the page, as a comment pastes it
    edit(api, secret, {"people": ["ana"]}, token="ana-test")
    assert [x["line"] for x in latest(api, [tid])[tid]] == [f"/files/{secret}"]
    assert page(api, tid, "cara-test")[0] == {"removed": True, "label": "A page you can't open"}
    line = latest(api, [tid], token="cara-test")[tid][0]
    assert (line["line"], line["by"]) == ("A page you can't open", None)
    comment(api, tid, f"/files/{gone}")
    assert api.delete("/api/v2/files/" + gone, headers=headers("ana-test")).status_code == 200
    assert latest(api, [tid], token="cara-test")[tid][0]["line"] == "A deleted page"

    # Wave 1a-3: active coworkers stay visible (`see=True`) as comment authors, while tasks of a hidden/Private bot
    # return nothing to viewers who cannot see that bot.
    only_ana = {"people": ["ana"]}
    set_access(api, "humans/ben", see=only_ana, read=only_ana, write=only_ana)
    other = ticket(api, owner="finance")["id"]
    said = comment(api, other, "The bank feed is back.", token="ben-test")
    assert latest(api, [other], token="cara-test")[other] == [
        {"line": "The bank feed is back.", "by": "human:ben", "at": said["created_at"]}
    ]
    set_access(api, "bots/finance", see=only_ana, read=only_ana, write=only_ana)
    assert latest(api, [other], token="cara-test").get(other, []) == []


def test_latest_refuses_more_than_a_hundred_ids_and_n_outside_one_to_three(api):
    tid = ticket(api)["id"]
    latest(api, [tid] + [f"t{i}" for i in range(100)], expected=422)
    latest(api, [tid], n=0, expected=422)
    latest(api, [tid], n=4, expected=422)
    long = comment(api, tid, "x" * 300)
    assert latest(api, [tid])[tid] == [{"line": "x" * 119 + "…", "by": "human:ana", "at": long["created_at"]}]
