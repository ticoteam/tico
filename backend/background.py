# pyright: strict
"""The server's long-lived background threads, beside backend/drains.py and backend/scheduler.py: a worker, watcher,
poller or listener that runs for the server's (or its owner's) life starts here, by name, as a daemon thread, and is
kept in one registry while it runs.

`start` starts one such thread; its owner keeps its own stop signal. `Loop` is a worker that loops until its stop event
and is woken by a `Bell` (the webhook deliveries, Finance's workers): started, or restarted when it died, and stopped
the same way each time. `stop_all` stops every Loop at shutdown (`stop_loops` only the ones a module owns): each stop
event set and bell rung first, then one short deadline for all their joins, so a worker in a slow call is left as a
restart leaves it.

A one-off job, a per-request worker or a pool starts its own thread or executor, not here."""

import threading
import time
from collections.abc import Callable, Iterable
from typing import Any, Protocol

STOP_WAIT = 5.0  # seconds a shutdown waits for the Loops' threads, all of them together

_lock = threading.Lock()
_threads: set[threading.Thread] = set()  # every thread started here and not yet seen dead
_loops: list["Loop"] = []


def _monotonic() -> float:
    """The joins' clock: a test advances it instead of patching time."""
    return time.monotonic()


class Joinable(Protocol):
    def join(self, timeout: float | None = None) -> None: ...


def start(name: str, target: Callable[..., object], *args: Any) -> threading.Thread:
    """`target(*args)` on a named daemon thread, started and registered."""
    thread = threading.Thread(target=target, args=args, name=name, daemon=True)
    thread.start()  # before it is registered: a thread not started yet is not alive, and the prune would drop it
    with _lock:
        _threads.difference_update([t for t in _threads if not t.is_alive()])
        _threads.add(thread)
    return thread


def running() -> list[str]:
    """The names of the registered threads still running."""
    with _lock:
        return sorted(t.name for t in _threads if t.is_alive())


def join(threads: Iterable[Joinable], timeout: float | None) -> None:
    """Join each thread, all within one `timeout` (None waits for each), not `timeout` per thread."""
    end = None if timeout is None else _monotonic() + timeout
    for thread in threads:
        thread.join(None if end is None else max(0.0, end - _monotonic()))


class Bell:
    """A doorbell for a worker: `ring` wakes every waiter, and one that was busy when it rang does not sleep through it."""

    def __init__(self) -> None:
        self.cond, self.rung = threading.Condition(), 0

    def ring(self) -> None:
        with self.cond:
            self.rung += 1
            self.cond.notify_all()

    def wait(self, seen: int, timeout: float) -> int:
        with self.cond:
            if self.rung == seen:
                self.cond.wait(timeout)
            return self.rung


class Loop:
    """A worker that runs `target(*args, halt)` until its `halt` event is set, on `count` threads named after it. `wake`
    (its bell's ring) gets it out of its wait when it stops."""

    def __init__(self, name: str, wake: Callable[[], None]) -> None:
        self.name, self.wake = name, wake
        self.lock = threading.Lock()
        self.halt = threading.Event()
        self.threads: list[threading.Thread] = []
        self.pending: tuple[Callable[..., object], tuple[Any, ...], int, Callable[[], None] | None] | None = None
        self.waiter: threading.Thread | None = None  # the thread that runs `pending` once the old threads exit
        with _lock:
            _loops.append(self)

    def start(
        self, target: Callable[..., object], *args: Any, count: int = 1, before: Callable[[], None] | None = None
    ) -> None:
        """Start the threads that are not running (the ones that died, or all of them after `stop`, with a new event).
        While a stop still has a thread running (it is waiting on it, or gave up), no second copy starts beside it: the
        start waits, and a `-restart` thread runs it once every old thread has exited, unless a stop comes first.
        `before` runs once, under the lock, just before any start."""
        with self.lock:
            self.threads = [t for t in self.threads if t.is_alive()]
            if self.halt.is_set():
                if self.threads:
                    self.pending = (target, args, count, before)
                    if self.waiter is None:
                        self.waiter = start(f"{self.name}-restart", self._restart, list(self.threads))
                    return
                self.halt = threading.Event()
            self._spawn(target, args, count, before)

    def _spawn(
        self, target: Callable[..., object], args: tuple[Any, ...], count: int, before: Callable[[], None] | None
    ) -> None:
        """Under the lock: start the threads short of `count` on the current event."""
        self.pending = None
        if len(self.threads) < count and before is not None:
            before()
        while len(self.threads) < count:
            name = self.name if count == 1 else f"{self.name}-{len(self.threads)}"
            self.threads.append(start(name, target, *args, self.halt))

    def _restart(self, old: list[threading.Thread]) -> None:
        """The waiting start's own thread: join the old threads until they have exited, then run it, unless a stop
        dropped it meanwhile. Threads still alive when it looks (a start ran and was stopped while it joined) are
        joined in turn, so a start waiting on them is never left without this thread."""
        while True:
            join(old, None)
            with self.lock:
                self.threads = [t for t in self.threads if t.is_alive()]
                if self.pending is not None and self.halt.is_set() and self.threads:
                    old = list(self.threads)
                    continue
                self.waiter = None
                if self.pending is None or not self.halt.is_set():
                    return
                self.halt = threading.Event()
                self._spawn(*self.pending)
                return

    def stopped(self) -> bool:
        """A stop is in force and no start has been asked for since."""
        with self.lock:
            return self.halt.is_set() and self.pending is None

    def signal(self) -> list[threading.Thread]:
        """Set the stop event, drop a start still waiting on the last stop, and ring the bell; the threads to join.
        Under the lock: a start under way finishes first and its threads are among them, and no start swaps the event
        between this set and that read."""
        with self.lock:
            self.halt.set()
            self.pending = None
            threads = list(self.threads)
        self.wake()
        return threads

    def forget(self, joined: list[threading.Thread]) -> None:
        """Drop the threads a stop joined that have ended. One still running when the join gave up stays, so a start
        runs no second copy beside it until it ends; one a start made since stays too."""
        with self.lock:
            self.threads = [t for t in self.threads if t not in joined or t.is_alive()]

    def stop(self, timeout: float = STOP_WAIT) -> None:
        """Set the stop event, ring the bell and join the threads within `timeout` seconds all told."""
        joined = self.signal()
        join(joined, timeout)
        self.forget(joined)


def stop_all(timeout: float = STOP_WAIT) -> None:
    """Stop every Loop: all their stop events set and bells rung first, then one `timeout` for all the joins."""
    with _lock:
        loops = list(_loops)
    stop_loops(loops, timeout)


def stop_loops(loops: Iterable[Loop], timeout: float = STOP_WAIT) -> None:
    """Stop these Loops (a module's own workers, backend/modules/finance/finance/lifespan.py) as `stop_all` stops every one."""
    joined = [(loop, loop.signal()) for loop in loops]
    join([thread for _, threads in joined for thread in threads], timeout)
    for loop, threads in joined:
        loop.forget(threads)
