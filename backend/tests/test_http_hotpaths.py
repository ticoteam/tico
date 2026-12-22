"""HTTP hotpath optimization proofs: guarded route indexing, O(1) display-name route classification,
cached local owner token reads, personal token fast dispatch, and N+1 batching in file_library,
thread_rail, and task_floor_routes."""

import contextlib
import json
import re
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from starlette.requests import Request
from starlette.routing import Match, Mount, Route as StarletteRoute

from backend import api_routing, hubdb as H, names, openapi_v2, pipeline_changes, request_guard
from backend.api_contract import api_v2
from backend.store import Problem, digest
from backend.tests.helpers.api import get, headers, post


def _scope_request(method, path, *, query="", root_path="", scope_type="http", route=None, app=None):
    scope = {
        "type": scope_type,
        "method": method,
        "path": path,
        "root_path": root_path,
        "query_string": query.encode(),
        "headers": [(b"host", b"tico.acme.example")],
    }
    if route is not None:
        scope["route"] = route
    if app is not None:
        scope["app"] = app
    if scope_type != "http":
        return SimpleNamespace(scope=scope)
    return Request(scope)


def _linear_matched_route(app, request):
    for route in app.router.routes:
        if getattr(route, "guard", None) is not None and route.matches(request.scope)[0] is Match.FULL:
            first = request_guard._first_full_match(app.router.routes, route, request.scope)
            return first if getattr(first, "guard", None) is not None else None
    return None


def _sample_paths(route):
    path = getattr(route, "path", None)
    if not isinstance(path, str):
        return ["/assets/app.js"]
    convertors = getattr(route, "param_convertors", {}) or {}
    path_format = getattr(route, "path_format", path)
    samples = []
    for path_fill in ("a/b/c", "single", ""):

        def _sub(match, fill=path_fill):
            name = match.group(1)
            conv = convertors.get(name)
            cname = type(conv).__name__
            if cname == "IntegerConvertor":
                return "42"
            if cname == "FloatConvertor":
                return "3.14"
            if cname == "UUIDConvertor":
                return "12345678-1234-5678-1234-567812345678"
            if cname == "PathConvertor":
                return fill
            return "sample1"

        rendered = re.sub(r"\{([^}]+)\}", _sub, path_format)
        if rendered not in samples:
            samples.append(rendered)
        if not any(type(c).__name__ == "PathConvertor" for c in convertors.values()):
            break
    return samples


def _trace_sql(api, monkeypatch, fn):
    store = api.app.state.store
    seen: list[str] = []

    def wrap(orig):
        @contextlib.contextmanager
        def borrowed(*args, **kwargs):
            with orig(*args, **kwargs) as c:
                c.set_trace_callback(seen.append)
                try:
                    yield c
                finally:
                    c.set_trace_callback(None)

        return borrowed

    with monkeypatch.context() as patched:
        patched.setattr(store, "read_transaction", wrap(store.read_transaction))
        patched.setattr(store, "read", wrap(store.read))
        result = fn()
    return result, seen


def test_matched_route_index_matches_linear_scan_on_every_app_route(api):
    app = api.app
    # Every route in create_app(), across all methods and sample paths, must resolve identically.
    tested = 0
    for route in app.router.routes:
        methods = tuple(sorted(route.methods)) if getattr(route, "methods", None) else ("GET", "POST")
        check_methods = tuple(dict.fromkeys((*methods, "GET", "POST", "HEAD")))
        for path in _sample_paths(route):
            for method in check_methods:
                req = _scope_request(method, path)
                assert request_guard.matched_route(app, req) is _linear_matched_route(app, req), (
                    method,
                    path,
                    getattr(route, "path", None),
                )
                tested += 1
    assert tested > 4000

    # Trailing newline, root_path, websocket scope, mount path, and unknown path stay exact.
    for method, path, root_path, stype in (
        ("GET", "/api/v2/team/icon\n", "", "http"),
        ("POST", "/api/v2/hooks/t1\n", "", "http"),
        ("GET", "/prefix/api/v2/team/icon", "/prefix", "http"),
        ("GET", "/assets/app.js", "", "http"),
        ("GET", "/nowhere/at/all", "", "http"),
        ("GET", "/api/v2/team/icon", "", "websocket"),
    ):
        req = _scope_request(method, path, root_path=root_path, scope_type=stype)
        assert request_guard.matched_route(app, req) is _linear_matched_route(app, req), (method, path, stype)

    # On the real app, precomputed earlier-route sets prune every non-overlapping route.
    index = request_guard._guarded_index(app)
    assert len(request_guard._guarded_routes(app)) == len(index.guarded)
    all_entries = [
        *index.static_by_method.values(),
        *(e for bucket in index.param_by_method_len.values() for e in bucket),
        *(e for bucket in index.fallback_by_method.values() for e in bucket),
    ]
    assert max(len(e.earlier) for e in all_entries) == 0


