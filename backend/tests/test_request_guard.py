"""The request guard (backend/request_guard.py) reads what a route declares with `api_routing.guarded`: a route open
without sign-in, and a body larger than 2 MB. What a route declares holds at its own path and methods alone; an
unknown path or another method signs in and may send 2 MB. The app's own routes keep their exact limits and exemptions."""

import asyncio
from contextlib import contextmanager
import hashlib
import hmac
import json
import threading
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from starlette.requests import Request

from backend import api_routing, hubdb as H, request_guard
from backend.onboarding import AGENT_OPS
from backend.store import Problem
from backend.tests.helpers.api import get, headers, runner
from backend.tests.helpers.assistant import assistant_turn
from backend.tests.helpers.bot_headers import as_bot


def _app():
    made = api_routing.router()

    @made.get("/open")
    @api_routing.guarded(public_auth="all")
    def opened():
        return {}

    @made.post("/door/{code}")
    @api_routing.guarded(public_auth="sign_in")
    def door(code: str):
        return {}

    @made.post("/big")
    @api_routing.guarded(body_limit=api_routing.BodyLimit(5_000_000, roles=("bot",)))
    def big():
        return {}

    @made.post("/stream")
    @api_routing.guarded(
        body_limit=api_routing.BodyLimit(
            lambda request, settings: settings.upload_max_bytes + 1,
            streamed=lambda request: request.headers.get("content-type") == "x/stream",
        )
    )
    def stream():
        return {}

    @made.post("/plain")
    def plain():
        return {}

    app = FastAPI()
    api_routing.include(app, made)
    return app


def _request(method, path, role=None, content_type="", host="tico.acme.example"):
    request = Request(
        {
            "type": "http",
            "method": method,
            "path": path,
            "root_path": "",
            "query_string": b"",
            "headers": [(b"host", host.encode()), (b"content-type", content_type.encode())],
        }
    )
    if role:
        request.state.identity = SimpleNamespace(role=role)
    return request


def test_a_declared_route_is_found_at_its_own_path_and_methods_alone():
    app = _app()
    settings = SimpleNamespace(web_dir="/nonexistent")

    def found(method, path):
        return request_guard.matched_route(app, _request(method, path))

    assert found("GET", "/open").path == "/open"
    assert request_guard.is_public_or_self_authed(_request("GET", "/open"), settings, found("GET", "/open"))
    door = found("POST", "/door/abc")
    assert door.guard.public_auth == "sign_in"
    # Signs in no less than any other route: only the sign-in is skipped, the write gates stand.
    assert not request_guard.is_public_or_self_authed(_request("POST", "/door/abc"), settings, door)
    for method, path in (
        ("HEAD", "/open"),  # a GET route does not answer HEAD
        ("POST", "/open"),
        ("POST", "/door"),
        ("POST", "/door/abc/more"),
        ("POST", "/plain"),  # a route that declares nothing
        ("GET", "/nowhere"),
        ("POST", "/api/v2/tasks/t1/nonexistent-action"),
    ):
        assert found(method, path) is None, (method, path)
        assert not request_guard.is_public_or_self_authed(_request(method, path), settings, None), (method, path)


def test_a_body_limit_holds_for_its_route_and_roles_alone():
    app = _app()
    settings = SimpleNamespace(upload_max_bytes=10)

    def limit(method, path, role=None, content_type=""):
        request = _request(method, path, role, content_type)
        return request_guard.body_limit(request, settings, request_guard.matched_route(app, request))

    default = (request_guard.DEFAULT_BODY_LIMIT, False)
    assert request_guard.DEFAULT_BODY_LIMIT == 2_000_000
    assert limit("POST", "/plain", "bot") == default
    assert limit("POST", "/nowhere", "bot") == default  # a 404 still gets the default, never a crash
    assert limit("POST", "/big", "bot") == (5_000_000, False)
    assert limit("POST", "/big", "human") == default
    assert limit("POST", "/big") == default  # no identity (a route open without sign-in)
    assert limit("POST", "/stream", "human", "x/stream") == (11, True)
    assert limit("POST", "/stream", "human", "application/json") == (11, False)


