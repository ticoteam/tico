"""Wave 6C: which live task rows are whole, and the three queries every task read runs.

The old forms of the queries are kept here as the reference: the new ones give the same answer, and their cost does not
follow the server's queue (the waiting job, the sessions list) or every version of every file (the cover)."""

import json
from typing import Any, cast

import pytest

from backend import events as E
from backend import task_actions_routes, task_list_routes, task_reads, task_relations, views
from backend.auth import Identity
from backend.store import H
from backend.tests.helpers.api import post

AT = "2026-12-01T10:00:00.000Z"
ANA = Identity("human:ana", "owner", "ana@acme.example")
WHOLE = {"relations", "roles", "parts", "children_summary", "attachments", "cover", "origin_actor"}

OLD_WAIT = (
    f"SELECT j.id,j.bot_id,j.message_id,j.state,{H.in_person_name_sql()} AS person_sent "
    "FROM jobs j INDEXED BY jobs_queued JOIN messages m ON m.id=j.message_id "
    "JOIN conversations cv ON cv.id=m.conversation_id "
    f"WHERE j.state='queued' AND {H.MESSAGE_TASK_SQL}=? ORDER BY j.created_at LIMIT 1"
)
OLD_COVER = (
    "WITH visuals AS (SELECT f.task_id,f.id,v.version,v.mime,v.created_at,v.rowid AS position,"
    "coalesce(v.width,m.width) AS width,coalesce(v.height,m.height) AS height,"
    "coalesce(v.thumb_blob_id,m.thumb_blob_id) AS thumb_blob_id,"
    "coalesce(v.poster_blob_id,m.poster_blob_id) AS poster_blob_id "
    "FROM bot_files f JOIN bot_file_versions v ON v.file_id=f.id LEFT JOIN blob_media m ON m.blob_id=v.blob_id "
    "WHERE f.task_id=?1 AND f.archived=0 AND f.locator='tico_blob' "
    "UNION ALL SELECT a.task_id,b.id,1,b.content_type,b.created_at,b.rowid,"
    "m.width,m.height,m.thumb_blob_id,m.poster_blob_id "
    "FROM task_assets a JOIN blobs b ON b.id=a.blob_id LEFT JOIN blob_media m ON m.blob_id=b.id "
    "WHERE a.task_id=?1 AND NOT EXISTS (SELECT 1 FROM bot_file_versions v WHERE v.blob_id=b.id)), "
    "ranked AS (SELECT *,ROW_NUMBER() OVER (PARTITION BY task_id "
    "ORDER BY created_at DESC,version DESC,position DESC) AS rank FROM visuals "
    "WHERE mime LIKE 'image/%' OR (mime LIKE 'video/%' AND poster_blob_id IS NOT NULL)) "
    "SELECT * FROM ranked WHERE rank=1"
)


def _steps(c, read):
    """What `read()` gives, and how many steps SQLite took for it: work that does not depend on the computer."""
    taken = [0]

    def step():
        taken[0] += 1

    c.set_progress_handler(step, 1)
    try:
        return read(), taken[0]
    finally:
        c.set_progress_handler(None, 0)


def _made(api, title):
    return post(api, "tasks", {"owner": "ben", "title": title, "body": "Details."})


def _live(api, cursor):
    """{task id: event} Ana's stream sends for what changed after `cursor`, through the server's own task_views."""
    task_views = task_list_routes.readers(api.app.state.auth)[2]
    with api.app.state.store.read() as c:
        sent = E.read(c, api.app.state.auth, ANA, cursor, topics=("tasks",), task_views=task_views)[0]
    return {data["id"]: data for _, _, data in sent}


def test_only_a_change_a_brief_row_cannot_show_sends_the_whole_task(api):
    store = api.app.state.store
    moved, other, linked = (_made(api, title) for title in ("Close May", "Launch", "Write the page"))
    with store.read() as c:
        cursor = E.latest(c)
    with store.transaction() as c:
        c.execute("UPDATE tasks SET title='Close the month' WHERE id=?", (moved["id"],))
        task_relations.relate(c, "human:ana", linked["id"], other["id"], "related")
    fresh = _made(api, "Just filed")

    sent = _live(api, cursor)
    assert WHOLE <= set(sent[fresh["id"]]["task"]), "a task the client has never held"
    assert "relation" in sent[linked["id"]]["kinds"]
    assert [row["id"] for row in sent[linked["id"]]["task"]["relations"]["related"]] == [other["id"]]
    slim = sent[moved["id"]]
    assert slim["task"]["title"] == "Close the month" and not WHOLE & set(slim["task"])


