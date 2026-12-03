"""The event loop's lag probe as a Periodic (backend/flight.py `watch`, backend/loops.py): it rests half a second first,
then records how late that rest woke, on the event loop itself; the stop ends a rest at once, with no cancel; a failure
ends it; and as it ends the recorder stops calling the loop stalled. Rests are scripted on a fake clock or ended by the
stop, never waited out."""

import asyncio
import threading
import time
from types import SimpleNamespace

import pytest

from backend import flight
from backend import loops as loops_module
from backend.tests.helpers.loops import HANG, Script, offload


class Clock:
    """flight's `time`, with a perf_counter each scripted rest moves on by what the test says that rest took."""

    def __init__(self):
        self.now = 0.0

    def module(self):
        return SimpleNamespace(**{**{n: getattr(time, n) for n in dir(time)}, "perf_counter": lambda: self.now})


def test_the_probe_rests_half_a_second_first_then_records_each_rests_lag_on_the_event_loop(monkeypatch):
    clock, log = Clock(), []
    took = iter([0.625, 0.75, 0.5])  # each rest's seconds on the clock: 125 ms late, 250 ms late, then the stop
    script = Script(log, stop_at=3)

    async def rest(stop, seconds):
        clock.now += next(took)
        return await script(stop, seconds)

    monkeypatch.setattr(flight, "time", clock.module())
    monkeypatch.setattr(loops_module, "rest", rest)
    timing = flight.Timing()
    timing.recorder = flight.Recorder()
    periodic = flight.watch(timing)
    assert (periodic.name, periodic.wait_first, periodic.on_loop, periodic.catches) == ("timing", True, True, ())

    async def go():
        await asyncio.wait_for(periodic.run(asyncio.Event(), offload), HANG)
        return threading.get_ident()

    loop_thread = asyncio.run(go())
    assert log == [("rest", 0.5), ("rest", 0.5), ("rest", 0.5)], "half a second first, then between passes"
    assert list(timing.lag) == [125.0, 250.0], "each pass records the rest before it; the stopped rest none"
    assert [s for s in timing.recorder.samples if s[0] == "l"] == [("l", 125.0), ("l", 250.0)]
    assert timing.recorder.loop_thread == loop_thread, "recorded on the event loop's own thread"
    assert timing.recorder.beat is None, "a probe that stopped is not a stalled loop"
    assert periodic.passes == 2


def test_the_stop_ends_the_probes_rest_at_once_with_no_cancel(monkeypatch):
    timing = flight.Timing()
    timing.recorder = flight.Recorder()
    timing.recorder.beat = time.monotonic()
    periodic = flight.watch(timing, every=3600)  # a rest only the stop can end within the test
    real_rest = loops_module.rest

    async def go():
        resting = asyncio.Event()

        async def rest(stop, seconds):
            resting.set()
            return await real_rest(stop, seconds)

        monkeypatch.setattr(loops_module, "rest", rest)
        stop = asyncio.Event()
        task = asyncio.create_task(periodic.run(stop, offload))
        await asyncio.wait_for(resting.wait(), HANG)
        stop.set()
        await asyncio.wait_for(task, HANG)
        return task

    task = asyncio.run(go())
    assert not task.cancelled() and task.exception() is None, "it ended at the stop, not by a cancel"
    assert list(timing.lag) == [] and periodic.passes == 0, "a rest the stop ended records no lag"
    assert timing.recorder.beat is None


class Broken(flight.Recorder):
    def tick(self, lag_ms):
        raise RuntimeError("recorder broke")


def test_a_failure_ends_the_probe_and_still_clears_the_beat(monkeypatch):
    log = []
    monkeypatch.setattr(loops_module, "rest", Script(log, stop_at=99))
    timing = flight.Timing()
    timing.recorder = Broken()
    timing.recorder.beat = time.monotonic()
    periodic = flight.watch(timing)

    async def go():
        await asyncio.wait_for(periodic.run(asyncio.Event(), offload), HANG)

    with pytest.raises(RuntimeError, match="recorder broke"):
        asyncio.run(go())
    assert log == [("rest", 0.5)], "no rest or pass after the failure: the loop ended, and its worker is reported dead"
    assert periodic.passes == 1 and periodic.failures == 0, "a failure it does not catch is not counted, it ends it"
    assert timing.recorder.beat is None