def test_matched_route_index_handles_shadowing_mounts_path_params_and_late_routes():
    app = FastAPI()
    made = api_routing.router()

    @made.get("/shadowed")
    def unguarded_first():
        return {}

    @made.get("/shadowed")
    @api_routing.guarded(public_auth="all")
    def guarded_second():
        return {}

    @made.get("/order/{item}")
    @api_routing.guarded(public_auth="sign_in")
    def guarded_param_first(item: str):
        return {}

    @made.get("/order/exact")
    @api_routing.guarded(public_auth="all")
    def guarded_static_second():
        return {}

    @made.get("/files/{rest:path}")
    @api_routing.guarded(public_auth="all")
    def guarded_wide(rest: str):
        return {}

    api_routing.include(app, made)
    # Add a mount and an any-method guarded StarletteRoute to cover fallback & Mount overlap paths.
    app.router.routes.insert(0, Mount("/mounted", app=FastAPI()))
    any_method_route = StarletteRoute("/mounted/sub", lambda request: None, methods=None)
    any_method_route.guard = api_routing.Guard(public_auth="all")
    app.router.routes.append(any_method_route)
    open_any = StarletteRoute("/wildcard-method", lambda request: None, methods=None)
    open_any.guard = api_routing.Guard(public_auth="all")
    app.router.routes.append(open_any)

    for method, path in (
        ("GET", "/shadowed"),
        ("GET", "/order/exact"),
        ("GET", "/order/other"),
        ("GET", "/files/a/b/c"),
        ("GET", "/mounted/sub"),
        ("POST", "/wildcard-method"),
        ("DELETE", "/wildcard-method"),
    ):
        req = _scope_request(method, path)
        assert request_guard.matched_route(app, req) is _linear_matched_route(app, req), (method, path)

    # Appending another route rebuilds the cached index.
    late = api_routing.router()

    @late.post("/late-open")
    @api_routing.guarded(public_auth="all")
    def late_open():
        return {}

    api_routing.include(app, late)
    req = _scope_request("POST", "/late-open")
    assert request_guard.matched_route(app, req) is _linear_matched_route(app, req)
    assert request_guard.matched_route(app, req).path == "/late-open"