@pytest.mark.parametrize("kind", sorted(E.WHOLE_TASK_KINDS))
def test_a_whole_kind_counts_wherever_it_falls_in_the_batch(api, kind):
    """The event's `kind` is the last change; an `update` after the one that matters must not slim the row."""
    row = _made(api, "Ship release")
    with api.app.state.store.read() as c:
        cursor = E.latest(c)
    with api.app.state.store.transaction() as c:
        for change in (kind, "update"):
            c.execute(
                "INSERT INTO changes(topic,kind,subject_id,created_at) VALUES('tasks',?,?,?)",
                (change, row["id"], H.now()),
            )
    sent = _live(api, cursor)[row["id"]]
    assert sent["kind"] == "update" and WHOLE <= set(sent["task"])


def _queue(c, conversation, refs, at, bot="ops"):
    """A message in `conversation` with these refs, and the waiting job it left."""
    said = H.new_id()
    c.execute(
        "INSERT INTO messages(id,conversation_id,sender_id,body,refs,created_at) VALUES(?,?,'human:ana',?,?,?)",
        (said, conversation, "Look at " + said, json.dumps(refs), at),  # a job of a repeated message is canceled
    )
    c.execute(
        "INSERT INTO jobs(id,message_id,bot_id,state,created_at) VALUES(?,?,?,'queued',?)", ("j" + said, said, bot, at)
    )
    return "j" + said


def _wait(c, task_id):
    """The task's waiting job, once both ways to it and the old query agree."""
    both = (views.TASK_WAIT_SQL, views.TASK_WAIT_LONG_QUEUE_SQL, OLD_WAIT)
    short, long, old = ([tuple(row) for row in c.execute(sql, (task_id,))] for sql in both)
    assert short == long == old
    return short[0][0] if short else None


def test_a_tasks_waiting_job_is_found_however_its_message_names_the_task(api):
    store = api.app.state.store
    task, other = _made(api, "Close May"), _made(api, "Close June")
    tid = task["id"]
    with store.transaction() as c:
        c.execute("UPDATE jobs SET state='completed'")
        assert _wait(c, tid) is None
        room, away = task["conversation_id"], other["conversation_id"]
        # Each is older than the one before, so each in turn is the first in line.
        own = _queue(c, room, {}, "2026-12-01T09:09:00.000Z")
        assert _wait(c, tid) == own
        _queue(c, room, {"task": other["id"]}, "2026-12-01T09:01:00.000Z")
        assert _wait(c, tid) == own, "a message in the task's room about another task is the other task's"
        assert _wait(c, other["id"]) != own
        for n, refs in enumerate(({"task": tid}, {"task": [tid, other["id"]]}, {"task_id": tid}, {"task_id": [tid]})):
            job = _queue(c, away, refs, f"2026-12-01T09:0{8 - n}:00.000Z")
            assert _wait(c, tid) == job, refs
        first = _wait(c, tid)
        _queue(c, away, {"task": other["id"], "task_id": tid}, "2026-12-01T09:02:00.000Z")
        assert _wait(c, tid) == first, "`task` decides before `task_id`"


def _task_read(api, c, task):
    """What the task's read finds of the queue: (what it waits for, the agents on it, the SQLite steps of both)."""
    state = api.app.state
    row = dict(c.execute("SELECT * FROM tasks WHERE id=?", (task["id"],)).fetchone())

    def read():
        agents = task_actions_routes.task_sessions(c, state.auth, ANA, row)
        return views.task_wait(c, row["id"]), [agent["agent"] for agent in agents]

    read()  # the first run on a connection takes a few steps more
    (waits, agents), steps = _steps(c, read)
    return waits, agents, steps


def _plan_steps(c, task, wait_sql, sessions_sql):
    """The steps of the two queue reads alone, by these queries."""
    cid = task["conversation_id"]
    wait = _steps(c, lambda: c.execute(wait_sql, (task["id"],)).fetchall())[1]
    return wait + _steps(c, lambda: c.execute(sessions_sql, (cid, cid, task["id"], cid, "", "")).fetchall())[1]


