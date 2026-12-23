# pyright: strict
"""Finance's background work, owned by Finance and started with each run of the app's lifespan
(backend/module_lifespans.py; backend/modules/finance/registration.py registers `start`). Core's scheduler and app no longer
start, restart or sweep any of it.

- The workers, each a thread of its own (backend/background.py `Loop`) that a commit's doorbell wakes: the Gateway worker
  (gateway_sync.py: the key's self cap and its usage meter), the bank worker (sync.py: Mercury, Stripe and Brex, with its
  first backfill paced at BACKFILL_PAUSE), the books worker (books_sync.py: the mirror's pass, the next page at once while
  the books are still read in full) and the ad spend import (ad_import.py). They run when the timers do and in a
  rehearsal, where they only record what they would send as withheld (the ad import starts none). They stop with the
  run's other background Loops (backend/background.py `stop_all`, one join deadline for all).
- Finance upkeep (`Upkeep`, the "finance_upkeep" loop while the timers run, as often as the scheduler's pass that ran
  it before: every Automations > Routines > Heartbeat seconds, never under UPKEEP_SECONDS): restarts a Gateway or
  bank worker that died, sets Finance up and builds the Finance Owner, drains waiting `finance.*` events, ends expired
  holds, posts usage and prepaids, watches documents, opens next month's period, looks for subscriptions, and hourly
  ends the actions whose OK was given or taken back (`ok_sweep`, durably). Each step has its own short transaction; one
  run of "finance_upkeep" is recorded per pass for Automations > Routines.
- A demo (no scheduler) runs the bank worker and the short demo jobs (waiting events, documents) every DEMO_SECONDS,
  only when a developer's local Mercury (TICO_MERCURY_BASE, scripts/finance_e2e.sh) stands in for the real one. With
  no background stop in such a run, Finance stops that worker (and only that one) itself.
- Turning back on after Finance was off (A-6, finance/turn_off.py): before any worker starts, the inbox rows kept while
  off are set aside; then one "finance_catch_up" thread checks the org again, opens the missed periods, runs a full bank
  and books sync, and only then hands the kept inbox back (each event taken in by its version) and registers the
  webhook presets again. Upkeep does not drain events while it runs; a catch-up that fails ends it all the same.

The vault each worker uses is the one this run's app was built with; what Finance seals reads the vault bound to the
store that handed out the connection (store/tico.py `_cipher`), never one another app left behind."""

import logging
import threading
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

from .... import area_hooks, background
from .... import system_routines as _system_routines
from ....loops import Periodic
from ....module_lifespans import Run

log = logging.getLogger("tico.finance.lifespan")
SR: Any = _system_routines  # untyped
UPKEEP_SECONDS = 10.0  # Finance upkeep's shortest rest, the scheduler pass's floor (backend/heartbeat.py REST_FLOOR)
DEMO_SECONDS = 3.0  # the demo's short Finance jobs, as often as its keep-alive tick


def _actions() -> Any:
    from . import actions

    return actions


def _workers() -> Any:
    """Finance's four worker modules, read at each call (a test's patch included)."""
    from . import ad_import, books_sync, gateway_sync, sync

    return gateway_sync, sync, books_sync, ad_import


