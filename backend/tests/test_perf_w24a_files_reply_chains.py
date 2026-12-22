"""A bot's Files list reads its runs' reply chains together, no task's tags, and decides a run or blob many files share
once, with the answer each reader gets unchanged."""

import json
from collections import Counter
from contextlib import contextmanager

import pytest

from backend import files
from backend import task_privacy as privacy
from backend.auth import Identity
from backend.store import H
from backend.tests.helpers.api import get, restrict
from backend.tests.helpers.task_privacy_reads import traced

ANA = Identity("human:ana", "owner", "ana@acme.example")
BEN = Identity("human:ben", "human", "ben@acme.example")
CARA = Identity("human:cara", "human", "cara@acme.example")
CHAIN = "SELECT id,refs,in_reply_to FROM messages"


@contextmanager
def statements(c):
    """What `c` runs. Setting a trace starts the read cache again, so each test primes and reads inside one."""
    seen = []
    c.set_trace_callback(seen.append)
    try:
        yield seen
    finally:
        c.set_trace_callback(None)


def chain_reads(seen):
    return sum(s.startswith(CHAIN) for s in seen)


def message(c, mid, cid, reply=None, refs=None):
    c.execute(
        "INSERT INTO messages(id,conversation_id,sender_id,recipient_id,kind,body,refs,in_reply_to,created_at) "
        "VALUES(?,?,'human:ben','bot:ops','say','Hello',?,?,?)",
        (mid, cid, json.dumps(refs or {}), reply, H.now()),
    )


def run(c, aid, task, mid):
    c.execute(
        "INSERT INTO jobs(id,message_id,bot_id,state,created_at,attempt_id) VALUES(?,?,'ops','completed',?,?)",
        ("job-" + aid, mid, H.now(), aid),
    )
    c.execute(
        "INSERT INTO attempts(id,job_id,bot_id,runner_id,generation,token_hash,state,lease_until,created_at,trigger,"
        "task_id,exit) VALUES(?,?,'ops','rn',0,?,'completed',?,?,'task',?,'ok')",
        (aid, "job-" + aid, aid, H.now(), H.now(), task),
    )


def file(c, fid, blob, *, attempt=None, task=None, scope="bot", audience=None):
    now = H.now()
    c.execute(
        "INSERT OR IGNORE INTO blobs(id,owner,digest,size,name,content_type,created_at) "
        "VALUES(?,'bot:ops',?,1,'note.html','text/html',?)",
        (blob, blob, now),
    )
    c.execute(
        "INSERT INTO bot_files(id,bot_id,scope,identity,title,kind,mime,locator,current_version,task_id,"
        "first_activity_at,last_activity_at) VALUES(?,'ops',?,?,?,'page','text/html','tico_blob',1,?,?,?)",
        (fid, scope, fid, fid, task, now, now),
    )
    c.execute(
        "INSERT INTO bot_file_versions(file_id,version,blob_id,digest,size,name,mime,attempt_id,actor,created_at) "
        "VALUES(?,1,?,?,1,'note.html','text/html',?,'bot:ops',?)",
        (fid, blob, blob, attempt, now),
    )
    if audience:
        c.execute(
            "INSERT INTO pages(file_id,audience,own_permissions,created_at,updated_at) VALUES(?,?,1,?,?)",
            (fid, json.dumps(audience), now, now),
        )


@pytest.fixture
def store(api):
    """Ops's files: a page only Ben is listed on, and a public and a private task of Ben's, both tagged."""
    store = api.app.state.store
    with store.transaction() as c:
        c.execute(
            "INSERT INTO runners(id,label,owner_id,token_hash,created_at) VALUES('rn','Mac','ana','th',?)", (H.now(),)
        )
        for tid, private in (("open", False), ("private", True)):
            made = H.task_create(c, BEN.actor, tid, "Body", BEN.actor, private=private, lint=False)
            c.execute(
                "INSERT INTO tags(id,key,label,created_at,updated_at) VALUES(?,?,?,?,?)",
                ("tag-" + tid, "tag-" + tid, tid, H.now(), H.now()),
            )
            c.execute("INSERT INTO task_tags(task_id,tag_id) VALUES(?,?)", (made["id"], "tag-" + tid))
        file(c, "listed", "blob-listed", audience={"people": ["ben"]})
    return store


def task_of(c, title):
    return c.execute("SELECT id,conversation_id FROM tasks WHERE title=?", (title,)).fetchone()


def test_cold_runs_reply_chains_are_read_a_level_at_a_time(store):
    runs = [f"run-{n}" for n in range(15)]
    with store.transaction() as c:
        task, cid = task_of(c, "open")
        for n, aid in enumerate(runs):
            message(c, f"top-{n}", cid, refs={"target": {"file": "listed"}} if n == 7 else None)
            message(c, f"mid-{n}", cid, reply=f"top-{n}")
            message(c, f"job-message-{n}", cid, reply=f"mid-{n}")
            run(c, aid, task, f"job-message-{n}")
    few, many = runs[:3], runs[3:]
    with store.read_transaction() as c, statements(c) as seen:
        privacy.prime_attempts(c, few)
        assert chain_reads(seen) == 2
        seen.clear()
        privacy.prime_attempts(c, many)
        assert chain_reads(seen) == 2
        seen.clear()
        for reader, refused in ((BEN, set()), (CARA, {"run-7"})):
            assert {aid for aid in runs if not privacy.attempt_readable(c, reader.actor, aid)} == refused
            assert {aid for aid in runs if not privacy.attempt_pages_readable(c, reader.actor, aid)} == refused
        assert chain_reads(seen) == 0