SHORT = (views.TASK_WAIT_SQL, task_actions_routes.SESSIONS_SQL)
LONG = (views.TASK_WAIT_LONG_QUEUE_SQL, task_actions_routes.SESSIONS_LONG_QUEUE_SQL)


def test_a_long_queue_elsewhere_does_not_slow_a_tasks_read(api):
    task, busy = _made(api, "Close May"), _made(api, "Import statements")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE jobs SET state='completed'")
        _queue(c, task["conversation_id"], {}, AT, bot="finance")
        for _ in range(views.SHORT_QUEUE - 1):
            _queue(c, busy["conversation_id"], {}, AT)
        assert not views.queue_is_long(c)
        waits, agents, _ = _task_read(api, c, task)
        assert waits and "bot:finance" in agents
        _queue(c, busy["conversation_id"], {}, AT)
        assert views.queue_is_long(c)
        *found, before = _task_read(api, c, task)
        assert found == [waits, agents], "the same answer on both sides of the line"
        for _ in range(535):
            _queue(c, busy["conversation_id"], {}, AT)
        assert _task_read(api, c, task) == (waits, agents, before), "600 waiting jobs cost what 65 do"
        assert before < _plan_steps(c, task, *SHORT) / 4


@pytest.mark.parametrize("waiting", [0, 10])
def test_a_long_thread_does_not_slow_a_tasks_read_while_the_queue_is_short(api, waiting):
    task = _made(api, "A year of comments")
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE jobs SET state='completed'")
        for n in range(waiting):
            _queue(c, task["conversation_id"], {"task": task["id"]}, f"2026-12-01T09:{n:02d}:00.000Z", bot="finance")
        *found, before = _task_read(api, c, task)
        assert bool(found[0]) == ("bot:finance" in found[1]) == bool(waiting)
        refs = json.dumps({"task": task["id"]})
        c.executemany(
            "INSERT INTO messages(id,conversation_id,sender_id,body,refs,created_at) VALUES(?,?,'human:ana','Ok',?,?)",
            [(H.new_id(), task["conversation_id"], refs, AT) for _ in range(1000)],
        )
        assert _task_read(api, c, task) == (*found, before), "1,000 more messages cost nothing"
        assert before < _plan_steps(c, task, *LONG) / 4


def test_a_link_change_carries_the_pull_request_state_past_a_page_the_reader_cannot_open(api):
    row = _made(api, "Ship release")
    store = api.app.state.store
    with store.transaction() as c:
        H.task_link(c, "human:ana", row["id"], "https://github.com/acme/shop/pull/7", kind="pr")
        cursor = E.latest(c)
        c.execute("UPDATE task_links SET checks='failing' WHERE task_id=?", (row["id"],))
    sent = _live(api, cursor)[row["id"]]
    assert sent["kinds"] == ["link"] and sent["task"]["pr_state"] == "failing" and not WHOLE & set(sent["task"])

    real = task_list_routes.readers(api.app.state.auth)[2]
    calls = []

    def hiding(rows, c, who, visible_sql="1", brief=False):
        calls.append((len(rows), brief))
        shown = real(rows, c, who, visible_sql, brief=brief)
        for task in shown:
            task["links"].append({"removed": True, "label": "A page you can't open"})
        return shown

    cast(Any, hiding)._supports_brief = True
    with store.read() as c:
        read = E.read(c, api.app.state.auth, ANA, cursor, topics=("tasks",), task_views=hiding)[0]
    assert [data["task"]["pr_state"] for _, _, data in read] == ["failing"]
    assert calls == [(1, True)], "no call for the empty half of the batch"


def _blob(c, bid, mime, at=AT, **media):
    c.execute(
        "INSERT INTO blobs(id,owner,digest,size,name,content_type,created_at) VALUES(?,'bot:ops',?,10,?,?,?)",
        (bid, "d-" + bid, bid, mime, at),
    )
    if media:
        cols = ",".join(media)
        c.execute(f"INSERT INTO blob_media(blob_id,{cols}) VALUES(?{',?' * len(media)})", (bid, *media.values()))