def test_names_takes_names_matches_stable_path_on_every_app_route(api):
    app = api.app
    # Reset caches to verify O(1) lookup does not need to compile the giant stable_path regex.
    app.state.stable_path = None
    app.state.stable_route_match = None

    tasks_route = next(
        r for r in app.router.routes if getattr(r, "path", None) == "/api/v2/tasks" and "GET" in r.methods
    )
    assert names._takes_names(_scope_request("GET", "/api/v2/tasks", route=tasks_route, app=app)) is True
    assert getattr(app.state, "stable_path", None) is None  # resolved without compiling the giant alternation regex

    events_route = next(r for r in app.router.routes if getattr(r, "path", None) == "/api/v2/events")
    assert names._takes_names(_scope_request("GET", "/api/v2/events", route=events_route, app=app)) is False
    assert getattr(app.state, "stable_path", None) is None

    # Full parity check against stable_path(app) across every route in create_app().
    pat = openapi_v2.stable_path(app)
    checked = 0
    for route in app.router.routes:
        if not getattr(route, "methods", None):
            continue
        for path in _sample_paths(route):
            for method in sorted(route.methods):
                for query in ("", "count=1"):
                    req = _scope_request(method, path, query=query, route=route, app=app)
                    expected = method != "HEAD" and "count" not in req.query_params and pat.fullmatch(path) is not None
                    assert names._takes_names(req) is expected, (method, path, query, route.path)
                    checked += 1
    assert checked > 2500

    # Fallback paths: no route in scope, root_path set, trailing newline, and late include invalidation.
    assert names._takes_names(_scope_request("GET", "/api/v2/tasks", app=app)) is True
    nl_req = _scope_request("GET", "/api/v2/tasks\n", route=tasks_route, app=app)
    assert names._takes_names(nl_req) is (pat.fullmatch(nl_req.url.path) is not None)
    assert (
        names._takes_names(_scope_request("GET", "/sub/api/v2/tasks", root_path="/sub", route=tasks_route, app=app))
        is False
    )

    late = api_routing.router()

    @late.get("/api/v2/hotpath-late-probe", **api_v2("Team chart", "getHotpathLateProbe", "Probe"))
    def probe():
        return {}

    api_routing.include(app, late)
    late_route = app.router.routes[-1]
    assert names._takes_names(_scope_request("GET", "/api/v2/hotpath-late-probe", route=late_route, app=app)) is True


def test_local_token_caches_reads_reloads_on_change_and_rejects_bad_permissions(api, tmp_path, monkeypatch):
    auth = api.app.state.auth
    token_file = tmp_path / "owner.token"
    token_file.write_text("a" * 40 + "\n")
    token_file.chmod(0o600)
    monkeypatch.setattr(auth.settings, "local_owner_token_file", token_file)

    reads = 0
    orig_read_text = type(token_file).read_text

    def counted_read_text(self, *args, **kwargs):
        nonlocal reads
        if self == token_file:
            reads += 1
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(type(token_file), "read_text", counted_read_text)

    for _ in range(5):
        assert auth.local_token() == "a" * 40
    assert reads == 1

    # Changing content updates mtime/size and reloads immediately.
    token_file.write_text("b" * 48 + "\n")
    assert auth.local_token() == "b" * 48
    assert auth.local_token() == "b" * 48
    assert reads == 2

    # Weak permissions must be refused immediately even when content is cached.
    token_file.chmod(0o644)
    with pytest.raises(Problem) as bad_mode:
        auth.local_token()
    assert bad_mode.value.status == 500
    assert auth._local_token_cache is None

    # Restoring permissions re-reads cleanly.
    token_file.chmod(0o600)
    assert auth.local_token() == "b" * 48
    assert reads == 3

    # Missing file clears cache and raises 500.
    token_file.unlink()
    with pytest.raises(Problem) as missing:
        auth.local_token()
    assert missing.value.status == 500
    assert auth._local_token_cache is None


def test_personal_token_dispatch_skips_runner_agent_and_attempt_queries(api, monkeypatch):
    issued = post(api, "me/tokens", {"label": "hotpath-cli"})
    token = issued["token"]
    assert token.startswith("tico_pt_")

    who, sql = _trace_sql(
        api,
        monkeypatch,
        lambda: api.app.state.auth.authenticate({"authorization": f"Bearer {token}"}, "/api/v2/me", "GET"),
    )
    assert who.actor == "human:ana" and who.via_token is True
    assert not [s for s in sql if "FROM runners" in s]
    assert not [s for s in sql if "FROM agents" in s]
    assert not [s for s in sql if "FROM attempts" in s]
    assert any("FROM human_tokens" in s for s in sql)

    # Unknown tico_pt_ token is refused without hitting runners/agents/attempts either.
    def _bad():
        with pytest.raises(Problem) as err:
            api.app.state.auth.authenticate({"authorization": "Bearer tico_pt_" + "z" * 40}, "/api/v2/me", "GET")
        return err.value.status

    status, bad_sql = _trace_sql(api, monkeypatch, _bad)
    assert status == 401
    assert not [s for s in bad_sql if "FROM runners" in s or "FROM agents" in s or "FROM attempts" in s]

    # Non-prefixed personal token rows (e.g. legacy/test rows) still authenticate via fallback.
    legacy = "tok-legacy-secret-12345"
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO human_tokens(id,human,label,token_hash,created_at,created_by) VALUES(?,?,?,?,?,?)",
            ("tok-legacy-id", "ana", "legacy", digest(legacy), H.now(), "human:ana"),
        )
    fallback_who = api.app.state.auth.authenticate({"authorization": f"Bearer {legacy}"}, "/api/v2/me", "GET")
    assert fallback_who.actor == "human:ana" and fallback_who.via_token is True