def test_a_wide_reply_chain_level_is_read_in_chunks(store):
    parents = [f"parent-{n}" for n in range(600)]
    with store.transaction() as c:
        cid = task_of(c, "open")[1]
        message(c, "root", cid)
        for mid in parents:
            message(c, mid, cid, reply="root")
    with store.read_transaction() as c, statements(c) as seen:
        found = privacy.reply_chain_rows(c, [{"in_reply_to": mid} for mid in [*parents, "gone"]])
        assert chain_reads(seen) == 3  # 601 parents in two reads, then the root
    assert found.keys() == {*parents, "root"}
    assert all(found[mid]["in_reply_to"] == "root" for mid in parents)


@pytest.fixture
def shelf(store):
    """Files of three runs: a shared one of the public task, one of the private task and one whose message replies, two
    levels up, to one naming the listed page."""
    with store.transaction() as c:
        (task, cid), (private, private_cid) = task_of(c, "open"), task_of(c, "private")
        message(c, "top", cid, refs={"target": {"file": "listed"}})
        message(c, "mid", cid, reply="top")
        message(c, "asked", cid)
        message(c, "replied", cid, reply="mid")
        message(c, "secret", private_cid)
        run(c, "run-open", task, "asked")
        run(c, "run-page", task, "replied")
        run(c, "run-private", private, "secret")
        for n in range(4):
            file(c, f"open-{n}", "blob-open", attempt="run-open", task=task)
        file(c, "on-private", "blob-on-private", task=private, scope="task:" + private)
        file(c, "from-private", "blob-from-private", attempt="run-private")
        file(c, "from-page", "blob-from-page", attempt="run-page")
    return store


OPEN = {f"open-{n}" for n in range(4)}
READS = {
    "ana-test": {*OPEN, "listed", "from-page"},
    "ben-test": {*OPEN, "listed", "from-page", "on-private", "from-private"},
    "cara-test": OPEN,
}


def test_the_files_list_reads_no_tags_and_decides_a_shared_run_and_blob_once(api, shelf, monkeypatch):
    decided = Counter()
    blob_readable, attempt_readable = privacy.blob_readable, privacy.attempt_readable

    def blob(c, actor, bid, seen=None, memo=None):
        decided[bid] += seen is None
        return blob_readable(c, actor, bid, seen, memo)

    def attempt(c, actor, aid, memo=None):
        decided[aid] += 1
        return attempt_readable(c, actor, aid, memo)

    monkeypatch.setattr(privacy, "blob_readable", blob)
    monkeypatch.setattr(privacy, "attempt_readable", attempt)
    for who, token in ((ANA, "ana-test"), (BEN, "ben-test"), (CARA, "cara-test")):
        decided.clear()
        listed, seen = traced(api, lambda token=token: get(api, "bots/ops/files", token))
        assert {f["id"] for f in listed["files"]} == READS[token]
        assert listed["total"] == len(READS[token])
        assert seen and not [s for s in seen if "task_tags" in s]
        assert decided["blob-open"] == decided["run-open"] == 1, decided
        # Each file decided on its own, nothing primed and nothing kept, says the same.
        alone = set()
        with shelf.read() as c:
            rows = c.execute("SELECT * FROM bot_files WHERE bot_id='ops'").fetchall()
        for row in rows:
            with shelf.read_transaction() as c:
                if files.file_visible(c, api.app.state.auth, who, row, {}):
                    alone.add(row["id"])
        assert alone == READS[token]


def test_a_task_primed_for_visibility_still_reads_its_tags_when_asked(shelf):
    with shelf.read_transaction() as c:
        files.prime_visible(c, c.execute("SELECT * FROM bot_files WHERE bot_id='ops'").fetchall())
        assert [t["key"] for t in H.task(c, task_of(c, "private")[0])["tags"]] == ["tag-private"]


def test_one_cache_keeps_readers_apart_and_ends_at_a_write(api, shelf):
    auth = api.app.state.auth
    signed_in = Identity(ANA.actor, "owner", ANA.email, direct_human=True)
    support = Identity(CARA.actor, "human", CARA.email, support="app")
    with shelf.transaction() as c:
        restrict(c, "ops", see={"everyone": True}, read={"people": ["ben"]}, write={"people": ["ben"]})
    with shelf.transaction() as c:
        rows = {r["id"]: r for r in c.execute("SELECT * FROM bot_files WHERE bot_id='ops'")}
        shared = {}

        def reads(who, fid, cache):
            return files.file_visible(c, auth, who, rows[fid], cache)

        # The owner in a browser session reads what the same person's other credentials do not.
        for who, fid, expected in (
            (ANA, "from-private", False),
            (signed_in, "from-private", True),
            (CARA, "open-0", False),
            (support, "open-0", True),
        ):
            assert reads(who, fid, shared) is reads(who, fid, {}) is expected, (who, fid)
        c.execute("UPDATE tasks SET private=1 WHERE title='open'")
        assert reads(support, "open-0", shared) is reads(support, "open-0", {}) is False
