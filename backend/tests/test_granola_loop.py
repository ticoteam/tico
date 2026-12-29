"""Meeting notes sync's loop as a Periodic (backend/modules/channels/calls/granola_mcp.py `periodic`, backend/loops.py):
a pass at once, then one every 30 s, on the event loop where its syncs are tasks; a failed pass is dropped and the next
runs; as the loop ends, by its stop or by the way out's cancel, a sync still running is cancelled (`close`). Granola is
the shared fake provider over httpx.MockTransport; rests are scripted, never waited out on a clock."""

import asyncio
import logging
import threading

import pytest

from backend.modules.channels.calls import granola_mcp as G
from backend.tests.helpers.api import headers
from backend.tests.helpers.granola_mcp import BASE, Provider
from backend.tests.helpers.loops import HANG, Script, offload

ACTOR = "human:ana"


def test_a_pass_at_once_then_every_thirty_seconds_each_on_the_event_loop(api):
    service = api.app.state.granola
    log, threads = [], []

    async def tick():
        threads.append(threading.get_ident())
        log.append(("pass",))

    service.tick = tick
    periodic = service.periodic()
    periodic.rest = Script(log, stop_at=3)
    assert (periodic.name, periodic.wait_first, periodic.on_loop) == ("granola", False, True)

    async def go():
        await asyncio.wait_for(periodic.run(asyncio.Event(), offload), HANG)
        return threading.get_ident()

    loop_thread = api.portal.call(go)
    assert log == [("pass",), ("rest", 30), ("pass",), ("rest", 30), ("pass",), ("rest", 30)]
    assert threads == [loop_thread] * 3, "every pass ran on the event loop, where the syncs it starts are tasks"
    assert periodic.passes == 3


def finished(api, service):
    """Let a sync the connection started end, so the scheduled pass is the one that starts the next."""

    async def wait():
        job = service.jobs.get(ACTOR)
        if job is not None:
            await asyncio.wait_for(asyncio.shield(job), HANG)

    api.portal.call(wait)


def test_a_real_pass_starts_the_due_sync_and_records_its_run(api):
    provider = Provider(api)
    provider.connect()
    service = provider.service
    finished(api, service)
    provider.now += G.SCHEDULE + 1  # the scheduled sync is due again
    periodic = service.periodic()

    async def rest(stop, seconds):
        # The sync this pass started, run to its end before the stop (else the way out cancels it).
        job = service.jobs.get(ACTOR)  # gone already when the sync ended while the pass recorded its run
        if job is not None:
            await asyncio.wait_for(asyncio.shield(job), HANG)
        stop.set()
        return True

    periodic.rest = rest
    calls_before = len(provider.calls)
    api.portal.call(lambda: periodic.run(asyncio.Event(), offload))
    assert periodic.passes == 1 and periodic.failures == 0
    assert any(path == "/mcp" for path, _ in provider.calls[calls_before:]), "the sync called Granola"
    with api.app.state.store.read() as c:
        rows = [tuple(r) for r in c.execute("SELECT ok,result FROM system_runs WHERE job='meeting_sync'")]
    assert rows == [(1, "1 sync started")], "Automations > Routines records the pass"
    assert service.jobs == {}


def test_a_failed_pass_is_dropped_silently_and_the_next_runs(api, caplog):
    service = api.app.state.granola
    passes = []

    async def tick():
        passes.append(len(passes))
        if len(passes) == 1:
            raise RuntimeError("Granola broke")

    service.tick = tick
    periodic = service.periodic()
    periodic.rest = Script([], stop_at=2)
    with caplog.at_level(logging.DEBUG):
        api.portal.call(lambda: asyncio.wait_for(periodic.run(asyncio.Event(), offload), HANG))
    assert passes == [0, 1], "the pass after the failure ran"
    assert (periodic.passes, periodic.failures, periodic.last_error) == (2, 1, "RuntimeError")
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING], "dropped without a word, as before"


@pytest.mark.parametrize("ends_by", ["stop", "cancel"])
def test_a_sync_still_running_when_the_loop_ends_is_cancelled(api, ends_by):
    provider = Provider(api)
    provider.connect()
    service = provider.service
    finished(api, service)
    provider.now += G.SCHEDULE + 1

    async def go():
        started, cancelled = asyncio.Event(), []

        async def sync(actor):
            started.set()
            try:
                await asyncio.Event().wait()  # a sync that only a cancel ends
            except asyncio.CancelledError:
                cancelled.append(actor)
                raise

        service.sync = sync
        periodic = service.periodic()
        resting = asyncio.Event()

        async def rest(stop, seconds):
            await started.wait()
            resting.set()
            if ends_by == "stop":
                stop.set()
                return True
            await asyncio.Event().wait()  # a rest only the cancel ends

        periodic.rest = rest
        task = asyncio.create_task(periodic.run(asyncio.Event(), offload))
        await asyncio.wait_for(resting.wait(), HANG)
        if ends_by == "cancel":
            task.cancel()
        try:
            await asyncio.wait_for(task, HANG)
        except asyncio.CancelledError:
            assert ends_by == "cancel"
        return cancelled, task.cancelled()

    cancelled, was_cancelled = api.portal.call(go)
    assert cancelled == [ACTOR], "the loop's finish cancelled the sync it had started"
    assert was_cancelled == (ends_by == "cancel")
    assert service.jobs == {}


def test_a_second_close_waits_for_the_first_and_never_cuts_a_sync_waiting_for_its_write(api, monkeypatch):
    # The way out closes Granola twice: the loop's finish, then the lifespan's exit. The real sync, cancelled by the
    # first while its meeting import's write is on a thread, holds the person's lock until the write ends; a second
    # cancel must not cut that wait short.
    provider = Provider(api)
    service = provider.service
    write_started, release = threading.Event(), threading.Event()
    real_import = api.app.state.import_meeting

    def held_import(*args, **kwargs):
        write_started.set()
        release.wait(HANG)
        return real_import(*args, **kwargs)

    monkeypatch.setattr(api.app.state, "import_meeting", held_import)
    provider.connect()
    assert api.post(BASE + "/sync", headers=headers("ana-test")).json()["state"] == "syncing"  # imports the one note

    async def scenario():
        job, lock = service.jobs[ACTOR], service.lock(ACTOR)
        first = asyncio.create_task(service.close())  # the loop's finish
        while not job.cancelling():
            await asyncio.sleep(0)
        second = asyncio.create_task(service.close())  # the lifespan's exit, while the first still waits
        for _ in range(20):  # every step the second close could take before the write ends
            await asyncio.sleep(0)
        while_held = (lock.locked(), first.done(), second.done(), job.cancelling())
        release.set()
        await asyncio.wait_for(asyncio.gather(first, second), HANG)
        return while_held, lock.locked(), job.cancelled()

    try:
        assert write_started.wait(HANG), "the sync reached its import's write"
        while_held, locked_after, cancelled = api.portal.call(scenario)
    finally:
        release.set()
    assert while_held == (True, False, False, 1), "the lock held and both closes waited, with the sync cancelled once"
    assert (locked_after, cancelled, service.jobs) == (False, True, {})
