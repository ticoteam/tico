"""Regression tests for Pass 2 Wave 2:
1. Off-transaction Gmail mail prefetch (`prepare` -> `fetch` -> `finish`), `(address, gen)` single-flight coalescing,
   mid-flight invalidation drop, error propagation & `_INFLIGHT` cleanup, and single prefetch across `/inbox/count`.
2. Task detail duplicate `TR.CHILD_IDS` elimination, `PRAGMA table_info(tasks)` per-pool-file caching on
   `/api/v2/tasks?brief=true`, and batched `stage_name`/`pipeline_name` on full Inbox Tasks-lane items only.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from concurrent.futures import Future
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from backend import channel_hooks, gmail_live, gmail_watch, hubdb_reads, inbox
from backend.auth import Identity
from backend.modules.channels.mail import inbox_mail as M
from backend.store import H, Problem
from backend.tests.helpers.api import get, post

# Mail a moment old: older than inbox_rank.MAIL_QUIET_DAYS would go to Hidden by itself.
RECENT_MS = str(int(time.time() * 1000) - 3_600_000)

ANA = "human:ana"
BEN = "human:ben"


@pytest.fixture(autouse=True)
def fresh_inbox_mail_cache():
    M.clear()
    inbox._COUNT_CACHE.clear()
    yield
    M.clear()
    inbox._COUNT_CACHE.clear()


def _insert_mailbox(api, address="ben@acme.example", person="ben", kind="personal", mid="box-ben"):
    now = H.now()
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO mailboxes(id, address, person_id, kind, status, created_by, created_at, updated_at) "
            "VALUES (?,?,?,?,'active',?,?,?)",
            (mid, address, person if kind == "personal" else None, kind, BEN, now, now),
        )


def _sample_messages(mid="m1", tid="t1", subject="Launch brief"):
    return [
        {
            "id": mid,
            "thread_id": tid,
            "from": "Ana <ana@acme.example>",
            "subject": subject,
            "date": "Mon, 1 Dec 2026 10:00:00 +0000",
            "list_id": "",
            "label_ids": ["INBOX", "UNREAD", "Label_9"],
            "internal_date": RECENT_MS,
        }
    ]


def test_gmail_fetch_holds_no_sqlite_connection_or_transaction(api, monkeypatch):
    """Neither `gmail_live.inbox_unread` nor `gmail_live.labels` runs while a SQLite connection or read transaction
    is checked out on `/api/v2/inbox` or `/api/v2/inbox/count`."""
    _insert_mailbox(api)
    store = api.app.state.store
    active_conns = {"count": 0}
    real_read = store.read
    real_read_tx = store.read_transaction

    @contextmanager
    def tracked_read():
        active_conns["count"] += 1
        try:
            with real_read() as c:
                yield c
        finally:
            active_conns["count"] -= 1

    @contextmanager
    def tracked_read_tx():
        active_conns["count"] += 1
        try:
            with real_read_tx() as c:
                yield c
        finally:
            active_conns["count"] -= 1

    monkeypatch.setattr(store, "read", tracked_read)
    monkeypatch.setattr(store, "read_transaction", tracked_read_tx)
    monkeypatch.setattr(gmail_watch, "watched", lambda c, addr: True)
    monkeypatch.setattr(gmail_live, "_token", lambda c, addr, **k: f"tok:{addr}")

    seen = []

    def fake_unread(c, addr, limit=50, token=None):
        seen.append(("unread", c, token, active_conns["count"]))
        return _sample_messages()

    def fake_labels(c, addr, token=None):
        seen.append(("labels", c, token, active_conns["count"]))
        return [{"id": "Label_9", "name": "hub/needs-owner", "type": "user"}]

    monkeypatch.setattr(gmail_live, "inbox_unread", fake_unread)
    monkeypatch.setattr(gmail_live, "labels", fake_labels)

    res = get(api, "inbox?lane=mail", token="ben-test")
    assert res["mail_status"] == "ok"
    assert len(res["items"]) == 1 and res["items"][0]["needs_owner"] is True
    assert seen == [
        ("unread", None, "tok:ben@acme.example", 0),
        ("labels", None, "tok:ben@acme.example", 0),
    ]

    # Cold `/api/v2/inbox/count` also fetches off-connection and only once (shared between cache key and build).
    M.clear()
    inbox._COUNT_CACHE.clear()
    seen.clear()
    cnt = get(api, "inbox/count", token="ben-test")
    assert cnt["mail_status"] == "ok"
    assert cnt["lanes"]["mail"] == 1
    assert seen == [
        ("unread", None, "tok:ben@acme.example", 0),
        ("labels", None, "tok:ben@acme.example", 0),
    ]


def test_inbox_count_does_not_double_fetch_gmail_or_call_lane_inside_snapshot(api, monkeypatch):
    """`/api/v2/inbox/count` prefetches mail once and passes it into both `_count_cache_key` and `build()`."""
    _insert_mailbox(api)
    monkeypatch.setattr(gmail_watch, "watched", lambda c, addr: True)
    monkeypatch.setattr(gmail_live, "_token", lambda c, addr, **k: "tok")
    unread_calls = []
    monkeypatch.setattr(
        gmail_live,
        "inbox_unread",
        lambda c, addr, limit=50, token=None: (unread_calls.append(addr), _sample_messages())[1],
    )
    monkeypatch.setattr(gmail_live, "labels", lambda c, addr, token=None: [])
    monkeypatch.setattr(
        type(channel_hooks.mail()),
        "inbox_mail",
        lambda *a, **k: pytest.fail("inbox_mail() must not be called inside read_transaction when prefetched"),
    )

    cnt = get(api, "inbox/count", token="ben-test")
    assert cnt["mail_status"] == "ok"
    assert cnt["lanes"]["mail"] == 1
    assert unread_calls == ["ben@acme.example"]


def test_singleflight_coalesces_concurrent_reads_and_handles_invalidate_and_errors(api, monkeypatch):
    """Concurrent cold fetches for `(address, gen)` coalesce onto one Gmail call; a mid-flight `invalidate()` drops
    the stale result and starts a separate generation for new callers; exceptions propagate to all waiters and clean
    `_INFLIGHT`."""
    _insert_mailbox(api)
    monkeypatch.setattr(gmail_watch, "watched", lambda c, addr: True)
    monkeypatch.setattr(gmail_live, "_token", lambda c, addr, **k: "tok")

    who = SimpleNamespace(actor=BEN, role="human")

    # 1. Coalescing: 4 concurrent callers trigger only 1 `inbox_unread` + 1 `labels`.
    entered = threading.Event()
    release = threading.Event()
    waiters_ready = threading.Event()
    waiter_count = {"n": 0}
    waiter_lock = threading.Lock()
    calls = {"unread": 0, "labels": 0}

    class TrackedFuture(Future):
        def result(self, timeout=None):
            with waiter_lock:
                waiter_count["n"] += 1
                if waiter_count["n"] == 3:
                    waiters_ready.set()
            return super().result(timeout=timeout)

    monkeypatch.setattr(M, "Future", TrackedFuture)

    def slow_unread(c, addr, limit=50, token=None):
        assert c is None and token == "tok"
        calls["unread"] += 1
        entered.set()
        assert release.wait(timeout=5)
        return _sample_messages()

    def slow_labels(c, addr, token=None):
        assert c is None and token == "tok"
        calls["labels"] += 1
        return []

    monkeypatch.setattr(gmail_live, "inbox_unread", slow_unread)
    monkeypatch.setattr(gmail_live, "labels", slow_labels)

    with api.app.state.store.read() as c:
        plans = [M.prepare(c, who) for _ in range(4)]

    results: list[dict | None] = [None] * 4
    t_leader = threading.Thread(target=lambda: results.__setitem__(0, M.fetch(plans[0])))
    t_leader.start()
    assert entered.wait(timeout=5)
    t_waiters = [threading.Thread(target=lambda i=i: results.__setitem__(i, M.fetch(plans[i]))) for i in range(1, 4)]
    for t in t_waiters:
        t.start()
    assert waiters_ready.wait(timeout=5)
    release.set()
    for t in [t_leader, *t_waiters]:
        t.join(timeout=5)
        assert not t.is_alive()

    monkeypatch.setattr(M, "Future", Future)
    assert calls == {"unread": 1, "labels": 1}
    assert M._INFLIGHT == {}
    assert all(
        r is not None and r["ben@acme.example"][0] == "ok" and len(r["ben@acme.example"][1]) == 1 for r in results
    )

    # 2. Mid-flight `invalidate()`: stale gen=0 does NOT populate `_CACHE`, and post-invalidate caller uses gen=1.
    M.clear()
    gen0_entered = threading.Event()
    gen0_release = threading.Event()
    fetch_seq = []

    def gen_unread(c, addr, limit=50, token=None):
        idx = len(fetch_seq)
        fetch_seq.append(idx)
        if idx == 0:
            gen0_entered.set()
            assert gen0_release.wait(timeout=5)
            return _sample_messages(mid="m-stale", tid="t-stale", subject="Stale")
        return _sample_messages(mid="m-fresh", tid="t-fresh", subject="Fresh")

    monkeypatch.setattr(gmail_live, "inbox_unread", gen_unread)
    monkeypatch.setattr(gmail_live, "labels", lambda c, addr, token=None: [])

    with api.app.state.store.read() as c:
        plan0 = M.prepare(c, who)
    out0: dict = {}
    t0 = threading.Thread(target=lambda: out0.update(M.fetch(plan0)))
    t0.start()
    assert gen0_entered.wait(timeout=5)

    # Invalidate mid-flight and run a second caller while gen=0 is still blocked.
    M.invalidate("ben@acme.example")
    with api.app.state.store.read() as c:
        plan1 = M.prepare(c, who)
    out1 = M.fetch(plan1)
    assert out1["ben@acme.example"][0] == "ok"
    assert out1["ben@acme.example"][1][0]["item_version"] == "m-fresh"

    gen0_release.set()
    t0.join(timeout=5)
    assert not t0.is_alive()
    assert len(fetch_seq) == 2
    assert M._INFLIGHT == {}
    # `_CACHE` must still hold gen=1 ("m-fresh"), never overwritten by the late gen=0 ("m-stale").
    assert M._CACHE["ben@acme.example"][1][0]["item_version"] == "m-fresh"

    # Also check invalidate when no gen=1 ran: `_CACHE` stays empty.
    M.clear()
    gen0_entered.clear()
    gen0_release.clear()
    fetch_seq.clear()
    with api.app.state.store.read() as c:
        plan_drop = M.prepare(c, who)
    t_drop = threading.Thread(target=lambda: M.fetch(plan_drop))
    t_drop.start()
    assert gen0_entered.wait(timeout=5)
    M.invalidate("ben@acme.example")
    gen0_release.set()
    t_drop.join(timeout=5)
    assert "ben@acme.example" not in M._CACHE
    assert M._INFLIGHT == {}

    # 3. Error propagation to all waiters & `_INFLIGHT` cleanup.
    M.clear()
    err_entered = threading.Event()
    err_release = threading.Event()
    err_waiters_ready = threading.Event()
    err_waiters = {"n": 0}
    err_lock = threading.Lock()

    class ErrFuture(Future):
        def result(self, timeout=None):
            with err_lock:
                err_waiters["n"] += 1
                if err_waiters["n"] == 2:
                    err_waiters_ready.set()
            return super().result(timeout=timeout)

    monkeypatch.setattr(M, "Future", ErrFuture)

    def failing_unread(c, addr, limit=50, token=None):
        err_entered.set()
        assert err_release.wait(timeout=5)
        raise Problem("gmail_refused", "refused", 403)

    monkeypatch.setattr(gmail_live, "inbox_unread", failing_unread)

    errs: list[BaseException | None] = [None] * 3

    def run_direct(idx):
        try:
            M._fetch_singleflight("box-ben", "ben@acme.example", 0, "tok")
        except BaseException as exc:
            errs[idx] = exc

    t0 = threading.Thread(target=run_direct, args=(0,))
    t0.start()
    assert err_entered.wait(timeout=5)
    waiters = [threading.Thread(target=run_direct, args=(i,)) for i in (1, 2)]
    for t in waiters:
        t.start()
    assert err_waiters_ready.wait(timeout=5)
    err_release.set()
    for t in [t0, *waiters]:
        t.join(timeout=5)
        assert not t.is_alive()

    monkeypatch.setattr(M, "Future", Future)
    assert all(isinstance(e, Problem) and e.code == "gmail_refused" for e in errs)
    assert M._INFLIGHT == {}


def test_task_detail_eliminates_duplicate_child_ids_query(api, monkeypatch):
    """`GET /api/v2/tasks/{tid}?view=detail` reuses `child_rows` for `parts` instead of re-querying `TR.CHILD_IDS`."""
    with api.app.state.store.transaction() as c:
        parent = H.task_create(c, ANA, "Parent release", "Coordinate parts.", ANA, lint=False)
        pid = parent["id"]
        child_ids = [
            H.task_create(c, ANA, f"Subtask {i}", "Work item.", ANA, parent_id=pid, lint=False)["id"] for i in range(3)
        ]
    post(api, f"tasks/{child_ids[0]}/done", {"note": "Finished."}, token="ana-test")
    post(api, f"tasks/{child_ids[1]}/move", {"to": "closed", "why": "Merged elsewhere"}, token="ana-test")

    sqls: list[str] = []
    store = api.app.state.store
    real_read_tx = store.read_transaction

    @contextmanager
    def traced_read_tx():
        with real_read_tx() as c:
            c.set_trace_callback(sqls.append)
            try:
                yield c
            finally:
                c.set_trace_callback(None)

    monkeypatch.setattr(store, "read_transaction", traced_read_tx)
    body = get(api, f"tasks/{pid}?view=detail", token="ana-test")
    assert body["task"]["parts"] == {"total": 3, "done": 2}
    assert len(body["children"]) == 3
    dup_parts = [s for s in sqls if "SUM(status IN ('done','closed'))" in s]
    assert dup_parts == [], f"expected no duplicate parts count SQL, saw: {dup_parts}"


def test_task_list_brief_caches_pragma_table_info_tasks(api, monkeypatch):
    """`PRAGMA table_info(tasks)` is cached per pool_file so `GET /api/v2/tasks?brief=true` runs 0 repeats."""
    with api.app.state.store.transaction() as c:
        H.task_create(c, ANA, "Brief list item", "Body.", ANA, lint=False)
    # Warm the per-pool-file cache.
    first = get(api, "tasks?brief=true", token="ana-test")
    assert first["tasks"]

    sqls: list[str] = []
    store = api.app.state.store
    real_read_tx = store.read_transaction
    real_read = store.read

    @contextmanager
    def traced(orig):
        with orig() as c:
            c.set_trace_callback(sqls.append)
            try:
                yield c
            finally:
                c.set_trace_callback(None)

    monkeypatch.setattr(store, "read_transaction", lambda: traced(real_read_tx))
    monkeypatch.setattr(store, "read", lambda: traced(real_read))

    get(api, "tasks?brief=true", token="ana-test")
    get(api, "tasks", token="ana-test")
    pragmas = [s for s in sqls if "table_info(tasks)" in s.lower()]
    assert pragmas == [], f"expected 0 repeated PRAGMA table_info(tasks), saw: {pragmas}"

    # Non-pooled sqlite3.Connection falls back cleanly without touching any class cache.
    bare = sqlite3.connect(":memory:")
    bare.execute("CREATE TABLE tasks(id TEXT, body TEXT, title TEXT)")
    assert hubdb_reads._task_columns(bare, ("body",)) == '"id","title"'
    bare.close()


def test_inbox_tasks_lane_attaches_stage_and_pipeline_names_on_full_only(api):
    """Full Inbox Tasks-lane items include batched `stage_name`/`pipeline_name` (never request body); `count_only`
    omits them and skips the name lookups."""
    with api.app.state.store.transaction() as c:
        task = H.task_create(
            c,
            ANA,
            "Approve Q4 roadmap",
            "SECRET_REQUEST_BODY_SHOULD_NOT_APPEAR_IN_INBOX",
            ANA,
            lint=False,
        )
        H.task_ask(
            c,
            ANA,
            task["id"],
            BEN,
            "Sign off on the Q4 roadmap",
            kind="ok",
            seen_version=H.task(c, task["id"])["version"],
        )
        trow = H.task(c, task["id"])
        stage_row = c.execute("SELECT name FROM stages WHERE id=?", (trow["stage_id"],)).fetchone()
        pipe_row = c.execute("SELECT name FROM pipelines WHERE id=?", (trow["pipeline_id"],)).fetchone()
    assert stage_row is not None and pipe_row is not None

    shown = get(api, "inbox?lane=tasks", token="ben-test")
    matching = [i for i in shown["items"] if i.get("task_id") == task["id"]]
    assert len(matching) == 1
    item = matching[0]
    assert item["stage_name"] == stage_row["name"]
    assert item["pipeline_name"] == pipe_row["name"]
    assert "SECRET_REQUEST_BODY_SHOULD_NOT_APPEAR_IN_INBOX" not in str(item)
    assert "request" not in item

    # `count_only=True` omits `stage_name` / `pipeline_name` and runs no stages/pipelines name lookup.
    who = Identity(BEN, "human", "ben@acme.example")
    sqls: list[str] = []
    with api.app.state.store.read_transaction() as c:
        c.set_trace_callback(sqls.append)
        try:
            count_items = inbox.tasks_lane(c, api.app.state.auth, who, count_only=True)
        finally:
            c.set_trace_callback(None)
    count_match = [i for i in count_items if i.get("task_id") == task["id"]]
    assert len(count_match) == 1
    assert "stage_name" not in count_match[0]
    assert "pipeline_name" not in count_match[0]
    assert not any("SELECT id, name FROM stages" in s or "SELECT id, name FROM pipelines" in s for s in sqls)
