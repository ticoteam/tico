"""The Library's background pass reads the files waiting for it, not every file, and still takes in each one a live write
leaves; a small upload reaches the bucket in one request; an agent's last limited attempt is found without reading its
others. Work is counted in SQLite's virtual machine steps and in S3 calls. Synthetic rows only."""

import contextlib

import pytest

from backend import file_library, views, visuals
from backend.auth import Identity
from backend.blobs import ASK_FIRST_BYTES, Blobs, location_of, register
from backend.config import Settings
from backend.execution_limits import LAST_LIMIT_SQL
from backend.store import H, Problem
from backend.tests.helpers.api import headers, post, setup_attempt
from backend.tests.helpers.files import publish, turn
from backend.tests.helpers.storage_delivery import S3

BEN = Identity("human:ben", "human")


def steps_of(c, work):
    """(what `work` returns, the virtual machine steps it ran on `c`)."""
    steps = [0]

    def tick():
        steps[0] += 1

    c.set_progress_handler(tick, 1)
    try:
        return work(), steps[0]
    finally:
        c.set_progress_handler(None, 0)


def one_pass(api, monkeypatch):
    """(files one background pass indexed, the steps its reads ran, the write transactions it opened)."""
    store, steps, writes = api.app.state.store, [0], []
    read, transaction = store.read, store.transaction

    def tick():
        steps[0] += 1

    @contextlib.contextmanager
    def counted():
        with read() as c:
            c.set_progress_handler(tick, 1)
            try:
                yield c
            finally:
                c.set_progress_handler(None, 0)

    with monkeypatch.context() as m:
        m.setattr(store, "read", counted)
        m.setattr(store, "transaction", lambda *a, **k: writes.append(1) or transaction(*a, **k))
        done = file_library.backfill(store, api.app.state.blobs)
    return done, steps[0], len(writes)


def drain(api):
    for _ in range(20):
        if not file_library.backfill(api.app.state.store, api.app.state.blobs):
            break
    with api.app.state.store.read() as c:
        for key in (file_library.ADOPT_KEY, file_library.RECONCILE_KEY):
            assert c.execute("SELECT value FROM registry_metadata WHERE key=?", (key,)).fetchone()[0] == "done"


def found(api, q):
    r = api.get("/api/v2/files/search?q=" + q, headers=headers("ben-test"))
    assert r.status_code == 200, r.text
    return {hit["id"] for hit in r.json()["results"]}


def attachment(c, tid, name, digest="0" * 64, size=5):
    item = register(c, BEN, digest, size, name, "text/plain")
    c.execute("INSERT INTO task_assets VALUES(?,?)", (tid, item["id"]))
    return item["id"]


def test_an_older_database_is_read_whole_once_and_then_only_the_files_that_wait(api, monkeypatch):
    store, now = api.app.state.store, H.now()
    tid = post(api, "tasks", {"owner": "ops", "title": "Check the quotes", "body": "See the files"})["id"]
    with store.transaction() as c:
        old = attachment(c, tid, "quote.txt")
        c.executemany(
            "INSERT INTO bot_files(id,bot_id,scope,identity,title,kind,mime,locator,current_version,"
            "first_activity_at,last_activity_at) VALUES(?,'ops','bot',?,?,'document','text/plain','tico_blob',1,?,?)",
            [(f"file-{n}", f"old:{n}", f"Memo {n}", now, now) for n in range(600)],
        )
        # All but the last ten were indexed before.
        c.executemany(
            "INSERT INTO file_text_state(file_id,version,indexed_at) VALUES(?,1,?)",
            [(f"file-{n}", now) for n in range(590)],
        )
    assert file_library.backfill(store, api.app.state.blobs) >= 11
    with store.read() as c:
        assert c.execute("SELECT task_id FROM bot_files WHERE id=?", (old,)).fetchone()[0] == tid
        held = dict(c.execute("SELECT file_id,version FROM file_text_state").fetchall())
    assert all(held[f"file-{n}"] == 1 for n in range(600))

    _, whole, _ = one_pass(api, monkeypatch)  # finds nothing left, and notes it
    drain(api)
    done, idle, writes = one_pass(api, monkeypatch)
    assert (done, writes) == (0, 0)
    assert idle * 10 < whole, (idle, whole)


def test_a_chat_upload_after_the_whole_read_is_found_by_name_at_once_and_by_its_words_after_a_pass(api):
    drain(api)
    sent = api.post(
        "/api/v2/uploads/chat/ops",
        data={"text": "My notes"},
        files={"files": ("harbour.txt", b"Seaway freight terms", "text/plain")},
        headers=headers("ben-test", "w16a-chat-1"),
    )
    assert sent.status_code == 200, sent.text
    [item] = sent.json()["message"]["refs"]["attachments"]
    assert found(api, "harbour") == {item["file_id"]} and found(api, "seaway") == set()
    assert file_library.backfill(api.app.state.store, api.app.state.blobs) == 1
    assert found(api, "seaway") == {item["file_id"]}