def stamp(at: datetime) -> str:
    return at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def start(run: Run) -> None:
    """Finance's part of one run of the lifespan (see the module)."""
    gateway_sync, sync, books_sync, ad_import = _workers()
    # Back On after being off (turn_off.py): the inbox kept from before is set aside before any worker reads it.
    catching_up = run.timers and _turn_off().set_aside(run.store)
    if run.timers or run.rehearsal:
        # Stopped on the way out with every other background Loop, under their one join deadline: the app registers
        # backend/background.py's `stop_all` for each run whose timers or rehearsal run (backend/app.py `_lifespan`).
        gateway_sync.start(run.store, run.vault, run.settings, rehearsal=run.rehearsal)
        if not catching_up:  # else the catch-up starts them once its full sync has run (turn_off.catch_up)
            sync.start(run.store, run.vault, rehearsal=run.rehearsal)
            books_sync.start(run.store, run.vault, run.settings, rehearsal=run.rehearsal)
        ad_import.start(run.store, run.vault, rehearsal=run.rehearsal)
    if catching_up:
        # A worker of this run: stopped with the others on the way out (between its steps), waited for before the
        # store closes.
        halt = threading.Event()
        run.workers.on_stop("finance_catch_up", halt.set)
        run.workers.job("finance_catch_up", catch_up, run.store, run.vault, run.settings, halt)
    if run.timers:
        upkeep = Upkeep(run.store, onboarding=run.onboarding, auth=run.auth)
        run.loops.start(upkeep.periodic(_reporter(run.telemetry, "finance_upkeep")))
    if run.demo and run.vault is not None and _local_mercury():
        sync.start(run.store, run.vault)  # already running when the timers are on too: a second start is a no-op
        run.loops.start(
            Periodic("finance_demo", lambda: demo_tick(run.store), every=DEMO_SECONDS, on_error=_logged("finance_demo"))
        )
        if not (run.timers or run.rehearsal):
            # No background stop in a demo's run: Finance stops the bank worker it started (never the other workers,
            # which another run in the process may own), signalled with the other stops, then joined after the workers.
            run.workers.on_stop("finance", lambda: stop_demo(0))
            run.workers.on_exit_thread("finance", stop_demo)


def _turn_off() -> Any:
    from . import turn_off

    return turn_off


def catch_up(store: Any, vault: Any, settings: Any, halt: threading.Event | None = None) -> list[str]:
    """Finance's catch-up after it was off, a job of this run (turn_off.catch_up): a full bank pass and the books read
    through, then the inbox kept from before, then the bank and books workers and the webhook presets. One that fails
    hands the backlog on as it is, with the owner told; the workers start all the same, unless the app is stopping."""
    _gateway, sync, books_sync, _ads = _workers()
    halt = halt or threading.Event()

    def resume() -> None:
        sync.start(store, vault)
        books_sync.start(store, vault, settings)

    try:
        return list(
            _turn_off().catch_up(
                store,
                sync_bank=lambda: sync.step(store, vault),
                sync_books=lambda: books_sync.pass_once(
                    store, vault, settings, now=stamp(datetime.now(timezone.utc)), triggers=False
                ),
                books_reading=lambda: books_sync.reading(store),
                resume=resume,
                halt=halt,
            )
        )
    except Exception as exc:
        log.exception("Finance's catch-up after being off failed; its backlog is handed on as it is")
        if not halt.is_set():  # never leave Finance's events held back until another start
            _turn_off().give_up(store, f"the catch-up failed: {type(exc).__name__}")
        return []
    finally:
        if not halt.is_set():
            resume()  # a second start is a no-op


def stop_demo(timeout: float = background.STOP_WAIT) -> None:
    """Stop the bank worker a demo started: its stop event set and doorbell rung, then up to `timeout` for its join."""
    _gateway, sync, _books, _ads = _workers()
    background.stop_loops([sync._worker], timeout)  # pyright: ignore[reportPrivateUsage] - the bank worker module's own Loop


def _local_mercury() -> bool:
    from . import mercury

    return mercury.base_url() != mercury.BASE


def _reporter(telemetry: Any, key: str) -> Callable[[Exception], None]:
    def report(exc: Exception) -> None:
        log.error("Finance %s pass failed: %s", key, type(exc).__name__)
        if telemetry is not None:
            telemetry.capture(key, exc)

    return report


def _logged(key: str) -> Callable[[Exception], None]:
    return _reporter(None, key)


