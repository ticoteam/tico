"""Finance's background work as Finance's own lifespan registration (backend/modules/finance/finance/lifespan.py, through
backend/module_lifespans.py), and the vault Finance seals with, bound to each store (backend/modules/finance/finance/store/tico.py)."""

import ast
import dataclasses
import threading
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from backend import background, module_lifespans
from backend import system_routines as SR
from backend.app import create_app
from backend.credentials import Vault
from backend.modules.finance.finance import actions as FA
from backend.modules.finance.finance import ad_import, books_sync, gateway_sync, lifespan, sync
from backend.modules.finance.finance.store import tico as FT
from backend.scheduler import Scheduler
from backend.store import Store
from backend.tests.helpers.api import api_settings
from backend.tests.helpers.finance_fixtures import OWNER, finance_template, store  # noqa: F401 - fixtures
from backend.tests.helpers.wait import wait_for

BACKEND = Path(__file__).resolve().parents[1]
AT = "2026-11-30T12:00:00.000000Z"
WORKERS = ((gateway_sync, "gateway"), (sync, "bank"), (books_sync, "books"), (ad_import, "ads"))


def timers_on(tmp_path: Path, **changes: Any) -> Any:
    return create_app(dataclasses.replace(api_settings(tmp_path), scheduler_enabled=True, **changes))


