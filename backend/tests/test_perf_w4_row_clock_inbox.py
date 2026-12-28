"""Perf wave 4 regressions: row_clock/roster_clock snapshot memoization, inbox/catch-up room priming,
provenance_clock peek reuse, groups._archived roster reuse, and concurrent cold mailbox fetches.
"""

import contextlib
import re
import threading

from backend import files
from backend import groups
from backend import hubdb as H
from backend import inbox
from backend import inbox_threads
from backend import needs_share
from backend import row_clock
from backend import threads
from backend.modules.channels.mail import inbox_mail
from backend.tests.helpers.api import get


def _trace_reads(store, monkeypatch):
    seen: list[str] = []

    def wrap(orig):
        @contextlib.contextmanager
        def inner(*args, **kwargs):
            with orig(*args, **kwargs) as c:
                c.set_trace_callback(seen.append)
                try:
                    yield c
                finally:
                    c.set_trace_callback(None)

        return inner

    monkeypatch.setattr(store, "read", wrap(store.read))
    monkeypatch.setattr(store, "read_transaction", wrap(store.read_transaction))
    return seen


def test_row_clock_memoizes_in_open_read_snapshot_across_concurrent_writes(api):
    """When a concurrent write advances a row_clock counter while a read snapshot is open, repeated reads in that
    snapshot must build at most once instead of rescanning the full table on every call."""
    store = api.app.state.store
    builds = 0
    orig_build = files._build_page_identities

    def counted_build(c):
        nonlocal builds
        builds += 1
        return orig_build(c)

    # Open read snapshot c1 at clock N (before the write).
    with store.read_transaction() as c1:
        # Force c1's MVCC snapshot to start before the concurrent write commits.
        c1.execute("SELECT value FROM row_clock WHERE name='page_identities'").fetchone()

        # Concurrent writer bumps page_identities to N+1 and warms global row_cache at N+1.
        with store.transaction() as cw:
            cw.execute("UPDATE row_clock SET value=value+1 WHERE name='page_identities'")
        with store.read_transaction() as c2:
            row_clock.page_identities(c2, orig_build)

        # c1 is still at clock N while global cache.values['page_identities'] is at N+1.
        # Repeated calls inside c1 must build only once, not 15 times.
        builds = 0
        first = row_clock.page_identities(c1, counted_build)
        for _ in range(14):
            again = row_clock.page_identities(c1, counted_build)
            assert again is first
        assert builds == 1, f"expected 1 snapshot build behind a newer clock, got {builds}"

        # And c1 must NOT overwrite the newer clock N+1 entry in global row_cache.
        with store.read_transaction() as c3:
            builds_after = 0

            def fail_if_rebuilt(c):
                nonlocal builds_after
                builds_after += 1
                return orig_build(c)

            row_clock.page_identities(c3, fail_if_rebuilt)
            assert builds_after == 0, "older snapshot must not evict newer global row_clock entry"


def test_roster_clock_shared_memoizes_in_open_read_snapshot_and_never_regresses_clock(api):
    """An open read snapshot behind a newer roster_clock builds H.bot_roster at most once and never replaces the
    newer global roster_rows entry with its older clock."""
    store = api.app.state.store
    with store.read_transaction() as c1:
        c1.execute("SELECT value FROM roster_clock WHERE id=1").fetchone()

        with store.transaction() as cw:
            cw.execute("UPDATE roster_clock SET value=value+1 WHERE id=1")
        with store.read_transaction() as c2:
            H.bot_roster(c2)

        queries: list[str] = []
        c1.set_trace_callback(queries.append)
        try:
            first = H.bot_roster(c1)
            for _ in range(9):
                assert H.bot_roster(c1) == first
        finally:
            c1.set_trace_callback(None)

        bot_scans = [q for q in queries if "FROM bots ORDER BY slug" in q]
        assert len(bot_scans) == 1, f"expected 1 bots scan in stale snapshot, got {len(bot_scans)}"

        # Global cache must still serve c3 at clock N+1 without a rebuild.
        with store.read_transaction() as c3:
            after_queries: list[str] = []
            c3.set_trace_callback(after_queries.append)
            try:
                H.bot_roster(c3)
            finally:
                c3.set_trace_callback(None)
            after_scans = [q for q in after_queries if "FROM bots ORDER BY slug" in q]
            assert after_scans == [], f"older snapshot clobbered newer roster_clock entry: {after_scans}"