def _file(c, task_id, fid, versions, archived=0):
    """A file of the task: `versions` is [(blob, mime, at)], oldest first."""
    c.execute(
        "INSERT INTO bot_files(id,bot_id,scope,identity,title,kind,locator,task_id,current_version,first_activity_at,"
        "last_activity_at,archived) VALUES(?,'ops','bot',?,?,'doc','tico_blob',?,?,?,?,?)",
        (fid, fid, fid, task_id, len(versions), AT, AT, archived),
    )
    for n, (blob, mime, at) in enumerate(versions, 1):
        c.execute(
            "INSERT INTO bot_file_versions(file_id,version,blob_id,digest,size,name,mime,actor,created_at) "
            "VALUES(?,?,?,?,10,?,?,'bot:ops',?)",
            (fid, n, blob, "d-" + blob, fid, mime, at),
        )


def _cover(c, task_id):
    """The task's cover, once the query agrees with the old one on every column `covers` reads."""
    keys = ("task_id", "id", "version", "mime", "width", "height", "thumb_blob_id")
    new = c.execute(task_reads.COVERS_SQL.format(marks="?"), (task_id, task_id)).fetchall()
    old = c.execute(OLD_COVER, (task_id,)).fetchall()
    assert [[r[k] for k in keys] for r in new] == [[r[k] for k in keys] for r in old]
    return task_reads.covers(c, [task_id]).get(task_id)


def test_a_cover_is_the_newest_picture_with_its_own_size_and_thumbnail(api):
    one, two, bare = (_made(api, title)["id"] for title in ("Poster", "Cut", "No pictures"))
    later, last = "2026-12-01T11:00:00.000Z", "2026-12-01T12:00:00.000Z"
    with api.app.state.store.transaction() as c:
        _blob(c, "frame", "image/jpeg")
        _blob(c, "draft", "image/png", width=10, height=20)
        _blob(c, "final", "image/png", width=30, height=40, thumb_blob_id="frame")
        _blob(c, "note", "text/markdown", last)
        _blob(c, "silent", "video/mp4", last)
        _blob(c, "gone", "image/png", last)
        # Both versions in one instant: the version decides. A page, a video with no poster frame and an archived
        # picture are newer, and none of them is a cover.
        _file(c, one, "art", [("draft", "image/png", AT), ("final", "image/png", AT)])
        _file(c, one, "page", [("note", "text/markdown", last)])
        _file(c, one, "raw", [("silent", "video/mp4", last)])
        _file(c, one, "old", [("gone", "image/png", last)], archived=1)
        # Attached as well as filed: the file is the one shown.
        c.execute("INSERT INTO task_assets(task_id,blob_id) VALUES(?,'final')", (one,))
        assert _cover(c, one) == {"url": "/api/v2/files/art/thumb?v=2", "width": 30, "height": 40}

        _file(c, two, "still", [("draft", "image/png", AT)])
        assert _cover(c, two) == {"url": "/api/v2/files/still?v=1", "width": 10, "height": 20}
        _blob(c, "cut", "video/mp4", later, width=1920, height=1080, poster_blob_id="frame")
        c.execute("INSERT INTO task_assets(task_id,blob_id) VALUES(?,'cut')", (two,))
        assert _cover(c, two) == {"url": "/api/v2/files/cut/poster?v=1", "width": 1920, "height": 1080}

        assert _cover(c, bare) is None
        assert set(task_reads.covers(c, [one, two, bare])) == {one, two}


def test_a_file_with_many_versions_costs_its_cover_less_than_a_sort_of_them(api):
    tid = _made(api, "Many cuts")["id"]
    with api.app.state.store.transaction() as c:
        for n in range(80):
            _blob(c, f"b{n}", "image/png", width=n, height=n)
        _file(c, tid, "art", [(f"b{n}", "image/png", f"2026-12-01T10:{n % 60:02d}:00.000Z") for n in range(80)])
        assert _cover(c, tid)["width"] == 59
        sql = task_reads.COVERS_SQL.format(marks="?")
        new = _steps(c, lambda: c.execute(sql, (tid, tid)).fetchall())[1]
        old = _steps(c, lambda: c.execute(OLD_COVER, (tid,)).fetchall())[1]
    assert new < old * 0.7, (new, old)
