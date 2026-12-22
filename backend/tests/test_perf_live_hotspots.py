"""Regression and query-plan proofs for live production hotspot fixes:
- `events_spend_label_cost` covering index + incremental `system_routines.spent_this_month`
- `attempts_expired_unsettled_bot_runner` covering index for `execution_claims.source_idle`
- Scoped `row_clock` `page_identities` triggers (no rebuild on unrelated non-page files)
- `row_clock.bot_owners` caching in `teammate_access.levels_many`
- Archived bots and a person's thread SQL worked out once a snapshot; a run's task ids copied as a set
- Cached table checks (`H._has_table` / `pipeline_seats._has_seats`) avoiding `sqlite_master`
- `web_routes` in-memory byte cache + async static handlers and async `/api/v2/me` on `auth_pool`
"""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
import inspect
from pathlib import Path

from starlette.requests import Request

from backend import (
    account_routes,
    execution_claims,
    files,
    hubdb_reads,
    pipeline_seats,
    privacy_index,
    row_clock,
    system_routines as SR,
    task_privacy,
    task_relations,
    teammate_access,
    threads,
    web_routes,
)
from backend.modules.channels.calls import meeting_audience
from backend.store import H, encode


def _plan(c, sql, args=()):
    return [str(r[3]) for r in c.execute("EXPLAIN QUERY PLAN " + sql, args).fetchall()]


def test_spend_and_expired_attempt_covering_indexes_are_used(api):
    store = api.app.state.store
    with store.read() as c:
        spend_plan = _plan(c, SR._MONTH_LABEL_SPEND_INDEXED_SQL, ("2026-12-01T00:00:00",))
        assert any("USING COVERING INDEX events_spend_label_cost" in line for line in spend_plan), spend_plan

        expired_sql = (
            "SELECT max(finished_at) FROM attempts WHERE bot_id=? AND runner_id=? AND state='expired' "
            "AND (started_at IS NOT NULL OR writes>0) AND json_extract(result,'$.outcome') IS NULL"
        )
        expired_plan = _plan(c, expired_sql, ("ops", "runner-1"))
        assert any(
            "attempts_expired_unsettled_bot_runner (bot_id=? AND runner_id=?)" in line for line in expired_plan
        ), expired_plan
        assert execution_claims.source_idle(c, "runner-1", "ops") is True


def test_system_routines_spent_this_month_uses_incremental_cache_and_resets_safely(api):
    store = api.app.state.store
    SR._SPEND_BY_LABEL.clear()
    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    ts1 = "2026-12-10T10:00:00Z"
    ts2 = "2026-12-11T10:00:00Z"

    with store.transaction() as c:
        c.execute(
            "INSERT INTO events(id,created_at,actor,action,target,detail) VALUES(?,?,?,?,?,?)",
            ("ev-spend-1", ts1, "tico", "judge.spend", "t", encode({"label": "skill-screen@1", "cost_usd": 1.25})),
        )
        c.execute(
            "INSERT INTO events(id,created_at,actor,action,target,detail) VALUES(?,?,?,?,?,?)",
            ("ev-spend-2", ts1, "tico", "judge.spend", "t", encode({"label": "other@1", "cost_usd": 9.0})),
        )

    # First read populates the cache from the covering index; second read for another label hits the incremental path.
    with store.read() as c:
        assert SR.spent_this_month(c, ("skill-screen",), now) == 1.25
        queries = []
        c.set_trace_callback(queries.append)
        try:
            assert SR.spent_this_month(c, ("other",), now) == 9.0
        finally:
            c.set_trace_callback(None)
        assert any("WHERE rowid>" in q for q in queries), queries
        assert not any("INDEXED BY events_spend_label_cost" in q for q in queries), queries

    # New row is picked up incrementally without rescanning the full month.
    with store.transaction() as c:
        c.execute(
            "INSERT INTO events(id,created_at,actor,action,target,detail) VALUES(?,?,?,?,?,?)",
            ("ev-spend-3", ts2, "tico", "judge.spend", "t", encode({"label": "skill-screen@2", "cost_usd": 0.5})),
        )
        # Inside a write transaction, read sees uncommitted writes directly without poisoning the shared cache.
        assert SR.spent_this_month(c, ("skill-screen",), now) == 1.75

    with store.read() as c:
        assert SR.spent_this_month(c, ("skill-screen",), now) == 1.75

    # Deleting the watermark row forces a clean full recompute.
    with store.transaction() as c:
        c.execute("DELETE FROM events WHERE id='ev-spend-3'")
    with store.read() as c:
        assert SR.spent_this_month(c, ("skill-screen",), now) == 1.25