def test_file_library_listing_batches_versions_activity_and_pins(api, monkeypatch):
    now = H.now()
    with api.app.state.store.transaction() as c:
        for i in range(12):
            fid = f"lib-batch-{i:02d}"
            c.execute(
                "INSERT INTO bot_files(id,bot_id,identity,locator,kind,title,mime,scope,current_version,state,"
                "archived,first_activity_at,last_activity_at) "
                "VALUES(?,?,?,?,?,?,?,?,1,'ready',0,?,?)",
                (
                    fid,
                    "ops",
                    f"tico:{fid}",
                    "tico_blob",
                    "report",
                    f"Report {i:02d}",
                    "text/markdown",
                    "public",
                    now,
                    now,
                ),
            )
            c.execute(
                "INSERT INTO blobs(id,owner,digest,size,name,content_type,created_at) "
                "VALUES(?,'bot:ops',?,128,?,'text/markdown',?)",
                (f"blob-{i:02d}", f"sha-{i:02d}", f"report-{i:02d}.md", now),
            )
            c.execute(
                "INSERT INTO bot_file_versions(file_id,version,blob_id,digest,name,size,mime,actor,created_at) "
                "VALUES(?,1,?,?,?,128,'text/markdown','bot:ops',?)",
                (fid, f"blob-{i:02d}", f"sha-{i:02d}", f"report-{i:02d}.md", now),
            )
            c.execute(
                "INSERT INTO bot_file_activity(file_id,version,actor,action,created_at) VALUES(?,1,'bot:ops','created',?)",
                (fid, now),
            )
            c.execute(
                "INSERT INTO pins(id,place,item,position,made_by,created_at) VALUES(?,'bot:ops',?,?, 'human:ana', ?)",
                (f"pin-{i:02d}", f"page:{fid}", i, now),
            )

    # Warm one-time table metadata checks.
    get(api, "files?limit=5")

    body, sql = _trace_sql(api, monkeypatch, lambda: get(api, "files?limit=20"))
    by_id = {f["id"]: f for f in body["files"]}
    for i in range(12):
        row = by_id[f"lib-batch-{i:02d}"]
        assert row["version"] == 1
        assert row["actor"] == "bot:ops"
        assert row["action"] == "created"
        assert row["pins"] == ["bot:ops"]

    per_row_version_qs = [s for s in sql if "FROM bot_file_versions WHERE file_id=" in s]
    per_row_activity_qs = [s for s in sql if "FROM bot_file_activity WHERE file_id=" in s]
    batched_version_qs = [s for s in sql if "FROM bot_file_versions v JOIN bot_files f" in s]
    batched_activity_qs = [s for s in sql if "FROM bot_file_activity WHERE id IN" in s]
    per_row_pin_qs = [s for s in sql if "FROM pins WHERE item=" in s]
    batched_pin_qs = [s for s in sql if "FROM pins WHERE item IN" in s]
    assert not per_row_version_qs, per_row_version_qs
    assert not per_row_activity_qs, per_row_activity_qs
    assert not per_row_pin_qs, per_row_pin_qs
    assert len(batched_version_qs) == 1, batched_version_qs
    assert len(batched_activity_qs) == 1, batched_activity_qs
    assert len(batched_pin_qs) == 1, batched_pin_qs
    # Filtering by bot resolves the bot inside the same read snapshot and returns its files.
    by_bot = get(api, "files?bot=ops&limit=20")
    assert len([f for f in by_bot["files"] if f["id"].startswith("lib-batch-")]) == 12


