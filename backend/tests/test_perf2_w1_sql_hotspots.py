"""Regression and EXPLAIN QUERY PLAN proof for Pass 2 Wave 1 SQL hotspots and GitHub keep-alive."""

from types import SimpleNamespace

import httpx

from backend import (
    bot_settings as BS,
    connections,
    github_app as GA,
    google_workspace,
    groups,
    health,
    health_server,
    onboarding,
    read_cache,
    repositories,
    row_clock,
    shared_bots,
    sleep_idle,
    task_snapshots,
)
from backend.modules.channels.mail import mailboxes as mail_mailboxes
from backend.modules.finance.finance.store import tico as finance_tico
from backend.store import H
from backend.tests.helpers.api import get


def _plan(c, sql, params=()):
    return " | ".join(r[3] for r in c.execute("EXPLAIN QUERY PLAN " + sql, params))


def test_migrated_config_readers_run_zero_bot_settings_queries_when_warm_and_preserve_order(api):
    store, auth = api.app.state.store, api.app.state.auth
    settings = store.settings
    now = H.now()
    with store.transaction() as c:
        for slug, cfg in (
            ("z-branch", {"shared_from": "ops", "template": "worker"}),
            ("a-branch", {"shared_from": "ops", "template": "worker"}),
            ("m-archived", {"template": "worker"}),
        ):
            state = "archived" if slug == "m-archived" else "active"
            c.execute(
                "INSERT OR REPLACE INTO bots(id,slug,display_name,state,created_at) VALUES(?,?,?,?,?)",
                (slug, slug, slug, state, now),
            )
            c.execute(
                "INSERT OR REPLACE INTO bot_config(bot,owner_id,reports_to) VALUES(?,?,?)",
                (slug, "ana", "human:ana"),
            )
            BS.write(c, slug, cfg, now)

    # Warm shared caches once.
    with store.read_transaction() as c:
        read_cache.configs(c)
        read_cache.rows(c, row_clock.BOTS)

    ob = onboarding.Onboarding(store, settings, auth, None, None)
    with store.read_transaction() as c:
        seen = []
        c.set_trace_callback(seen.append)
        try:
            g_configs = groups._configs(c)
            found_copies = shared_bots.copies(c, "ops")
            ob_bots = ob._bots(c)
            fin_org = finance_tico.org(c, "human:ana")
            health._fallback_lines(
                c,
                settings,
                [{"bot": "a-branch", "harness": "claude", "model": "claude-sonnet", "waiting_for_sign_in": "claude"}],
                {"a-branch"},
            )
        finally:
            c.set_trace_callback(None)

    assert not [q for q in seen if "bot_settings" in q or "FROM bot_config bc" in q], seen
    assert not [q for q in seen if "FROM bots WHERE state='archived'" in q], seen
    assert "a-branch" in g_configs and g_configs["a-branch"]["reports_to"] == "human:ana"
    assert found_copies == ["a-branch", "z-branch"]
    ob_ids = [row["id"] for row in ob_bots]
    assert ob_ids == sorted(ob_ids)
    assert "m-archived" not in ob_ids
    assert "bot:a-branch" in fin_org.bots and "bot:m-archived" not in fin_org.bots

    # Write connection sees uncommitted bot + config changes (falls back cleanly from shared caches).
    with store.transaction() as c:
        c.execute(
            "INSERT INTO bots(id,slug,display_name,state,created_at) VALUES('new-bot','new-bot','New','active',?)",
            (now,),
        )
        c.execute("INSERT INTO bot_config(bot,owner_id,reports_to) VALUES('new-bot','ana','human:ana')")
        BS.write(c, "new-bot", {"template": "worker"}, now)
        c.execute("UPDATE bots SET state='archived' WHERE id='a-branch'")
        org_in_tx = finance_tico.org(c, "human:ana")
        assert "bot:new-bot" in org_in_tx.bots
        assert "bot:a-branch" not in org_in_tx.bots
        c.rollback()


