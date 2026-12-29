"""Regression and EXPLAIN QUERY PLAN proof for Wave 1 SQL & cache optimizations."""

import os
import re
import shutil

import pytest

from backend import auth as auth_mod
from backend import counsel, files, read_cache, rooms, row_clock, threads
from backend.auth import Identity
from backend.config import Settings
from backend.store import H, Problem, Store
from backend.visibility import readable as vis_readable


def _plan(c, sql, params=()):
    return " | ".join(r[3] for r in c.execute("EXPLAIN QUERY PLAN " + sql, params))


def test_read_cache_configs_and_shared_member_bots_avoid_direct_bot_config_queries(api):
    store, auth = api.app.state.store, api.app.state.auth
    with store.read_transaction() as c:
        all_rows = read_cache.configs(c)
        slugs = [r["bot"] for r in all_rows]
    assert slugs
    target = slugs[0]

    # Warm roster_clock: read_cache.configs(c, [slug]) does 0 bot_config/bot_settings SQL.
    seen = []
    with store.read_transaction() as c:
        c.set_trace_callback(seen.append)
        try:
            subset = read_cache.configs(c, [target])
            ident = auth_mod.bot_identity(c, "bot:" + target)
        finally:
            c.set_trace_callback(None)
    assert [r["bot"] for r in subset] == [target]
    assert ident.actor == "bot:" + target
    assert not [q for q in seen if "FROM bot_config" in q], seen

    # shared_member_bots: owner short-circuits before any bot_config read; non-owner reads access from cached configs.
    with store.read_transaction() as c:
        # Warm snapshot metadata & entries once.
        rooms.roster(c, shared=True)
        rooms.entries(c, shared=True)
        owner_seen = []
        c.set_trace_callback(owner_seen.append)
        try:
            assert rooms.shared_member_bots(c, auth, "human:ana", slugs) == set(slugs)
        finally:
            c.set_trace_callback(None)
        assert not [q for q in owner_seen if "bot_config" in q], owner_seen

        member_seen = []
        c.set_trace_callback(member_seen.append)
        try:
            rooms.shared_member_bots(c, auth, "human:ben", slugs)
        finally:
            c.set_trace_callback(None)
        assert not [q for q in member_seen if "SELECT bot,access FROM bot_config" in q], member_seen


def test_threads_readable_ids_uses_pk_lookups_in_explain_and_preserves_acls(api):
    store, auth = api.app.state.store, api.app.state.auth
    now = H.now()
    with store.transaction() as c:
        # Company thread, private DM, Home with legacy shared message, and entity thread.
        c.execute(
            "INSERT INTO conversations(id,kind,participants,scope,audience,owner_id,created_at) "
            "VALUES('c-company','chat','[]','direct','company','human:ana',?)",
            (now,),
        )
        c.execute(
            "INSERT INTO conversations(id,kind,participants,scope,audience,owner_id,created_at) "
            "VALUES('c-private','chat','[\"human:ana\"]','personal','personal','human:ana',?)",
            (now,),
        )
        c.execute(
            "INSERT INTO conversations(id,kind,participants,scope,audience,owner_id,created_at) "
            "VALUES('c-home','chat','[\"bot:ops\"]','direct','home','bot:ops',?)",
            (now,),
        )
        c.execute(
            "INSERT INTO messages(id,conversation_id,sender_id,recipient_id,kind,body,created_at,legacy_audience) "
            "VALUES('m-legacy','c-home','human:ana','bot:ops','message','hi',?,'shared:ops')",
            (now,),
        )
        c.execute(
            "INSERT INTO conversations(id,kind,participants,scope,audience,owner_id,created_at) "
            "VALUES('c-entity','chat','[]','direct','entity','human:ana',?)",
            (now,),
        )

    full_scan = re.compile(r"\bSCAN (?:conversations|tasks|messages)\b")
    with store.read_transaction() as c:
        for who in (
            Identity("human:ben", "human", "ben@acme.example"),
            Identity("human:ana", "owner", "ana@acme.example"),
            Identity("bot:ops", "bot"),
            Identity("bot:ops", "bot", attempt_id="att-1"),
        ):
            v = threads.Viewer(auth, who)
            sql = "SELECT x.id FROM conversations x WHERE x.id IN (?) AND " + threads.readable_sql(
                c, v, "x", tasks="SELECT id FROM tasks", per_row=True
            )
            plan = _plan(c, sql, ("c-company",))
            assert not full_scan.search(plan), (who, plan)
            # Parity between per_row=True readable_ids and direct thread_readable across all seeded conversations.
            ids = ["c-company", "c-private", "c-home", "c-entity"]
            got = threads.readable_ids(c, v, ids)
            want = {cid for cid in ids if threads.thread_readable(c, v, cid)}
            assert got == want, (who, got, want)