def test_thread_rail_browse_archived_and_catch_up_batch_queries(api, monkeypatch):
    browse_ids = []
    for i in range(8):
        made = post(api, "threads", {"title": f"Open topic {i:02d}", "audience": "company"}, token="ben-test")
        browse_ids.append(made["id"])

    arch_ids = []
    for i in range(6):
        made = post(api, "threads", {"title": f"Archived topic {i:02d}", "audience": "company"})
        r = api.patch(f"/api/v2/threads/{made['id']}", json={"archived": True}, headers=headers())
        assert r.status_code == 200, r.text
        arch_ids.append(made["id"])

    # Create a thread with 6 @ana mentions (3 read, 3 unread) so catch-up exercises _new_messages attention batching.
    att_root = post(api, "threads", {"title": "Attention root", "audience": "company"}, token="ben-test")["id"]
    for seq in range(1, 7):
        post(api, f"threads/{att_root}/messages", {"text": f"@ana check item {seq}"}, token="ben-test")
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO thread_followers(id,thread_id,actor,following,notify,reason,last_read_seq,created_at,updated_at) "
            "VALUES('tf-att',?,'human:ana',1,'live','manual',3,?,?) "
            "ON CONFLICT(thread_id,actor) DO UPDATE SET last_read_seq=3",
            (att_root, H.now(), H.now()),
        )

    # Warm one-time schema/metadata caches.
    get(api, "threads/browse?limit=5")
    get(api, "threads/archived?limit=5")

    browse_body, browse_sql = _trace_sql(api, monkeypatch, lambda: get(api, "threads/browse?limit=20"))
    browse_found = {t["id"] for t in browse_body["threads"]}
    assert set(browse_ids).issubset(browse_found)
    browse_member_qs = [s for s in browse_sql if "FROM thread_members WHERE thread_id=" in s]
    assert not browse_member_qs, browse_member_qs

    arch_body, arch_sql = _trace_sql(api, monkeypatch, lambda: get(api, "threads/archived?limit=20"))
    arch_found = {t["id"] for t in arch_body["threads"]}
    assert set(arch_ids).issubset(arch_found)
    arch_member_qs = [s for s in arch_sql if "FROM thread_members WHERE thread_id=" in s]
    assert not arch_member_qs, arch_member_qs

    cu_body, cu_sql = _trace_sql(api, monkeypatch, lambda: get(api, "threads/catch-up?limit=20"))
    att_card = next(it for it in cu_body["items"] if it["thread"]["id"] == att_root)
    assert len(att_card["messages"]) == 6
    assert not [s for s in cu_sql if "WHERE s.id=" in s and "AND m.id=" in s]
    assert not [s for s in cu_sql if "SELECT * FROM messages WHERE id=" in s]
    assert any("WHERE m.id IN (" in s for s in cu_sql)