def test_cached_table_checks_run_zero_sqlite_master_queries_when_warm_and_stay_dynamic_safe(api):
    store = api.app.state.store
    with store.transaction() as c:
        task = H.task_create(c, "human:ana", "Snap task", "body", "human:ana", private=False, lint=False)
        task_row = dict(c.execute("SELECT * FROM tasks WHERE id=?", (task["id"],)).fetchone())

    # Warm H._has_table positive cache across all five callers.
    with store.read_transaction() as c:
        task_snapshots.build_snapshot(c, task_row)
        assert connections.table(c, "slack_channels") is True
        assert sleep_idle.table(c, "automations") is True
        assert mail_mailboxes._table(c, "google_signin_refusals") is True
        H._has_table(c, "directory_credentials")

    with store.read_transaction() as c:
        seen = []
        c.set_trace_callback(seen.append)
        try:
            task_snapshots.build_snapshot(c, task_row)
            assert connections.table(c, "slack_channels") is True
            assert sleep_idle.table(c, "automations") is True
            assert mail_mailboxes._table(c, "google_signin_refusals") is True
            fake_gh = SimpleNamespace(row=lambda _c: None, vault=None)
            health_server._sealed_secrets(c, store.settings, fake_gh)
        finally:
            c.set_trace_callback(None)
    assert not [q for q in seen if "sqlite_master" in q], seen

    # Positive-only caching: a missing table returns False and becomes True once created dynamically.
    with store.read() as c:
        assert task_snapshots._has(c, "dynamic_temp_probe") is False
        assert connections.table(c, "dynamic_temp_probe") is False
    with store.transaction() as c:
        c.execute("CREATE TABLE dynamic_temp_probe(id TEXT PRIMARY KEY)")
    try:
        with store.read() as c:
            assert task_snapshots._has(c, "dynamic_temp_probe") is True
            assert connections.table(c, "dynamic_temp_probe") is True
    finally:
        with store.transaction() as c:
            c.execute("DROP TABLE IF EXISTS dynamic_temp_probe")


def test_google_workspace_active_caches_in_snapshot_returns_fresh_copies_and_mail_routes_share_snapshot(api):
    store = api.app.state.store
    now = H.now()
    with store.transaction() as c:
        c.execute(
            "INSERT INTO google_workspaces(id,domain,project_id,client_email,client_id,key_id,key_sealed,status,"
            "connected_at,created_by,created_at,updated_at) "
            "VALUES('gw-1','acme.example','proj','sa@acme.example','cid','kid','sealed','connected',?,'human:ana',?,?)",
            (now, now, now),
        )
        c.execute(
            "INSERT OR IGNORE INTO mailboxes(id,address,kind,person_id,status,created_by,created_at,updated_at) "
            "VALUES('mb-1','ana@acme.example','personal','ana','active','human:ana',?,?)",
            (now, now),
        )
        c.execute(
            "INSERT OR IGNORE INTO mailboxes(id,address,kind,person_id,status,created_by,created_at,updated_at) "
            "VALUES('mb-2','team@acme.example','shared',NULL,'active','human:ana',?,?)",
            (now, now),
        )

    with store.read_transaction() as c:
        seen = []
        c.set_trace_callback(seen.append)
        try:
            first = google_workspace.active(c)
            second = google_workspace.active(c)
        finally:
            c.set_trace_callback(None)
    assert first is not None and second is not None
    assert first == second and first is not second
    first["domain"] = "mutated.example"
    with store.read_transaction() as c:
        assert google_workspace.active(c)["domain"] == "acme.example"
    assert len([q for q in seen if "FROM google_workspaces" in q]) == 1, seen

    # Mail routes that repeatedly call company_domains/active run inside a read_transaction: at most 1 query each.
    queries = []
    real_read_tx = store.read_transaction

    class _TracedTx:
        def __init__(self):
            self._cm = real_read_tx()

        def __enter__(self):
            c = self._cm.__enter__()
            c.set_trace_callback(queries.append)
            self._c = c
            return c

        def __exit__(self, *exc):
            self._c.set_trace_callback(None)
            return self._cm.__exit__(*exc)

    store.read_transaction = _TracedTx
    try:
        queries.clear()
        get(api, "mail/access?mailbox=ana@acme.example")
        assert len([q for q in queries if "FROM google_workspaces" in q]) == 1, queries

        queries.clear()
        get(api, "mail/mailboxes")
        assert len([q for q in queries if "FROM google_workspaces" in q]) == 1, queries
    finally:
        store.read_transaction = real_read_tx


