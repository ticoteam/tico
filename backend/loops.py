# pyright: strict
"""The lifespan's periodic background loops (backend/app.py `_lifespan`): each one a `Periodic`, kept in one `Loops`
registry per run of the lifespan, each pass run under `request_guard`.

- A `Periodic` is a loop's whole schedule in one place: its worker's name, its pass (`work`, a blocking call run on a
  thread unless it runs `on_loop`), the seconds between passes (`every`: a number, or a callable read after each pass, so a loop that sets its
  own pace keeps doing so), whether it rests before its first pass (`wait_first`: one interval, or `first_wait` seconds
  when the first rest is its own), its rests (`rest`: by default a wait the stop ends; a loop a kick can wake early
  brings its own), what runs on the event loop as each pass is handed on (`before_pass`: physical mail takes its kick
  there, so a kick that comes while the pass waits for a thread is kept for the next) and what a failed pass does
  (`on_error`: by default nothing, and the next pass tries again). The failures it hands to `on_error` are the ones in
  `catches` (every Exception by default): any other one ends the loop, and the lifespan reports its worker dead
  (Health, Agent Ops), as a loop that caught only some did before. It counts
  its passes and failures and says whether a pass is in flight in its task (`running`) and whether its work still runs
  on a thread (`in_thread`): a pass whose await the way out cancelled is no longer running, but its thread runs on
  until its work returns, and only then is the pass counted. A test reads where a loop is instead of guessing from the
  clock.
- `Loops` is one lifespan run's registry. It starts each Periodic as a worker of that run (backend/lifespan_workers.py
  `Workers`: its way out waits for the worker, cancels it at the deadline and fences a pass's thread), refuses a second
  loop of one name, and every loop in it ends on the run's one stop event. A rest ends the moment that event is set; a
  pass in flight finishes first, and a pass handed on but still waiting for a free thread never starts. Another run of
  the lifespan (a test serving one app twice) has a registry of its own: nothing is kept per process, unlike
  backend/background.py's thread workers.
- `request_guard` is to one pass what backend/app.py's `request_guard` middleware is to a request. The pass runs with
  every value that middleware sets for a request (REQUEST_SCOPED: who acts through which assistant, by token, in which
  run, for whose delegation, and the wake cause) at its default, so what a pass writes is the server's own and never
  carries an identity from whatever started the loop; the values are put back after. An Exception the pass raises is
  handed to the loop's `on_error` and ends the pass, never the loop, unless the loop does not catch it (`catches`). A
  cancel (the way out's deadline) and every other BaseException pass through.

A loop that keeps state between passes keeps it on the object whose method is its pass (read_deps, file_library,
thread_retention). A pass that may run long still checks its own stop part way (a threading.Event the lifespan sets
beside this one), and the way out waits for it as for any pass in flight.

- A pass that is async work, or that measures the event loop itself, runs on the event loop (`on_loop`: granola's sync
  starts, the timing probe), never on a thread; it is counted when it ends, cancelled or not.
- A loop that tears down after its last pass says how (`finish`, on the event loop, awaited when it returns an
  awaitable): it runs once as the loop ends, by its stop, by a failure it does not catch, or by the way out's cancel, as
  the `finally` of the loops it replaces did (screen_relay drains and closes its relay, granola cancels its syncs).
- A loop that work queued by a request wakes early rests on a `Bell` (file_metadata): any thread rings it, and a rest
  waiting on it ends at once.

The scheduler (its drains and outside polls start and stop with it), the storage copy (it ends after a good pass, and a
new target starts another) and inbound's tests' seam are not Periodics yet. Finance's upkeep and its demo ticks are, started
by Finance's own lifespan (backend/modules/finance/finance/lifespan.py); its workers are still backend/background.py threads."""

import asyncio
import contextvars
import inspect
import logging
import os
import threading
from collections.abc import Awaitable, Callable, Coroutine, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Protocol

from . import hubdb_audit, wake_rules

log = logging.getLogger("tico.loops")

# What backend/request_guard.py sets for a request, each with its default: a pass never inherits them.
REQUEST_SCOPED: tuple[tuple[contextvars.ContextVar[Any], Any], ...] = (
    (hubdb_audit.VIA, ""),
    (hubdb_audit.BY_TOKEN, False),
    (hubdb_audit.RUN, ""),
    (hubdb_audit.DELEGATION, None),
    (hubdb_audit.DELEGATION_ORIGIN, None),
    (wake_rules.CAUSE, ""),
)


