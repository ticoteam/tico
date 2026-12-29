"""The screen relay's control loop as a Periodic (backend/screen_relay.py `periodic`, backend/loops.py): a tick at once,
then one every 2 s, each on a thread; a failed tick marks the relay unhealthy with one warning and the next tick tries
again; as the loop ends, by its stop or by the way out's cancel, the relay is stopped and drained once and its client
closed. The relay is a fake over httpx.MockTransport; rests are scripted or ended by the stop, never a clock."""

import asyncio
import json
import logging
import threading

import httpx
import pytest

from backend.app import create_app
from backend.screen_relay import RemoteRegistry
from backend.store import H
from backend.tests.helpers.api import api_settings
from backend.tests.helpers.loops import HANG, Script, offload, run

UNAVAILABLE = "screen relay control unavailable; sockets are fenced by the permission lease"


class Relay:
    """A fake relay control API: what each request asked, and the answers a test sets."""

    def __init__(self):
        self.calls = []  # (path, op or None, body)
        self.reports = []  # handed out once, on the next heartbeat
        self.refuse = set()  # paths or ops answered 503
        self.lease = ""

    def __call__(self, request):
        body = json.loads(request.content) if request.content else {}
        path, op = request.url.path, body.get("op")
        self.calls.append((path, op, body))
        if path in self.refuse or op in self.refuse:
            return httpx.Response(503, json={})
        if path == "/control/v1/hello":
            return httpx.Response(200, json={"challenge": "c", "boot": "boot-1"})
        if path == "/control/v1/start":
            self.lease = body["lease"]
            return httpx.Response(200, json={"boot": "boot-1"})
        assert path == "/control/v1/command", path
        if op == "heartbeat":
            reports, self.reports = self.reports, []
            return httpx.Response(200, json={"boot": "boot-1", "reports": reports})
        return httpx.Response(200, json={"boot": "boot-1"})

    def ops(self, op):
        return [body for _, seen, body in self.calls if seen == op]


@pytest.fixture
def relay(tmp_path):
    app = create_app(api_settings(tmp_path))
    app.state.store.initialize()
    fake = Relay()
    registry = RemoteRegistry(app.state.store)
    registry.http.close()
    registry.http = httpx.Client(base_url="http://relay.test", transport=httpx.MockTransport(fake))
    return registry, fake


def test_the_relay_ticks_at_once_then_every_two_seconds_each_on_a_thread(relay):
    registry, _ = relay
    log, threads = [], []

    def tick():
        threads.append(threading.get_ident())
        log.append(("pass",))

    registry.tick = tick
    periodic = registry.periodic()
    periodic.rest = Script(log, stop_at=3)
    assert (periodic.name, periodic.wait_first, periodic.on_loop) == ("screen_relay", False, False)
    run(periodic)
    assert log == [("pass",), ("rest", 2), ("pass",), ("rest", 2), ("pass",), ("rest", 2)]
    assert periodic.passes == 3 and periodic.failures == 0
    assert threading.get_ident() not in threads, "each tick ran on a thread, never the event loop's"


def test_a_real_tick_records_the_relays_report_and_acknowledges_it_on_the_next(relay):
    registry, fake = relay
    registry.start()  # as the lifespan does before the loop starts
    with registry.store.transaction() as c:
        H.event(c, "human:ana", "runner.screen_open", "run_1", {"session_id": "s1", "relay_lease": fake.lease})
    fake.reports = [
        {
            "id": "s1",
            "runner_id": "run_1",
            "lease": fake.lease,
            "actor": "human:ana",
            "control": False,
            "seconds": 7,
            "code": 1000,
        }
    ]
    periodic = registry.periodic()
    periodic.rest = Script([], stop_at=2)
    run(periodic)
    assert periodic.passes == 2 and periodic.failures == 0
    with registry.store.read() as c:
        (detail,) = [
            json.loads(row[0])
            for row in c.execute("SELECT detail FROM events WHERE action='runner.screen_close' AND target='run_1'")
        ]
    assert detail == {"session_id": "s1", "control": False, "seconds": 7, "code": 1000}
    first, second = fake.ops("heartbeat")
    assert first["ack"] == [] and second["ack"] == ["s1"], "the report is acknowledged on the next tick"
    assert len(fake.ops("stop")) == 1 and registry.http.is_closed, "the stop wound the relay down and closed it"


def test_a_failed_tick_marks_the_relay_unhealthy_with_a_warning_and_the_next_tick_tries_again(relay, caplog):
    registry, fake = relay
    fake.refuse.add("/control/v1/hello")  # a real tick of an unhealthy relay starts it again, and that fails
    periodic = registry.periodic()
    periodic.rest = Script([], stop_at=2)
    with caplog.at_level(logging.WARNING, logger="backend.screen_relay"):
        run(periodic)
    hellos = [path for path, _, _ in fake.calls if path == "/control/v1/hello"]
    assert len(hellos) == 2, "the second tick tried again"
    assert (periodic.passes, periodic.failures, periodic.last_error) == (2, 2, "Problem")
    assert not registry.healthy
    warnings = [r for r in caplog.records if r.name == "backend.screen_relay"]
    assert [(r.levelno, r.getMessage()) for r in warnings] == [(logging.WARNING, UNAVAILABLE)] * 2
    assert fake.ops("stop") == [], "an unhealthy relay is not asked to stop"
    assert registry.http.is_closed


def test_a_failed_stop_on_the_way_out_is_swallowed_and_the_client_still_closes(relay):
    registry, fake = relay
    registry.start()
    fake.refuse.add("stop")
    periodic = registry.periodic()
    periodic.rest = Script([], stop_at=1)
    run(periodic)  # the loop ends cleanly: the Problem from the stop never escapes it
    assert len(fake.ops("stop")) == 1 and not registry.healthy
    assert registry.http.is_closed


def test_a_cancel_mid_rest_still_winds_the_relay_down_once(relay):
    registry, fake = relay
    registry.start()
    periodic = registry.periodic()

    async def go():
        resting = asyncio.Event()

        async def rest(stop, seconds):
            resting.set()
            await asyncio.Event().wait()  # a rest only the cancel ends

        periodic.rest = rest
        task = asyncio.create_task(periodic.run(asyncio.Event(), offload))
        await asyncio.wait_for(resting.wait(), HANG)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, HANG)

    asyncio.run(go())
    assert periodic.passes == 1
    assert len(fake.ops("stop")) == 1 and not registry.healthy, "stopped and drained once"
    assert registry.http.is_closed


def test_idle_screen_relay_tick_takes_zero_write_transactions(relay, monkeypatch):
    """An idle screen relay heartbeat with no reports, exit usage, prune or link changes takes zero write locks."""
    registry, _fake = relay
    registry.start()
    registry.tick()  # initial tick syncs model_links and prune timestamp

    txns = []
    real_txn = registry.store.transaction

    def counted_txn(*args, **kwargs):
        txns.append(1)
        return real_txn(*args, **kwargs)

    monkeypatch.setattr(registry.store, "transaction", counted_txn)
    for _ in range(5):
        registry.tick()
    assert txns == []
    registry.http.close()
