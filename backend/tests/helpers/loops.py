"""Driving the lifespan's periodic loops (backend/loops.py) in a test: rests scripted, never waited out on a clock."""

import asyncio

from backend.loops import Periodic

HANG = 30  # seconds before a test calls a wait hung; never a pace the code is held to


class Script:
    """A loop's rests, scripted: each records the seconds it was asked for in `log`, and the `stop_at`-th sets the stop
    and ends the loop, as the lifespan's way out would."""

    def __init__(self, log, stop_at):
        self.log, self.stop_at, self.rests = log, stop_at, 0

    async def __call__(self, stop, seconds):
        self.rests += 1
        self.log.append(("rest", seconds))
        if self.rests >= self.stop_at:
            stop.set()
        return stop.is_set()


async def offload(name, work, *args, unless=None):
    """A pass on a thread, as backend/lifespan_workers.py `Workers.offload` runs it: never started once `unless()`."""

    def start():
        return None if unless is not None and unless() else work(*args)

    return await asyncio.to_thread(start)


def run(periodic, offload=offload):
    """`periodic` run on its own until its script stops it, with passes on threads as the lifespan runs them."""

    async def go():
        stop = asyncio.Event()
        await asyncio.wait_for(periodic.run(stop, offload), HANG)

    asyncio.run(go())


def worker(name, body):
    """A loop whose whole life is `body(stop)`: a test's stand-in for a lifespan worker that dies, ignores its stop, or
    waits for it. Started where the real loop is (its `periodic()`), so it is that loop's worker by name."""

    async def rest(stop, _seconds):
        await body(stop)
        return True

    return Periodic(name, lambda: None, every=0, wait_first=True, rest=rest)
