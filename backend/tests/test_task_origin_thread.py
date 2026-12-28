"""A task remembers the Assistant thread that made it (`tasks.origin_thread_id`): the Assistant's own turn there or a
card the person confirmed there stamps it, a sub-task takes its parent's, and nothing else does. The task list's
`thread` filter reads it (Main also keeps the tasks no thread made), and a report back goes to that thread while it is
open, else to Main. It stays the server's: no view carries the id, and only the task's own read names the thread, to its person alone."""

from backend import task_engine as E
from backend.store import H
from backend.tests.helpers.api import assign, claim, get, headers, post, ready, runner
from backend.tests.helpers.assistant import assistant_turn, turn_message


def handoff(api, *titles):
    """Ben asks his Assistant; its turn hands each piece of work to ops. Returns the tasks and the turn's room."""
    _, attempt = assistant_turn(api, "ben-test", "Have ops take these")
    made = [
        post(api, "tasks", {"owner": "ops", "title": title, "body": "For Oct 1."}, token=attempt["token"])
        for title in titles or ("Draft the launch post",)
    ]
    with api.app.state.store.read() as c:
        room = c.execute("SELECT conversation_id FROM messages WHERE id=?", (turn_message(api, attempt),)).fetchone()[0]
    return made, room


def second_thread(api, room, older=False):
    """Another open Assistant thread of the same person, as several threads per person allow (the one-open-room index
    goes). `older` makes it the person's Main: their oldest open one."""
    with api.app.state.store.transaction() as c:
        c.execute("DROP INDEX IF EXISTS one_active_personal_room")
        row = dict(c.execute("SELECT * FROM conversations WHERE id=?", (room,)).fetchone())
        new = H.new_id()
        row.update(id=new, created_at="2000-01-01T00:00:00.000000Z" if older else H.now(), last_seq=0)
        if row.get("root_id") == room:
            row["root_id"] = new
        c.execute(
            f"INSERT INTO conversations ({','.join(row)}) VALUES ({','.join('?' * len(row))})", tuple(row.values())
        )
    return new


def stored(api, task_id):
    with api.app.state.store.read() as c:
        return c.execute("SELECT origin_thread_id FROM tasks WHERE id=?", (task_id,)).fetchone()[0]


def listed(api, token="ben-test", **query):
    r = api.get("/api/v2/tasks", params={"status": "all", **query}, headers=headers(token))
    assert r.status_code == 200, r.text
    return {t["id"] for t in r.json()["tasks"]}


def done(api, task_id, why="Shipped."):
    with api.app.state.store.transaction() as c:
        row = E.task(c, task_id)
        E.move(c, task_id, E.CLOSED, "human:ana", why, seen_version=row["version"])


def report_room(api, task_id):
    with api.app.state.store.read() as c:
        return c.execute(
            "SELECT conversation_id FROM messages WHERE json_extract(refs,'$.report_back')=1 "
            "AND coalesce(json_extract(refs,'$.about_task'), json_extract(refs,'$.task'))=? "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (task_id,),
        ).fetchone()[0]


def test_the_assistants_turn_stamps_its_thread_and_only_it(api):
    [made], room = handoff(api)
    assert stored(api, made["id"]) == room
    # No reader's view carries it: not the person whose thread it is, nor the bot it was handed to (the task's own
    # read and its list row; the live stream's task rows are built by the list's task_views).
    r = runner(api)
    assign(api, r, "ops")
    ready(api, r, ["ops"])
    ops = claim(api, r, "ops")["token"]
    for token in ("ben-test", ops):
        assert "origin_thread_id" not in get(api, f"tasks/{made['id']}", token=token)["task"]
        listed = api.get("/api/v2/tasks", params={"ids": made["id"], "brief": "true"}, headers=headers(token))
        assert [sorted(t) for t in listed.json()["tasks"] if "origin_thread_id" in t] == [], listed.text
        assert [t["id"] for t in listed.json()["tasks"]] == [made["id"]], listed.text
    # The task's own read names the thread to the person whose chat it is (its From row), to no one else.
    assert get(api, f"tasks/{made['id']}", token="ben-test")["task"]["origin_thread"]["id"] == room
    assert "origin_thread" not in get(api, f"tasks/{made['id']}", token=ops)["task"]
    assert "origin_thread" not in get(api, f"tasks/{made['id']}")["task"]
    # A task the person files themselves, outside any turn, has none.
    plain = post(api, "tasks", {"owner": "ops", "title": "Book the venue"}, token="ben-test")
    assert stored(api, plain["id"]) is None
    # A bot filing in its own run (not the Assistant's) stamps nothing either.
    with api.app.state.store.transaction() as c:
        token = H.RUN.set("not-an-assistant-run")
        try:
            other = H.task_create(c, "bot:ops", "Check the venue list", "", "bot:ops")
        finally:
            H.RUN.reset(token)
    assert stored(api, other["id"]) is None


