"""Regression checks for serialized Pool updates and the two cold Inbox reads."""

import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import pytest

from backend import gmail_live, google_connect, google_tokens, inbox, inbox_marks, needs_share, runner_versions, views
from backend import task_calls
from backend import task_engine as E
from backend.auth import Identity
from backend.blobs import Blobs
from backend.modules.channels.mail import inbox_mail as mail
from backend.store import H
from backend.tests.helpers import engine as X, statement_scope
from backend.tests.helpers.api import post, put
from backend.tests.helpers.google_workspace import personal
from backend.tests.helpers.page_requirement import _page
from backend.tests.helpers.pools import add, pool

BOX = "ben@acme.example"
BEN = Identity("human:ben", "human", BOX)


def test_only_a_new_pool_grant_wakes_the_runner(api, monkeypatch):
    monkeypatch.setenv("TICO_VERSION", "0.6.617")
    pid = pool(api)
    first, second = add(api, pid), add(api, pid)

    def beat(machine, version="0.6.617"):
        post(
            api,
            "runners/heartbeat",
            {
                "version": "test",
                "platform": "test",
                "release": version,
                "kind": "docker",
                "readiness": {},
                "update": {"state": "idle", "target": "0.6.618"},
            },
            token=machine["token"],
        )

    beat(first)
    beat(second)
    store = api.app.state.store
    with store.read() as c:
        start = c.execute("SELECT coalesce(max(seq),0) FROM changes").fetchone()[0]

    def wakes():
        with store.read() as c:
            return [
                r[0]
                for r in c.execute(
                    "SELECT subject_id FROM changes WHERE topic='runner' AND kind='assignments' AND seq>? ORDER BY seq",
                    (start,),
                )
            ]

    monkeypatch.setenv("TICO_VERSION", "0.6.618")
    beat(first)
    beat(first)
    beat(second)
    with store.read() as c:
        assert runner_versions.desired_for(c, first["runner_id"], "docker")["version"] == "0.6.618"
        assert runner_versions.desired_for(c, second["runner_id"], "docker")["version"] == "0.6.617"
    assert wakes() == [first["runner_id"]]
    beat(first, "0.6.618")
    beat(second)
    beat(second)
    assert wakes() == [first["runner_id"], second["runner_id"]]


def _releases(api, count):
    store = api.app.state.store
    store.blobs = store.blobs or Blobs(store.settings)
    stages = (
        {"name": "QA", "owner": "bot:writer", "requirements": [{"kind": "page", "line": "QA", "who_oks": "none"}]},
        {
            "name": "Release",
            "owner": "bot:writer",
            "requirements": [{"kind": "ok", "line": "OK release", "person": BEN.actor, "who_oks": "people_only"}],
        },
    )
    with store.transaction() as c:
        X.bot(c, "writer")
        pipeline = X.pipeline(c, "rel", "Releases", stages, manager=X.ANA)
        for n in range(count):
            row = X.new_task(c, X.ANA, f"Release {n}", "rel", assignee="bot:writer")
            fid, version = _page(c, store, f"<h1>QA {n}</h1>")
            c.execute("UPDATE bot_files SET scope=?,task_id=? WHERE id=?", ("task:" + row["id"], row["id"], fid))
            c.execute(
                "INSERT INTO requirement_pages(id, visit_id, requirement_id, file_id, version, item_versions, "
                "attached_by_id, created_at) VALUES(?,?,?,?,?,'{}','bot:writer',?)",
                (H.new_id(), row["visit"]["id"], pipeline["requirements"]["QA"][0], fid, version, H.now()),
            )
            E.move(c, row["id"], "rel-release", X.ANA, "QA done")


def _read(api, count_only, snoozed="keep", *, cold=True):
    if cold:
        needs_share.clear()
    sql = []
    with api.app.state.store.read_transaction() as c, statement_scope.measuring(sql):
        c.set_trace_callback(statement_scope.recorder(sql))
        try:
            rows = views.needs_shown(c, api.app.state.auth, BEN, count_only=count_only, snoozed=snoozed)
        finally:
            c.set_trace_callback(None)
    return rows, sql


def test_cold_count_and_full_sql(api):
    _releases(api, 16)
    slim, count_sql = _read(api, True)
    full, full_sql = _read(api, False)
    earlier = [s for s in full_sql if "v.entered_at DESC" in s and "p.created_at DESC" in s]
    assert len(full) == 16 and all(row["ask"]["earlier"] for row in full)
    assert [row["id"] for row in slim] == [row["id"] for row in full]
    assert all(row["task"] == {"pipeline_id": "rel"} and "ask" not in row for row in slim)
    assert len(earlier) == 1 and "json_each" in earlier[0]
    assert len(count_sql) < len(full_sql)
    assert not any("SELECT * FROM tasks WHERE id=" in s for s in full_sql)