def recorded_starts(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    """Each worker's start and restart, recorded instead of run (the next tests run the real workers)."""
    seen: list[tuple[Any, ...]] = []
    for module, name in WORKERS:

        def start(store: Any, vault: Any, *_: Any, rehearsal: bool = False, _name: str = name, **__: Any) -> None:
            seen.append((_name, store, vault, rehearsal))

        monkeypatch.setattr(module, "start", start)
    for module, name in WORKERS[:2]:
        monkeypatch.setattr(module, "ensure", lambda _name=name: seen.append(("ensure", _name)))
    return seen


def finance_runs(store: Any) -> list[dict[str, Any]]:
    with store.read() as c:
        return [dict(r) for r in c.execute("SELECT * FROM system_runs WHERE job='finance_upkeep'")]


# ------------------------------------------------------------------------------------------------ who starts what
def test_core_names_no_finance_worker_and_finance_registers_its_own_lifespan():
    """The scheduler imports nothing of Finance and restarts, ticks or sweeps none of it; the app starts no Finance
    worker and registers no vault for it. Finance's lifespan is registered by its module."""
    scheduler = ast.parse((BACKEND / "scheduler.py").read_text())
    imported = [
        (node.module or "") + ":" + ",".join(a.name for a in node.names)
        for node in ast.walk(scheduler)
        if isinstance(node, ast.ImportFrom)
    ]
    assert [i for i in imported if "finance" in i] == []
    gone = {"finance_tick", "gateway_ensure", "banking_ensure", "ok_sweep", "finance_due", "finance_checked"}
    for path in (BACKEND / "scheduler.py", BACKEND / "app.py"):
        names = {n.attr for n in ast.walk(ast.parse(path.read_text())) if isinstance(n, ast.Attribute)}
        assert names & (gone | {"gateway_start", "banking_start", "use_vault"}) == set(), path.name
    app = ast.parse((BACKEND / "app.py").read_text())
    workers = {"books_sync", "ad_import", "gateway_sync", "sync"}
    assert [
        a.name
        for node in ast.walk(app)
        if isinstance(node, ast.ImportFrom) and (node.module or "") == "finance"
        for a in node.names
        if a.name in workers
    ] == []
    assert "finance" in module_lifespans.names()


def test_a_scheduler_tick_runs_no_finance_upkeep(api, monkeypatch):
    """A tick of the scheduler restarts no Finance worker, drains no Finance event, sweeps no OK and records no Finance
    upkeep run: all of that is Finance's own loop now."""
    store = api.app.state.store
    called: list[str] = []
    for name in ("ok_sweep", "drain_events", "ensure_setup", "expire_holds", "post_usage"):
        monkeypatch.setattr(FA, name, lambda *a, _name=name, **k: called.append(_name) or [])
    for module, name in WORKERS[:2]:
        monkeypatch.setattr(module, "ensure", lambda _name=name: called.append("ensure " + _name))
    Scheduler(store, api.app.state.execution).tick()
    assert called == [] and finance_runs(store) == []


def test_a_timers_on_lifespan_starts_finance_with_its_own_store_and_vault(tmp_path, monkeypatch):
    seen = recorded_starts(monkeypatch)
    app = timers_on(tmp_path)
    with TestClient(app):
        store, vault = app.state.store, app.state.vault
        assert seen[:4] == [(name, store, vault, False) for _, name in WORKERS]
        assert "finance_upkeep" in app.state.loops.names() and "finance_demo" not in app.state.loops.names()
        # The upkeep's first pass restarts a worker that died, then records its run.
        wait_for(lambda: finance_runs(store), "Finance upkeep recorded its first pass", seconds=15)
        assert ("ensure", "gateway") in seen and ("ensure", "bank") in seen


def test_a_rehearsal_runs_the_workers_only_to_withhold_and_no_upkeep(tmp_path, monkeypatch):
    seen = recorded_starts(monkeypatch)
    app = timers_on(tmp_path, rehearsal=True)
    with TestClient(app):
        store, vault = app.state.store, app.state.vault
        assert seen == [(name, store, vault, True) for _, name in WORKERS]
        assert [n for n in app.state.loops.names() if n.startswith("finance")] == []


def test_a_lifespan_with_timers_off_starts_no_finance_work(tmp_path, monkeypatch):
    seen = recorded_starts(monkeypatch)
    app = create_app(api_settings(tmp_path))
    with TestClient(app):
        assert seen == [] and [n for n in app.state.loops.names() if n.startswith("finance")] == []


class _Loops:
    def __init__(self) -> None:
        self.started: list[Any] = []

    def start(self, loop: Any) -> None:
        self.started.append(loop)


class _Workers:
    def __init__(self) -> None:
        self.stops: list[str] = []
        self.exits: list[str] = []
        self.calls: list[Any] = []  # each stop and cleanup, in the order the way out runs them

    def on_stop(self, name: str, stop: Any) -> None:
        self.stops.append(name)
        self.calls.append(stop)

    def on_exit_thread(self, name: str, cleanup: Any, *_: Any) -> None:
        self.exits.append(name)
        self.calls.append(cleanup)


def demo_run(store: Any, vault: Any) -> module_lifespans.Run:
    return module_lifespans.Run(
        app=None, store=store, vault=vault, settings=store.settings, workers=_Workers(), loops=_Loops(), demo=True
    )


def test_a_demo_runs_the_bank_worker_and_its_short_jobs_only_against_a_local_mercury(store, monkeypatch):  # noqa: F811
    """The demo has no scheduler: with a developer's local Mercury (scripts/finance_e2e.sh) Finance's own lifespan runs
    the bank worker and, every few seconds, the waiting events and documents; with Mercury's own API, nothing."""
    seen = recorded_starts(monkeypatch)
    books = store
    vault = books.credential_vault
    monkeypatch.delenv("TICO_MERCURY_BASE", raising=False)
    run = demo_run(books, vault)
    lifespan.start(run)
    assert seen == [] and run.loops.started == [] and run.workers.stops == []
    monkeypatch.setenv("TICO_MERCURY_BASE", "http://127.0.0.1:9/api/v1")
    run = demo_run(books, vault)
    lifespan.start(run)
    assert seen == [("bank", books, vault, False)]
    ((loop,),) = (run.loops.started,)
    assert (loop.name, loop.interval()) == ("finance_demo", lifespan.DEMO_SECONDS)
    assert run.workers.stops == run.workers.exits == ["finance"], "no background stop in a demo: Finance's own"
    stopped: list[tuple[list[Any], float]] = []
    monkeypatch.setattr(background, "stop_loops", lambda loops, timeout=0.0: stopped.append((list(loops), timeout)))
    for call in run.workers.calls:
        call()
    assert stopped == [([sync._worker], 0), ([sync._worker], background.STOP_WAIT)], (
        "the demo stops only the bank worker it started, never another run's Gateway, books or ad import workers"
    )
    ran: list[str] = []
    for name in ("drain_events", "watch_documents"):
        monkeypatch.setattr(FA, name, lambda c, *a, _name=name: ran.append(_name))
    loop.work()
    assert ran == [], "Finance is not set up here yet"
    with books.transaction() as c:
        FA.setup(c, OWNER, AT)
    loop.work()
    assert ran == ["drain_events", "watch_documents"]


# ------------------------------------------------------------------------------------------------ Finance upkeep
def test_the_upkeep_follows_the_heartbeat_with_the_schedulers_ten_second_floor(api, monkeypatch):
    """Upkeep ran on the scheduler's pass: every Automations > Heartbeat seconds, never more often than every 10. The
    beat is read in the pass's own thread; the loop's rest, on the event loop, never waits on the database."""
    from backend import heartbeat

    store = api.app.state.store
    upkeep = lifespan.Upkeep(store)
    periodic = upkeep.periodic()
    monkeypatch.setattr(upkeep, "jobs", lambda *_: None)
    monkeypatch.setattr(upkeep, "approvals", lambda *_: None)
    assert periodic.interval() == 10, "the default beat"
    for beat, every in ((30, 30), (5, 10), (60, 60)):
        with store.transaction() as c:
            heartbeat.save_interval(c, "test", beat)
        periodic.work()
        with monkeypatch.context() as no_reads:
            no_reads.setattr(store, "read", lambda *_, **__: pytest.fail("the rest read the database"))
            assert periodic.interval() == every, f"a {beat} s beat, read at each pass"


def test_the_upkeep_sweeps_approvals_hourly_in_a_durable_transaction(api, monkeypatch):
    """The hourly Finance sweep ends actions whose OK was given, as the OK route does: its commit reaches the disk
    before the pass goes on (store.transaction(durable=True))."""
    store = api.app.state.store
    real = store.transaction
    durable_of: dict[int, bool] = {}
    seen: list[bool | None] = []

    def sweep(c: Any, at: Any = None, most: int = 200) -> list[Any]:
        seen.append(durable_of.get(id(c)))
        return []

    @contextmanager
    def transaction(durable: bool = False):
        with real(durable) as c:
            durable_of[id(c)] = durable
            yield c

    monkeypatch.setattr(FA, "ok_sweep", sweep)
    monkeypatch.setattr(store, "transaction", transaction)
    upkeep = lifespan.Upkeep(store)
    from datetime import datetime, timedelta, timezone

    at = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)
    for seconds in (0, 10, 3599):
        assert upkeep.tick(at + timedelta(seconds=seconds)) == []
    assert seen == [True], f"the sweep ran once in its hour, in a durable transaction: {seen}"
    upkeep.tick(at + timedelta(hours=1))
    assert seen == [True, True]


