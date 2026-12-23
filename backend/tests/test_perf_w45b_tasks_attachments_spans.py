"""Wave 45B: the task list counts attachments in SQL and never builds one, a task's own view looks for a cover among its
attachments only when one is a picture, and a list read says how much of its time was the shared-read wait. Synthetic
rows only."""

import asyncio
import dataclasses
import json

import pytest
from starlette.responses import JSONResponse

from backend import files, flight, shared_reads, task_list_routes, task_reads
from backend.auth import Identity
from backend.blobs import Blobs
from backend.tests.helpers import api_app
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import api_settings, get, post
from backend.tests.helpers.claim_statements import traced
from backend.tests.helpers.page_requirement import _page

ANA = Identity("human:ana", "owner", "ana@acme.example")
CARA = Identity("human:cara", "human", "cara@acme.example")
AT = "2026-12-01T10:00:00.000Z"
EACH = "SELECT a.task_id,b.id,b.name"  # the read of every attachment
COUNT = "SELECT a.task_id,COUNT(*)"
ASSET_COVERS = "FROM task_assets a CROSS JOIN blobs"  # task_reads._ASSET_PICTURES


def _blob(c, bid, mime, name=None, **media):
    c.execute(
        "INSERT INTO blobs(id,owner,digest,size,name,content_type,created_at) VALUES(?,'bot:ops',?,10,?,?,?)",
        (bid, "d-" + bid, name or bid, mime, AT),
    )
    if media:
        cols = ",".join(media)
        c.execute(f"INSERT INTO blob_media(blob_id,{cols}) VALUES(?{',?' * len(media)})", (bid, *media.values()))


def _attach(c, tid, bid, mime, name=None, **media):
    _blob(c, bid, mime, name, **media)
    c.execute("INSERT INTO task_assets(task_id,blob_id) VALUES(?,?)", (tid, bid))


@pytest.fixture
def board(api):
    """{name: task id}: one task with no file, one with documents, one with an image, one with a video, one with a video
    without a frame, and one whose cover is a bot's file beside a plain attachment."""
    names = ("none", "documents", "image", "video", "frameless", "drawn")
    ids = {name: post(api, "tasks", {"owner": "ops", "title": name, "body": "Do it."})["id"] for name in names}
    with api.app.state.store.transaction() as c:
        _attach(c, ids["documents"], "terms", "application/pdf", "terms.pdf")
        _attach(c, ids["documents"], "notes", "text/plain", "notes.txt")
        _attach(c, ids["image"], "scan", "IMAGE/PNG", "scan.png", width=50, height=60)
        _attach(c, ids["image"], "brief", "application/pdf", "brief.pdf")
        _blob(c, "frame", "image/jpeg")
        _attach(c, ids["video"], "film", "video/mp4", "film.mp4", poster_blob_id="frame", width=1920, height=1080)
        _attach(c, ids["frameless"], "raw", "video/mp4", "raw.mp4")
        _attach(c, ids["drawn"], "script", "text/plain", "script.txt")
        _blob(c, "art", "image/png", width=30, height=40)
        c.execute(
            "INSERT INTO bot_files(id,bot_id,scope,identity,title,kind,locator,task_id,current_version,"
            "first_activity_at,last_activity_at) VALUES('poster','ops','bot','poster','Art','doc','tico_blob',?,1,?,?)",
            (ids["drawn"], AT, AT),
        )
        c.execute(
            "INSERT INTO bot_file_versions(file_id,version,blob_id,digest,size,name,mime,actor,created_at) "
            "VALUES('poster',1,'art','d-art',10,'art.png','image/png','bot:ops',?)",
            (AT,),
        )
    return ids


FILES = {"none": 0, "documents": 2, "image": 2, "video": 1, "frameless": 1, "drawn": 1}
COVERS = {
    "none": None,
    "documents": None,
    "image": {"url": "/api/v2/files/scan?v=1", "width": 50, "height": 60},
    "video": {"url": "/api/v2/files/film/poster?v=1", "width": 1920, "height": 1080},
    "frameless": None,
    "drawn": {"url": "/api/v2/files/poster?v=1", "width": 30, "height": 40},
}


def test_the_list_counts_files_without_reading_or_checking_each(api, board, monkeypatch):
    real, handed = files.readable_page_refs, []

    def checked(c, auth, who, refs, **more):
        handed.append(json.dumps(refs, default=str))
        return real(c, auth, who, refs, **more)

    monkeypatch.setattr(files, "readable_page_refs", checked)
    with traced(api) as seen:
        rows = {row["id"]: row for row in get(api, "tasks?ids=" + ",".join(board.values()))["tasks"]}
    assert {name: rows[tid]["files"] for name, tid in board.items()} == FILES
    assert {name: rows[tid]["cover"] for name, tid in board.items()} == COVERS
    assert not any("attachments" in row for row in rows.values())
    assert not [s for s in seen if EACH in s] and sum(COUNT in s for s in seen) == 1
    assert handed and not [refs for refs in handed if '"attachments"' in refs or "terms.pdf" in refs]

    # A brief row never said how many files its task has, and still does not.
    brief = get(api, "tasks?brief=true&ids=" + ",".join(board.values()))["tasks"]
    assert len(brief) == len(board) and not any({"files", "attachments", "cover"} & set(row) for row in brief)


