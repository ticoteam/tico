"""The flight recorder (backend/flight.py): what it aggregates is right, only owners and admins read it, it forgets on
schedule, it catches a stalled event loop in the act, the start record holds no secret, and a caller that hangs up is no
server error."""

import json
import logging
import sqlite3
import threading
import time
from contextlib import closing, contextmanager
from types import SimpleNamespace

import httpx
import pytest
import yaml
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from backend import code_hash, diagnostics, flight, flight_file, releases
from backend.app import create_app
from backend.auth import Identity
from backend.config import Settings
from backend.store import H, Store
from backend.tests.helpers.statement_scope import belongs, measuring
from backend.tests.helpers.wait import wait_for

MINUTE = 1_700_000_040


@pytest.fixture(scope="module")
def initialized(tmp_path_factory, request):
    """One initialized database per worker for this module, which each `store` copies: the copy's initialize only
    checks the schema where an empty path builds it (~3 s). Off unless --api-database-snapshots, and off with
    --fresh-api-databases, like conftest's api_database."""
    if request.config.getoption("--fresh-api-databases") or not request.config.getoption("--api-database-snapshots"):
        return None
    folder = tmp_path_factory.mktemp("flight-schema")
    template = Store(Settings(db_path=folder / "hub.db", registry_dir=folder), flight.Recorder())
    template.initialize()
    template.close()
    return folder / "hub.db"


@pytest.fixture
def store(tmp_path, initialized):
    if initialized is not None:
        with closing(sqlite3.connect(initialized)) as source, closing(sqlite3.connect(tmp_path / "hub.db")) as target:
            source.backup(target)
    s = Store(Settings(db_path=tmp_path / "hub.db", registry_dir=tmp_path), flight.Recorder())
    s.initialize()
    return s


def test_requests_and_sql_are_aggregated_per_minute_route_and_caller(store):
    rec = store.recorder
    for ms in [10] * 18 + [900, 1500]:
        rec.request("GET /api/v2/tasks", "bot", 200, ms, 100, "bot:finance", [30, 80, 12])
    rec.request("GET /api/v2/tasks", "human", 503, 5, 10, "human:ana")
    with store.transaction() as c:
        c.execute("SELECT * FROM tasks WHERE id='x1'").fetchall()
        c.execute("SELECT * FROM tasks WHERE id='y22'").fetchone()
        # Rows fetched after the first count toward the statement's one sample, however they are read.
        many = "WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM n WHERE x<?) SELECT x FROM n"
        assert sum(x for (x,) in c.execute(many, (200_000,))) == 200_000 * 200_001 // 2
        c.execute(many, (3,)).fetchmany(2)
    rec.drain(MINUTE)
    taken = rec.take(MINUTE)
    with flight.tables(store, write=True) as c:
        flight.write(c, taken)
        rows = {r["caller"]: dict(r) for r in c.execute("SELECT * FROM flight_requests")}
        slow = c.execute("SELECT route,caller,actor,status,sql_ms,wait_ms,queries FROM flight_slow").fetchall()
        shapes = {r[0]: r[1] for r in c.execute("SELECT fingerprint,n FROM flight_sql")}
        process = c.execute("SELECT requests,txns FROM flight_process").fetchone()
        rows_ms = c.execute("SELECT total_ms FROM flight_sql WHERE fingerprint LIKE 'WITH RECURSIVE%'").fetchone()[0]
    bot = rows["bot"]
    assert (bot["n"], bot["errors"], bot["bytes"], bot["max_ms"]) == (20, 0, 2000, 1500)
    assert 10 <= bot["p50"] <= 12.5 and 900 <= bot["p95"] <= 1500
    assert rows["human"]["errors"] == 1
    assert [tuple(r) for r in slow] == [("GET /api/v2/tasks", "bot", "bot:finance", 200, 30, 80, 12)]
    # Literals are folded: two lookups are one query shape, and no value is kept.
    assert shapes["SELECT * FROM tasks WHERE id='?'"] == 2 and not any("x1" in fp for fp in shapes)
    assert shapes[flight.fingerprint(many)] == 2 and rows_ms > 5
    assert process["requests"] == 21 and process["txns"] >= 1


def test_a_slow_request_names_its_costliest_statements_and_keeps_no_values(store, monkeypatch):
    """A slow page's sample says where its SQL time went: its costliest statement shapes, repeats folded into one with
    their count, values never kept. A request past STATEMENT_KEYS distinct texts still counts every statement."""
    monkeypatch.setattr(flight, "STATEMENT_KEYS", 3)
    rec = store.recorder
    many = "WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM n WHERE x<?) SELECT sum(x) FROM n"
    with store.read() as c:  # a pooled connection, opened before the request
        cost, token = flight.request_started("GET", None)
        try:
            c.execute(many, (3_000_000,)).fetchone()
            for task in ("secret-a", "secret-b", "secret-c", "secret-d"):
                c.execute(f"SELECT * FROM tasks WHERE id='{task}'").fetchall()
        finally:
            flight.request_finished(token)
    assert cost[2] == 5 and len(cost[3]) == 3
    rec.request("GET /api/status", "human", 200, 1500, 10, "human:ana", cost, "token:tico")
    rec.request("GET /api/status", "human", 200, 1600, 10, "human:ana", [900.0, 0.0, 40])  # an older-shaped cost
    rec.drain(MINUTE)
    taken = rec.take(MINUTE)
    with flight.tables(store, write=True) as c:
        flight.write(c, taken)
        slow = flight.view(c, minutes=10, sections={"slow"}, now=int(time.time()) + 60)["slow"]
    named = next(r for r in slow if r.get("top"))
    assert [t["sql"] for t in named["top"]][0] == flight.fingerprint(many)
    assert {"sql": "SELECT * FROM tasks WHERE id='?'", "n": 2, "ms": named["top"][1]["ms"]} in named["top"]
    assert "secret" not in json.dumps(slow) and sum(1 for r in slow if "top" not in r) == 1
    # The flight file, which a stalled server still writes, carries the same names.
    filed = rec.pop_slow()
    assert [r["top"] for r in filed if "top" in r] == [named["top"]]
    # And says how the person reached the server, so a burst can be traced to the assistant or script behind it.
    assert [r.get("client") for r in filed] == ["token:tico", None]