def test_groups_archived_reuses_roster_clock_without_per_call_sql(api):
    """groups._archived reads archived bot ids from roster_clock-backed H.bot_roster, not a fresh SQL scan."""
    store = api.app.state.store
    with store.transaction() as c:
        bots = H.bots(c)
        target = bots[0]["id"]
        c.execute("UPDATE bots SET state='archived' WHERE id=?", (target,))

    with store.read_transaction() as c:
        H.bot_roster(c)  # warm roster_clock
        seen: list[str] = []
        c.set_trace_callback(seen.append)
        try:
            archived = groups._archived(c)
        finally:
            c.set_trace_callback(None)
        assert target in archived
        assert not [q for q in seen if "FROM bots" in q], f"unexpected bots SQL: {seen}"

    # Unarchiving immediately reflects on a fresh snapshot via roster_clock trigger.
    with store.transaction() as c:
        c.execute("UPDATE bots SET state='active' WHERE id=?", (target,))
    with store.read_transaction() as c:
        assert target not in groups._archived(c)


def test_inbox_count_primes_told_tasks_revivals_and_subthreads_without_per_room_meeting_sql(api, monkeypatch):
    """GET /api/v2/inbox/count must never issue per-room messages_live_meeting_input queries for Done notices,
    revived finished tasks, or unread subthreads, and must reuse warm provenance_clock entries on repeat calls."""
    store = api.app.state.store
    with store.transaction() as c:
        ben = threads.actor_viewer(c, "human:ben")
        # 8 Done tasks with unread Done notices + follow-up posts after done (covers _told_tasks & _revival_checked).
        for i in range(8):
            t = H.task_create(c, "human:ana", f"Done {i}", "Details.", "human:ben", lint=False)
            threads.follow(c, ben, t["conversation_id"])
            H.task_done(c, "human:ben", t["id"], "Finished.", seen_version=H.task(c, t["id"])["version"])
            threads.post(c, "human:ana", t["conversation_id"], f"Post after done {i}")
        # 5 company roots with unread subthreads (covers thread_rail._unread_groups subthread priming).
        for i in range(5):
            root = threads.create(c, "human:ana", audience="company", title=f"Root {i}")
            threads.follow(c, ben, root["id"])
            parent_msg = threads.post(c, "human:ana", root["id"], f"Opening {i}")
            sub = threads.create(c, "human:ana", parent_message_id=parent_msg["id"], title=f"Sub {i}")
            threads.post(c, "human:ana", sub["id"], f"Sub reply {i}")

    per_room_re = re.compile(r"SELECT m\.refs FROM messages m INDEXED BY messages_live_meeting_input")
    batch_meeting_re = re.compile(r"INDEXED BY messages_live_meeting_input")

    # Cold provenance cache: 0 single-room meeting_input queries!
    store.provenance_cache.values.clear()
    needs_share.clear()
    inbox._COUNT_CACHE.clear()
    cold_sql = _trace_reads(store, monkeypatch)
    body1 = get(api, "inbox/count", token="ben-test")
    assert body1["main"] >= 5
    per_room_hits = [q for q in cold_sql if per_room_re.search(q)]
    assert per_room_hits == [], f"expected 0 per-room meeting queries, got {len(per_room_hits)}: {per_room_hits[:2]}"

    # Warm provenance cache (with inbox count cache cleared): prime_conversations reuses provenance_clock.peek
    # so zero messages_live_meeting_input queries run at all.
    inbox._COUNT_CACHE.clear()
    warm_sql = _trace_reads(store, monkeypatch)
    body2 = get(api, "inbox/count", token="ben-test")
    assert body2 == body1
    warm_meeting_hits = [q for q in warm_sql if batch_meeting_re.search(q)]
    assert warm_meeting_hits == [], (
        f"expected 0 meeting_input queries when provenance_clock is warm, got {len(warm_meeting_hits)}"
    )