def test_handoff_views_reuse_full_task_rows(api):
    _releases(api, 3)
    sql = []
    with api.app.state.store.read_transaction() as c, statement_scope.measuring(sql):
        ids = [r[0] for r in c.execute("SELECT id FROM tasks WHERE pipeline_id='rel'")]
        assert len(ids) == 3
        # Installing a trace clears the pooled connection's read cache, so trace before priming.
        c.set_trace_callback(statement_scope.recorder(sql))
        try:
            task_calls.prime_views(c, ids, BEN.actor)
            for tid in ids:
                assert H.task_view(c, tid, BEN.actor, api.app.state.auth.task_sql(c, BEN))
        finally:
            c.set_trace_callback(None)
    assert not any("SELECT * FROM tasks WHERE id=" in s for s in sql)
    assert sum("SELECT * FROM tasks WHERE id IN (" in s for s in sql) == 1


def test_slim_never_displaces_a_full_list_and_filters_like_it(api, monkeypatch):
    _releases(api, 3)
    original, _ = _read(api, False)
    held, hidden, active = original
    put(
        api,
        "inbox/marks",
        {
            "item_ref": inbox_marks.ref_of(held["id"]),
            "state": "snoozed",
            "until": H.shift(H.now(), seconds=3600),
            "expected_version": held["item_version"],
        },
        token="ben-test",
    )
    auth = api.app.state.auth
    real = auth.task_sql
    monkeypatch.setattr(auth, "task_sql", lambda c, who: f"({real(c, who)}) AND tasks.id<>'{hidden['task_id']}'")
    since = H.now()

    def extra(kind):
        return {"kind": kind, "id": kind + ":one", "since": since, "line": kind}

    monkeypatch.setattr(views, "request_items", lambda *_: [extra("access")])
    monkeypatch.setattr(views, "notice_items", lambda *_: [extra("notice")])
    monkeypatch.setattr(views, "tico_items", lambda *_: [{**extra("tico_ok"), "tico_ok": {"id": "one"}}])
    extra_ids = {"access:one", "tico_ok:one", "notice:one"}
    for mode, expected in (
        ("only", {held["id"]}),
        ("hide", {active["id"], *extra_ids}),
        ("keep", {held["id"], active["id"], *extra_ids}),
    ):
        slim, _ = _read(api, True, mode)
        full, _ = _read(api, False, mode, cold=False)
        before = needs_share.builds
        warm, _ = _read(api, True, mode, cold=False)
        assert needs_share.builds == before
        assert {row["id"] for row in full} == expected
        assert all(row.get("ask") for row in full if row["kind"] == "ask")
        for other in (slim, warm):
            assert [(r["id"], r.get("snoozed_until")) for r in other] == [
                (r["id"], r.get("snoozed_until")) for r in full
            ]
            assert views.flow_count(other) == views.flow_count(full)


def test_approval_in_a_comment_leaves_both_lists(api):
    store = api.app.state.store
    stages = (
        {
            "name": "Review",
            "owner": "bot:builder",
            "requirements": [{"kind": "owner_done"}, {"kind": "ok", "who_oks": "people_only", "person": BEN.actor}],
        },
    )
    with store.transaction() as c:
        X.bot(c, "builder")
        X.pipeline(c, "flow", "Flow", stages, manager=X.ANA)
        row = X.new_task(c, X.ANA, "Review", "flow", assignee="bot:builder")
        X.say_done(c, row)
        E.changed(c, row["id"], "bot:builder")
        assert c.execute("SELECT 1 FROM approval_asks WHERE task_id=?", (row["id"],)).fetchone()
    for expected in ([], [row["id"]]):
        for count in (True, False):
            assert [r["task_id"] for r in _read(api, count)[0]] == expected
        if not expected:
            with store.transaction() as c:
                c.execute("DELETE FROM approval_asks WHERE task_id=?", (row["id"],))


@pytest.fixture
def mailbox(api, monkeypatch):
    store = api.app.state.store
    mail.clear()
    google_tokens.forget()
    monkeypatch.setattr(store.settings, "google_oauth_client_id", "client")
    monkeypatch.setattr(store.settings, "google_oauth_client_secret", "test-secret")
    personal(api, "ben", BOX)
    with store.transaction() as c:
        c.execute(
            "INSERT INTO mailboxes(id,address,person_id,kind,status,created_by,created_at,updated_at) "
            "VALUES('box-ben',?,'ben','personal','active',?,?,?)",
            (BOX, BEN.actor, H.now(), H.now()),
        )
    yield store
    assert inbox.mail_idle()
    mail.clear()
    google_tokens.forget()