def test_page_identities_trigger_ignores_plain_files_but_catches_deleted_page_digest_supersede(api):
    store = api.app.state.store
    now = H.now()
    page_digest = "a" * 64
    other_digest = "d" * 64

    with store.transaction() as c:
        c.execute(
            "INSERT INTO blobs(id,owner,digest,size,name,content_type,created_at) "
            "VALUES('blob-del-page','human:ana',?,10,'p.html','text/html',?)",
            (page_digest, now),
        )
        c.execute(
            "INSERT INTO blobs(id,owner,digest,size,name,content_type,created_at) "
            "VALUES('blob-plain-x','human:ana',?,10,'x.txt','text/plain',?)",
            (other_digest, now),
        )
        c.execute(
            "INSERT INTO blobs(id,owner,digest,size,name,content_type,created_at) "
            "VALUES('blob-same-digest','human:ana',?,10,'same.txt','text/plain',?)",
            (page_digest, now),
        )
        c.execute(
            "INSERT INTO bot_files(id,bot_id,scope,identity,title,kind,mime,locator,state,first_activity_at,last_activity_at) "
            "VALUES('file-del-page','ops','bot','page:del','Del','page','text/html','p.html','deleted',?,?)",
            (now, now),
        )
        c.execute(
            "INSERT INTO pages(file_id,created_at,updated_at) VALUES('file-del-page',?,?)",
            (now, now),
        )
        c.execute(
            "INSERT INTO bot_file_versions(file_id,version,blob_id,digest,size,name,mime,actor,created_at) "
            "VALUES('file-del-page',1,'blob-del-page',?,10,'p.html','text/html','human:ana',?)",
            (page_digest, now),
        )

    with store.read() as c:
        assert "file-del-page" in files.page_identities(c, [page_digest]).get(page_digest, ())
        before = c.execute("SELECT value FROM row_clock WHERE name='page_identities'").fetchone()[0]

    # Inserting an unrelated plain file + version does not bump page_identities.
    with store.transaction() as c:
        c.execute(
            "INSERT INTO bot_files(id,bot_id,scope,identity,title,kind,mime,locator,first_activity_at,last_activity_at) "
            "VALUES('file-plain-x','ops','bot','upload:x','X','file','text/plain','x.txt',?,?)",
            (now, now),
        )
        c.execute(
            "INSERT INTO bot_file_versions(file_id,version,blob_id,digest,size,name,mime,actor,created_at) "
            "VALUES('file-plain-x',1,'blob-plain-x',?,10,'x.txt','text/plain','human:ana',?)",
            (other_digest, now),
        )
        after_plain = c.execute("SELECT value FROM row_clock WHERE name='page_identities'").fetchone()[0]
    assert after_plain == before

    # Inserting a live plain file in the same context with the deleted page's digest MUST bump page_identities.
    with store.transaction() as c:
        c.execute(
            "INSERT INTO bot_files(id,bot_id,scope,identity,title,kind,mime,locator,first_activity_at,last_activity_at) "
            "VALUES('file-live-same','ops','bot','upload:same','Same','file','text/plain','same.txt',?,?)",
            (now, now),
        )
        c.execute(
            "INSERT INTO bot_file_versions(file_id,version,blob_id,digest,size,name,mime,actor,created_at) "
            "VALUES('file-live-same',1,'blob-same-digest',?,10,'same.txt','text/plain','human:ana',?)",
            (page_digest, now),
        )
        after_same = c.execute("SELECT value FROM row_clock WHERE name='page_identities'").fetchone()[0]
    assert after_same > before
    with store.read() as c:
        assert "file-del-page" not in files.page_identities(c, [page_digest]).get(page_digest, ())


def test_bot_owners_row_clock_caches_and_invalidates(api):
    store = api.app.state.store
    with store.read() as c:
        first = row_clock.bot_owners(c)
        assert "ops" in first
        ran = []
        c.set_trace_callback(lambda q: ran.append(q) if "SELECT bot,owner_id,bot_owners FROM bot_config" in q else None)
        try:
            who = api.app.state.auth.identity_for_actor(c, "human:ben")
            teammate_access.levels_many(c, who, ["bot:ops"], auth=api.app.state.auth)
        finally:
            c.set_trace_callback(None)
        assert ran == []

    with store.transaction() as c:
        c.execute("UPDATE bot_config SET owner_id='ben' WHERE bot='ops'")
    with store.read() as c:
        updated = row_clock.bot_owners(c)
        assert updated["ops"]["owner_id"] == "ben"