def test_github_app_call_reuses_pooled_client_in_production_and_fresh_client_when_transport_patched(api, monkeypatch):
    gh = api.app.state.github_app
    GA._close_clients()

    # 1. Production path (TRANSPORT is None): _pooled_client reuses one keep-alive client with default httpx limits.
    monkeypatch.setattr(GA, "TRANSPORT", None)
    created = []
    real_client = GA._client

    def spy_client(base=GA.API):
        client = real_client(base)
        created.append(client)
        return client

    monkeypatch.setattr(GA, "_client", spy_client)
    calls = []
    try:
        c1 = GA._pooled_client(GA.API)
        c2 = GA._pooled_client(GA.API)
        assert c1 is c2 and not c1.is_closed
        assert len(created) == 1
        # Verify default httpx limits are intact (no custom override).
        pool = c1._transport._pool
        assert pool._max_connections == 100
        assert pool._max_keepalive_connections == 20
        assert pool._keepalive_expiry == 5.0

        monkeypatch.setattr(
            c1,
            "request",
            lambda method, path, **kw: calls.append((method, path)) or httpx.Response(200, json={"ok": True}),
        )
        assert gh._call("GET", "/rate_limit").status_code == 200
        assert gh._call("GET", "/app").status_code == 200
        assert len(calls) == 2 and not c1.is_closed
    finally:
        GA._close_clients()
    assert c1.is_closed
    assert GA._CLIENTS == {}

    # 2. Test path (TRANSPORT is patched): fresh client per call, closed immediately, never cached in _CLIENTS.
    monkeypatch.setattr(GA, "_client", real_client)
    monkeypatch.setattr(
        GA, "TRANSPORT", httpx.MockTransport(lambda req: httpx.Response(200, json={"url": str(req.url)}))
    )
    seen_clients = []

    def track_client(base=GA.API):
        client = real_client(base)
        seen_clients.append(client)
        return client

    monkeypatch.setattr(GA, "_client", track_client)
    assert gh._call("GET", "/a").status_code == 200
    assert gh._call("GET", "/b").status_code == 200
    assert len(seen_clients) == 2
    assert seen_clients[0] is not seen_clients[1]
    assert all(c.is_closed for c in seen_clients)
    assert GA._CLIENTS == {}


def test_mark_reachable_batches_query_uses_nocase_index_and_handles_edges(api):
    store = api.app.state.store
    now = H.now()
    with store.transaction() as c:
        for i in range(5):
            c.execute(
                "INSERT INTO repositories(id,full_name,enabled,reachable,updated_at) VALUES(?,?,1,1,?)",
                (f"repo-{i}", f"acme/repo-{i}", now),
            )
        c.execute(
            "INSERT INTO repositories(id,full_name,enabled,reachable,updated_at) VALUES('repo-unreach','acme/Down',1,0,?)",
            (now,),
        )
        c.execute(
            "INSERT INTO repositories(id,full_name,enabled,reachable,updated_at) VALUES('repo-null','acme/NullReach',1,NULL,?)",
            (now,),
        )

    # EXPLAIN QUERY PLAN uses the COLLATE NOCASE unique index (no table SCAN).
    with store.read() as c:
        plan = _plan(
            c,
            "SELECT 1 FROM repositories WHERE full_name IN (?,?,?) AND reachable IS NOT 1 LIMIT 1",
            ("ACME/repo-0", "acme/repo-1", "acme/repo-2"),
        )
    assert "SCAN repositories" not in plan and "sqlite_autoindex_repositories" in plan, plan

    # Empty list is a no-op.
    assert repositories.mark_reachable(store, []) is False

    # All reachable: single batched SELECT on repositories, returns False, no write.
    queries = []
    real_read = store.read

    class _TracedRead:
        def __init__(self):
            self._cm = real_read()

        def __enter__(self):
            c = self._cm.__enter__()
            c.set_trace_callback(queries.append)
            self._c = c
            return c

        def __exit__(self, *exc):
            self._c.set_trace_callback(None)
            return self._cm.__exit__(*exc)

    store.read = _TracedRead
    try:
        changed = repositories.mark_reachable(store, [f"ACME/repo-{i}" for i in range(5)] + ["acme/unknown"])
    finally:
        store.read = real_read
    assert changed is False
    repo_selects = [q for q in queries if "FROM repositories" in q]
    assert len(repo_selects) == 1, repo_selects

    # Case-insensitive detection of reachable=0 and reachable IS NULL.
    assert repositories.mark_reachable(store, ["acme/repo-0", "ACME/down"]) is True
    assert repositories.mark_reachable(store, ["acme/nullreach"]) is True
    with store.read() as c:
        assert c.execute("SELECT reachable FROM repositories WHERE id='repo-unreach'").fetchone()[0] == 1
        assert c.execute("SELECT reachable FROM repositories WHERE id='repo-null'").fetchone()[0] == 1

    # >500 names chunks cleanly into 2 batched SELECTs.
    big = [f"acme/missing-{i}" for i in range(505)]
    queries.clear()
    store.read = _TracedRead
    try:
        assert repositories.mark_reachable(store, big) is False
    finally:
        store.read = real_read
    assert len([q for q in queries if "FROM repositories" in q]) == 2