def test_a_dot_segment_and_the_visual_address_answer_404():
    settings = SimpleNamespace(visual_origin="https://visual.acme.example")
    for path in ("/download/../index.html", "/api/v2/./tasks", "/visuals/../api/v2/tasks"):
        with pytest.raises(Problem) as refused:
            request_guard.refuse_unsafe(_request("GET", path), settings)
        assert refused.value.status == 404
    on_visual = "visual.acme.example:8443"
    for method, path in (("GET", "/visuals/v1.tok"), ("HEAD", "/visuals/v1.tok"), ("GET", "/healthz")):
        request_guard.refuse_unsafe(_request(method, path, host=on_visual), settings)
    for method, path in (("GET", "/api/v2/tasks"), ("POST", "/visuals/v1.tok"), ("GET", "/")):
        with pytest.raises(Problem) as refused:
            request_guard.refuse_unsafe(_request(method, path, host=on_visual), settings)
        assert refused.value.status == 404
    request_guard.refuse_unsafe(_request("GET", "/api/v2/tasks"), settings)  # the app's own address


def test_the_apps_open_routes_pass_without_sign_in_and_nothing_next_to_them_does(api):
    for method, path in (
        ("GET", "/healthz"),
        ("GET", "/api/v2/team/icon"),
        ("GET", "/api/v2/skills/helper.mjs"),
        ("GET", "/auth/owner-link.js"),
        ("GET", "/api/v2/company-connection/proof"),
        ("GET", "/download/mac"),
        ("POST", "/api/v2/github/webhook"),
        ("POST", "/api/v2/setup/handoff"),
        ("GET", "/auth/signed-out"),
        # No sign-in, the write checks after it standing.
        ("GET", "/api/v2/agents/setup-script"),
        ("GET", "/api/v2/agents/sync-skill"),
        ("GET", "/api/v2/agents/pairings/p1"),
        ("POST", "/api/v2/agents/pairings"),
        ("POST", "/api/v2/runners/enroll"),
    ):
        answer = api.request(method, path, json={})
        assert answer.status_code != 401, (method, path, answer.text)
    for method, path in (
        ("HEAD", "/api/v2/team/icon"),
        ("GET", "/api/v2/setup/handoff"),
        ("POST", "/api/v2/agents/pairings/approve"),
        ("GET", "/api/v2/agents/pairings/p1/more"),
        ("PUT", "/api/v2/runners/enroll"),
        ("POST", "/download/mac"),
        ("GET", "/download/latest.json"),  # only the systems downloads.PUBLIC_PATHS names
        ("GET", "/api/v2/tasks"),
        ("POST", "/api/v2/tasks/t1/nonexistent-action"),
    ):
        assert api.request(method, path, json={}).status_code == 401, (method, path)


def test_health_passes_every_method_without_sign_in_on_both_addresses(api):
    """/healthz passes the guard by its path, whatever the method: the router answers, never a 401."""
    app_host = {"GET": 200, "HEAD": 404, "POST": 405, "OPTIONS": 405}
    for method, status in app_host.items():
        assert api.request(method, "/healthz").status_code == status, method
    api.app.state.auth.settings.visual_origin = "https://visual.acme.example"
    visual = {"Host": "visual.acme.example"}
    # The visual address answers its health on a read alone (refuse_unsafe).
    for method, status in {"GET": 200, "HEAD": 404, "POST": 404, "OPTIONS": 404}.items():
        assert api.request(method, "/healthz", headers=visual).status_code == status, method


def test_a_route_the_router_reaches_first_decides_not_a_later_declared_one(api):
    """A declared route's exemption holds only when the router would answer with it: an earlier route that matches the
    same path (here a parameter before the open literal) signs in."""
    made = api_routing.router()

    @made.get("/api/v2/team/{part}")
    def team_part(part: str):
        return {"part": part}

    api_routing.include(api.app, made)
    routes = api.app.router.routes
    routes.insert(0, routes.pop())
    assert api.get("/api/v2/team/icon").status_code == 401
    assert api.get("/api/v2/team/icon", headers=headers()).json() == {"part": "icon"}


def test_an_open_route_answers_with_its_own_headers_and_a_sign_in_skip_gets_the_guards(api):
    health = api.get("/healthz")
    assert health.status_code == 200 and "CDN-Cache-Control" not in health.headers
    script = api.get("/api/v2/agents/setup-script")
    assert script.headers["Cache-Control"] == "no-store, no-cache, must-revalidate"
    # A write that skips the sign-in still meets the origin check.
    crossed = api.post("/api/v2/agents/pairings", json={}, headers={"Origin": "https://elsewhere.example"})
    assert crossed.status_code == 403 and crossed.json()["error"]["code"] == "origin"


