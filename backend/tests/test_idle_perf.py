"""Regression tests for idle hub RAM and CPU optimizations:
- api_routing.include shallow-clones stateless TicoRoutes instead of rebuilding Dependant/TypeAdapters twice;
- webhook_delivery.next_due lets idle workers sleep IDLE_SWEEP instead of polling every 5 s;
- issue_sync backs off to IDLE_WAKE_S when no active pairs exist and rings on pair creation;
- flight.Recorder.drain skips locking when empty and flight.Flight.step throttles routine /proc reads to USAGE_TICK.
"""

from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from backend import api_routing, flight, issue_sync, webhook_delivery
from backend.store import H
from backend.tests.helpers.webhooks import make as make_hook, post as hook_post, sends


def test_include_clones_stateless_routes_and_isolates_dependency_overrides():
    def dep() -> str:
        return "default"

    made = api_routing.router()

    @made.get("/api/v2/echo")
    def echo(val: str = Depends(dep)):
        return {"val": val}

    app_a = FastAPI()
    app_b = FastAPI()
    api_routing.include(app_a, made)
    api_routing.include(app_b, made)

    orig = made.routes[0]
    route_a = next(r for r in app_a.routes if getattr(r, "path", "") == "/api/v2/echo")
    route_b = next(r for r in app_b.routes if getattr(r, "path", "") == "/api/v2/echo")

    assert isinstance(orig, api_routing.TicoRoute)
    assert isinstance(route_a, api_routing.TicoRoute)
    assert isinstance(route_b, api_routing.TicoRoute)
    assert route_a is not orig and route_b is not orig and route_a is not route_b
    # Compiled Dependant and path regex are shared rather than rebuilt a second time.
    assert route_a.dependant is orig.dependant and route_b.dependant is orig.dependant
    assert route_a.path_regex is orig.path_regex
    # Mutable top-level collections are independent per app.
    route_a.tags.append("only-a")
    assert "only-a" not in orig.tags and "only-a" not in route_b.tags

    # Each app still honors its own dependency_overrides independently.
    app_a.dependency_overrides[dep] = lambda: "from-a"
    app_b.dependency_overrides[dep] = lambda: "from-b"
    with TestClient(app_a) as ca, TestClient(app_b) as cb:
        assert ca.get("/api/v2/echo").json() == {"val": "from-a"}
        assert cb.get("/api/v2/echo").json() == {"val": "from-b"}


def test_include_falls_back_when_app_router_has_dependencies():
    seen: list[str] = []

    def app_dep() -> None:
        seen.append("ran")

    made = api_routing.router()

    @made.get("/api/v2/guarded-app")
    def guarded_app():
        return {"ok": True}

    app = FastAPI(dependencies=[Depends(app_dep)])
    api_routing.include(app, made)
    with TestClient(app) as client:
        assert client.get("/api/v2/guarded-app").json() == {"ok": True}
    assert seen == ["ran"]


def test_webhook_next_due_is_none_when_idle_and_tracks_due_and_in_flight(api):
    store = api.app.state.store
    assert webhook_delivery.next_due(store) is None

    hook = make_hook(api, events=["custom.*"])
    hook_post(api, f"webhooks/{hook['id']}/send", {"type": "custom.acme"})
    (send,) = sends(api, hook["id"])
    later = H.shift(H.now(), seconds=12)
    with store.transaction() as c:
        c.execute("UPDATE webhook_sends SET next_attempt_at=? WHERE id=?", (later, send["id"]))
    due = webhook_delivery.next_due(store)
    assert due is not None and 0.0 <= due <= 15.0

    with store.transaction() as c:
        c.execute("UPDATE webhook_sends SET state='sending', claimed_at=? WHERE id=?", (H.now(), send["id"]))
    in_flight_due = webhook_delivery.next_due(store)
    assert in_flight_due is not None and in_flight_due <= 30.0


def test_issue_sync_idle_check_and_after_commit_ring(api, monkeypatch):
    store = api.app.state.store
    assert issue_sync._has_active_pairs(store) is False
    rung: list[bool] = []
    monkeypatch.setattr(issue_sync, "ring", lambda: rung.append(True))

    class FakeConn:
        def __init__(self):
            self.after_commit: list = []

    conn = FakeConn()
    issue_sync._refresh(conn)
    assert rung == [] and len(conn.after_commit) == 1
    conn.after_commit[0]()
    assert rung == [True]

    issue_sync._refresh(object())
    assert rung == [True, True]


def test_flight_drain_skips_empty_queue_and_step_throttles_routine_usage(api, monkeypatch):
    store = api.app.state.store
    rec = flight.Recorder()

    class GuardLock:
        def __enter__(self):
            raise AssertionError("drain() should not acquire lock when samples is empty")

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(rec, "lock", GuardLock())
    rec.drain()  # empty deque: returns before touching lock

    rec2 = flight.Recorder()
    sampler = flight.Flight(rec2, store, store.settings, stall_s=2.0)
    calls: list[float] = []
    orig_sample = sampler.usage.sample

    def counting_sample(wait_total=0.0):
        calls.append(flight._monotonic())
        return orig_sample(wait_total)

    monkeypatch.setattr(sampler.usage, "sample", counting_sample)
    now = 1000.0
    monkeypatch.setattr(flight, "_monotonic", lambda: now)

    rec2.beat = now
    sampler.step()
    assert len(calls) == 1  # first step always samples

    now += 0.25
    rec2.beat = now
    sampler.step()
    assert len(calls) == 1  # routine idle tick within USAGE_TICK skips /proc read

    now += flight.USAGE_TICK
    rec2.beat = now
    sampler.step()
    assert len(calls) == 2  # once USAGE_TICK elapses, routine sample runs again

    # Stall onset inside USAGE_TICK still forces an immediate sample for stall classification.
    rec2.beat = now - 3.0
    now += 0.25
    sampler.step()
    assert len(calls) == 3