def test_an_upkeep_pass_records_its_finance_upkeep_runs_and_a_failed_step_on_them(api, monkeypatch):
    store = api.app.state.store
    with store.transaction() as c:
        FA.ensure_setup(c, store.settings.owner_email)
    upkeep = lifespan.Upkeep(store)
    assert upkeep.tick() == []
    runs = finance_runs(store)  # the jobs' run, and the hourly approvals' run beside it, as on the scheduler
    assert runs and all(r["ok"] and r["result"] for r in runs), runs

    def broken(c: Any, at: Any = None) -> None:
        raise RuntimeError("private words")

    monkeypatch.setattr(FA, "expire_holds", broken)
    upkeep.checked.pop("holds")
    assert upkeep.tick() == [{"finance_holds": "RuntimeError"}]
    last = finance_runs(store)[-1]
    assert not last["ok"] and "private" not in str(last)
    assert SR.BY_KEY["finance_upkeep"].every == 10 == lifespan.UPKEEP_SECONDS


def test_the_upkeeps_long_reads_run_before_the_write_lock_and_its_writes_still_land(api, monkeypatch):
    """The daily charge scan and the hourly close checklists are read in a read snapshot; the write transaction after
    them holds the lock only to write. Each held every writer 15-25 s inside it (TIDY)."""
    from backend.modules.finance.finance import reads

    store = api.app.state.store
    with store.transaction() as c:
        FA.ensure_setup(c, store.settings.owner_email)
    seen: list[tuple[str, bool]] = []
    for name in ("ready_months", "watch_charges"):
        real = getattr(reads, name)

        def spy(c: Any, *args: Any, _real: Any = real, _name: str = name, **kw: Any) -> Any:
            seen.append((_name, bool(getattr(c, "write_transaction", False))))
            return _real(c, *args, **kw)

        monkeypatch.setattr(reads, name, spy)
    wrote: list[str] = []
    real_watch, real_detect = FA.watch_documents, FA.detect_subscriptions

    def watch(c: Any, at: Any = None, found: Any = None) -> int:
        wrote.append(f"watch {bool(getattr(c, 'write_transaction', False))} {found is not None}")
        return real_watch(c, at, found)

    def detect(c: Any, at: Any = None, charges: Any = None) -> dict[str, int]:
        wrote.append(f"detect {bool(getattr(c, 'write_transaction', False))} {charges is not None}")
        return real_detect(c, at, charges)

    monkeypatch.setattr(FA, "watch_documents", watch)
    monkeypatch.setattr(FA, "detect_subscriptions", detect)
    upkeep = lifespan.Upkeep(store)
    assert upkeep.tick() == []
    assert sorted(set(seen)) == [("ready_months", False), ("watch_charges", False)]
    assert wrote == ["watch True True", "detect True True"]