def _claim(api, path, size, auth, content_type="application/json"):
    """A write that says it is `size` bytes long: the guard refuses past the route's limit before reading the body."""
    return api.post(path, content=b"{}", headers={**auth, "Content-Type": content_type, "Content-Length": str(size)})


def test_each_route_keeps_its_exact_body_limit(api):
    owner, person = headers(), headers("ben-test")
    bot = as_bot(api, "ops")
    machine = {"Authorization": "Bearer " + runner(api)["token"]}
    for path, auth, limit in (
        ("/api/v2/tasks", owner, 2_000_000),
        ("/api/v2/team/icon", owner, 1024 * 1024),
        ("/api/v2/uploads/tasks", person, 20_000_000),
        ("/api/v2/uploads/tasks", bot, 2_000_000),  # a person's upload: anyone else keeps 2 MB
        ("/api/send", owner, 20_000_000),
        ("/api/v2/docs/import", bot, 20_000_000),
        ("/api/v2/docs/import", machine, 2_000_000),
        ("/api/v2/files/uploads", bot, 27_000_000),
        ("/api/v2/files/imports", machine, 27_000_000),
        ("/api/v2/files/uploads", owner, 2_000_000),
        ("/api/v2/attempts/a1/capture", machine, 12_000_000),
        ("/api/v2/attempts/a1/capture", bot, 2_000_000),
        ("/api/v2/bots/ops/memory/report", machine, 64_000_000),
        ("/api/v2/tasks/t1/files", owner, 100_000_000),
        ("/api/v2/browser/commands", bot, 14_200_000),
        ("/api/v2/runner-browser-commands/c1/file", machine, 20_100_000),
    ):
        over = _claim(api, path, limit + 1, auth)
        assert over.status_code == 413, (path, limit, over.text)
        assert over.json()["error"]["detail"] == "Request exceeds the upload limit", path
        assert _claim(api, path, limit, auth).status_code != 413, (path, limit)
    for path in ("/api/v2/uploads/chat/ops", "/api/v2/uploads/tasks", "/api/v2/uploads/threads/t1/messages"):
        multipart = "multipart/form-data; boundary=x"
        assert _claim(api, path, 100_000_001, person, multipart).status_code == 413
        assert _claim(api, path, 100_000_000, person, multipart).status_code != 413
    for path in ("/api/v2/finance/statements/preview", "/api/v2/finance/actions"):
        assert _claim(api, path, 35_000_000, owner).status_code != 413
        assert _claim(api, path, 36_000_000, owner).status_code == 413
    streamed = 100_000_000
    over = _claim(api, "/api/v2/tasks/t1/files", streamed + 1, owner, "multipart/form-data; boundary=x")
    assert over.status_code == 413
    assert over.json()["error"]["detail"] == f"Request exceeds the upload limit of {streamed} bytes"
    assert _claim(api, "/api/v2/tasks/t1/files", streamed, owner, "multipart/form-data; boundary=x").status_code != 413


def test_a_body_read_by_the_guard_is_counted_as_read_not_as_declared(api):
    sent = (b"x" * 600_000 for _ in range(2))  # no Content-Length: chunked
    read = api.post("/api/v2/team/icon", content=sent, headers=headers())
    assert read.status_code == 413 and read.json()["error"]["detail"] == "Request exceeds the upload limit"


def test_an_invalid_content_length_is_refused(api):
    answer = api.post("/api/v2/tasks", content=b"{}", headers={**headers(), "Content-Length": "abc"})
    assert answer.status_code == 400 and answer.json()["error"]["code"] == "content_length"


# Every route open without sign-in. A new one is a decision about who may call it with no identity: add it here only
# when its handler checks its own credential or there is nothing to protect.
OPEN_ROUTES = {
    ("GET", "/api/v2/local-signin", "all"),
    ("GET", "/api/v2/logout", "all"),
    ("GET", "/auth/login", "all"),
    ("GET", "/auth/sign-in", "all"),
    ("GET", "/auth/callback", "all"),
    ("GET", "/auth/signed-out", "all"),
    ("POST", "/auth/token", "all"),
    ("POST", "/auth/session", "all"),
    ("GET", "/auth/owner-link", "all"),
    ("POST", "/auth/owner-link", "all"),
    ("GET", "/auth/owner-link.js", "all"),
    ("POST", "/api/v2/setup/handoff", "all"),
    ("GET", "/api/v2/team/icon", "all"),
    ("GET", "/api/v2/company-connection/proof", "all"),
    ("POST", "/api/v2/github/webhook", "all"),
    ("GET", "/api/v2/skills/helper.mjs", "all"),
    ("POST", "/api/v2/runners/enroll", "sign_in"),
    ("POST", "/api/v2/agents/pairings", "sign_in"),
    ("GET", "/api/v2/agents/pairings/{pairing_id}", "sign_in"),
    ("GET", "/api/v2/agents/setup-script", "sign_in"),
    ("GET", "/api/v2/agents/sync-skill", "sign_in"),
}