def test_a_counted_row_is_the_whole_row_with_its_attachments_counted(api, board):
    """The bytes of each reader's rows, a page one of them may not open named by an attachment and by a title included,
    and one snapshot asked for both kinds of row gives each its own."""
    store, auth = api.app.state.store, api.app.state.auth
    store.blobs = store.blobs or Blobs(store.settings)
    titled = post(api, "tasks", {"owner": "ops", "title": "Read it", "body": "Do it."})["id"]
    with store.transaction() as c:
        X.bot(c, "writer")
        page, _version = _page(c, store)
        c.execute(
            "INSERT INTO pages(file_id,audience,created_at,updated_at) VALUES(?,?,?,?)",
            (page, json.dumps({"people": ["ana"]}), AT, AT),
        )
        _attach(c, board["documents"], "linked", "text/plain", "/files/" + page)
        c.execute("UPDATE tasks SET title=? WHERE id=?", ("/files/" + page, titled))
    visible_tasks = task_list_routes.readers(auth)[3]

    def read(who, *kinds):
        with store.read_transaction() as c:
            return [visible_tasks(c, who, include_attachments=kind)[0] for kind in kinds]

    for who, opens in ((ANA, True), (CARA, False)):
        (whole,), (counted,) = read(who, True), read(who, False)
        assert read(who, False, True, False) == [counted, whole, counted]
        attached = [file for row in whole for file in row.get("attachments", ())]
        assert len(attached) == sum(FILES.values()) + 1
        assert any(file.get("removed") for file in attached) is not opens
        assert any(row.get("removed") for row in counted) is not opens  # the task whose title names the page
        for row in whole:
            if "attachments" in row:
                row["files"] = len(row.pop("attachments"))
        assert json.dumps(counted) == json.dumps(whole)


def test_a_tasks_view_looks_for_a_cover_among_its_attachments_only_when_one_is_a_picture(api, board):
    for name, tid in board.items():
        with traced(api) as seen:
            shown = get(api, "tasks/" + tid)["task"]
        assert shown["cover"] == COVERS[name] and len(shown["attachments"]) == FILES[name], name
        assert any(ASSET_COVERS in s for s in seen) is (name in ("image", "video", "frameless")), name
        with api.app.state.store.read() as c:
            assert task_reads.covers(c, [tid]).get(tid) == COVERS[name], name


# ---- where a list read's time went


def test_each_request_of_a_shared_read_times_its_own_wait(monkeypatch):
    """The first waits for nothing; the one that queues the next read waits until it begins, apart from the read's own
    parts; one that joins it waits for the answer."""
    now = [100.0]
    monkeypatch.setattr(shared_reads, "clock", lambda: now[0])

    async def run():
        limiter, gate, kept, began = shared_reads.SharedReads(), asyncio.Event(), [], []

        async def ask():
            cost, token = flight.request_started()
            kept.append(cost[4])

            async def compute():
                began.append(dict(cost[4]))
                with flight.part("work"):
                    await gate.wait()
                return JSONResponse({})

            try:
                return await limiter.answer(("key",), compute, 1.0)
            finally:
                flight.request_finished(token)

        asked = []
        for _ in range(3):
            asked.append(asyncio.create_task(ask()))
            for _ in range(5):
                await asyncio.sleep(0)
        assert len(began) == 1 and limiter.joined == 2
        now[0] += 1.0
        gate.set()
        assert [answer.status_code for answer in await asyncio.gather(*asked)] == [200] * 3
        first, queued, joined = kept
        assert set(first) == {"work"} and set(queued) == {"shared_wait", "work"} and set(joined) == {"shared_wait"}
        assert began == [{}, {"shared_wait": queued["shared_wait"]}], "the wait ended before the read began"

    asyncio.run(run())


@pytest.fixture
def recorded(tmp_path, api_database, monkeypatch):
    """The api fixture's app with the flight recorder and the read rate on, and each request's parts."""
    monkeypatch.setenv("TICO_READ_RATE_SECONDS", "1")
    monkeypatch.setattr(
        api_app, "api_settings", lambda path: dataclasses.replace(api_settings(path), flight_recorder=True)
    )
    for client in api_app.api_client(tmp_path, api_database):
        rec, seen = client.app.state.flight, []
        handed = rec.request

        def request(route, caller, status, ms, nbytes=0, actor="", cost=None, client=""):
            if route == "GET /api/v2/tasks" and cost is not None:
                seen.append(dict(cost[4]))
            return handed(route, caller, status, ms, nbytes, actor, cost, client)

        monkeypatch.setattr(rec, "request", request)
        yield client, seen


def test_a_list_read_tells_the_shared_wait_from_its_own_work(recorded, monkeypatch):
    api, seen = recorded
    now = [100.0]
    monkeypatch.setattr(shared_reads, "clock", lambda: now[0])
    post(api, "tasks", {"owner": "ops", "title": "Plan", "body": "Do it."})
    stages = {"auth", "before", "shared_acl", "select", "views", "counts", "etag"}
    first = get(api, "tasks?counts=stage")
    now[0] -= 0.05  # the next read of it may begin 50 ms from now
    assert get(api, "tasks?counts=stage") == first and len(first["tasks"]) == 1
    alone, held = seen
    assert set(alone) == stages and set(held) == stages | {"shared_wait"}
    assert held["shared_wait"] >= 40 and held["before"] >= held["shared_wait"]  # `before` holds the wait too
    get(api, "tasks?search=plan")
    assert stages - {"counts"} <= set(seen[-1])