def test_private_task_meta_uses_partial_index_and_partial_projections_skip_it(api, monkeypatch):
    store = api.app.state.store
    with store.transaction() as c:
        priv = H.task_create(c, "human:ben", "Secret", "body", "human:ben", private=True, lint=False)
    with store.read_transaction() as c:
        plan = _plan(
            c,
            "SELECT id, owner_id, requester_id, assignee_id, live_meeting_id FROM tasks WHERE private IS NOT 0",
        )
        assert "tasks_private_status" in plan, plan

        # Standard partial task projections now include live_meeting_id & assignee_id and never call _private_task_meta.
        called = []
        real_meta = vis_readable._private_task_meta
        monkeypatch.setattr(vis_readable, "_private_task_meta", lambda conn: called.append(1) or real_meta(conn))
        owner = Identity("human:ana", "owner", "ana@acme.example", direct_human=True)
        row = read_cache.one(
            c,
            "SELECT id,private,owner_id,requester_id,assignee_id,readers,live_meeting_id FROM tasks WHERE id=?",
            (priv["id"],),
        )
        assert vis_readable.task_chain_readable(c, owner, dict(row)) is True
        assert called == []
        # Missing live_meeting_id falls back cleanly through the indexed _private_task_meta query.
        partial = {k: row[k] for k in ("id", "owner_id", "requester_id", "assignee_id")}
        assert vis_readable.task_chain_readable(c, owner, partial) is True
        assert called == [1]


def test_resolve_task_suggest_false_and_cached_near_miss(api):
    store, auth = api.app.state.store, api.app.state.auth
    who = Identity("human:ana", "owner", "ana@acme.example", direct_human=True)
    with store.transaction() as c:
        task = H.task_create(c, "human:ana", "Target", "body", "human:ana", private=False, lint=False)
    tid = task["id"]
    typo = tid[:-1] + ("0" if tid[-1] != "0" else "1")
    far = "z" * 36

    with store.read_transaction() as c:
        # Warm row_clock.refs once.
        row_clock.refs(c)
        # suggest=False: 0 full-table scans on 404.
        seen_no_suggest = []
        c.set_trace_callback(seen_no_suggest.append)
        try:
            with pytest.raises(Problem) as exc:
                auth.resolve_task(c, who, typo, suggest=False)
        finally:
            c.set_trace_callback(None)
        assert exc.value.status == 404 and "Did you mean" not in exc.value.detail
        assert not [q for q in seen_no_suggest if "instr(" in q or "length(id)" in q], seen_no_suggest

        # suggest=True with a far 404: 0 SQL scans on tasks (matched={} in Python from row_clock.refs).
        seen_far = []
        c.set_trace_callback(seen_far.append)
        try:
            with pytest.raises(Problem) as exc:
                auth.resolve_task(c, who, far, suggest=True)
        finally:
            c.set_trace_callback(None)
        assert exc.value.status == 404
        assert not [q for q in seen_far if "FROM tasks" in q and f"WHERE id='{far}'" not in q], seen_far

        # suggest=True with 1-edit typo: suggests target using PK IN (...) lookup only.
        seen_near = []
        c.set_trace_callback(seen_near.append)
        try:
            with pytest.raises(Problem) as exc:
                auth.resolve_task(c, who, typo, suggest=True)
        finally:
            c.set_trace_callback(None)
        assert exc.value.status == 404 and tid in exc.value.detail
        assert not [q for q in seen_near if "instr(" in q], seen_near
        assert any("WHERE id IN (" in q for q in seen_near), seen_near