class Runner(Protocol):
    """What a lifespan run gives its loops (backend/lifespan_workers.py `Workers`)."""

    def task(self, name: str, work: Coroutine[Any, Any, Any]) -> "asyncio.Task[Any]": ...

    def offload(
        self, name: str, work: Callable[..., Any], *args: object, unless: Callable[[], bool] | None = None
    ) -> Awaitable[Any]: ...


async def rest(stop: asyncio.Event, seconds: float) -> bool:
    """Wait up to `seconds` for `stop`; whether it was set."""
    try:
        await asyncio.wait_for(stop.wait(), seconds)
    except TimeoutError:
        pass
    return stop.is_set()


async def _settle(value: object) -> None:
    """Await what a hook returned when it is awaitable (an async pass or finish); a plain return is already done."""
    if inspect.isawaitable(value):
        await value


class Bell:
    """What work queued from any thread rings so that a loop's rest ends at once (`set()`, as on the threading.Event it
    replaces). A ring while no rest waits is kept for the next rest, and the rest it ends takes it (clears it), as
    `wake.wait(); wake.clear()` did on the loop's own thread."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._rung = False
        self._waiters: list[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = []

    def set(self) -> None:
        with self._lock:
            self._rung = True
            waiters = list(self._waiters)
        for loop, event in waiters:
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:  # that event loop has closed: nothing rests there any more
                pass

    def is_set(self) -> bool:
        return self._rung

    def clear(self) -> None:
        with self._lock:
            self._rung = False

    async def wait(self, stop: asyncio.Event, seconds: float) -> bool:
        """Rest up to `seconds`, ended early by a ring or by `stop`; whether `stop` was set. The ring is taken."""
        rung = asyncio.Event()
        waiter = (asyncio.get_running_loop(), rung)
        with self._lock:
            if self._rung:
                rung.set()
            self._waiters.append(waiter)
        waits = [asyncio.ensure_future(rung.wait()), asyncio.ensure_future(stop.wait())]
        try:
            await asyncio.wait(waits, timeout=seconds, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for wait in waits:
                wait.cancel()
            with self._lock:
                self._waiters.remove(waiter)
                if rung.is_set():  # taken; a ring still on its way to this loop is kept for the next rest
                    self._rung = False
        return stop.is_set()


def _ignore(_exc: Exception) -> None:
    """The default on a failed pass: the next one tries again, and the pass keeps its own error (a state row)."""


@dataclass(eq=False)
class Periodic:
    """One background loop: `work()` on a thread every `every` seconds until the lifespan's stop (see the module)."""

    name: str
    work: Callable[[], object]
    every: float | Callable[[], float]
    wait_first: bool = False
    on_error: Callable[[Exception], object] = _ignore
    rest: Callable[[asyncio.Event, float], Awaitable[bool]] = rest
    first_wait: float | None = None  # the first rest's seconds, when it is not one interval: a rest first, always
    catches: tuple[type[Exception], ...] = (Exception,)  # the failures `on_error` takes; any other ends the loop
    before_pass: Callable[[], object] | None = None  # run on the event loop just before each pass is handed to a thread
    on_loop: bool = False  # the pass runs on the event loop, awaited when `work` returns an awaitable: never a thread
    finish: Callable[[], object] | None = (
        None  # run on the event loop once the loop ends, however it ends (see the module)
    )
    passes: int = field(default=0, init=False)  # passes whose work ended on its thread, failed ones too
    failures: int = field(default=0, init=False)
    last_error: str = field(default="", init=False)  # the type name of the last failure, never its message
    running: bool = field(default=False, init=False)  # a pass is in flight in the loop's task
    in_thread: bool = field(default=False, init=False)  # a pass's work runs on its thread, cancelled or not

    def __post_init__(self) -> None:
        if self.first_wait is not None:
            self.wait_first = True

    def interval(self) -> float:
        return self.every() if callable(self.every) else self.every

    async def run(self, stop: asyncio.Event, offload: Callable[..., Awaitable[Any]]) -> None:
        """The loop: rest first when it waits first, then a pass and a rest, until `stop` is set; then its `finish`,
        also when a failure it does not catch or a cancel ends it."""
        try:
            await self._passes(stop, offload)
        finally:
            if self.finish is not None:
                await _settle(self.finish())

    async def _passes(self, stop: asyncio.Event, offload: Callable[..., Awaitable[Any]]) -> None:
        if self.wait_first:
            first = self.interval() if self.first_wait is None else self.first_wait
            if await self.rest(stop, first):
                return
        while not stop.is_set():
            with request_guard(self):
                if self.before_pass is not None:
                    self.before_pass()
                if self.on_loop:
                    await self._pass_on_loop()
                else:
                    # A pass still waiting for a free thread when the stop comes never starts (`unless`).
                    await offload(self.name, self._pass, unless=stop.is_set)
            if await self.rest(stop, self.interval()):
                return

    async def _pass_on_loop(self) -> None:
        """One pass's work, on the event loop: counted when it ends, by a return, a failure or a cancel."""
        try:
            await _settle(self.work())
        finally:
            self.passes += 1

    def _pass(self) -> object:
        """One pass's work, on its thread: the pass ends, and is counted, when its work does."""
        self.in_thread = True
        try:
            return self.work()
        finally:
            self.in_thread = False
            self.passes += 1

    def snapshot(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "passes": self.passes,
            "failures": self.failures,
            "last_error": self.last_error,
            "running": self.running,
            "in_thread": self.in_thread,
        }


