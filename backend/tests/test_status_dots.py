"""Status dots: an agent's open tasks, each with the newest line its reader sees on the task and an age that moves only
when something that shows on the task happens. GET /api/v2/tasks/latest reads the task page's comments view
(hubdb.task_comments, comments=True); a new message bumps `tasks.updated_at` only when it shows there, on an open task
(hubdb_task_updates.bump_task). Fictional people: ana (the owner), ben (a teammate), cara (who keeps a private task)."""

import pytest

from backend import threads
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


def bumped(api, tid):
    with api.app.state.store.read() as c:
        return c.execute("SELECT updated_at FROM tasks WHERE id=?", (tid,)).fetchone()[0] != OLD


def private_task(api, title):
    with api.app.state.store.transaction() as c:
        return H.task_create(c, "human:cara", title, "Secret", "human:cara", private=True, lint=False)


def test_latest_is_the_newest_comment_the_task_page_shows_each_reader(api):
    tid = ticket(api)["id"]
    hidden, secret = private_task(api, "Private plan"), private_task(api, "Salary bands")
    first = comment(api, tid, "\nClose May first.\nThen June.")
    with api.app.state.store.transaction() as c:
        # Names cara's private task: only she reads it.
        H.task_comment(c, "human:ana", tid, "See the plan.", wake=False, extra_refs={"see": "task:" + hidden["id"]})
    comment(api, tid, "Can retries resume from the last chunk?", to="ops")  # ops's session, hidden from the comments
    gone = comment(api, tid, "Wrong ticket.")
    assert api.post(f"/api/v2/tasks/{tid}/comments/{gone['id']}/delete", json={}, headers=headers()).status_code == 200

    # Readable first after every filter: ana's newest readable comment is older than three she may not see here.
    assert latest(api, [tid, secret["id"]]) == {
        tid: [{"line": "Close May first.", "by": "human:ana", "at": first["created_at"]}]
    }
    assert page(api, tid)[0]["id"] == first["id"]
    assert [line["line"] for line in latest(api, [tid], token="cara-test")[tid]] == ["See the plan."]
    assert page(api, tid, "cara-test")[0]["body"] == "See the plan."
    # n=3 is the page's newest three, newest first.
    shown = page(api, tid, "cara-test")[:3]
    three = latest(api, [tid], n=3, token="cara-test")[tid]
    assert [(x["by"], x["at"]) for x in three] == [(m["sender_id"], m["created_at"]) for m in shown]
    # A task the reader may not read is left out, as is one with nothing readable on it.
    assert latest(api, [secret["id"]], token="ben-test") == {}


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


def test_a_task_in_a_bots_home_moves_and_reads_only_on_the_messages_that_name_it(api):
    store = api.app.state.store
    with store.transaction() as c:
        bot_id = c.execute("SELECT id FROM bots WHERE slug='ops'").fetchone()[0]
        home = threads.home(c, "bot:" + bot_id)["id"]
        t = H.task_create(c, "human:ana", "Order the lunch", "Please.", "bot:ops", lint=False)
        c.execute("UPDATE tasks SET conversation_id=? WHERE id=?", (home, t["id"]))
    age(api, t["id"])
    with store.transaction() as c:
        threads.post(c, threads.actor_viewer(c, "human:ana"), home, "Anyone for coffee?")
    assert not bumped(api, t["id"]), "chatter in the Home is not about the task"
    with store.transaction() as c:
        said = H.task_comment(c, "human:ana", t["id"], "Lunch is at noon.", wake=False)
        threads.post(c, threads.actor_viewer(c, "human:ana"), home, "And tea?")
    assert said["conversation_id"] == home and bumped(api, t["id"])
    assert [x["line"] for x in latest(api, [t["id"]])[t["id"]]] == ["Lunch is at noon."]