def test_page_identities_row_clock_cache_invalidation_and_prime_visible_owned_shortcut(api):
    store = api.app.state.store
    now = H.now()
    with store.transaction() as c:
        c.execute(
            "INSERT INTO blobs(id,owner,digest,size,name,content_type,created_at) "
            "VALUES('blob-p1','bot:ops',?,10,'owned.html','text/html',?)",
            ("a" * 64, now),
        )
        c.execute(
            "INSERT INTO bot_files(id,bot_id,scope,identity,title,kind,mime,locator,first_activity_at,last_activity_at) "
            "VALUES('file-owned-1','ops','bot','owned.html','Owned','page','text/html','owned.html',?,?)",
            (now, now),
        )
        c.execute(
            "INSERT INTO pages(file_id,audience,own_permissions,created_at,updated_at) "
            "VALUES('file-owned-1','{\"everyone\":true}',1,?,?)",
            (now, now),
        )
        c.execute(
            "INSERT INTO bot_file_versions(file_id,version,blob_id,digest,size,name,mime,actor,created_at) "
            "VALUES('file-owned-1',1,'blob-p1',?,10,'owned.html','text/html','bot:ops',?)",
            ("a" * 64, now),
        )

    def count_builds(in_write=False):
        ran = []
        ctx = store.transaction() if in_write else store.read_transaction()
        with ctx as c:
            c.set_trace_callback(lambda q: ran.append(q) if "FROM page_identities" in q else None)
            try:
                found = files.page_identities(c, ["file-owned-1", "blob-p1", "alias-1"])
            finally:
                c.set_trace_callback(None)
        return found, len(ran)

    found, n = count_builds()
    assert (
        n == 1
        and found["file-owned-1"] == frozenset({"file-owned-1"})
        and found["blob-p1"] == frozenset({"file-owned-1"})
    )
    # Second read and write transaction (no page mutation) both hit row_clock with 0 builds.
    assert count_builds() == (found, 0)
    assert count_builds(in_write=True) == (found, 0)

    # Mutation on page_identities invalidates immediately.
    with store.transaction() as c:
        c.execute("INSERT INTO page_identities(identity,file_id) VALUES('alias-1','file-owned-1')")
    found2, n2 = count_builds()
    assert n2 == 1 and found2["alias-1"] == frozenset({"file-owned-1"})

    # Mutation on bot_files.state invalidates immediately.
    with store.transaction() as c:
        c.execute("UPDATE bot_files SET state='deleted' WHERE id='file-owned-1'")
    _, n3 = count_builds()
    assert n3 == 1

    # prime_visible skips bot_file_versions/blobs/attempts for own_permissions=1 pages.
    with store.read_transaction() as c:
        row = dict(c.execute("SELECT * FROM bot_files WHERE id='file-owned-1'").fetchone())
        seen = []
        c.set_trace_callback(seen.append)
        try:
            files.prime_visible(c, [row])
        finally:
            c.set_trace_callback(None)
        assert not [q for q in seen if "bot_file_versions" in q], seen