def demo_tick(store: Any) -> None:
    """The demo's short Finance jobs, once Finance is set up: waiting events, then documents (bills due, reminders), so
    payments and approvals can be tried without the scheduler."""
    finance = _actions()
    from . import reads as finance_reads

    with store.read() as c:
        if not finance_reads.is_set_up(c):
            return
    for step in (finance.drain_events, finance.watch_documents):
        with store.transaction() as c:
            step(c)


class Upkeep:
    """Finance's short jobs (backend/modules/finance/finance/jobs.py), each in its own short transaction and none on the network:
    waiting `finance.*` events every pass, run holds past expiry every ten minutes, Gateway usage postings hourly (the
    Gateway worker fetches the meter), bills due, reminders, the cash alert and ready closes hourly, setup when missing,
    next month's period daily, and hourly the actions whose OK was given or taken back."""

    def __init__(self, store: Any, onboarding: Any = None, auth: Any = None) -> None:
        self.store, self.onboarding, self.auth = store, onboarding, auth  # the Finance Owner is built once set up
        self.checked: dict[str, datetime] = {}  # Finance job -> its last start in this run
        self.rest = UPKEEP_SECONDS  # the rest before the next pass, read at the end of each (`tick`)

    def periodic(self, on_error: Callable[[Exception], object] | None = None) -> Periodic:
        return Periodic("finance_upkeep", self.tick, every=self.seconds, on_error=on_error or _logged("finance_upkeep"))

    def seconds(self) -> float:
        """The rest before the next pass, as the last pass read it: the loop asks on the event loop, never the database."""
        return self.rest

    def due(self, key: str, at: datetime, every: timedelta) -> bool:
        last = self.checked.get(key)
        if last is not None and at - last < every:
            return False
        self.checked[key] = at  # marked first: a failing job retries on its interval
        return True

    def tick(self, at: datetime | None = None) -> list[dict[str, str]]:
        """One pass; the steps that failed, each `{step: kind}` (each also on the pass's "finance_upkeep" run)."""
        at = at or datetime.now(timezone.utc)
        failures: list[dict[str, str]] = []
        try:
            self.jobs(at, failures)
            self.approvals(at, failures)
        finally:
            from .... import heartbeat

            # In the pass's own thread: the Heartbeat's beat (5 to 60 s, read each pass), at least UPKEEP_SECONDS.
            self.rest = max(float(heartbeat.interval(self.store)), UPKEEP_SECONDS)
        if failures:
            log.warning("Finance upkeep: %s", ", ".join(f"{k} {v}" for f in failures for k, v in f.items()))
        return failures

    def jobs(self, at: datetime, failures: list[dict[str, str]]) -> None:
        finance = _actions()
        gateway_sync, sync, _books, _ads = _workers()
        steps: list[tuple[str, Callable[[], object]]] = []
        write, read_first = self._written, self._read_first
        try:
            # Finance's reads and its Finance Owner (backend/modules/finance/registration.py)
            books = area_hooks.finance()
            gateway_sync.ensure()  # a Gateway worker that died comes back on the next pass
            sync.ensure()  # so does the bank worker
            with self.store.read() as c:
                ready = books.is_set_up(c)
                # Events kept from before Finance went off wait for its catch-up to end (turn_off.py).
                waiting = ready and books.events_waiting(c) and not _turn_off().catching_up(c)
        except Exception as exc:  # noqa: BLE001 - the pass's failure goes on its run row, never ends the loop
            failures.append({"finance": type(exc).__name__})
            SR.write(self.store, SR.Run("finance_upkeep", error=SR.failure_words(exc)))
            return
        if not ready:
            if self.due("setup", at, timedelta(hours=1)):
                steps.append(
                    ("finance_setup", write(lambda c: finance.ensure_setup(c, self.store.settings.owner_email)))
                )
                if self.onboarding is not None:  # its own step: a Finance set up now builds the Finance Owner now
                    steps.append(("bookkeeper", write(lambda c: books.ensure_owner(c, self.onboarding, self.auth))))
        else:
            if waiting:
                steps.append(("finance_events", lambda: self._drain(stamp(at))))
            if self.due("holds", at, timedelta(minutes=10)):
                steps.append(("finance_holds", write(lambda c: finance.expire_holds(c, stamp(at)))))
            if self.due("usage", at, timedelta(hours=1)):
                steps.append(("finance_usage", write(lambda c: finance.post_usage(c, stamp(at)))))
            if self.due("prepaids", at, timedelta(hours=1)):
                steps.append(("finance_prepaids", write(lambda c: finance.amortize_prepaids(c, stamp(at)))))
            if self.due("documents", at, timedelta(hours=1)):
                steps.append(
                    (
                        "finance_documents",
                        read_first(
                            lambda r: finance.watch_reads(r, stamp(at)),
                            lambda c, found: finance.watch_documents(c, stamp(at), found),
                        ),
                    )
                )
            if self.due("period", at, timedelta(days=1)):
                steps.append(("finance_period", write(lambda c: finance.open_next_period(c, stamp(at)))))
            if self.due("subscriptions", at, timedelta(days=1)):  # suggests and cancels (subscriptions.py)
                steps.append(
                    (
                        "finance_subscriptions",
                        read_first(
                            lambda r: finance.subscription_charges(r, stamp(at)),
                            lambda c, charges: finance.detect_subscriptions(c, stamp(at), charges),
                        ),
                    )
                )
        failed = 0
        for name, step in steps:
            try:
                step()
            except Exception as exc:  # noqa: BLE001 - one step's fault goes on the pass's run row; the next still runs
                failures.append({name: type(exc).__name__})
                failed += 1
        # One run of Finance upkeep per pass (Automations > Routines, Automations); a pass with nothing due folds.
        run = SR.Run("finance_upkeep")
        if failed:
            run.error = "Failed: " + SR.count_words(failed, "step") + " of " + str(len(steps)) + " did not finish"
        else:
            run.did(SR.count_words(len(steps), "step ran", "steps ran") if steps else "Nothing due", quiet=not steps)
        SR.write(self.store, run)

    def _written(self, step: Callable[[Any], object]) -> Callable[[], object]:
        """A step in one short write transaction of its own."""

        def run() -> object:
            with self.store.transaction() as c:
                return step(c)

        return run

    def _read_first(self, read: Callable[[Any], Any], write: Callable[[Any, Any], object]) -> Callable[[], object]:
        """A step whose long read runs in a read snapshot, and whose write transaction holds the lock only to write
        what it found: a 400-day charge scan or the close checklists inside it held every writer 15-25 s (TIDY)."""

        def run() -> object:
            with self.store.read_transaction() as r:
                found = read(r)
            with self.store.transaction() as c:
                return write(c, found)

        return run

    def _drain(self, at: str) -> int:
        """Waiting `finance.*` events, DRAIN_CHUNK to a write transaction and up to DRAIN_MOST a pass: each event is
        marked drained in the transaction that hands it on, so a chunk that fails leaves the rest for the next pass."""
        finance = _actions()
        drained = 0
        while drained < finance.DRAIN_MOST:
            most = min(finance.DRAIN_CHUNK, finance.DRAIN_MOST - drained)
            with self.store.transaction() as c:
                n = finance.drain_events(c, at, most)
            drained += n
            if n < most:
                break
        return drained

    def approvals(self, at: datetime, failures: list[dict[str, str]]) -> None:
        """Hourly: a Finance action whose OK was given or taken back ends now (its hold released)."""
        if not self.due("approvals", at, timedelta(hours=1)):
            return
        with SR.recording(self.store, "finance_upkeep", failures, "finance_approvals") as run:
            finance = _actions()
            # Money actions end here, as on the OK route: the commit reaches the disk before the pass goes on.
            with self.store.transaction(durable=True) as c:
                ended = finance.ok_sweep(c, stamp(at))
            run.did(
                SR.words_of(ended, "approved action finished", "Nothing due", "approved actions finished"),
                quiet=not ended,
            )