def test_one_comment_on_an_open_task_moves_it_once_to_the_comments_time(api):
    """The write itself moves the task (bump_task), at the comment's own time; task_comment adds no second bump of its
    own (the done-task test below shows none is left)."""
    tid = ticket(api)["id"]
    age(api, tid)
    said = comment(api, tid, "The bank feed is back.")
    with api.app.state.store.read() as c:
        assert c.execute("SELECT updated_at FROM tasks WHERE id=?", (tid,)).fetchone()[0] == said["created_at"]


def test_a_runs_reply_to_a_persons_comment_moves_the_task_and_a_session_reply_does_not(api):
    from backend.modules.demo import demo

    tid = ticket(api)["id"]
    asked = comment(api, tid, "@finance can you check the May totals?")
    age(api, tid)
    machine = runner(api)
    assign(api, machine, "finance")
    ready(api, machine, ["finance"])
    turn = claim(api, machine, "finance")
    post(api, f"attempts/{turn['id']}/started", {"thread_id": "t-" + turn["id"][:8]}, machine["token"])
    post(
        api,
        f"attempts/{turn['id']}/complete",
        {"outcome": "completed", "last_seq": 0, "text": "Totals match the bank."},
        machine["token"],
    )
    with api.app.state.store.read() as c:
        reply = c.execute(
            "SELECT session_agent_id FROM messages WHERE sender_id='bot:finance' AND in_reply_to=?", (asked["id"],)
        ).fetchone()
    assert reply[0] == "bot:finance", "stamped, under an unstamped comment: it shows on the task"
    assert bumped(api, tid)

    age(api, tid)
    comment(api, tid, "Can retries resume from the last chunk?", to="ops")
    demo.tick(api.app.state.store)  # answers in ops's session, as a run's reply is posted
    assert not bumped(api, tid), "a session message and its answer are hidden from the comments view"


def test_what_the_task_page_does_not_show_never_moves_it(api):
    store = api.app.state.store
    row = ticket(api)
    tid = row["id"]
    said = comment(api, tid, "Built it; the PR is up.")
    age(api, tid)
    with store.transaction() as c:
        ana = threads.actor_viewer(c, "human:ana")
        sub = threads.post(c, ana, row["conversation_id"], "Agreed.", parent_message_id=said["id"])
        room = H.conversation(c, threads.create(c, ana, title="Budget", audience="company")["id"])
        receipt = {"assistant_ok": {"answer_id": "a1", "task_id": tid, "title": "Close the month", "stage": ""}}
        H._write_message(
            c, "bot:assistant", "human:ana", "OK'd: Close the month", room, "say", {**receipt, "task": tid}, None, None
        )
        H.task_comment(c, H.TICO_ACTOR, tid, "Ops started.", wake=False, checked=False)
    assert sub["conversation_id"] != row["conversation_id"]
    assert not bumped(api, tid), "a sub-thread reply, an OK receipt in another chat and Tico's line are not updates"


def test_nothing_moves_a_done_task(api):
    tid = ticket(api)["id"]
    mine = comment(api, tid, "Checked the totals.")
    post(api, f"tasks/{tid}/done", {"note": "Closed May."})
    age(api, tid)
    comment(api, tid, "Thanks all.")
    edited = api.post(f"/api/v2/tasks/{tid}/comments/{mine['id']}", json={"text": "Checked."}, headers=headers())
    deleted = api.post(f"/api/v2/tasks/{tid}/comments/{mine['id']}/delete", json={}, headers=headers())
    assert edited.status_code == deleted.status_code == 200, (edited.text, deleted.text)
    assert not bumped(api, tid)


def test_task_stale_hours_is_an_owner_rule_in_bounds_that_every_member_reads(api):
    assert get(api, "config", "ben-test")["task_stale_hours"] == 6
    for wrong in (0, 169, "12"):
        put(api, "access/rules", {"task_stale_hours": wrong}, expected=422)
    put(api, "access/rules", {"task_stale_hours": 24}, "ben-test", expected=403)
    put(api, "access/rules", {"task_stale_hours": 24})
    assert get(api, "config", "ben-test")["task_stale_hours"] == 24