def test_retire_pool_preserves_caches_while_db_swap_clears_them_and_writer_reads_hit(tmp_path):
    db = tmp_path / "hub.sqlite"
    store = Store(Settings(db_path=db))
    store.initialize()
    try:
        with store.transaction() as c:
            c.execute(
                "INSERT INTO tasks(id,title,requester_id,owner_id,status,private,created_at,updated_at) "
                "VALUES('t-priv','P','human:ana','bot:ops','open',1,?,?)",
                (H.now(), H.now()),
            )
        with store.read_transaction() as c:
            row_clock.parties(c)
            row_clock.access_rows(c)
            row_clock.refs(c)
            row_clock.bots(c)
            read_cache.configs(c)
            old_row_cache = store.row_cache
            old_roster_rows = store.roster_rows
            old_prov_cache = store.provenance_cache

        # retire_pool() rotates connections without wiping process caches.
        store.retire_pool()
        with store.read_transaction() as c:
            assert store.row_cache is old_row_cache
            assert store.roster_rows is old_roster_rows
            assert store.provenance_cache is old_prov_cache
            assert c.row_cache is old_row_cache
            # Warm caches still serve 0-SQL hits after retire_pool().
            seen = []
            c.set_trace_callback(seen.append)
            try:
                row_clock.parties(c)
                row_clock.refs(c)
                row_clock.bots(c)
                read_cache.configs(c)
            finally:
                c.set_trace_callback(None)
            assert not [q for q in seen if "FROM tasks" in q or "FROM bots" in q or "FROM bot_config" in q], seen

        # writer_reads=True: a write transaction that doesn't mutate tasks/bots hits shared caches.
        with store.transaction() as c:
            seen = []
            c.set_trace_callback(seen.append)
            try:
                assert row_clock.parties(c)
                assert "t-priv" in row_clock.refs(c)[0]
                row_clock.access_rows(c)
                row_clock.bots(c)
            finally:
                c.set_trace_callback(None)
            assert not [q for q in seen if "FROM tasks" in q or "FROM bots" in q or "registry_metadata" in q], seen

        # Replacing the database file (new inode) resets all three caches.
        copy = tmp_path / "hub-copy.sqlite"
        shutil.copy2(db, copy)
        os.replace(copy, db)
        with store.read_transaction() as c:
            assert store.row_cache is not old_row_cache
            assert store.roster_rows is not old_roster_rows
            assert store.provenance_cache is not old_prov_cache
    finally:
        store.close()


def test_auth_touch_throttles_repeated_updates_within_60s(api):
    store = api.app.state.store
    now = H.now()
    with store.transaction() as c:
        c.execute(
            "INSERT INTO human_tokens(id,human,label,token_hash,created_at,created_by) "
            "VALUES('tok-throttle','ana','test','hash-throttle',?,'human:ana')",
            (now,),
        )
    sql = "UPDATE human_tokens SET last_used_at=? WHERE id=?"
    with store.read() as c:
        seen = []
        c.set_trace_callback(lambda q: seen.append(q) if "UPDATE human_tokens" in q else None)
        try:
            auth_mod.touch(c, sql, (now, "tok-throttle"))
            auth_mod.touch(c, sql, (H.shift(now, seconds=10), "tok-throttle"))
            auth_mod.touch(c, sql, (H.shift(now, seconds=61), "tok-throttle"))
        finally:
            c.set_trace_callback(None)
    assert len(seen) == 2, seen


def test_counsel_page_copies_filters_before_joining_tasks(api):
    store = api.app.state.store
    with store.read_transaction() as c:
        plan = _plan(
            c,
            "WITH matched AS MATERIALIZED ("
            "SELECT r.task_id AS read_task,r.requested_by,r.version,"
            "f.id,f.bot_id,f.scope,f.title,f.state,f.task_id,f.conversation_id,f.mime "
            "FROM rule_reads r JOIN bot_files f ON f.id=r.file_id "
            "WHERE EXISTS (SELECT 1 FROM pages p WHERE p.file_id=f.id) "
            "OR (f.state='deleted' AND lower(f.mime) LIKE 'text/html%')"
            ") "
            "SELECT m.read_task,m.requested_by,m.version,t.body=? AS copy_removed,"
            "m.id,m.bot_id,m.scope,m.title,m.state,m.task_id,m.conversation_id,m.mime "
            "FROM matched m JOIN tasks t ON t.id=m.read_task",
            (counsel.REMOVED_PAGE,),
        )
    assert "MATERIALIZE matched" in plan and "SEARCH t USING INDEX sqlite_autoindex_tasks_1" in plan, plan