def test_a_cleaned_version_after_the_whole_read_is_searched_by_its_own_words(api):
    _, attempt = turn(api)
    made = publish(api, attempt, name="terms.md", text="Harbour logistics")
    assert made.status_code == 200, made.text
    fid = made.json()["file"]["id"]
    drain(api)
    store, blobs = api.app.state.store, api.app.state.blobs
    cleaned = b"Seaway freight"
    digest = blobs.put(cleaned, "text/markdown")
    with store.transaction() as c:
        before = dict(c.execute("SELECT * FROM bot_file_versions WHERE file_id=? AND version=1", (fid,)).fetchone())
        visuals._record_clean_version(c, BEN, api.app.state.files, fid, before, digest, len(cleaned), "text/markdown")
    assert found(api, "harbour") == set(), "the replaced version's words are gone"
    assert file_library.backfill(store, blobs) == 1
    assert found(api, "seaway") == {fid}


def test_an_attachment_made_before_there_is_an_agent_is_taken_in_once_there_is_one(api, monkeypatch):
    drain(api)
    store = api.app.state.store
    tid = post(api, "tasks", {"owner": "human:ben", "title": "Read this", "body": "Attached"}, "ben-test")["id"]
    with monkeypatch.context() as m, store.transaction() as c:
        m.setattr(views, "default_bot", lambda *a, **k: "nobody-yet")
        bid = attachment(c, tid, "quote.txt")
        file_library.adopt_attachments(c, store.settings, task_id=tid)
        assert c.execute("SELECT 1 FROM bot_files WHERE id=?", (bid,)).fetchone() is None
    file_library.backfill(store, api.app.state.blobs)
    with store.read() as c:
        assert c.execute("SELECT task_id FROM bot_files WHERE id=?", (bid,)).fetchone()[0] == tid


@pytest.fixture
def bucket(tmp_path):
    s3 = S3()
    return s3, Blobs(Settings(db_path=tmp_path / "hub.db", blob_bucket="private-test-bucket"), s3)


def test_a_small_new_file_is_sent_without_asking_and_one_already_there_is_checked(bucket):
    s3, storage = bucket
    storage.edge = {"location": location_of(storage.settings)}
    digest = storage.put(b"Quarterly notes")
    assert (len(s3.calls), len(s3.head_calls)) == (1, 0)

    storage._landed.clear()  # a restarted server does not know what it sent
    assert storage.put(b"Quarterly notes") == digest
    assert (len(s3.calls), len(s3.head_calls)) == (2, 1), "refused by S3, then what it holds is checked"

    assert storage.put(b"Quarterly notes") == digest  # known again, so its bytes are not sent a third time
    assert (len(s3.calls), len(s3.head_calls)) == (2, 2)
    assert list(s3.objects.values()) == [b"Quarterly notes"]


def test_a_repeated_small_file_that_cannot_be_checked_is_refused_and_may_be_sent_again(bucket):
    s3, storage = bucket
    digest = storage.put(b"Quarterly notes")
    s3.offline = True  # S3 says it holds the key, then does not answer what it holds
    with pytest.raises(Problem) as refused:
        storage.put(b"Quarterly notes")
    assert (refused.value.code, refused.value.status, refused.value.retryable) == ("blob_storage", 503, True)
    s3.offline = False
    assert storage.put(b"Quarterly notes") == digest


def test_a_large_file_already_there_is_never_sent_again(bucket):
    s3, storage = bucket
    data = b"x" * (ASK_FIRST_BYTES + 1)
    assert storage.put(data) == storage.put(data)
    assert (len(s3.calls), len(s3.head_calls)) == (1, 2)


def test_the_last_limited_attempt_is_found_past_every_other_and_past_a_result_that_is_not_json(api):
    _, _, attempt = setup_attempt(api)
    store = api.app.state.store
    with store.transaction() as c:
        row = dict(c.execute("SELECT * FROM attempts WHERE id=?", (attempt["id"],)).fetchone())
        bot, columns = row["bot_id"], list(row)

        def add(aid, day, result, state="failed"):
            new = {**row, "id": aid, "token_hash": aid, "state": state, "result": result, "finished_at": day}
            c.execute(
                f"INSERT INTO attempts({','.join(columns)}) VALUES({','.join('?' * len(columns))})", list(new.values())
            )

        add("limited-old", "2026-01-01T00:00:00Z", '{"limited":true}')
        add("limited-last", "2026-01-02T00:00:00Z", '{"limited":true,"limit_resets_at":"2026-01-02T05:00:00Z"}')
        add("limited-check", "2026-01-03T00:00:00Z", '{"limited":true,"check":"login"}')
        add("limited-done", "2026-01-04T00:00:00Z", '{"limited":true}', "completed")
        add("not-limited", "2026-01-05T00:00:00Z", '{"limited":false}')
        add("no-result", "2026-01-06T00:00:00Z", None)
        add("not-json", "2026-01-07T00:00:00Z", "killed: out of memory")

        def last():
            return tuple(c.execute(LAST_LIMIT_SQL, (bot,)).fetchone())

        expected = ("limited-last", "2026-01-02T00:00:00Z", "2026-01-02T05:00:00Z")
        first, few = steps_of(c, last)
        for n in range(300):
            add(f"later-{n}", f"2026-02-01T00:{n // 60:02}:{n % 60:02}Z", '{"limited":false}')
        again, many = steps_of(c, last)
        assert first == again == expected
        assert many <= few + 5, (few, many)