def test_the_routes_open_without_sign_in_are_these(api):
    declared = {
        (method, route.path, route.guard.public_auth)
        for route in api.app.routes
        if getattr(route, "guard", None) and route.guard.public_auth
        for method in route.methods
    }
    assert declared == OPEN_ROUTES


def test_the_relays_authorization_needs_its_private_key_and_a_bounded_body(api):
    path = request_guard.RELAY_AUTHORIZE_PATH
    assert api.post(path, json={}).status_code == 403  # no key configured: refused, signed in or not
    api.app.state.auth.settings.screen_relay_key = "relay-key"
    keyed = {"Authorization": "Bearer relay-key"}
    assert api.post(path, json={}, headers={"Authorization": "Bearer other"}).status_code == 403
    assert api.get(path, headers=keyed).status_code == 403  # the POST alone
    too_big = api.post(path, content=b"x" * (request_guard.RELAY_AUTHORIZE_BYTES + 1), headers=keyed)
    assert too_big.status_code == 413 and too_big.json()["error"]["detail"] == "Relay authorization exceeds its limit"
    assert api.post(path, json={"kind": "browser"}, headers=keyed).json() == {"allowed": True}  # no sign-in


def test_assistant_direct_and_agent_ops_owns_task_run_off_the_event_loop(api, monkeypatch):
    store = api.app.state.store
    with store.transaction() as c:
        c.execute(
            "INSERT INTO bots(id,slug,display_name,state) VALUES(?,?,?,?)",
            (AGENT_OPS, AGENT_OPS, "Agent Ops", "active"),
        )
        c.execute("INSERT INTO bot_config(bot,owner_id) VALUES(?,?)", (AGENT_OPS, "ana"))
        ben_task = H.task_create(c, "bot:ops", "Send the invoice", "Monday.", "human:ben")["id"]
        ops_task = H.task_create(c, "human:ana", "Check server health", "Now.", "bot:" + AGENT_OPS)["id"]
    _, attempt = assistant_turn(api, "ben-test")
    assistant_token = attempt["token"]
    current = get(api, "tasks/" + ben_task, assistant_token)
    version = current.get("task", current)["version"]
    agent_ops_headers = {**as_bot(api, AGENT_OPS), "X-Tico-On-Behalf-Of": "default"}

    orig_read = store.read
    read_threads: list[int | None] = []

    @contextmanager
    def tracked_read():
        read_threads.append(threading.current_thread().ident)
        with orig_read() as c:
            yield c

    monkeypatch.setattr(store, "read", tracked_read)

    async def run():
        loop_thread = threading.current_thread().ident
        transport = httpx.ASGITransport(app=api.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            done = await client.post(
                f"/api/v2/tasks/{ben_task}/done",
                json={"version": version},
                headers=headers(assistant_token),
            )
            assert done.status_code == 200, done.text

            commented = await client.post(
                f"/api/v2/tasks/{ops_task}/comments",
                json={"text": "All green."},
                headers=agent_ops_headers,
            )
            assert commented.status_code == 200, commented.text
        return loop_thread

    loop_thread = asyncio.run(run())
    assert len(read_threads) >= 2
    assert loop_thread not in read_threads, f"SQLite read ran on event loop thread {loop_thread}: {read_threads}"


def test_overflow_int_and_lone_surrogate_return_422(api):
    # SQLite 64-bit integer overflow returns 422 instead of 500.
    r_big = api.get("/api/v2/tasks?offset=99999999999999999999999", headers=headers("ana-test"))
    assert r_big.status_code == 422, r_big.text

    # A lone surrogate in a JSON body returns 422 instead of 500 UnicodeEncodeError.
    r_surrogate = api.post(
        "/api/v2/chat/ops",
        content=b'{"text": "hi \\ud83d"}',
        headers={**headers("ana-test"), "content-type": "application/json"},
    )
    assert r_surrogate.status_code == 422, r_surrogate.text

    # Extreme dates in finance and mail date helpers return clean validation errors.
    from datetime import date

    from backend.modules.channels.mail.mail import epoch_bound
    from backend.modules.finance.finance.core import dates as fdates
    from backend.modules.finance.finance.core.errors import FinanceError
    from backend.store import Problem

    with pytest.raises(FinanceError):
        fdates.add_months(date(9999, 12, 31), 1)
    with pytest.raises(Problem) as mail_err:
        epoch_bound("0001-01-01", "since")
    assert mail_err.value.status == 422


def test_a_stream_goes_out_hardened_and_timed_as_it_starts_and_holds_no_fair_share_turn(api):
    """The middleware is pure ASGI (RequestGuard, flight.RequestTiming, automations.Doorbell): a stream's headers are
    hardened and timed as its first message goes out, its body passes piece by piece, and its client's fair-share turn
    ends as it starts, so a long stream (the events feed, a download) holds no slot."""
    from fastapi.routing import APIRoute
    from starlette.responses import StreamingResponse

    from backend.fair_share import Budget, FairShare
    from backend.personal_tokens import mint

    with api.app.state.store.transaction() as c:
        issued = mint(c, "ben", "agents", 30, "human:ben")
    fair = api.app.state.fair_share = FairShare({"token": Budget(1, 0), "bot": Budget(0, 0)})
    running = []

    def pieces():
        yield b"first,"
        running.append(dict(fair.running))
        yield b"second"

    stream = APIRoute("/api/v2/test-stream", lambda: StreamingResponse(pieces(), media_type="text/plain"))
    api.app.router.routes.insert(0, stream)
    answer = api.get("/api/v2/test-stream", headers=headers(issued["token"]))
    assert answer.status_code == 200 and answer.text == "first,second"
    assert answer.headers["cache-control"] == "no-store, no-cache, must-revalidate"
    assert answer.headers["x-content-type-options"] == "nosniff"
    assert answer.headers["server-timing"].startswith("auth;dur=")
    assert running == [{}]


# Every write open with no identity, and the most it may send: the guard reads it bounded before the route does.
OPEN_WRITES = (
    ("POST", "/api/v2/github/webhook", 25 * 1024 * 1024),
    ("POST", "/api/v2/hooks/t1/secret", 256 * 1024),
    ("POST", "/api/v2/hooks/t1", 256 * 1024),
    ("POST", "/scim/v2/Users", 1_000_000),
    ("PATCH", "/scim/v2/Users/p1", 1_000_000),
    ("POST", "/api/v2/setup/handoff", 2_000_000),
    ("POST", "/api/v2/listening/in/token", 2_000_000),
    ("POST", "/api/v2/skills/devices/codes", 2_000_000),
    ("POST", "/api/v2/skills/devices/token", 2_000_000),
    ("POST", "/api/v2/oauth/register", 2_000_000),
    ("POST", "/api/v2/oauth/token", 2_000_000),
    ("POST", "/auth/token", 2_000_000),
    ("POST", "/auth/session", 2_000_000),
    ("POST", "/auth/owner-link", 2_000_000),
    ("DELETE", "/public/roadmaps/r1/tasks/t1/requesters/x1", 2_000_000),
)


def _endless_write(api, method, path, limit):
    """A write straight to the app whose chunked body never ends: its status, and how many pieces the app read."""
    chunk, read, status = b"x" * 256 * 1024, 0, []

    async def receive():
        nonlocal read
        read += 1
        assert read <= limit // len(chunk) + 40, f"{path} read on past its limit"
        return {"type": "http.request", "body": chunk, "more_body": True}

    async def send(message):
        if message["type"] == "http.response.start":
            status.append(message["status"])

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [(b"host", b"testserver"), (b"transfer-encoding", b"chunked")],
        "client": ("127.0.0.1", 50000),
        "server": ("testserver", 80),
    }
    api.portal.call(api.app, scope, receive, send)
    return status[0], read