def test_a_check_over_every_bot_picks_the_archived_ones_once(api, monkeypatch):
    store, auth = api.app.state.store, api.app.state.auth
    with store.transaction() as c:
        slugs = [row[0] for row in c.execute("SELECT id FROM bots")]
    calls = []
    rows = hubdb_reads._bot_rows
    monkeypatch.setattr(hubdb_reads, "_bot_rows", lambda c: calls.append(1) or rows(c))
    with store.read_transaction() as c:
        who = auth.identity_for_actor(c, "human:cara")
        for _ in range(3):
            for slug in slugs:
                auth.manages(c, who, "bot", slug)
    assert len(slugs) > 1 and len(calls) == 1

    # A bot archived in the same transaction counts at once.
    with store.transaction() as c:
        assert "ops" not in H.archived_bots(c)
        c.execute("UPDATE bots SET state='archived' WHERE id='ops'")
        assert "ops" in H.archived_bots(c)


def test_a_runs_task_ids_are_the_callers_own_set(api, monkeypatch):
    monkeypatch.setattr(task_privacy, "_attempt_tasks", lambda _c, _aid: {"task-1"})
    with api.app.state.store.read_transaction() as c:
        first = task_privacy.attempt_tasks(c, "attempt-own-set")
        first.add("task-2")
        assert task_privacy.attempt_tasks(c, "attempt-own-set") == {"task-1"}


def test_task_sql_works_out_the_call_thread_rule_once_a_snapshot(api, monkeypatch):
    store, auth = api.app.state.store, api.app.state.auth
    calls = []
    build = threads.readable_sql
    monkeypatch.setattr(threads, "readable_sql", lambda *a, **k: calls.append(a[1].actor) or build(*a, **k))
    # Only an Admin, the Owner or a manager reads by the chain, whose meeting rule asks for the thread rule.
    monkeypatch.setattr(auth, "bot_admins", {"ben@acme.example"})
    with store.transaction() as c:
        # The rule is asked for only once a call has handed on a task.
        auth.task_sql(c, replace(auth.identity_for_actor(c, "human:ana"), direct_human=True))
        assert calls == []
        task = H.task_create(c, "human:ana", "Check the date", "", "human:ana", lint=False)["id"]
        room = H.open_conversation(c, "human:ana", ["human:ana"], kind="chat", subject="Call", scope="direct")["id"]
        now = H.now()
        c.execute(
            "INSERT INTO live_meetings(id,owner_actor,title,state,window_ms,created_at,updated_at,started_at) "
            "VALUES('lm-once','human:ana','Call','ended',30000,?,?,?)",
            (now, now, now),
        )
        c.execute(
            "INSERT INTO calls(id,thread_id,live_meeting_id,connector_actor,title,state,room_name,started_at,"
            "created_at,updated_at) VALUES('call-once',?,'lm-once','human:ana','Call','ended','room-once',?,?,?)",
            (room, now, now, now),
        )
        c.execute("INSERT INTO call_follow_ups(task_id,call_id,bot_id) VALUES(?,'call-once','ops')", (task,))
        ana = replace(auth.identity_for_actor(c, "human:ana"), direct_human=True)
        ben = replace(auth.identity_for_actor(c, "human:ben"), direct_human=True)
        first = auth.task_sql(c, ana)
        assert auth.task_sql(c, ana) == first
        assert calls == ["human:ana"]
        # Another person's rule is their own, and any write in the transaction works it out again.
        assert auth.task_sql(c, ben) != first
        assert calls == ["human:ana", "human:ben"]
        c.execute("UPDATE bots SET state='archived' WHERE id='ops'")
        auth.task_sql(c, ana)
        assert calls == ["human:ana", "human:ben", "human:ana"]
        # So does another request's change to the Admins, which the same Auth holds.
        monkeypatch.setattr(auth, "bot_admins", {"ben@acme.example", "someone@acme.example"})
        auth.task_sql(c, ben)
        auth.task_sql(c, ben)
        assert calls == ["human:ana", "human:ben", "human:ana", "human:ben"]
        # And a new owner.
        monkeypatch.setattr(auth, "owner_email", "someone@acme.example")
        auth.task_sql(c, ben)
        assert calls[4:] == ["human:ben"]


def test_a_task_with_no_relations_never_prepares_the_readers_rule_for_them(api):
    store, auth = api.app.state.store, api.app.state.auth
    with store.transaction() as c:
        lone, parent, child = (
            H.task_create(c, "human:ana", title, "", "human:ana", lint=False)["id"]
            for title in ("Lone", "Parent", "Child")
        )
        c.execute(
            "INSERT INTO task_relations(from_task,to_task,kind,created_at) VALUES(?,?,'parent','now')", (child, parent)
        )
    with store.read_transaction() as c:
        visible = auth.task_sql(c, auth.identity_for_actor(c, "human:ana"))
        ran = []
        c.set_trace_callback(ran.append)
        try:
            assert task_relations.grouped(c, [lone], visible) == {lone: {}}
            assert set(H.children_summary(c, lone, visible).values()) == {0}
        finally:
            c.set_trace_callback(None)
        assert ran and not any("SELECT 1 FROM tasks WHERE tasks.id=" in sql for sql in ran), ran
        both = H.children_summaries(c, [lone, parent], visible)
        assert (both[lone]["total"], both[parent]["total"], both[parent]["open"]) == (0, 1, 1)
        assert task_relations.grouped(c, [child, lone], visible)[child]["parent"][0]["id"] == parent