def test_a_slow_samples_parts_reach_the_database_view_and_file_queue(store):
    rec = store.recorder
    rec.request(
        "GET /api/v2/threads/catch-up", "human", 200, 1500, 10, "human:ben", [9.0, 0.0, 3, {}, {"walk": 1200.4}]
    )
    rec.request("GET /api/v2/tasks", "human", 200, 1600, 10, "human:ben", [9.0, 0.0, 3, {}])
    taken = rec.take(MINUTE)
    with flight.tables(store, write=True) as c:
        flight.write(c, taken)
        slow = flight.view(c, minutes=10, sections={"slow"}, now=int(time.time()) + 60)["slow"]

    for rows in (slow, rec.pop_slow()):
        by_route = {row["route"]: row for row in rows}
        assert by_route["GET /api/v2/threads/catch-up"]["parts"] == {"walk": 1200.4}
        assert "parts" not in by_route["GET /api/v2/tasks"]


def test_a_client_is_a_known_program_and_version_never_what_a_person_wrote():
    person = Identity("human:ana", "human")
    token = Identity("human:ana", "human", via_token=True, token_label="Ana's laptop")
    runner = Identity("runner:one", "runner")
    assert flight.client_of(person, "Mozilla/5.0 (Macintosh) Chrome/143.0") == "web"
    assert flight.client_of(token, "Tico-Client/0.2.1") == "token:tico/0.2.1"
    assert flight.client_of(runner, "Tico-Client/0.2.1") == "runner/0.2.1"
    assert flight.client_of(Identity("bot:ops", "bot"), "Tico-Client/0.2.1") == "tico/0.2.1"
    assert flight.client_of(token, "Mozilla/5.0 (Ana) BotDesk/1.4 Chrome/143.0") == "token:bot-desk/1.4"
    assert flight.client_of(token, "python-requests/2.32.3") == "token:python/2.32.3"
    assert flight.client_of(Identity("human:ana", "owner", via="assistant"), "Tico-Client/0.2.1") == (
        "assistant:tico/0.2.1"
    )
    # A header a caller filled with something of their own leaves none of it behind.
    assert flight.client_of(token, "ana-example/tk_secret") == "token:other"
    assert flight.client_of(token, "Tico-Client/tk_secret") == "token:tico"
    assert flight.client_of(token) == "token:" and flight.client_of(None) == ""


def test_answers_of_400_and_over_are_counted_by_status_and_client(store, monkeypatch):
    """One event a minute holds the counts, so a request adds no write; new kinds past the cap go in one row."""
    monkeypatch.setattr(flight, "ERROR_KEYS", 3)
    rec = store.recorder
    for status, client, n in ((200, "", 5), (404, "web", 2), (429, "token:python/2.32.3", 4), (503, "web", 1)):
        for _ in range(n):
            rec.request("GET /api/v2/tasks", "human", status, 5, 10, "human:ana", None, client)
    rec.request("GET /api/v2/tasks", "bot", 403, 5, 10, "bot:ops", None, "tico/0.2.1")
    rec.request("GET /api/v2/tasks", "bot", 409, 5, 10, "bot:ops", None, "tico/0.2.1")
    taken = rec.take(MINUTE)
    assert [kind for _, kind, _ in taken["events"]] == ["error_answers"]
    assert "human:ana" not in json.dumps(taken["events"])
    with flight.tables(store, write=True) as c:
        flight.write(c, taken)
        read = lambda **kw: flight.view(c, since=MINUTE, sections={"requests", "events"}, **kw)  # noqa: E731
        every, people = read(), read(caller="human")
    rows = [(r["route"], r["caller"], r["client"], r["status"], r["n"]) for r in every["requests"]["error_answers"]]
    assert rows == [
        ("GET /api/v2/tasks", "human", "token:python/2.32.3", 429, 4),
        ("GET /api/v2/tasks", "human", "web", 404, 2),
        ("(other)", "", "", 0, 2),
        ("GET /api/v2/tasks", "human", "web", 503, 1),
    ]
    assert [r["status"] for r in people["requests"]["error_answers"]] == [429, 404, 503]
    assert every["requests"]["errors"] == 1 and every["events"]["recent"] == []


def test_a_refused_request_is_recorded_with_the_program_that_sent_it(tmp_path):
    ended = []
    app = FastAPI()
    app.state.timing = SimpleNamespace(begin=lambda: None, end=lambda *a: ended.append(a))
    flight.install_middleware(app, None)
    with TestClient(app) as api:
        api.get("/api/none", headers={"User-Agent": "Tico-Client/0.2.1"})
    assert ended[0][4] == 404 and ended[0][-1] == "tico/0.2.1"


