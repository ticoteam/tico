"""Wave 41E: a page of tasks reads its attachments once for its rows and their covers, Health's computers are primed with
the row their statement answers, a task's request is found by its own index, and a write says how long its rule check
or its upload took. Synthetic rows only; the rule check's model is a stand-in."""

import base64
import contextlib
import json

from backend import fleet_runner_routes, flight, health, read_cache, task_reads
from backend.store import H
from backend.tests.helpers.api import assign, claim, get, headers, post, ready, runner
from backend.tests.helpers.claim_statements import traced
from backend.tests.helpers.org_rule_check import color_rule, ruled  # noqa: F401 - a fixture, found by its name

OLD, NEW = "2026-12-01T10:00:00.000Z", "2026-12-01T12:00:00.000Z"
PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 16


def _blob(c, bid, mime, at=OLD, **media):
    c.execute(
        "INSERT INTO blobs(id,owner,digest,size,name,content_type,created_at) VALUES(?,'bot:ops',?,10,?,?,?)",
        (bid, "d-" + bid, bid, mime, at),
    )
    if media:
        cols = ",".join(media)
        c.execute(f"INSERT INTO blob_media(blob_id,{cols}) VALUES(?{',?' * len(media)})", (bid, *media.values()))


def _attach(c, task_id, bid, mime, at=OLD, **media):
    _blob(c, bid, mime, at, **media)
    c.execute("INSERT INTO task_assets(task_id,blob_id) VALUES(?,?)", (task_id, bid))


def _file(c, task_id, fid, *versions):
    """A file of the task: `versions` is (blob, mime, at), oldest first."""
    c.execute(
        "INSERT INTO bot_files(id,bot_id,scope,identity,title,kind,locator,task_id,current_version,first_activity_at,"
        "last_activity_at) VALUES(?,'ops','bot',?,?,'doc','tico_blob',?,?,?,?)",
        (fid, fid, fid, task_id, len(versions), OLD, OLD),
    )
    for n, (blob, mime, at) in enumerate(versions, 1):
        c.execute(
            "INSERT INTO bot_file_versions(file_id,version,blob_id,digest,size,name,mime,actor,created_at) "
            "VALUES(?,?,?,?,10,?,?,'bot:ops',?)",
            (fid, n, blob, "d-" + blob, fid, mime, at),
        )


def _tasks(api, *titles):
    return [post(api, "tasks", {"owner": "ops", "title": title, "body": "Do it."})["id"] for title in titles]


def _listed(api, ids):
    """Each task's cover on one page of the list, and the page's reads of task_assets."""
    with traced(api) as seen:
        rows = get(api, "tasks?ids=" + ",".join(ids))["tasks"]
    assert {row["id"] for row in rows} == set(ids)
    return {row["id"]: row["cover"] for row in rows}, [s for s in seen if "FROM task_assets a" in s]


def _covers(api, ids, **known):
    with api.app.state.store.read_transaction() as c:
        return task_reads.covers(c, ids, **known)


# ---- covers


def test_a_page_whose_attachments_are_no_pictures_reads_them_once(api):
    ids = drawn, plain = _tasks(api, "Poster", "Contract")
    with api.app.state.store.transaction() as c:
        _attach(c, drawn, "terms", "application/pdf", NEW)
        _attach(c, plain, "notes", "text/plain", NEW)
        _blob(c, "art", "image/png", width=30, height=40)
        _blob(c, "readme", "text/markdown", NEW)
        _file(c, drawn, "poster", ("art", "image/png", OLD), ("readme", "text/markdown", NEW))
    covers, reads = _listed(api, ids)
    want = {"url": "/api/v2/files/poster?v=1", "width": 30, "height": 40}
    assert covers == {drawn: want, plain: None}
    assert len(reads) == 1 and "CROSS JOIN" not in reads[0]  # the rows' attachments; the covers read none
    assert _covers(api, ids) == _covers(api, ids, asset_ids=set()) == {drawn: want}


def test_only_the_tasks_with_a_picture_attached_have_their_attachments_read_for_a_cover(api):
    ids = shouted, cut, silent, both = _tasks(api, "Scan", "Film", "No frame", "Newer attachment")
    with api.app.state.store.transaction() as c:
        _attach(c, shouted, "scan", "IMAGE/PNG", width=50, height=60)  # LIKE ignores case, so the page does too
        _blob(c, "frame", "image/jpeg")
        _blob(c, "film", "video/mp4", poster_blob_id="frame", width=1920, height=1080)
        _file(c, cut, "film-file", ("film", "video/mp4", OLD))
        _attach(c, cut, "script", "application/pdf", NEW)
        _attach(c, silent, "raw", "video/mp4", NEW)
        _blob(c, "sketch", "image/png")
        _file(c, both, "sketch-file", ("sketch", "image/png", OLD))
        _attach(c, both, "final", "image/png", NEW, width=7, height=8, thumb_blob_id="frame")
    covers, reads = _listed(api, ids)
    want = {
        shouted: {"url": "/api/v2/files/scan?v=1", "width": 50, "height": 60},
        cut: {"url": "/api/v2/files/film-file/poster?v=1", "width": 1920, "height": 1080},
        both: {"url": "/api/v2/files/final/thumb?v=1", "width": 7, "height": 8},
    }
    assert covers == {**want, silent: None}
    (cover_read,) = [s for s in reads if "CROSS JOIN" in s]
    asked = cover_read.split("FROM task_assets a", 1)[1]
    assert [tid in asked for tid in ids] == [True, False, True, True] and len(reads) == 2
    assert _covers(api, ids) == _covers(api, ids, asset_ids={shouted, silent, both}) == want
    with api.app.state.store.read() as c:  # no transaction, so no snapshot keeps what was read
        assert task_reads.covers(c, ids, asset_ids={shouted, silent, both}) == want
        assert task_reads.covers(c, [], asset_ids=set()) == {}