def test_waiting_events_drain_a_chunk_to_a_transaction_and_at_most_a_full_pass(api, monkeypatch):
    """A backlog of finance.* events is handed on DRAIN_CHUNK to a write transaction, up to DRAIN_MOST a pass, each
    chunk committed on its own; the rest wait for the next pass."""
    store = api.app.state.store
    waiting = [60]
    chunks: list[int] = []

    def drain(c: Any, at: Any = None, most: int = FA.DRAIN_MOST) -> int:
        assert getattr(c, "write_transaction", False)
        n = min(most, waiting[0])
        waiting[0] -= n
        chunks.append(n)
        return n

    monkeypatch.setattr(FA, "drain_events", drain)
    upkeep = lifespan.Upkeep(store)
    assert upkeep._drain(AT) == 60 and chunks == [25, 25, 10]
    waiting[0], chunks[:] = 500, []
    assert upkeep._drain(AT) == FA.DRAIN_MOST and chunks == [25] * 8 and waiting[0] == 300


# ------------------------------------------------------------------------- the workers, as the lifespan starts them
def test_the_bank_worker_the_lifespan_starts_paces_its_backfill_pauses_and_wakes_on_a_commit(tmp_path, monkeypatch):
    """Started by Finance's lifespan: a first backfill steps only the backfills every BACKFILL_PAUSE, a finished one
    waits for its sweep, and a commit's doorbell gets a full step at once."""
    steps: list[bool] = []
    backfilling, resting = threading.Event(), threading.Event()
    backfilling.set()

    def pause(_store: Any, at: Any = None) -> float:
        if backfilling.is_set():
            return sync.BACKFILL_PAUSE
        resting.set()  # the worker waits on its doorbell next, for a sweep
        return sync.SWEEP

    monkeypatch.setattr(sync, "BACKFILL_PAUSE", 0.05)
    monkeypatch.setattr(sync, "pause", pause)
    monkeypatch.setattr(sync, "step", lambda *a, backfill_only=False, **k: steps.append(backfill_only))
    for module in (gateway_sync, books_sync, ad_import):
        monkeypatch.setattr(module, "start", lambda *a, **k: None)
    app = timers_on(tmp_path)
    with TestClient(app):
        store = app.state.store
        wait_for(lambda: steps.count(True) >= 3, "the backfill stepped on its short pause", seconds=15)
        assert steps[0] is False, "the first step is a full one"
        backfilling.clear()
        assert resting.wait(15), "the backfill ended and the worker rests until its sweep"
        rested = len(steps)
        rung = sync.BELL.rung
        with store.transaction() as c:
            FT.after_commit(c, sync.ring)
            assert sync.BELL.rung == rung, "not before the commit"
        wait_for(lambda: len(steps) > rested, "the commit's doorbell woke the worker", seconds=15)
        assert steps[rested] is False, "a ring steps every connection"
    assert sync._worker.stopped() and "finance-banking" not in background.running(), "stopped on the way out"