def test_inbox_threads_raisers_skips_human_opened_roots_and_reuses_primed_tasks(api):
    """_raisers skips WITH unread AS for roots already opened by another human, and _finished_tasks/_task_owners
    reuse already-primed tasks from read_cache with 0 extra SQL."""
    store = api.app.state.store
    with store.transaction() as c:
        bot = "bot:" + H.bots(c)[0]["id"]
        ben = threads.actor_viewer(c, "human:ben")
        human_root = threads.create(c, "human:ana", audience="company", title="Human raised")
        threads.follow(c, ben, human_root["id"])
        m_human = threads.post(c, "human:ana", human_root["id"], "Hey @ben")

        bot_root = threads.create(c, "human:ana", audience="company", title="Bot raised")
        threads.follow(c, ben, bot_root["id"])
        threads.post(c, bot, bot_root["id"], "Bot update")

        t_open = H.task_create(c, "human:ana", "Open", "body", "human:ana", lint=False)
        t_done = H.task_create(c, "human:ana", "Done", "body", "human:ben", lint=False)
        H.task_done(c, "human:ben", t_done["id"], "Done.", seen_version=H.task(c, t_done["id"])["version"])

    with store.read_transaction() as c:
        ben = threads.actor_viewer(c, "human:ben")
        # Only human-opened root -> _raisers must execute 0 unread SQL queries.
        seen_sql: list[str] = []
        c.set_trace_callback(seen_sql.append)
        try:
            res, _people = inbox_threads._raisers(
                c,
                ben,
                [human_root["id"]],
                {human_root["id"]: [(m_human["id"], "human:ana", m_human["created_at"])]},
                {},
            )
        finally:
            c.set_trace_callback(None)
        assert res == {}
        assert not [q for q in seen_sql if "WITH unread AS" in q], f"unexpected unread SQL: {seen_sql}"

        # Bot-raised root is still detected accurately.
        res_bot, _people = inbox_threads._raisers(c, ben, [bot_root["id"]], {}, {})
        assert bot_root["id"] in res_bot and res_bot[bot_root["id"]][0] == bot

        # Primed tasks -> _finished_tasks and _task_owners execute 0 SQL.
        tids = [t_open["id"], t_done["id"]]
        task_sql: list[str] = []
        c.set_trace_callback(task_sql.append)
        try:
            H.prime_tasks(c, tids, with_tags=False)
            task_sql.clear()
            finished = inbox_threads._finished_tasks(c, tids)
            owners = inbox_threads._task_owners(c, tids)
        finally:
            c.set_trace_callback(None)
        assert finished == {t_done["id"]}
        assert owners == {t_open["id"]: "human:ana", t_done["id"]: "human:ben"}
        assert task_sql == [], f"expected 0 SQL for primed tasks, got {task_sql}"


def test_inbox_mail_fetch_runs_multiple_cold_mailboxes_concurrently(monkeypatch):
    """When multiple enabled mailboxes are cold, inbox_mail.fetch reads them concurrently rather than serially."""
    barrier = threading.Barrier(2, timeout=5)

    def fake_singleflight(box_id, addr, gen, token):
        barrier.wait()
        if addr == "bad@example.com":
            raise RuntimeError("boom")
        return [{"thread_id": f"t-{box_id}", "item_ref": f"mail:{box_id}:t-{box_id}"}]

    monkeypatch.setattr(inbox_mail, "_fetch_singleflight", fake_singleflight)
    plan = {
        "demo": False,
        "entries": [
            {"id": "m1", "address": "a@example.com", "gen": 1, "token": "tk1"},
            {"id": "m2", "address": "bad@example.com", "gen": 1, "token": "tk2"},
            {"id": "m3", "address": "warm@example.com", "warm": [{"thread_id": "tw"}]},
        ],
    }
    got = inbox_mail.fetch(plan)
    assert got["a@example.com"][0] == "ok" and len(got["a@example.com"][1]) == 1
    assert got["bad@example.com"] == ("unavailable", [])
    assert got["warm@example.com"] == ("ok", [{"thread_id": "tw"}])