@contextmanager
def request_guard(loop: Periodic) -> Generator[None]:
    """One pass of `loop`, guarded as a request is (see the module). A loop has one pass at a time: a guard entered while
    another is open for the same loop raises before it changes anything. A failing `on_error` is logged, and the loop
    goes on; a cancel from it still passes through. A failure the loop does not catch passes through, uncounted: it
    ends the loop, and its worker's death is the report."""
    if loop.running:
        raise RuntimeError(f"loop {loop.name!r} already has a pass in flight")
    tokens = [(var, var.set(default)) for var, default in REQUEST_SCOPED]
    loop.running = True
    try:
        yield
    except Exception as exc:  # a failure the loop catches goes to its on_error and ends only the pass
        if not isinstance(exc, loop.catches):
            raise
        loop.failures += 1
        loop.last_error = type(exc).__name__
        try:
            loop.on_error(exc)
        except Exception:  # a reporter that fails must not end the loop it reports for
            log.error("Loop %s could not report its failed pass", loop.name, exc_info=True)
    finally:
        loop.running = False
        for var, token in reversed(tokens):
            var.reset(token)


# Staggered initial rests (seconds) for non-urgent periodic loops started in a served lifespan so a restart does
# not fire every background loop at T=0s. Urgent loops (timing, media, screen_relay) stay immediate.
STARTUP_STAGGER: dict[str, float] = {
    "inbound": 15.0,
    "docs": 20.0,
    "hook_relay": 25.0,
    "directory": 35.0,
    "granola": 45.0,
    "postal_mail": 55.0,
    "letters": 65.0,
    "thread_retention": 75.0,
    "compute_jobs": 80.0,
    "pool_keeper": 95.0,
    "finance_upkeep": 85.0,
    "finance_demo": 90.0,
}


class Loops:
    """One lifespan run's periodic loops: started on its workers, ended by its `stop` (see the module)."""

    def __init__(self, workers: Runner, stop: asyncio.Event, *, stagger: bool | None = None) -> None:
        self.workers, self.stop = workers, stop
        self.stagger = (os.environ.get("TICO_START_JOBS") != "inline") if stagger is None else stagger
        self.loops: dict[str, Periodic] = {}
        self.tasks: dict[str, asyncio.Task[Any]] = {}

    def start(self, loop: Periodic) -> "asyncio.Task[Any]":
        """Start `loop` as this run's worker of its name. A second loop of one name, or a start after the stop, is a
        bug in the lifespan, and raises."""
        if loop.name in self.loops:
            raise ValueError(f"a loop named {loop.name!r} already runs in this lifespan")
        if self.stop.is_set():
            raise RuntimeError(f"the lifespan is stopping: loop {loop.name!r} does not start")
        if self.stagger and not loop.wait_first and loop.first_wait is None and loop.name in STARTUP_STAGGER:
            loop.first_wait = STARTUP_STAGGER[loop.name]
            loop.wait_first = True
        task = self.workers.task(loop.name, loop.run(self.stop, self.workers.offload))
        # Published only once the workers took it: a refused start leaves the registry as it was.
        self.loops[loop.name], self.tasks[loop.name] = loop, task
        return task

    def names(self) -> list[str]:
        return sorted(self.loops)

    def get(self, name: str) -> Periodic:
        return self.loops[name]

    def snapshot(self) -> list[dict[str, Any]]:
        """Each loop's counts, and whether its worker has ended, by name."""
        return [{**self.loops[name].snapshot(), "ended": self.tasks[name].done()} for name in self.names()]