def test_page_identities_update_trigger_ignores_noop_rewrites_and_upgrades_legacy_trigger(api):
    store = api.app.state.store
    now = H.now()
    with store.transaction() as c:
        c.execute(
            "INSERT INTO blobs(id,owner,digest,size,name,content_type,created_at) "
            "VALUES('blob-plain-1','human:ana',?,10,'note.txt','text/plain',?)",
            ("b" * 64, now),
        )
        c.execute(
            "INSERT INTO blobs(id,owner,digest,size,name,content_type,created_at) "
            "VALUES('blob-thumb-1','human:ana',?,10,'thumb.jpg','image/jpeg',?)",
            ("c" * 64, now),
        )
        c.execute(
            "INSERT INTO bot_files(id,bot_id,scope,identity,title,kind,mime,locator,first_activity_at,last_activity_at) "
            "VALUES('file-plain-1','ops','bot','upload:note','Note','file','text/plain','note.txt',?,?)",
            (now, now),
        )
        c.execute(
            "INSERT INTO bot_file_versions(file_id,version,blob_id,digest,size,name,mime,actor,created_at,media_state) "
            "VALUES('file-plain-1',1,'blob-plain-1',?,10,'note.txt','text/plain','human:ana',?,'pending')",
            ("b" * 64, now),
        )
        before = c.execute("SELECT value FROM row_clock WHERE name='page_identities'").fetchone()[0]

    # file_metadata settling a plain file sets poster_blob_id/thumb_blob_id=NULL (unchanged): clock must not bump.
    with store.transaction() as c:
        c.execute(
            "UPDATE bot_file_versions SET width=NULL,height=NULL,duration_ms=NULL,"
            "poster_blob_id=NULL,thumb_blob_id=NULL,preview_html_blob_id=NULL,media_state='none' "
            "WHERE blob_id='blob-plain-1'"
        )
        after_noop = c.execute("SELECT value FROM row_clock WHERE name='page_identities'").fetchone()[0]
    assert after_noop == before

    # Non-page file updates (even to thumb_blob_id) never bump page_identities when no deleted page shares the digest.
    with store.transaction() as c:
        c.execute("UPDATE bot_file_versions SET thumb_blob_id='blob-thumb-1' WHERE blob_id='blob-plain-1'")
        after_plain = c.execute("SELECT value FROM row_clock WHERE name='page_identities'").fetchone()[0]
    assert after_plain == before

    # A real change to a watched identity column on a page file still bumps the clock.
    with store.transaction() as c:
        c.execute(
            "INSERT INTO pages(file_id,created_at,updated_at) VALUES('file-plain-1',?,?)",
            (now, now),
        )
        page_before = c.execute("SELECT value FROM row_clock WHERE name='page_identities'").fetchone()[0]
    with store.transaction() as c:
        c.execute("UPDATE bot_file_versions SET poster_blob_id='blob-thumb-1' WHERE blob_id='blob-plain-1'")
        after_real = c.execute("SELECT value FROM row_clock WHERE name='page_identities'").fetchone()[0]
    assert after_real == page_before + 1

    # row_clock.ensure upgrades a legacy trigger missing the WHEN guard in place.
    with store.transaction() as c:
        c.execute("DROP TRIGGER row_clock_page_ids_bot_file_versions_update")
        c.execute(
            "CREATE TRIGGER row_clock_page_ids_bot_file_versions_update "
            "AFTER UPDATE OF file_id,blob_id,poster_blob_id,thumb_blob_id,digest,source_digest "
            "ON bot_file_versions BEGIN UPDATE row_clock SET value=value+1 WHERE name='page_identities'; END"
        )
        row_clock.ensure(c)
        sql = c.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='row_clock_page_ids_bot_file_versions_update'"
        ).fetchone()[0]
    assert "OLD.file_id IS NOT NEW.file_id" in sql and "EXISTS (SELECT 1 FROM pages" in sql