@pytest.mark.parametrize("method,path,limit", OPEN_WRITES)
def test_an_open_write_past_its_limit_is_refused_before_it_is_read_whole(api, method, path, limit):
    status, read = _endless_write(api, method, path, limit)
    assert status == 413, path
    assert read <= limit // (256 * 1024) + 2, (path, read)  # stopped one piece past the limit
    claimed = api.request(method, path, content=b"{}", headers={"Content-Length": str(limit + 1)})
    assert claimed.status_code == 413, path
    bad = api.request(method, path, content=b"{}", headers={"Content-Length": "-1"})
    assert bad.status_code == 400 and bad.json()["error"]["code"] == "content_length", path


def test_an_open_write_within_its_limit_reaches_its_route(api):
    api.app.state.store.settings.github_webhook_secret = "hook-secret"
    body = json.dumps({"zen": "x" * 1_000_000}).encode()  # a big delivery, under 25 MB
    sig = "sha256=" + hmac.new(b"hook-secret", body, hashlib.sha256).hexdigest()
    answer = api.post(
        "/api/v2/github/webhook", content=body, headers={"X-Hub-Signature-256": sig, "X-GitHub-Event": "ping"}
    )
    assert answer.status_code == 200 and answer.json() == {"ok": True}
    assert request_guard._large_open_held == 0  # its share of the budget is given back when it ends