def test_a_stall_behind_the_write_lock_reaches_the_file_and_the_summary(store, capsys):
    """The write lock is held elsewhere, a writer waits for it, the event loop stops waking: the stall is in the file
    (class `lock`, with the waiting thread's stack) and in the recorder's own database, whose lock the server's held
    lock does not touch, and the summary reads it from the file alone."""
    folder = store.settings.db_path.parent / "flight"
    sampler = flight.Flight(store.recorder, store, store.settings, folder=folder, stall_s=0.05, db_wait=0.05)
    sampler.file.start()
    holder = sqlite3.connect(str(store.settings.db_path), isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")

    def write():
        with store.transaction():
            pass

    waiter = threading.Thread(target=write, name="tico-writer", daemon=True)
    try:
        waiter.start()
        wait_for(lambda: store.recorder.waiting, "the writer reached the write lock", seconds=5)
        sampler.step()
        # The window opens at that first sample, and the writer waits on the lock all through it. Both are moved 0.1 s
        # back (as the beat is below), so the window holds that much lock time to classify without waiting it out.
        (first,) = sampler.usage.ring
        sampler.usage.ring[0] = (first[0] - 0.1, *first[1:])
        for token, started in list(store.recorder.waiting.items()):
            store.recorder.waiting[token] = started - 0.1
        store.recorder.beat = time.monotonic() - 1
        stall = sampler.step()
        assert stall["class"] == "lock" and stall["threads"]["busy"] and sampler.db_failed == 0
        store.recorder.beat = time.monotonic()
        sampler.step()
        sampler.file.close()
    finally:
        holder.execute("ROLLBACK")
        holder.close()
        waiter.join(timeout=5)
    out = flight_file.summary(folder, 600)
    found = out["stalls"][0]
    assert found["class"] == "lock" and not found["ongoing"] and found["usage"]["lock_ms"] > 0
    assert any("tico-writer" == t["thread"] and any("begin" in f for f in t["stack"]) for t in found["threads"])
    assert flight.main(["summary", "--since", "10m", "--dir", str(folder)]) == 0
    assert "class=lock" in capsys.readouterr().out


def test_a_full_buffer_counts_what_it_drops(monkeypatch):
    monkeypatch.setattr(flight, "BUFFER", 3)
    rec = flight.Recorder()
    for _ in range(5):
        rec.query("SELECT 1", 0.1)
    rec.drain(MINUTE)
    assert rec.take(MINUTE)["process"][-1] == 2 and rec.take(MINUTE)["process"][-1] == 0


def test_table_sizes_are_reused_for_a_day_even_after_a_restart(store, monkeypatch):
    with store.transaction() as c:
        c.execute("CREATE TABLE size_fixture(created_at INTEGER, payload BLOB)")
        # Large enough to appear in the top 40 alongside the initialized schema's tables/indexes.
        c.execute("INSERT INTO size_fixture VALUES(?, zeroblob(?))", (MINUTE, 128 * 1024))
    monkeypatch.setattr(flight, "BIG", {**flight.BIG, "size_fixture": "created_at"})
    sizing, dbstat = [], []  # the size pass's statements, and any that walk pages with dbstat
    read = store.read

    @contextmanager
    def traced_read():
        with read() as c:

            def trace(sql):
                if not belongs(sizing):
                    return  # another thread's statement is not the size pass's
                if "dbstat" in sql:
                    dbstat.append(sql)
                if sql.startswith(("PRAGMA table_info", "PRAGMA index_info")):
                    sizing.append((sql, c.in_transaction))

            c.set_trace_callback(trace)
            try:
                yield c
            finally:
                c.set_trace_callback(None)

    monkeypatch.setattr(store, "read", traced_read)

    sampler = flight.Flight(store.recorder, store, store.settings)
    with measuring(sizing):
        sampler.size_db(MINUTE)
    with flight.tables(store) as c:
        first = flight._db(c, MINUTE)
    assert first["objects"]["size_fixture"] > 0
    one_pass = len(sizing)  # one short read per table and its indexes, so many statements make one pass
    assert one_pass > 1
    with store.transaction() as c:
        c.execute("INSERT INTO size_fixture VALUES(?, zeroblob(?))", (MINUTE + 1, 256 * 1024))
    with measuring(sizing):
        sampler.size_db(MINUTE + 3600)
    # A new recorder must use the persisted sample rather than repeat the scan on each restart.
    sampler = flight.Flight(store.recorder, store, store.settings)
    with measuring(sizing):
        sampler.size_db(MINUTE + 7200)
    with flight.tables(store) as c:
        reused = flight._db(c, MINUTE + 7200)
    assert len(sizing) == one_pass
    assert reused["objects"] == first["objects"] and reused["objects_at"] == MINUTE
    assert reused["at"] == (MINUTE + 7200) // 3600 * 3600
    assert reused["rows"]["size_fixture"] == 2 and reused["oldest"]["size_fixture"] == MINUTE

    with measuring(sizing):
        sampler.size_db(MINUTE + 86400)
    with flight.tables(store) as c:
        refreshed = flight._db(c, MINUTE + 86400)
        assert [r[0] for r in c.execute("SELECT name FROM pragma_table_info('flight_db')")] == [
            "created_at",
            "bytes",
            "wal_bytes",
            "free_bytes",
            "detail",
        ]
    assert len(sizing) == 2 * one_pass
    assert refreshed["objects_at"] == MINUTE + 86400
    assert refreshed["objects"]["size_fixture"] > first["objects"]["size_fixture"]
    assert not dbstat and all(not in_transaction for _, in_transaction in sizing)


def test_owners_admins_and_bots_read_the_metrics(tmp_path):
    registry = tmp_path / "registry"
    registry.mkdir()
    (registry / "hub-access.yaml").write_text(
        yaml.safe_dump({"owner": "ana@acme.example", "bot_admins": ["ben@acme.example"]})
    )
    app = create_app(
        Settings(
            db_path=tmp_path / "hub.db",
            registry_dir=registry,
            flight_recorder=True,
            test_identities={
                "ana-test": Identity("human:ana", "owner", "ana@acme.example"),
                "ben-test": Identity("human:ben", "human", "ben@acme.example"),
                "cara-test": Identity("human:cara", "human", "cara@acme.example"),
                "qa-test": Identity("bot:qa", "bot", agent="hermes"),
                "runner-test": Identity("runner:r1", "runner", runner_id="r1"),
            },
        )
    )
    with TestClient(app) as client:
        with app.state.store.transaction() as c:
            H.sync_registry(
                c,
                {"qa": {"name": "QA", "status": "active"}},
                {"people": [{"id": p, "email": p + "@acme.example"} for p in ("ana", "ben", "cara")]},
            )
            c.execute(
                "INSERT INTO agents(bot,harness,token_hash,created_at,created_by) VALUES('qa','hermes','x',?,'human:ana')",
                (H.now(),),
            )

        def get(token, path="/api/v2/system/metrics"):
            return client.get(path, headers={"Authorization": "Bearer " + token})

        response = get("ana-test", "/api/v2/health")
        assert response.status_code == 200
        assert 'sql;dur=' in response.headers['server-timing'] and 'wait;dur=' in response.headers['server-timing']
        rec = app.state.flight
        rec.drain()
        taken = rec.take(int(time.time() // 60 * 60) - 120)
        with flight.tables(app.state.store, write=True) as c:
            flight.write(c, taken)
        # A request's SQL time reaches its route's row through the threads it ran on (the file's per-route copy).
        health = [r for r in taken["file"][1]["routes"] if r["route"] == "GET /api/v2/health"]
        assert health and health[0]["sql_ms"] > 0 and health[0]["bytes_max"] > 0

        # The start event comes from the recorder's thread; on a busy machine it lands after the first requests.
        def started():
            with flight.tables(app.state.store) as c:
                return flight.last_start(c)

        wait_for(started, "the recorder's start event reached the flight table", seconds=10, every=0.05)
        assert get("cara-test").status_code == 403 and get("runner-test").status_code in (401, 403)
        with flight.tables(app.state.store, write=True) as c:
            c.execute(
                "INSERT INTO flight_slow(created_at,route,caller,actor,ms,bytes,status) VALUES(?,?,?,?,?,?,?)",
                (int(time.time()), "GET /api/v2/tasks", "human", "human:cara", 1500, 10, 200),
            )
        slow = get("qa-test", "/api/v2/system/metrics?section=slow")
        assert slow.status_code == 200 and slow.json()["slow"][0]["ms"] == 1500
        assert "actor" not in slow.json()["slow"][0]
        assert get("ben-test").status_code == 200
        body = get("ana-test").json()
        routes = {r["route"]: r for r in body["requests"]["routes"]}
        assert routes["GET /api/v2/health"]["callers"].get("human", 0) >= 1
        assert body["sql"]["queries"] and body["events"]["start"]["version"]
        assert set(get("ana-test", "/api/v2/system/metrics?section=slow").json()) == {"since", "now", "minutes", "slow"}
        window = get("ana-test", "/api/v2/system/metrics?section=requests&since=100&until=160&routes=3").json()
        assert (window["since"], window["until"], window["requests"]["n"]) == (100, 160, 0)
        assert get("ana-test", "/api/v2/system/metrics?since=160&until=100").status_code == 422
        # The live server recorded all of it in its own file: the server's database has no recorder table at all.
        with app.state.store.read() as c:
            assert c.execute("SELECT name FROM sqlite_master WHERE name LIKE 'flight%'").fetchall() == []


def test_a_client_that_hangs_up_during_the_body_read_is_a_499_not_a_5xx(tmp_path, caplog):
    """A disconnect during body read returns 499 without a request error or a 5xx count."""
    registry = tmp_path / "registry"
    registry.mkdir()
    (registry / "hub-access.yaml").write_text(yaml.safe_dump({"owner": "ana@acme.example"}))
    app = create_app(
        Settings(
            db_path=tmp_path / "hub.db",
            registry_dir=registry,
            flight_recorder=True,
            test_identities={"ana-test": Identity("human:ana", "owner", "ana@acme.example")},
        )
    )

    def boom():
        raise RuntimeError("a real handler failure")

    app.router.routes.insert(0, APIRoute("/api/v2/test-boom", boom, methods=["GET"]))
    statuses = []
    end = app.state.timing.end

    def recorded(route, auth_ms, total_ms, caller="anonymous", status=200, *rest):
        statuses.append((route, status))
        return end(route, auth_ms, total_ms, caller, status, *rest)

    app.state.timing.end = recorded

    async def hang_up():
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/api/v2/tasks",
            "raw_path": b"/api/v2/tasks",
            "root_path": "",
            "query_string": b"",
            "headers": [
                (b"host", b"testserver"),
                (b"authorization", b"Bearer ana-test"),
                (b"content-type", b"application/json"),
                (b"content-length", b"100"),
            ],
            "client": ("testclient", 50000),
            "server": ("testserver", 80),
            "state": {},
            "extensions": {},
        }
        parts = iter([{"type": "http.request", "body": b'{"title": "half', "more_body": True}])
        sent = []

        async def receive():
            return next(parts, {"type": "http.disconnect"})

        async def send(message):
            sent.append(message)

        request_errors = []
        request_thread = threading.get_ident()

        def observe_request_errors(record):
            if record.name == "tico.request" and record.thread == request_thread:
                request_errors.append(record.getMessage())
            return True

        # Request errors go straight to the ring, which also collects warnings from the rest of the server.
        diagnostics.RING.addFilter(observe_request_errors)
        try:
            await app(scope, receive, send)
        finally:
            diagnostics.RING.removeFilter(observe_request_errors)
        return sent, request_errors

    with TestClient(app, raise_server_exceptions=False) as client:
        with app.state.store.transaction() as c:
            H.sync_registry(c, {}, {"people": [{"id": "ana", "email": "ana@acme.example"}]})
        caplog.set_level(logging.INFO, logger="tico.request")
        rec = app.state.flight
        rec.drain()
        rec.take(0)
        caplog.clear()
        sent, request_errors = client.portal.call(hang_up)
        assert statuses == [("POST unmatched", 499)]
        assert [m["status"] for m in sent if m["type"] == "http.response.start"] == [499]
        assert request_errors == []
        assert [(r.levelno, r.getMessage(), r.exc_info) for r in caplog.records if r.name == "tico.request"] == [
            (logging.INFO, "POST request: the client disconnected before its body was read", None)
        ]
        rec.drain()
        routes = {r["route"]: r for r in rec.take(0)["file"][1]["routes"]}
        assert routes["POST unmatched"]["n"] == 1 and routes["POST unmatched"]["errors"] == 0

        statuses.clear()
        assert client.get("/api/v2/health", headers={"Authorization": "Bearer ana-test"}).status_code == 200
        assert client.get("/api/v2/test-boom", headers={"Authorization": "Bearer ana-test"}).status_code == 500
        assert statuses == [("GET /api/v2/health", 200), ("GET /api/v2/test-boom", 500)]
        rec.drain()
        routes = {r["route"]: r for r in rec.take(0)["file"][1]["routes"]}
        assert routes["GET /api/v2/health"]["errors"] == 0 and routes["GET /api/v2/test-boom"]["errors"] == 1


def test_a_window_reads_only_its_own_minutes(store):
    """The load gate (bench/load_gate) reads its steady window, not the ramp before it or the cool-down after."""
    t0 = 1_800_000_000 // 60 * 60
    with flight.tables(store, write=True) as c:
        for i, ms in enumerate((4000, 10, 3000)):  # ramp, steady, after
            hist = {}
            flight._add(hist, ms)
            for route in ("GET /api/v2/tasks", "GET /api/v2/needs-you"):
                c.execute(
                    "INSERT INTO flight_requests VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (t0 + 60 * i, 60, route, "human", 1, 0, 5, ms, ms, ms, ms, json.dumps(hist)),
                )
            c.execute(
                "INSERT INTO flight_process(created_at,cpu,wait_max,hold_max,hold_p95) VALUES(?,?,?,?,?)",
                (t0 + 60 * i, 90 - i, ms, ms, ms / 2),
            )
        out = flight.view(c, sections=("requests", "process"), now=t0 + 600, since=t0 + 60, until=t0 + 120, routes=1)
        whole = flight.view(c, sections=("requests",), now=t0 + 600, since=t0)
    assert out["since"] == t0 + 60 and out["until"] == t0 + 120
    assert out["requests"]["n"] == 2 and out["requests"]["p95"] < 15 and len(out["requests"]["routes"]) == 1
    assert (out["process"]["cpu_max"], out["process"]["wait_max"], out["process"]["hold_p95"]) == (89, 10, 5)
    assert whole["requests"]["n"] == 6 and whole["requests"]["p95"] >= 3000 and len(whole["requests"]["routes"]) == 2


def test_minutes_become_hours_and_old_rows_go(store):
    now = 1_800_000_000
    old = now - 3 * 86400
    hour = old // 3600 * 3600
    with flight.tables(store, write=True) as c:
        for i, ms in enumerate((10, 20, 4000)):
            hist = {}
            flight._add(hist, ms)
            c.execute(
                "INSERT INTO flight_requests VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (hour + 60 * i, 60, "GET /api/v2/tasks", "bot", 1, 0, 5, ms, ms, ms, ms, json.dumps(hist)),
            )
        c.execute(
            "INSERT INTO flight_requests VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (now - 15 * 86400, 3600, "GET /x", "bot", 1, 0, 0, 1, 1, 1, 1, "{}"),
        )
        c.execute("INSERT INTO flight_slow(created_at,route) VALUES(?,?)", (now - 15 * 86400, "GET /x"))
        c.execute("INSERT INTO flight_sql VALUES(?,?,?,?,?,?,?)", (now - 91 * 86400, "SELECT N", 1, 1, 1, 1, "{}"))
        c.execute("INSERT INTO flight_process(created_at) VALUES(?)", (now - 60,))
    flight.sweep(store, now)
    with flight.tables(store) as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM flight_requests")]
        assert c.execute("SELECT count(*) FROM flight_slow").fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM flight_sql").fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM flight_process").fetchone()[0] == 1
    assert len(rows) == 1
    row = rows[0]
    assert (row["created_at"], row["span"], row["n"], row["bytes"], row["max_ms"]) == (hour, 3600, 3, 15, 4000)
    assert row["p95"] >= 4000 and row["p50"] < 25


def test_the_start_record_keeps_no_secret_and_flags_an_image_not_built_from_its_release(tmp_path, monkeypatch):
    secrets = {
        "session_secret": "s3ssion-VALUE",
        "oidc_client_secret": "oidc-VALUE",
        "local_owner_token": "tok-VALUE",
        "github_webhook_secret": "hook-VALUE",
        "sentry_dsn": "https://abc@o1.ingest.sentry.io/1",
        "owner_email": "ana@acme.example",
        "access_audience": "aud-VALUE",
    }
    settings = Settings(
        db_path=tmp_path / "hub.db",
        registry_dir=tmp_path,
        release_commit="a" * 40,
        release_repo="ticoteam/tico",
        **secrets,
    )
    monkeypatch.setenv("TICO_VERSION", "v0.3.22")
    monkeypatch.setenv("TICO_UPDATE_CHECK", "on")
    monkeypatch.setattr(releases, "TRANSPORT", httpx.MockTransport(lambda request: httpx.Response(200, text="b" * 40)))
    event = flight.start_event(settings)
    text = json.dumps(event)
    assert not any(value in text for value in secrets.values())
    assert not any(name in event["config_fields"] for name in secrets)
    assert event["version"] == "0.3.22" and event["provenance"] == "mismatch"
    monkeypatch.setattr(releases, "TRANSPORT", httpx.MockTransport(lambda request: httpx.Response(200, text="a" * 40)))
    assert flight.provenance(settings, "0.3.22") == "match"
    # Files copied over a release image after it was built: `modified`, whatever the commit says. Compiled files are not code.
    image = tmp_path / "image"
    (image / "backend" / "__pycache__").mkdir(parents=True)
    (image / "backend" / "app.py").write_text("release = 1\n")
    (image / "release-manifest.json").write_text(json.dumps({"commit": "a" * 40, "code": code_hash.digest(image)}))
    (image / "backend" / "__pycache__" / "app.cpython-312.pyc").write_bytes(b"compiled")
    assert flight.provenance(settings, "0.3.22", image) == "match"
    (image / "backend" / "app.py").write_text("release = 1  # patched\n")
    assert flight.provenance(settings, "0.3.22", image) == "modified"
    # The harness manifests the server reads (clients/harness_manifests.py) moved with runner-rs and still count.
    (image / "runner-rs" / "harnesses").mkdir(parents=True)
    (image / "runner-rs" / "harnesses" / "pi.toml").write_text("id = 'pi'\n")
    before = code_hash.digest(image)
    (image / "runner-rs" / "harnesses" / "pi.toml").write_text("id = 'pi'  # patched\n")
    assert code_hash.digest(image) != before
    # The JavaScript the image serves for the web app is code too (backend/web_routes.py).
    (image / "build" / "web" / "assets").mkdir(parents=True)
    (image / "build" / "web" / "assets" / "a.js").write_text("const A = 1;\n")
    before = code_hash.digest(image)
    (image / "build" / "web" / "assets" / "a.js").write_text("const A = 2;\n")
    assert code_hash.digest(image) != before


def test_a_minute_the_lock_kept_out_is_written_with_the_next_one_or_named_as_missing(store, monkeypatch):
    """Dev 249: the recorder skipped a minute's rows whenever it could not get the lock within DB_WAIT, so the metrics
    lost 06:44-06:46 of the incident. The rows now wait for the next write; past PENDING_MAX the oldest minutes go and a
    `recorder_gap` event names them."""
    rec = store.recorder
    sampler = flight.Flight(rec, store, store.settings, folder=store.settings.db_path.parent / "flight", db_wait=0.05)
    holder = flight.connect(store.settings.db_path)  # the recorder's own file, and its lock

    def minutes():
        with flight.tables(store) as c:
            return [r[0] for r in c.execute("SELECT created_at FROM flight_process ORDER BY created_at")]

    def errors(minute):
        rec.request("POST /api/v2/runners/heartbeat", "runner", 503, 30_000, 89)
        rec.drain(minute)
        sampler.flush(minute)

    holder.execute("BEGIN IMMEDIATE")
    try:
        errors(MINUTE)
        errors(MINUTE + 60)
    finally:
        holder.execute("ROLLBACK")
    assert minutes() == [] and sampler.db_failed == 2
    errors(MINUTE + 120)
    assert minutes() == [MINUTE, MINUTE + 60, MINUTE + 120] and sampler.pending == []
    with flight.tables(store) as c:
        assert c.execute("SELECT sum(errors) FROM flight_requests").fetchone()[0] == 3  # every 503 counted
    monkeypatch.setattr(flight, "PENDING_MAX", 1)
    holder.execute("BEGIN IMMEDIATE")
    try:
        errors(MINUTE + 180)
        errors(MINUTE + 240)  # only one waits: MINUTE + 180 goes
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    errors(MINUTE + 300)
    assert minutes()[-2:] == [MINUTE + 240, MINUTE + 300] and MINUTE + 180 not in minutes()
    with flight.tables(store) as c:
        gap = c.execute("SELECT detail FROM flight_events WHERE kind='recorder_gap'").fetchall()
    assert [json.loads(g[0]) for g in gap] == [{"minutes": [MINUTE + 180], "count": 1}]


def test_a_start_or_stall_the_lock_kept_out_keeps_the_time_it_happened(store, monkeypatch):
    """A start or stall event written minutes later, once the lock frees, is dated when it happened, not when it got
    in."""
    clock = [MINUTE + 5.0]
    monkeypatch.setattr(flight, "_now", lambda: clock[0])
    monkeypatch.setattr(flight, "start_event", lambda settings, check=True: {"version": "test"})
    rec = store.recorder
    sampler = flight.Flight(
        rec, store, store.settings, folder=store.settings.db_path.parent / "flight", stall_s=0.05, db_wait=0.05
    )
    holder = flight.connect(store.settings.db_path)
    holder.execute("BEGIN IMMEDIATE")
    try:
        sampler.record_start()
        rec.beat = time.monotonic() - 1
        assert sampler.watch()["kind"] == "stall"
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert len(sampler.pending) == 2
    clock[0] += 180
    rec.drain(MINUTE + 180)
    sampler.flush(MINUTE + 180)
    with flight.tables(store) as c:
        when = dict(c.execute("SELECT kind,created_at FROM flight_events WHERE kind IN ('start','stall')").fetchall())
        assert when == {"start": MINUTE + 5, "stall": MINUTE + 5} and flight.last_start(c)["at"] == MINUTE + 5


def test_a_retry_after_a_failing_write_keeps_order_drops_only_the_bad_batch_and_names_it(store):
    """Busy-lock minutes replay oldest first, so an hour's cumulative SQL totals end at the newest; a batch that fails
    for another reason rolls the whole try back, goes alone and is named; append-only rows land exactly once."""
    rec = store.recorder
    sampler = flight.Flight(rec, store, store.settings, folder=store.settings.db_path.parent / "flight", db_wait=0.05)

    def minute(ts):
        rec.query("SELECT 1", 5.0)  # the hour's SQL row grows: n = 1, 2, 3
        rec.request("POST /api/v2/runners/heartbeat", "runner", 200, 1500, 10)  # one flight_slow row a minute
        rec.drain(ts)
        return sampler.flush(ts)

    def tables(c):
        return (
            [r[0] for r in c.execute("SELECT created_at FROM flight_process ORDER BY created_at")],
            c.execute("SELECT count(*) FROM flight_slow").fetchone()[0],
            c.execute(
                "SELECT max(n) FROM flight_sql WHERE fingerprint=?", (flight.fingerprint("SELECT 1"),)
            ).fetchone()[0],
        )

    holder = flight.connect(store.settings.db_path)
    holder.execute("BEGIN IMMEDIATE")
    try:
        minute(MINUTE)
        minute(MINUTE + 60)
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert sampler.write_db(lambda c: c.execute("INSERT INTO no_such_table VALUES(1)"), MINUTE + 90) is False
    with flight.tables(store) as c:
        assert tables(c) == ([], 0, None)  # the try rolled back: nothing half-written
    assert [m for m, _ in sampler.pending] == [MINUTE, MINUTE + 60] and sampler.lost == [MINUTE + 90]
    minute(MINUTE + 120)
    with flight.tables(store) as c:
        assert tables(c) == ([MINUTE, MINUTE + 60, MINUTE + 120], 3, 3)  # replayed in reverse, n would end at 1 or 2
        gap = [json.loads(r[0]) for r in c.execute("SELECT detail FROM flight_events WHERE kind='recorder_gap'")]
    assert gap == [{"minutes": [MINUTE + 90], "count": 1}] and sampler.pending == [] and sampler.lost == []


def test_a_real_request_holding_the_lock_is_named_while_held_and_after(tmp_path, monkeypatch, caplog):
    """A sync handler's write held across a recorder flush on another thread: the open hold names the route template
    (from the middleware's context, through the threadpool) and the handler's line before it ends. The held lock is
    the server database's, so the recorder's own write is not kept out by it."""
    registry = tmp_path / "registry"
    registry.mkdir()
    (registry / "hub-access.yaml").write_text(yaml.safe_dump({"owner": "ana@acme.example"}))
    app = create_app(
        Settings(
            db_path=tmp_path / "hub.db",
            registry_dir=registry,
            flight_recorder=True,
            test_identities={"ana-test": Identity("human:ana", "owner", "ana@acme.example")},
        )
    )
    store, rec = app.state.store, app.state.flight
    store.initialize()
    with store.transaction() as c:
        H.sync_registry(c, {}, {"people": [{"id": "ana", "email": "ana@acme.example"}]})
    entered, release = threading.Event(), threading.Event()

    def hold_the_lock(key: str):
        with store.transaction():
            entered.set()
            release.wait(10)
        return {"held": key}

    app.router.routes.insert(0, APIRoute("/api/v2/test-hold/{key}", hold_the_lock, methods=["POST"]))
    folder = tmp_path / "flight"
    sampler = flight.Flight(rec, store, store.settings, folder=folder, db_wait=0.05)
    sampler.file.start()
    client = TestClient(app)  # no lifespan: the server's own recorder thread never flushes here
    answers = []
    # Every hold counts as long from here on, so the open one is named as soon as it is taken, with no wait for age.
    monkeypatch.setattr(flight, "LONG_HOLD_MS", 0)
    request = threading.Thread(
        target=lambda: answers.append(client.post("/api/v2/test-hold/x", headers={"Authorization": "Bearer ana-test"})),
        daemon=True,
    )
    request.start()
    try:
        assert entered.wait(10), [(a.status_code, a.text[:200]) for a in answers]
        rec.drain(MINUTE)
        with caplog.at_level(logging.WARNING, logger="tico.flight"):
            sampler.flush(MINUTE)
        held = [r.getMessage() for r in caplog.records if "(still held)" in r.getMessage()]
        assert len(held) == 1 and "POST /api/v2/test-hold/{key}" in held[0]
        assert "test_flight.py" in held[0] and "hold_the_lock" in held[0]
        assert not sampler.pending  # the handler holds the server's lock, not the recorder's: nothing waits
    finally:
        release.set()
        request.join(10)
    assert answers[0].status_code == 200
    rec.drain(MINUTE + 60)
    sampler.flush(MINUTE + 60)
    sampler.file.close()
    with flight.tables(store) as c:
        holds = [json.loads(r[0]) for r in c.execute("SELECT detail FROM flight_events WHERE kind='long_hold'")]
    opened = [h for h in holds if h.get("open")]
    assert opened and opened[0]["route"] == "POST /api/v2/test-hold/{key}" and "hold_the_lock" in opened[0]["site"]
    assert any(not h.get("open") and h["route"] == "POST /api/v2/test-hold/{key}" for h in holds)  # and when it ended
    found = flight_file.summary(folder, 10**9)["long_holds"]
    assert any(h.get("open") and h["route"] == "POST /api/v2/test-hold/{key}" for h in found)


def test_a_refused_lock_is_logged_with_its_shape_and_route_never_its_values_and_not_again_at_once(
    store, monkeypatch, caplog
):
    clock = [6000.0]
    monkeypatch.setattr(flight, "_monotonic", lambda: clock[0])
    monkeypatch.setattr(flight, "_locked_said", {})
    monkeypatch.setattr(flight, "_locked_minute", [0, 0])
    late = sqlite3.connect(store.settings.db_path, factory=store.factory, isolation_level=None, timeout=0)
    late.execute("BEGIN")
    late.execute("SELECT count(*) FROM registry_metadata").fetchone()
    with store.transaction() as c:  # a write lands after the read began: turning to writing is refused at once
        c.execute("INSERT INTO registry_metadata(key,value) VALUES('other','1')")
    store.recorder.take(MINUTE)

    def refused(times):
        for _ in range(times):
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                late.execute("INSERT INTO registry_metadata(key,value) VALUES('acme-private', 4242)")
        found = [r.getMessage() for r in caplog.records if "database is locked" in r.getMessage()]
        caplog.clear()
        return found

    _, token = flight.request_started("POST", {"route": SimpleNamespace(path="/api/v2/things/{id}")})
    try:
        with caplog.at_level(logging.WARNING, logger="tico.flight"):
            [line] = refused(3)
            clock[0] += flight.LOCKED_GAP
            [again] = refused(1)
            store.writer.timeout = 0.01
            store.writer.acquire()
            try:  # a write that waited out the queue says so too
                with pytest.raises(sqlite3.OperationalError, match="locked"), store.transaction():
                    pass
            finally:
                store.writer.release()
            queued = [r.getMessage() for r in caplog.records if "database is locked" in r.getMessage()]
    finally:
        flight.request_finished(token)
        late.close()
    assert "SQLITE_BUSY_SNAPSHOT" in line and "POST /api/v2/things/{id}" in line and "test_flight.py" in line
    assert line.endswith("INSERT INTO registry_metadata(key,value) VALUES('?', N)")
    assert "acme-private" not in line + again and "4242" not in line + again
    assert "2 more like it" in again
    assert len(queued) == 1 and "writer gate" in queued[0] and queued[0].endswith("BEGIN IMMEDIATE")
    store.recorder.drain(MINUTE)
    assert store.recorder.locked == 5


def test_a_timed_connection_refused_at_the_gate_is_logged_and_one_refused_by_sqlite_is_logged_once(
    store, monkeypatch, caplog
):
    clock = [6000.0]
    monkeypatch.setattr(flight, "_monotonic", lambda: clock[0])
    monkeypatch.setattr(flight, "_locked_said", {})
    monkeypatch.setattr(flight, "_locked_minute", [0, 0])
    gate = store.writer
    gate.timeout = 0.01

    def refused(conn):
        with (
            caplog.at_level(logging.WARNING, logger="tico.flight"),
            pytest.raises(sqlite3.OperationalError, match="locked"),
        ):
            flight.begin(conn, gate=gate)
        found = [r.getMessage() for r in caplog.records if "database is locked" in r.getMessage()]
        caplog.clear()
        return found

    with closing(sqlite3.connect(store.settings.db_path, factory=store.factory, isolation_level=None, timeout=0)) as c:
        gate.acquire()
        try:  # the gate's wait runs out before the connection is asked for anything
            [at_gate] = refused(c)
        finally:
            gate.release()
        clock[0] += flight.LOCKED_GAP
        with closing(sqlite3.connect(store.settings.db_path, isolation_level=None)) as other:
            other.execute("BEGIN IMMEDIATE")
            [at_sqlite] = refused(c)
            other.execute("ROLLBACK")
    assert "writer gate" in at_gate and "test_flight.py" in at_gate and at_gate.endswith("BEGIN IMMEDIATE")
    assert "SQLITE_BUSY" in at_sqlite and at_sqlite.endswith("BEGIN IMMEDIATE")
    assert not any(left_out for _, left_out in flight._locked_said.values())  # `begin` did not say it a second time


def test_hourly_sizes_read_a_tables_rowid_span_not_every_row(tmp_path):
    import sqlite3
    from backend.flight import _rows

    c = sqlite3.connect(tmp_path / "rows.sqlite")
    c.execute("CREATE TABLE log(id INTEGER PRIMARY KEY, v TEXT)")
    c.execute("CREATE TABLE keyed(k TEXT PRIMARY KEY, v TEXT) WITHOUT ROWID")
    assert _rows(c, "log") == 0 and _rows(c, "keyed") == 0
    c.executemany("INSERT INTO log(v) VALUES(?)", [("x",)] * 50)
    c.executemany("INSERT INTO keyed VALUES(?,?)", [(str(i), "x") for i in range(7)])
    c.execute("DELETE FROM log WHERE id<=20")  # pruned from the oldest end
    assert _rows(c, "log") == 30 and _rows(c, "keyed") == 7

    c.executemany("INSERT INTO log(v) VALUES(?)", [("x",)] * 1000)

    def steps():
        seen = []
        c.set_progress_handler(lambda: seen.append(1), 1)
        _rows(c, "log")
        c.set_progress_handler(None, 0)
        return len(seen)

    at_1k = steps()
    c.executemany("INSERT INTO log(v) VALUES(?)", [("x",)] * 10000)
    at_11k = steps()
    assert at_11k < at_1k * 2, "per-segment sampling bounds work at O(SAMPLE_WINDOWS * SAMPLE_ROWS), not O(N)"


def test_flight_row_estimator_handles_sparse_tiny_and_fts_shadow_tables(store):
    import sqlite3
    from backend.flight import _rows, _sample, db_stats

    with store.transaction() as c:
        c.execute("CREATE TABLE sparse_tbl(id INTEGER PRIMARY KEY, payload TEXT)")
        c.execute("INSERT INTO sparse_tbl VALUES (5, 'first')")
        c.executemany("INSERT INTO sparse_tbl VALUES (?, 'body')", [(600_000 + i,) for i in range(200)])

        c.execute("CREATE TABLE one_row_tbl(id INTEGER PRIMARY KEY, payload TEXT)")
        c.execute("INSERT INTO one_row_tbl VALUES (42, 'solo')")

        c.execute("CREATE TABLE tiny_tbl(id INTEGER PRIMARY KEY, payload TEXT)")
        c.executemany("INSERT INTO tiny_tbl VALUES (?, 't')", [(10,), (11,)])

        c.execute("CREATE TABLE max_rowid_tbl(id INTEGER PRIMARY KEY, payload TEXT)")
        c.execute("INSERT INTO max_rowid_tbl VALUES (?, 'edge')", ((1 << 63) - 1,))

        c.execute("CREATE VIRTUAL TABLE flight_test_fts USING fts5(title, body)")
        c.executemany(
            "INSERT INTO flight_test_fts(title, body) VALUES (?, ?)",
            [(f"Doc {i}", f"searchable content block {i} " * 200) for i in range(60)],
        )

        # A regular table whose name happens to end in `_data` (no `plain` virtual table) is NOT misclassified.
        c.execute("CREATE TABLE plain_data(id INTEGER PRIMARY KEY, payload TEXT)")
        c.execute("INSERT INTO plain_data VALUES (5, 'first')")
        c.executemany("INSERT INTO plain_data VALUES (?, 'body')", [(600_000 + i,) for i in range(200)])

    with store.read() as c:
        assert _rows(c, "sparse_tbl") == 201
        assert _sample(c, "sparse_tbl")[0] == 201
        assert _rows(c, "one_row_tbl") == 1
        assert _sample(c, "one_row_tbl")[0] == 1
        assert _rows(c, "tiny_tbl") == 2
        assert _sample(c, "tiny_tbl")[0] == 2
        assert _rows(c, "max_rowid_tbl") == 1
        assert _sample(c, "max_rowid_tbl")[0] == 1
        assert _rows(c, "plain_data") == 201
        # Real FTS5 itself allocates 64-bit block IDs (> 10^10) in flight_test_fts_data.
        fts_data_rows, max_block_id = c.execute("SELECT count(*), max(id) FROM flight_test_fts_data").fetchone()
        assert fts_data_rows > 0 and max_block_id > 10**10

    size, _wal, _free, detail = db_stats(store, sizes=True)
    objects = detail["objects"]
    assert "flight_test_fts" not in objects, "virtual tables themselves are skipped"
    assert "flight_test_fts_data" in objects, "FTS shadow _data bytes remain honestly reported"
    # Even with FTS5's 64-bit block id (~137 billion), bytes must be realistic (KB/MB, never petabytes!).
    assert objects["flight_test_fts_data"] < max(size * 10, 10 * 1024 * 1024)
    with store.read() as c:
        actual = c.execute("SELECT count(*) FROM flight_test_fts_data").fetchone()[0]
        assert _sample(c, "flight_test_fts_data", exact=True)[0] == actual
    assert sqlite3.sqlite_version_info >= (3, 35, 0)


def test_a_partial_index_is_sized_by_the_rows_its_where_keeps_not_every_row_of_its_table(store):
    """A partial index over a rare action was reported at its whole table's size (1.7 GB for a 16 KB index)."""
    from backend.flight import db_stats

    with store.transaction() as c:
        c.execute("CREATE TABLE audit(id INTEGER PRIMARY KEY, action TEXT, detail TEXT)")
        c.execute("CREATE INDEX audit_rare ON audit(action, detail) WHERE action='rare'")
        c.execute("CREATE INDEX audit_half ON audit(detail) WHERE id % 2 = 0")
        c.execute("CREATE INDEX audit_all ON audit(action, detail)")
        c.executemany(
            "INSERT INTO audit(action, detail) VALUES(?, ?)",
            [("rare" if i == 5000 else "common", "x" * 200) for i in range(20000)],
        )
    page = 4096
    objects = db_stats(store, sizes=True)[3]["objects"]
    assert objects.get("audit_rare", 0) <= page  # never sampled: one page, below the 40 largest
    assert 0.4 < objects["audit_half"] / objects["audit_all"] < 0.6


def test_record_start_captures_timestamp_before_start_event_and_defers_provenance(store, monkeypatch):
    clock = [MINUTE + 10.0]
    monkeypatch.setattr(flight, "_now", lambda: clock[0])
    calls = []

    def slow_start_event(settings, check=True):
        calls.append(("start_event", check))
        clock[0] += 11.0  # simulate slow work inside start_event
        return {"version": "0.6.513", "provenance": "match" if check else "unknown"}

    monkeypatch.setattr(flight, "start_event", slow_start_event)
    monkeypatch.setattr(
        flight, "provenance", lambda settings, version: (calls.append(("provenance", version)), "match")[1]
    )

    sampler = flight.Flight(store.recorder, store, store.settings, folder=store.settings.db_path.parent / "flight")
    sampler.record_start()
    sampler.file.close()
    assert calls == [("start_event", False)]
    assert sampler.provenance_next == MINUTE + 21.0 + flight.PROVENANCE_DELAY_S
    with flight.tables(store) as c:
        row = flight.last_start(c)
        assert row["at"] == MINUTE + 10 and row["provenance"] == "unknown"

    # Once the deferred provenance check runs, the start event is updated in place without adding a second row.
    sampler.record_provenance()
    assert calls == [("start_event", False), ("provenance", "0.6.513")]
    assert sampler.provenance_next is None
    with flight.tables(store) as c:
        assert c.execute("SELECT count(*) FROM flight_events WHERE kind='start'").fetchone()[0] == 1
        row = flight.last_start(c)
        assert row["at"] == MINUTE + 10 and row["provenance"] == "match"


def test_a_streams_body_runs_outside_its_recorded_request():
    """A request is recorded as its answer starts, holding its cost list by reference; a stream's body (the events
    feed, a live meeting) runs on for minutes after, and its queries must not keep adding to that recorded cost while
    the recorder drains it, nor be counted under its route."""
    import asyncio
    from types import SimpleNamespace

    from starlette.responses import StreamingResponse

    ended = []
    timing = SimpleNamespace(begin=lambda: None, end=lambda *args: ended.append(args))
    during = []

    async def body():
        during.append((flight._COST.get(), flight._ROUTE.get()))
        yield b"first"

    async def route(scope, receive, send):
        during.append((flight._COST.get(), flight._ROUTE.get()))
        await StreamingResponse(body())(scope, receive, send)

    sent = []

    async def send(message):
        sent.append(message)

    async def receive():
        await asyncio.Event().wait()  # the client stays connected

    scope = {"type": "http", "method": "GET", "path": "/api/v2/events", "query_string": b"", "headers": []}
    scope["app"] = SimpleNamespace(state=SimpleNamespace(timing=timing))
    asyncio.run(flight.RequestTiming(route, recorder=object())(scope, receive, send))
    (cost, held), streamed = during
    assert cost is not None and held == ("GET", scope)
    assert streamed == (None, None)
    assert len(ended) == 1 and ended[0][4] == 200 and ended[0][7] is cost
    assert "server-timing" in dict((k.decode(), v) for k, v in sent[0]["headers"])
    assert flight._COST.get() is None and flight._ROUTE.get() is None