def test_hot_table_checks_do_not_requery_sqlite_master(api):
    store = api.app.state.store
    with store.read() as c:
        who = api.app.state.auth.identity_for_actor(c, "human:ana")
        meeting_audience.participant_sql(c, "r.actor")
        assert task_privacy.has_letters(c) is True
        idx = privacy_index.ReadIndex(c, who)
        idx.trashed_blobs()
        idx.scan_blobs()
        assert H.default_human(c)
        assert pipeline_seats._has_seats(c) is True

    # On a fresh checkout, all table checks hit the store-level cache with zero sqlite_master reads.
    with store.read() as c:
        who = api.app.state.auth.identity_for_actor(c, "human:ana")
        master_queries = []
        c.set_trace_callback(lambda q: master_queries.append(q) if "sqlite_master" in q else None)
        try:
            meeting_audience.participant_sql(c, "r.actor")
            assert task_privacy.has_letters(c) is True
            idx = privacy_index.ReadIndex(c, who)
            idx.trashed_blobs()
            idx.scan_blobs()
            assert H.default_human(c)
            assert pipeline_seats._has_seats(c) is True
        finally:
            c.set_trace_callback(None)
        assert master_queries == []


def test_web_routes_are_async_and_cache_unchanged_asset_bytes(tmp_path, monkeypatch):
    assert inspect.iscoroutinefunction(web_routes.web_file)
    assert inspect.iscoroutinefunction(web_routes.service_worker)
    assert inspect.iscoroutinefunction(web_routes.web_page)
    assert inspect.iscoroutinefunction(account_routes.me)

    asset = tmp_path / "chunk-abc123.js"
    asset.write_bytes(b"export const cached = true;\n")

    def ask(method="GET"):
        scope = {
            "type": "http",
            "method": method,
            "path": "/next/assets/chunk-abc123.js",
            "query_string": b"",
            "headers": [],
        }
        return web_routes.file_reply(Request(scope), asset, "text/javascript")

    first = ask()
    assert first.status_code == 200 and first.body == b"export const cached = true;\n"
    reads = []
    real = Path.read_bytes
    monkeypatch.setattr(Path, "read_bytes", lambda self: reads.append(self) or real(self))
    second = ask()
    assert second.status_code == 200 and second.body == first.body and reads == []
    asset.write_bytes(b"export const cached = 'updated';\n")
    third = ask()
    assert third.status_code == 200 and third.body == b"export const cached = 'updated';\n" and reads == [asset]


def test_me_uses_auth_pool_when_present(api, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    used = []
    pool = ThreadPoolExecutor(max_workers=1)
    orig_submit = pool.submit

    def spy_submit(fn, *args, **kwargs):
        used.append(True)
        return orig_submit(fn, *args, **kwargs)

    monkeypatch.setattr(pool, "submit", spy_submit)
    monkeypatch.setattr(api.app.state, "auth_pool", pool, raising=False)
    try:
        r = api.get("/api/v2/me", headers={"Authorization": "Bearer ana-test"})
        assert r.status_code == 200 and r.json()["actor"] == "human:ana"
        assert used
    finally:
        pool.shutdown(wait=True)

    # A shut-down auth_pool inside `me` falls back cleanly to asyncio.to_thread instead of raising 500.
    with api.app.state.store.read() as c:
        who = api.app.state.auth.identity_for_actor(c, "human:ana")
    fake_req = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(auth_pool=pool)),
        state=SimpleNamespace(identity=who),
    )
    fake_deps = SimpleNamespace(store=api.app.state.store, auth=api.app.state.auth)
    out = asyncio.run(account_routes.me(fake_req, fake_deps))  # type: ignore[arg-type]
    assert out["actor"] == "human:ana"


def test_priming_runs_looks_each_up_and_never_walks_the_snapshots_whole_cache(api, monkeypatch):
    """An Inbox count primes runs a batch at a time while its snapshot keeps tens of thousands of other values."""
    walks = []

    class Values(dict):
        def __iter__(self):
            walks.append(1)
            return super().__iter__()

    with api.app.state.store.read_transaction() as c:
        values = Values({("attempt_tasks", "known"): {"kept"}})
        monkeypatch.setattr(task_privacy.read_cache, "cache", lambda _c: values)
        task_privacy.prime_attempts(c, ["known", "new", "", None])
    assert walks == []
    assert values[("attempt_tasks", "known")] == {"kept"} and ("attempt_tasks", "new") in values