def test_oauth_exchange_and_gmail_borrow_no_connection(mailbox, monkeypatch):
    borrowed, calls = [], []
    read = mailbox.read

    @contextmanager
    def tracked():
        with read() as c:
            borrowed.append(c)
            try:
                yield c
            finally:
                borrowed.remove(c)

    def exchange(client, fields):
        calls.append(("refresh", len(borrowed)))
        return {"access_token": "temporary"}

    def unread(c, address, limit, token):
        calls.append((token, len(borrowed)))
        return []

    monkeypatch.setattr(mailbox, "read", tracked)
    monkeypatch.setattr(google_connect, "google_token", exchange)
    monkeypatch.setattr(gmail_live, "inbox_unread", unread)
    for refresh in (False, True):
        assert inbox._prefetch_mail(mailbox, BEN, BEN.actor, refresh=refresh)[1] == {BOX: ("ok", [])}
    assert calls == [("refresh", 0), ("temporary", 0), ("temporary", 0)]


def test_invalidated_mail_serves_recent_snapshot_while_one_refresh_runs(mailbox, monkeypatch):
    preparing, proceed = threading.Event(), threading.Event()
    started, release = threading.Event(), threading.Event()
    reads = []
    reread = inbox._reread_mail

    def delayed(*args):
        preparing.set()
        assert proceed.wait(5)
        reread(*args)

    def unread(c, address, limit, token):
        reads.append(address)
        started.set()
        assert release.wait(5)
        return []

    monkeypatch.setattr(inbox, "_reread_mail", delayed)
    monkeypatch.setattr(gmail_live, "_token", lambda *_: "temporary")
    monkeypatch.setattr(gmail_live, "inbox_unread", unread)
    old = mail.group("box-ben", BOX, [{"id": "m1", "thread_id": "t1"}])
    with mail._LOCK:
        mail._CACHE[BOX] = (mail.time.monotonic(), old)
    mail.invalidate(BOX)
    try:
        assert inbox._prefetch_mail(mailbox, BEN, BEN.actor)[1] == {BOX: ("ok", old)}
        assert preparing.wait(2)
        assert inbox._prefetch_mail(mailbox, BEN, BEN.actor)[1] == {BOX: ("ok", old)}
        assert not reads
        proceed.set()
        assert started.wait(2)
        assert inbox._prefetch_mail(mailbox, BEN, BEN.actor)[1] == {BOX: ("ok", old)}
    finally:
        proceed.set()
        release.set()
    assert inbox.mail_idle()
    assert inbox._prefetch_mail(mailbox, BEN, BEN.actor)[1] == {BOX: ("ok", [])}
    assert reads == [BOX]
    for age, drop, refresh in ((301, False, False), (0, True, False), (0, False, True)):
        with mail._LOCK:
            mail._CACHE[BOX] = (mail.time.monotonic() - age, old)
        mail.invalidate(BOX, drop_stale=drop)
        assert inbox._prefetch_mail(mailbox, BEN, BEN.actor, refresh=refresh)[1] == {BOX: ("ok", [])}
    assert len(reads) == 4


def test_mail_reread_joins_inflight_and_refreshes_other_mailbox(mailbox, monkeypatch):
    shared = "help@acme.example"
    boxes = [("box-ben", BOX, "personal", True), ("help", shared, "shared", False)]
    monkeypatch.setattr(inbox, "sources_of", lambda *_: {"email:help": "all"})
    monkeypatch.setattr(mail, "_readable_boxes", lambda *_: boxes)
    monkeypatch.setattr(mail.gmail_watch, "watched", lambda *_: True)
    monkeypatch.setattr(gmail_live, "_token", lambda *_: "temporary")
    started, release, other = threading.Event(), threading.Event(), threading.Event()
    reads = []

    def unread(c, address, limit, token):
        reads.append(address)
        if address == BOX:
            started.set()
        else:
            other.set()
        assert release.wait(5)
        return []

    monkeypatch.setattr(gmail_live, "inbox_unread", unread)
    shown = {}
    for mid, address, _, _ in boxes:
        old = mail.group(mid, address, [{"id": "m1", "thread_id": "t1"}])
        shown[address] = ("ok", old)
        with mail._LOCK:
            mail._CACHE[address] = (mail.time.monotonic(), old)
        mail.invalidate(address)

    # The reread must join the first fetch and start the second before the first can finish.
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(mail._fetch_singleflight, "box-ben", BOX, mail._GEN[BOX], "temporary")
        try:
            assert started.wait(2)
            assert inbox._prefetch_mail(mailbox, BEN, BEN.actor)[1] == shown
            assert other.wait(2)
        finally:
            release.set()
        assert first.result() == []
    assert inbox.mail_idle()
    assert reads == [BOX, shared]
    with mailbox.read() as c:
        assert c.execute("SELECT 1 FROM changes WHERE kind='inbox_ranked' AND subject_id=?", (BEN.actor,)).fetchone()