def _chunked_scope(path):
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [(b"host", b"testserver"), (b"transfer-encoding", b"chunked")],
        "client": ("127.0.0.1", 50000),
        "server": ("testserver", 80),
    }


def test_large_open_bodies_share_one_budget_and_the_next_is_told_to_retry(api, monkeypatch):
    # Room for one 25 MB delivery in flight: a second arriving while the first is still being read waits its turn.
    monkeypatch.setattr(request_guard, "LARGE_OPEN_BODY_BUDGET", 30 * 1024 * 1024)
    second, first_status = [], []

    async def second_arrives():
        answer = {}

        async def receive():
            return {"type": "http.request", "body": b"{}", "more_body": False}

        async def send(message):
            if message["type"] == "http.response.start":
                answer["status"] = message["status"]
                answer["headers"] = dict(message["headers"])
            elif message["type"] == "http.response.body":
                answer["body"] = answer.get("body", b"") + message.get("body", b"")

        await api.app(_chunked_scope("/api/v2/github/webhook"), receive, send)
        second.append(answer)

    pieces = 0

    async def first_receive():
        nonlocal pieces
        pieces += 1
        if pieces == 2:  # the first is mid-read, holding its 25 MB
            assert request_guard._large_open_held == 25 * 1024 * 1024
            await second_arrives()
        return {"type": "http.request", "body": b"x" * 1024, "more_body": pieces < 3}

    async def first_send(message):
        if message["type"] == "http.response.start":
            first_status.append(message["status"])

    api.portal.call(api.app, _chunked_scope("/api/v2/github/webhook"), first_receive, first_send)
    [answer] = second
    assert answer["status"] == 429 and answer["headers"][b"retry-after"] == b"30"
    assert json.loads(answer["body"])["error"]["code"] == "busy"
    assert first_status and first_status[0] != 429  # the first reached its route
    assert request_guard._large_open_held == 0
    # With the first done, the next delivery is read again; one with a Content-Length counts only that.
    assert api.post("/api/v2/github/webhook", content=b"{}").status_code != 429
    assert request_guard._large_open_held == 0


def test_an_open_write_at_the_default_limit_does_not_touch_the_budget(api, monkeypatch):
    monkeypatch.setattr(request_guard, "_large_open_held", request_guard.LARGE_OPEN_BODY_BUDGET)
    assert api.post("/api/v2/setup/handoff", content=b"{}").status_code != 429
    status, _ = _endless_write(api, "POST", "/api/v2/github/webhook", 25 * 1024 * 1024)
    assert status == 429  # the budget full, a large one is not read at all


def test_a_large_open_body_sent_too_slowly_is_dropped_and_gives_its_share_back(api, monkeypatch):
    monkeypatch.setattr(request_guard, "LARGE_OPEN_READ_SECONDS", 0.05)
    status = []

    pieces = 0

    async def receive():
        nonlocal pieces
        pieces += 1
        if pieces > 1:
            assert request_guard._large_open_held == 25 * 1024 * 1024  # held while it trickles
            await asyncio.Event().wait()  # the rest never comes
        return {"type": "http.request", "body": b"x", "more_body": True}

    async def send(message):
        if message["type"] == "http.response.start":
            status.append(message["status"])

    api.portal.call(api.app, _chunked_scope("/api/v2/github/webhook"), receive, send)
    assert status == [408]
    assert request_guard._large_open_held == 0