# ---- Health's computers


def test_a_computers_primed_readiness_is_the_row_its_statement_answers(api):
    computer = runner(api)
    assign(api, computer, "ops")
    ready(api, computer, ["ops"])
    rid = computer["runner_id"]
    with api.app.state.store.read_transaction() as c:
        health.prime_runner_documents(c, [rid, "gone", rid, None])
        primed = read_cache.cache(c)
        row = primed[("one", health.RUNNER_READINESS_SQL, (rid,))]
        stored = c.execute(health.RUNNER_READINESS_SQL, (rid,)).fetchone()
        assert row[0] == row["readiness"] == stored[0] != rid
        assert dict(row) == dict(stored) and list(row.keys()) == list(stored.keys()) and tuple(row) == tuple(stored)
        assert primed[("one", health.RUNNER_READINESS_SQL, ("gone",))] is None
        assert c.execute(health.RUNNER_READINESS_SQL, ("gone",)).fetchone() is None
        assert health.runner_document(c, rid) == json.loads(stored[0]) and health.runner_document(c, "gone") == {}


# ---- the parts a write names


@contextlib.contextmanager
def timed():
    """The parts the requests in the block name, as the flight recorder (off in this app) keeps them for each request."""
    cost, token = flight.request_started()
    try:
        yield cost[4]
    finally:
        flight.request_finished(token)


def test_a_completion_times_its_rule_check_and_reads_no_labels_for_it(ruled, monkeypatch):  # noqa: F811 - pytest passes the fixture by its name
    api, judge = ruled
    color_rule(api)
    computer = runner(api)
    assign(api, computer, "ops")
    ready(api, computer, ["ops"])
    _tasks(api, "Write the launch note")
    aid = claim(api, computer)["id"]
    post(api, f"attempts/{aid}/started", {"thread_id": "t-1"}, computer["token"])
    real, checked = fleet_runner_routes.completion_rule_check, []

    with traced(api) as seen:

        def check(*args):
            before = len(seen)
            verdict = real(*args)
            checked.extend(seen[before:])
            return verdict

        monkeypatch.setattr(fleet_runner_routes, "completion_rule_check", check)
        body = {"outcome": "completed", "text": "The note is written.", "last_seq": 0}
        with timed() as parts:
            post(api, f"attempts/{aid}/complete", body, computer["token"])
    assert parts["rule_check"] > 0
    (call,) = judge.calls
    assert "Write the launch note" in json.dumps(call["state"])  # the task was read, and named to the check
    assert checked and not [s for s in checked if "task_tags" in s]


def test_a_move_times_its_rule_check(ruled):  # noqa: F811 - pytest passes the fixture by its name
    api, judge = ruled
    color_rule(api)
    task = post(api, "tasks", {"owner": "ops", "title": "Write the launch note", "body": "Draft it."})
    judge.calls.clear()
    body = {"to": "closed", "why": "Nobody needs it now.", "version": task["version"]}
    with timed() as parts:
        post(api, f"tasks/{task['id']}/move", body, "ops-test")
    assert len(judge.calls) == 1 and parts["rule_check"] > 0


def test_a_task_file_times_its_upload_and_a_replay_stores_nothing(api):
    (tid,) = _tasks(api, "Film")
    path = f"/api/v2/tasks/{tid}/files"

    def send(key, **sent):
        with timed() as parts:
            answer = api.post(path, headers=headers(key=key), **sent)
        assert answer.status_code == 200, answer.text
        return answer.json(), parts

    note = {"json": {"name": "note.pdf", "content_base64": base64.b64encode(b"%PDF-1.7\n").decode()}}
    film = {"files": {"file": ("cut.mp4", b"film", "video/mp4"), "poster": ("p.png", PNG, "image/png")}}
    for key, sent in (("note", note), ("film", film)):
        first, stored = send(key, **sent)
        assert stored["blob_put"] > 0
        again, replayed = send(key, **sent)
        assert again == first and "blob_put" not in replayed
    blobs = api.app.state.blobs
    with api.app.state.store.read() as c:
        kept = c.execute("SELECT digest FROM blobs WHERE name IN ('note.pdf','cut.mp4','poster')").fetchall()
    assert len(kept) == 3 and all((blobs.directory / blobs.key(row[0])).exists() for row in kept)


# ---- the indexes


def test_a_tasks_request_is_its_first_message_whatever_was_said_since(api):
    one, other = _tasks(api, "One", "Other")
    post(api, f"tasks/{one}/comments", {"text": "Any news?"})
    with api.app.state.store.transaction() as c:
        names = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        assert {"bot_file_versions_media", "messages_task_request"} <= names
        found = H.task_request(c, one)
        assert (found["from"], found["text"]) == ("human:ana", "Do it.")
        assert found["id"] != H.task_request(c, other)["id"] and H.task_request(c, "none") is None
        c.execute("UPDATE messages SET deleted_at=? WHERE id=?", (NEW, found["id"]))
        assert H.task_request(c, one) is None