def test_the_books_worker_the_lifespan_starts_reads_the_next_page_at_once_while_reading_in_full(tmp_path, monkeypatch):
    passes: list[str] = []
    reading = iter([True, True, True])
    monkeypatch.setattr(books_sync, "pass_once", lambda *a, **k: passes.append("pass") or [])
    monkeypatch.setattr(books_sync, "reading", lambda _store: next(reading, False))
    for module in (gateway_sync, sync, ad_import):
        monkeypatch.setattr(module, "start", lambda *a, **k: None)
    app = timers_on(tmp_path)
    with TestClient(app):
        wait_for(lambda: len(passes) >= 4, "four passes back to back, with no ring and no sweep", seconds=15)
        assert len(passes) == 4
        books_sync.ring()
        wait_for(lambda: len(passes) == 5, "a ring reads again", seconds=15)


def test_the_workers_a_rehearsal_starts_withhold_and_the_ad_import_never_runs(tmp_path, monkeypatch):
    seen: dict[str, Any] = {}
    monkeypatch.setattr(sync, "step", lambda *a, rehearsal=False, **k: seen.setdefault("bank", rehearsal))
    monkeypatch.setattr(books_sync, "withhold", lambda _store, now: seen.setdefault("books", "withheld") and 0)
    monkeypatch.setattr(books_sync, "pass_once", lambda *a, **k: seen.setdefault("books", "sent") and [])
    monkeypatch.setattr(gateway_sync, "step", lambda *a, rehearsal=False, **k: seen.setdefault("gateway", rehearsal))
    monkeypatch.setattr(ad_import, "pass_once", lambda *a, **k: seen.setdefault("ads", "ran"))
    app = timers_on(tmp_path, rehearsal=True)
    with TestClient(app):
        wait_for(lambda: {"bank", "books", "gateway"} <= set(seen), "each worker's first pass", seconds=15)
        assert seen == {"bank": True, "books": "withheld", "gateway": True}
        assert "finance-ads" not in background.running()


# ------------------------------------------------------------------------------------------------ the vault
def test_two_apps_in_one_process_each_seal_and_open_with_their_own_vault(tmp_path):
    """Building a second app never rebinds the first one's Finance vault: each store seals, fingerprints and opens
    with the vault of the app it belongs to."""
    apps = []
    for name in ("first", "second"):
        (tmp_path / name).mkdir()
        app = create_app(api_settings(tmp_path / name))
        app.state.store.initialize()
        apps.append(app)
    sealed = []
    for app in apps:
        with app.state.store.transaction() as c:
            cid = FT.seal_credential(c, "Payee bank details", "000123456789", "6789", "human:ana", AT)
            sealed.append((cid, FT.fingerprint(c, "payee", "000123456789")))
    assert sealed[0][1] != sealed[1][1], "two vaults, two data keys"
    for app, (cid, _) in zip(apps, sealed):
        with app.state.store.read() as c:
            row = c.execute("SELECT * FROM credentials WHERE id=?", (cid,)).fetchone()
            assert app.state.vault.cipher.decrypt(c, row) == "000123456789"
            assert FT.open_credential(c, cid) == "000123456789"


def test_two_stores_bound_to_two_vaults_never_share_one(tmp_path):
    stores = []
    for name in ("first", "second"):
        (tmp_path / name).mkdir()
        store = Store(api_settings(tmp_path / name))
        store.initialize(seed_market=False)
        stores.append(store)
    FA.bind_vault(stores[0], Vault(stores[0]))
    FA.bind_vault(stores[1], SimpleNamespace(configured=False, cipher=None))
    with stores[0].transaction() as c:
        assert FT.fingerprint(c, "payee", "x")
    with stores[1].transaction() as c, pytest.raises(FT.Refused, match="vault is not set up"):
        FT.fingerprint(c, "payee", "x")