def test_a_sub_task_takes_its_parents_thread(api):
    [made], room = handoff(api)
    with api.app.state.store.transaction() as c:
        child = H.task_create(c, "bot:ops", "Collect the quotes", "", "bot:ops", parent_id=made["id"])
        loose = H.task_create(c, "bot:ops", "Unrelated upkeep", "", "bot:ops")
    assert stored(api, child["id"]) == room
    assert stored(api, loose["id"]) is None


def test_a_confirmed_card_stamps_the_thread_it_was_shown_in(api):
    card = post(
        api,
        "assistant/actions",
        {
            "summary": "Hand the venue to ops",
            "path": "/api/v2/tasks",
            "body": {"title": "Find a venue", "owner": "ops"},
        },
        "ben-test",
    )["action"]
    post(api, f"assistant/actions/{card['id']}/confirm", {}, "ben-test")
    with api.app.state.store.read() as c:
        room = c.execute("SELECT conversation_id FROM assistant_actions WHERE id=?", (card["id"],)).fetchone()[0]
        task = c.execute("SELECT id, origin_thread_id FROM tasks WHERE title='Find a venue'").fetchone()
        assert c.execute("SELECT room_key FROM conversations WHERE id=?", (room,)).fetchone()[0] == "assistant"
    assert task["origin_thread_id"] == room


def test_the_thread_filter_lists_a_threads_tasks_and_main_keeps_the_unthreaded(api):
    [made], main = handoff(api)
    plain = post(api, "tasks", {"owner": "ops", "title": "Book the venue"}, token="ben-test")
    other = second_thread(api, main)
    with api.app.state.store.transaction() as c:
        later = H.task_create(c, "human:ben", "Print the badges", "", "bot:ops")
        c.execute("UPDATE tasks SET origin_thread_id=? WHERE id=?", (other, later["id"]))
    mine = {made["id"], plain["id"], later["id"]}
    assert listed(api, thread=other) & mine == {later["id"]}
    assert listed(api, thread="main") & mine == {made["id"], plain["id"]}
    assert listed(api, thread=main) & mine == {made["id"], plain["id"]}
    # Another person's thread, or a room that is no Assistant thread, is refused rather than answered empty.
    for token, thread in (("cara-test", other), ("ben-test", made["conversation_id"]), ("ben-test", "nope")):
        r = api.get("/api/v2/tasks", params={"thread": thread}, headers=headers(token))
        assert r.status_code == 422 and r.json()["error"]["code"] == "thread", r.text


def test_a_report_back_goes_to_its_thread_while_open_else_to_main(api):
    (first, second, third), origin = handoff(api, "Draft the post", "Book a room", "Pay it")
    main = second_thread(api, origin, older=True)
    done(api, first["id"])
    assert report_room(api, first["id"]) == origin
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE conversations SET archived_at=? WHERE id=?", (H.now(), origin))
    done(api, second["id"])
    assert report_room(api, second["id"]) == main
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE conversations SET archived_at=NULL, closed_at=? WHERE id=?", (H.now(), origin))
    done(api, third["id"])
    assert report_room(api, third["id"]) == main