def test_pipeline_log_deduplicates_save_sentence_and_batches_actors_and_stages(api, monkeypatch):
    now = H.now()
    pid = "pipe-hotpath"
    with api.app.state.store.transaction() as c:
        c.execute(
            "INSERT INTO pipelines(id,name,prefix,created_at,updated_at) VALUES(?,'Launch','LNCH',?,?)",
            (pid, now, now),
        )
        c.execute(
            "INSERT INTO stages(id,pipeline_id,name,position,kind,side,created_at,updated_at) "
            "VALUES('st-1',?,'Review',0,'work',0,?,?)",
            (pid, now, now),
        )
        c.execute(
            "INSERT INTO stages(id,pipeline_id,name,position,kind,side,created_at,updated_at) "
            "VALUES('st-2',?,'Ship',1,'work',0,?,?)",
            (pid, now, now),
        )
    task = post(api, "tasks", {"owner": "ana", "title": "Ship widgets", "body": "Body", "pipeline": pid})
    tid = task["id"]
    with api.app.state.store.transaction() as c:
        for i, actor in enumerate(("human:ana", "human:ben", "human:cara", "bot:ops")):
            c.execute(
                "INSERT INTO visits(id,task_id,stage_id,entered_at,entered_how,left_at,how,by_id,why) "
                "VALUES(?,?, 'st-1', ?, 'new', ?, 'pushed_past', ?, 'ready')",
                (f"v-log-{i}", tid, now, now, actor),
            )
        for i in range(3):
            c.execute(
                "INSERT INTO snoozes(id,task_id,by_id,why,created_at,until_at,ended_at) "
                "VALUES(?,?,'bot:ops','waiting',?,NULL,?)",
                (f"z-log-{i}", tid, now, now if i < 2 else None),
            )
        for i in range(4):
            c.execute(
                "INSERT INTO events(actor,action,target,detail,created_at) VALUES('human:ana','pipeline.save',?,?,?)",
                (pid, json.dumps({"version": i + 1, "changes": {"name": ["Old", f"Launch {i}"]}}), now),
            )
        for i in range(4):
            c.execute(
                "INSERT INTO events(actor,action,target,detail,created_at) VALUES('keeper','pipeline.save',?,?,?)",
                (pid, json.dumps({"version": 10 + i, "newer_preset_text": ["st-1/check", "p/goal"]}), now),
            )
        c.execute(
            "INSERT INTO stage_rules(id,pipeline_id,name,stages,event,then_do,created_by,created_at,updated_at) "
            "VALUES('r-log-1',?,'Fast check','[\"st-1\"]','enter','notify','human:ana',?,?)",
            (pid, now, now),
        )
        c.execute(
            "INSERT INTO events(actor,action,target,detail,created_at) VALUES('human:ana','pipeline.rule',?,?,?)",
            (
                pid,
                json.dumps(
                    {"rule": "r-log-1", "name": "Fast check", "stages": ["st-1"], "changes": {"added": [None, True]}}
                ),
                now,
            ),
        )

    sentence_calls = 0
    orig_sentence = pipeline_changes.sentence

    def counted_sentence(*args, **kwargs):
        nonlocal sentence_calls
        sentence_calls += 1
        return orig_sentence(*args, **kwargs)

    monkeypatch.setattr(pipeline_changes, "sentence", counted_sentence)

    body, sql = _trace_sql(api, monkeypatch, lambda: get(api, f"pipelines/{pid}/log"))
    lines = body["log"]
    assert len(lines) == 16
    assert sentence_calls == 4  # called once per non-preset pipeline.save, never twice
    assert any("updated check wording to the new default on Review and the goal" in line["text"] for line in lines)
    assert any("renamed the pipeline Old to Launch 0" in line["text"] for line in lines)
    assert any("added the rule Fast check on Review" in line["text"] for line in lines)
    assert not [s for s in sql if "SELECT target_id FROM stage_rules WHERE id=" in s]
    assert len([s for s in sql if "SELECT id,name FROM stages WHERE pipeline_id=" in s]) == 1
    assert any("SELECT id, name FROM humans WHERE id IN" in s for s in sql)
    assert any("SELECT id, slug, display_name FROM bots WHERE id IN" in s for s in sql)


def test_a_pipelines_feeds_ask_who_may_read_only_of_the_tasks_they_reach(api, monkeypatch):
    with api.app.state.store.read() as c:
        pid = c.execute("SELECT id FROM pipelines LIMIT 1").fetchone()[0]
    for feed in ("events", "events?kind=move", "visits", "log"):
        _, sql = _trace_sql(api, monkeypatch, lambda feed=feed: get(api, f"pipelines/{pid}/{feed}"))
        joined = [s for s in sql if "JOIN tasks t ON" in s]
        assert joined, feed
        with api.app.state.store.read() as c:
            for statement in joined:
                plan = [str(row[-1]) for row in c.execute("EXPLAIN QUERY PLAN " + statement)]
                assert not [step for step in plan if step.startswith("SCAN tasks")], (feed, plan)
